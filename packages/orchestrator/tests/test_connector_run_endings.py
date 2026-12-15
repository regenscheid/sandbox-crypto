# SPDX-License-Identifier: MIT
"""A Stop and a runtime's loss while a confined run's connector call goes through control's
hub (docs/specs/connector-sandboxes.md, CS-14, CS-30, CS-34; RS-11): a call relayed through
the hub has begun only once the hub writes its request's frame (``Prepared.sending``), so a
Stop that meets it before then says it did not run, and one that meets it after says what
it did is not known; and a lost runtime's calls that have nothing at their connector, a
call held for the user's answer between its tries or a request that waits for the
connector or a slot of it, end at once (``Prepared.unsent``), so that nothing the lost
runtime left holds control's runtime connection for the next runtime.

The connector is a scripted peer on the hub's real ``/connector`` route; the model, the
worker and the runtime are ``loop_harness``'s and ``test_confinement_direct_run``'s, as
``test_connector_harness_run`` arranges them."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pydantic import JsonValue

from sandbox_science.contracts.clock import SYSTEM_CLOCK, Clock
from sandbox_science.orchestrator import connectors as connectors_module
from sandbox_science.orchestrator.confinement.connector_access import ConnectorAccess
from sandbox_science.orchestrator.confinement.connector_hub import (
    CONNECTOR_CALLS,
    ConnectorHub,
)
from sandbox_science.orchestrator.confinement.host import HostLoops
from sandbox_science.orchestrator.confinement.listings import WorkerListings
from sandbox_science.orchestrator.confinement.models import CallbackModel, RuntimeModels
from sandbox_science.orchestrator.confinement.runtime_loop import RuntimeLoops
from sandbox_science.orchestrator.confinement.transport import Capability, Channel, TransportError
from sandbox_science.orchestrator.confinement.wire import (
    McpAnswer,
    McpFailure,
    RequestConfirmation,
    payload,
)
from sandbox_science.orchestrator.context.history.operations import ToolJournal
from sandbox_science.orchestrator.continuity.records import Ownership, WorkRecords
from sandbox_science.orchestrator.harness import Role
from sandbox_science.orchestrator.loop import Transcript
from sandbox_science.orchestrator.mcp_direct import parameters_digest
from sandbox_science.orchestrator.model import ChatModel, ModelGateway
from sandbox_science.orchestrator.model_profiles import ModelProfile
from sandbox_science.orchestrator.tools import Toolbox
from sandbox_science.testing import FakeClock, eventually

from .loop_harness import API_KEY, PROJECT, SESSION, Harness, Reply, call
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker
from .managed_support import managed
from .test_confinement_connectors import (
    READ_TOOL,
    REVISION,
    SERVER,
    Checks,
    Connector,
    answered,
    open_connector,
    register,
)
from .test_path_run_endings import STOP_WITHIN, all_events, saved, stopped_in
from .test_run_service import serving

pytestmark = pytest.mark.slow

TOKEN = "test-secret-connector-run-endings-" + "0" * 16


@asynccontextmanager
async def connector_run(
    harness: Harness,
    tmp_path: Path,
    *script: Reply,
    answer: Callable[[dict[str, Any]], Awaitable[JsonValue]],
    clock: Clock = SYSTEM_CLOCK,
) -> AsyncIterator[SimpleNamespace]:
    """A confined root run of ``PROJECT`` whose connector calls go through control's hub
    to a scripted connector, as ``test_connector_harness_run`` arranges it."""
    registration = tmp_path / "connector.json"
    register(registration, TOKEN)
    checks = Checks()
    hub = ConnectorHub(
        {PROJECT: registration},
        image_revision=REVISION,
        requests=checks,
        listings=cast(WorkerListings, checks),
        clock=clock,
    )
    listener = web.Application()
    listener.router.add_get("/connector", hub.accept)
    found = SimpleNamespace(connectors=[], hub=hub, clock=clock)
    async with (
        TestServer(listener, host="127.0.0.1") as server,
        aiohttp.ClientSession() as session,
        serving(harness, *script, serve=False) as service,
    ):
        connector = await open_connector(
            session, str(server.make_url("/connector")), PROJECT, token=TOKEN
        )
        connector.answer = answer
        await connector.hello()
        found.connectors.append(connector)
        models = ModelGateway(harness.gateway.url, API_KEY)

        async def host_handle(kind: Capability, value: JsonValue) -> JsonValue:
            return await host.capability(kind, value)

        async def vm_handle(kind: Capability, value: JsonValue) -> JsonValue:
            if kind is Capability.RUN:
                return await runtime.run(value)
            if kind is Capability.CANCEL:
                return await runtime.cancel(value)
            if kind is Capability.MODEL:
                return await vm_models.complete(value)
            if kind is Capability.MODEL_INFO:
                return await vm_models.info(value)
            raise TransportError("denied", "this runtime makes no MCP request")

        host_channel = Channel(lambda text: vm_channel.receive(text), host_handle)
        vm_channel = Channel(lambda text: host_channel.receive(text), vm_handle)
        vm_models = RuntimeModels(models, frozenset({"main"}), vm_channel)
        host = HostLoops(
            host_channel,
            frozenset({PROJECT}),
            requests=checks,
            listings=cast(WorkerListings, checks),
            hub=hub,
        )
        runtime = RuntimeLoops(vm_channel, models, tmp_path / "scratch")
        runtime.scratch.mkdir()
        service.harness.main = Role(
            CallbackModel(host_channel, "main", role="main", profile=ModelProfile(alias="main")),
            "main",
        )
        service.harness.mcp = ConnectorAccess(
            host, hub, managed((SERVER,), dict.fromkeys(hub.projects, (SERVER,)))
        )

        async def runner(
            model: ChatModel, toolbox: Toolbox, task: str | None, **options: Any
        ) -> Transcript:
            return await host.run(model, toolbox, task, **options)

        service.harness.loop_runner = runner
        service.harness.prepare_attempt = lambda admitted: host.model_scope()
        found.service, found.host = service, host
        found.host_channel, found.vm_channel = host_channel, vm_channel
        try:
            yield found
        finally:
            for each in found.connectors:
                await each.close()
            await hub.close()
            await runtime.close()
            await host_channel.close()
            await vm_channel.close()
            await models.close()


async def start(found: SimpleNamespace) -> tuple[asyncio.Task[Any], str]:
    """The user's message starts the run: its task, and the run's name."""
    service = found.service
    service.runs.post(PROJECT, SESSION, "msg-mcp", "Find SNOVA", author="user")
    assert await service.start_selected(PROJECT, SESSION)
    task = service.active[PROJECT, SESSION].task
    assert task is not None
    lease = await eventually(
        lambda: service.runs.lease(PROJECT, SESSION), timeout=30, describe="the run's lease"
    )
    return task, lease.run


async def stop(found: SimpleNamespace, task: asyncio.Task[Any], run: str) -> float:
    """The user's Stop; how long the run then took to end."""
    service = found.service
    loop = asyncio.get_running_loop()
    began = loop.time()
    service.runs.cancel(PROJECT, SESSION, run)
    await service.maintenance_tick()
    with contextlib.suppress(AssertionError):
        await eventually(lambda: task.done(), timeout=4 * STOP_WITHIN)
    return loop.time() - began


def tool_dispatched(found: SimpleNamespace) -> bool:
    """Whether the host handles the run's tool call now."""
    return any(prepared.tool_call is None and prepared.intent is not None
               for prepared in found.host.attempts.values())  # fmt: skip


def calls_sent(found: SimpleNamespace) -> list[dict[str, Any]]:
    return [asked for each in found.connectors for asked in each.asked
            if asked["method"] == "tools/call"]  # fmt: skip


def work_of(found: SimpleNamespace, run: str) -> tuple[str, str | None] | None:
    work = WorkRecords(found.service.stores.projects.control).for_run(PROJECT, SESSION, run)
    return None if work is None else (work.state, work.reason)


async def held(value: dict[str, Any], connector: Connector, request: int = 7) -> JsonValue:
    """The policy middleware's hold of a call, which the host confirms for this very relayed
    call, as the connector says it."""
    confirming = RequestConfirmation(
        attempt=value["attempt"],
        request=request,
        reason="approval_required",
        server=value["server"],
        method="tools/call",
        tool=value["params"]["name"],
        arguments=parameters_digest(value["params"]),
    )
    await connector.call(Capability.CONFIRM_REQUEST, payload(confirming))
    failure = McpFailure(
        kind="approval_required", message="the call waits for approval", request=request
    )
    return payload(McpAnswer(failure=failure))


async def test_a_stop_while_the_call_waits_for_its_connector_says_it_did_not_run(
    harness: Harness, tmp_path: Path
) -> None:
    """The user stops a confined run whose connector call waits for its project's
    connector, which went after the run's listing: the run ends within ``STOP_WITHIN``,
    cancelled, without waiting the connector out, and since nothing was sent, the call's
    kept result says it did not run, as for a call the Stop met before the toolbox."""
    clock = FakeClock()
    box: dict[str, SimpleNamespace] = {}

    async def drop() -> None:
        await box["found"].connectors[0].close()

    async def answer(value: dict[str, Any]) -> JsonValue:
        return answered(PROJECT, value)

    async with connector_run(
        harness,
        tmp_path,
        Reply(calls=[call(READ_TOOL, query="SNOVA")], before=drop),
        Reply("Done."),
        answer=answer,
        clock=clock,
    ) as found:
        box["found"] = found
        task, run = await start(found)
        await eventually(
            lambda: tool_dispatched(found) and clock.sleepers >= 1,
            timeout=30,
            describe="the call waiting for its connector",
        )
        took = await stop(found, task, run)
        if not task.done():
            clock.advance(200)
        record = saved(harness, run)
        sent = calls_sent(found)
    assert sent == []
    assert took < STOP_WITHIN, f"the Stop took {took:.1f} s"
    assert record is not None
    assert record.stopped == "cancelled", record
    assert stopped_in(record, READ_TOOL, ran=False) is None


async def test_a_stop_while_the_call_waits_for_a_slot_says_it_did_not_run(
    harness: Harness, tmp_path: Path
) -> None:
    """As above, the call waiting for a slot of its project's connector, which other
    attempts' requests keep busy (CS-14): it did not run, and its wait keeps no slot."""
    release = asyncio.Event()
    busy: list[asyncio.Task[McpAnswer]] = []
    box: dict[str, SimpleNamespace] = {}
    other_run = "20261128T120000000000Z-main"
    other = Ownership(project=PROJECT, session="s-other", work=other_run, run=other_run, epoch=1)

    async def answer(value: dict[str, Any]) -> JsonValue:
        if value["session"] == other.session:
            await release.wait()  # the other attempts' requests
        return answered(PROJECT, value)

    async def fill() -> None:
        """Every slot taken by another attempt's request, as the model thinks."""
        hub, connector = box["found"].hub, box["found"].connectors[0]
        busy.extend(
            asyncio.create_task(
                hub.request(
                    PROJECT,
                    f"cap-{index:048x}",
                    other,
                    lambda: None,
                    server=SERVER,
                    method="tools/list",
                    params={},
                    session=other.session,
                    run=None,
                    call=None,
                )
            )
            for index in range(CONNECTOR_CALLS)
        )
        await eventually(
            lambda: (
                sum(1 for asked in connector.asked if asked["session"] == other.session)
                == CONNECTOR_CALLS
            ),
            timeout=10,
        )

    async with connector_run(
        harness,
        tmp_path,
        Reply(calls=[call(READ_TOOL, query="SNOVA")], before=fill),
        Reply("Done."),
        answer=answer,
    ) as found:
        box["found"] = found
        try:
            task, run = await start(found)
            link = await eventually(lambda: found.hub.current(PROJECT), timeout=30)
            await eventually(
                lambda: tool_dispatched(found) and bool(link.slots._waiters),
                timeout=30,
                describe="the call waiting for a slot",
            )
            took = await stop(found, task, run)
        finally:
            release.set()
            await asyncio.gather(*busy, return_exceptions=True)
        record = saved(harness, run)
        await eventually(lambda: link.slots._value == CONNECTOR_CALLS, timeout=5)
    assert calls_sent(found) == []
    assert took < STOP_WITHIN, f"the Stop took {took:.1f} s"
    assert record is not None
    assert record.stopped == "cancelled", record
    assert stopped_in(record, READ_TOOL, ran=False) is None


async def test_a_stop_once_the_calls_request_was_sent_says_what_it_did_is_not_known(
    harness: Harness, tmp_path: Path
) -> None:
    """The other side: a Stop that meets a call whose request's frame the hub wrote, held
    by the connector, never says it did not run: it was abandoned as it ran, its effect
    unknown (RS-11)."""
    asked = asyncio.Event()
    let_go = asyncio.Event()

    async def answer(value: dict[str, Any]) -> JsonValue:
        if value["method"] == "tools/call":
            asked.set()
            await let_go.wait()
        return answered(PROJECT, value)

    async with connector_run(
        harness,
        tmp_path,
        Reply(calls=[call(READ_TOOL, query="SNOVA")]),
        Reply("Done."),
        answer=answer,
    ) as found:
        try:
            task, run = await start(found)
            await asyncio.wait_for(asked.wait(), 30)
            took = await stop(found, task, run)
            record = saved(harness, run)
        finally:
            let_go.set()
    assert took < STOP_WITHIN, f"the Stop took {took:.1f} s"
    assert record is not None
    assert record.stopped == "cancelled", record
    assert stopped_in(record, READ_TOOL) is None  # "while this call ran", effect unknown


async def test_a_stop_while_the_call_is_held_for_approval_says_what_it_did_is_not_known(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other side again: a call held for the user's answer reached its connector, whose
    policy middleware held it, so a Stop that meets it waiting between its tries never says
    it did not run: it was abandoned as it ran, its effect unknown, and its card ends."""
    monkeypatch.setattr(connectors_module, "APPROVAL_POLL", (0.05, 0.05))
    waiting = asyncio.Event()
    box: dict[str, SimpleNamespace] = {}
    tries: list[float] = []

    async def answer(value: dict[str, Any]) -> JsonValue:
        if value["method"] != "tools/call":
            return answered(PROJECT, value)
        tries.append(asyncio.get_running_loop().time())
        if len(tries) >= 2:
            waiting.set()  # asked again: the call waits for the user between its tries
        return await held(value, box["found"].connectors[0])

    async with connector_run(
        harness,
        tmp_path,
        Reply(calls=[call(READ_TOOL, query="SNOVA")]),
        Reply("Done."),
        answer=answer,
    ) as found:
        box["found"] = found
        task, run = await start(found)
        await asyncio.wait_for(waiting.wait(), 30)
        took = await stop(found, task, run)
        record = saved(harness, run)
        events = all_events(harness, run)
    assert took < STOP_WITHIN, f"the Stop took {took:.1f} s"
    assert record is not None
    assert record.stopped == "cancelled", record
    assert stopped_in(record, READ_TOOL) is None  # "while this call ran", effect unknown
    cards = [e.data["permission_request"] for e in events
             if e.kind == "waiting" and "permission_request" in e.data]  # fmt: skip
    assert cards == [7, None], cards


async def test_a_lost_runtime_ends_its_approval_held_call_at_once(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runtime's connection closes while the run's connector call waits for the user's
    answer to its permission request, which the policy middleware held unmade: the call
    owns no effect, so the host's drain ends it at once rather than asking the connector
    again until ``MAX_APPROVAL_WAIT``, and the run ends interrupted, for a Resume, its call
    left open for it. Its card says the wait ended, and an answer after that makes no call:
    nothing asks the connector again."""
    monkeypatch.setattr(connectors_module, "APPROVAL_POLL", (0.05, 0.05))
    monkeypatch.setattr(connectors_module, "MAX_APPROVAL_WAIT", 6.0)
    waiting = asyncio.Event()
    approved = False
    box: dict[str, SimpleNamespace] = {}
    tries: list[float] = []

    async def answer(value: dict[str, Any]) -> JsonValue:
        if value["method"] != "tools/call":
            return answered(PROJECT, value)
        tries.append(asyncio.get_running_loop().time())
        if approved:
            return answered(PROJECT, value)
        if len(tries) >= 2:
            waiting.set()  # the toolbox asks again: the call waits for the user
        return await held(value, box["found"].connectors[0])

    async with connector_run(
        harness,
        tmp_path,
        Reply(calls=[call(READ_TOOL, query="SNOVA")]),
        Reply("Done."),
        answer=answer,
    ) as found:
        box["found"] = found
        task, run = await start(found)
        await asyncio.wait_for(waiting.wait(), 30)
        loop = asyncio.get_running_loop()
        lost = loop.time()
        closing = [
            asyncio.create_task(found.host_channel.close()),
            asyncio.create_task(found.vm_channel.close()),
        ]
        await eventually(lambda: task.done(), timeout=30, describe="the interrupted end")
        took = loop.time() - lost
        await asyncio.gather(*closing, return_exceptions=True)
        asked = len(tries)
        approved = True  # the user's answer, after the run ended
        await asyncio.sleep(0.5)
        later = len(tries) - asked
        work = work_of(found, run)
        control = found.service.stores.projects.control
        pending = ToolJournal(control).pending(PROJECT, SESSION, run)
        events = all_events(harness, run)
    assert took < 2.0, f"the run's interrupted end came {took:.1f} s after its runtime went"
    assert later == 0, f"the connector was asked {later} times after the run ended"
    assert work is not None
    assert work[0] != "stopped", work
    assert saved(harness, run) is None  # interrupted: no record, its call open for a Resume
    assert len(pending) == 1
    intent = ToolJournal(control).intent(PROJECT, SESSION, run, pending[0].operation_id)
    assert intent["tool"] == READ_TOOL
    cards = [e.data["permission_request"] for e in events
             if e.kind == "waiting" and "permission_request" in e.data]  # fmt: skip
    assert cards == [7, None], cards  # the wait's card, then its end


async def test_a_lost_runtime_ends_a_call_waiting_for_its_connector_at_once(
    harness: Harness, tmp_path: Path
) -> None:
    """The runtime's connection closes while the run's connector call waits for its
    project's connector, which went after the run's listing: nothing was sent, and the
    host's drain ends the wait at once, rather than at ``CONNECTOR_WAIT``."""
    clock = FakeClock()
    box: dict[str, SimpleNamespace] = {}

    async def drop() -> None:
        await box["found"].connectors[0].close()

    async def answer(value: dict[str, Any]) -> JsonValue:
        return answered(PROJECT, value)

    async with connector_run(
        harness,
        tmp_path,
        Reply(calls=[call(READ_TOOL, query="SNOVA")], before=drop),
        Reply("Done."),
        answer=answer,
        clock=clock,
    ) as found:
        box["found"] = found
        task, run = await start(found)
        await eventually(
            lambda: tool_dispatched(found) and clock.sleepers >= 1,
            timeout=30,
            describe="the call waiting for its connector",
        )
        closing = [
            asyncio.create_task(found.host_channel.close()),
            asyncio.create_task(found.vm_channel.close()),
        ]
        try:
            await eventually(lambda: task.done(), timeout=5, describe="the interrupted end")
        finally:
            if not task.done():
                clock.advance(200)
            await asyncio.gather(*closing, return_exceptions=True)
        work = work_of(found, run)
    assert calls_sent(found) == []
    assert work is not None
    assert work[0] != "stopped", work
