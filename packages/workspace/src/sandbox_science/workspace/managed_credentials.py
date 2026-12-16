# SPDX-License-Identifier: MIT
"""The server side of the web app's credential form (docs/specs/managed-connectors-and-
skills.md, MC-18, MC-19, MC-22, MC-42); the page that seals in the browser is lane M6's.

- ``GET /api/v0/managed/key``: the registrar's public key, which the browser seals a
  credential to with WebCrypto, as ``managed key`` prints it, with its ID: for every user.
- ``POST /api/v0/managed/servers/{server}/credential``: an admin's sealed credential,
  ``{"expected": <the credential's revision read, 0 for none>, "envelope": {…},
  "server_revision": <the server's revision it was sealed for>}``, the last optional: with
  it, a server changed since is a conflict (409) that sets nothing, rather than a setting
  the registrar fails to open (lane M6's page sends it). It is stored through the same
  operation as the CLI's ``credential set``, attributed to the
  admin and their Authentik ``sub``; anyone else is refused (403), and so is everyone while
  no admin group is configured, when every user is an admin (D104): the operator's CLI
  sets it then, and M6's withdrawal route is to call ``require_credential_admin`` too.
  Control refuses the app a server that adopts a provider, the operator's (MC-50). The
  answer is the credential's record: its key names, its state, its write and who set it,
  never the envelope (MC-22). Nothing logs the body: a body that does not parse is refused
  with a fixed message, never one that repeats it.

The workspace never sees a value: the browser seals before the form is sent (MC-19).
"""

from __future__ import annotations

from typing import Annotated, Final

from aiohttp import web
from pydantic import Field, ValidationError

from sandbox_science.contracts import ErrorKind
from sandbox_science.contracts.model import Contract
from sandbox_science.contracts.sealing import Envelope
from sandbox_science.orchestrator.managed import Actor
from sandbox_science.orchestrator.managed.credentials import served_key, set_by_app
from sandbox_science.orchestrator.projects import ProjectError

from .context import json_body
from .identity import ADMIN_GROUP, identity, operator, require_admin
from .requests import document_store, json_response

MAX_BODY: Final = 64 * 1024
"""A sealed credential's request: an envelope of 16 values fits well within."""


class SealedCredential(Contract):
    expected: Annotated[int, Field(ge=0)] = 0
    envelope: Envelope
    server_revision: Annotated[int, Field(ge=1)] | None = None
    """The server's revision the envelope was sealed for: its headers, scheme and provider."""


def add_routes(app: web.Application) -> None:
    app.router.add_get("/api/v0/managed/key", key)
    app.router.add_post("/api/v0/managed/servers/{server}/credential", set_credential)


async def key(request: web.Request) -> web.Response:
    """The registrar's public key and its ID (MC-19)."""
    documents = document_store(request)

    def found() -> dict[str, object]:
        sealing = served_key(documents)
        return {**sealing.model_dump(mode="json"), "id": sealing.id}

    return await json_response(request, found)


def require_credential_admin(
    request: web.Request, action: str, command: str = "managed credential"
) -> None:
    """Refuse ``action`` on a credential (403) unless an admin group is configured and the
    request's user is in it: without a group every user is an admin (D104), and a
    credential decides as which account every project's calls go. The refusal names the
    operator's ``command`` that does it instead."""
    if not request.app.get(ADMIN_GROUP):
        raise ProjectError(
            ErrorKind.POLICY_DENIED,
            f"{action} through the app needs an admin group (D104), which this workspace has "
            f"not: every user is an admin here; the operator's CLI does it ({command})",
        )
    require_admin(request, action)


async def set_credential(request: web.Request) -> web.Response:
    """An admin's sealed credential for a server: a rotation when it has one (MC-23)."""
    require_credential_admin(request, "setting a server's credential")
    raw = await json_body(request, "sealed credential JSON", limit=MAX_BODY)
    try:
        asked = SealedCredential.model_validate(raw)
    except ValidationError:
        # Never the validation's own text, which would repeat the envelope.
        raise ProjectError(
            ErrorKind.INVALID_REQUEST,
            'expected {"expected": <revision>, "envelope": <a sealed envelope>, '
            '"server_revision": <the server\'s revision it was sealed for, optional>}',
        ) from None
    found = identity(request)
    actor = Actor(way="app", name=operator(request), sub=found.sub or None, admin=found.admin)
    documents = document_store(request, access="write")
    server = request.match_info["server"]
    return await json_response(
        request,
        lambda: set_by_app(
            documents,
            actor,
            server,
            asked.envelope,
            expected=asked.expected,
            server_revision=asked.server_revision,
        ),
    )
