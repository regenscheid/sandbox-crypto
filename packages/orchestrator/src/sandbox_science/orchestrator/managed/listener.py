# SPDX-License-Identifier: MIT
"""The managed records' routes for their owners on control's manager listener
(docs/specs/managed-connectors-and-skills.md), which only the runtime manager's token
reaches. The fetches' (MC-36, MC-37):

- ``GET /managed/fetches``: the open fetches, each with its source's origin, ref and path;
- ``POST /managed/fetches/{id}/state``: the manager's word on one, ``running``,
  ``awaiting_source_host`` or ``failed``, with why;
- ``POST /managed/fetches/{id}/result``: a fetch sandbox's result, at most ``MAX_RESULT``
  bytes, the one route whose bound is that large. It is checked against its commit before
  anything of it is kept (``skills/objects.py``): one that does not check fails the fetch,
  with why, and keeps nothing (F11).

The registrar's (MC-20), which the host's control serves on its own listener as well, with
the launcher's fence token:

- ``GET /managed/credentials``: the envelopes pending, each with its server's provider and
  headers, and the providers of the registrar's whose credential is gone
  (``credentials.pending``): never a value, and an envelope only the registrar opens;
- ``POST /managed/credentials/{server}``: its outcome (``CredentialReport``), which clears
  the envelope; a report of a write no longer pending is refused (409).

And the ``oauth`` connections' (MC-51 to MC-60), with the same token:

- ``GET /managed/connections``: the discoveries, exchanges, revocations of grants and
  connections to watch (``connections.jobs``): an exchange's verifier and code
  sealed, never a value;
- ``POST /managed/connections/{server}``: an outcome (``Reported``); 409 only for one
  control will never take (the registrar then revokes a grant it holds), 503 for the
  store's passing trouble;
- ``POST /managed/connections/{server}/calls``: a pause of new calls to the server's
  connectors for a quiet-moment rotation, or its end (``CallsAsked``), answered with its
  requests in flight (MC-57).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal, Protocol

from aiohttp import web
from pydantic import StringConstraints, ValidationError

from sandbox_science.contracts.model import Contract
from sandbox_science.contracts.oauth import CallsAnswer, CallsAsked, Reported
from sandbox_science.contracts.sealing import CredentialReport
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.control.errors import CONFLICT, NOT_FOUND, store_trouble
from sandbox_science.orchestrator.skills.objects import MAX_RESULT, verified

from . import connections, credentials, fetches
from .store import ManagedRecords

type BodyOf = Callable[[web.Request, int], Awaitable[bytes | web.Response]]
"""The listener's own read of a request: its token checked, its body within a bound."""
_STATE_BYTES = 4096
_REPORT_BYTES = 4096
_CONNECTION_BYTES = 64 * 1024
"""A connection report: a registration and a sealed client secret fit well within."""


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


def add_credential_routes(app: web.Application, records: ManagedRecords, body_of: BodyOf) -> None:
    """The registrar's routes (MC-20) on ``app``, behind ``body_of``'s token."""

    async def credentials_pending(request: web.Request) -> web.Response:
        if isinstance(body := await body_of(request, 0), web.Response):
            return body
        found = await asyncio.to_thread(credentials.pending, records)
        return web.json_response(found.model_dump(mode="json"))

    async def outcome(request: web.Request) -> web.Response:
        if isinstance(body := await body_of(request, _REPORT_BYTES), web.Response):
            return body
        try:
            said = CredentialReport.model_validate_json(body)
        except ValidationError:
            return _refused(400, "expected a credential report")
        server = request.match_info["server"]
        try:
            made = await asyncio.to_thread(credentials.report, records, server, said)
        except ControlError as error:
            return _refused(404 if error.kind == NOT_FOUND else 409, error.message)
        return web.json_response({"server": server, "state": made.state})

    app.router.add_get("/managed/credentials", credentials_pending)
    app.router.add_post("/managed/credentials/{server:[a-z0-9-]{1,56}}", outcome)


class Calls(Protocol):
    """Control's connector hub, which pauses a server's new calls (MC-57)."""

    def pause(self, server: str, seconds: float) -> int: ...

    def resume(self, server: str) -> int: ...

    def paused(self, server: str) -> bool: ...


def add_connection_routes(
    app: web.Application, records: ManagedRecords, body_of: BodyOf, calls: Calls | None
) -> None:
    """The registrar's routes for the ``oauth`` connections on ``app``, behind
    ``body_of``'s token; ``calls`` is control's hub, None where no connector runs."""

    async def jobs(request: web.Request) -> web.Response:
        if isinstance(body := await body_of(request, 0), web.Response):
            return body
        found = await asyncio.to_thread(connections.jobs, records)
        return web.json_response(found.model_dump(mode="json"))

    async def outcome(request: web.Request) -> web.Response:
        if isinstance(body := await body_of(request, _CONNECTION_BYTES), web.Response):
            return body
        try:
            said = Reported.model_validate_json(body).report
        except ValidationError:
            return _refused(400, "expected a connection report")
        server = request.match_info["server"]
        try:
            made = await asyncio.to_thread(connections.report, records, server, said)
        except ControlError as error:
            # 409 alone says control will never take the report, on which the registrar
            # revokes a grant it holds: the store's passing trouble is 503, to tell again.
            status = (
                409 if error.kind == CONFLICT
                else 404 if error.kind == NOT_FOUND
                else 503 if store_trouble(error)
                else 400
            )  # fmt: skip
            return _refused(status, error.message)
        return web.json_response({"server": server, "state": made.connection.state})

    async def paused(request: web.Request) -> web.Response:
        if isinstance(body := await body_of(request, _STATE_BYTES), web.Response):
            return body
        try:
            asked = CallsAsked.model_validate_json(body)
        except ValidationError:
            return _refused(400, 'expected {"pause": <seconds>} or {"resume": true}')
        server = request.match_info["server"]
        if calls is None:
            answer = CallsAnswer(in_flight=0, paused=False)
        elif asked.pause is not None:
            answer = CallsAnswer(in_flight=calls.pause(server, asked.pause), paused=True)
        else:
            answer = CallsAnswer(in_flight=calls.resume(server), paused=calls.paused(server))
        return web.json_response(answer.model_dump(mode="json"))

    app.router.add_get("/managed/connections", jobs)
    app.router.add_post("/managed/connections/{server:[a-z0-9-]{1,56}}", outcome)
    app.router.add_post("/managed/connections/{server:[a-z0-9-]{1,56}}/calls", paused)


def _fetch(request: web.Request) -> int:
    return int(request.match_info["fetch"])


def _refused(status: int, message: str) -> web.Response:
    return web.json_response({"error": "invalid_request", "message": message[:512]}, status=status)
