# SPDX-License-Identifier: MIT
"""Trusted host control service: scoped capabilities and durable stores, no model loop."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import hmac
import logging
import secrets
import sqlite3
import stat
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import Final, Literal

from aiohttp import WSCloseCode, web
from pydantic import (
    AwareDatetime,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
)

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.contracts.logs import configure_logging
from sandbox_science.contracts.managed_connectors import LISTED, Reason
from sandbox_science.contracts.model import Contract, Identifier
from sandbox_science.contracts.sealing import SealingKey
from sandbox_science.orchestrator import deployment_scope
from sandbox_science.orchestrator.consistency.models import REVIEWER_MAX_RESPONSE_BYTES
from sandbox_science.orchestrator.control import (
    DEFAULT_TIMEOUT,
    STARTUP_PATIENCE,
    ControlError,
    ControlStore,
    stop_ends_the_start,
)
from sandbox_science.orchestrator.control import store_path as control_path
from sandbox_science.orchestrator.control.migrations import VERSION
from sandbox_science.orchestrator.documents import DocumentStore, store_path
from sandbox_science.orchestrator.figurecheck import FigureChecker
from sandbox_science.orchestrator.harness import (
    Admitted,
    Harness,
    McpAccess,
    Role,
    Settings,
    Stores,
)
from sandbox_science.orchestrator.jobstate import JobState
from sandbox_science.orchestrator.managed import ManagedRecords, connections, listener
from sandbox_science.orchestrator.managed.approvals import Observations
from sandbox_science.orchestrator.managed.connectors import View, entry
from sandbox_science.orchestrator.managed.credentials import record_key
from sandbox_science.orchestrator.managed.declared import apply_at_start
from sandbox_science.orchestrator.managed.fetches import PASS_TOKENS
from sandbox_science.orchestrator.mathcheck import MathChecker
from sandbox_science.orchestrator.mcp_canaries import (
    INTERVAL,
    CanaryResult,
    CanaryRunner,
    CanaryStore,
)
from sandbox_science.orchestrator.mcp_direct import WorkerRequestCheck
from sandbox_science.orchestrator.model import DEFAULT_API
from sandbox_science.orchestrator.model_profiles import ApiKind, Effort, ModelRole
from sandbox_science.orchestrator.projects import ProjectStore
from sandbox_science.orchestrator.runstate import RunState
from sandbox_science.orchestrator.service import RunService
from sandbox_science.orchestrator.skills.derive import ANSWER_TOKENS
from sandbox_science.orchestrator.skills.embeddings import SkillVectors
from sandbox_science.orchestrator.skills.objects import MAX_RESULT
from sandbox_science.orchestrator.skills.store import SkillStore
from sandbox_science.orchestrator.slot_report import SlotReport
from sandbox_science.orchestrator.worker_client import WorkerClient

from . import connector_hub
from .canaries import RuntimeSource
from .connector_access import ConnectorAccess, ManagedSource
from .connector_calls import RuntimeMcpClient
from .connector_hub import (
    CONNECTOR_WAIT,
    ConnectorHub,
    ConnectorRegistration,
    ConnectorSource,
    ProjectConnector,
)
from .credentials import (
    CONNECTOR_JOURNAL,
    JOURNAL,
    MAX_CONNECTOR_REQUEST_BYTES,
    MAX_REQUEST_BYTES,
    REGISTRATION,
    ConnectorCredentials,
    ConnectorCredentialsRequest,
    ConnectorUnregisterRequest,
    CredentialsError,
    CredentialsRequest,
    RefusalKind,
    Refused,
    RuntimeCredentials,
)
from .embeddings import CallbackEmbedder
from .endpoints import ServerTLS, bind_address, loopback
from .host import HostLoops
from .lifecycle import ControlLifecycle
from .listings import ControlGrants, WorkerListings, WorkerToolClasses, report
from .metadata import Metadata
from .models import CallbackGateway, CallbackModel
from .selection import SELECTION, Selection
from .transport import (
    CONTROL_HEADER,
    CONTROL_PROTOCOL,
    MAX_FRAME_BYTES,
    Capability,
    Channel,
    TransportError,
    serve_socket,
)
from .wire import (
    Hello,
    ListingReportRequest,
    ModelAlias,
    Ready,
    ToolsListed,
    payload,
    typed,
)

_log = logging.getLogger(__name__)

REVIEWER_MAX_OUTPUT = 4096
"""Reviewer output tokens, kept in sync with the host-mode reviewer."""


class DirectAccessSettings(Contract):
    """The run service's connectors on the direct MCP path (D98): the project whose runs
    get them, its servers, and what the index says of them. Each request is made by the
    connected runtime's own client (``mcp_request``)."""

    project: Identifier
    servers: tuple[Identifier, ...] = Field(min_length=1, max_length=64)
    about: dict[str, str] = Field(default_factory=dict[str, str])
    index: tuple[str, ...] | None = None


MAX_CONNECTORS: Final = 32
"""Projects one deployment gives connector sandboxes (docs/specs/connector-sandboxes.md,
CS-1); a site names at most as many, 8 by default."""
DEFAULT_CONNECTORS: Final = 8


class ConnectorCanaries(Contract):
    """Each connector project's canaries (CS-19): the servers its connector serves, listed
    through it every ``interval`` seconds, the first time once the connectors have had
    ``CONNECTOR_WAIT`` to connect."""

    interval: float = Field(default=INTERVAL, ge=60, le=86400)


class ConnectorAccessSettings(Contract):
    """The run service's connectors on connector sandboxes (docs/specs/connector-sandboxes.md):
    the listener connectors reach control on, where each project's registration is, how many
    projects get connectors at most, and their canaries. The servers, what the index says
    of them and the connector projects are the managed records' (MC-26)."""

    listen: str
    """Control's connector listener, a port of its own (CS-9)."""
    directory: Path
    """Each project's registration is ``<directory>/<project>/registration.json`` (CS-10),
    beside its token where control issues them (``issued``)."""
    issued: bool = False
    """Whether control issues each project's token to the Kubernetes runtime manager
    (``POST /connectors/credentials`` on the manager listener) and writes the registration
    itself, in its memory volume; else the owner registers it, as the host launcher does."""
    max: int = Field(default=DEFAULT_CONNECTORS, ge=1, le=MAX_CONNECTORS)
    """The operator's bound on connector projects, which the owners apply (MC-28)."""
    canaries: ConnectorCanaries | None = None

    @field_validator("listen")
    @classmethod
    def valid_listen(cls, value: str) -> str:
        bind_address(value)
        return value


class CheckRequest(Contract):
    """``POST /mcp-check``'s body: the server, and on connector sandboxes the project whose
    connector lists it (CS-20)."""

    server: Identifier
    project: Identifier | None = None


class FenceRequest(Contract):
    """``POST /connectors/fence``'s body: the connector project the host launcher fenced."""

    project: Identifier


class CanaryStatus(Contract):
    status: Literal["listed", "unavailable", "denied", "timeout"]
    at: AwareDatetime
    tool_count: int | None = None
    error_kind: str | None = None


class Approval(Contract):
    """What approves a server an owner left out (MC-16): the policy entry it needs, the
    revision in force it was compared with, and the operator's command, filled in from the
    deployment's forms; or, for the ceiling and the slots, what to change. Control runs
    nothing: it is the operator's to copy."""

    entry: dict[str, JsonValue] | None = None
    compared: str | None = None
    command: str | None = None


class ServerStatus(Contract):
    """A server of a connector project, as control finds it (CS-20): ``served`` by the
    project's connector, ``not_in_policy`` when it is left out, or
    ``connector_unavailable`` since ``since``; one left out says why (``reason``, MC-15)
    and what approves it (``approval``)."""

    state: Literal["served", "not_in_policy", "connector_unavailable"]
    since: AwareDatetime | None = None
    canary: CanaryStatus | None = None
    reason: Reason | None = None
    approval: Approval | None = None


class DrainingStatus(Contract):
    since: AwareDatetime
    requests: int = Field(ge=0)


class ConnectorStatus(Contract):
    connected: bool
    since: AwareDatetime | None = None
    """Since when it is connected, or since when none has been."""
    draining: tuple[DrainingStatus, ...] = ()
    """The superseded connections still in use, with their requests in flight."""


class ProjectStatus(Contract):
    connector: ConnectorStatus
    servers: dict[Identifier, ServerStatus]


class McpStatus(Contract):
    """``GET /mcp-status``: each connector project's connector and the servers the
    records assign to it (CS-20, MC-26), and the operator's bound on connector projects,
    which a page shows as "3 of 8" (MC-46)."""

    projects: dict[Identifier, ProjectStatus]
    max: int | None = None


class CanarySettings(Contract):
    """MCP canaries on the direct path (D103): each server listed by the runtime's direct
    client every ``interval`` seconds, recorded in the control store's ``mcp_canaries``."""

    project: Identifier
    """The project whose pins the canaries' listings are checked against (D98)."""
    servers: tuple[Identifier, ...] = Field(min_length=1, max_length=256)
    interval: float = Field(default=INTERVAL, ge=60, le=86400)


class CheckSettings(Contract):
    node: Path
    math_launcher: Path
    math_bundle: Path
    figure_launcher: Path
    figure_bundle: Path


class ControlSettings(Contract):
    state_dir: Path
    listen: str = "127.0.0.1:8202"
    tls: ServerTLS | None = None
    worker: str = Field(min_length=1, max_length=2048)
    worker_token_file: Path
    worker_ca_file: Path | None = None
    runtime_token_file: Path
    generation: Identifier
    generation_file: Path | None = None
    projects: tuple[Identifier, ...] = Field(min_length=1, max_length=128)
    apis: dict[str, str] = Field(default_factory=dict)
    default_api: ApiKind = DEFAULT_API
    """The adapter of an alias ``apis`` leaves out, unless the runtime reports that the
    gateway lists it as Anthropic's (CM-41)."""
    reasoning_effort: dict[ModelRole, Effort] = Field(default_factory=dict[ModelRole, Effort])
    messages_reasoning_effort: dict[ModelRole, Effort] = Field(
        default_factory=dict[ModelRole, Effort]
    )
    """A role's default effort for an alias called through Messages, where it differs
    from ``reasoning_effort``'s (the Kubernetes bundle's research roles)."""
    main: ModelAlias
    reviewer: ModelAlias | None = None
    watcher: ModelAlias | None = None
    delegated: ModelAlias | None = None
    agent_models: tuple[ModelAlias, ...] = Field(default_factory=tuple, max_length=64)
    settings: Settings = Field(default_factory=Settings)
    direct: DirectAccessSettings | None = None
    """The run service's connectors on the direct MCP path (D98), made by the runtime."""
    connectors: ConnectorAccessSettings | None = None
    """The run service's connectors on connector sandboxes, one for each project that gets
    them (docs/specs/connector-sandboxes.md); never with ``direct``."""
    embedding: ModelAlias | None = None
    metadata: ModelAlias | None = None
    checks: CheckSettings | None = None
    image_revision: str = Field(min_length=1, max_length=128)
    manager_listen: str = "127.0.0.1:8444"
    manager_token_sha256_file: Path | None = None
    canaries: CanarySettings | None = None
    check_token_sha256_file: Path | None = None
    """The SHA-256 of the workspace's token for ``POST /mcp-check``, the user's "Check
    availability" of a ``direct`` server: one listing by the runtime's client, as a canary's
    (``list_mcp_tools``). Without it, or without ``direct``, the route answers 404."""
    fetch_pass_budget: int = Field(default=PASS_TOKENS, ge=1, le=100_000_000)
    """Tokens a managed fetch's import pass may take by its estimate (MC-39); the owner
    accepted 100,000, near which its own packs sit, so a site may raise it."""
    managed_file: Path | None = None
    """The site's managed file, whose servers, connector projects and packs control applies
    as records at each start (docs/specs/managed-connectors-and-skills.md, MC-50)."""
    approval_commands: dict[Literal["policy", "ceiling", "max", "provider"], str] = Field(
        default_factory=dict[Literal["policy", "ceiling", "max", "provider"], str], max_length=4
    )
    """The deployment's forms of the operator's approvals (MC-16), which the site generator
    and the launcher write: ``policy``'s with ``{project}`` where the project goes; the
    pool ceiling's, the slots' and the providers an owner attaches (``provider``)."""
    fence_token_sha256_file: Path | None = None
    """The SHA-256 of the host launcher's token for ``POST /connectors/fence``: its fence of
    a connector project whose registration it removed or replaced reaches control at once,
    as the runtime manager's unregister does on Kubernetes (CS-10, CS-29). Only with
    ``connectors`` whose owner registers them itself; without it, the route answers 404."""
    sealing: SealingKey | None = None
    """The registrar's public key, which the managed servers' credentials are sealed to
    (docs/specs/managed-connectors-and-skills.md, MC-19), recorded in the state directory
    at each start for the CLI and the workspace; without it nothing can be sealed."""

    @field_validator("listen", "manager_listen")
    @classmethod
    def valid_listen(cls, value: str) -> str:
        bind_address(value)
        return value

    @model_validator(mode="after")
    def folds_in_confinement(self) -> ControlSettings:
        # The runtime's adapters carry no compaction scope across the boundary yet: a
        # confined run would send its whole history uncompacted (CM-38b).
        if self.settings.context_mode == "provider_compaction":
            raise ValueError(
                "the provider_compaction context mode runs in the run service only, not in "
                "the confined agent runtime"
            )
        return self

    @model_validator(mode="after")
    def one_path(self) -> ControlSettings:
        """The direct path or connector sandboxes, never both; a connector's project is one
        of control's, its listener a port of its own (CS-9, CS-38)."""
        connectors = self.connectors
        if connectors is None:
            if self.fence_token_sha256_file is not None:
                raise ValueError("fence_token_sha256_file needs connectors")
            return self
        if self.direct is not None or self.canaries is not None:
            raise ValueError("connectors replace direct and its canaries: name one path")
        ports = {bind_address(self.listen)[1], bind_address(self.manager_listen)[1]}
        if bind_address(connectors.listen)[1] in ports:
            raise ValueError("the connector listener needs a port of its own")
        if not loopback(connectors.listen) and self.tls is None:
            raise ValueError("a non-loopback connector listener requires TLS")
        if connectors.issued and self.manager_token_sha256_file is None:
            # Control issues the tokens to the runtime manager, or the owner registers them.
            raise ValueError(
                "control issues connector tokens through the manager listener: give "
                "manager_token_sha256_file"
            )
        if connectors.issued and self.fence_token_sha256_file is not None:
            raise ValueError(
                "fence_token_sha256_file is for an owner that registers its connectors "
                "itself: the runtime manager's unregister fences on its own listener"
            )
        return self

    @model_validator(mode="after")
    def remote_tls(self) -> ControlSettings:
        if not loopback(self.listen) and self.tls is None:
            raise ValueError("a non-loopback control bind requires TLS")
        if self.manager_token_sha256_file is None:
            return self  # no manager listener: the host launcher's control is unchanged
        if not loopback(self.manager_listen) and self.tls is None:
            raise ValueError("a non-loopback manager bind requires TLS")
        if bind_address(self.manager_listen)[1] == bind_address(self.listen)[1]:
            raise ValueError("the manager listener needs a port of its own")
        if self.generation_file is None:
            raise ValueError("control-issued credentials require generation_file")
        return self


def private_credential(path: Path, *, minimum: int = 1, maximum: int = 4096) -> str:
    mode = path.stat().st_mode
    if path.is_symlink() or not stat.S_ISREG(mode) or mode & 0o077:
        raise ValueError("capability credential must be a private regular file")
    if path.stat().st_size > maximum + 2:
        raise ValueError("capability credential exceeds its size bound")
    token = path.read_text(encoding="utf-8").strip()
    if not minimum <= len(token) <= maximum or any(not 33 <= ord(char) <= 126 for char in token):
        raise ValueError("capability credential has invalid shape")
    return token


def private_token(path: Path) -> str:
    return private_credential(path, minimum=32, maximum=256)


def private_digest(path: Path) -> str:
    digest = private_credential(path, minimum=64, maximum=64)
    if any(char not in "0123456789abcdef" for char in digest):
        raise ValueError("credential digest must be lowercase SHA-256 hex")
    return digest


def _manager_app(
    digest_file: Path,
    lifecycle: ControlLifecycle,
    credentials: RuntimeCredentials,
    health: Callable[[web.Request], Awaitable[web.Response]],
    connectors: ConnectorCredentials | None = None,
    hub: ConnectorHub | None = None,
    managed: Callable[[], View | None] | None = None,
    records: ManagedRecords | None = None,
    budget: int = PASS_TOKENS,
) -> web.Application:
    """The runtime manager's listener: health and credential issue, the runtime's and, on
    connector sandboxes, each connector project's and its unregister (CS-10), the managed
    connectors the manager follows (``GET /managed/connectors``, MC-25), and the managed
    skill sources' fetches (MC-36), nothing else."""
    # A connector's request names its project's servers, and a fetch's result is a pack,
    # so the listener reads more with them; each route keeps its own bound.
    largest = MAX_CONNECTOR_REQUEST_BYTES if connectors is not None else MAX_REQUEST_BYTES
    largest = max(largest, MAX_RESULT + 1) if records is not None else largest
    app = web.Application(client_max_size=largest)

    def refused(status: int, kind: RefusalKind, message: str) -> web.Response:
        body = Refused(error=kind, message=message)
        return web.json_response(body.model_dump(mode="json"), status=status)

    async def body_of(request: web.Request, bound: int = MAX_REQUEST_BYTES) -> bytes | web.Response:
        """The manager's request body, once its token checks, within ``bound`` bytes; a
        refusal otherwise."""
        header = request.headers.get("Authorization", "")
        supplied = header.removeprefix("Bearer ") if header.startswith("Bearer ") else ""
        # Reread per request so the Secret can rotate; compare digests, never tokens.
        expected = private_digest(digest_file)
        if not hmac.compare_digest(hashlib.sha256(supplied.encode()).hexdigest(), expected):
            raise web.HTTPNotFound()
        try:
            body = await request.read()
        except web.HTTPRequestEntityTooLarge:
            body = None
        if body is None or len(body) > bound:
            return refused(413, "invalid_request", "credentials request exceeds its byte bound")
        return body

    async def issue(request: web.Request) -> web.Response:
        body = await body_of(request)
        if isinstance(body, web.Response):
            return body
        try:
            asked = CredentialsRequest.model_validate_json(body)
        except ValidationError:
            return refused(400, "invalid_request", 'expected {"request": "<32 hex>"}')
        if lifecycle.draining:
            return refused(503, "unavailable", "control service is draining")
        try:
            issued = credentials.issue(asked.request, occupied=lifecycle.occupied)
        except CredentialsError as error:
            return refused(409 if error.kind == "occupied" else 410, error.kind, str(error))
        return web.json_response(issued.model_dump(mode="json"))

    async def issue_connector(request: web.Request) -> web.Response:
        """A project's connector token, never refused while a connector is connected or
        draining: it supersedes the project's last at once (CS-10)."""
        assert connectors is not None  # noqa: S101 - routed only with connectors
        body = await body_of(request, MAX_CONNECTOR_REQUEST_BYTES)
        if isinstance(body, web.Response):
            return body
        try:
            asked = ConnectorCredentialsRequest.model_validate_json(body)
        except ValidationError:
            return refused(
                400,
                "invalid_request",
                'expected {"request": "<32 hex>", "project": "<project>", "servers": [...]}',
            )
        if lifecycle.draining:
            return refused(503, "unavailable", "control service is draining")
        if managed is not None and managed() is None:
            return refused(503, "unavailable", "control has not read the managed records yet")
        try:
            issued = connectors.issue(
                asked.request, asked.project, asked.servers, asked.left_out, asked.policy
            )
        except CredentialsError as error:
            return refused(400 if error.kind == "invalid_request" else 410, error.kind, str(error))
        return web.json_response(issued.model_dump(mode="json"))

    async def unregister_connector(request: web.Request) -> web.Response:
        """A project unregistered, its token removed at once: its connector is down, never
        left out by its policy, until the manager's next issue (CS-10, CS-34), and its
        connections are superseded at once, each closing as soon as its relays in flight
        end (CS-30)."""
        assert connectors is not None  # noqa: S101 - routed only with connectors
        body = await body_of(request)
        if isinstance(body, web.Response):
            return body
        try:
            asked = ConnectorUnregisterRequest.model_validate_json(body)
        except ValidationError:
            return refused(
                400, "invalid_request", 'expected {"request": "<32 hex>", "project": "<project>"}'
            )
        if lifecycle.draining:
            return refused(503, "unavailable", "control service is draining")
        try:
            connectors.unregister(asked.request, asked.project)
        except CredentialsError as error:
            return refused(400 if error.kind == "invalid_request" else 410, error.kind, str(error))
        if hub is not None:
            hub.fence(asked.project)
        return web.json_response({"project": asked.project})

    async def managed_connectors(request: web.Request) -> web.Response:
        """The managed connectors as the manager compiles them (MC-25), with its token."""
        assert managed is not None  # noqa: S101 - routed only with connectors
        if isinstance(found := await body_of(request), web.Response):
            return found
        if (now := managed()) is None:
            # Never an empty set, which the manager would follow by retiring every connector.
            return refused(503, "unavailable", "control has not read the managed records yet")
        return web.json_response(now.served.model_dump(mode="json"))

    app.router.add_get("/health", health)
    app.router.add_post("/runtime/credentials", issue)
    if connectors is not None:
        app.router.add_post("/connectors/credentials", issue_connector)
        app.router.add_post("/connectors/unregister", unregister_connector)
    if managed is not None:
        app.router.add_get("/managed/connectors", managed_connectors)
    if records is not None:
        listener.add_routes(app, records, body_of, budget)
        if connectors is not None:
            # The registrar's (MC-20): the manager is it on connector sandboxes, and its
            # oauth connections' too (MC-52), whose calls the hub pauses (MC-57).
            listener.add_credential_routes(app, records, body_of)
            listener.add_connection_routes(app, records, body_of, hub)
    return app


def _connector_credentials(
    settings: ControlSettings, managed: Callable[[], View | None]
) -> ConnectorCredentials | None:
    """Each connector project's token as control issues it to the runtime manager, for the
    projects of the deployment the managed records make connector projects (MC-27)."""
    connectors = settings.connectors
    if connectors is None or not connectors.issued or settings.manager_token_sha256_file is None:
        return None
    return ConnectorCredentials(
        settings.state_dir / CONNECTOR_JOURNAL,
        connectors.directory,
        settings.projects,
        lambda project: found.served.projects.get(project) if (found := managed()) else None,
    )


def create_app(settings: ControlSettings) -> web.Application:
    """Create a service that admits only the launcher's current scoped runtime token."""
    app = web.Application(client_max_size=MAX_FRAME_BYTES)
    lifecycle = ControlLifecycle()
    # A new value per process lets the manager see a control restart in /health.
    instance = secrets.token_hex(16) if settings.manager_token_sha256_file else None
    runtime_seen = asyncio.Event()
    managed = (
        ManagedSource(ControlStore(control_path(settings.state_dir)), settings.projects)
        if settings.connectors is not None
        else None
    )
    connector_credentials = (
        _connector_credentials(settings, managed) if managed is not None else None
    )
    if connector_credentials is not None:
        issuer = connector_credentials

        async def revoke_connectors(app: web.Application) -> None:
            # Before the connector listener accepts: a restart unregisters every project.
            issuer.start()

        app.on_startup.append(revoke_connectors)
    hub = (
        _connector_hub(app, settings, managed)
        if settings.connectors is not None and managed is not None
        else None
    )
    canaries_read = (
        CanaryStore(ControlStore(control_path(settings.state_dir), readonly=True))
        if settings.connectors is not None and settings.connectors.canaries is not None
        else None
    )

    def status() -> dict[str, JsonValue]:
        found: dict[str, JsonValue] = dict(lifecycle.health())
        if instance is not None:
            found["control_instance"] = instance
        return found

    async def health(request: web.Request) -> web.Response:
        """The connection's health, which the runtime manager reads by its contract."""
        return web.json_response(status(), headers={CONTROL_HEADER: str(CONTROL_PROTOCOL)})

    async def service_health(request: web.Request) -> web.Response:
        """``health``, and the run service's looks while a runtime is connected (RS-3a,
        RS-3b): whether they fail, since when, how many in a row and the last error."""
        found = status()
        if lifecycle.service is not None:
            found["run_service"] = lifecycle.service.health()
        return web.json_response(found, headers={CONTROL_HEADER: str(CONTROL_PROTOCOL)})

    async def ready(request: web.Request) -> web.Response:
        response = await service_health(request)
        response.set_status(503 if lifecycle.draining else 200)
        return response

    async def live(request: web.Request) -> web.Response:
        return web.json_response({"process_alive": True, "draining": lifecycle.draining})

    async def control(request: web.Request) -> web.WebSocketResponse:
        header = request.headers.get("Authorization", "")
        expected = private_token(settings.runtime_token_file)
        supplied = header.removeprefix("Bearer ") if header.startswith("Bearer ") else ""
        if not hmac.compare_digest(supplied, expected):
            raise web.HTTPNotFound()
        if request.headers.get(CONTROL_HEADER) != str(CONTROL_PROTOCOL):
            raise web.HTTPUnprocessableEntity(text="control protocol mismatch")
        if lifecycle.draining:
            raise web.HTTPServiceUnavailable(text="control service is draining")
        if lifecycle.occupied:
            raise web.HTTPConflict(text="a runtime already owns this control connection")
        # Admission ownership outlives the socket while admitted effects drain.
        # Health must not present that cleanup period as a connected runtime.
        token_digest = hashlib.sha256(supplied.encode()).digest()
        socket = web.WebSocketResponse(max_msg_size=MAX_FRAME_BYTES, heartbeat=15)
        lifecycle.claim(socket)
        projects: ProjectStore | None = None
        documents: DocumentStore | None = None
        loops: HostLoops | None = None
        service: RunService | None = None
        selection: Selection | None = None
        hello = False
        listed: frozenset[str] = frozenset()
        """On the direct path, the servers the runtime's client holds for listings only."""
        try:
            projects = ProjectStore(settings.state_dir)
            documents = DocumentStore(store_path(settings.state_dir), producer="harness")
            documents.initialize()
            async with WorkerClient(
                settings.worker,
                private_token(settings.worker_token_file),
                ca_file=settings.worker_ca_file,
            ) as worker:

                async def handle(kind: Capability, value: JsonValue) -> JsonValue:
                    nonlocal hello, listed
                    # Rotation revokes established connections as well as new handshakes.
                    current = hashlib.sha256(
                        private_token(settings.runtime_token_file).encode()
                    ).digest()
                    if not hmac.compare_digest(current, token_digest):
                        raise TransportError("denied", "runtime capability was revoked")
                    if kind is Capability.HANDSHAKE:
                        request = typed(Hello, value)
                        if hello or request.image_revision != settings.image_revision:
                            raise TransportError("conflict", "runtime image or handshake mismatch")
                        await worker.readiness()
                        # The adapters the runtime chose from the gateway (CM-41), before
                        # any caller's profile is read.
                        gateway.adopt(request.apis)
                        # Its word only narrows what runs are offered (MC-31).
                        listed = frozenset(request.listed)
                        hello = True
                        lifecycle.handshaken = True
                        runtime_seen.set()
                        return payload(
                            Ready(
                                generation=private_credential(settings.generation_file, maximum=128)
                                if settings.generation_file is not None
                                else settings.generation,
                                projects=settings.projects,
                                control_schema=VERSION,
                            )
                        )
                    if not hello or service is None or loops is None or selection is None:
                        raise TransportError("denied", "runtime handshake required")
                    if kind in SELECTION:
                        # The runtime's polls, one at a time (RS-3b).
                        return await selection.handle(kind, value)
                    if (
                        kind is Capability.REPORT_MCP_LISTING
                        and isinstance(value, dict)
                        and value.get("attempt") is None
                    ):
                        # The canaries' client: their project and servers only.
                        canaries = settings.canaries
                        if canaries is None or canaries.project not in settings.projects:
                            raise TransportError("denied", "this host runs no canaries")
                        return payload(
                            await report(
                                listings,
                                typed(ListingReportRequest, value),
                                project=canaries.project,
                                servers=canaries.servers,
                                reporter="runtime",
                            )
                        )
                    return await loops.capability(kind, value)

                channel = Channel(socket.send_str, handle)
                listings = WorkerListings(worker)
                agent_models = frozenset(settings.agent_models)
                fold_models = agent_models or frozenset(
                    alias for alias in (settings.main, settings.delegated) if alias
                )
                if settings.settings.fold_alias:
                    fold_models |= frozenset((settings.settings.fold_alias,))
                roles: dict[str, frozenset[str]] = {
                    "fold": fold_models,
                    "reviewer": agent_models
                    or (frozenset((settings.reviewer,)) if settings.reviewer else frozenset()),
                    "watcher": frozenset((settings.watcher,)) if settings.watcher else frozenset(),
                    "skills": frozenset((settings.metadata,)) if settings.metadata else frozenset(),
                    "embedding": frozenset((settings.embedding,))
                    if settings.embedding
                    else frozenset(),
                }
                loops = HostLoops(
                    channel,
                    frozenset(settings.projects),
                    control=documents.control,
                    model_roles=roles,
                    run_share=(
                        settings.settings.run_share if settings.settings.cost_limits else None
                    ),
                    requests=WorkerRequestCheck(worker),
                    listings=listings,
                    mcp_servers=settings.direct.servers if settings.direct is not None else (),
                    hub=hub,
                )
                scope = loops.model_capability
                gateway = CallbackGateway(
                    channel,
                    scope,
                    apis=settings.apis,
                    default_api=settings.default_api,
                    reasoning_effort=settings.reasoning_effort,
                    messages_effort=settings.messages_reasoning_effort,
                )
                stores = Stores(
                    projects,
                    documents,
                    JobState(settings.state_dir, control=documents.control),
                    RunState(projects.control),
                )
                access: McpAccess | ConnectorAccess | None = None
                if managed is not None and hub is not None:
                    # Admitted here, made by each project's own connector sandbox, which
                    # alone holds its placeholders (docs/specs/connector-sandboxes.md), for
                    # the projects and servers the managed records name (MC-26).
                    access = ConnectorAccess(
                        loops,
                        hub,
                        managed,
                        lambda project: WorkerToolClasses(
                            worker, project, ControlGrants(documents, project)
                        ),
                    )
                elif settings.direct is not None:
                    direct = settings.direct
                    if direct.project not in settings.projects:
                        raise ValueError("direct MCP project is outside runtime scope")
                    # Admitted here, made by the runtime's client, which holds the
                    # placeholders and alone may reach the servers (D98).
                    access = McpAccess(
                        RuntimeMcpClient(loops),
                        direct.servers,
                        direct.project,
                        direct.about,
                        direct.index,
                        # Each listed tool's class from the project's classification in
                        # force, by name and digest, never the listing's word (DA-7).
                        WorkerToolClasses(
                            worker, direct.project, ControlGrants(documents, direct.project)
                        ),
                        lambda: listed,
                    )
                metadata = (
                    Metadata(
                        SkillStore(documents.control),
                        CallbackModel(
                            channel,
                            settings.metadata,
                            scope=scope,
                            kind="skills",
                            role="skills_metadata",
                            profile=partial(
                                gateway.profile, settings.metadata, role="skills_metadata"
                            ),
                            max_output=ANSWER_TOKENS,
                        ),
                        settings.metadata,
                    )
                    if settings.metadata
                    else None
                )
                metadata_lock = asyncio.Lock()

                @asynccontextmanager
                async def prepared(admitted: Admitted) -> AsyncGenerator[None]:
                    async with loops.model_scope():
                        if metadata is not None:
                            async with metadata_lock:
                                await metadata.prepare(admitted)
                        yield

                checks = settings.checks
                figures = (
                    FigureChecker(checks.node, checks.figure_launcher, checks.figure_bundle)
                    if checks
                    else None
                )
                vectors = (
                    SkillVectors(CallbackEmbedder(channel, settings.embedding, scope))
                    if settings.embedding
                    else None
                )
                harness = Harness(
                    worker,
                    Role(gateway.model(settings.main, role="main"), settings.main),
                    stores=stores,
                    gateway=gateway,
                    settings=settings.settings,
                    mcp=access,
                    watcher=Role(
                        CallbackModel(
                            channel,
                            settings.watcher,
                            scope=scope,
                            kind="watcher",
                            role="watcher",
                            profile=partial(gateway.profile, settings.watcher, role="watcher"),
                            max_output=300,
                            max_response_bytes=16384,
                        ),
                        settings.watcher,
                    )
                    if settings.watcher
                    else None,
                    reviewer=Role(
                        CallbackModel(
                            channel,
                            settings.reviewer,
                            scope=scope,
                            kind="reviewer",
                            role="reviewer",
                            profile=partial(gateway.profile, settings.reviewer, role="reviewer"),
                            max_output=REVIEWER_MAX_OUTPUT,
                            max_response_bytes=REVIEWER_MAX_RESPONSE_BYTES,
                        ),
                        settings.reviewer,
                    )
                    if settings.reviewer
                    else None,
                    delegated=Role(
                        gateway.model(settings.delegated, role="delegated"), settings.delegated
                    )
                    if settings.delegated
                    else None,
                    loop_runner=loops.run,
                    prepare_attempt=prepared,
                    skills_metadata=settings.metadata,
                    vectors=vectors,
                    checker=MathChecker(checks.node, checks.math_launcher, checks.math_bundle)
                    if checks
                    else None,
                    figures=figures,
                )
                service = lifecycle.service = RunService(harness)
                selection = Selection(service, settings.projects)
                if lifecycle.draining:
                    raise web.HTTPServiceUnavailable(text="control service is draining")
                await socket.prepare(request)
                lifecycle.channel = channel
                # Response preparation can await hooks after the first admission fence.
                # Shutdown must not miss a socket that became prepared during its drain.
                if lifecycle.draining:
                    await socket.close(code=WSCloseCode.GOING_AWAY, message=b"control stopping")
                else:
                    await serve_socket(socket, channel)
        finally:
            lifecycle.channel = None
            async with AsyncExitStack() as cleanup:
                cleanup.callback(lifecycle.release)
                if projects is not None:
                    cleanup.callback(projects.close)
                if documents is not None:
                    cleanup.callback(documents.close)
                if service is not None and service.harness.vectors is not None:
                    cleanup.push_async_callback(service.harness.vectors.close)
                if service is not None:
                    if not lifecycle.draining:
                        # The runtime's connection ended while this service still runs:
                        # a bridge loss, or, while its looks failed on the store's trouble,
                        # a loss of the store, which the runtime ended for after its bound
                        # (RS-3b). Automatic recovery retries either (D100).
                        failing = service.looks.failing
                        stored = failing is not None and failing.store
                        service.lost = "persistence" if stored else "bridge_loss"
                    cleanup.push_async_callback(service.close)
        return socket

    checking: dict[str | None, asyncio.Lock] = {}
    """One check at a time for each project's connector, and for the runtime's client."""
    listings = RuntimeSource(lambda: lifecycle.channel if lifecycle.handshaken else None)

    def bearer(request: web.Request, digest_file: Path) -> None:
        """The request's token against ``digest_file``'s digest, read at each request so that
        a Secret can rotate; while it cannot be read (missing, not private, not a digest),
        or the token is not its, the route answers 404, as without one."""
        header = request.headers.get("Authorization", "")
        supplied = header.removeprefix("Bearer ") if header.startswith("Bearer ") else ""
        try:
            expected = private_digest(digest_file)
        except (OSError, ValueError, UnicodeDecodeError):
            raise web.HTTPNotFound() from None
        if not hmac.compare_digest(hashlib.sha256(supplied.encode()).hexdigest(), expected):
            raise web.HTTPNotFound()

    def checked(request: web.Request) -> None:
        """The workspace's check token (``bearer``)."""
        digest_file = settings.check_token_sha256_file
        if digest_file is None or (settings.direct is None and hub is None):
            raise web.HTTPNotFound()
        bearer(request, digest_file)

    async def fence_connector(request: web.Request) -> web.Response:
        """The host launcher's fence of a connector project whose registration it removed
        or replaced (CS-10, CS-29), with its own token: the registration is read now, and
        each of the project's connections that does not hold the token it names is
        superseded at once, closing as soon as its relays in flight end (CS-30), as the
        runtime manager's unregister does on Kubernetes, rather than when a call, a canary,
        a check or a status next asks for the project's connection. A call that comes late,
        or again, fences nothing the registration names."""
        digest_file = settings.fence_token_sha256_file
        if digest_file is None or hub is None:
            raise web.HTTPNotFound()
        bearer(request, digest_file)
        if request.content_length is None or request.content_length > MAX_REQUEST_BYTES:
            raise web.HTTPBadRequest(text="a fence is one small JSON object")
        try:
            asked = FenceRequest.model_validate_json(await request.read())
        except ValidationError:
            raise web.HTTPBadRequest(text='expected {"project": "<project>"}') from None
        if asked.project not in hub.projects:
            raise web.HTTPNotFound(text="not a connector project")
        hub.fence(asked.project)
        return web.json_response({"project": asked.project})

    async def mcp_check(request: web.Request) -> web.Response:
        """The workspace user's availability check of one server: one bounded listing, never
        a tool call, answered as its outcome (``ToolsListed``) and stored nowhere, by the
        connected runtime's client on the direct path, or by the named project's connector
        on connector sandboxes (CS-20). One check at a time, for each project."""
        checked(request)
        if request.content_length is None or request.content_length > MAX_REQUEST_BYTES:
            raise web.HTTPBadRequest(text="a check is one small JSON object")
        try:
            asked = CheckRequest.model_validate_json(await request.read())
        except ValidationError:
            raise web.HTTPBadRequest(
                text='expected {"server": "<name>"}, with "project" on connector sandboxes'
            ) from None
        direct = settings.direct
        if hub is not None and managed is not None:
            project = asked.project
            if (now := managed()) is None:
                raise web.HTTPServiceUnavailable(text="the managed records are not read yet")
            registration = hub.registration(project) if project in hub.projects else None
            # What the records no longer give the project is not listed through its
            # connector, whatever its registration still names (MC-26).
            given = now.served.projects.get(project or "", ())
            if (
                project is None
                or registration is None
                or asked.server not in registration.servers
                or asked.server not in given
            ):
                raise web.HTTPNotFound(text="not a server of that project's connector")
            async with checking.setdefault(project, asyncio.Lock()):
                found = await hub.list_tools(project, asked.server)
        elif direct is not None:
            if asked.server not in direct.servers or asked.project not in (None, direct.project):
                raise web.HTTPNotFound(text="not a configured MCP server")
            async with checking.setdefault(None, asyncio.Lock()):
                found = await listings.list(asked.server)
        else:
            raise web.HTTPNotFound()
        return web.json_response(ToolsListed.model_validate(asdict(found)).model_dump(mode="json"))

    async def mcp_status(request: web.Request) -> web.Response:
        """Each connector project's connector and the servers the records assign to it, as
        control finds them now (CS-20, MC-26), with the check token: on connector sandboxes
        only."""
        checked(request)
        connectors = settings.connectors
        if hub is None or managed is None or connectors is None:
            raise web.HTTPNotFound()
        # The hub's state on its own loop; only the canaries' rows are read in a thread.
        now = managed()
        if now is None:
            raise web.HTTPServiceUnavailable(text="the managed records are not read yet")
        found = {
            project: connector
            for project, connector in hub.status().items()
            if project in now.assigned
        }
        registrations = {project: hub.registration(project) for project in found}
        reader = canaries_read
        latest = (
            await asyncio.to_thread(
                lambda: {
                    project: reader.latest_of(project, now.assigned[project]) for project in found
                }
            )
            if reader is not None
            else {}
        )
        status = _mcp_status(found, registrations, now, latest, settings.approval_commands)
        status = status.model_copy(update={"max": connectors.max})
        return web.json_response(status.model_dump(mode="json"))

    async def managed_connectors(request: web.Request) -> web.Response:
        """The managed connectors as the host launcher compiles them (MC-25), with its fence
        token: the Kubernetes runtime manager reads them on its own listener."""
        digest_file = settings.fence_token_sha256_file
        if digest_file is None or managed is None:
            raise web.HTTPNotFound()
        bearer(request, digest_file)
        if (now := managed()) is None:
            # Never an empty set, which the launcher would follow by retiring every connector.
            raise web.HTTPServiceUnavailable(text="the managed records are not read yet")
        return web.json_response(now.served.model_dump(mode="json"))

    app.router.add_get("/health", service_health)
    app.router.add_get("/live", live)
    app.router.add_get("/ready", ready)
    app.router.add_get("/control", control)
    app.router.add_post("/mcp-check", mcp_check)
    app.router.add_get("/mcp-status", mcp_status)
    app.router.add_post("/connectors/fence", fence_connector)
    app.router.add_get("/managed/connectors", managed_connectors)
    fence_digest = settings.fence_token_sha256_file
    if fence_digest is not None and settings.connectors is not None:
        # On a host the launcher is the registrar (MC-20): its routes, with its fence token.
        registrar = ManagedRecords(ControlStore(control_path(settings.state_dir)))

        async def fenced_body(request: web.Request, bound: int) -> bytes | web.Response:
            bearer(request, fence_digest)
            body = await request.read()
            if len(body) > bound:
                refusal = {"error": "invalid_request", "message": "it exceeds its byte bound"}
                return web.json_response(refusal, status=413)
            return body

        listener.add_credential_routes(app, registrar, fenced_body)
        listener.add_connection_routes(app, registrar, fenced_body, hub)

        async def close_registrar(app: web.Application) -> None:
            registrar.control.close()

        app.on_cleanup.append(close_registrar)
    if settings.canaries is not None:
        _canaries(app, settings, settings.canaries, lifecycle, runtime_seen)
    _slot_reports(app, settings)
    app.on_shutdown.append(lifecycle.shutdown)

    async def record_scope(app: web.Application) -> None:
        # For `project create`, which reads only the state directory (deployment_scope).
        await asyncio.to_thread(deployment_scope.record, settings.state_dir, settings.projects)
        # For the CLI and the workspace, which seal to it (MC-19).
        await asyncio.to_thread(record_key, settings.state_dir, settings.sealing)

    app.on_startup.append(record_scope)
    if canaries_read is not None:
        reader = canaries_read

        async def close_canaries(app: web.Application) -> None:
            reader.control.close()

        app.on_cleanup.append(close_canaries)
    digest_file, generation_file = settings.manager_token_sha256_file, settings.generation_file
    if digest_file is not None and generation_file is not None:
        credentials = RuntimeCredentials(
            settings.state_dir / JOURNAL,
            settings.runtime_token_file,
            generation_file,
            placeholder=settings.generation,
        )
        records = ManagedRecords(ControlStore(control_path(settings.state_dir)))
        manager = web.AppRunner(
            _manager_app(
                digest_file,
                lifecycle,
                credentials,
                health,
                connector_credentials,
                hub,
                managed,
                records,
                settings.fetch_pass_budget,
            )
        )

        async def start_manager(app: web.Application) -> None:
            # Revoke before either listener accepts: a restart ends the old runtime.
            credentials.start()
            private_digest(digest_file)
            await manager.setup()
            host, port = bind_address(settings.manager_listen)
            ssl = settings.tls.context() if settings.tls is not None else None
            await web.TCPSite(manager, host, port, ssl_context=ssl).start()

        async def stop_manager(app: web.Application) -> None:
            await manager.cleanup()
            records.control.close()

        app.on_startup.append(start_manager)
        app.on_cleanup.append(stop_manager)
    return app


def _connector_hub(
    app: web.Application, settings: ControlSettings, managed: Callable[[], View | None]
) -> ConnectorHub:
    """The connectors' hub and listener (docs/specs/connector-sandboxes.md, CS-9): it lives
    as long as the service, beside every runtime connection, with a worker client of its
    own for the connectors' held calls and listing reports, and runs the connector
    projects' canaries when ``connectors.canaries`` asks."""
    connectors = settings.connectors
    assert connectors is not None  # noqa: S101 - called only with connectors
    # Every project of the deployment may be made a connector project without a restart
    # (MC-27): the managed records say which are.
    control = ControlStore(control_path(settings.state_dir))
    # Each registration change control reads is recorded, the operator's approvals it shows
    # among them (MC-43), on a thread of its own.
    observations = Observations(control)

    def closed(server: str) -> str | None:
        found = managed()
        return found.closed.get(server) if found is not None else None

    def trouble(project: str, server: str, kind: str, scopes: tuple[str, ...]) -> None:
        # A refusal of a live oauth connection's token (MC-58), on a thread of its own.
        if kind in ("insufficient_scope", "unauthorized"):
            connections.trouble(control, project, server, kind, scopes)

    hub = ConnectorHub(
        {project: connectors.directory / project / REGISTRATION for project in settings.projects},
        image_revision=settings.image_revision,
        observed=observations,
        closed=closed,
        trouble=trouble,
    )
    listener = web.Application(client_max_size=MAX_FRAME_BYTES)
    listener.router.add_get("/connector", hub.accept)
    # A connection that makes no request, or a slow one, holds no socket for long.
    runner = web.AppRunner(listener, keepalive_timeout=connector_hub.CONNECTING_SECONDS)
    worker: WorkerClient | None = None
    stop_canaries = asyncio.Event()
    canaries: asyncio.Task[None] | None = None

    async def start(app: web.Application) -> None:
        nonlocal worker, canaries
        worker = WorkerClient(
            settings.worker,
            private_token(settings.worker_token_file),
            ca_file=settings.worker_ca_file,
        )
        hub.requests, hub.listings = WorkerRequestCheck(worker), WorkerListings(worker)
        await runner.setup()
        host, port = bind_address(connectors.listen)
        ssl = settings.tls.context() if settings.tls is not None else None
        await web.TCPSite(runner, host, port, ssl_context=ssl).start()
        if connectors.canaries is not None:
            await asyncio.to_thread(control.initialize)
            canaries = asyncio.create_task(
                _project_canaries(
                    hub, CanaryStore(control), connectors.canaries, stop_canaries, managed
                )
            )

    async def stop(app: web.Application) -> None:
        stop_canaries.set()
        if canaries is not None:
            canaries.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await canaries
        # Every connector's connection first, so the listener's cleanup waits on none.
        await hub.close()
        await runner.cleanup()
        if worker is not None:
            await worker.close()
        await asyncio.to_thread(observations.close)
        control.close()

    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    return hub


async def _project_canaries(
    hub: ConnectorHub,
    store: CanaryStore,
    canaries: ConnectorCanaries,
    stop: asyncio.Event,
    managed: Callable[[], View | None],
    clock: Clock = SYSTEM_CLOCK,
) -> None:
    """Each connector project's canaries, every ``interval``, the first once the connectors
    have had ``CONNECTOR_WAIT`` to connect: each project's registered servers that the
    records still give it listed through its own connector, recorded as that project's
    (CS-19, MC-26); none while the records are not read."""
    if await wait_or_sleep(clock, stop, CONNECTOR_WAIT):
        return
    while not stop.is_set():
        now = managed()
        for project in sorted(hub.projects) if now is not None else ():
            registration = hub.registration(project)
            given = now.served.projects.get(project, ()) if now is not None else ()
            servers = tuple(s for s in registration.servers if s in given) if registration else ()
            if not servers:
                continue
            runner = CanaryRunner(
                store,
                ConnectorSource(hub, project),
                servers,
                interval=canaries.interval,
                project=project,
            )
            await runner.run_once()
        if await wait_or_sleep(clock, stop, canaries.interval):
            return


def _mcp_status(
    found: Mapping[str, ProjectConnector],
    registrations: Mapping[str, ConnectorRegistration | None],
    managed: View,
    canaries: Mapping[str, Mapping[str, CanaryResult]],
    commands: Mapping[Literal["policy", "ceiling", "max", "provider"], str],
) -> McpStatus:
    """What ``GET /mcp-status`` says: each connector project's connector, and each server
    the records assign to that project (MC-26) as the project gets it, with its latest
    canary, and for one left out why and what approves it (MC-15, MC-16). A server
    assigned to other projects only is not that project's at all, so it is left out rather
    than said to be out of its policy."""
    projects: dict[str, ProjectStatus] = {}
    for project, connector in found.items():
        registration = registrations.get(project)
        latest = canaries.get(project, {})
        servers: dict[str, ServerStatus] = {}
        for server in managed.assigned.get(project, ()):
            held = managed.reason(project, server)
            why = registration.left_out.get(server) if registration is not None else None
            canary = latest.get(server)
            said = (
                CanaryStatus(
                    status=canary.status,
                    at=canary.at,
                    tool_count=canary.tool_count,
                    error_kind=canary.error_kind,
                )
                if canary is not None
                else None
            )
            if held is not None or why is not None:
                reason = held or why
                assert reason is not None  # noqa: S101 - one of the two, just above
                servers[server] = ServerStatus(
                    state="not_in_policy",
                    # One held for listings only has its canaries; no other has any (MC-31).
                    canary=said if reason == LISTED else None,
                    reason=reason,
                    approval=_approval(project, server, reason, managed, registration, commands),
                )
                continue
            if registration is not None and not registration.servers:
                # Registered with none: its policy leaves every server out (CS-22).
                servers[server] = ServerStatus(state="not_in_policy")
            elif (
                registration is not None and server in registration.servers and connector.connected
            ):
                servers[server] = ServerStatus(state="served", since=connector.since, canary=said)
            else:
                # Down, or not yet made with a server the records assigned since.
                servers[server] = ServerStatus(
                    state="connector_unavailable", since=connector.since, canary=said
                )
        projects[project] = ProjectStatus(
            connector=ConnectorStatus(
                connected=connector.connected,
                since=connector.since,
                draining=tuple(
                    DrainingStatus(since=found.since, requests=found.requests)
                    for found in connector.draining
                ),
            ),
            servers=servers,
        )
    return McpStatus(projects=projects)


def _approval(
    project: str,
    server: str,
    reason: Reason,
    managed: View,
    registration: ConnectorRegistration | None,
    commands: Mapping[Literal["policy", "ceiling", "max", "provider"], str],
) -> Approval | None:
    """What approves a server left out for ``reason`` (MC-16): for ``awaiting_policy`` the
    entry the project's policy needs, the revision it was compared with and the command;
    for the ceiling and the slots, the deployment's word on what to change."""
    if reason == "awaiting_policy" and (record := managed.servers.get(server)) is not None:
        command = commands.get("policy")
        wanted: dict[str, JsonValue] = {f"mcp.servers.{server}": entry(server, record)}
        return Approval(
            entry=wanted,
            compared=registration.policy if registration is not None else None,
            command=command.replace("{project}", project) if command is not None else None,
        )
    asked: dict[str, Literal["ceiling", "max", "provider"]] = {
        "awaiting_ceiling": "ceiling",
        "awaiting_slot": "max",
        "provider_not_attached": "provider",
    }
    if reason not in asked:
        return None
    said = commands.get(asked[reason])
    return Approval(command=said) if said is not None else None


def _canaries(
    app: web.Application,
    settings: ControlSettings,
    canaries: CanarySettings,
    lifecycle: ControlLifecycle,
    runtime_seen: asyncio.Event,
) -> None:
    """Run the direct path's MCP canaries in this service, which holds the runtime's
    connection: from the runtime's first handshake, every ``interval``, until shutdown."""
    stop = asyncio.Event()
    task: asyncio.Task[None] | None = None
    control = ControlStore(control_path(settings.state_dir))
    source = RuntimeSource(lambda: lifecycle.channel if lifecycle.handshaken else None)

    async def run() -> None:
        await runtime_seen.wait()
        runner = CanaryRunner(
            CanaryStore(control), source, canaries.servers, interval=canaries.interval
        )
        await runner.run(stop)

    async def start(app: web.Application) -> None:
        nonlocal task
        await asyncio.to_thread(control.initialize)
        task = asyncio.create_task(run())

    async def halt(app: web.Application) -> None:
        stop.set()
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        control.close()

    app.on_startup.append(start)
    app.on_shutdown.append(halt)


def _slot_reports(app: web.Application, settings: ControlSettings) -> None:
    """Report the transfer reservations the control store holds, for the operator's
    alert (``SlotReport``), from start until shutdown."""
    stop = asyncio.Event()
    task: asyncio.Task[None] | None = None
    control = ControlStore(control_path(settings.state_dir), readonly=True)

    async def start(app: web.Application) -> None:
        nonlocal task
        task = asyncio.create_task(SlotReport(control).run(stop))

    async def halt(app: web.Application) -> None:
        stop.set()
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        control.close()

    app.on_startup.append(start)
    app.on_shutdown.append(halt)


def _ready(message: str) -> None:
    print("control capability service ready", flush=True)


def wait_for_store(
    state_dir: Path, patience: float = STARTUP_PATIENCE, *, timeout: float = DEFAULT_TIMEOUT
) -> None:
    """Bring the control store to this version's schema before control starts, waiting up
    to ``patience`` seconds while another process holds it, as the workspace does while it
    migrates the store at an upgrade; each try waits ``timeout``. The site's managed file is
    applied next and would be skipped for a held store. A store still held, or any other
    trouble (a migration that fails, a full disk), is logged and left to the store's next
    use, as before this wait: the managed file's apply and control's own opens meet it
    then, each as it always has."""
    store = ControlStore(control_path(state_dir), timeout=timeout)
    try:
        store.initialize(patience=patience)
    except ControlError as error:
        _log.error("the control store did not open at the start: %s", error.message)
    except (sqlite3.Error, OSError) as error:
        _log.error("the control store did not open at the start: %s", error)
    finally:
        store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, required=True)
    args = parser.parse_args()
    configure_logging("control")
    settings = ControlSettings.model_validate_json(args.settings.read_text(encoding="utf-8"))
    with stop_ends_the_start():
        wait_for_store(settings.state_dir)
        if settings.managed_file is not None:
            apply_at_start(settings.state_dir, settings.managed_file)
    host, port = bind_address(settings.listen)
    web.run_app(
        create_app(settings),
        host=host,
        port=port,
        ssl_context=settings.tls.context() if settings.tls is not None else None,
        print=_ready,
        access_log=None,  # the probes would fill the log; every other service does the same
    )


if __name__ == "__main__":
    main()
