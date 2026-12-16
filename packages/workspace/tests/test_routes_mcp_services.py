# SPDX-License-Identifier: MIT
"""MCP inventory is read-only, project-scoped and never a live availability claim; its
tools are the project's client's latest reported listing, which the worker keeps (D98).
On connector sandboxes each project lists the services control's status names for it, in
control's states (docs/specs/connector-sandboxes.md, CS-20); on the direct path its one
project lists every configured service."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, unused_port

from sandbox_science.contracts.classifications import ListedToolView, ReportedListing
from sandbox_science.contracts.worker import PROTOCOL_HEADER, PROTOCOL_VERSION
from sandbox_science.orchestrator.mcp_canaries import CanaryResult, CanaryStore
from sandbox_science.orchestrator.projects import ProjectStore
from sandbox_science.workspace.mcp_metadata import MAX_DRAINING, AvailabilityClient
from sandbox_science.workspace.mcp_services import UNREADABLE, McpInventory, ServiceConfig
from sandbox_science.workspace.monitor import ProjectMonitor

from .authentik_support import ADMINS, USERS, Authentik, as_user
from .route_support import (
    AWAY_SINCE,
    CHECK_TOKEN,
    CONNECTOR_STATUS,
    FakeControl,
    ServerFactory,
    error_of,
    fake_control,
    origin,
    refusing_port,
    workspace,
)

ClientFactory = Callable[..., Awaitable[TestClient[Any, Any]]]


async def test_mcp_inventory_scopes_config_and_dates_run_observations(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    projects = ProjectStore(state_dir)
    earlier = next(projects.iter_runs("p1", "a"))
    record = projects.run("p1", "a", earlier.name)
    when = datetime(2026, 10, 18, 12, tzinfo=UTC)
    projects.save_run(
        record.model_copy(
            update={
                "run_id": "mcp-inventory-test",
                "started_at": when,
                "ended_at": when,
                "summaries": {
                    "connectors": {
                        "servers": {"papers": 3},
                        "unavailable": {"private": "test-secret-never-forwarded"},
                        "loaded": [{"name": "fetch", "sha256": "test-secret-never-forwarded"}],
                    }
                },
            }
        )
    )
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        mcp_project="p1",
        mcp_inventory=(
            ServiceConfig(name="papers", purpose="Retrieve research papers"),
            ServiceConfig(name="private", purpose="Private archive"),
        ),
    )
    response = await client.get("/api/v0/projects/p1/mcp-services")
    assert response.status == 200
    assert response.headers["Cache-Control"] == "no-store"
    body = await response.text()
    assert "test-secret-never-forwarded" not in body
    found = McpInventory.model_validate_json(body)
    assert [service.name for service in found.services] == ["papers", "private"]
    assert [
        (service.observation.status, service.observation.listed_tools)
        for service in found.services
        if service.observation
    ] == [("listed", 3), ("unavailable", None)]
    assert all(
        service.observation and service.observation.session == "a" for service in found.services
    )
    assert found.inspected_runs >= 1
    other = McpInventory.model_validate_json(
        await (await client.get("/api/v0/projects/p2/mcp-services")).text()
    )
    assert other.services == []
    assert (await client.get("/api/v0/projects/no-such-project/mcp-services")).status == 404
    assert (await client.get("/api/v0/projects/p1/mcp-services?probe=1")).status == 400


async def test_unconfigured_mcp_inventory_does_not_infer_services_from_runs(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    client = await workspace(aiohttp_client, state_dir, static_dir)
    found = McpInventory.model_validate_json(
        await (await client.get("/api/v0/projects/p1/mcp-services")).text()
    )
    assert found.services == []
    assert found.inspected_runs == 0
    assert (found.path, found.connector, found.status_at) == ("none", None, None)


async def test_on_the_direct_path_only_its_project_lists_the_services(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """The direct path serves its one project: p2's view lists no service and names no
    other project, so it never shows services its runs cannot use; p1's lists them, with
    no state of control's, which gives none there."""
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        mcp_project="p1",
        mcp_inventory=(ServiceConfig(name="papers", purpose="Find papers"),),
    )
    body = await (await client.get("/api/v0/projects/p2/mcp-services")).text()
    other = McpInventory.model_validate_json(body)
    assert (other.services, other.path) == ([], "none")
    assert "p1" not in body
    bound = McpInventory.model_validate_json(
        await (await client.get("/api/v0/projects/p1/mcp-services")).text()
    )
    assert [service.name for service in bound.services] == ["papers"]
    assert bound.path == "direct"
    assert (bound.services[0].state, bound.connector, bound.status_at) == (None, None, None)


async def test_recent_delegated_runs_do_not_hide_main_service_observation(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    projects = ProjectStore(state_dir)
    earlier = next(projects.iter_runs("p1", "a"))
    record = projects.run("p1", "a", earlier.name)
    when = datetime(2026, 10, 18, 12, tzinfo=UTC)
    main = projects.save_run(
        record.model_copy(
            update={
                "run_id": "mcp-main",
                "started_at": when,
                "ended_at": when,
                "summaries": {"connectors": {"servers": {"papers": 4}}},
            }
        )
    )
    for index in range(9):
        started = when + timedelta(seconds=index + 1)
        projects.save_run(
            record.model_copy(
                update={
                    "run_id": f"mcp-delegated-{index}",
                    "role": "delegated",
                    "parent": main.name,
                    "delegation": f"delegation-{index}",
                    "started_at": started,
                    "ended_at": started,
                    "summaries": {},
                }
            )
        )
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        mcp_project="p1",
        mcp_inventory=(ServiceConfig(name="papers", purpose="Find papers"),),
    )
    found = McpInventory.model_validate_json(
        await (await client.get("/api/v0/projects/p1/mcp-services")).text()
    )
    assert found.services[0].observation is not None
    assert found.services[0].observation.run == main.name
    assert found.services[0].observation.listed_tools == 4


async def test_each_service_shows_its_latest_canary_beside_the_users_check(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    from sandbox_science.orchestrator.mcp_canaries import CanaryResult, CanaryStore

    projects = ProjectStore(state_dir)
    canaries = CanaryStore(projects.control)
    when = datetime(2026, 10, 25, 12, tzinfo=UTC)
    canaries.record(CanaryResult("papers", when, "listed", 12, "d" * 64, 340, None))
    later = when + timedelta(minutes=15)
    canaries.record(CanaryResult("papers", later, "timeout", None, None, 15000, "timeout"))
    canaries.record(CanaryResult("unconfigured", later, "listed", 1, "e" * 64, 5, None))
    # On the direct path its canaries, which name no project, are shown; a connector
    # project's of the same server is not.
    newest = later + timedelta(minutes=1)
    canaries.record(CanaryResult("papers", newest, "listed", 3, "f" * 64, 9, None, "p1"))
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        mcp_project="p1",
        mcp_inventory=(
            ServiceConfig(name="papers", purpose="Retrieve research papers"),
            ServiceConfig(name="private", purpose="Private archive"),
        ),
    )
    response = await client.get("/api/v0/projects/p1/mcp-services")
    assert response.status == 200
    raw = await response.json()
    assert raw["services"][0]["canary"] == {
        "at": "2026-10-25T12:15:00Z",
        "status": "timeout",
        "tool_count": None,
        "elapsed_ms": 15000,
    }
    found = McpInventory.model_validate(raw)
    papers, private = found.services
    assert papers.canary is not None
    assert papers.canary.at == later
    # No canary for a service yet; the user's own check is a separate field, untouched.
    assert private.canary is None
    assert papers.availability is None
    # A server the project does not configure stays out, canary or not.
    assert [service.name for service in found.services] == ["papers", "private"]
    assert "digest" not in await response.text()


async def test_the_users_check_is_same_origin_and_asks_the_control_service(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """Check availability: one listing by the agent runtime's client, asked of the control
    service with the workspace's token (D98); it never calls a tool, and only its status
    reaches the browser."""
    from aiohttp import web

    from sandbox_science.workspace.mcp_metadata import AvailabilityClient

    from .route_support import origin

    token = "test-secret-workspace-check-0123456789abcdef"
    asked: list[str] = []
    healthy = True

    async def check(request: web.Request) -> web.Response:
        assert request.headers["Authorization"] == f"Bearer {token}"
        body = await request.json()
        assert body["project"] == "p1"  # the direct path's check names its project too
        asked.append(body["server"])
        if not healthy:
            return web.Response(status=503)
        return web.json_response(
            {"status": "listed", "tool_count": 4, "digest": "d" * 64, "error_kind": None}
        )

    app = web.Application()
    app.router.add_post("/mcp-check", check)
    control = await aiohttp_client(app)
    checks = AvailabilityClient(str(control.make_url("")).rstrip("/"), token, interval=0)
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        mcp_project="p1",
        mcp_inventory=(ServiceConfig(name="papers", purpose="Research"),),
        mcp_checks=checks,
    )
    path = "/api/v0/projects/p1/mcp-services"
    first = await (await client.get(path)).json()
    assert first["checks"] is True
    assert first["services"][0]["availability"] is None
    assert asked == []  # viewing checks nothing
    assert (await client.post(path + "/papers/check", json={})).status == 403
    checked = await client.post(path + "/papers/check", json={}, headers=origin(client))
    assert checked.status == 200
    said = await checked.json()
    assert (said["status"], said["tool_count"]) == ("listed", 4)
    assert asked == ["papers"]
    shown = await (await client.get(path)).json()
    assert shown["services"][0]["availability"]["status"] == "listed"
    assert token not in str(shown)
    assert "digest" not in str(shown)
    assert (
        await client.post(path + "/unknown/check", json={}, headers=origin(client))
    ).status == 404
    healthy = False
    assert (
        await (await client.post(path + "/papers/check", json={}, headers=origin(client))).json()
    )["status"] == "unavailable"
    anonymous = await workspace(aiohttp_client, state_dir, static_dir, login=False)
    assert (
        await anonymous.post(path + "/papers/check", json={}, headers=origin(anonymous))
    ).status == 401
    # Without a check configured, the check says so; the view still shows the services.
    unchecked = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        mcp_project="p1",
        mcp_inventory=(ServiceConfig(name="papers", purpose="Research"),),
    )
    refused = await unchecked.post(path + "/papers/check", json={}, headers=origin(unchecked))
    assert refused.status == 503
    assert (await (await unchecked.get(path)).json())["checks"] is False


class Listings:
    """The worker's reported listings, as its client reads them."""

    def __init__(self, found: list[ReportedListing] | Exception) -> None:
        self.found = found
        self.asked: list[str] = []

    async def mcp_listings(self, project_id: str) -> list[ReportedListing]:
        self.asked.append(project_id)
        if isinstance(self.found, Exception):
            raise self.found
        return self.found


REPORTED = ReportedListing(
    server="papers",
    reported_at=datetime(2026, 10, 26, 9, tzinfo=UTC),
    session="a",
    run="main-1",
    listing="f" * 64,
    drifted=False,
    tools=[
        ListedToolView(name="search", hint="read", effect="read", classified=True, action="allow"),
        ListedToolView(
            name="submit", hint="write", effect="write", classified=True, action="escalate"
        ),
        ListedToolView(
            name="new_tool", hint="read", effect="read", classified=False, action="deny"
        ),
    ],
)


async def test_the_tools_are_the_runtimes_latest_reported_listing(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """The Tools tab reads the latest listing the agent runtime's client reported, which the
    worker keeps, each tool with its class in force and its decision; a service with none
    says that no listing has been reported yet."""
    source = Listings([REPORTED])
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        mcp_project="p1",
        mcp_inventory=(
            ServiceConfig(name="papers", purpose="Research"),
            ServiceConfig(name="private", purpose="Private archive"),
        ),
        mcp_listings=source,
    )
    found = McpInventory.model_validate_json(
        await (await client.get("/api/v0/projects/p1/mcp-services")).text()
    )
    papers, private = found.services
    assert papers.listing_state == "reported"
    assert papers.listing == REPORTED
    assert papers.listing is not None
    assert [(tool.name, tool.action) for tool in papers.listing.tools] == [
        ("search", "allow"),
        ("submit", "escalate"),
        ("new_tool", "deny"),
    ]
    assert (private.listing_state, private.listing) == ("none", None)
    assert source.asked == ["p1"]
    # Another project's view never asks the worker for this one's.
    await client.get("/api/v0/projects/p2/mcp-services")
    assert source.asked == ["p1"]


async def test_a_worker_that_cannot_be_asked_leaves_the_listing_unavailable(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    from sandbox_science.contracts import ErrorKind
    from sandbox_science.orchestrator.worker_client import WorkerAPIError

    for source in (Listings(WorkerAPIError(ErrorKind.UNAVAILABLE, "down", 503)), None):
        client = await workspace(
            aiohttp_client,
            state_dir,
            static_dir,
            mcp_project="p1",
            mcp_inventory=(ServiceConfig(name="papers", purpose="Research"),),
            mcp_listings=source,
        )
        response = await client.get("/api/v0/projects/p1/mcp-services")
        assert response.status == 200
        (papers,) = McpInventory.model_validate_json(await response.text()).services
        assert (papers.listing_state, papers.listing) == ("unavailable", None)


async def test_the_user_turns_a_configured_connector_off_and_back_on(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        mcp_project="p1",
        mcp_inventory=(
            ServiceConfig(name="papers", purpose="Retrieve research papers"),
            ServiceConfig(name="web", purpose="Fetch web pages"),
        ),
    )
    path = "/api/v0/projects/p1/mcp-services/settings"
    origin = {"Origin": str(client.make_url("/")).rstrip("/")}
    first = await (await client.get(path)).json()
    assert (first["revision"], first["configured"], first["disabled"]) == (0, ["papers", "web"], [])

    async def change(body: dict[str, object], status: int = 200) -> Any:
        response = await client.post(path, json=body, headers=origin)
        assert response.status == status, await response.text()
        return await response.json()

    off = await change({"expected": 0, "disabled": ["web"], "operation_id": "off-1"})
    assert (off["revision"], off["disabled"], off["replayed"]) == (1, ["web"], False)
    again = await change({"expected": 0, "disabled": ["web"], "operation_id": "off-1"})
    assert (again["revision"], again["replayed"]) == (1, True)
    await change({"expected": 0, "disabled": [], "operation_id": "on-1"}, status=409)
    on = await change({"expected": 1, "disabled": [], "operation_id": "on-1"})
    assert (on["revision"], on["disabled"]) == (2, [])
    # Narrowing only: a service the launcher does not configure cannot be named.
    refused = await change(
        {"expected": 2, "disabled": ["elsewhere"], "operation_id": "x"}, status=400
    )
    assert "not a configured connector" in refused["error"]["message"]
    await change({"expected": 2, "disabled": ["web"], "operation_id": "y", "author": 1}, 400)
    for headers in ({}, {"Origin": "https://untrusted.invalid"}):
        response = await client.post(
            path, json={"expected": 2, "disabled": ["web"], "operation_id": "z"}, headers=headers
        )
        assert response.status == 403
    # Another project has no configured connectors to turn off.
    other = await (await client.get("/api/v0/projects/p2/mcp-services/settings")).json()
    assert other["configured"] == []


async def test_with_an_admin_group_turning_a_connector_back_on_is_the_admins(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """D104: turning a configured service off narrows and is every user's; turning one
    back on widens what agents may reach, and needs the admin group."""
    authentik = Authentik()
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        login=False,
        mcp_project="p1",
        mcp_inventory=(
            ServiceConfig(name="papers", purpose="Retrieve research papers"),
            ServiceConfig(name="web", purpose="Fetch web pages"),
        ),
        forward_auth=authentik.verifier(ADMINS),
    )
    path = "/api/v0/projects/p1/mcp-services/settings"
    member = {**as_user(authentik.token("bob")), "Origin": str(client.make_url("/")).rstrip("/")}
    admin = {**member, **as_user(authentik.token("carol", (USERS, ADMINS)))}

    async def change(body: dict[str, object], who: dict[str, str], status: int = 200) -> Any:
        response = await client.post(path, json=body, headers=who)
        assert response.status == status, await response.text()
        return await response.json()

    off = await change({"expected": 0, "disabled": ["papers", "web"], "operation_id": "o"}, member)
    assert off["disabled"] == ["papers", "web"]
    refused = await change({"expected": 1, "disabled": ["web"], "operation_id": "p"}, member, 403)
    assert refused["error"]["kind"] == "policy_denied"
    # Keeping what is off and the same again: no widening, every user's.
    same = await change({"expected": 1, "disabled": ["web", "papers"], "operation_id": "q"}, member)
    assert same["revision"] == 1
    on = await change({"expected": 1, "disabled": ["web"], "operation_id": "r"}, admin)
    assert (on["revision"], on["disabled"]) == (2, ["web"])


DEPLOYMENT = (
    ServiceConfig(name="papers", purpose="Retrieve research papers"),
    ServiceConfig(name="web", purpose="Fetch web pages"),
    ServiceConfig(name="archive", purpose="Named for no project"),
)
"""The deployment's services, as the launcher gives them on connector sandboxes."""
POLICY = "sha256:" + "a" * 64


def other_projects(state_dir: Path) -> None:
    """p3, which no connector serves, beside p1 and p2; and a canary of each connector
    project and of the direct path, of the same server at different times."""
    from sandbox_science.orchestrator.mcp_canaries import CanaryResult, CanaryStore

    projects = ProjectStore(state_dir)
    projects.create("p3", "minimal", POLICY)
    canaries = CanaryStore(projects.control)
    when = datetime(2026, 11, 29, 10, 5, tzinfo=UTC)
    canaries.record(CanaryResult("papers", when, "listed", 12, "d" * 64, 340, None, "p1"))
    later = when + timedelta(minutes=1)
    canaries.record(CanaryResult("papers", later, "unavailable", None, None, 8, "x", "p2"))
    newest = later + timedelta(minutes=1)
    canaries.record(CanaryResult("papers", newest, "listed", 7, "e" * 64, 21, None))
    projects.close()


async def connector_workspace(
    aiohttp_client: ClientFactory,
    aiohttp_server: ServerFactory,
    state_dir: Path,
    static_dir: Path,
    **options: Any,
) -> tuple[TestClient[Any, Any], FakeControl]:
    """The workspace on connector sandboxes: the deployment's services and control's
    routes, no project of the launcher's."""
    control, checks = await fake_control(aiohttp_server)
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        mcp_inventory=DEPLOYMENT,
        mcp_checks=checks,
        **options,
    )
    return client, control


async def inventory_of(client: TestClient[Any, Any], project: str) -> tuple[McpInventory, str]:
    response = await client.get(f"/api/v0/projects/{project}/mcp-services")
    assert response.status == 200, await response.text()
    text = await response.text()
    return McpInventory.model_validate_json(text), text


async def test_each_project_lists_its_own_services_in_controls_states(
    aiohttp_client: ClientFactory, aiohttp_server: ServerFactory, state_dir: Path, static_dir: Path
) -> None:
    """CS-20: p1's services are those control's status names for it, papers served with
    p1's own canary and web out of its policy, with its connection and the one draining;
    p2's papers is unavailable since its connector went, with p2's canary; p3, which no
    connector serves, lists none. A service control names for no project is never
    listed, and no project's view shows another's canary or state."""
    other_projects(state_dir)
    client, control = await connector_workspace(
        aiohttp_client, aiohttp_server, state_dir, static_dir
    )
    p1, text = await inventory_of(client, "p1")
    assert (p1.path, p1.checks, p1.status_unavailable) == ("connectors", True, None)
    assert p1.status_at is not None
    assert [(item.name, item.state) for item in p1.services] == [
        ("papers", "served"),
        ("web", "not_in_policy"),
    ]
    papers, web_service = p1.services
    assert papers.since == datetime(2026, 11, 29, 10, tzinfo=UTC)
    assert papers.canary is not None
    assert (papers.canary.status, papers.canary.tool_count) == ("listed", 12)  # p1's own
    assert (web_service.since, web_service.canary) == (None, None)
    assert p1.connector is not None
    assert (p1.connector.connected, p1.connector.since) == (True, papers.since)
    assert [(item.since.minute, item.requests) for item in p1.connector.draining] == [(58, 2)]
    assert "archive" not in text
    p2, text = await inventory_of(client, "p2")
    assert p2.path == "connectors"
    (away,) = p2.services
    assert (away.name, away.state) == ("papers", "connector_unavailable")
    assert away.since == datetime(2026, 11, 29, 9, tzinfo=UTC)
    assert away.canary is not None
    assert (away.canary.status, away.canary.tool_count) == ("unavailable", None)  # p2's
    assert p2.connector is not None
    assert (p2.connector.connected, p2.connector.draining) == (False, [])
    assert "served" not in text
    assert "web" not in text
    p3, _ = await inventory_of(client, "p3")
    assert (p3.path, p3.services, p3.connector) == ("none", [], None)
    assert p3.status_at is not None  # control said so, then
    assert control.checked == []  # viewing checks nothing


async def test_where_control_cannot_be_asked_no_service_or_older_state_is_shown(
    aiohttp_client: ClientFactory, aiohttp_server: ServerFactory, state_dir: Path, static_dir: Path
) -> None:
    """Control's word, or none: once control refuses its status, p1's view lists no
    service, says why and keeps nothing of its earlier read; the Monitor and the settings
    say the same. An unreachable control is said to be so."""
    client, control = await connector_workspace(
        aiohttp_client, aiohttp_server, state_dir, static_dir
    )
    first, _ = await inventory_of(client, "p1")
    assert first.services[0].state == "served"
    control.down = True
    later, text = await inventory_of(client, "p1")
    assert (later.path, later.services, later.connector) == ("unknown", [], None)
    assert later.status_unavailable == "control refused it (HTTP 503)"
    assert later.status_at is not None
    assert "served" not in text
    assert "papers" not in text
    settings = await (await client.get("/api/v0/projects/p1/mcp-services/settings")).json()
    assert settings["configured"] == []
    refused = await client.post(
        "/api/v0/projects/p1/mcp-services/settings",
        json={"expected": 0, "disabled": ["papers"], "operation_id": "off-1"},
        headers=origin(client),
    )
    await error_of(refused, 503, "unavailable")
    with refusing_port() as url:
        from sandbox_science.workspace.mcp_metadata import AvailabilityClient

        gone = await workspace(
            aiohttp_client,
            state_dir,
            static_dir,
            mcp_inventory=DEPLOYMENT,
            mcp_checks=AvailabilityClient(url, CHECK_TOKEN, status_interval=0),
        )
        unreachable, _ = await inventory_of(gone, "p1")
    assert (unreachable.path, unreachable.services) == ("unknown", [])
    assert unreachable.status_unavailable == "control cannot be reached"


async def test_a_check_names_its_project_and_lists_through_its_connector_alone(
    aiohttp_client: ClientFactory, aiohttp_server: ServerFactory, state_dir: Path, static_dir: Path
) -> None:
    """A check names the project whose page asked, and control lists through that
    project's connector; a service its connector does not serve, out of its policy or
    named for another project only, is refused without asking control, as is every
    service of a project with no connector. Each project's view shows its own checks."""
    other_projects(state_dir)
    client, control = await connector_workspace(
        aiohttp_client, aiohttp_server, state_dir, static_dir
    )

    async def check(project: str, server: str) -> Any:
        return await client.post(
            f"/api/v0/projects/{project}/mcp-services/{server}/check",
            json={},
            headers=origin(client),
        )

    first = await check("p1", "papers")
    assert first.status == 200, await first.text()
    assert (await first.json())["tool_count"] == 1
    assert (await check("p2", "papers")).status == 200
    assert control.checked == [("p1", "papers"), ("p2", "papers")]
    for project, server in (("p1", "web"), ("p2", "web"), ("p3", "papers"), ("p1", "archive")):
        await error_of(await check(project, server), 404, "not_found")
    assert control.checked == [("p1", "papers"), ("p2", "papers")]
    p1, _ = await inventory_of(client, "p1")
    p2, _ = await inventory_of(client, "p2")
    assert p1.services[0].availability is not None
    assert p1.services[0].availability.tool_count == 1
    assert p2.services[0].availability is not None
    assert p2.services[0].availability.tool_count == 2  # its own, never p1's
    assert p1.services[1].availability is None
    control.down = True
    await error_of(await check("p1", "papers"), 503, "unavailable")
    assert len(control.checked) == 2


async def test_each_projects_settings_name_its_own_services(
    aiohttp_client: ClientFactory, aiohttp_server: ServerFactory, state_dir: Path, static_dir: Path
) -> None:
    """A project's user turns off only the services named for it: p2 cannot name web,
    which the deployment names for p1 alone, and p1's change leaves p2's settings alone."""
    client, _ = await connector_workspace(aiohttp_client, aiohttp_server, state_dir, static_dir)
    path = "/api/v0/projects/{}/mcp-services/settings"
    p1 = await (await client.get(path.format("p1"))).json()
    p2 = await (await client.get(path.format("p2"))).json()
    assert (p1["configured"], p2["configured"]) == (["papers", "web"], ["papers"])
    refused = await client.post(
        path.format("p2"),
        json={"expected": 0, "disabled": ["web"], "operation_id": "off-web"},
        headers=origin(client),
    )
    assert (
        "not a configured connector" in (await error_of(refused, 400, "invalid_request"))["message"]
    )
    changed = await client.post(
        path.format("p1"),
        json={"expected": 0, "disabled": ["web"], "operation_id": "off-web"},
        headers=origin(client),
    )
    assert (await changed.json())["disabled"] == ["web"]
    assert (await (await client.get(path.format("p2"))).json())["disabled"] == []


async def test_a_service_out_of_the_projects_policy_shows_no_canary(
    aiohttp_client: ClientFactory, aiohttp_server: ServerFactory, state_dir: Path, static_dir: Path
) -> None:
    """p1's web was served and its canaries listed it; its policy then left it out, so
    control's status says ``not_in_policy`` and gives it no canary. Neither its page nor
    the Monitor shows its last ``listed`` canary beside that state, which would read as
    its health."""
    store = ProjectStore(state_dir)
    when = datetime.now(UTC) - timedelta(hours=3)
    CanaryStore(store.control).record(
        CanaryResult("web", when, "listed", 12, "d" * 64, 340, None, "p1")
    )
    store.close()
    _, checks = await fake_control(aiohttp_server)
    client = await workspace(
        aiohttp_client, state_dir, static_dir, mcp_inventory=DEPLOYMENT, mcp_checks=checks
    )
    inventory, _ = await inventory_of(client, "p1")
    web_service = next(item for item in inventory.services if item.name == "web")
    monitor = ProjectMonitor.model_validate(
        await (await client.get("/api/v0/projects/p1/monitor")).json()
    )
    row = next(item for item in monitor.canaries if item.server == "web")
    assert web_service.state == "not_in_policy"
    assert (web_service.canary, row.canary) == (None, None)
    assert row.state == "not_in_policy"


async def test_a_connector_control_has_not_registered_is_down_never_out_of_policy(
    aiohttp_client: ClientFactory, aiohttp_server: ServerFactory, state_dir: Path, static_dir: Path
) -> None:
    """A connector project control has no registration of, as while its owner fences it or
    before its first connector registers, is one whose connector is down (CS-34): control's
    own status says each of its services is ``connector_unavailable`` since its connector
    went. Its page says so, with since when, and so does each of the Monitor's rows; its
    check is control's to answer, never refused as a project with no connector."""
    from sandbox_science.orchestrator.confinement.server import (
        ConnectorStatus,
        McpStatus,
        ProjectStatus,
        ServerStatus,
    )

    away = datetime(2026, 11, 29, 9, tzinfo=UTC)
    down = ServerStatus(state="connector_unavailable", since=away)
    status = McpStatus(
        projects={
            "p1": ProjectStatus(
                connector=ConnectorStatus(connected=False, since=away),
                servers={"papers": down, "web": down},
            )
        }
    )
    control, checks = await fake_control(aiohttp_server, status.model_dump(mode="json"))
    control.unregistered.add("p1")
    client = await workspace(
        aiohttp_client, state_dir, static_dir, mcp_inventory=DEPLOYMENT, mcp_checks=checks
    )
    found, _ = await inventory_of(client, "p1")
    assert found.path == "connectors"
    assert [(item.name, item.state, item.since) for item in found.services] == [
        ("papers", "connector_unavailable", away),
        ("web", "connector_unavailable", away),
    ]
    assert found.connector is not None
    assert (found.connector.connected, found.connector.since) == (False, away)
    checked = await client.post(
        "/api/v0/projects/p1/mcp-services/papers/check", json={}, headers=origin(client)
    )
    assert checked.status == 200, await checked.text()
    assert (await checked.json())["status"] == "unavailable"  # control's answer, shown
    assert control.checked == [("p1", "papers")]
    monitor = ProjectMonitor.model_validate(
        await (await client.get("/api/v0/projects/p1/monitor")).json()
    )
    assert [(row.server, row.state, row.since) for row in monitor.canaries] == [
        ("papers", "connector_unavailable", away),
        ("web", "connector_unavailable", away),
    ]


MANAGER = "test-secret-workspace-route-manager-0123456789"
"""The runtime manager's token on control's manager listener, in the row over control."""


def _private(path: Path, value: str) -> Path:
    path.write_text(value + "\n")
    path.chmod(0o600)
    return path


async def _worker_ready(request: web.Request) -> web.Response:
    return web.json_response(
        {"protocol": PROTOCOL_VERSION, "ready": True},
        headers={PROTOCOL_HEADER: str(PROTOCOL_VERSION)},
    )


async def test_a_project_its_owner_fences_reads_down_on_its_page_never_no_connector(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, tmp_path: Path
) -> None:
    """The fence over control's own routes, as the Kubernetes runtime manager makes it: its
    unregister leaves p1 with no registration, so control's status says each of p1's
    services is ``connector_unavailable`` and p1's page says its connector is down, its
    check going to control; registered with no server, as a revision that leaves every
    server out has it, p1's page says it has no connector."""
    from sandbox_science.orchestrator.confinement.server import (
        ConnectorAccessSettings,
        ControlSettings,
    )
    from sandbox_science.orchestrator.confinement.server import (
        create_app as control_app,
    )
    from sandbox_science.orchestrator.control import ControlStore
    from sandbox_science.orchestrator.control.store import store_path
    from sandbox_science.orchestrator.managed import (
        Actor,
        Assignment,
        ManagedRecords,
        Project,
        Server,
    )

    memory = tmp_path / "control-memory"
    worker = web.Application()
    worker.router.add_get("/v1/ready", _worker_ready)
    backend = TestServer(worker)
    await backend.start_server()
    settings = ControlSettings.model_validate(
        {
            "state_dir": tmp_path / "control-state",
            "worker": str(backend.make_url("")),
            "worker_token_file": _private(tmp_path / "worker.token", "test-secret-worker-0" * 2),
            "runtime_token_file": _private(tmp_path / "runtime.token", "test-secret-runtime" * 2),
            "generation": "runtime-test",
            "projects": ("p1",),
            "main": "main",
            "image_revision": "a" * 40,
            "manager_listen": f"127.0.0.1:{unused_port()}",
            "manager_token_sha256_file": _private(
                tmp_path / "manager.sha256", hashlib.sha256(MANAGER.encode()).hexdigest()
            ),
            "generation_file": tmp_path / "control-state" / "generation",
            "check_token_sha256_file": _private(
                tmp_path / "check.sha256", hashlib.sha256(CHECK_TOKEN.encode()).hexdigest()
            ),
            "connectors": ConnectorAccessSettings(
                listen=f"127.0.0.1:{unused_port()}", directory=memory, issued=True
            ),
        }
    )
    # The managed records give p1 both servers (MC-26), in the store control and the
    # workspace share, here two stores of the same records.
    operator = Actor(way="cli", name="operator")
    for state in (tmp_path / "control-state", state_dir):
        records = ManagedRecords(ControlStore(store_path(state)))
        records.add(operator, "project", "p1", Project())
        for server in ("papers", "web"):
            records.add(operator, "server", server, Server(about=f"{server}, as the records say"))
            records.add(operator, "assignment", f"p1/{server}", Assignment())
        records.control.close()
    try:
        async with TestServer(control_app(settings)) as control, aiohttp.ClientSession() as http:
            manager = f"http://{settings.manager_listen}"

            async def ask(route: str, body: dict[str, object]) -> int:
                async with http.post(
                    manager + route, json=body, headers={"Authorization": "Bearer " + MANAGER}
                ) as answered:
                    return answered.status

            url = str(control.make_url("")).rstrip("/")
            checks = AvailabilityClient(url, CHECK_TOKEN, interval=0, status_interval=0)
            client = await workspace(
                aiohttp_client, state_dir, static_dir, mcp_inventory=DEPLOYMENT, mcp_checks=checks
            )
            issue = {"request": "a" * 32, "project": "p1", "servers": ["papers", "web"]}
            assert await ask("/connectors/credentials", issue) == 200
            assert (
                await ask("/connectors/unregister", {"request": "b" * 32, "project": "p1"}) == 200
            )
            fenced, _ = await inventory_of(client, "p1")
            assert fenced.path == "connectors"
            assert [(item.name, item.state) for item in fenced.services] == [
                ("papers", "connector_unavailable"),
                ("web", "connector_unavailable"),
            ]
            assert all(item.since is not None for item in fenced.services)
            # The services' purposes are the records', in place of --mcp-service's (MC-26).
            assert [item.purpose for item in fenced.services] == [
                "papers, as the records say",
                "web, as the records say",
            ]
            checked = await client.post(
                "/api/v0/projects/p1/mcp-services/papers/check", json={}, headers=origin(client)
            )
            assert checked.status == 200, await checked.text()  # control's to answer
            left_out = {"request": "c" * 32, "project": "p1", "servers": []}
            assert await ask("/connectors/credentials", left_out) == 200
            none, _ = await inventory_of(client, "p1")
            assert [(item.name, item.state) for item in none.services] == [
                ("papers", "not_in_policy"),
                ("web", "not_in_policy"),
            ]
            refused = await client.post(
                "/api/v0/projects/p1/mcp-services/papers/check", json={}, headers=origin(client)
            )
            told = await error_of(refused, 404, "not_found")
            assert told["message"] == (
                "this project has no connector: its policy leaves every service out"
            )
    finally:
        await backend.close()


async def test_no_connector_and_a_connector_that_is_down_are_told_apart(
    aiohttp_client: ClientFactory, aiohttp_server: ServerFactory, state_dir: Path, static_dir: Path
) -> None:
    """A project with no connector, none being named for it or its policy leaving every
    service out, is refused a check before control is asked, saying it has none; a project
    whose connector is down is not: its check goes to control."""
    other_projects(state_dir)
    store = ProjectStore(state_dir)
    store.create("p4", "minimal", POLICY)
    store.close()
    status = {
        "projects": {
            **CONNECTOR_STATUS["projects"],
            "p4": {
                "connector": {"connected": False, "since": AWAY_SINCE, "draining": []},
                "servers": {"papers": {"state": "not_in_policy", "since": None}},
            },
        }
    }
    control, checks = await fake_control(aiohttp_server, status)
    client = await workspace(
        aiohttp_client, state_dir, static_dir, mcp_inventory=DEPLOYMENT, mcp_checks=checks
    )

    async def check(project: str) -> Any:
        return await client.post(
            f"/api/v0/projects/{project}/mcp-services/papers/check",
            json={},
            headers=origin(client),
        )

    none = await error_of(await check("p3"), 404, "not_found")
    assert none["message"] == "no MCP service is configured for this project: it has no connector"
    left_out = await error_of(await check("p4"), 404, "not_found")
    assert (
        left_out["message"] == "this project has no connector: its policy leaves every service out"
    )
    assert control.checked == []
    assert (await check("p2")).status == 200  # down, not none: control answers for it
    assert control.checked == [("p2", "papers")]


async def test_a_service_control_names_that_the_workspace_was_not_given_is_listed(
    aiohttp_client: ClientFactory, aiohttp_server: ServerFactory, state_dir: Path, static_dir: Path
) -> None:
    """A server control's status names for the project that the workspace was not given,
    as under a configuration older than control's, is listed by its name, with no purpose
    and marked so, never dropped: its runs are offered it."""
    status = {
        "projects": {
            "p1": {
                "connector": {"connected": True, "since": AWAY_SINCE, "draining": []},
                "servers": {
                    "notes": {"state": "served", "since": AWAY_SINCE},
                    "papers": {"state": "served", "since": AWAY_SINCE},
                },
            }
        }
    }
    _, checks = await fake_control(aiohttp_server, status)
    client = await workspace(
        aiohttp_client, state_dir, static_dir, mcp_inventory=DEPLOYMENT, mcp_checks=checks
    )
    found, _ = await inventory_of(client, "p1")
    assert [(item.name, item.purpose, item.unlisted) for item in found.services] == [
        ("papers", "Retrieve research papers", False),
        ("notes", "", True),
    ]
    settings = await (await client.get("/api/v0/projects/p1/mcp-services/settings")).json()
    assert settings["configured"] == ["notes", "papers"]


async def test_one_projects_unreadable_entry_leaves_the_others_pages_alone(
    aiohttp_client: ClientFactory, aiohttp_server: ServerFactory, state_dir: Path, static_dir: Path
) -> None:
    """Control's answer for one project that the workspace cannot read leaves that
    project's page saying so, and the others' as they are; one with more superseded
    connections than are listed counts the rest."""
    many = [{"since": AWAY_SINCE, "requests": 1}] * (MAX_DRAINING + 2)
    p1 = CONNECTOR_STATUS["projects"]["p1"]
    status = {
        "projects": {
            "p1": {**p1, "connector": {**p1["connector"], "draining": many}},
            "p2": {"servers": {}},
        }
    }
    _, checks = await fake_control(aiohttp_server, status)
    client = await workspace(
        aiohttp_client, state_dir, static_dir, mcp_inventory=DEPLOYMENT, mcp_checks=checks
    )
    p1_found, _ = await inventory_of(client, "p1")
    assert p1_found.path == "connectors"
    assert p1_found.connector is not None
    assert (len(p1_found.connector.draining), p1_found.connector.more_draining) == (
        MAX_DRAINING,
        2,
    )
    p2_found, text = await inventory_of(client, "p2")
    assert (p2_found.path, p2_found.services) == ("unknown", [])
    assert p2_found.status_unavailable == UNREADABLE
    assert "served" not in text


async def test_a_service_awaiting_its_classification_is_checked_and_shows_its_canary(
    aiohttp_client: ClientFactory, aiohttp_server: ServerFactory, state_dir: Path, static_dir: Path
) -> None:
    """F9 in the workspace (MC-31): control's status says p1's web is left out awaiting
    its classification, which p1's connector holds for listings only. The user's check of
    it asks control, which lists it through p1's connector, and its canary is shown; a
    service left out for any other reason is still refused unasked."""
    other_projects(state_dir)
    status: dict[str, Any] = json.loads(json.dumps(CONNECTOR_STATUS))
    servers = status["projects"]["p1"]["servers"]
    servers["web"] = {"state": "not_in_policy", "reason": "awaiting_classification"}
    control, checks = await fake_control(aiohttp_server, status)
    client = await workspace(
        aiohttp_client, state_dir, static_dir, mcp_inventory=DEPLOYMENT, mcp_checks=checks
    )

    async def check() -> Any:
        return await client.post(
            "/api/v0/projects/p1/mcp-services/web/check", json={}, headers=origin(client)
        )

    response = await check()
    assert response.status == 200, await response.text()
    assert control.checked == [("p1", "web")]
    servers["web"] = {"state": "not_in_policy", "reason": "awaiting_policy"}
    await error_of(await check(), 404, "not_found")
    assert control.checked == [("p1", "web")]
