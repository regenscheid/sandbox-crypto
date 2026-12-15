# SPDX-License-Identifier: MIT
"""Control's hub for the managed ``oauth`` connections (docs/specs/managed-connectors-and-
skills.md, MC-57, MC-58): a server's new calls paused for a quiet-moment rotation, its
requests in flight counted, its calls refused past an expired connection's token, and a
connection's token refused by its server reported once a minute. Scripted connectors on the
hub's real route, as ``test_confinement_connectors`` has them."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pydantic import JsonValue

from sandbox_science.contracts.oauth import ACCESS_KEY, Discovered, Exchanged
from sandbox_science.orchestrator.confinement.canaries import DirectServerSettings, DirectSettings
from sandbox_science.orchestrator.confinement.connector_calls import (
    ConnectorMcpClient,
    RuntimeConnectorCalls,
)
from sandbox_science.orchestrator.confinement.connector_hub import CONNECTOR_CALLS, TROUBLE_SECONDS
from sandbox_science.orchestrator.confinement.wire import McpAnswer, McpFailure, payload
from sandbox_science.orchestrator.connectors import ConnectorError, Connectors
from sandbox_science.orchestrator.managed import Actor, Server, connections
from sandbox_science.orchestrator.mcp_canaries import LIST_SECONDS
from sandbox_science.orchestrator.mcp_direct import DirectClient
from sandbox_science.policy.openshell import ToolAdmission
from sandbox_science.testing import eventually

from .test_confinement_connectors import (
    RUNS,
    SERVER,
    Control,
    attempt,
    listing_of,
    owner,
    relay,
)
from .test_confinement_connectors import control as control
from .test_managed_connections import ADMIN, BINDING, ORIGIN


async def test_a_paused_servers_new_calls_wait_and_go_on_at_its_end(control: Control) -> None:
    crypto = await control.connect("crypto")
    async with attempt(control.host, "crypto"):
        assert control.hub.pause(SERVER, 60) == 0
        assert control.hub.paused(SERVER)
        waiting = asyncio.create_task(relay(control.host, "crypto"))
        await eventually(lambda: control.clock.sleepers == 1)
        assert crypto.asked == []  # held at control, nothing sent
        assert control.hub.resume(SERVER) == 0
        await asyncio.wait_for(waiting, 10)
        assert len(crypto.asked) == 1


async def test_a_pause_counts_the_calls_in_flight_and_ends_at_its_own_time(
    control: Control,
) -> None:
    crypto = await control.connect("crypto")
    crypto.hold.clear()
    async with attempt(control.host, "crypto"):
        first = asyncio.create_task(relay(control.host, "crypto"))
        await eventually(lambda: len(crypto.asked) == 1)
        # In flight: what the registrar waits for before it rotates.
        assert control.hub.pause(SERVER, 30) == 1
        crypto.hold.set()
        await asyncio.wait_for(first, 10)
        assert control.hub.pause(SERVER, 30) == 0
        # Whatever happens to whoever asked it, the pause ends at its own time.
        waiting = asyncio.create_task(relay(control.host, "crypto"))
        await eventually(lambda: control.clock.sleepers == 1)
        control.clock.advance(31)
        await asyncio.wait_for(waiting, 10)
        assert not control.hub.paused(SERVER)
        assert len(crypto.asked) == 2


async def test_a_call_waits_for_a_pause_within_its_own_wait_and_sends_nothing(
    control: Control,
) -> None:
    crypto = await control.connect("crypto")
    async with attempt(control.host, "crypto"):
        control.hub.pause(SERVER, 90)
        waiting = asyncio.create_task(relay(control.host, "crypto"))
        await eventually(lambda: control.clock.sleepers == 1)
        control.clock.advance(85)
        control.hub.pause(SERVER, 90)  # asked again before its end: it holds on
        control.clock.advance(40)  # past the call's own wait
        with pytest.raises(ConnectorError) as paused:
            await asyncio.wait_for(waiting, 10)
        assert paused.value.kind == "connector_unavailable"
        assert "paused" in paused.value.message
        assert crypto.asked == []


async def test_a_call_that_waited_for_a_slot_waits_for_a_pause_that_began_meanwhile(
    control: Control,
) -> None:
    """A request that passed the pause's check and then waited for a slot of its connector
    checks again before it is sent: the registrar counts only what is in flight."""
    crypto = await control.connect("crypto")
    crypto.hold.clear()
    asked = [listing_of(control, index) for index in range(CONNECTOR_CALLS + 1)]
    await eventually(lambda: len(crypto.asked) == CONNECTOR_CALLS)
    await eventually(lambda: control.clock.sleepers == CONNECTOR_CALLS + 1)
    assert control.hub.pause(SERVER, 60) == CONNECTOR_CALLS
    crypto.hold.set()
    await asyncio.wait_for(asyncio.gather(*asked[:CONNECTOR_CALLS]), 10)
    await asyncio.sleep(0.2)
    assert len(crypto.asked) == CONNECTOR_CALLS  # the last waits for the pause's end
    assert control.hub.pause(SERVER, 60) == 0
    control.hub.resume(SERVER)
    await asyncio.wait_for(asked[-1], 10)
    assert len(crypto.asked) == CONNECTOR_CALLS + 1


async def test_a_paused_servers_listing_waits_for_the_pause_as_a_call_does(
    control: Control,
) -> None:
    """Review L3: a canary's or the user's listing of a paused server waits for the pause,
    within its own bound, with nothing sent; past it, it is unavailable, as a call is."""
    crypto = await control.connect("crypto")
    control.hub.pause(SERVER, 60)
    waiting = asyncio.create_task(control.hub.list_tools("crypto", SERVER))
    await eventually(lambda: control.clock.sleepers == 1)
    assert crypto.listed == []  # held at control
    control.hub.resume(SERVER)
    found = await asyncio.wait_for(waiting, 10)
    assert (found.status, crypto.listed) == ("listed", [SERVER])
    control.hub.pause(SERVER, 90)
    waiting = asyncio.create_task(control.hub.list_tools("crypto", SERVER))
    await eventually(lambda: control.clock.sleepers == 1)
    control.clock.advance(LIST_SECONDS + 1)
    found = await asyncio.wait_for(waiting, 10)
    assert (found.status, found.error_kind) == ("unavailable", "connector_unavailable")
    assert crypto.listed == [SERVER]


async def test_an_expired_connections_server_has_no_call_relayed(control: Control) -> None:
    crypto = await control.connect("crypto")
    control.hub.closed = lambda server: "reconnect_needed: expired" if server == SERVER else None
    async with attempt(control.host, "crypto"):
        with pytest.raises(ConnectorError) as closed:
            await relay(control.host, "crypto")
        assert closed.value.kind == "reconnect_needed"
        assert "nothing was sent" in closed.value.message
    listed = await control.hub.list_tools("crypto", SERVER)
    assert (listed.status, listed.error_kind) == ("unavailable", "reconnect_needed")
    assert crypto.asked == []
    assert crypto.listed == []


async def test_a_refusal_of_the_token_is_reported_once_a_minute(control: Control) -> None:
    crypto = await control.connect("crypto")
    told: list[tuple[str, str, str, tuple[str, ...]]] = []
    control.hub.trouble = lambda *seen: told.append(seen)

    async def refused(asked: dict[str, Any]) -> JsonValue:
        failure = McpFailure(
            kind="insufficient_scope", message="needs notes:write", scopes=("notes:write",)
        )
        return payload(McpAnswer(failure=failure))

    crypto.answer = refused
    for index in range(3):
        answer = await asyncio.wait_for(called(control, index), 10)
        assert answer.failure is not None
        assert answer.failure.kind == "insufficient_scope"
    await eventually(lambda: len(told) == 1)
    assert told == [("crypto", SERVER, "insufficient_scope", ("notes:write",))]
    control.clock.advance(TROUBLE_SECONDS)
    await asyncio.wait_for(called(control, 4), 10)
    await eventually(lambda: len(told) == 2)


def called(control: Control, index: int) -> asyncio.Task[McpAnswer]:
    """A call of crypto's attempt ``index``, asked of the hub."""
    return asyncio.create_task(
        control.hub.request(
            "crypto",
            f"cap-{index:048x}",
            owner("crypto"),
            lambda: None,
            server=SERVER,
            method="tools/call",
            params={"name": "write_note", "arguments": {}},
            session="s-1",
            run=None,
            call=f"call-{index}",
        )
    )


@dataclass
class Upstream:
    """A server behind OAuth: ``write_note`` is refused 403 ``insufficient_scope`` until the
    connection is granted ``notes:write``; every call it is asked is counted."""

    granted: bool = False
    calls: list[str] = field(default_factory=list[str])
    bearers: set[str] = field(default_factory=set[str])

    async def handle(self, request: web.Request) -> web.Response:
        self.bearers.add(request.headers.get("Authorization", ""))
        message = json.loads(await request.text())
        method, ident = message.get("method"), message.get("id")
        if ident is None:
            return web.Response(status=202)
        if method == "initialize":
            result: dict[str, Any] = {"protocolVersion": "2025-11-25", "capabilities": {}}
            answer = {"jsonrpc": "2.0", "id": ident, "result": result}
            return web.json_response(answer, headers={"Mcp-Session-Id": "s"})
        if method == "tools/list":
            tools = [{"name": "write_note", "inputSchema": {"type": "object"}}]
            return web.json_response({"jsonrpc": "2.0", "id": ident, "result": {"tools": tools}})
        self.calls.append(message["params"]["name"])
        if not self.granted:
            said = 'Bearer error="insufficient_scope", scope="notes:read notes:write"'
            return web.json_response(
                {"error": "insufficient_scope"}, status=403, headers={"WWW-Authenticate": said}
            )
        done = {"content": [{"type": "text", "text": "written"}]}
        return web.json_response({"jsonrpc": "2.0", "id": ident, "result": done})


async def test_a_call_refused_for_a_scope_is_scope_needed_until_a_reconnect_grants_it_f18(
    control: Control, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F18: the call fails ``insufficient_scope`` and is not retried; the connection is
    ``scope_needed`` with the scopes the server asked; once an admin reconnects with them,
    the call goes through."""
    monkeypatch.setenv(ACCESS_KEY, f"openshell:resolve:env:v1:{ACCESS_KEY}")
    upstream = Upstream()
    app = web.Application()
    app.router.add_post("/mcp", upstream.handle)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    store = connected_store(tmp_path)

    def trouble(project: str, server: str, kind: str, scopes: tuple[str, ...]) -> None:
        connections.trouble(store.control, project, server, cast(Any, kind), scopes)

    control.hub.trouble = trouble
    crypto = await control.connect("crypto")
    settings = DirectSettings(
        project="crypto",
        servers={
            SERVER: DirectServerSettings(
                url=str(server.make_url("/mcp")),
                credentials={"Authorization": ACCESS_KEY},
                tools=ToolAdmission(allow=("write_note",)),
                scheme="Bearer",
            )
        },
    )
    calls = RuntimeConnectorCalls(settings, crypto.channel)
    crypto.answer = lambda asked: calls.request(cast(JsonValue, asked))
    try:
        async with attempt(control.host, "crypto"):
            found = Connectors(
                ConnectorMcpClient(control.host, "crypto"), [SERVER], session="s-1", run=RUNS[0]
            )
            await found.load()
            text, record = await found.call("write_note", {})
            assert record["error"] == "insufficient_scope"
            assert "notes:write" in text
            assert upstream.calls == ["write_note"]  # not retried
            await eventually(lambda: store.connection().connection.state == "scope_needed")
            assert store.connection().connection.wanted == ("notes:write",)
            # An admin reconnects, ticking the scope the call was refused for (MC-58); the
            # new grant has it.
            _, query = store.attempt(scopes=("notes:write",))
            assert query["scope"].split() == ["notes:write", "notes:read"]
            store.called_back(query, ("notes:read", "notes:write"))
            assert store.connection().connection.state == "connected"
            upstream.granted = True
            text, record = await found.call("write_note", {})
            assert "error" not in record
            assert upstream.calls == ["write_note", "write_note"]
    finally:
        await calls.close()
        await server.close()
        store.control.close()
    # Only the placeholder ever left the connector, as a bearer token.
    assert upstream.bearers == {f"Bearer openshell:resolve:env:v1:{ACCESS_KEY}"}


def connected_store(tmp_path: Path) -> Any:
    """A control store whose server ``SERVER`` is connected, granted ``notes:read``."""
    from .test_managed_connections import REGISTRATION, Store

    class Connected(Store):
        def __init__(self, path: Path) -> None:
            super().__init__(path)
            self.records.add(
                Actor(way="cli", name="andy"),
                "server",
                SERVER,
                Server(url="https://mcp.example.test/mcp", auth="oauth"),
            )

        def connection(self) -> Any:
            return connections.connection(self.records, SERVER)

        def attempt(self, scopes: tuple[str, ...] = ()) -> Any:
            made = connections.connect(
                self.records, ADMIN, SERVER, expected=self.connection().revision,
                origin=ORIGIN, scopes=scopes, binding=BINDING,
            )  # fmt: skip
            self.last = made
            return made, {k: v[0] for k, v in parse_qs(urlsplit(made.url or "").query).items()}

        def called_back(self, query: dict[str, str], scopes: tuple[str, ...]) -> None:
            connections.callback(
                self.records, ADMIN, query["state"], server=SERVER, binding=BINDING,
                code="test-secret-code-1", iss=REGISTRATION.issuer,
            )  # fmt: skip
            (job,) = connections.jobs(self.records).exchange
            said = Exchanged(
                attempt=job.attempt, outcome="connected", scopes=scopes, refresh=self.grant()
            )
            connections.report(self.records, SERVER, said)

    store = Connected(tmp_path)
    made = connections.connect(
        store.records, ADMIN, SERVER, expected=0, origin=ORIGIN, binding=BINDING
    )
    discovery = made.shown.connection.discovery
    assert discovery is not None
    registration = REGISTRATION.model_copy(
        update={"redirect_uri": made.shown.connection.redirect_uri}
    )
    connections.report(
        store.records,
        SERVER,
        Discovered(write=discovery, outcome="registered", registration=registration),
    )
    _, query = store.attempt()
    store.called_back(query, ("notes:read",))
    return store


@pytest.mark.parametrize(
    ("status", "headers", "body", "kind"),
    [
        (401, {"WWW-Authenticate": 'Bearer error="invalid_token"'}, {}, "unauthorized"),
        (
            403,
            {"WWW-Authenticate": 'Bearer error="insufficient_scope", scope="a b"'},
            {},
            "insufficient_scope",
        ),
        # OpenShell's own refusal names no challenge: it is the platform's word, as before.
        (403, {}, {"error": "policy_denied", "detail": "x"}, "policy_denied"),
    ],
)
async def test_a_refused_token_fails_the_call_once_as_the_servers_word(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    headers: dict[str, str],
    body: dict[str, str],
    kind: str,
) -> None:
    """MC-58: a 401, or a 403 whose challenge says ``insufficient_scope``, is the server's
    refusal of the token, which made no call: not retried, and not an unknown effect."""
    monkeypatch.setenv(ACCESS_KEY, f"openshell:resolve:env:v1:{ACCESS_KEY}")
    seen: list[str] = []

    async def handle(request: web.Request) -> web.Response:
        message = json.loads(await request.text())
        if message.get("method") == "initialize":
            result = {"protocolVersion": "2025-11-25", "capabilities": {}}
            return web.json_response({"jsonrpc": "2.0", "id": message["id"], "result": result})
        if "id" not in message:
            return web.Response(status=202)
        seen.append(message["method"])
        return web.json_response(body, status=status, headers=headers)

    app = web.Application()
    app.router.add_post("/mcp", handle)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    servers = {
        SERVER: DirectServerSettings(
            url=str(server.make_url("/mcp")),
            credentials={"Authorization": ACCESS_KEY},
            scheme="Bearer",
        ).server()
    }
    client = DirectClient(servers, project="crypto")
    try:
        with pytest.raises(ConnectorError) as refused:
            await client.request(
                SERVER, "tools/call", {"name": "write_note", "arguments": {}}, session="s-1"
            )
    finally:
        await client.close()
        await server.close()
    assert refused.value.kind == kind
    assert seen == ["tools/call"]
    if kind == "insufficient_scope":
        assert refused.value.data == {"scopes": ["a", "b"]}


async def test_the_client_opens_a_new_connection_when_its_pooled_one_was_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lab F21, correction 3: a rotation's apply closes the idle keep-alive connections that
    carried the token; the connectors' client then opens a new one for its next request,
    rather than failing on the closed one (the quiet-moment rotation holds calls 15 s past
    the closing, so the close has been seen)."""
    monkeypatch.setenv(ACCESS_KEY, f"openshell:resolve:env:v1:{ACCESS_KEY}")
    peers: list[object] = []

    async def handle(request: web.Request) -> web.Response:
        transport = request.transport
        peers.append(transport.get_extra_info("peername") if transport else None)
        message = json.loads(await request.text())
        if message.get("method") == "initialize":
            result = {"protocolVersion": "2025-11-25", "capabilities": {}}
            return web.json_response({"jsonrpc": "2.0", "id": message["id"], "result": result})
        if "id" not in message:
            return web.Response(status=202)
        if transport is not None and not closing:
            # The connection is closed under the client once idle, as the proxy closes one
            # that carried a token when a sandbox applies a rotation.
            closing.append(asyncio.get_running_loop().call_later(0.2, transport.close))
        done = {"content": [{"type": "text", "text": "done"}]}
        return web.json_response({"jsonrpc": "2.0", "id": message["id"], "result": done})

    closing: list[asyncio.TimerHandle] = []
    app = web.Application()
    app.router.add_post("/mcp", handle)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    servers = {
        SERVER: DirectServerSettings(
            url=str(server.make_url("/mcp")),
            credentials={"Authorization": ACCESS_KEY},
            scheme="Bearer",
        ).server()
    }
    client = DirectClient(servers, project="crypto")
    params = {"name": "read_note", "arguments": {}}
    try:
        await client.request(SERVER, "tools/call", params, session="s-1")
        kept = len(set(map(str, peers)))
        await asyncio.sleep(0.5)  # closed under the client, idle
        found = await client.request(SERVER, "tools/call", params, session="s-1")
    finally:
        await client.close()
        await server.close()
    assert found["content"] == [{"type": "text", "text": "done"}]
    assert len(set(map(str, peers))) == kept + 1  # a new connection, not the closed one
