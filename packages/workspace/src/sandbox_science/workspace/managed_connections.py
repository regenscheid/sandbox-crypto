# SPDX-License-Identifier: MIT
"""The server side of the app's connections of ``oauth`` servers
(docs/specs/managed-connectors-and-skills.md, MC-42, MC-52 to MC-55, MC-59); the page's
Connect, Reconnect and Disconnect buttons are lane M6's.

- ``GET /api/v0/managed/connections`` and ``GET /api/v0/managed/servers/{server}/connection``:
  each ``oauth`` server's connection, for every user: its state, what is under way and why
  it waits, the issuer, the client ID, the scopes granted and asked, the token's expiry,
  who connected it and when, and an open attempt's initiator and expiry; never a token, a
  code, a verifier, a state or a client secret.
- ``POST /api/v0/managed/servers/{server}/connect``, ``{"expected": <the connection's
  revision read, 0 for none>, "scopes": [...]}``: an admin's Connect, or Reconnect while
  it is live (the union of scopes): the discovery's start, or an attempt, whose
  authorization URL, with its state, is in this answer alone, for the page to open.
- ``POST /api/v0/managed/servers/{server}/disconnect``, ``{"expected": …}``: an admin's
  Disconnect. The answer says that the grant is revoked at the authorization server by
  its owner: the gateway holds the refresh token, and nothing of ours does (MC-56).
- ``POST /api/v0/managed/oauth/callback``, ``{"state", "code" | "error", "iss"}``: the
  authorization server's answer, which the callback page sends; taken only in an admin's
  session (D104), once, within the attempt's ten minutes, the code sealed to the
  registrar's key at once (``managed.connections.callback``).
- ``GET /oauth/callback``, the redirect URI, and ``GET /oauth/callback.js``: the page the
  authorization server sends the admin's browser to. A cross-site redirect carries no
  ``SameSite=Strict`` session cookie, so the page is outside ``/api/`` and needs none: it
  echoes nothing, takes the parameters out of the address bar and history at once, and
  posts them to the callback route above, a same-origin request that carries the session.

Connect, Reconnect and Disconnect decide as which account every project's calls go, as a
credential does, so the app refuses them while no admin group is configured, when every
user is an admin (``require_credential_admin``): the operator's CLI makes them then. No
route logs a request's body, and one that does not parse is refused with words of its own.
"""

from __future__ import annotations

from typing import Annotated, Final

from aiohttp import hdrs, web
from pydantic import Field, StringConstraints, ValidationError

from sandbox_science.contracts import ErrorKind
from sandbox_science.contracts.model import Contract
from sandbox_science.orchestrator.managed import Actor, ManagedRecords
from sandbox_science.orchestrator.managed import connections as managed
from sandbox_science.orchestrator.managed.connections import Started
from sandbox_science.orchestrator.projects import ProjectError

from .context import json_body
from .identity import identity, operator, require_admin
from .managed_credentials import require_credential_admin
from .requests import document_store, json_response

MAX_BODY: Final = 16 * 1024
PAGE: Final = """<!-- SPDX-License-Identifier: MIT -->
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Sandbox Science: completing a connection</title>
</head>
<body>
<main>
<h1>Completing a connection</h1>
<p id="said">The sign-in is being handed to the workspace…</p>
</main>
<script src="/oauth/callback.js"></script>
</body>
</html>
"""
"""The callback page: it says nothing the address holds."""
SCRIPT: Final = """// SPDX-License-Identifier: MIT
(() => {
  const params = new URLSearchParams(window.location.search);
  // The code and the state leave the address bar and the history at once.
  window.history.replaceState(null, "", window.location.pathname);
  const said = document.getElementById("said");
  const body = {};
  for (const name of ["state", "code", "iss", "error"]) {
    const value = params.get(name);
    if (value !== null) body[name] = value;
  }
  if (!body.state) {
    said.textContent = "This page completes a connection's sign-in, and was opened without one.";
    return;
  }
  fetch("/api/v0/managed/oauth/callback", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  })
    .then(async (response) => {
      const answer = await response.json().catch(() => ({}));
      if (response.ok) {
        said.textContent =
          "The connection of " + answer.server + " is being completed: you may close this tab.";
        window.close();
      } else {
        const why = (answer.error && answer.error.message) || "HTTP " + response.status;
        said.textContent = "The workspace did not take the sign-in: " + why;
      }
    })
    .catch(() => {
      said.textContent = "The workspace could not be reached.";
    });
})();
"""
_HEADERS: Final = {hdrs.CACHE_CONTROL: "no-store"}


class Asked(Contract):
    expected: Annotated[int, Field(ge=0)] = 0
    scopes: tuple[Annotated[str, StringConstraints(max_length=128)], ...] = Field(
        default=(), max_length=32
    )


class Disconnecting(Contract):
    expected: Annotated[int, Field(ge=0)] = 0


class Answered(Contract):
    """What the callback page sends: the authorization server's answer, as it came."""

    state: Annotated[str, StringConstraints(min_length=1, max_length=512)]
    code: Annotated[str, StringConstraints(min_length=1, max_length=8192)] | None = None
    iss: Annotated[str, StringConstraints(min_length=1, max_length=2048)] | None = None
    error: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None


def add_routes(app: web.Application) -> None:
    app.router.add_get("/api/v0/managed/connections", listed)
    app.router.add_get("/api/v0/managed/servers/{server}/connection", one)
    app.router.add_post("/api/v0/managed/servers/{server}/connect", connect)
    app.router.add_post("/api/v0/managed/servers/{server}/disconnect", disconnect)
    app.router.add_post("/api/v0/managed/oauth/callback", callback)
    app.router.add_get("/oauth/callback", page)
    app.router.add_get("/oauth/callback.js", script)


async def listed(request: web.Request) -> web.Response:
    records = ManagedRecords(document_store(request).control)

    def found() -> dict[str, object]:
        return {
            "connections": [item.model_dump(mode="json") for item in managed.connections(records)]
        }

    return await json_response(request, found)


async def one(request: web.Request) -> web.Response:
    records = ManagedRecords(document_store(request).control)
    server = request.match_info["server"]
    return await json_response(request, lambda: managed.connection(records, server))


async def connect(request: web.Request) -> web.Response:
    """An admin's Connect or Reconnect: the authorization URL is in this answer alone."""
    require_credential_admin(request, "connecting a server")
    raw = await json_body(request, "connect JSON", limit=MAX_BODY)
    asked = _parsed(Asked, raw, '{"expected": <revision>, "scopes": [...]}')
    actor = _actor(request)
    documents = document_store(request, access="write")
    records = ManagedRecords(documents.control)
    server = request.match_info["server"]

    def made() -> dict[str, object]:
        callback = managed.recorded_callback(documents.control.path.parent)
        found: Started = managed.connect(
            records, actor, server, expected=asked.expected, callback=callback,
            scopes=asked.scopes,
        )  # fmt: skip
        return {
            **found.shown.model_dump(mode="json"),
            "authorization_url": found.url,
            "authorization_expires": found.expires,
        }

    return await json_response(request, made)


async def disconnect(request: web.Request) -> web.Response:
    require_credential_admin(request, "disconnecting a server")
    raw = await json_body(request, "disconnect JSON", limit=MAX_BODY)
    asked = _parsed(Disconnecting, raw, '{"expected": <revision>}')
    actor = _actor(request)
    records = ManagedRecords(document_store(request, access="write").control)
    server = request.match_info["server"]

    def made() -> dict[str, object]:
        found = managed.disconnect(records, actor, server, expected=asked.expected)
        where = found.revocation or "the authorization server"
        return {
            **found.model_dump(mode="json"),
            "upstream": "Disconnecting is no revocation: the grant stays valid at the "
            f"authorization server until its owner revokes it there ({where}).",
        }

    return await json_response(request, made)


async def callback(request: web.Request) -> web.Response:
    """The authorization server's answer, in an admin's session (D104), never logged."""
    require_admin(request, "completing a server's connection")
    raw = await json_body(request, "callback JSON", limit=MAX_BODY)
    asked = _parsed(
        Answered, raw, "the authorization server's answer as the callback page sends it"
    )
    actor = _actor(request)
    records = ManagedRecords(document_store(request, access="write").control)

    def made() -> dict[str, object]:
        found = managed.callback(
            records, actor, asked.state, code=asked.code, iss=asked.iss, error=asked.error
        )
        return {"server": found.server, "state": found.connection.state}

    return await json_response(request, made)


async def page(request: web.Request) -> web.Response:
    return web.Response(text=PAGE, content_type="text/html", charset="utf-8", headers=_HEADERS)


async def script(request: web.Request) -> web.Response:
    return web.Response(
        text=SCRIPT, content_type="text/javascript", charset="utf-8", headers=_HEADERS
    )


def _actor(request: web.Request) -> Actor:
    found = identity(request)
    return Actor(way="app", name=operator(request), sub=found.sub or None, admin=found.admin)


def _parsed[T: Contract](model: type[T], raw: object, expected: str) -> T:
    try:
        return model.model_validate(raw)
    except ValidationError:
        # Never the validation's own text, which would repeat what was sent: a code.
        raise ProjectError(ErrorKind.INVALID_REQUEST, f"expected {expected}") from None
