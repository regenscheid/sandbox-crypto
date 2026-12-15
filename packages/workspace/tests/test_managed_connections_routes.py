# SPDX-License-Identifier: MIT
"""The server side of the app's connections of ``oauth`` servers
(docs/specs/managed-connectors-and-skills.md, MC-42, MC-52, MC-54, MC-55, MC-59; fixture
F17): an admin's Connect answers the authorization URL, and the CLI's prints it; the
callback page needs no session and echoes nothing; its answer is taken only in an admin's
session, once; the connection is every user's to read; Connect and Disconnect need an
admin group."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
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
from sandbox_science.workspace.app import create_app

from .authentik_support import ADMINS, USERS, Authentik, as_user
from .test_reviews import TOKEN

pytestmark = pytest.mark.asyncio
ClientFactory = Callable[..., Awaitable[TestClient[Any, Any]]]
CALLBACK = "https://ws.example.test/oauth/callback"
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


async def test_an_admins_connect_answers_the_url_and_the_callback_is_an_admins_once(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F17: the callback in a member's session is refused, an admin's connects, and the
    reused state is refused; the events name who began and who completed."""
    caplog.set_level(logging.DEBUG)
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
    admin = {**as_user(authentik.token("carol", (USERS, ADMINS))), **origin}
    dave = {**as_user(authentik.token("dave", (USERS, ADMINS))), **origin}
    url = "/api/v0/managed/servers/notes/connect"
    assert (await client.post(url, json={"expected": 0}, headers=member)).status == 403
    first = await client.post(url, json={"expected": 0}, headers=admin)
    assert first.status == 200
    made = await first.json()
    assert (made["connection"]["step"], made["authorization_url"]) == ("discovering", None)
    deployment.discovered()
    shown = await (await client.get("/api/v0/managed/connections", headers=member)).json()
    ((found),) = shown["connections"]
    assert found["connection"]["step"] == "ready"
    second = await client.post(url, json={"expected": found["revision"]}, headers=admin)
    attempt = await second.json()
    query = {k: v[0] for k, v in parse_qs(urlsplit(attempt["authorization_url"]).query).items()}
    assert (query["redirect_uri"], query["code_challenge_method"]) == (CALLBACK, "S256")
    state = query["state"]
    # What the callback page posts, in a member's session first.
    answer = {"state": state, "code": CODE, "iss": REGISTRATION.issuer}
    callback = "/api/v0/managed/oauth/callback"
    refused = await client.post(callback, json=answer, headers=member)
    assert refused.status == 403
    taken = await client.post(callback, json=answer, headers=dave)
    assert taken.status == 200
    assert await taken.json() == {"server": "notes", "state": "connecting"}
    again = await client.post(callback, json=answer, headers=admin)
    assert again.status == 409
    for answered in (refused, taken, again):
        assert CODE not in await answered.text()
    # The connection, read by a member: never its URL, state or code.
    read = await (
        await client.get("/api/v0/managed/servers/notes/connection", headers=member)
    ).text()
    for value in (state, CODE, attempt["authorization_url"]):
        assert value not in read
    events = deployment.records.events(name="notes")
    done = [(e.operation, e.actor.name) for e in events if e.outcome == "done"]
    assert ("connect", "authentik:carol") in done
    assert ("callback", "authentik:dave") in done
    refusals = [
        e.actor.name for e in events if e.operation == "callback" and e.outcome == "refused"
    ]
    assert refusals == ["authentik:carol", "authentik:bob"]  # newest first
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert CODE not in logged
    assert state not in logged
    deployment.control.close()


async def test_the_callback_of_an_attempt_the_cli_began_is_an_admins_once(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """F17: ``managed connect notes`` from the CLI, whose URL's callback arrives in a
    member's session, then an admin's, then again: the member's is refused, the admin's
    connects, the reused state is refused, and the events name who began and who
    completed."""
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
    url = json.loads(out)["authorization_url"]
    assert url in err
    state = parse_qs(urlsplit(url).query)["state"][0]
    answer = {"state": state, "code": CODE, "iss": REGISTRATION.issuer}
    callback = "/api/v0/managed/oauth/callback"
    assert (await client.post(callback, json=answer, headers=member)).status == 403
    taken = await client.post(callback, json=answer, headers=admin)
    assert taken.status == 200
    assert (await client.post(callback, json=answer, headers=admin)).status == 409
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
    deployment.control.close()


async def test_the_callback_page_needs_no_session_and_echoes_nothing(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """A cross-site redirect carries no SameSite=Strict cookie: the page is outside /api/
    and holds nothing of the address; it posts the answer from the same origin."""
    Deployment(state_dir)
    client = await aiohttp_client(
        create_app(ProjectStore(state_dir, readonly=True), static_dir, login_token=TOKEN)
    )
    page = await client.get("/oauth/callback", params={"code": CODE, "state": "test-state"})
    assert page.status == 200
    text = await page.text()
    assert CODE not in text
    assert "test-state" not in text
    assert page.headers["Cache-Control"] == "no-store"
    assert "script-src 'self'" in page.headers["Content-Security-Policy"]
    assert page.headers["Referrer-Policy"] == "no-referrer"
    script = await client.get("/oauth/callback.js")
    assert script.status == 200
    assert "replaceState" in await script.text()
    # Its answer is an API route: no session, no callback.
    posted = await client.post(
        "/api/v0/managed/oauth/callback",
        json={"state": "test-state", "code": CODE},
        headers={"Origin": str(client.make_url("/")).rstrip("/")},
    )
    assert posted.status == 401
    assert CODE not in await posted.text()


async def test_without_an_admin_group_the_app_connects_and_disconnects_nothing(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """As a credential (D104): with every user an admin, the app refuses Connect and
    Disconnect and says the operator's CLI makes them; the operator's own session completes
    a callback the CLI began."""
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
        assert "needs an admin group" in (await refused.json())["error"]["message"]
    managed.connect(
        deployment.records, Actor(way="cli", name="andy"), "notes", expected=0, callback=CALLBACK
    )
    deployment.discovered()
    made = managed.connect(
        deployment.records,
        Actor(way="cli", name="andy"),
        "notes",
        expected=managed.connection(deployment.records, "notes").revision,
        callback=managed.recorded_callback(state_dir),
    )
    assert made.url is not None
    state = parse_qs(urlsplit(made.url).query)["state"][0]
    answer = {"state": state, "code": CODE, "iss": REGISTRATION.issuer}
    taken = await client.post("/api/v0/managed/oauth/callback", json=answer, headers=origin)
    assert taken.status == 200
    found = managed.connection(deployment.records, "notes").connection
    assert found.step == "exchanging"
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
    wrong = {"state": "s", "code": CODE, "extra": CODE}
    refused = await client.post("/api/v0/managed/oauth/callback", json=wrong, headers=admin)
    assert refused.status == 400
    assert CODE not in await refused.text()
    long = {"state": "s", "code": "x" * 9000}
    assert (
        await client.post("/api/v0/managed/oauth/callback", json=long, headers=admin)
    ).status == 400
    assert json.loads(await refused.text())["error"]["kind"] == "invalid_request"
