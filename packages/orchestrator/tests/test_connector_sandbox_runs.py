# SPDX-License-Identifier: MIT
"""What a run sees of its project's connector sandbox (docs/specs/connector-sandboxes.md,
CS-19 to CS-22, CS-30, CS-34, CS-37; fixtures F7, F14 and F15): the one wait before its
servers are listed, the servers left unavailable while the connector is down and listed
again once it is back, a read sent once more when its connector's connection was lost, a
held call that waits on the later request a new policy revision made of it, and each
project's canaries, checks and status through its own connector.

Connectors are the scripted peers of ``test_confinement_connectors`` on the hub's real
route, with the hub on a fake clock; the worker is the real worker app over a real event
store. Every token is synthetic."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, unused_port
from pydantic import JsonValue

from sandbox_science.contracts.permission_requests import (
    PermissionSupersession,
    WorkerPermissionAnswer,
)
from sandbox_science.contracts.worker import PROTOCOL_HEADER, PROTOCOL_VERSION
from sandbox_science.event_store import EventStore
from sandbox_science.orchestrator import connectors as connectors_module
from sandbox_science.orchestrator.confinement.connector_access import ConnectorAccess
from sandbox_science.orchestrator.confinement.connector_calls import ConnectorMcpClient
from sandbox_science.orchestrator.confinement.connector_hub import (
    CONNECTOR_WAIT,
    ConnectorHub,
    ConnectorSource,
)
from sandbox_science.orchestrator.confinement.server import (
    ConnectorAccessSettings,
    ConnectorCanaries,
    _project_canaries,
    create_app,
)
from sandbox_science.orchestrator.confinement.wire import McpAnswer, McpFailure, payload
from sandbox_science.orchestrator.connectors import (
    CONNECTION,
    ConnectorError,
    Connectors,
    TrustedClass,
)
from sandbox_science.orchestrator.control import ControlStore, store_path
from sandbox_science.orchestrator.effects import UnknownEffectError
from sandbox_science.orchestrator.managed import Assignment, ManagedRecords, Server
from sandbox_science.orchestrator.managed.connectors import View
from sandbox_science.orchestrator.mcp_canaries import CanaryRunner, CanaryStore
from sandbox_science.orchestrator.mcp_direct import parameters_digest
from sandbox_science.orchestrator.worker_client import WorkerAPIError, WorkerClient
from sandbox_science.policy.approvals import RequestKey
from sandbox_science.testing import eventually
from sandbox_science.worker.app import create_app as worker_app
from sandbox_science.worker.artifacts import Blobs
from sandbox_science.worker.backends import LocalBackend
from sandbox_science.worker.environments import Environments
from sandbox_science.worker.manager import ExecutionManager
from sandbox_science.worker.permission_requests import PermissionDesk
from sandbox_science.worker.permissions import Permissions
from sandbox_science.worker.settings import ClientSettings, LocalBackendSettings, token_digest
from sandbox_science.worker.store import Store

from .managed_support import OPERATOR, assign, managed
from .test_confinement_connectors import (
    PROJECTS,
    READ_TOOL,
    RUNS,
    SERVER,
    TOKENS,
    WRITE_TOOL,
    Control,
    answered,
    attempt,
    connector_settings,
    control_settings,
    open_connector,
    register,
)
from .test_confinement_connectors import control as control

CHECK = "test-secret-mcp-check-token-0123456789abcdef"


@dataclass
class Classes:
    """The trusted side's classes of the listed tools (``ToolClassSource``)."""

    effects: dict[str, str]
    asked: int = 0

    async def classes(
        self, asked: Mapping[str, Mapping[str, str]], *, session: str
    ) -> Mapping[str, Mapping[str, TrustedClass]]:
        self.asked += 1
        return {
            server: {
                name: TrustedClass(self.effects[name]) for name in tools if name in self.effects
            }
            for server, tools in asked.items()
        }


def connectors_of(control: Control, **options: Any) -> Connectors:
    """A run's connectors on crypto's connector, as the harness makes them (CS-23)."""
    return Connectors(
        ConnectorMcpClient(control.host, "crypto"),
        [SERVER],
        session="s-1",
        run=RUNS[0],
        available=partial(control.hub.available, "crypto"),
        **options,
    )


async def test_a_run_waits_once_for_its_connector_and_lists_once_it_is_back(
    control: Control,
) -> None:
    """F7: crypto's connector is not connected. A run waits once within ``CONNECTOR_WAIT``;
    its servers are unavailable (``connector_unavailable``), listed at once and no more;
    once the connector connects, they are listed again. A call waits within the same
    bound, then fails with nothing sent."""
    async with attempt(control.host, "crypto"):
        found = connectors_of(control)
        ready = asyncio.create_task(control.hub.connected("crypto"))
        await eventually(lambda: control.clock.sleepers == 1)
        control.clock.advance(CONNECTOR_WAIT)
        assert await asyncio.wait_for(ready, 5) is False
        # The listings fail at once now, each tried once: nothing waits again.
        await asyncio.wait_for(found.load(), 5)
        assert found.failed[SERVER].startswith("connector_unavailable")
        assert found.unreached == {SERVER}
        assert await found.relist() == []
        crypto = await control.connect("crypto")
        assert await found.relist() == [SERVER]
        assert {READ_TOOL, WRITE_TOOL} <= set(found.tools)
        assert (found.failed, found.unreached) == ({}, set())
        await crypto.close()
        await eventually(lambda: not control.hub.available("crypto"))
        call = asyncio.create_task(found.call(READ_TOOL, {"query": "SNOVA"}))
        await eventually(lambda: control.clock.sleepers == 1)
        control.clock.advance(CONNECTOR_WAIT)
        text, record = await asyncio.wait_for(call, 5)
        assert record["error"] == "connector_unavailable"
        assert "nothing was sent" in json.loads(text)["error"]["message"]
        assert [asked["method"] for asked in crypto.asked] == ["tools/list"]


class Unreached:
    """A client whose project's connector is away until ``back``, as control's hub says it
    (``CONNECTION``), and whose server then fails on its own while ``failing``."""

    def __init__(self) -> None:
        self.back = False
        self.failing = False
        self.asked = 0

    async def request(
        self,
        server: str,
        method: str,
        params: Mapping[str, object],
        *,
        session: str,
        run: str | None = None,
    ) -> dict[str, Any]:
        self.asked += 1
        if not self.back:
            raise ConnectorError(
                "connector_unavailable", "the connector is not running", {CONNECTION: "unsent"}
            )
        if self.failing:
            raise ConnectorError("server_error", "the MCP server answered an error (untrusted)")
        return {"tools": [{"name": READ_TOOL, "inputSchema": {"type": "object"}}]}


async def test_a_server_left_unlisted_by_an_absent_connector_is_listed_again_at_most_once_a_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CS-34: such a server is listed again when the connector is connected now, at most
    once every ``RELIST_SECONDS``; a server whose own listing failed, once in the run."""
    client, available = Unreached(), [False]
    found = Connectors(client, [SERVER], session="s-1", available=lambda: available[0])
    await found.load()
    assert (client.asked, found.unreached) == (1, {SERVER})
    assert await found.relist() == []
    assert client.asked == 1  # not asked while the connector is away
    available[0] = True
    assert await found.relist() == []  # it flapped: connected, then gone again
    assert await found.relist() == []
    assert client.asked == 2  # once within the minute
    monkeypatch.setattr(connectors_module, "RELIST_SECONDS", 0.0)
    client.back = True
    assert await found.relist() == [SERVER]
    assert (client.asked, found.failed) == (3, {})


async def test_a_server_whose_connector_came_back_failing_is_not_listed_again_every_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The connector is away at the run's start, then back with the server failing on its
    own: once the connector answered, whatever it said, the server waits on its connector no
    more. It then has its own one more try, as a server that failed at the start has, and
    no other (review of C4, should-fix 7)."""
    monkeypatch.setattr(connectors_module, "RELIST_SECONDS", 0.0)
    client = Unreached()
    found = Connectors(client, [SERVER], session="s-1", available=lambda: True)
    await found.load()
    assert (client.asked, found.unreached) == (1, {SERVER})
    client.back = client.failing = True
    assert await found.relist() == []
    assert (client.asked, found.unreached) == (2, set())
    assert found.failed[SERVER].startswith("server_error")
    assert await found.relist() == []  # its own one more try
    assert client.asked == 3
    for _ in range(2):
        assert await found.relist() == []
    assert client.asked == 3


class Failing:
    """A client whose servers ``failing`` names fail on their own, and whose servers
    ``away`` names wait on an absent connector until ``back``."""

    def __init__(self, failing: set[str], away: set[str]) -> None:
        self.failing, self.away = failing, away
        self.back = False
        self.asked: list[str] = []

    async def request(
        self,
        server: str,
        method: str,
        params: Mapping[str, object],
        *,
        session: str,
        run: str | None = None,
    ) -> dict[str, Any]:
        self.asked.append(server)
        if server in self.away and not self.back:
            raise ConnectorError(
                "connector_unavailable", "the connector is not running", {CONNECTION: "unsent"}
            )
        if server in self.failing:
            raise ConnectorError("server_error", "the MCP server answered an error (untrusted)")
        return {"tools": [{"name": f"{server}_search", "inputSchema": {"type": "object"}}]}


async def test_each_server_has_its_own_one_more_try(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review of C4, should-fix 7: one server's retry is not another's. ``papers`` fails at
    the run's start, ``crypto-research-mcp`` waits on its absent connector; the first
    relisting retries one and reaches the other, which then fails on its own and still has
    its own one more try."""
    monkeypatch.setattr(connectors_module, "RELIST_SECONDS", 0.0)
    client = Failing({"papers", SERVER}, {SERVER})
    found = Connectors(client, ["papers", SERVER], session="s-1", available=lambda: True)
    await found.load()
    assert found.unreached == {SERVER}
    assert client.asked.count("papers") == 3  # LIST_ATTEMPTS at the start
    client.back = True
    client.asked.clear()
    assert await found.relist() == []
    assert sorted(client.asked) == ["crypto-research-mcp", "papers"]
    client.asked.clear()
    assert await found.relist() == []
    assert client.asked == [SERVER]  # its own one more try
    client.asked.clear()
    assert await found.relist() == []
    assert client.asked == []


async def test_a_run_whose_connector_is_not_registered_waits_and_lists_it_once_back(
    control: Control,
) -> None:
    """Review of C4, must-fix 3 (CS-34): a project whose connector is not registered (its
    first start failed before its token was) is one whose connector is down. A run waits
    for it once, finds its servers ``connector_unavailable``, is not told the project has no
    connector tools, and lists them once its connector is back."""
    control.files["crypto"].unlink()
    access = ConnectorAccess(control.host, control.hub, managed((SERVER,), {"crypto": (SERVER,)}))
    assert access.withheld("crypto") is None
    offer = access.offer("crypto")
    assert offer is not None
    assert offer.ready is not None
    async with attempt(control.host, "crypto"):
        found = Connectors(
            offer.client, list(offer.servers), session="s-1", run=RUNS[0], available=offer.available
        )
        ready = asyncio.ensure_future(offer.ready())
        await eventually(lambda: control.clock.sleepers == 1)
        control.clock.advance(CONNECTOR_WAIT)
        assert await asyncio.wait_for(ready, 5) is False
        await asyncio.wait_for(found.load(), 5)
        assert found.unreached == {SERVER}
        assert found.failed[SERVER].startswith("connector_unavailable")
        register(control.files["crypto"], TOKENS["crypto"])
        await control.connect("crypto")
        assert await found.relist() == [SERVER]
        assert READ_TOOL in found.tools


class Held:
    """A client whose call's refusals name ``requests`` in turn, each a held call's, and
    which then answers it."""

    def __init__(self, *requests: int) -> None:
        self.requests = list(requests)
        self.calls = 0

    async def request(
        self,
        server: str,
        method: str,
        params: Mapping[str, object],
        *,
        session: str,
        run: str | None = None,
    ) -> dict[str, Any]:
        if method == "tools/list":
            return {"tools": [{"name": READ_TOOL, "inputSchema": {"type": "object"}}]}
        self.calls += 1
        if self.requests:
            request = self.requests.pop(0)
            raise ConnectorError(
                "approval_required", f"the call waits for approval (request {request})",
                {"request": request},
            )  # fmt: skip
        return {"content": [{"type": "text", "text": "sent"}]}


async def test_on_the_direct_path_a_held_call_keeps_waiting_on_its_first_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CS-37 and CS-38: without the supersession of connector sandboxes, a held call whose
    retry names another request keeps waiting on the first, as before connector sandboxes:
    its record names the first, and the user is told of it alone."""
    monkeypatch.setattr(connectors_module, "APPROVAL_POLL", (0.0, 0.0))
    heard: list[dict[str, object] | None] = []

    async def on_approval(found: dict[str, object] | None) -> None:
        heard.append(found)

    client = Held(5, 9)
    found = Connectors(client, [SERVER], session="s-1", on_approval=on_approval)
    await found.load()
    text, record = await found.call(READ_TOOL, {"query": "SNOVA"})
    assert text.endswith("sent")
    assert client.calls == 3
    assert record["permission_request"] == 5
    assert "superseded_requests" not in record
    assert heard == [{"permission_request": 5, "server": SERVER, "tool": READ_TOOL}, None]


async def test_only_controls_hub_says_a_connection_was_lost(control: Control) -> None:
    """A connector, or a server through it, that names ``connector_lost`` in its answer
    says nothing of the connection, which stays open: the read is sent once, not again, and
    its record names the error it said, not a re-send."""
    crypto = await control.connect("crypto")
    said: list[str] = []

    async def lying(asked: dict[str, Any]) -> JsonValue:
        if asked["method"] == "tools/call" and not said:
            said.append(asked["params"]["arguments"]["query"])
            failure = McpFailure(kind="connector_lost", message="the connection was lost")
            return payload(McpAnswer(failure=failure))
        return answered("crypto", asked)

    crypto.answer = lying
    async with attempt(control.host, "crypto"):
        found = connectors_of(control, classes=Classes({READ_TOOL: "read"}))
        await found.load()
        text, record = await asyncio.wait_for(found.call(READ_TOOL, {"query": "SNOVA"}), 10)
    assert record["error"] == "connector_lost"
    assert "resent" not in record
    assert "connector_lost" in json.loads(text)["error"]["kind"]
    calls = [asked for asked in crypto.asked if asked["method"] == "tools/call"]
    assert [asked["params"]["arguments"]["query"] for asked in calls] == ["SNOVA"]
    assert not crypto.closed


async def test_a_read_whose_connection_was_lost_is_sent_once_more_on_the_next_connector(
    control: Control,
) -> None:
    """F15: a call of a tool the trusted side classes read for every call, in flight when
    its connector's connection is lost, goes out once more on the project's next
    connector; a call of a tool classed otherwise is an unknown effect."""
    first = await control.connect("crypto")
    classes = Classes({READ_TOOL: "read", WRITE_TOOL: "act"})
    async with attempt(control.host, "crypto"):
        found = connectors_of(control, classes=classes)
        await found.load()
        first.hold.clear()
        call = asyncio.create_task(found.call(READ_TOOL, {"query": "SNOVA"}))
        await eventually(lambda: len(first.asked) == 2)
        await first.socket.close()
        await eventually(lambda: control.clock.sleepers == 1)  # its next connector's wait
        second = await control.connect("crypto")
        text, record = await asyncio.wait_for(call, 10)
        assert record["resent"] is True
        assert "error" not in record
        assert text.endswith(f"crypto ran {READ_TOOL}")
        assert second.queries() == ["SNOVA"]
        # A call that is not a read is never sent again: its effect is unknown.
        second.hold.clear()
        acting = asyncio.create_task(found.call(WRITE_TOOL, {"query": "watch"}))
        await eventually(lambda: len(second.asked) == 2)
        await second.socket.close()
        with pytest.raises(UnknownEffectError) as lost:
            await asyncio.wait_for(acting, 10)
        assert lost.value.kind == "connector_lost"
        third = await control.connect("crypto")
        assert third.asked == []


async def test_a_read_is_sent_once_more_at_most(control: Control) -> None:
    first = await control.connect("crypto")
    async with attempt(control.host, "crypto"):
        found = connectors_of(control, classes=Classes({READ_TOOL: "read"}))
        await found.load()
        first.hold.clear()
        call = asyncio.create_task(found.call(READ_TOOL, {"query": "SNOVA"}))
        await eventually(lambda: len(first.asked) == 2)
        await first.socket.close()
        second = await control.connect("crypto", hello=False)
        second.hold.clear()
        await second.hello()
        await eventually(lambda: second.asked)
        await second.socket.close()
        with pytest.raises(UnknownEffectError) as lost:
            await asyncio.wait_for(call, 10)
        assert lost.value.kind == "connector_lost"


HARNESS = "test-secret-supersede-harness-token-0000"
WORKSPACE = "test-secret-supersede-workspace-token-0000"
POOL = "test-secret-supersede-pool-token-0000"
R1, R2 = "sha256:" + "1" * 64, "sha256:" + "2" * 64


@dataclass
class Middleware:
    """The policy middleware's side of a held call, as its store records it: a request
    under the revision in force, held until its answer, and the worker over that store."""

    events: EventStore
    worker: WorkerClient
    workspace: WorkerClient
    permissions: Permissions
    revision: str = R1
    requests: dict[str, int] = field(default_factory=dict[str, int])
    sent: list[dict[str, object]] = field(default_factory=list[dict[str, object]])

    def hold(self, params: Mapping[str, object]) -> int:
        """The call's request under the revision in force: recorded once, as the
        middleware keys it (project, caller, revision and call)."""
        if self.revision not in self.requests:
            arguments = parameters_digest(params)
            key = RequestKey.mcp(
                "crypto", "agent-runtime", self.revision, SERVER, "tools/call", READ_TOOL,
                arguments,
            )  # fmt: skip
            payload = {
                "target": key.payload(),
                "escalation": {"timeout_seconds": 10**9, "on_timeout": "deny"},
                "rule": "writes", "project": "crypto", "caller": "agent-runtime",
                "session": "s-1", "run": RUNS[0], "server": SERVER, "method": "tools/call",
                "tool": READ_TOOL, "effect": "act", "max_grant": "session",
                "caller_kind": "agent", "summary": {},
            }  # fmt: skip
            self.requests[self.revision] = self.events.append(
                "escalation", "policy-middleware", payload
            ).seq
        return self.requests[self.revision]

    async def request(
        self,
        server: str,
        method: str,
        params: Mapping[str, object],
        *,
        session: str,
        run: str | None = None,
    ) -> dict[str, Any]:
        if method == "tools/list":
            return {"tools": [{"name": READ_TOOL, "inputSchema": {"type": "object"}}]}
        seq = self.hold(params)
        self.permissions.refresh()
        answer = self.permissions.answer(seq)
        if answer is None:
            raise ConnectorError("approval_required", "held", {"request": seq})
        self.sent.append(dict(params))
        return {"content": [{"type": "text", "text": "ran"}]}


@pytest_asyncio.fixture
async def middleware(tmp_path: Path) -> AsyncIterator[Middleware]:
    store = Store(tmp_path / "worker.sqlite3")
    manager = ExecutionManager(
        store, LocalBackend(LocalBackendSettings(), tmp_path), Blobs(tmp_path / "artifacts"),
        pool_id="test", max_artifact_size=1024, state_dir=tmp_path,
    )  # fmt: skip
    events = EventStore(tmp_path / "events.db", timeout=5)
    permissions = Permissions(events.path)
    desk = PermissionDesk(permissions, list)
    clients = [
        ClientSettings(name="harness", token_sha256=token_digest(HARNESS), projects=("crypto",)),
        ClientSettings(
            name="workspace",
            token_sha256=token_digest(WORKSPACE),
            projects=("crypto",),
            operator=True,
        ),
    ]
    environments = cast(
        Environments,
        SimpleNamespace(
            deleted=[], required_deleted=[], required_deleting=[], confirmed_deleted=[],
            reusing=[], records=SimpleNamespace(listed=lambda _projects: []),
        ),
    )  # fmt: skip
    app = worker_app(manager, POOL, environments, clients, permission_desk=desk)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    worker = WorkerClient(str(server.make_url("/")), HARNESS)
    workspace = WorkerClient(str(server.make_url("/")), WORKSPACE)
    try:
        yield Middleware(events, worker, workspace, permissions)
    finally:
        await worker.close()
        await workspace.close()
        await server.close()
        permissions.close()
        events.close()
        store.close()


async def test_a_held_call_waits_on_the_request_a_new_revision_made_of_it(
    middleware: Middleware, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F14: a call waits on request N under revision R1; the project's revision becomes R2
    and its retry is refused naming M. The call's waiting event names M, the worker
    withdraws N, which is listed no more, and the call goes out once M is approved."""
    monkeypatch.setattr(connectors_module, "APPROVAL_POLL", (0.02, 0.02))
    heard: list[dict[str, object] | None] = []

    async def on_approval(wait: dict[str, object] | None) -> None:
        heard.append(wait)

    async def supersede(superseded: int, request: int) -> None:
        asked = PermissionSupersession(project_id="crypto", by=request)
        await middleware.worker.supersede_permission_request(superseded, asked)

    found = Connectors(
        middleware,
        [SERVER],
        session="s-1",
        run=RUNS[0],
        on_approval=on_approval,
        on_supersede=supersede,
    )
    await found.load()
    call = asyncio.create_task(found.call(READ_TOOL, {"query": "SNOVA"}))
    await eventually(lambda: heard)
    old = middleware.requests[R1]
    middleware.revision = R2
    await eventually(lambda: R2 in middleware.requests and len(heard) >= 3)
    new = middleware.requests[R2]
    assert heard[:3] == [
        {"permission_request": old, "server": SERVER, "tool": READ_TOOL},
        None,
        {"permission_request": new, "server": SERVER, "tool": READ_TOOL},
    ]

    def withdrawn() -> bool:
        middleware.permissions.refresh()
        return middleware.permissions.withdrawn(old)

    await eventually(withdrawn, describe="the withdrawal of the request it waited on")
    listed = await middleware.workspace.permission_requests("crypto")
    assert [request.seq for request in listed.requests] == [new]
    assert middleware.sent == []
    await _approve(middleware, new)
    text, record = await asyncio.wait_for(call, 10)
    assert text.endswith("ran")
    assert (record["permission_request"], record["superseded_requests"]) == (new, [old])
    assert heard[-1] is None
    assert len(middleware.sent) == 1


async def _approve(middleware: Middleware, seq: int) -> None:
    """The user's approval of ``seq``, through the workspace's route."""
    await middleware.workspace.answer_permission_request(
        seq, WorkerPermissionAnswer(approve=True, scope="call")
    )


async def test_a_supersession_the_worker_refuses_leaves_the_call_waiting(
    middleware: Middleware, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A withdrawal the worker refuses, or cannot make, costs the call nothing: it waits
    on the later request all the same."""
    monkeypatch.setattr(connectors_module, "APPROVAL_POLL", (0.02, 0.02))
    heard: list[dict[str, object] | None] = []
    refused: list[str] = []

    async def on_approval(wait: dict[str, object] | None) -> None:
        heard.append(wait)

    async def supersede(superseded: int, request: int) -> None:
        # Another project's: the worker refuses it.
        try:
            await middleware.worker.supersede_permission_request(
                superseded, PermissionSupersession(project_id="lattice", by=request)
            )
        except WorkerAPIError as error:
            refused.append(error.kind)
            raise

    found = Connectors(
        middleware, [SERVER], session="s-1", on_approval=on_approval, on_supersede=supersede
    )
    await found.load()
    call = asyncio.create_task(found.call(READ_TOOL, {"query": "SNOVA"}))
    await eventually(lambda: heard)
    middleware.revision = R2
    await eventually(lambda: refused)
    assert not middleware.permissions.withdrawn(middleware.requests[R1])
    await _approve(middleware, middleware.requests[R2])
    text, record = await asyncio.wait_for(call, 10)
    assert record["permission_request"] == middleware.requests[R2]
    assert text.endswith("ran")


async def test_each_projects_canaries_list_through_its_own_connector(
    control: Control, tmp_path: Path
) -> None:
    """CS-19: a canary per project and server, through that project's connector alone,
    recorded as that project's; a project whose connector is away records that."""
    crypto = await control.connect("crypto")
    store = ControlStore(store_path(tmp_path / "control"))
    store.initialize()
    try:
        canaries = CanaryStore(store)
        for project in PROJECTS:
            source = ConnectorSource(control.hub, project)
            runner = CanaryRunner(canaries, source, [SERVER], clock=control.clock, project=project)
            await asyncio.wait_for(runner.run_once(), 10)
        assert crypto.listed == [SERVER]
        assert crypto.asked == []  # a listing, never a call, and in no relay
        listed = canaries.latest_of("crypto", [SERVER])[SERVER]
        assert (listed.status, listed.tool_count, listed.project) == ("listed", 2, "crypto")
        away = canaries.latest_of("lattice", [SERVER])[SERVER]
        assert (away.status, away.error_kind) == ("unavailable", "connector_unavailable")
        undeclared = await control.hub.list_tools("crypto", "papers")
        assert (undeclared.status, undeclared.error_kind) == ("unavailable", "undeclared_server")
        assert crypto.listed == [SERVER]
    finally:
        store.close()


async def test_controls_canaries_list_each_projects_servers_on_its_clock(
    control: Control, tmp_path: Path
) -> None:
    """CS-19, as control runs them (``_project_canaries``): nothing until the connectors have
    had ``CONNECTOR_WAIT`` to connect, then each project's registered servers through its
    own connector, recorded as its own, and again every interval, until control stops. A
    server the records no longer give the project is not listed through its connector,
    whatever its registration still names, nor is any while the records are not read
    (MC-26)."""
    crypto = await control.connect("crypto")
    register(control.files["lattice"], None, ())  # its policy leaves every server out
    store = ControlStore(store_path(tmp_path / "control"))
    store.initialize()
    stop = asyncio.Event()
    canaries = CanaryStore(store)
    given = managed((SERVER,), dict.fromkeys(PROJECTS, (SERVER,)))
    records: list[Callable[[], View | None]] = [given]
    running = asyncio.create_task(
        _project_canaries(
            control.hub,
            canaries,
            ConnectorCanaries(interval=60),
            stop,
            lambda: records[0](),
            clock=control.clock,
        )
    )
    try:
        await eventually(lambda: control.clock.sleepers == 1)
        assert crypto.listed == []
        control.clock.advance(CONNECTOR_WAIT)
        await eventually(lambda: crypto.listed == [SERVER])
        listed = canaries.latest_of("crypto", [SERVER])[SERVER]
        assert (listed.status, listed.project) == ("listed", "crypto")
        assert canaries.latest_of("lattice", [SERVER]) == {}
        await eventually(lambda: control.clock.sleepers == 1)
        control.clock.advance(60)
        await eventually(lambda: crypto.listed == [SERVER, SERVER])
        for withdrawn in (managed((SERVER,), dict.fromkeys(PROJECTS, ())), lambda: None):
            records[0] = withdrawn
            await eventually(lambda: control.clock.sleepers == 1)
            control.clock.advance(60)
            await eventually(lambda: control.clock.sleepers == 1)
            assert crypto.listed == [SERVER, SERVER]  # registered with it, never listed again
        records[0] = given
        control.clock.advance(60)
        await eventually(lambda: crypto.listed == [SERVER, SERVER, SERVER])
        stop.set()
        await asyncio.wait_for(running, 5)
    finally:
        running.cancel()
        store.close()


async def test_control_checks_and_reports_each_projects_connector(tmp_path: Path) -> None:
    """CS-20: the user's check names its project and lists through that project's
    connector; ``GET /mcp-status`` gives each project's connector and servers. Both take
    the workspace's check token only."""
    digest = tmp_path / "check.sha256"
    digest.write_text(hashlib.sha256(CHECK.encode()).hexdigest() + "\n")
    digest.chmod(0o600)

    async def ready(request: web.Request) -> web.Response:
        return web.json_response(
            {"protocol": PROTOCOL_VERSION, "ready": True},
            headers={PROTOCOL_HEADER: str(PROTOCOL_VERSION)},
        )

    worker = web.Application()
    worker.router.add_get("/v1/ready", ready)
    port = unused_port()
    async with TestServer(worker) as backend:
        options = connector_settings(tmp_path, f"127.0.0.1:{port}")
        # lattice's policy leaves every server out: registered with none.
        register(tmp_path / "connectors" / "lattice" / "registration.json", None, ())
        settings = control_settings(
            tmp_path,
            worker=str(backend.make_url("")),
            check_token_sha256_file=digest,
            **options,
        )
        async with TestClient(TestServer(create_app(settings))) as client:
            session = aiohttp.ClientSession()
            crypto = await open_connector(session, f"http://127.0.0.1:{port}/connector", "crypto")
            try:
                await crypto.hello()
                auth = {"Authorization": "Bearer " + CHECK}

                async def check(body: Mapping[str, object], token: str = CHECK) -> tuple[int, Any]:
                    response = await client.post(
                        "/mcp-check", json=body, headers={"Authorization": "Bearer " + token}
                    )
                    text = await response.text()
                    return response.status, json.loads(text) if response.status == 200 else text

                status, found = await check({"server": SERVER, "project": "crypto"})
                assert (status, found["status"], found["tool_count"]) == (200, "listed", 2)
                assert crypto.listed == [SERVER]
                for body in (
                    {"server": SERVER},  # no project
                    {"server": SERVER, "project": "lattice"},  # a server it does not get
                    {"server": SERVER, "project": "quantum"},  # no connector project
                    {"server": "papers", "project": "crypto"},
                ):
                    assert (await check(body))[0] == 404, body
                assert (await check({"server": SERVER, "project": "crypto"}, TOKENS["crypto"]))[
                    0
                ] == 404
                response = await client.get("/mcp-status", headers=auth)
                assert response.status == 200
                status_of = (await response.json())["projects"]
                assert status_of["crypto"]["connector"]["connected"] is True
                assert status_of["crypto"]["servers"][SERVER]["state"] == "served"
                assert status_of["lattice"]["connector"]["connected"] is False
                assert status_of["lattice"]["servers"][SERVER]["state"] == "not_in_policy"
                assert (await client.get("/mcp-status")).status == 404
                # The owner registers the next token: the status, read at once, finds the
                # connection superseded, and control closes it.
                register(
                    tmp_path / "connectors" / "crypto" / "registration.json",
                    "test-secret-next-" + "0" * 24,
                )
                response = await client.get("/mcp-status", headers=auth)
                assert response.status == 200
                body = await response.json()
                assert body["projects"]["crypto"]["connector"]["connected"] is False
                away = body["projects"]["crypto"]["servers"][SERVER]
                assert away["state"] == "connector_unavailable"
                assert away["since"] is not None
                await eventually(lambda: crypto.closed)
            finally:
                await crypto.close()
                await session.close()


async def test_controls_status_lists_the_servers_named_for_each_project(tmp_path: Path) -> None:
    """CS-20, CS-21, MC-15, MC-16 and F6's status: each project's status lists the servers
    the managed records assign to it. One its owner left out is ``not_in_policy`` with the
    owner's reason, and for ``awaiting_policy`` the entry its policy needs, the revision it
    was compared with and the operator's command; one the records hold back says their
    reason; one assigned to another project only is not the project's at all, so it is not
    listed, registered or not. A project control has no registration of, never registered
    or unregistered since, is one whose connector is down (CS-34): each of its servers is
    ``connector_unavailable`` since its connector went, never ``not_in_policy``."""
    digest = tmp_path / "check.sha256"
    digest.write_text(hashlib.sha256(CHECK.encode()).hexdigest() + "\n")
    digest.chmod(0o600)

    async def ready(request: web.Request) -> web.Response:
        return web.json_response(
            {"protocol": PROTOCOL_VERSION, "ready": True},
            headers={PROTOCOL_HEADER: str(PROTOCOL_VERSION)},
        )

    worker = web.Application()
    worker.router.add_get("/v1/ready", ready)
    port = unused_port()
    crypto_file = tmp_path / "connectors" / "crypto" / "registration.json"
    crypto_file.parent.mkdir(parents=True)
    revision = "sha256:" + "1" * 64
    register(crypto_file, TOKENS["crypto"])  # its policy leaves papers out
    found = json.loads(crypto_file.read_text())
    crypto_file.write_text(
        json.dumps({**found, "left_out": {"papers": "awaiting_policy"}, "policy": revision})
    )
    # Not registered: lattice's connector is down. papers is assigned to crypto alone, and
    # keys, whose credential is not applied, too.
    keyed = Server(url="https://keys.example.test/mcp", auth="bearer", headers={"X-Key": "KEY"})
    assign(
        tmp_path / "state",
        {"crypto": (SERVER, "papers"), "lattice": (SERVER,)},
        {"papers": Server(url="https://papers.example.test/mcp", revision="2025-11-25")},
    )
    records = ManagedRecords(ControlStore(store_path(tmp_path / "state")))
    records.add(OPERATOR, "server", "keys", keyed)
    records.add(OPERATOR, "assignment", "crypto/keys", Assignment())
    records.control.close()
    connectors = ConnectorAccessSettings(
        listen=f"127.0.0.1:{port}", directory=tmp_path / "connectors"
    )
    command = "sandbox-science-worker policy add --project {project} {project}.yaml"
    async with TestServer(worker) as backend:
        settings = control_settings(
            tmp_path,
            worker=str(backend.make_url("")),
            check_token_sha256_file=digest,
            connectors=connectors,
            approval_commands={"policy": command},
        )
        async with TestClient(TestServer(create_app(settings))) as client:
            session = aiohttp.ClientSession()
            crypto = await open_connector(session, f"http://127.0.0.1:{port}/connector", "crypto")
            try:
                await crypto.hello()
                response = await client.get(
                    "/mcp-status", headers={"Authorization": "Bearer " + CHECK}
                )
                assert response.status == 200
                body = await response.json()
                assert body["max"] == 8  # the operator's bound, by default (MC-46's "of 8")
                found = body["projects"]
                states = {
                    project: {name: server["state"] for name, server in item["servers"].items()}
                    for project, item in found.items()
                }
                assert states == {
                    "crypto": {
                        SERVER: "served",
                        "papers": "not_in_policy",
                        "keys": "not_in_policy",
                    },
                    "lattice": {SERVER: "connector_unavailable"},
                }
                papers = found["crypto"]["servers"]["papers"]
                assert papers["reason"] == "awaiting_policy"
                assert papers["approval"] == {
                    "entry": {
                        "mcp.servers.papers": {
                            "url": "https://papers.example.test/mcp",
                            "revision": "2025-11-25",
                            "auth": {"mode": "none"},
                            "classification": "accepted",
                        }
                    },
                    "compared": revision,
                    "command": command.replace("{project}", "crypto"),
                }
                assert found["crypto"]["servers"]["keys"]["reason"] == "awaiting_credential"
                assert found["crypto"]["servers"][SERVER]["reason"] is None
                lattice = found["lattice"]
                assert lattice["connector"]["connected"] is False
                assert lattice["connector"]["since"] is not None
                assert lattice["servers"][SERVER]["since"] == lattice["connector"]["since"]
                # Unregistered, as an owner's fence leaves it: down since then, its
                # connection draining, and none of its servers out of its policy.
                crypto_file.unlink()
                response = await client.get(
                    "/mcp-status", headers={"Authorization": "Bearer " + CHECK}
                )
                fenced = (await response.json())["projects"]["crypto"]
                assert {name: item["state"] for name, item in fenced["servers"].items()} == {
                    SERVER: "connector_unavailable",
                    "papers": "connector_unavailable",
                    "keys": "not_in_policy",  # the records' own reason, the owner's aside
                }
                assert fenced["connector"]["connected"] is False
                assert fenced["connector"]["since"] is not None
                assert fenced["servers"][SERVER]["since"] == fenced["connector"]["since"]
            finally:
                await crypto.close()
                await session.close()


def listed_only(path: Path) -> dict[str, Any]:
    """Turn the project's registration at ``path`` into one whose connector holds the
    server for listings only, awaiting its classification (MC-31); its registration as it
    was, served, is returned."""
    found: dict[str, Any] = json.loads(path.read_text())
    path.write_text(json.dumps({**found, "left_out": {SERVER: "awaiting_classification"}}))
    return found


async def test_a_server_awaiting_its_classification_is_checked_and_never_offered(
    tmp_path: Path,
) -> None:
    """F9's control side (MC-31): crypto's connector holds the server for listings only,
    awaiting its classification. The user's check lists it through crypto's connector;
    control's status says it is ``awaiting_classification``, with no approval of the
    operator's, since an admin accepts it; and no run of crypto is offered it, told why.
    Once its owner registers it served, after an admin accepted a classification, crypto's
    runs are offered it."""
    digest = tmp_path / "check.sha256"
    digest.write_text(hashlib.sha256(CHECK.encode()).hexdigest() + "\n")
    digest.chmod(0o600)

    async def ready(request: web.Request) -> web.Response:
        return web.json_response(
            {"protocol": PROTOCOL_VERSION, "ready": True},
            headers={PROTOCOL_HEADER: str(PROTOCOL_VERSION)},
        )

    worker = web.Application()
    worker.router.add_get("/v1/ready", ready)
    port = unused_port()
    async with TestServer(worker) as backend:
        options = connector_settings(tmp_path, f"127.0.0.1:{port}")
        path = tmp_path / "connectors" / "crypto" / "registration.json"
        served = listed_only(path)
        settings = control_settings(
            tmp_path,
            worker=str(backend.make_url("")),
            check_token_sha256_file=digest,
            **options,
        )
        async with TestClient(TestServer(create_app(settings))) as client:
            session = aiohttp.ClientSession()
            crypto = await open_connector(session, f"http://127.0.0.1:{port}/connector", "crypto")
            try:
                await crypto.hello()
                auth = {"Authorization": "Bearer " + CHECK}
                response = await client.post(
                    "/mcp-check", json={"server": SERVER, "project": "crypto"}, headers=auth
                )
                assert response.status == 200
                assert (await response.json())["status"] == "listed"
                assert (crypto.listed, crypto.asked) == ([SERVER], [])  # a listing, no call
                response = await client.get("/mcp-status", headers=auth)
                status = (await response.json())["projects"]["crypto"]["servers"][SERVER]
                assert (status["state"], status["reason"], status["approval"]) == (
                    "not_in_policy",
                    "awaiting_classification",
                    None,
                )
                given = managed((SERVER,), {"crypto": (SERVER,)})
                hub = ConnectorHub({"crypto": path}, image_revision="r")
                access = ConnectorAccess(cast(Any, None), hub, given)
                assert access.served("crypto") is None
                assert access.withheld("crypto") == {
                    "offered": False,
                    "reason": "awaiting_classification",
                }
                path.write_text(json.dumps(served))  # served, once classified
                assert access.served("crypto") == (SERVER,)
            finally:
                await crypto.close()
                await session.close()


async def test_controls_canaries_list_a_server_awaiting_its_classification(
    control: Control, tmp_path: Path
) -> None:
    """F9: control's canaries list a server its project's connector holds for listings
    only, through that connector, recorded as the project's, as they list a served one."""
    crypto = await control.connect("crypto")
    listed_only(control.files["crypto"])
    store = ControlStore(store_path(tmp_path / "control"))
    store.initialize()
    stop = asyncio.Event()
    canaries = CanaryStore(store)
    given = managed((SERVER,), {"crypto": (SERVER,)})
    running = asyncio.create_task(
        _project_canaries(
            control.hub, canaries, ConnectorCanaries(interval=60), stop, given, clock=control.clock
        )
    )
    try:
        await eventually(lambda: control.clock.sleepers == 1)
        control.clock.advance(CONNECTOR_WAIT)
        await eventually(lambda: crypto.listed == [SERVER])
        listed = canaries.latest_of("crypto", [SERVER])[SERVER]
        assert (listed.status, listed.project) == ("listed", "crypto")
        assert crypto.asked == []
        stop.set()
        await asyncio.wait_for(running, 5)
    finally:
        running.cancel()
        store.close()
