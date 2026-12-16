# SPDX-License-Identifier: MIT
"""The server side of the app's connections of ``oauth`` servers
(docs/specs/managed-connectors-and-skills.md, MC-42, MC-52, MC-54, MC-55, MC-59; fixture
F17): an admin's Connect answers the authorization URL, bound to its browser session, and
the CLI's prints it; each server's callback page needs no session and echoes nothing; its
answer is taken only in an admin's session, once: in the session that began an attempt the
app began, and on an admin's confirmation of one the CLI began; the connection is every
user's to read; Connect, Disconnect and the callback need an admin group."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient

from sandbox_science.contracts import sealing
from sandbox_science.contracts.oauth import Discovered, Registration
from sandbox_science.orchestrator import cli
from sandbox_science.orchestrator.control import ControlStore
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.managed import Actor, ManagedRecords, Server
from sandbox_science.orchestrator.managed import connections as managed
from sandbox_science.orchestrator.managed.credentials import record_key
from sandbox_science.orchestrator.projects import ProjectStore
from sandbox_science.workspace import managed_connections as managed_routes
from sandbox_science.workspace.app import create_app

from .authentik_support import ADMINS, USERS, Authentik, as_user
from .test_reviews import TOKEN

pytestmark = pytest.mark.asyncio
ClientFactory = Callable[..., Awaitable[TestClient[Any, Any]]]
SEGMENT = "ssssssssssssssssssssss"
CALLBACK = f"https://ws.example.test/oauth/callback/notes/{SEGMENT}"
CODE = "test-secret-code-from-the-browser-0123"
REGISTRATION = Registration(
    issuer="https://auth.example.test",
    authorization_endpoint="https://auth.example.test/authorize",
    token_endpoint="https://auth.example.test/token",
    resource="https://mcp.example.test/mcp",
    iss_required=True,
    auth_method="none",
    client_id="client-1",
    redirect_uri=CALLBACK,
)


@pytest.fixture(autouse=True)
def fixed_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each discovery's redirect URI as these tests name it: its random segment fixed
    (control makes a new one for each registration)."""
    monkeypatch.setattr(managed, "_segment", lambda: "s" * 22)


class Deployment:
    def __init__(self, state_dir: Path) -> None:
        self.control = ControlStore(store_path(state_dir))
        self.records = ManagedRecords(self.control)
        record_key(state_dir, sealing.public(sealing.generate("research/atlas-test")))
        managed.record_callback(state_dir, "https://ws.example.test")
        self.records.add(
            Actor(way="cli", name="andy"),
            "server",
            "notes",
            Server(url="https://mcp.example.test/mcp", auth="oauth"),
        )

    def discovered(self) -> None:
        """The registrar's discovery of the connect asked."""
        (job,) = managed.jobs(self.records).discover
        said = Discovered(write=job.write, outcome="registered", registration=REGISTRATION)
        managed.report(self.records, "notes", said)


async def test_an_admins_connect_answers_the_url_and_only_its_session_completes_it(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The app's attempt: the callback in a member's session is refused, another admin's
    browser session is refused (review L4), the initiator's connects, and the reused state
    is refused; the events name who began and who completed."""
    caplog.set_level(logging.DEBUG)
    deployment = Deployment(state_dir)
    authentik = Authentik()

    def app() -> web.Application:
        return create_app(
            ProjectStore(state_dir, readonly=True),
            static_dir,
            login_token=TOKEN,
            forward_auth=authentik.verifier(ADMINS),
        )

    client = await aiohttp_client(app())
    elsewhere = await aiohttp_client(app())  # another browser, its cookies its own
    origin = {"Origin": str(client.make_url("/")).rstrip("/")}
    other_origin = {"Origin": str(elsewhere.make_url("/")).rstrip("/")}
    member = {**as_user(authentik.token("bob")), **origin}
    admin = {**as_user(authentik.token("carol", (USERS, ADMINS))), **origin}
    dave = {**as_user(authentik.token("dave", (USERS, ADMINS))), **other_origin}
    url = "/api/v0/managed/servers/notes/connect"
    assert (await client.post(url, json={"expected": 0}, headers=member)).status == 403
    first = await client.post(url, json={"expected": 0}, headers=admin)
    assert first.status == 200
    # A Connect that only starts a discovery begins no sign-in, so it binds nothing.
    assert not [n for n in first.cookies if n.startswith(managed_routes.BINDING)]
    made = await first.json()
    assert (made["connection"]["step"], made["authorization_url"]) == ("discovering", None)
    deployment.discovered()
    shown = await (await client.get("/api/v0/managed/connections", headers=member)).json()
    ((found),) = shown["connections"]
    assert found["connection"]["step"] == "ready"
    # A binding the browser sends is never adopted: each Connect makes its own (note 1).
    planted = "test-planted-binding-value"
    names = (managed_routes.BINDING, f"{managed_routes.BINDING}-{client.server.port}")
    sent = {**admin, "Cookie": "; ".join(f"{name}={planted}" for name in names)}
    second = await client.post(url, json={"expected": found["revision"]}, headers=sent)
    (binding,) = (c for n, c in second.cookies.items() if n.startswith(managed_routes.BINDING))
    assert binding.key in names  # the name the browser sent it under
    assert binding.value != planted  # and not adopted
    # Plain HTTP here, as on a host's loopback: no __Host- prefix, which needs Secure.
    assert (binding["httponly"], binding["samesite"], binding["path"]) == (True, "Lax", "/")
    attempt = await second.json()
    query = {k: v[0] for k, v in parse_qs(urlsplit(attempt["authorization_url"]).query).items()}
    assert (query["redirect_uri"], query["code_challenge_method"]) == (CALLBACK, "S256")
    state = query["state"]
    # What the callback page posts, in a member's session first.
    answer = {"server": "notes", "segment": SEGMENT, "state": state, "code": CODE,
              "iss": REGISTRATION.issuer}  # fmt: skip
    callback = "/api/v0/managed/oauth/callback"
    refused = await client.post(callback, json=answer, headers=member)
    assert refused.status == 403
    elsewhere_answer = await elsewhere.post(callback, json=answer, headers=dave)
    assert elsewhere_answer.status == 403
    assert "another browser session" in (await elsewhere_answer.json())["error"]["message"]
    # Another segment than the registration's: it came back to another callback (note 3).
    astray = await client.post(callback, json={**answer, "segment": "t" * 22}, headers=admin)
    assert astray.status == 409
    assert "another callback" in (await astray.json())["error"]["message"]
    taken = await client.post(callback, json=answer, headers=admin)
    assert taken.status == 200
    assert await taken.json() == {"server": "notes", "state": "connecting"}
    again = await client.post(callback, json=answer, headers=admin)
    assert again.status == 409
    for answered in (refused, elsewhere_answer, taken, again):
        assert CODE not in await answered.text()
    # The connection, read by a member: never its URL, state or code.
    read = await (
        await client.get("/api/v0/managed/servers/notes/connection", headers=member)
    ).text()
    for value in (state, CODE, attempt["authorization_url"], "sub-", binding.value):
        assert value not in read
    events = deployment.records.events(name="notes")
    done = [
        (e.operation, e.actor.name)
        for e in events
        if e.operation in ("connect", "callback") and e.outcome == "done"
    ]
    assert ("connect", "authentik:carol") in done
    assert ("callback", "authentik:carol") in done
    refusals = [
        e.actor.name for e in events if e.operation == "callback" and e.outcome == "refused"
    ]
    assert refusals == [  # newest first: the state reused, the segment astray, then
        "authentik:carol", "authentik:carol", "authentik:dave", "authentik:bob",
    ]  # fmt: skip
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert CODE not in logged
    assert state not in logged
    deployment.control.close()


async def test_a_connect_or_disconnect_of_a_connection_that_moved_names_its_revision(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """MC-3, as the app's pages read it (lane M6's ``stale``): a Connect or a Disconnect
    naming a revision the connection has moved past is a 409 that changes nothing, whose
    details name the revision it is at."""
    deployment = Deployment(state_dir)
    authentik = Authentik()
    client = await aiohttp_client(
        create_app(
            ProjectStore(state_dir, readonly=True),
            static_dir,
            login_token=TOKEN,
            forward_auth=authentik.verifier(ADMINS),
        )
    )
    origin = {"Origin": str(client.make_url("/")).rstrip("/")}
    admin = {**as_user(authentik.token("carol", (USERS, ADMINS))), **origin}
    assert (
        await client.post(
            "/api/v0/managed/servers/notes/connect", json={"expected": 0}, headers=admin
        )
    ).status == 200
    deployment.discovered()
    at = managed.connection(deployment.records, "notes").revision
    for route in ("connect", "disconnect"):
        moved = await client.post(
            f"/api/v0/managed/servers/notes/{route}", json={"expected": at - 1}, headers=admin
        )
        assert moved.status == 409
        error = (await moved.json())["error"]
        assert (error["kind"], error["details"]) == ("conflict", {"revision": at})
    assert managed.connection(deployment.records, "notes").revision == at
    deployment.control.close()


async def test_the_callback_of_an_attempt_the_cli_began_is_an_admins_once(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """F17: ``managed connect notes`` from the CLI, whose URL's callback arrives in a
    member's session, then an admin's, then again: the member's is refused, the admin is
    asked to confirm and then connects (review L4), the reused state is refused, and the
    events name who began and who completed."""
    deployment = Deployment(state_dir)
    authentik = Authentik()
    client = await aiohttp_client(
        create_app(
            ProjectStore(state_dir, readonly=True),
            static_dir,
            login_token=TOKEN,
            forward_auth=authentik.verifier(ADMINS),
        )
    )
    origin = {"Origin": str(client.make_url("/")).rstrip("/")}
    member = {**as_user(authentik.token("bob")), **origin}
    admin = {**as_user(authentik.token("dave", (USERS, ADMINS))), **origin}

    def harness(*argv: str) -> tuple[int, str, str]:
        status = cli.main(["managed", *argv, "--state-dir", str(state_dir)])
        out, err = capsys.readouterr()
        return status, out, err

    status, _, err = harness("connect", "notes", "--timeout", "0.2")
    assert (status, "still discovering" in err) == (1, True)
    deployment.discovered()
    revision = managed.connection(deployment.records, "notes").revision
    status, out, err = harness("connect", "notes", "--expected", str(revision))
    assert status == 0
    # Machine-readable output holds no URL with a state in it (review L4).
    assert "authorization_url" not in json.loads(out)
    assert "state=" not in out
    url = next(line.strip() for line in err.splitlines() if line.strip().startswith("https://"))
    assert "share it with no one" in err
    state = parse_qs(urlsplit(url).query)["state"][0]
    answer = {"server": "notes", "segment": SEGMENT, "state": state, "code": CODE,
              "iss": REGISTRATION.issuer}  # fmt: skip
    callback = "/api/v0/managed/oauth/callback"
    assert (await client.post(callback, json=answer, headers=member)).status == 403
    asked = await client.post(callback, json=answer, headers=admin)
    assert asked.status == 200
    claim = (await asked.json())["claim"]
    assert (claim["server"], claim["way"]) == ("notes", "cli")
    assert managed.connection(deployment.records, "notes").connection.step == "signing_in"
    taken = await client.post(callback, json={**answer, "claim": True}, headers=admin)
    assert taken.status == 200
    again = await client.post(callback, json={**answer, "claim": True}, headers=admin)
    assert again.status == 409
    assert managed.connection(deployment.records, "notes").connection.step == "exchanging"
    events = deployment.records.events(name="notes")
    callbacks = [(e.actor.name, e.outcome) for e in events if e.operation == "callback"]
    assert callbacks == [
        ("authentik:dave", "refused"),
        ("authentik:dave", "done"),
        ("authentik:bob", "refused"),
    ]  # newest first
    began = {
        e.detail.get("attempt"): e.actor
        for e in events
        if e.operation == "connect" and e.outcome == "done"
    }
    (completed,) = (e for e in events if e.operation == "callback" and e.outcome == "done")
    assert began[completed.detail["attempt"]].way == "cli"
    assert completed.detail["claimed"] is True
    deployment.control.close()


async def test_each_servers_callback_page_needs_no_session_and_echoes_nothing(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """A cross-site redirect carries no SameSite=Strict cookie: the page is outside /api/
    and holds nothing of the address; it posts the answer, naming its server, from the same
    origin."""
    Deployment(state_dir)
    client = await aiohttp_client(
        create_app(ProjectStore(state_dir, readonly=True), static_dir, login_token=TOKEN)
    )
    page = await client.get(
        f"/oauth/callback/notes/{SEGMENT}", params={"code": CODE, "state": "test-state"}
    )
    assert page.status == 200
    text = await page.text()
    assert CODE not in text
    assert "test-state" not in text
    assert page.headers["Cache-Control"] == "no-store"
    assert "script-src 'self'" in page.headers["Content-Security-Policy"]
    assert page.headers["Referrer-Policy"] == "no-referrer"
    # The one callback of every server is gone, and a server's without its segment: what
    # answers there is not this page.
    for gone in ("/oauth/callback", "/oauth/callback/notes"):
        old = await client.get(gone, params={"state": "x"})
        assert "Completing a connection" not in await old.text()
    script = await client.get("/oauth/callback.js")
    assert script.status == 200
    said = await script.text()
    assert "replaceState" in said
    assert "pathname.split" in said  # the server and its segment are the path's
    assert "segment" in said
    assert "innerHTML" not in said
    # Once done, it sends the admin back to the workspace's tab, or has them close this one.
    assert "Return to the workspace's tab" in said
    assert "close this tab" in said
    # In the app's look, from a stylesheet of the same origin, as the policy admits alone.
    assert '<link rel="stylesheet" href="/oauth/callback.css">' in text
    assert "<style" not in text
    assert "style=" not in text
    style = await client.get("/oauth/callback.css")
    assert style.status == 200
    assert style.headers["Content-Type"] == "text/css; charset=utf-8"
    assert style.headers["Cache-Control"] == "no-store"
    assert "style-src 'self'" in style.headers["Content-Security-Policy"]
    assert "--primary: #173448" in await style.text()
    # Its answer is an API route: no session, no callback.
    posted = await client.post(
        "/api/v0/managed/oauth/callback",
        json={"server": "notes", "segment": SEGMENT, "state": "test-state", "code": CODE},
        headers={"Origin": str(client.make_url("/")).rstrip("/")},
    )
    assert posted.status == 401
    assert CODE not in await posted.text()


async def test_without_an_admin_group_the_app_connects_disconnects_and_completes_nothing(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """As a credential (D104): with every user an admin, the app refuses Connect,
    Disconnect and the callback, and says the operator's CLI makes them: the operator pastes
    the address into ``managed connect --wait`` (review L4)."""
    deployment = Deployment(state_dir)
    client = await aiohttp_client(
        create_app(ProjectStore(state_dir, readonly=True), static_dir, login_token=TOKEN)
    )
    assert (
        await client.get("/login", params={"token": TOKEN}, allow_redirects=False)
    ).status == 303
    origin = {"Origin": str(client.make_url("/")).rstrip("/")}
    for route in ("connect", "disconnect"):
        refused = await client.post(
            f"/api/v0/managed/servers/notes/{route}", json={"expected": 0}, headers=origin
        )
        assert refused.status == 403
        said = (await refused.json())["error"]["message"]
        assert "needs an admin group" in said
        assert f"(managed {route})" in said  # the operator's own command, not a credential's
    managed.connect(
        deployment.records, Actor(way="cli", name="andy"), "notes", expected=0,
        origin=managed.recorded_callback(state_dir),
    )  # fmt: skip
    deployment.discovered()
    made = managed.connect(
        deployment.records,
        Actor(way="cli", name="andy"),
        "notes",
        expected=managed.connection(deployment.records, "notes").revision,
        origin=managed.recorded_callback(state_dir),
    )
    assert made.url is not None
    state = parse_qs(urlsplit(made.url).query)["state"][0]
    answer = {"server": "notes", "segment": SEGMENT, "state": state, "code": CODE,
              "iss": REGISTRATION.issuer}  # fmt: skip
    for claim in (False, True):
        refused = await client.post(
            "/api/v0/managed/oauth/callback", json={**answer, "claim": claim}, headers=origin
        )
        assert refused.status == 403
        said = (await refused.json())["error"]["message"]
        assert "needs an admin group" in said
        assert "(managed connect --wait)" in said
    found = managed.connection(deployment.records, "notes").connection
    assert found.step == "signing_in"
    deployment.control.close()


async def test_a_body_that_does_not_read_is_refused_without_repeating_it(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    Deployment(state_dir)
    authentik = Authentik()
    client = await aiohttp_client(
        create_app(
            ProjectStore(state_dir, readonly=True),
            static_dir,
            login_token=TOKEN,
            forward_auth=authentik.verifier(ADMINS),
        )
    )
    origin = {"Origin": str(client.make_url("/")).rstrip("/")}
    admin = {**as_user(authentik.token("carol", (USERS, ADMINS))), **origin}
    for wrong in (
        {"server": "notes", "segment": SEGMENT, "state": "s", "code": CODE, "extra": CODE},
        {"state": "s", "code": CODE},
        {"server": "Not/A/Server", "state": "s", "code": CODE},
    ):
        refused = await client.post("/api/v0/managed/oauth/callback", json=wrong, headers=admin)
        assert refused.status == 400
        assert CODE not in await refused.text()
        assert json.loads(await refused.text())["error"]["kind"] == "invalid_request"
    long = {"server": "notes", "segment": SEGMENT, "state": "s", "code": "x" * 9000}
    assert (
        await client.post("/api/v0/managed/oauth/callback", json=long, headers=admin)
    ).status == 400


def test_over_https_the_binding_is_a_host_cookie() -> None:
    """Review note 1: over HTTPS the binding cookie is ``__Host-``, which a browser keeps
    for this origin alone, with ``Secure`` and ``Path=/``; over plain HTTP (a host's
    loopback) the prefix, which needs ``Secure``, is left off."""
    from types import SimpleNamespace

    from sandbox_science.workspace.proxy import EXPOSURE

    class Reached:
        def __init__(self, secure: bool) -> None:
            self.is_secure = secure

        def seen(self, request: object) -> object:
            return request

        def secure(self, seen: object) -> bool:
            return self.is_secure

    def request(secure: bool) -> Any:
        transport = SimpleNamespace(get_extra_info=lambda _: ("127.0.0.1", 8443))
        return SimpleNamespace(app={EXPOSURE: Reached(secure)}, transport=transport)

    assert managed_routes._binding(request(True)) == "__Host-sandbox_science_oauth-8443"
    assert managed_routes._secure(request(True))
    assert managed_routes._binding(request(False)) == "sandbox_science_oauth-8443"
    assert not managed_routes._secure(request(False))
