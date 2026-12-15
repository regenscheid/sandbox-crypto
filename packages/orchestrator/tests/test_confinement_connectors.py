# SPDX-License-Identifier: MIT
"""Connector sandboxes' connections to control (docs/specs/connector-sandboxes.md, CS-9 to
CS-14, fixtures F1 to F6): each project's connector connects to control's connector
listener with its project's registered token; the host relays an attempt's MCP requests
only to the connector of the attempt's project, each naming a relay of that connection;
and a connector's callbacks are taken only for its own relays in flight.

Most connectors here are scripted WebSocket peers on the hub's real ``/connector`` route
over the real transport, and the host is the real ``HostLoops``. The last fixtures run the
real control service, and the real connector process (``confinement.connector``) through a
fake OpenShell in front of the real policy middleware. Every token is synthetic."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import itertools
import json
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.client_exceptions import ClientConnectionResetError
from aiohttp.test_utils import TestClient, TestServer, unused_port
from pydantic import JsonValue, ValidationError

from sandbox_science.contracts.worker import PROTOCOL_HEADER, PROTOCOL_VERSION
from sandbox_science.event_store import EventStore
from sandbox_science.orchestrator.confinement import connector_hub
from sandbox_science.orchestrator.confinement.canaries import DirectServerSettings
from sandbox_science.orchestrator.confinement.connector import ConnectorSettings, serve
from sandbox_science.orchestrator.confinement.connector_access import (
    LEFT_OUT,
    NOT_CONFIGURED,
    ConnectorAccess,
)
from sandbox_science.orchestrator.confinement.connector_calls import ConnectorMcpClient
from sandbox_science.orchestrator.confinement.connector_hub import (
    CONNECTOR_CALLS,
    CONNECTOR_HEADER,
    CONNECTOR_WAIT,
    HANDSHAKE_SECONDS,
    MAX_REGISTRATION_BYTES,
    RELAY_SECONDS,
    ConnectorHub,
    read_registration,
)
from sandbox_science.orchestrator.confinement.host import HostLoops
from sandbox_science.orchestrator.confinement.listings import WorkerListings
from sandbox_science.orchestrator.confinement.server import (
    ConnectorAccessSettings,
    ControlSettings,
    DirectAccessSettings,
    create_app,
)
from sandbox_science.orchestrator.confinement.transport import (
    CONTROL_HEADER,
    CONTROL_PROTOCOL,
    Capability,
    Channel,
    Reply,
    Request,
    TransportError,
)
from sandbox_science.orchestrator.confinement.wire import (
    BinaryResult,
    ConnectorHello,
    ListingReportReply,
    ListingReportRequest,
    McpAnswer,
    McpFailure,
    RequestConfirmation,
    ToolsListed,
    payload,
)
from sandbox_science.orchestrator.connectors import (
    ConnectorError,
    Connectors,
    connection_lost,
    connection_unreached,
)
from sandbox_science.orchestrator.continuity.records import CURRENT, Ownership
from sandbox_science.orchestrator.effects import UnknownEffectError
from sandbox_science.orchestrator.mcp_canaries import LIST_SECONDS
from sandbox_science.orchestrator.mcp_direct import HeldCall, RequestCheck, parameters_digest
from sandbox_science.policy import HardFloor, PoolCeiling
from sandbox_science.policy.openshell import (
    AgentMcpTarget,
    AnyOf,
    compile_agent_mcp,
    tool_admission,
)
from sandbox_science.policy_middleware.cli import _read_records
from sandbox_science.policy_middleware.evaluator import HttpRequestFacts, PolicyMiddleware
from sandbox_science.policy_middleware.events import StoreSink
from sandbox_science.policy_middleware.mcp import ToolListings
from sandbox_science.policy_middleware.store import PolicyStore
from sandbox_science.testing import FakeClock, eventually

from .managed_support import assign, managed
from .test_mcp_direct import PLACEHOLDER, ROOT, WITHHELD, Gateway, mcp_server
from .test_mcp_direct import READ_TOOL as READ_TOOL
from .test_mcp_direct import SERVER as SERVER
from .test_mcp_direct import events as events

REVISION = "a" * 40
PROJECTS = ("crypto", "lattice")
TOKENS = {project: f"test-secret-connector-{project}-" + "0" * 24 for project in PROJECTS}
NEXT, LAST = "test-secret-connector-next-" + "0" * 24, "test-secret-connector-last-" + "0" * 24
RUNS = ("20261128T120000000000Z-main", "20261128T120000000001Z-main")
RUNTIME = "test-secret-runtime-capability-0123456789abcdef"
WORKER = "test-secret-worker-capability-0123456789abcdef"
DIGEST = "0" * 64
PNG = base64.b64decode("iVBORw0KGgo=")
CALLBACKS = (
    Capability.CONFIRM_REQUEST,
    Capability.REPORT_MCP_LISTING,
    Capability.PUBLISH_MCP_BINARY,
)


def register(
    path: Path,
    token: str | None,
    servers: tuple[str, ...] = (SERVER,),
    policy: str | None = None,
) -> None:
    """The owner's registration of a project's connector, a private file holding the
    token's SHA-256 (CS-10), and the policy revision it was made under, replaced in one
    step as the owner replaces it."""
    digest = hashlib.sha256(token.encode()).hexdigest() if token is not None else None
    written = path.with_name(f".{path.name}.tmp")
    found = {"token_sha256": digest, "servers": list(servers) if token else [], "policy": policy}
    written.write_text(json.dumps(found))
    written.chmod(0o600)
    written.replace(path)


def owner(project: str, run: str = RUNS[0]) -> Ownership:
    return Ownership(project=project, session="s-1", work=run, run=run, epoch=1)


@dataclass
class Checks:
    """The worker's word as the hub and the host ask it: the held calls it was asked to
    confirm, and the listing reports, with the project control named for each."""

    confirmed: list[tuple[int, HeldCall]] = field(default_factory=list[tuple[int, HeldCall]])
    reports: list[tuple[str, str, str | None, str | None]] = field(
        default_factory=list[tuple[str, str, str | None, str | None]]
    )
    sources: list[tuple[str, str | None]] = field(default_factory=list[tuple[str, str | None]])
    """Whose client control named for each report, and the policy revision it named."""

    async def __call__(self, request: int, reason: str, call: HeldCall) -> bool:
        self.confirmed.append((request, call))
        return True

    async def report(
        self,
        value: ListingReportRequest,
        project: str,
        session: str | None,
        run: str | None,
        *,
        reporter: str,
        policy: str | None = None,
    ) -> ListingReportReply:
        self.reports.append((value.server, project, session, run))
        self.sources.append((reporter, policy))
        return ListingReportReply(drifted=False)


WRITE_TOOL = "firecrawl-mcp_firecrawl_monitor_create"
"""A tool the connectors list beside ``READ_TOOL``, which is not a read."""


def answered(project: str, asked: dict[str, Any]) -> JsonValue:
    """A connector's answer: its tools listed, or the call made, said by its project."""
    if asked["method"] == "tools/list":
        result: dict[str, JsonValue] = {
            "tools": [
                {"name": name, "inputSchema": {"type": "object"}}
                for name in (READ_TOOL, WRITE_TOOL)
            ]
        }
    else:
        text = f"{project} ran {asked['params']['name']}"
        result = {"content": [{"type": "text", "text": text}]}
    return payload(McpAnswer(result=result))


class Connector:
    """A scripted connector on the hub's ``/connector`` route: every request it is sent,
    held while ``hold`` is clear, then answered by ``answer`` or as its project."""

    def __init__(self, project: str, socket: aiohttp.ClientWebSocketResponse) -> None:
        self.project, self.socket = project, socket
        self.asked: list[dict[str, Any]] = []
        self.released: list[str] = []
        self.listed: list[str] = []
        """The servers it was asked to list for a canary or a check (``list_mcp_tools``)."""
        self.hold = asyncio.Event()
        self.hold.set()
        self.answer: Callable[[dict[str, Any]], Awaitable[JsonValue]] | None = None
        self.channel = Channel(socket.send_str, self._handle)
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            async for frame in self.socket:
                if frame.type is aiohttp.WSMsgType.TEXT:
                    await self.channel.receive(frame.data)
        finally:
            await self.channel.close()

    async def _handle(self, kind: Capability, value: JsonValue) -> JsonValue:
        if kind is Capability.MCP_RELEASE:
            self.released.append(cast(dict[str, str], value)["attempt"])
            return None
        if kind is Capability.LIST_MCP_TOOLS:
            self.listed.append(cast(dict[str, str], value)["server"])
            return payload(ToolsListed(status="listed", tool_count=2, digest=DIGEST))
        if kind is not Capability.MCP_REQUEST:
            raise TransportError("denied", "a connector serves MCP requests only")
        asked = cast(dict[str, Any], value)
        self.asked.append(asked)
        await self.hold.wait()
        if self.answer is not None:
            return await self.answer(asked)
        return answered(self.project, asked)

    async def call(self, kind: Capability, value: JsonValue) -> JsonValue:
        return await self.channel.request(kind, value, timeout=10)

    async def hello(
        self,
        *,
        project: str | None = None,
        image: str = REVISION,
        servers: tuple[str, ...] = (SERVER,),
    ) -> JsonValue:
        hello = ConnectorHello(
            image_revision=image, project=project or self.project, servers=servers
        )
        return await self.call(Capability.HANDSHAKE, payload(hello))

    def queries(self) -> list[str]:
        return [asked["params"]["arguments"]["query"] for asked in self.asked]

    @property
    def closed(self) -> bool:
        """Its connection is closed, by either side."""
        return self.socket.closed

    async def close(self) -> None:
        # Its held requests are answered first: its channel's close waits for them.
        self.hold.set()
        await self.socket.close()
        with contextlib.suppress(asyncio.CancelledError, TransportError, aiohttp.ClientError):
            await asyncio.wait_for(self.reader, 10)


async def open_connector(
    session: aiohttp.ClientSession,
    url: str,
    project: str,
    *,
    token: str | None = None,
    header: str | None = None,
    protocol: int = CONTROL_PROTOCOL,
) -> Connector:
    """A connection to control's connector listener at ``url``, as ``project``'s."""
    socket = await session.ws_connect(
        url,
        headers={
            "Authorization": "Bearer " + (token if token is not None else TOKENS[project]),
            CONTROL_HEADER: str(protocol),
            CONNECTOR_HEADER: header if header is not None else project,
        },
    )
    return Connector(project, socket)


@dataclass
class Control:
    """Control's side: the hub and its listener on a fake clock, the host, and the runtime's
    channel to the host."""

    hub: ConnectorHub
    host: HostLoops
    clock: FakeClock
    url: str
    files: dict[str, Path]
    checks: Checks
    runtime: Channel
    session: aiohttp.ClientSession
    connectors: list[Connector] = field(default_factory=list[Connector])

    async def connect(self, project: str, *, hello: bool = True, **options: Any) -> Connector:
        connector = await open_connector(self.session, self.url, project, **options)
        self.connectors.append(connector)
        if hello:
            await connector.hello()
        return connector

    async def refused(self, project: str, **options: Any) -> int:
        """The status a connection is refused with."""
        with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
            await self.connect(project, hello=False, **options)
        return refused.value.status


@pytest_asyncio.fixture
async def control(tmp_path: Path) -> AsyncIterator[Control]:
    files = {project: tmp_path / f"{project}.connector.json" for project in PROJECTS}
    for project, path in files.items():
        register(path, TOKENS[project])
    checks, clock = Checks(), FakeClock()
    hub = ConnectorHub(
        files,
        image_revision=REVISION,
        requests=checks,
        listings=cast(WorkerListings, checks),
        clock=clock,
    )
    listener = web.Application()
    listener.router.add_get("/connector", hub.accept)
    server = TestServer(listener, host="127.0.0.1")
    await server.start_server()
    found: list[Control] = []

    async def host_side(kind: Capability, value: JsonValue) -> JsonValue:
        return await found[0].host.capability(kind, value)

    async def runtime_side(kind: Capability, value: JsonValue) -> JsonValue:
        raise TransportError("denied", "this runtime makes no MCP request")

    host_channel = Channel(lambda text: runtime_channel.receive(text), host_side)
    runtime_channel = Channel(lambda text: host_channel.receive(text), runtime_side)
    host = HostLoops(
        host_channel,
        frozenset(PROJECTS),
        requests=checks,
        listings=cast(WorkerListings, checks),
        hub=hub,
    )
    session = aiohttp.ClientSession()
    url = str(server.make_url("/connector"))
    found.append(Control(hub, host, clock, url, files, checks, runtime_channel, session))
    try:
        yield found[0]
    finally:
        for connector in found[0].connectors:
            await connector.close()
        await hub.close()
        await session.close()
        await runtime_channel.close()
        await host_channel.close()
        await server.close()


@asynccontextmanager
async def attempt(host: HostLoops, project: str, run: str = RUNS[0]) -> AsyncIterator[Any]:
    """An attempt of ``project`` the host holds, its state as preparation leaves it while
    the run's toolbox calls, with the binary items it was asked to publish."""
    token = CURRENT.set(owner(project, run))
    try:
        async with host.model_scope():
            identity = host.model_capability()
            published: list[dict[str, Any]] = []

            async def publish(value: JsonValue, *, source: str = "runtime") -> JsonValue:
                published.append(cast(dict[str, Any], value) | {"source": source})
                return {"kept": True}

            state = SimpleNamespace(
                identity=identity,
                owner=owner(project, run),
                intent=None,
                tool=None,
                relaying=None,
                confirmed={},
                published=published,
                publish=publish,
                closing=False,
                unsent=None,
                sent=0,
            )

            def sending() -> None:
                state.sent += 1  # the frames of its calls' requests the hub wrote
                state.unsent = None

            state.sending = sending
            host.attempts[identity] = cast(Any, state)
            try:
                yield state
            finally:
                host.attempts.pop(identity, None)
    finally:
        CURRENT.reset(token)


def calling(state: Any, call: str) -> None:
    """The attempt's toolbox is calling a connector tool under the model's ``call``."""
    state.intent = SimpleNamespace(call=SimpleNamespace(id=call, name=READ_TOOL))


async def relay(
    host: HostLoops,
    project: str,
    *,
    method: str = "tools/call",
    query: str = "SNOVA",
    run: str = RUNS[0],
) -> dict[str, Any]:
    """One request of the current attempt's connectors, through its project's client."""
    params: dict[str, object] = (
        {"name": READ_TOOL, "arguments": {"query": query}} if method == "tools/call" else {}
    )
    client = ConnectorMcpClient(host, project)
    return await client.request(SERVER, method, params, session="s-1", run=run)


def confirmation(relayed: str, request: int = 5, query: str = "SNOVA") -> JsonValue:
    params = {"name": READ_TOOL, "arguments": {"query": query}}
    return payload(
        RequestConfirmation(
            attempt=relayed,
            request=request,
            reason="approval_required",
            server=SERVER,
            method="tools/call",
            tool=READ_TOOL,
            arguments=parameters_digest(params),
        )
    )


def listing(relayed: str | None, server: str = SERVER) -> JsonValue:
    return payload(ListingReportRequest(attempt=relayed, server=server, tools=(), listing=DIGEST))


def binary(relayed: str, call: str) -> JsonValue:
    data = base64.b64encode(PNG).decode()
    sha = hashlib.sha256(PNG).hexdigest()
    return payload(
        BinaryResult(attempt=relayed, call=call, mime="image/png", sha256=sha, data_b64=data)
    )


def callbacks(relayed: str, call: str = "call-7") -> Iterator[tuple[Capability, JsonValue]]:
    yield Capability.CONFIRM_REQUEST, confirmation(relayed)
    yield Capability.REPORT_MCP_LISTING, listing(relayed)
    yield Capability.PUBLISH_MCP_BINARY, binary(relayed, call)


async def denied(connector: Connector, kind: Capability, value: JsonValue) -> str:
    with pytest.raises(TransportError) as refused:
        await connector.call(kind, value)
    return refused.value.kind


async def test_each_attempts_requests_reach_only_its_own_projects_connector(
    control: Control,
) -> None:
    """F1: an attempt of each project calls, interleaved; each request reaches its own
    project's connector only, and each answer its own attempt."""
    connectors = {project: await control.connect(project) for project in PROJECTS}
    for connector in connectors.values():
        connector.hold.clear()

    async def run(project: str, run: str) -> list[dict[str, Any]]:
        async with attempt(control.host, project, run):
            return list(
                await asyncio.gather(
                    *(relay(control.host, project, query=project, run=run) for _ in range(2))
                )
            )

    runs = [
        asyncio.create_task(run(project, RUNS[index])) for index, project in enumerate(PROJECTS)
    ]
    await eventually(lambda: all(len(connector.asked) == 2 for connector in connectors.values()))
    for connector in connectors.values():
        connector.hold.set()
    answers = await asyncio.wait_for(asyncio.gather(*runs), 10)
    for index, project in enumerate(PROJECTS):
        connector = connectors[project]
        assert connector.queries() == [project, project]
        assert {asked["run"] for asked in connector.asked} == {RUNS[index]}
        assert [answer["content"][0]["text"] for answer in answers[index]] == [
            f"{project} ran {READ_TOOL}"
        ] * 2
    relays = [{asked["attempt"] for asked in connector.asked} for connector in connectors.values()]
    assert all(len(found) == 1 for found in relays)
    assert relays[0] != relays[1]


async def test_a_connector_cannot_name_another_projects_relay(control: Control) -> None:
    """F3: lattice's connector names crypto's relay in flight in every callback; each is
    refused, and nothing is confirmed, reported or kept for crypto until crypto's own
    connector names it."""
    crypto, lattice = await control.connect("crypto"), await control.connect("lattice")
    crypto.hold.clear()
    async with attempt(control.host, "crypto") as state:
        calling(state, "call-7")
        call = asyncio.create_task(relay(control.host, "crypto"))
        await eventually(lambda: crypto.asked)
        relayed = crypto.asked[0]["attempt"]
        for kind, value in callbacks(relayed):
            assert await denied(lattice, kind, value) == "denied"
        assert (control.checks.confirmed, control.checks.reports) == ([], [])
        assert (state.confirmed, state.published) == ({}, [])
        for kind, value in callbacks(relayed):
            await crypto.call(kind, value)
        ((request, held),) = control.checks.confirmed
        assert (request, held.project) == (5, "crypto")
        assert state.confirmed[5] == HeldCall(
            "crypto", SERVER, "tools/call", READ_TOOL, held.arguments
        )
        assert control.checks.reports == [(SERVER, "crypto", "s-1", RUNS[0])]
        assert [item["call"] for item in state.published] == ["call-7"]
        crypto.hold.set()
        await asyncio.wait_for(call, 10)


@pytest.mark.parametrize("mismatch", ["project", "image", "servers", "superseded"])
async def test_a_handshake_names_its_tokens_project_image_and_servers(
    control: Control, mismatch: str
) -> None:
    """F4: a connection with crypto's token must say it is crypto's connector, of control's
    image, serving the servers registered for crypto, under the token still registered."""
    crypto = await control.connect("crypto", hello=False)
    hello = {
        "project": partial(crypto.hello, project="lattice"),
        "image": partial(crypto.hello, image="b" * 40),
        "servers": partial(crypto.hello, servers=(SERVER, "papers")),
        "superseded": crypto.hello,
    }[mismatch]
    if mismatch == "superseded":
        register(control.files["crypto"], NEXT)
    with pytest.raises(TransportError) as refused:
        await hello()
    assert refused.value.kind == ("denied" if mismatch == "superseded" else "conflict")
    assert control.hub.current("crypto") is None
    # Nothing but the handshake is taken before it.
    for kind in CALLBACKS:
        assert await denied(crypto, kind, listing(None)) == "denied"


async def test_a_connection_needs_its_projects_current_token(control: Control) -> None:
    """CS-9: a connection names its project and presents that project's current token;
    anything else is 404, and a second connection with the current token 409."""
    assert await control.refused("crypto", header="lattice") == 404
    assert await control.refused("crypto", header="unknown") == 404
    assert await control.refused("crypto", token="test-secret-not-registered-" + "0" * 24) == 404
    assert await control.refused("crypto", protocol=12) == 422
    first = await control.connect("crypto")
    assert await control.refused("crypto") == 409
    # A project that gets no server is registered with no token: nothing connects for it.
    register(control.files["lattice"], None, ())
    assert await control.refused("lattice") == 404
    # A registration control cannot take refuses its project's connections.
    control.files["lattice"].write_text(
        json.dumps({"token": TOKENS["lattice"], "servers": [SERVER]})
    )
    control.files["lattice"].chmod(0o644)
    assert await control.refused("lattice") == 404
    assert not first.closed


def test_a_registration_control_cannot_take_is_none(tmp_path: Path) -> None:
    path = tmp_path / "crypto.connector.json"
    assert read_registration(path) is None
    register(path, TOKENS["crypto"])
    found = read_registration(path)
    assert found is not None
    digest = hashlib.sha256(TOKENS["crypto"].encode()).hexdigest()
    assert (found.token_sha256, found.servers) == (digest, (SERVER,))
    assert found.presented(hashlib.sha256(TOKENS["crypto"].encode()).digest())
    assert not found.presented(hashlib.sha256(TOKENS["lattice"].encode()).digest())
    linked = tmp_path / "linked.json"
    linked.symlink_to(path)
    assert read_registration(linked) is None
    path.chmod(0o640)
    assert read_registration(path) is None
    path.chmod(0o600)
    for body in (
        {"token_sha256": digest, "servers": []},
        {"token_sha256": None, "servers": [SERVER]},
        {"token_sha256": "short", "servers": [SERVER]},
        {"token_sha256": digest.upper(), "servers": [SERVER]},
        {"token": TOKENS["crypto"], "servers": [SERVER]},  # never the token itself
        {"token_sha256": digest, "servers": [SERVER], "project": "lattice"},
    ):
        path.write_text(json.dumps(body))
        assert read_registration(path) is None, body
    path.write_text(" " * (MAX_REGISTRATION_BYTES + 1))
    assert read_registration(path) is None


async def test_a_relayed_request_names_a_relay_never_the_attempt_or_a_project(
    control: Control,
) -> None:
    """F5: what a connector reads of a request: a relay of its own connection, one per
    attempt, never the attempt's capability, nor any project."""
    crypto = await control.connect("crypto")
    async with attempt(control.host, "crypto", RUNS[0]) as first:
        await relay(control.host, "crypto", method="tools/list", run=RUNS[0])
        await relay(control.host, "crypto", run=RUNS[0])
    async with attempt(control.host, "crypto", RUNS[1]) as second:
        await relay(control.host, "crypto", run=RUNS[1])
    one, two, three = crypto.asked
    assert set(one) == {"attempt", "call", "server", "method", "params", "session", "run"}
    assert one["attempt"] == two["attempt"] != three["attempt"]
    for asked in (one, three):
        assert asked["attempt"].startswith("relay-")
        assert len(asked["attempt"]) == 54
    said = json.dumps(crypto.asked)
    assert first.identity not in said
    assert second.identity not in said
    assert '"crypto"' not in said
    assert "project" not in said
    # Each attempt's relay is released as it ends.
    await eventually(lambda: crypto.released == [one["attempt"], three["attempt"]])


async def test_a_superseded_connector_finishes_its_call_and_takes_no_new_one(
    control: Control,
) -> None:
    """F6: crypto's token is superseded while its connector has a call in flight. A new
    call waits for the next connector and goes out on it; the old connection takes its
    call's callbacks and reply, then closes; its token opens no connection again."""
    old = await control.connect("crypto")
    old.hold.clear()
    async with attempt(control.host, "crypto") as state:
        first = asyncio.create_task(relay(control.host, "crypto", query="first"))
        await eventually(lambda: old.asked)
        register(control.files["crypto"], NEXT)
        second = asyncio.create_task(relay(control.host, "crypto", query="second"))
        # The first call's bound, the old connection's drain, and the second's wait.
        await eventually(lambda: control.clock.sleepers == 3)
        assert old.queries() == ["first"]
        assert not second.done()
        new = await control.connect("crypto", token=NEXT)
        await asyncio.wait_for(second, 10)
        assert new.queries() == ["second"]
        assert old.queries() == ["first"]
        await old.call(
            Capability.CONFIRM_REQUEST, confirmation(old.asked[0]["attempt"], 9, "first")
        )
        assert set(state.confirmed) == {9}
        assert not old.closed
        old.hold.set()
        answer = await asyncio.wait_for(first, 10)
        assert answer["content"][0]["text"] == f"crypto ran {READ_TOOL}"
        await eventually(lambda: old.closed)
    # An orphaned process holding the old token gets no connection, and no relay.
    assert await control.refused("crypto") == 404
    assert await control.refused("crypto", token=NEXT) == 409


async def test_a_call_unanswered_at_relay_seconds_is_no_usable_answer(control: Control) -> None:
    """F6: past ``RELAY_SECONDS`` a call's effect is unknown; a listing's is none."""
    crypto = await control.connect("crypto")
    crypto.hold.clear()
    async with attempt(control.host, "crypto"):
        for sent, (method, kind) in enumerate(
            (("tools/call", "no_usable_answer"), ("tools/list", "unavailable")), start=1
        ):
            task = asyncio.create_task(relay(control.host, "crypto", method=method))
            await eventually(
                partial(
                    lambda sent: len(crypto.asked) == sent and control.clock.sleepers == 1, sent
                )
            )
            control.clock.advance(RELAY_SECONDS)
            with pytest.raises(ConnectorError) as lost:
                await asyncio.wait_for(task, 10)
            assert lost.value.kind == kind
    crypto.hold.set()


async def test_a_superseded_connection_closes_at_its_drain_bound(control: Control) -> None:
    """A superseded connection keeps its call in flight at most ``drain`` seconds: then it
    is closed, and the call is ``connector_lost``."""
    control.hub.drain = 60.0
    old = await control.connect("crypto")
    old.hold.clear()
    async with attempt(control.host, "crypto"):
        call = asyncio.create_task(relay(control.host, "crypto"))
        await eventually(lambda: old.asked and control.clock.sleepers == 1)
        register(control.files["crypto"], NEXT)
        assert control.hub.current("crypto") is None
        await eventually(lambda: control.clock.sleepers == 2)
        control.clock.advance(60.0)
        with pytest.raises(ConnectorError) as lost:
            await asyncio.wait_for(call, 10)
        assert lost.value.kind == "connector_lost"
        await eventually(lambda: old.closed)


async def test_an_unregistered_projects_idle_connection_closes_without_a_call(
    control: Control,
) -> None:
    """The owner's unregister (the fence) supersedes the project's connection at once: an
    idle one closes then, without waiting for a call, a canary or a check to ask for the
    project's connection, so that its owner's retirement of it ends at once."""
    connector = await control.connect("crypto")
    other = await control.connect("lattice")
    control.files["crypto"].unlink()  # what control's unregister leaves
    control.hub.fence("crypto")  # and what it then does
    await eventually(lambda: connector.closed, timeout=5.0, describe="its close")
    assert not other.closed
    assert control.hub.current("lattice") is not None


async def test_an_unregistered_projects_connection_closes_at_once_on_a_call(
    control: Control,
) -> None:
    """Without the fence's own look, the next look at the project's connection supersedes
    it: a call's, a canary's or a check's."""
    connector = await control.connect("crypto")
    control.files["crypto"].unlink()
    assert control.hub.current("crypto") is None
    await eventually(lambda: connector.closed, timeout=5.0, describe="its close")


async def test_a_fenced_connection_keeps_its_call_in_flight_until_it_ends(
    control: Control,
) -> None:
    """CS-30: the fence takes no relay in flight away: a call the connector holds when its
    project is unregistered finishes on that connection, which closes once it has."""
    connector = await control.connect("crypto")
    connector.hold.clear()
    async with attempt(control.host, "crypto"):
        call = asyncio.create_task(relay(control.host, "crypto"))
        await eventually(lambda: connector.asked)
        control.files["crypto"].unlink()
        control.hub.fence("crypto")
        assert not connector.closed
        connector.hold.set()
        await asyncio.wait_for(call, 10)
        await eventually(lambda: connector.closed, timeout=5.0, describe="its close")


async def test_a_registration_superseded_again_while_an_older_connection_drains(
    control: Control,
) -> None:
    """Two superseded connections drain at once, each taking its own reply; a new call goes
    to the current one; neither older token opens a connection again."""
    first = await control.connect("crypto")
    first.hold.clear()
    async with attempt(control.host, "crypto"):
        one = asyncio.create_task(relay(control.host, "crypto", query="one"))
        await eventually(lambda: first.asked)
        register(control.files["crypto"], NEXT)
        second = await control.connect("crypto", token=NEXT)
        second.hold.clear()
        two = asyncio.create_task(relay(control.host, "crypto", query="two"))
        await eventually(lambda: second.asked)
        register(control.files["crypto"], LAST)
        third = await control.connect("crypto", token=LAST)
        await asyncio.wait_for(relay(control.host, "crypto", query="three"), 10)
        assert [c.queries() for c in (first, second, third)] == [["one"], ["two"], ["three"]]
        second.hold.set()
        await asyncio.wait_for(two, 10)
        await eventually(lambda: second.closed)
        assert not first.closed
        first.hold.set()
        await asyncio.wait_for(one, 10)
        await eventually(lambda: first.closed)
        assert not third.closed
    for token in (TOKENS["crypto"], NEXT):
        assert await control.refused("crypto", token=token) == 404


async def test_an_orphaned_process_with_a_superseded_token_gets_no_connection(
    control: Control,
) -> None:
    """KRB-11: every attach registers a new token first, so a process that outlived its
    exec is fenced: its connection closes, and its token opens none."""
    orphan = await control.connect("crypto")
    register(control.files["crypto"], NEXT)
    assert control.hub.current("crypto") is None
    await eventually(lambda: orphan.closed)
    assert await control.refused("crypto") == 404
    await control.connect("crypto", token=NEXT)
    assert control.hub.current("crypto") is not None


async def test_the_runtime_naming_its_own_live_attempt_in_a_connector_callback_is_refused(
    control: Control,
) -> None:
    """F2 with the runtime's own identity: inside a live attempt whose toolbox is calling a
    connector tool, the runtime sends each connector callback naming that very attempt.
    Each is refused, and nothing is confirmed, published or reported (CS-12)."""
    async with attempt(control.host, "crypto") as state:
        calling(state, "call-7")
        for kind, value in callbacks(state.identity):
            with pytest.raises(TransportError) as refused:
                await control.runtime.request(kind, value, timeout=10)
            assert refused.value.kind == "denied", kind
        assert (control.checks.confirmed, control.checks.reports, state.published) == ([], [], [])


@pytest.mark.parametrize(
    "kind", [kind for kind in Capability if kind not in (Capability.HANDSHAKE, *CALLBACKS)]
)
async def test_the_connector_channel_refuses_every_runtime_capability(
    control: Control, kind: Capability
) -> None:
    crypto = await control.connect("crypto")
    assert await denied(crypto, kind, {"attempt": "cap-" + "0" * 48}) == "denied"
    with pytest.raises(TransportError) as again:
        await crypto.hello()
    assert again.value.kind == "conflict"


async def test_a_connector_request_goes_out_only_for_an_attempt_of_its_project(
    control: Control,
) -> None:
    """CS-13: the client takes the attempt from the host's own context, and nothing is sent
    unless the attempt's durable owner is of the client's project."""
    connectors = [await control.connect(project) for project in PROJECTS]
    with pytest.raises(ConnectorError) as missing:
        await relay(control.host, "crypto")
    assert missing.value.kind == "denied"
    async with attempt(control.host, "lattice"):
        with pytest.raises(ConnectorError) as other:
            await relay(control.host, "crypto")
        assert other.value.kind == "denied"
    unbound = CURRENT.set(owner("crypto"))
    try:
        with pytest.raises(ConnectorError) as revoked:
            await relay(control.host, "crypto")
        assert revoked.value.kind == "denied"
    finally:
        CURRENT.reset(unbound)
    with pytest.raises(ConnectorError) as refused:
        await control.hub.request(
            "crypto",
            "cap-" + "1" * 48,
            owner("lattice"),
            lambda: None,
            server=SERVER,
            method="tools/list",
            params={},
            session="s-1",
            run=None,
            call=None,
        )
    assert refused.value.kind == "denied"
    assert [connector.asked for connector in connectors] == [[], []]


async def test_callbacks_for_an_ended_attempt_or_a_relay_not_in_flight_are_refused(
    control: Control,
) -> None:
    crypto = await control.connect("crypto")
    async with attempt(control.host, "crypto") as state:
        calling(state, "call-7")
        await relay(control.host, "crypto")
        relayed = crypto.asked[0]["attempt"]
        # Its call answered, the relay carries nothing in flight.
        for kind, value in callbacks(relayed):
            assert await denied(crypto, kind, value) == "denied"
        crypto.hold.clear()
        call = asyncio.create_task(relay(control.host, "crypto"))
        await eventually(lambda: len(crypto.asked) == 2)
    # The attempt ended with its call in flight: its relay is released at once.
    await eventually(lambda: crypto.released == [relayed])
    for kind, value in callbacks(relayed):
        assert await denied(crypto, kind, value) == "denied"
    assert (control.checks.confirmed, control.checks.reports, state.published) == ([], [], [])
    crypto.hold.set()
    await asyncio.wait_for(call, 10)


async def test_a_binary_item_is_taken_only_for_the_call_its_relay_carries(
    control: Control,
) -> None:
    crypto = await control.connect("crypto")
    crypto.hold.clear()
    async with attempt(control.host, "crypto") as state:
        listed = asyncio.create_task(relay(control.host, "crypto", method="tools/list"))
        await eventually(lambda: crypto.asked)
        relayed = crypto.asked[0]["attempt"]
        # A listing carries no call: no binary item is taken for it.
        assert await denied(crypto, Capability.PUBLISH_MCP_BINARY, binary(relayed, "call-7")) == (
            "denied"
        )
        crypto.hold.set()
        await asyncio.wait_for(listed, 10)
        crypto.hold.clear()
        calling(state, "call-7")
        called = asyncio.create_task(relay(control.host, "crypto"))
        await eventually(lambda: len(crypto.asked) == 2)
        assert crypto.asked[1]["call"] == "call-7"
        other = binary(relayed, "call-8")
        assert await denied(crypto, Capability.PUBLISH_MCP_BINARY, other) == "denied"
        assert state.published == []
        await crypto.call(Capability.PUBLISH_MCP_BINARY, binary(relayed, "call-7"))
        # Taken as the connector's, which the host's record and publication name.
        assert [(item["call"], item["source"]) for item in state.published] == [
            ("call-7", "connector")
        ]
        crypto.hold.set()
        await asyncio.wait_for(called, 10)


async def test_a_hold_is_taken_only_once_confirmed_on_its_relay_for_this_call(
    control: Control,
) -> None:
    """A held call's failure names its request only when its own connector confirmed it,
    on the call's relay, for the very call relayed; otherwise it is the server's error."""
    crypto = await control.connect("crypto")
    confirm: list[str] = []

    async def held(asked: dict[str, Any]) -> JsonValue:
        if confirm:
            await crypto.call(
                Capability.CONFIRM_REQUEST, confirmation(asked["attempt"], 5, confirm[0])
            )
        failure = McpFailure(kind="approval_required", message="waits", request=5)
        return payload(McpAnswer(failure=failure))

    crypto.answer = held
    async with attempt(control.host, "crypto"):
        with pytest.raises(ConnectorError) as unconfirmed:
            await relay(control.host, "crypto")
        assert unconfirmed.value.kind == "server_error"
        confirm.append("another call's arguments")
        with pytest.raises(ConnectorError) as elsewhere:
            await relay(control.host, "crypto")
        assert elsewhere.value.kind == "server_error"
        confirm[0] = "SNOVA"
        with pytest.raises(ConnectorError) as waits:
            await relay(control.host, "crypto")
        assert (waits.value.kind, waits.value.data) == ("approval_required", {"request": 5})


def listing_of(control: Control, index: int) -> asyncio.Task[McpAnswer]:
    """A listing of crypto's attempt ``index``, asked of the hub."""
    return asyncio.create_task(
        control.hub.request(
            "crypto",
            f"cap-{index:048x}",
            owner("crypto"),
            lambda: None,
            server=SERVER,
            method="tools/list",
            params={},
            session="s-1",
            run=None,
            call=None,
        )
    )


async def test_a_connector_is_sent_at_most_connector_calls_requests_at_once(
    control: Control,
) -> None:
    """CS-14: another request waits for a slot within ``CONNECTOR_WAIT``, and past it fails
    with nothing sent."""
    crypto = await control.connect("crypto")
    crypto.hold.clear()
    ask = partial(listing_of, control)

    asked = [ask(index) for index in range(CONNECTOR_CALLS + 1)]
    await eventually(lambda: len(crypto.asked) == CONNECTOR_CALLS)
    await eventually(lambda: control.clock.sleepers == CONNECTOR_CALLS + 1)
    assert len(crypto.asked) == CONNECTOR_CALLS
    crypto.hold.set()
    await asyncio.wait_for(asyncio.gather(*asked), 10)
    assert len(crypto.asked) == CONNECTOR_CALLS + 1
    crypto.hold.clear()
    asked = [ask(index) for index in range(CONNECTOR_CALLS + 1)]
    await eventually(lambda: len(crypto.asked) == 2 * CONNECTOR_CALLS + 1)
    await eventually(lambda: control.clock.sleepers == CONNECTOR_CALLS + 1)
    control.clock.advance(CONNECTOR_WAIT)
    with pytest.raises(ConnectorError) as busy:
        await asyncio.wait_for(asked[-1], 10)
    assert busy.value.kind == "connector_unavailable"
    crypto.hold.set()
    await asyncio.wait_for(asyncio.gather(*asked[:-1]), 10)
    assert len(crypto.asked) == 2 * CONNECTOR_CALLS + 1


async def test_a_request_waiting_for_a_slot_of_a_superseded_connection_goes_to_the_next(
    control: Control,
) -> None:
    """A request that waited for a slot of a connection whose token was superseded meanwhile
    is never sent on it, even when a slot frees before anything else reads the registration
    and before the next connector connects: it waits for that connector (CS-10, CS-29)."""
    old = await control.connect("crypto")
    old.hold.clear()
    asked = [listing_of(control, index) for index in range(CONNECTOR_CALLS + 1)]
    await eventually(lambda: len(old.asked) == CONNECTOR_CALLS)
    await eventually(lambda: control.clock.sleepers == CONNECTOR_CALLS + 1)
    register(control.files["crypto"], NEXT)
    old.hold.set()
    await asyncio.wait_for(asyncio.gather(*asked[:CONNECTOR_CALLS]), 10)
    assert len(old.asked) == CONNECTOR_CALLS
    new = await control.connect("crypto", token=NEXT)
    await asyncio.wait_for(asked[-1], 10)
    assert (len(old.asked), len(new.asked)) == (CONNECTOR_CALLS, 1)
    await eventually(lambda: old.closed)


async def test_a_request_has_one_deadline_for_its_connector_and_a_slot_of_it(
    control: Control,
) -> None:
    """A request waits for its project's connector and a slot of it within one
    ``CONNECTOR_WAIT``, a wait for the next connector after a supersession included."""
    old = await control.connect("crypto")
    old.hold.clear()
    asked = [listing_of(control, index) for index in range(CONNECTOR_CALLS + 1)]
    await eventually(lambda: len(old.asked) == CONNECTOR_CALLS)
    await eventually(lambda: control.clock.sleepers == CONNECTOR_CALLS + 1)
    control.clock.advance(CONNECTOR_WAIT - 10)  # most of its wait, for a slot
    register(control.files["crypto"], NEXT)
    old.hold.set()
    await asyncio.wait_for(asyncio.gather(*asked[:CONNECTOR_CALLS]), 10)
    await eventually(lambda: control.clock.sleepers == 1)  # waiting for the next connector
    control.clock.advance(10)  # what is left of the same wait
    with pytest.raises(ConnectorError) as late:
        await asyncio.wait_for(asked[-1], 10)
    assert late.value.kind == "connector_unavailable"
    assert connection_unreached(late.value)
    assert not connection_lost(late.value)
    assert len(old.asked) == CONNECTOR_CALLS


async def test_a_request_whose_frame_was_written_before_its_write_failed_may_have_been_made(
    control: Control,
) -> None:
    """A write that fails once the transport took the frame, as a drain after it can, left
    the request with the connector: a call is ``connector_lost``, an unknown effect, never
    "nothing was sent" (aiohttp's ``WebSocketWriter.send_frame``)."""
    crypto = await control.connect("crypto")
    link = control.hub.current("crypto")
    assert link is not None
    writer = link.socket._writer  # the server side's real writer
    assert writer is not None
    protocol = writer.protocol
    lost: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    lost.set_exception(ClientConnectionResetError("Connection lost"))
    limit = writer._limit
    writer._limit, protocol._paused, protocol._drain_waiter = 0, True, lost
    try:
        async with attempt(control.host, "crypto"):
            with pytest.raises(ConnectorError) as error:
                await relay(control.host, "crypto", query="spend")
        await eventually(lambda: crypto.queries() == ["spend"])
    finally:
        writer._limit, protocol._paused, protocol._drain_waiter = limit, False, None
    assert error.value.kind == "connector_lost"
    assert connection_lost(error.value)
    assert "may have been made" in error.value.message


async def test_a_request_whose_connection_closed_before_its_frame_was_written_was_not_sent(
    control: Control,
) -> None:
    """A request the hub found no open connection for before it wrote its frame was not
    sent: one that waited for a slot of a connection that closed meanwhile waits for the
    project's next connector, and fails, unsent, once its wait runs out."""
    old = await control.connect("crypto")
    old.hold.clear()
    asked = [listing_of(control, index) for index in range(CONNECTOR_CALLS + 1)]
    await eventually(lambda: len(old.asked) == CONNECTOR_CALLS)
    await eventually(lambda: control.clock.sleepers == CONNECTOR_CALLS + 1)
    await old.socket.close()
    sent = await asyncio.gather(*asked[:CONNECTOR_CALLS], return_exceptions=True)
    assert all(isinstance(item, ConnectorError) and connection_lost(item) for item in sent)
    await eventually(lambda: control.clock.sleepers == 1)
    control.clock.advance(CONNECTOR_WAIT)
    with pytest.raises(ConnectorError) as unsent:
        await asyncio.wait_for(asked[-1], 10)
    assert (unsent.value.kind, connection_unreached(unsent.value)) == (
        "connector_unavailable",
        True,
    )
    assert not connection_lost(unsent.value)
    assert len(old.asked) == CONNECTOR_CALLS


async def test_a_request_for_a_server_its_connector_does_not_serve_is_not_sent(
    control: Control,
) -> None:
    crypto = await control.connect("crypto")
    with pytest.raises(ConnectorError) as refused:
        await control.hub.request(
            "crypto", "cap-" + "1" * 48, owner("crypto"), lambda: None, server="papers",
            method="tools/list", params={}, session="s-1", run=None, call=None,
        )  # fmt: skip
    assert refused.value.kind == "undeclared_server"
    assert crypto.asked == []


async def test_two_projects_registered_with_one_token_get_no_connection(
    control: Control,
) -> None:
    """Neither connection could be told apart from the other's: both are refused."""
    register(control.files["lattice"], TOKENS["crypto"])
    assert await control.refused("crypto") == 404
    assert await control.refused("lattice", token=TOKENS["crypto"]) == 404
    register(control.files["lattice"], TOKENS["lattice"])
    await control.connect("crypto")
    await control.connect("lattice")


async def test_a_request_fails_at_once_while_control_stops(control: Control) -> None:
    """A request, a read sent once more included, fails at once during control's stop,
    rather than waiting for a connector that will not come."""
    control.hub._closing = True
    try:
        with pytest.raises(ConnectorError) as stopping:
            await asyncio.wait_for(listing_of(control, 1), 5)
    finally:
        control.hub._closing = False
    assert stopping.value.kind == "connector_unavailable"
    assert connection_unreached(stopping.value)
    assert control.clock.sleepers == 0


async def test_a_connection_that_never_makes_its_handshake_is_closed(control: Control) -> None:
    """Review of C4, a nit: a connection holding its project's token that does not make its
    handshake within ``HANDSHAKE_SECONDS`` is closed, so it holds no socket of control's."""
    slow = await control.connect("crypto", hello=False)
    await eventually(lambda: control.clock.sleepers >= 1)
    control.clock.advance(HANDSHAKE_SECONDS)
    await eventually(lambda: slow.closed)
    assert control.hub.current("crypto") is None
    await control.connect("crypto")  # the token connects again, and handshakes


async def test_a_busy_connector_is_said_busy_to_a_listing_not_slow(control: Control) -> None:
    """A canary's or a check's listing finds every slot of its connector taken: busy, after
    its wait for one, which its own listing bound leaves out."""
    crypto = await control.connect("crypto")
    crypto.hold.clear()
    asked = [listing_of(control, index) for index in range(CONNECTOR_CALLS)]
    await eventually(lambda: len(crypto.asked) == CONNECTOR_CALLS)
    listing = asyncio.create_task(control.hub.list_tools("crypto", SERVER))
    await eventually(lambda: control.clock.sleepers == CONNECTOR_CALLS + 1)
    control.clock.advance(LIST_SECONDS)
    found = await asyncio.wait_for(listing, 10)
    assert (found.status, found.error_kind) == ("unavailable", "connector_busy")
    assert crypto.listed == []
    crypto.hold.set()
    await asyncio.wait_for(asyncio.gather(*asked), 10)


def free_slots(control: Control) -> int:
    """How many of crypto's current connection's slots no request holds."""
    link = control.hub.current("crypto")
    assert link is not None
    return link.slots._value


async def test_a_call_stopped_while_it_waits_for_a_slot_keeps_none(control: Control) -> None:
    """CS-14: the run's Stop abandons a call that waits for a slot of its project's busy
    connector (``Prepared.abandon`` cancels the host's handler of the call, whose relay
    waits in the hub). Its wait takes no slot: once the connector's other requests end,
    ``CONNECTOR_CALLS`` of them reach it at once again."""
    crypto = await control.connect("crypto")
    crypto.hold.clear()
    busy = [listing_of(control, index) for index in range(CONNECTOR_CALLS)]
    await eventually(lambda: len(crypto.asked) == CONNECTOR_CALLS)
    async with attempt(control.host, "crypto") as state:
        calling(state, "call-stopped")
        stopped = asyncio.create_task(relay(control.host, "crypto", query="stopped"))
        await eventually(lambda: control.clock.sleepers == CONNECTOR_CALLS + 1)
        stopped.cancel()  # the Stop
        with pytest.raises(asyncio.CancelledError):
            await stopped
    crypto.hold.set()
    await asyncio.wait_for(asyncio.gather(*busy), 10)
    assert [asked for asked in crypto.asked if asked["method"] == "tools/call"] == []
    assert free_slots(control) == CONNECTOR_CALLS
    crypto.hold.clear()
    again = [listing_of(control, 100 + index) for index in range(CONNECTOR_CALLS)]
    try:
        await eventually(lambda: len(crypto.asked) == 2 * CONNECTOR_CALLS, timeout=3)
    finally:
        crypto.hold.set()
        await asyncio.wait_for(asyncio.gather(*again), 10)


async def test_a_listing_past_its_bound_while_it_waits_for_a_slot_keeps_none(
    control: Control,
) -> None:
    """The same wait cut off by a run's own listing bound (``Connectors.list_seconds``,
    here 0.2 s), with no Stop: the listing fails, and its wait holds no slot once the
    connector's other requests end."""
    crypto = await control.connect("crypto")
    crypto.hold.clear()
    busy = [listing_of(control, index) for index in range(CONNECTOR_CALLS)]
    await eventually(lambda: len(crypto.asked) == CONNECTOR_CALLS)
    async with attempt(control.host, "crypto"):
        found = Connectors(
            ConnectorMcpClient(control.host, "crypto"),
            [SERVER],
            session="s-1",
            run=RUNS[0],
            list_seconds=0.2,
        )
        await found.load()
        assert SERVER in found.failed, found.failed
    crypto.hold.set()
    await asyncio.wait_for(asyncio.gather(*busy), 10)
    await eventually(lambda: free_slots(control) == CONNECTOR_CALLS, timeout=2)
    assert len(crypto.asked) == CONNECTOR_CALLS  # the listing was never sent


@pytest.mark.parametrize("ends", ["one relay", "the last relay"])
async def test_a_listing_that_waited_for_a_slot_is_never_sent_on_a_fenced_connection(
    control: Control, ends: str
) -> None:
    """A canary's or a check's listing waits for a slot of its project's busy connector,
    and the project is fenced meanwhile: it is not sent on that connection, which only
    drains (CS-30), whether a slot frees while the connection drains its other relays or
    the connection closes as its last relay ends. Nothing was sent: the connector is
    unavailable, never lost."""
    crypto = await control.connect("crypto")
    gates = [asyncio.Event() for _ in range(CONNECTOR_CALLS)]

    async def gated(asked: dict[str, Any]) -> JsonValue:
        position = next(index for index, seen in enumerate(crypto.asked) if seen is asked)
        await gates[position].wait()
        return answered(crypto.project, asked)

    crypto.answer = gated
    asked = [listing_of(control, index) for index in range(CONNECTOR_CALLS)]
    await eventually(lambda: len(crypto.asked) == CONNECTOR_CALLS)
    listing = asyncio.create_task(control.hub.list_tools("crypto", SERVER))
    await eventually(lambda: control.clock.sleepers == CONNECTOR_CALLS + 1)
    control.files["crypto"].unlink()  # what control's unregister leaves
    control.hub.fence("crypto")  # and what it then does
    try:
        for gate in gates if ends == "the last relay" else gates[:1]:
            gate.set()
        found = await asyncio.wait_for(listing, 10)
        assert crypto.listed == []
        assert (found.status, found.error_kind) == ("unavailable", "connector_unavailable")
    finally:
        for gate in gates:
            gate.set()
        await asyncio.wait_for(asyncio.gather(*asked), 10)


async def test_a_listing_whose_write_failed_once_its_frame_was_taken_is_lost(
    control: Control,
) -> None:
    """A canary's or a check's listing whose write fails once the transport took its frame,
    as a drain after it can, is ``connector_lost``: a status, as every failure of a listing
    is, never an error of the route or the canary loop."""
    await control.connect("crypto")
    link = control.hub.current("crypto")
    assert link is not None
    writer = link.socket._writer
    assert writer is not None
    protocol = writer.protocol
    lost: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    lost.set_exception(ClientConnectionResetError("Connection lost"))
    limit = writer._limit
    writer._limit, protocol._paused, protocol._drain_waiter = 0, True, lost
    try:
        found = await asyncio.wait_for(control.hub.list_tools("crypto", SERVER), 10)
    finally:
        writer._limit, protocol._paused, protocol._drain_waiter = limit, False, None
    assert (found.status, found.error_kind) == ("unavailable", "connector_lost")
    assert free_slots(control) == CONNECTOR_CALLS


async def test_a_request_waits_once_for_its_projects_connector(control: Control) -> None:
    """CS-34: a request waits for its project's connector within ``CONNECTOR_WAIT``; past
    it, it fails with nothing sent, and later ones fail at once until it connects."""
    async with attempt(control.host, "crypto"):
        waiting = asyncio.create_task(relay(control.host, "crypto"))
        await eventually(lambda: control.clock.sleepers == 1)
        crypto = await control.connect("crypto")
        await asyncio.wait_for(waiting, 10)
        await crypto.close()
        await eventually(lambda: control.hub.current("crypto") is None)
        waiting = asyncio.create_task(relay(control.host, "crypto"))
        await eventually(lambda: control.clock.sleepers == 1)
        control.clock.advance(CONNECTOR_WAIT)
        with pytest.raises(ConnectorError) as down:
            await asyncio.wait_for(waiting, 10)
        assert down.value.kind == "connector_unavailable"
        with pytest.raises(ConnectorError) as again:
            await asyncio.wait_for(relay(control.host, "crypto"), 5)
        assert again.value.kind == "connector_unavailable"
        crypto = await control.connect("crypto")
        await asyncio.wait_for(relay(control.host, "crypto"), 10)
        assert len(crypto.asked) == 1


async def test_a_lost_connection_leaves_a_calls_effect_unknown(control: Control) -> None:
    crypto = await control.connect("crypto")
    async with attempt(control.host, "crypto"):
        found = Connectors(
            ConnectorMcpClient(control.host, "crypto"), [SERVER], session="s-1", run=RUNS[0]
        )
        await found.load()
        assert READ_TOOL in found.tools
        crypto.hold.clear()
        call = asyncio.create_task(found.call(READ_TOOL, {"query": "SNOVA"}))
        await eventually(lambda: len(crypto.asked) == 2)
        await crypto.socket.close()
        with pytest.raises(UnknownEffectError) as lost:
            await asyncio.wait_for(call, 10)
        assert lost.value.kind == "connector_lost"


@pytest.mark.parametrize(
    ("method", "kind"), [("tools/call", "no_usable_answer"), ("tools/list", "unavailable")]
)
async def test_an_answer_that_is_not_one_is_a_lost_answer_for_a_call(
    control: Control, method: str, kind: str
) -> None:
    crypto = await control.connect("crypto")

    async def malformed(asked: dict[str, Any]) -> JsonValue:
        return {"result": None, "failure": None}

    crypto.answer = malformed
    async with attempt(control.host, "crypto"):
        with pytest.raises(ConnectorError) as error:
            await relay(control.host, "crypto", method=method)
    assert error.value.kind == kind


async def test_a_connectors_own_listing_report_is_bound_to_its_project(control: Control) -> None:
    """A canary's or a check's listing names no relay: it is the connection's project's, of
    a server registered for it only, listed by its connector, with the policy revision of
    the registration whose token the connection holds (round 2, low 3 and note 3). A run's,
    through a relay, is the connector's too and names no revision; nor does one from a
    connection whose registration names another token now."""
    revision = "sha256:" + "4" * 64
    register(control.files["crypto"], TOKENS["crypto"], policy=revision)
    crypto = await control.connect("crypto")
    await crypto.call(Capability.REPORT_MCP_LISTING, listing(None))
    assert control.checks.reports == [(SERVER, "crypto", None, None)]
    assert control.checks.sources == [("connector", revision)]
    assert await denied(crypto, Capability.REPORT_MCP_LISTING, listing(None, "papers")) == "denied"
    crypto.hold.clear()
    async with attempt(control.host, "crypto") as state:
        calling(state, "call-8")
        call = asyncio.create_task(relay(control.host, "crypto"))
        await eventually(lambda: crypto.asked)
        await crypto.call(Capability.REPORT_MCP_LISTING, listing(crypto.asked[0]["attempt"]))
        crypto.hold.set()
        await asyncio.wait_for(call, 10)
    assert control.checks.reports[-1] == (SERVER, "crypto", "s-1", RUNS[0])
    register(control.files["crypto"], "test-secret-crypto-connector-next", policy=revision)
    await crypto.call(Capability.REPORT_MCP_LISTING, listing(None))
    assert control.checks.sources == [
        ("connector", revision), ("connector", None), ("connector", None)
    ]  # fmt: skip


async def test_a_control_restart_ends_every_relay_in_flight(
    control: Control, tmp_path: Path
) -> None:
    """CS-31: control stops with a call in flight: the call's effect is unknown, the
    connector's connection ends, and the next control knows no relay of the last one's."""
    crypto = await control.connect("crypto")
    async with attempt(control.host, "crypto"):
        crypto.hold.clear()
        call = asyncio.create_task(relay(control.host, "crypto"))
        await eventually(lambda: crypto.asked)
        relayed = crypto.asked[0]["attempt"]
        await control.hub.close()
        with pytest.raises(ConnectorError) as lost:
            await asyncio.wait_for(call, 10)
        assert lost.value.kind == "connector_lost"
    await eventually(lambda: crypto.closed)
    assert await control.refused("crypto") == 503
    restarted = ConnectorHub(
        control.files,
        image_revision=REVISION,
        requests=control.checks,
        listings=cast(Any, control.checks),
    )
    listener = web.Application()
    listener.router.add_get("/connector", restarted.accept)
    async with TestServer(listener, host="127.0.0.1") as server:
        control.url = str(server.make_url("/connector"))
        again = await control.connect("crypto")
        for kind, value in callbacks(relayed):
            assert await denied(again, kind, value) == "denied"
        await again.close()
        await restarted.close()
    assert control.checks.confirmed == []


async def test_each_project_is_offered_the_servers_registered_for_its_connector(
    tmp_path: Path,
) -> None:
    """CS-22: a project registered with servers is offered those, in the deployment's order;
    one registered with none, or named for none, gets no connector, and says why. One not
    registered yet, or whose registration cannot be read, is one whose connector is down
    (CS-34): it is offered its own servers, as the deployment's config names them for it,
    which wait for its connector, never one the config keeps for another project, and is
    never told it has no connector tools (review of C4, must-fix 3, and its re-check)."""
    files = {project: tmp_path / f"{project}.json" for project in (*PROJECTS, "quantum", "none")}
    register(files["crypto"], TOKENS["crypto"], (SERVER, "papers"))
    register(files["lattice"], None, ())
    hub = ConnectorHub(files, image_revision=REVISION)
    configured = {
        "crypto": ("papers", SERVER),
        "lattice": ("papers",),
        "quantum": ("patents",),
        "none": (),
    }
    access = ConnectorAccess(
        cast(HostLoops, None), hub, managed(("papers", SERVER, "patents"), configured)
    )
    assert access.served("crypto") == ("papers", SERVER)
    offer = access.offer("crypto")
    assert offer is not None
    assert offer.servers == ("papers", SERVER)
    assert isinstance(offer.client, ConnectorMcpClient)
    assert offer.client.project == "crypto"
    assert access.withheld("crypto") is None
    assert access.served("quantum") == ("patents",)
    assert access.withheld("quantum") is None
    files["crypto"].chmod(0o644)  # a registration control cannot take
    assert access.served("crypto") == ("papers", SERVER)
    assert access.withheld("crypto") is None
    files["crypto"].chmod(0o600)
    assert (access.offer("lattice"), access.withheld("lattice")) == (None, LEFT_OUT)
    assert (access.offer("none"), access.withheld("none")) == (None, NOT_CONFIGURED)
    assert (access.offer("other"), access.withheld("other")) == (None, NOT_CONFIGURED)
    assert "policy" in access.why("lattice")
    assert "no connector" in access.why("other")
    assert "no connector" in access.why("none")
    await hub.close()


def control_settings(tmp_path: Path, **options: Any) -> ControlSettings:
    token = tmp_path / "runtime.token"
    token.write_text(RUNTIME + "\n")
    token.chmod(0o600)
    worker = tmp_path / "worker.token"
    worker.write_text(WORKER + "\n")
    worker.chmod(0o600)
    base: dict[str, Any] = {
        "state_dir": tmp_path / "state",
        "worker": "http://127.0.0.1:9",
        "worker_token_file": worker,
        "runtime_token_file": token,
        "generation": "runtime-test",
        "projects": PROJECTS,
        "main": "main",
        "image_revision": REVISION,
    }
    return ControlSettings.model_validate({**base, **options})


def connector_settings(tmp_path: Path, listen: str = "127.0.0.1:8203") -> dict[str, Any]:
    """Each project registered with the server, which the managed records in control's
    store assign to it (MC-26)."""
    directory = tmp_path / "connectors"
    for project in PROJECTS:
        path = directory / project / "registration.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        register(path, TOKENS[project])
    if not (tmp_path / "state").exists():
        assign(tmp_path / "state", dict.fromkeys(PROJECTS, (SERVER,)))
    return {"connectors": ConnectorAccessSettings(listen=listen, directory=directory)}


def test_control_takes_the_direct_path_or_connectors_never_both(tmp_path: Path) -> None:
    """CS-38: ``direct`` alone keeps today's meaning; ``connectors`` replaces it and its
    canaries, for projects of control's, on a listener of its own."""
    direct = DirectAccessSettings(project="crypto", servers=(SERVER,))
    assert control_settings(tmp_path, direct=direct).direct == direct
    connectors = connector_settings(tmp_path)
    found = control_settings(tmp_path, **connectors).connectors
    assert found is not None
    assert found.directory == tmp_path / "connectors"
    canaries = {"servers": [SERVER], "project": "crypto", "interval": 300}
    for options, says in (
        ({**connectors, "direct": direct}, "one path"),
        ({**connectors, "canaries": canaries}, "one path"),
        (connector_settings(tmp_path, "127.0.0.1:8202"), "port of its own"),
        (connector_settings(tmp_path, "127.0.0.1:8444"), "port of its own"),
        (connector_settings(tmp_path, "10.0.0.1:8445"), "requires TLS"),
    ):
        with pytest.raises(ValidationError, match=says):
            control_settings(tmp_path, **options)


async def test_control_serves_connectors_on_their_own_listener(tmp_path: Path) -> None:
    """F2, over the real control service: the runtime's channel carries no connector
    callback, whatever it names, its token opens no connector's connection, and no
    connector or worker hears of any of it; a connector's token opens no runtime's."""
    seen: list[str] = []

    async def worker_route(request: web.Request) -> web.Response:
        seen.append(request.path)
        return web.json_response(
            {"protocol": PROTOCOL_VERSION, "ready": True},
            headers={PROTOCOL_HEADER: str(PROTOCOL_VERSION)},
        )

    worker = web.Application()
    worker.router.add_route("*", "/{tail:.*}", worker_route)
    port = unused_port()
    async with TestServer(worker) as backend:
        settings = control_settings(
            tmp_path,
            worker=str(backend.make_url("")),
            **connector_settings(tmp_path, f"127.0.0.1:{port}"),
        )
        async with TestClient(TestServer(create_app(settings))) as client:
            session = aiohttp.ClientSession()
            url = f"http://127.0.0.1:{port}/connector"
            crypto = await open_connector(session, url, "crypto")
            try:
                await crypto.hello()
                for project in PROJECTS:
                    with pytest.raises(aiohttp.WSServerHandshakeError) as runtimes:
                        await open_connector(session, url, project, token=RUNTIME)
                    assert runtimes.value.status == 404
                headers = {
                    "Authorization": "Bearer " + RUNTIME,
                    CONTROL_HEADER: str(CONTROL_PROTOCOL),
                }
                for project in PROJECTS:
                    with pytest.raises(aiohttp.WSServerHandshakeError) as wrong:
                        await client.ws_connect(
                            "/control",
                            headers={**headers, "Authorization": "Bearer " + TOKENS[project]},
                        )
                    assert wrong.value.status == 404
                async with client.ws_connect("/control", headers=headers) as socket:
                    identity = itertools.count(1)

                    async def ask(kind: Capability, value: JsonValue) -> Reply:
                        request = Request(id=next(identity), capability=kind, payload=value)
                        await socket.send_str(request.model_dump_json())
                        return Reply.model_validate_json((await socket.receive(timeout=10)).data)

                    hello = await ask(Capability.HANDSHAKE, {"image_revision": REVISION})
                    assert hello.error is None
                    seen.clear()
                    for named in ("cap-" + "1" * 48, "relay-" + "2" * 48, None):
                        for kind, value in callbacks("relay-" + "2" * 48):
                            sent = dict(cast(dict[str, JsonValue], value))
                            del sent["attempt"]
                            if named is not None:
                                sent["attempt"] = named
                            reply = await ask(kind, sent)
                            assert reply.error == "denied", (kind, named)
                assert crypto.asked == []
                assert seen == []
            finally:
                await crypto.close()
                await session.close()


LAUNCHER = "test-secret-launcher-fence-capability-0123456789"


async def test_the_host_launchers_fence_closes_a_torn_down_projects_quiet_connection_at_once(
    tmp_path: Path,
) -> None:
    """On a host the owner writes the registrations itself (CS-10). Its fence of a project
    reaches control at once (``POST /connectors/fence``, with the launcher's token), and the
    project's quiet connection closes then, with no call, canary, check or status to ask for
    it: here a teardown, whose revision leaves every server out, so that the project's runs
    ask nothing, its check is refused before control looks and its canaries are skipped.
    A fence that names a project whose registration still names its connection, as a late
    call would, leaves it as it is; without the launcher's token the route is not there."""

    async def worker_route(request: web.Request) -> web.Response:
        del request
        return web.json_response(
            {"protocol": PROTOCOL_VERSION, "ready": True},
            headers={PROTOCOL_HEADER: str(PROTOCOL_VERSION)},
        )

    fence = tmp_path / "launcher-fence.sha256"
    fence.write_text(hashlib.sha256(LAUNCHER.encode()).hexdigest() + "\n")
    fence.chmod(0o600)
    worker = web.Application()
    worker.router.add_route("*", "/{tail:.*}", worker_route)
    port = unused_port()
    async with TestServer(worker) as backend:
        connectors = connector_settings(tmp_path, f"127.0.0.1:{port}")
        settings = control_settings(
            tmp_path,
            worker=str(backend.make_url("")),
            fence_token_sha256_file=fence,
            **connectors,
        )
        files = {
            project: tmp_path / "connectors" / project / "registration.json" for project in PROJECTS
        }
        async with TestClient(TestServer(create_app(settings))) as client:
            session = aiohttp.ClientSession()
            url = f"http://127.0.0.1:{port}/connector"
            crypto = await open_connector(session, url, "crypto")
            lattice = await open_connector(session, url, "lattice")
            try:
                await crypto.hello()
                await lattice.hello()
                register(files["crypto"], None, ())  # the teardown, as the launcher writes it
                for token in (None, RUNTIME, TOKENS["crypto"]):
                    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
                    refused = await client.post(
                        "/connectors/fence", json={"project": "crypto"}, headers=headers
                    )
                    assert refused.status == 404
                launcher = {"Authorization": "Bearer " + LAUNCHER}
                for project in ("lattice", "crypto"):
                    fenced = await client.post(
                        "/connectors/fence", json={"project": project}, headers=launcher
                    )
                    assert fenced.status == 200
                await eventually(lambda: crypto.closed, timeout=5, describe="its close")
                await asyncio.sleep(0.2)
                assert not lattice.closed  # its registration still names its connection
                unknown = await client.post(
                    "/connectors/fence", json={"project": "other"}, headers=launcher
                )
                assert unknown.status == 404
                assert crypto.asked == []
            finally:
                await crypto.close()
                await lattice.close()
                await session.close()


def test_the_fence_token_is_for_an_owner_that_registers_its_connectors(tmp_path: Path) -> None:
    """The host launcher's fence token comes with connectors whose owner registers them
    itself; the runtime manager's unregister fences on its own listener."""
    fence = tmp_path / "launcher-fence.sha256"
    with pytest.raises(ValidationError, match="needs connectors"):
        control_settings(tmp_path, fence_token_sha256_file=fence)
    found = control_settings(
        tmp_path, fence_token_sha256_file=fence, **connector_settings(tmp_path)
    )
    assert found.fence_token_sha256_file == fence


async def test_the_connector_listener_holds_no_unauthenticated_connection_for_long(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listener takes connections from wherever its port is reachable, before any
    token: one that sends no request, or too slow a one, is closed once
    ``CONNECTING_SECONDS`` pass, and a refused upgrade closes its connection rather than
    keeping it alive, so connections that never authenticate hold no socket for long (the
    upgraded ones are bounded by ``HANDSHAKE_SECONDS``, one per token)."""
    monkeypatch.setattr(connector_hub, "CONNECTING_SECONDS", 0.5)

    async def worker_route(request: web.Request) -> web.Response:
        del request
        return web.json_response(
            {"protocol": PROTOCOL_VERSION, "ready": True},
            headers={PROTOCOL_HEADER: str(PROTOCOL_VERSION)},
        )

    worker = web.Application()
    worker.router.add_route("*", "/{tail:.*}", worker_route)
    port = unused_port()
    async with TestServer(worker) as backend:
        settings = control_settings(
            tmp_path,
            worker=str(backend.make_url("")),
            **connector_settings(tmp_path, f"127.0.0.1:{port}"),
        )
        async with TestClient(TestServer(create_app(settings))):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                assert await asyncio.wait_for(reader.read(), 10) == b""  # closed, unasked
            finally:
                writer.close()
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                writer.write(
                    b"GET /connector HTTP/1.1\r\nHost: control\r\nConnection: keep-alive\r\n"
                    b"Authorization: Bearer test-not-a-connector-token\r\n\r\n"
                )
                await writer.drain()
                answer = await asyncio.wait_for(reader.read(), 10)  # to the server's close
            finally:
                writer.close()
    head = answer.partition(b"\r\n\r\n")[0].lower()
    assert head.startswith(b"http/1.1 4"), head
    assert b"connection: close" in head


@dataclass
class Sandboxes:
    """Each project's connector sandbox's fake OpenShell proxy, in front of one fake MCP
    server, with the real policy middleware over one event store."""

    gateways: dict[str, Gateway]

    def records(self, kind: str) -> list[dict[str, Any]]:
        return next(iter(self.gateways.values())).records(kind)


@asynccontextmanager
async def connector_sandboxes(tmp_path: Path, events: EventStore) -> AsyncIterator[Sandboxes]:
    """One fake OpenShell proxy per project's connector sandbox: the native rules compiled
    for that project, then the middleware, which knows each sandbox bound for its project
    with the example policy, with the compiled config naming that project."""
    store = PolicyStore(tmp_path / "state")
    loaded = store.add_policy((ROOT / "examples" / "policy.yaml").read_bytes())
    middleware = PolicyMiddleware(
        store,
        ceiling=PoolCeiling.unrestricted(),
        floor=HardFloor(),
        events=StoreSink(events),
        requests=partial(_read_records, events.path),
        listings=ToolListings(),
    )
    settings = tmp_path / "middleware.toml"
    settings.write_text('state_dir = "state"\nceiling = "c.yaml"\nallow_unauthenticated = true\n')
    gateways: dict[str, Gateway] = {}
    sent = itertools.count(1)
    app = web.Application()

    def proxy(project: str) -> Callable[[web.Request], Awaitable[web.StreamResponse]]:
        sandbox = f"sbx-conn-{project}"
        store.bind(sandbox, loaded.digest, project=project)
        target = AgentMcpTarget(
            middleware="sandbox-science-policy", project=project, binaries=("/usr/bin/python3",)
        )
        compiled = compile_agent_mcp(loaded, target, ceiling=PoolCeiling.unrestricted())
        (entry,) = compiled.policy.network_policies.values()
        (endpoint,) = entry.endpoints
        admitted = {
            name
            for rule in endpoint.rules or ()
            if rule.allow.method == "tools/call" and isinstance(rule.allow.tool, AnyOf)
            for name in rule.allow.tool.any
        }
        assert compiled.policy.network_middlewares is not None
        config = dict(compiled.policy.network_middlewares["sandbox-science-policy"].config)
        assert cast(dict[str, Any], config["mcp"])["project"] == project
        tools = tool_admission(endpoint)

        async def handle(request: web.Request) -> web.StreamResponse:
            body = await request.read()
            message = json.loads(body)
            params = message.get("params") or {}
            if message.get("method") == "tools/call" and params.get("name") not in admitted:
                return web.json_response({"error": "policy_denied", "layer": "l7"}, status=403)
            assert request.headers.get("CF-Access-Client-Id") == PLACEHOLDER
            facts = HttpRequestFacts(
                sandbox_id=sandbox,
                request_id=f"req-{project}-{next(sent)}",
                scheme="https",
                host="mcp.example.invalid",
                port=443,
                method=request.method,
                path="/crypto-research",
                query=request.query_string,
                headers=tuple(
                    (name.lower(), value)
                    for name, value in request.headers.items()
                    if name.lower() not in WITHHELD
                ),
                body=body,
                config=config,
            )
            verdict = middleware.evaluate_http(facts)
            if not verdict.allowed:
                denial = {"error": "middleware_denied", "reason_code": verdict.reason_code}
                return web.json_response(denial, status=403)
            status, headers, answer = mcp_server(request, message, gateways[project])
            check = middleware.check_listing(
                facts.request_id, sandbox, stream=headers.get("Content-Type") == "text/event-stream"
            )
            if check is not None and status == 200:
                check.feed(answer)
                outcome = check.finish()
                assert outcome.body is not None
                answer = outcome.body
            return web.Response(status=status, body=answer, headers=headers)

        app.router.add_post(f"/{project}/crypto-research", handle)
        gateways[project] = Gateway("", events, settings, cast(RequestCheck, None), tools)
        return handle

    for project in PROJECTS:
        proxy(project)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    for project, gateway in gateways.items():
        gateway.url = str(server.make_url(f"/{project}/crypto-research"))
    try:
        yield Sandboxes(gateways)
    finally:
        await server.close()


async def test_each_projects_calls_leave_its_own_connector_and_are_recorded_as_its_own(
    tmp_path: Path, events: EventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F1 with the real connector process: two projects' runs call the same tool,
    interleaved; each request leaves its own project's connector sandbox, the middleware
    decides and records it as that project's, and each connector reports its listings
    as its project's. Each connector exits when its control connection ends (CS-35)."""
    monkeypatch.setenv("CF_ACCESS_CLIENT_ID", PLACEHOLDER)
    files = {project: tmp_path / f"{project}.connector.json" for project in PROJECTS}
    for project, path in files.items():
        register(path, TOKENS[project])
    checks = Checks()
    hub = ConnectorHub(
        files, image_revision=REVISION, requests=checks, listings=cast(WorkerListings, checks)
    )
    listener = web.Application()
    listener.router.add_get("/connector", hub.accept)
    record = tmp_path / "image.json"
    record.write_text(json.dumps({"profile": "orchestrator", "revision": REVISION}))

    async def refused(kind: Capability, value: JsonValue) -> JsonValue:
        raise TransportError("denied", "this runtime makes no MCP request")

    host_channel = Channel(lambda text: runtime_channel.receive(text), refused)
    runtime_channel = Channel(lambda text: host_channel.receive(text), refused)
    host = HostLoops(host_channel, frozenset(PROJECTS), hub=hub)
    async with (
        TestServer(listener, host="127.0.0.1") as server,
        connector_sandboxes(tmp_path, events) as sandboxes,
    ):
        processes: dict[str, asyncio.Task[None]] = {}
        for project in PROJECTS:
            token = tmp_path / f"{project}.token"
            token.write_text(TOKENS[project])
            token.chmod(0o600)
            gateway = sandboxes.gateways[project]
            settings = ConnectorSettings(
                control_url=str(server.make_url("/connector")),
                token_file=token,
                project=project,
                servers={
                    SERVER: DirectServerSettings(
                        url=gateway.url,
                        credentials={"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"},
                        tools=gateway.tools,
                    )
                },
                image_record=record,
            )
            processes[project] = asyncio.create_task(serve(settings))
        await eventually(lambda: all(hub.current(project) for project in PROJECTS))

        async def run(project: str, run: str) -> list[str]:
            async with attempt(host, project, run):
                found = Connectors(
                    ConnectorMcpClient(host, project), [SERVER], session="s-1", run=run
                )
                await found.load()
                texts = await asyncio.gather(
                    *(found.call(READ_TOOL, {"query": f"{project} {n}"}) for n in range(2))
                )
                return [text for text, _ in texts]

        texts = await asyncio.wait_for(
            asyncio.gather(*(run(project, RUNS[n]) for n, project in enumerate(PROJECTS))), 30
        )
        assert all(len(found) == 2 for found in texts)
        calls = [
            record for record in sandboxes.records("mcp-call") if record["method"] == "tools/call"
        ]
        assert sorted(
            (record["sandbox_id"], record["project"], record["run"]) for record in calls
        ) == [
            ("sbx-conn-crypto", "crypto", RUNS[0]),
            ("sbx-conn-crypto", "crypto", RUNS[0]),
            ("sbx-conn-lattice", "lattice", RUNS[1]),
            ("sbx-conn-lattice", "lattice", RUNS[1]),
        ]
        for project in PROJECTS:
            assert sandboxes.gateways[project].reached == [READ_TOOL, READ_TOOL]
        assert sorted(checks.reports) == [
            (SERVER, "crypto", "s-1", RUNS[0]),
            (SERVER, "lattice", "s-1", RUNS[1]),
        ]
        await hub.close()
        for task in processes.values():
            with pytest.raises(TransportError):
                await asyncio.wait_for(task, 10)
    await runtime_channel.close()
    await host_channel.close()


@pytest.mark.parametrize(
    "error",
    [
        TransportError("unavailable", "control connection ended"),
        aiohttp.ClientConnectionError("Cannot connect to host 127.0.0.1:1"),
    ],
)
def test_a_connector_whose_control_connection_ends_says_so_in_one_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    """CS-35: a connector whose control connection ends, or never opens, exits 1 with one
    line saying why, and no traceback, for its owner attaches it again."""
    from sandbox_science.orchestrator.confinement import connector as connector_module

    settings = tmp_path / "connector.json"
    settings.write_text(
        json.dumps(
            {
                "control_url": "http://127.0.0.1:1/connector",
                "token_file": str(tmp_path / "connector.token"),
                "project": "crypto",
                "servers": {SERVER: {"url": "https://mcp.example.invalid/crypto-research"}},
            }
        )
    )

    async def ended(found: ConnectorSettings) -> None:
        raise error

    monkeypatch.setattr(connector_module, "serve", ended)
    monkeypatch.setattr(sys, "argv", ["connector", "--settings", str(settings)])
    with pytest.raises(SystemExit) as stopped:
        connector_module.main()
    assert stopped.value.code == 1
    said = capsys.readouterr().err
    assert f"connector stopped: {error}" in said
    assert "Traceback" not in said


async def test_the_hub_relays_no_runs_request_for_a_server_held_for_listings_only(
    control: Control,
) -> None:
    """Review M-2 (MC-31): a run offered a server while its project's registration was
    missing (CS-34), which the registration then holds for listings only, gets no relay of
    it, a listing or a call: the hub refuses it before anything is sent, saying why, as it
    refuses a server the connector does not hold. The canaries and the user's check list it
    as before."""
    path = control.files["crypto"]
    digest = hashlib.sha256(TOKENS["crypto"].encode()).hexdigest()
    path.write_text(
        json.dumps(
            {
                "token_sha256": digest,
                "servers": [SERVER],
                "left_out": {SERVER: "awaiting_classification"},
            }
        )
    )
    path.chmod(0o600)
    crypto = await control.connect("crypto")
    for method, params in (
        ("tools/list", {}),
        ("tools/call", {"name": READ_TOOL, "arguments": {"query": "x"}}),
    ):
        with pytest.raises(ConnectorError) as refused:
            await control.hub.request(
                "crypto", "cap-" + "1" * 48, owner("crypto"), lambda: None, server=SERVER,
                method=method, params=params, session="s-1", run=None, call=None,
            )  # fmt: skip
        assert refused.value.kind == "awaiting_classification"
    assert crypto.asked == []
    listed = await control.hub.list_tools("crypto", SERVER)
    assert listed.status == "listed"
