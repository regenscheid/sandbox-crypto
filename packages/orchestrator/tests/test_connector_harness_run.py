# SPDX-License-Identifier: MIT
"""A confined run's connector calls on connector sandboxes, through the harness
(docs/specs/connector-sandboxes.md, CS-12 to CS-14, CS-34, CS-37): the run waits once for
its project's connector before it lists (``offer.ready``), its toolbox's call goes to that
connector through control's hub, the worker is asked to withdraw a held call's request when
its retry names a later one (``Harness._supersede``), and the call's image, which the
connector publishes on its own channel, is kept as an artifact of the run by the host's real
attempt (``Prepared.publish``, ``check_owner``, ``CallBinaries``), named as the connector's.

The connector is a scripted peer on the hub's real ``/connector`` route; the model, the
worker and the runtime are ``loop_harness``'s and ``test_confinement_direct_run``'s."""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from typing import Any, cast

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pydantic import JsonValue

from sandbox_science.contracts.permission_requests import PermissionSupersession
from sandbox_science.orchestrator import connectors as connectors_module
from sandbox_science.orchestrator.confinement.connector_access import ConnectorAccess
from sandbox_science.orchestrator.confinement.connector_hub import ConnectorHub
from sandbox_science.orchestrator.confinement.host import HostLoops
from sandbox_science.orchestrator.confinement.listings import WorkerListings
from sandbox_science.orchestrator.confinement.models import CallbackModel, RuntimeModels
from sandbox_science.orchestrator.confinement.runtime_loop import RuntimeLoops
from sandbox_science.orchestrator.confinement.transport import Capability, Channel, TransportError
from sandbox_science.orchestrator.confinement.wire import (
    BinaryResult,
    McpAnswer,
    McpFailure,
    RequestConfirmation,
    payload,
)
from sandbox_science.orchestrator.harness import Role
from sandbox_science.orchestrator.loop import Transcript
from sandbox_science.orchestrator.mcp_direct import parameters_digest
from sandbox_science.orchestrator.model import ChatModel, ModelGateway
from sandbox_science.orchestrator.model_profiles import ModelProfile
from sandbox_science.orchestrator.tools import Toolbox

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
from .test_run_service import records, serving

pytestmark = pytest.mark.slow

TOKEN = "test-secret-connector-harness-run-" + "0" * 16
IMAGE = b"\x89PNG\r\n\x1a\n" + bytes(range(32))


async def test_a_runs_call_goes_to_its_projects_connector_through_the_harness(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connectors_module, "APPROVAL_POLL", (0.05, 0.05))
    registration = tmp_path / "connector.json"
    register(registration, TOKEN)
    checks = Checks()
    hub = ConnectorHub(
        {PROJECT: registration},
        image_revision=REVISION,
        requests=checks,
        listings=cast(WorkerListings, checks),
    )
    events: list[str] = []
    connected = hub.connected

    async def ready(project: str) -> bool:
        events.append(f"ready {project}")
        return await connected(project)

    monkeypatch.setattr(hub, "connected", ready)
    listener = web.Application()
    listener.router.add_get("/connector", hub.accept)
    holds = [5, 9]
    kept: list[JsonValue] = []
    connector: Connector | None = None

    async def answer(asked: dict[str, Any]) -> JsonValue:
        assert connector is not None
        events.append(asked["method"])
        if asked["method"] == "tools/list":
            return answered(PROJECT, asked)
        if holds:
            held = holds.pop(0)
            # The middleware's hold, which the host confirms for this very relayed call.
            confirming = RequestConfirmation(
                attempt=asked["attempt"],
                request=held,
                reason="approval_required",
                server=asked["server"],
                method="tools/call",
                tool=asked["params"]["name"],
                arguments=parameters_digest(asked["params"]),
            )
            await connector.call(Capability.CONFIRM_REQUEST, payload(confirming))
            failure = McpFailure(
                kind="approval_required",
                message=f"the call waits for approval (permission request {held})",
                request=held,
            )
            return payload(McpAnswer(failure=failure))
        image = BinaryResult(
            attempt=asked["attempt"],
            call=asked["call"],
            mime="image/png",
            sha256=hashlib.sha256(IMAGE).hexdigest(),
            data_b64=base64.b64encode(IMAGE).decode(),
        )
        reply = await connector.call(Capability.PUBLISH_MCP_BINARY, payload(image))
        kept.append(reply)
        note = cast(dict[str, Any], reply)["note"]
        result: dict[str, JsonValue] = {
            "content": [
                {"type": "text", "text": "SNOVA found"},
                {"type": "text", "text": note},
            ]
        }
        return payload(McpAnswer(result=result))

    superseded: list[tuple[int, PermissionSupersession]] = []
    async with (
        TestServer(listener, host="127.0.0.1") as server,
        aiohttp.ClientSession() as session,
        serving(
            harness, Reply(calls=[call(READ_TOOL, query="SNOVA")]), Reply("Done."), serve=False
        ) as service,
    ):
        connector = await open_connector(
            session, str(server.make_url("/connector")), PROJECT, token=TOKEN
        )
        connector.answer = answer
        await connector.hello()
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

        async def supersede(seq: int, asked: PermissionSupersession) -> None:
            superseded.append((seq, asked))

        monkeypatch.setattr(service.harness.client, "supersede_permission_request", supersede)

        async def runner(
            model: ChatModel, toolbox: Toolbox, task: str | None, **options: Any
        ) -> Transcript:
            return await host.run(model, toolbox, task, **options)

        service.harness.loop_runner = runner
        service.harness.prepare_attempt = lambda admitted: host.model_scope()
        try:
            service.runs.post(PROJECT, SESSION, "msg-mcp", "Find SNOVA", author="user")
            assert await service.start_selected(PROJECT, SESSION)
            task = service.active[PROJECT, SESSION].task
            assert task is not None
            await task
            (record,) = records(harness)
        finally:
            await connector.close()
            await hub.close()
            await runtime.close()
            await host_channel.close()
            await vm_channel.close()
            await models.close()
    # One wait for the connector, before the run's listing; then the call, held twice.
    assert events == [f"ready {PROJECT}", "tools/list", *["tools/call"] * 3]
    assert record.failure is None
    (tool,) = record.tools
    assert tool["tool"] == READ_TOOL
    assert tool["connector"] == SERVER
    # The retry named a later request: the worker was asked to withdraw the first, for it.
    assert superseded == [(5, PermissionSupersession(project_id=PROJECT, by=9))]
    assert tool["permission_request"] == 9
    assert tool["superseded_requests"] == [5]
    # The image the connector published is the run's artifact, named as the connector's.
    (item,) = cast(list[dict[str, Any]], tool["mcp_binaries"])
    assert (item["source"], item["media_type"]) == ("connector", "image/png")
    assert item["artifact"]
    assert item["sha256"] == hashlib.sha256(IMAGE).hexdigest()
    (reply,) = kept
    assert cast(dict[str, Any], reply)["artifact"] == item["artifact"]
