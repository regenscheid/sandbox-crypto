# SPDX-License-Identifier: MIT
"""A bounded, project-scoped view of the MCP services named for each project, their states
and past listings (docs/specs/connector-sandboxes.md, CS-20).

Only safe service identity and the purpose an admin or the operator wrote enter this
process: the deployment's services, on connector sandboxes the managed records' servers
(docs/specs/managed-connectors-and-skills.md, MC-26), else the launcher's. Which of them
a project gets depends on the path its calls take (``path`` in the inventory):

- ``connectors``: control's status (``GET /mcp-status``, read through ``mcp_metadata``)
  names the services the deployment names for each project with a connector sandbox, each
  in its state, and the project's connection: connected since when, and the superseded
  connections still draining with their requests in flight. A service is ``served``;
  ``not_in_policy`` when the project's revision in force, the floor or the ceiling leaves
  it out, as every one is for a project whose policy leaves them all out, which has no
  connector; or ``connector_unavailable`` since when, while the project's connector is
  down: not connected, or not registered at control, as while its owner fences it. A
  project the status names no service for has no connector, and gets none (``none``). A
  service the status names that the workspace was not given is listed by its name alone
  (``unlisted``). Where control cannot be asked, or its answer for the project cannot be
  read, the view lists no service and says why (``unknown``): no older answer, and no
  other project's, stands in for control's.
- ``direct``: on the direct path, which the launcher names by its one project
  (``--mcp-project``), the agent runtime's own client serves every configured service for
  that project, and no other project gets one; control gives no state there.

The latest run observation is historical evidence, not a live health check. No address,
credential, server response body or untrusted failure message is sent to the browser.

Each service's tools are those of the latest complete listing the project's client
reported (``report_mcp_listing``, D98), which the worker keeps, each tool with its hint,
its class in force and what a call of it by name is decided as under the project's policy
and classification in force (``GET /v1/mcp-listings`` with the workspace's operator
client). ``listing_state`` says when no listing was reported yet (``none``: no run or
canary has listed the server since the worker started) or the worker could not be asked
(``unavailable``). The user's "Check availability" is one listing by the project's own
client, its connector's or the runtime's, asked of the control service in the project's
name (``mcp_metadata``). The MCP proxy, whose metadata route the view read until it
retired (2026-10-26), is no source.

``GET …/mcp-services/settings`` and ``POST …/mcp-services/settings`` with ``{"expected",
"disabled", "operation_id"}`` read and change which of the project's services its user
turned off (``connector_settings.py``): narrowing only, since a name not named for the
project is refused. Turning a service back on widens what agents may reach, and is an
admin-only action (identity.py, D104); turning one off is every user's. A run does not
offer a service turned off, and a running run's calls to it are refused.

Each service also shows its latest scheduled canary (``canary``), read from the control
store, where control records one bounded listing per project and server every interval
(docs/MCP-CONNECTORS.md, "Canaries"): the project's own on connector sandboxes, the direct
path's for its project; reading it calls nothing. A service out of the project's policy
has none, as control's status gives it none: its connector does not list it, and an
older canary would read as its health.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from typing import Final, Literal, Protocol

from aiohttp import web
from pydantic import Field

from sandbox_science.contracts import Contract, ErrorKind, Identifier
from sandbox_science.contracts.classifications import ReportedListing
from sandbox_science.orchestrator.connector_settings import ProjectConnectors
from sandbox_science.orchestrator.documents import DocumentStore
from sandbox_science.orchestrator.managed.connectors import purposes
from sandbox_science.orchestrator.mcp_canaries import CanaryResult, CanaryStore
from sandbox_science.orchestrator.projects import ProjectError, ProjectStore
from sandbox_science.orchestrator.worker_client import WorkerAPIError

from .context import CONTEXT, identifier, json_answer, json_body, no_query
from .identity import author, identity
from .mcp_metadata import (
    AvailabilityCheck,
    AvailabilityClient,
    ProjectStatus,
    ServerState,
    StatusRead,
)
from .requests import document_answer, dumps

_log = logging.getLogger(__name__)

PATH: Final = "/api/v0/projects/{project}/mcp-services"
MAX_SESSIONS: Final = 8
MAX_RUNS_PER_SESSION: Final = 8
MAX_ENTRIES_PER_SESSION: Final = 64
MAX_RECORDS: Final = 24
MAX_RUN_BYTES: Final = 4 * 1024 * 1024

McpPath = Literal["connectors", "direct", "none", "unknown"]


class ServiceConfig(Contract):
    """The explicitly allowed part of a launcher service's configuration."""

    name: Identifier
    purpose: str = Field(max_length=200)


class ListingSource(Protocol):
    """The worker client's read of the reported listings (``WorkerClient.mcp_listings``)."""

    async def mcp_listings(self, project_id: str) -> list[ReportedListing]: ...


@dataclass(frozen=True)
class Configuration:
    project: str | None = None
    """The direct path's one project, whose runs alone get ``services``; None on connector
    sandboxes, where control's status names each project's."""
    services: tuple[ServiceConfig, ...] = ()
    """The deployment's services."""
    checks: AvailabilityClient | None = None
    """Control's check and status routes; none configured, the check answers that it is
    unavailable."""
    listings: ListingSource | None = None
    """The worker's reported listings; none configured, the view shows none."""


CONFIGURATION: Final = web.AppKey("mcp_service_configuration", Configuration)


@dataclass(frozen=True)
class ProjectServices:
    """The services named for one project, and the path its runs reach them by."""

    path: McpPath
    services: tuple[ServiceConfig, ...] = ()
    status: ProjectStatus | None = None
    """Control's word on the project's connector and services, on connector sandboxes."""
    read: StatusRead | None = None
    """Control's status as the workspace read it, on connector sandboxes."""
    unlisted: frozenset[str] = frozenset()
    """The services control names for the project that the workspace was not given (a
    configuration older than control's): listed by name, with no purpose."""
    unavailable: str | None = None
    """Why the project's services are unknown (``path`` ``unknown``)."""

    def state(self, name: str) -> ServerState | None:
        """Control's state of the project's service ``name``, on connector sandboxes."""
        return self.status.servers.get(name) if self.status is not None else None

    def out_of_policy(self, name: str) -> bool:
        """Whether control says the project's policy leaves the service ``name`` out, its
        connector not holding it even for listings (one awaiting its classification it
        holds, MC-31: it is checked and has canaries)."""
        found = self.state(name)
        return found is not None and found.state == "not_in_policy" and not found.listed

    @property
    def no_connector(self) -> bool:
        """The project gets no connector: no service is named for it, or its policy leaves
        every one out. A connector that is down is not this."""
        return self.path == "none" or (
            self.path == "connectors"
            and all(self.out_of_policy(item.name) for item in self.services)
        )


UNREADABLE: Final = "control's answer for this project is not one the workspace reads"
"""Why a project's services are unknown when its entry in control's status is unreadable."""
UNKNOWN: Final = "control cannot be asked which services this project gets"
"""Every route's refusal while the project's services are unknown (``path`` ``unknown``)."""


async def project_services(request: web.Request, project: str) -> ProjectServices:
    """The deployment's services named for ``project``: on connector sandboxes those
    control's status names for it (CS-20), on the direct path every configured service, for
    its one project alone."""
    config = request.app.get(CONFIGURATION, Configuration())
    if config.project is not None:
        named = config.services if config.project == project else ()
        return ProjectServices("direct" if named else "none", named)
    if config.checks is None:
        return ProjectServices("none")
    read = await config.checks.status()
    if read.status is None:
        return ProjectServices("unknown", read=read, unavailable=read.unavailable)
    if project in read.status.unreadable:
        return ProjectServices("unknown", read=read, unavailable=UNREADABLE)
    found = read.status.projects.get(project)
    if found is None:
        return ProjectServices("none", read=read)
    services = await _services(request, config)
    given = tuple(item for item in services if item.name in found.servers)
    unlisted = sorted(set(found.servers) - {item.name for item in services})
    named = given + tuple(ServiceConfig(name=name, purpose="") for name in unlisted)
    if not named:
        return ProjectServices("none", read=read)
    return ProjectServices("connectors", named, found, read, frozenset(unlisted))


async def _services(request: web.Request, config: Configuration) -> tuple[ServiceConfig, ...]:
    """The deployment's services on connector sandboxes: the managed records' servers with
    their purposes, read from the store (docs/specs/managed-connectors-and-skills.md,
    MC-26), and any the launcher named that the records lack. A store that cannot be read
    leaves the launcher's alone."""
    found = await asyncio.to_thread(purposes, request.app[CONTEXT].documents)
    managed = tuple(
        ServiceConfig(name=name, purpose=purpose) for name, purpose in (found or {}).items()
    )
    named = {item.name for item in managed}
    return managed + tuple(item for item in config.services if item.name not in named)


async def service_names(request: web.Request, project: str) -> tuple[str, ...]:
    """The names of the services named for ``project``; none while control cannot say."""
    return tuple(item.name for item in (await project_services(request, project)).services)


class McpObservation(Contract):
    """The newest listing found in the bounded sample, not its present state."""

    session: Identifier
    run: str
    at: datetime
    status: Literal["listed", "unavailable"]
    listed_tools: int | None


class McpCanary(Contract):
    """The newest scheduled canary of a service: a bounded listing from the trusted side,
    not a tool call, and not the user's own check."""

    at: datetime
    status: Literal["listed", "unavailable", "denied", "timeout"]
    tool_count: int | None = Field(ge=0)
    elapsed_ms: int = Field(ge=0)


class McpDraining(Contract):
    """A superseded connection of the project's connector, still in use."""

    since: datetime
    requests: int = Field(ge=0)
    """Its requests in flight."""


class McpConnector(Contract):
    """The project's connector as control's status says it: whether one is connected and
    current, since when it is, or since when none has been, and the superseded connections
    that still drain."""

    connected: bool
    since: datetime | None
    draining: list[McpDraining]
    more_draining: int = Field(default=0, ge=0)
    """Superseded connections past those listed in ``draining``: counted, not listed."""


class McpServiceView(Contract):
    name: Identifier
    purpose: str
    observation: McpObservation | None
    listing: ReportedListing | None = None
    """The latest listing the project's client reported, as the worker keeps it."""
    listing_state: Literal["reported", "none", "unavailable"] = "unavailable"
    """``reported``: ``listing`` is the worker's; ``none``: the worker has none yet, since
    no run or canary listed the server since it started; ``unavailable``: the worker could
    not be asked, or the workspace has no worker."""
    availability: AvailabilityCheck | None = None
    canary: McpCanary | None = None
    state: Literal["served", "not_in_policy", "connector_unavailable"] | None = None
    """On connector sandboxes, the service's state for the project as control's status
    says it (``McpInventory.status_at``): ``served`` by its connector, ``not_in_policy``
    when the project's revision in force does not declare it or the floor or the ceiling
    rules it out, ``connector_unavailable`` while its connector is not connected. None on
    the direct path, where control gives no state."""
    since: datetime | None = None
    """With ``state``: since when the project's connector has been connected, or none has."""
    reason: str | None = None
    """With ``not_in_policy``, why control's status says the project's connector leaves the
    service out (docs/specs/managed-connectors-and-skills.md, MC-15): such as
    ``awaiting_policy``, ``awaiting_credential`` or ``awaiting_classification``, which its
    connector holds for listings only."""
    unlisted: bool = False
    """Control's status names the service for the project, but the workspace was not given
    it, so no purpose is known: a configuration older than control's."""


class McpInventory(Contract):
    project_id: Identifier
    policy_revision: str
    services: list[McpServiceView]
    inspected_runs: int
    skipped_runs: int
    observation_scope: str
    checks: bool = False
    """Whether the user's availability check is configured for the project's services."""
    path: McpPath = "none"
    """How the project's runs reach the deployment's services: ``connectors``, through its
    connector sandbox, in the states control's status gives; ``direct``, through the agent
    runtime's own client; ``none``, when the deployment names no service for the project,
    so its runs are offered none; ``unknown``, when control could not be asked which the
    project gets (``status_unavailable``), so none is listed."""
    connector: McpConnector | None = None
    """On connector sandboxes, the project's connector as control's status says it."""
    status_at: datetime | None = None
    """When the workspace read control's status, on connector sandboxes."""
    status_unavailable: str | None = None
    """Why control's status could not be read: the workspace's words, never control's."""


def add_routes(app: web.Application) -> None:
    app.router.add_get(PATH, services)
    app.router.add_post(PATH + "/{server}/check", check_service)
    app.router.add_get(PATH + "/settings", settings)
    app.router.add_post(PATH + "/settings", change_settings)


async def settings(request: web.Request) -> web.Response:
    """Which of the project's services its user turned off."""
    project = identifier(request, "project")
    configured = await service_names(request, project)
    return await document_answer(
        request,
        lambda store: ProjectConnectors(store).get(project, configured).model_dump(mode="json"),
    )


async def change_settings(request: web.Request) -> web.Response:
    """The user turns the project's services off, or back on, at the revision read."""
    project = identifier(request, "project")
    found = await project_services(request, project)
    if found.path == "unknown":
        raise ProjectError(ErrorKind.UNAVAILABLE, UNKNOWN)
    configured = tuple(item.name for item in found.services)
    value = await json_body(request, "connector settings")
    by, admin = author(request), identity(request).admin

    def write(store: DocumentStore) -> dict[str, object]:
        answer, replayed = ProjectConnectors(store).change(
            project, value, by, configured=configured, widen=admin
        )
        return {**answer.model_dump(mode="json"), "replayed": replayed}

    return await document_answer(request, write, access="write")


def _observations(
    store: ProjectStore, project: str, names: set[str]
) -> tuple[dict[str, McpObservation], int, int]:
    found: dict[str, McpObservation] = {}
    inspected = skipped = 0
    sessions = sorted(
        store.get(project).sessions.values(), key=lambda item: item.opened_at, reverse=True
    )[:MAX_SESSIONS]
    for session in sessions:
        main_seen = 0
        for entry in islice(
            store.iter_runs(project, session.session_id, newest_first=True),
            MAX_ENTRIES_PER_SESSION,
        ):
            if entry.role != "main":
                continue
            main_seen += 1
            if main_seen > MAX_RUNS_PER_SESSION:
                break
            if inspected + skipped >= MAX_RECORDS:
                return found, inspected, skipped
            try:
                run = store.run(project, session.session_id, entry.name, max_bytes=MAX_RUN_BYTES)
            except ProjectError:
                skipped += 1
                continue
            inspected += 1
            summary = run.summaries.get("connectors")
            if not isinstance(summary, dict):
                continue
            counts = summary.get("servers")
            failed = summary.get("unavailable")
            counts = counts if isinstance(counts, dict) else {}
            failed = failed if isinstance(failed, dict) else {}
            for name in names:
                previous = found.get(name)
                if previous is not None and previous.at >= run.ended_at:
                    continue
                count = counts.get(name)
                if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                    found[name] = McpObservation(
                        session=session.session_id,
                        run=entry.name,
                        at=run.ended_at,
                        status="listed",
                        listed_tools=count,
                    )
                elif name in failed:
                    found[name] = McpObservation(
                        session=session.session_id,
                        run=entry.name,
                        at=run.ended_at,
                        status="unavailable",
                        listed_tools=None,
                    )
    return found, inspected, skipped


def canary_view(found: CanaryResult | None) -> McpCanary | None:
    """A service's latest canary as the views show it."""
    if found is None:
        return None
    return McpCanary(
        at=found.at, status=found.status, tool_count=found.tool_count, elapsed_ms=found.elapsed_ms
    )


def latest_canaries(
    canaries: CanaryStore, project: str, found: ProjectServices
) -> dict[str, CanaryResult]:
    """The latest canary of each of the project's services: its own, listed through its
    connector, or on the direct path the runtime's, which name no project. A service out of
    the project's policy has none, as control's status gives it none. Blocking."""
    names = [item.name for item in found.services if not found.out_of_policy(item.name)]
    if not names:
        return {}
    return canaries.latest_of(project if found.path == "connectors" else None, names)


def _inventory(
    store: ProjectStore, project: str, found: ProjectServices, canary_store: CanaryStore
) -> McpInventory:
    record = store.get(project)
    names = {item.name for item in found.services}
    observations, inspected, skipped = _observations(store, project, names) if names else ({}, 0, 0)
    canaries = latest_canaries(canary_store, project, found)
    status, read = found.status, found.read
    return McpInventory(
        project_id=project,
        policy_revision=record.policy,
        services=[
            McpServiceView(
                name=item.name,
                purpose=item.purpose,
                observation=observations.get(item.name),
                canary=canary_view(canaries.get(item.name)),
                state=status.servers[item.name].state if status is not None else None,
                since=status.servers[item.name].since if status is not None else None,
                reason=status.servers[item.name].reason if status is not None else None,
                unlisted=item.name in found.unlisted,
            )
            for item in found.services
        ],
        inspected_runs=inspected,
        skipped_runs=skipped,
        path=found.path,
        connector=McpConnector(
            connected=status.connector.connected,
            since=status.connector.since,
            draining=[
                McpDraining(since=item.since, requests=item.requests)
                for item in status.connector.draining
            ],
            more_draining=status.connector.more_draining,
        )
        if status is not None
        else None,
        status_at=read.at if read is not None else None,
        status_unavailable=found.unavailable,
        observation_scope=(
            "At most 24 main runs sampled from 8 recently opened sessions, "
            "examining no more than 64 recent run entries and 8 main runs per "
            "session; older sessions and records over 4 MiB or unreadable are "
            "skipped. This may omit a service's latest run."
        ),
    )


async def services(request: web.Request) -> web.Response:
    """Read one project's services, their states and bounded historical observations."""
    no_query(request, "MCP service inventory")
    project = identifier(request, "project")
    config = request.app.get(CONFIGURATION, Configuration())
    context = request.app[CONTEXT]
    found = await project_services(request, project)
    # The read-only store, as every GET route reads it.
    canaries = CanaryStore.of(context.documents)
    answer = await asyncio.to_thread(_inventory, context.projects, project, found, canaries)
    if not answer.services:
        return json_answer(dumps(answer.model_dump(mode="json")))
    reported: dict[str, ReportedListing] | None = None
    if config.listings is not None:
        try:
            listed = await config.listings.mcp_listings(project)
            reported = {listing.server: listing for listing in listed}
        except (WorkerAPIError, OSError, TimeoutError):
            _log.warning("the worker's reported MCP listings are unavailable", exc_info=True)
    checks = config.checks.checks if config.checks is not None else {}
    answer = answer.model_copy(
        update={
            "checks": config.checks is not None,
            "services": [
                item.model_copy(
                    update={
                        "listing": (reported or {}).get(item.name),
                        "listing_state": "unavailable"
                        if reported is None
                        else "reported"
                        if item.name in reported
                        else "none",
                        "availability": checks.get((project, item.name)),
                    }
                )
                for item in answer.services
            ],
        }
    )
    return json_answer(dumps(answer.model_dump(mode="json")))


async def check_service(request: web.Request) -> web.Response:
    """An explicit same-origin USER check: one listing by the project's own client, its
    connector's or the runtime's, asked of the control service in the project's name; it
    never calls a tool."""
    project, server = identifier(request, "project"), identifier(request, "server")
    if request.query or await json_body(request, "MCP availability check") != {}:
        raise ProjectError(ErrorKind.INVALID_REQUEST, "an availability check is an empty object")
    request.app[CONTEXT].projects.get(project)
    config = request.app.get(CONFIGURATION, Configuration())
    found = await project_services(request, project)
    if found.path == "unknown":
        raise ProjectError(ErrorKind.UNAVAILABLE, UNKNOWN)
    # Refused before control is asked: a project with no connector, or a service its
    # connector does not serve. A connector that is down is control's to answer for.
    if found.path == "none":
        connector = ": it has no connector" if found.read is not None else ""
        raise ProjectError(
            ErrorKind.NOT_FOUND, "no MCP service is configured for this project" + connector
        )
    if server not in {item.name for item in found.services}:
        raise ProjectError(ErrorKind.NOT_FOUND, "configured MCP service was not found")
    if found.no_connector:
        raise ProjectError(
            ErrorKind.NOT_FOUND,
            "this project has no connector: its policy leaves every service out",
        )
    if found.out_of_policy(server):
        raise ProjectError(
            ErrorKind.NOT_FOUND,
            "the project's policy leaves this service out: its connector does not serve it",
        )
    if config.checks is None:
        raise ProjectError(ErrorKind.UNAVAILABLE, "the MCP availability check is not configured")
    answer = await config.checks.check(project, server)
    return json_answer(answer.model_dump_json())
