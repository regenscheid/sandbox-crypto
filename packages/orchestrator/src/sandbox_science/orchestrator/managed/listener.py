# SPDX-License-Identifier: MIT
"""The fetches' routes on control's manager listener (docs/specs/managed-connectors-and-
skills.md, MC-36, MC-37), which only the runtime manager's token reaches:

- ``GET /managed/fetches``: the open fetches, each with its source's origin, ref and path;
- ``POST /managed/fetches/{id}/state``: the manager's word on one, ``running``,
  ``awaiting_source_host`` or ``failed``, with why;
- ``POST /managed/fetches/{id}/result``: a fetch sandbox's result, at most ``MAX_RESULT``
  bytes, the one route whose bound is that large. It is checked against its commit before
  anything of it is kept (``skills/objects.py``): one that does not check fails the fetch,
  with why, and keeps nothing (F11).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal

from aiohttp import web
from pydantic import StringConstraints, ValidationError

from sandbox_science.contracts.model import Contract
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.skills.objects import MAX_RESULT, verified

from . import fetches
from .store import ManagedRecords

type BodyOf = Callable[[web.Request, int], Awaitable[bytes | web.Response]]
"""The listener's own read of a request: its token checked, its body within a bound."""
_STATE_BYTES = 4096


class _State(Contract):
    state: Literal["running", "awaiting_source_host", "failed"]
    reason: Annotated[str, StringConstraints(max_length=2000)] = ""


def add_routes(
    app: web.Application,
    records: ManagedRecords,
    body_of: BodyOf,
    budget: int = fetches.PASS_TOKENS,
) -> None:
    """The fetches' routes, on the manager listener ``app``; ``budget``, the tokens a
    fetch's pass may take (MC-39), control's setting ``fetch_pass_budget``."""

    async def open_fetches(request: web.Request) -> web.Response:
        if isinstance(body := await body_of(request, 0), web.Response):
            return body
        found = await asyncio.to_thread(fetches.pending, records)
        return web.json_response([item.model_dump(mode="json") for item in found])

    async def state(request: web.Request) -> web.Response:
        if isinstance(body := await body_of(request, _STATE_BYTES), web.Response):
            return body
        try:
            asked = _State.model_validate_json(body)
            made = await asyncio.to_thread(
                fetches.report, records, _fetch(request), asked.state, asked.reason
            )
        except ValidationError:
            return _refused(400, 'expected {"state": "...", "reason": "..."}')
        except ControlError as error:
            return _refused(409, error.message)
        return web.json_response({"fetch": made.fetch, "state": made.state})

    async def result(request: web.Request) -> web.Response:
        if isinstance(body := await body_of(request, MAX_RESULT), web.Response):
            return body
        fetch = _fetch(request)
        listed = await asyncio.to_thread(fetches.pending, records)
        found = next((p for p in listed if p.fetch == fetch), None)
        if found is None:
            return _refused(409, f"fetch {fetch} is not open")
        try:
            fetched, signed = await asyncio.to_thread(
                verified, body, origin=found.origin, ref=found.ref, root=found.path
            )
        except ControlError as error:
            # Untrusted and not as it says: the fetch fails, and nothing of it is kept.
            made = await asyncio.to_thread(fetches.report, records, fetch, "failed", error.message)
        else:
            try:
                made = await fetches.complete(records, fetch, fetched, signed=signed, budget=budget)
            except ControlError as error:
                return _refused(409, error.message)
        return web.json_response(
            {"fetch": made.fetch, "state": made.state, "reason": made.detail.get("reason")}
        )

    app.router.add_get("/managed/fetches", open_fetches)
    app.router.add_post("/managed/fetches/{fetch:[0-9]{1,18}}/state", state)
    app.router.add_post("/managed/fetches/{fetch:[0-9]{1,18}}/result", result)


def _fetch(request: web.Request) -> int:
    return int(request.match_info["fetch"])


def _refused(status: int, message: str) -> web.Response:
    return web.json_response({"error": "invalid_request", "message": message[:512]}, status=status)
