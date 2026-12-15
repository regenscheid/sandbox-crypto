# SPDX-License-Identifier: MIT
"""The server side of the app's connections of ``oauth`` servers
(docs/specs/managed-connectors-and-skills.md, MC-42, MC-52 to MC-55, MC-59); the page's
Connect, Reconnect and Disconnect buttons are lane M6's.

- ``GET /api/v0/managed/connections`` and ``GET /api/v0/managed/servers/{server}/connection``:
  each ``oauth`` server's connection, for every user: its state, what is under way and why
  it waits, the issuer, the client ID, the scopes granted and those a call was refused for
  (``wanted``), the token's expiry, who connected it and when, and an open attempt's
  initiator and expiry, each person by name alone; never a token, a code, a verifier, a
  state or a client secret.
- ``POST /api/v0/managed/servers/{server}/connect``, ``{"expected": <the connection's
  revision read, 0 for none>, "scopes": [...]}``: an admin's Connect, or Reconnect while it
  is live, ``scopes`` those the admin ticks (a scope a call was refused for is asked only
  so): the discovery's start, or an attempt, whose authorization URL, with its state, is in
  this answer alone, for the page to open. The attempt is bound to this browser's session
  by a cookie of its own (``BINDING``), a new random value at each Connect, never one the
  browser sent, whose SHA-256 the attempt keeps: only this session completes it.
- ``POST /api/v0/managed/servers/{server}/disconnect``, ``{"expected": …}``: an admin's
  Disconnect. The registrar revokes the grant at the authorization server (RFC 7009), and
  the answer says so, or, with no revocation endpoint named, that the grant's owner revokes
  it in the account's own settings (MC-56, MC-59).
- ``POST /api/v0/managed/oauth/callback``, ``{"server", "segment", "state", "code" |
  "error", "iss", "claim"}``: the authorization server's answer, which the callback page
  sends; taken only in an admin's session (D104), once, within the attempt's ten minutes,
  for the server whose callback it came back to, its random segment the registration's;
  one the app began only in the session that began it; one the operator's CLI began only
  once the admin confirms it (``claim``: the first answer without one names the attempt for
  the page to ask). The code is sealed to the registrar's key at once
  (``managed.connections.callback``).
- ``GET /oauth/callback/{server}/{segment}``, each server's redirect URI, and ``GET
  /oauth/callback.js``: the page the authorization server sends the browser to. A
  cross-site redirect carries no ``SameSite=Strict`` session cookie, so the page is outside
  ``/api/`` and needs none: it echoes nothing, takes the parameters out of the address bar
  and history at once, and posts them to the callback route above, a same-origin request
  that carries the session. When the workspace does not take them, it shows the address it
  was sent back to, for the operator to paste into ``managed connect --wait``.

Connect, Reconnect, Disconnect and the callback decide as which account every project's
calls go, as a credential does, so the app refuses them while no admin group is configured,
when every user is an admin: the operator's CLI makes them then. No route logs a request's
body, and one that does not parse is refused with words of its own.
"""

from __future__ import annotations

import secrets
from typing import Annotated, Final

from aiohttp import hdrs, web
from pydantic import Field, StringConstraints, ValidationError

from sandbox_science.contracts import ErrorKind
from sandbox_science.contracts.managed_connectors import ServerName
from sandbox_science.contracts.model import Contract
from sandbox_science.contracts.oauth import Segment
from sandbox_science.orchestrator.managed import Actor
from sandbox_science.orchestrator.managed import connections as managed
from sandbox_science.orchestrator.projects import ProjectError

from .context import json_body, listener
from .identity import ADMIN_GROUP, identity, log_action, operator
from .managed_credentials import require_credential_admin
from .proxy import EXPOSURE
from .requests import document_store, json_response

MAX_BODY: Final = 16 * 1024
BINDING: Final = "sandbox_science_oauth"
"""The cookie that binds an attempt the app began to the browser session that began it: a
random value of its own, new at each Connect, never the session's nor one the browser
sent. Over HTTPS it is a ``__Host-`` cookie (``Secure``, ``Path=/``, no domain), as a
browser keeps it only for this origin; on a host's loopback over plain HTTP, where a
browser may refuse a ``Secure`` cookie, the same without the prefix and ``Secure``. It is
``HttpOnly`` and ``SameSite=Lax``, and carries the server's port, as the session's does."""
HOST_PREFIX: Final = "__Host-"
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
<p id="confirm" hidden><button id="claim" type="button">Complete the connection</button></p>
<section id="cli" hidden>
<p>If the operator began this connection with <code>managed connect --wait</code>, paste this
address there. It completes the connection once: share it with no one else.</p>
<pre id="address"></pre>
</section>
</main>
<script src="/oauth/callback.js"></script>
</body>
</html>
"""
"""The callback page: it says nothing the address holds."""
SCRIPT: Final = """// SPDX-License-Identifier: MIT
(() => {
  const params = new URLSearchParams(window.location.search);
  const address = window.location.href;
  const [server, segment] = window.location.pathname.split("/").slice(3);
  // The code and the state leave the address bar and the history at once.
  window.history.replaceState(null, "", window.location.pathname);
  const said = document.getElementById("said");
  const body = { server: server, segment: segment, claim: false };
  for (const name of ["state", "code", "iss", "error"]) {
    const value = params.get(name);
    if (value !== null) body[name] = value;
  }
  if (!body.state) {
    said.textContent = "This page completes a connection's sign-in, and was opened without one.";
    return;
  }
  const send = () =>
    fetch("/api/v0/managed/oauth/callback", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    })
      .then(async (response) => {
        const answer = await response.json().catch(() => ({}));
        if (response.ok && answer.claim) {
          // An attempt the operator's CLI began: completed only once this admin says so.
          said.textContent =
            "The operator's CLI began this connection of " + answer.claim.server + " (" +
            answer.claim.by + "), open until " + answer.claim.expires +
            ". Complete it with the account you signed in with?";
          document.getElementById("confirm").hidden = false;
          const button = document.getElementById("claim");
          button.onclick = () => {
            button.disabled = true;
            body.claim = true;
            send();
          };
          return;
        }
        if (response.ok) {
          document.getElementById("confirm").hidden = true;
          said.textContent =
            "The connection of " + answer.server + " is being completed: you may close this tab.";
          window.close();
          return;
        }
        const why = (answer.error && answer.error.message) || "HTTP " + response.status;
        said.textContent = "The workspace did not take the sign-in: " + why;
        document.getElementById("confirm").hidden = true;
        document.getElementById("address").textContent = address;
        document.getElementById("cli").hidden = false;
      })
      .catch(() => {
        said.textContent = "The workspace could not be reached.";
      });
  send();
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
    """What the callback page sends: the server whose redirect URI the answer came back
    to and its random segment, the authorization server's answer as it came, and whether
    the admin confirmed that they complete an attempt the CLI began (``claim``)."""

    server: ServerName
    segment: Segment
    state: Annotated[str, StringConstraints(min_length=1, max_length=512)]
    code: Annotated[str, StringConstraints(min_length=1, max_length=8192)] | None = None
    iss: Annotated[str, StringConstraints(min_length=1, max_length=2048)] | None = None
    error: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None
    claim: bool = False


def add_routes(app: web.Application) -> None:
    app.router.add_get("/api/v0/managed/connections", listed)
    app.router.add_get("/api/v0/managed/servers/{server}/connection", one)
    app.router.add_post("/api/v0/managed/servers/{server}/connect", connect)
    app.router.add_post("/api/v0/managed/servers/{server}/disconnect", disconnect)
    app.router.add_post("/api/v0/managed/oauth/callback", callback)
    app.router.add_get("/oauth/callback/{server}/{segment}", page)
    app.router.add_get("/oauth/callback.js", script)


async def listed(request: web.Request) -> web.Response:
    documents = document_store(request)

    def found() -> dict[str, object]:
        listed = managed.connections_by_app(documents)
        return {"connections": [item.model_dump(mode="json") for item in listed]}

    return await json_response(request, found)


async def one(request: web.Request) -> web.Response:
    documents = document_store(request)
    server = request.match_info["server"]
    return await json_response(request, lambda: managed.connection_by_app(documents, server))


async def connect(request: web.Request) -> web.Response:
    """An admin's Connect or Reconnect: the authorization URL is in this answer alone."""
    require_credential_admin(request, "connecting a server")
    raw = await json_body(request, "connect JSON", limit=MAX_BODY)
    asked = _parsed(Asked, raw, '{"expected": <revision>, "scopes": [...]}')
    actor = _actor(request)
    documents = document_store(request, access="write")
    server = request.match_info["server"]
    # A new value at each Connect: one the browser sent, which another page of the origin
    # could have set, binds nothing (review note 1).
    binding = secrets.token_urlsafe(32)

    def made() -> dict[str, object]:
        found = managed.connect_by_app(
            documents, actor, server, expected=asked.expected, scopes=asked.scopes,
            binding=binding,
        )  # fmt: skip
        return {
            **found.shown.model_dump(mode="json"),
            "authorization_url": found.url,
            "authorization_expires": found.expires,
        }

    response = await json_response(request, made)
    if response.status == 200:
        response.set_cookie(
            _binding(request),
            binding,
            path="/",
            httponly=True,
            samesite="Lax",
            secure=_secure(request),
        )
    return response


async def disconnect(request: web.Request) -> web.Response:
    require_credential_admin(request, "disconnecting a server")
    raw = await json_body(request, "disconnect JSON", limit=MAX_BODY)
    asked = _parsed(Disconnecting, raw, '{"expected": <revision>}')
    actor = _actor(request)
    documents = document_store(request, access="write")
    server = request.match_info["server"]

    def made() -> dict[str, object]:
        found = managed.disconnect_by_app(documents, actor, server, expected=asked.expected)
        said = managed.upstream(found.revocation_endpoint)
        return {**found.model_dump(mode="json"), "upstream": f"Disconnected: {said}."}

    return await json_response(request, made)


async def callback(request: web.Request) -> web.Response:
    """The authorization server's answer, never logged: with an admin group configured
    alone, the operator's CLI completing it otherwise, as Connect (D104); in an admin's
    session, the operations refusing anyone else (403) and keeping the refusal as an event
    (MC-43). An attempt the CLI began is first named, for the admin to confirm (``claim``)."""
    if not request.app.get(ADMIN_GROUP):
        require_credential_admin(request, "completing a server's connection")
    log_action(request, "the callback of a server's connection")
    raw = await json_body(request, "callback JSON", limit=MAX_BODY)
    asked = _parsed(
        Answered, raw, "the authorization server's answer as the callback page sends it"
    )
    actor = _actor(request)
    documents = document_store(request, access="write")
    binding = request.cookies.get(_binding(request))

    def made() -> dict[str, object]:
        if not asked.claim and actor.admin:
            # Named to an admin alone: anyone else is refused by the operation, as an event.
            claimable = managed.claimable_by_app(documents, asked.state, asked.server)
            if claimable is not None:
                return {"claim": claimable.model_dump(mode="json")}
        found = managed.callback_by_app(
            documents, actor, asked.state, server=asked.server, code=asked.code, iss=asked.iss,
            error=asked.error, binding=binding, claim=asked.claim, segment=asked.segment,
        )  # fmt: skip
        return {"server": found.server, "state": found.connection.state}

    return await json_response(request, made)


async def page(request: web.Request) -> web.Response:
    return web.Response(text=PAGE, content_type="text/html", charset="utf-8", headers=_HEADERS)


async def script(request: web.Request) -> web.Response:
    return web.Response(
        text=SCRIPT, content_type="text/javascript", charset="utf-8", headers=_HEADERS
    )


def _binding(request: web.Request) -> str:
    """The binding cookie's name: ``__Host-`` over HTTPS, and the server's port, as the
    session's carries it."""
    address = listener(request)
    name = BINDING if address is None else f"{BINDING}-{address[1]}"
    return f"{HOST_PREFIX}{name}" if _secure(request) else name


def _secure(request: web.Request) -> bool:
    """Whether the browser reached the workspace over HTTPS, as its exposure says."""
    reached = request.app.get(EXPOSURE)
    return reached.secure(reached.seen(request)) if reached is not None else False


def _actor(request: web.Request) -> Actor:
    found = identity(request)
    return Actor(way="app", name=operator(request), sub=found.sub or None, admin=found.admin)


def _parsed[T: Contract](model: type[T], raw: object, expected: str) -> T:
    try:
        return model.model_validate(raw)
    except ValidationError:
        # Never the validation's own text, which would repeat what was sent: a code.
        raise ProjectError(ErrorKind.INVALID_REQUEST, f"expected {expected}") from None
