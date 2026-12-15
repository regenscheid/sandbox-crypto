# SPDX-License-Identifier: MIT
"""A client for the worker API (docs/WORKER.md).

It resumes an execution's event stream after a dropped connection, asking
for the events after the last one it saw, so each event arrives once. Every
request has a read timeout, and an event stream's heartbeats tell a quiet
execution from a dead connection, so the client never waits forever.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final, TypeVar

import aiohttp
from pydantic import BaseModel, TypeAdapter, ValidationError

from sandbox_science.contracts import (
    SYSTEM_CLOCK,
    AdmissionRequest,
    AdmissionResult,
    ArtifactRef,
    Capabilities,
    Clock,
    EditFileRequest,
    EditFileResult,
    EnvironmentInfo,
    EnvironmentRequest,
    ErrorKind,
    Event,
    Execution,
    ExecutionContext,
    ExecutionRequest,
    FileContent,
    FileListing,
    GlobListing,
    GlobRequest,
    GrepRequest,
    GrepResult,
    HostPort,
    JobListing,
    JobSandboxRelease,
    JobSandboxReleased,
    JobStatus,
    KernelInfo,
    KernelListing,
    KernelObservation,
    KernelRestartRequest,
    KernelStatusRequest,
    ListFilesRequest,
    Lockfile,
    PolicyRevisionRequest,
    ProvisioningQueue,
    ProvisionOperation,
    ProvisionRequest,
    PublishRequest,
    ReadFileRequest,
    ResultEvent,
    RevisionHistory,
    SessionClosed,
    SessionCloseRequest,
    StageCheck,
    StageCheckRequest,
    StagePutRequest,
    StagePutResult,
    StateEvent,
    WorkerErrorResponse,
    WriteFileRequest,
    WriteFileResult,
)
from sandbox_science.contracts.artifact_inventory import MAX_ARTIFACT_BYTES, ArtifactSnapshot
from sandbox_science.contracts.artifact_retention import (
    MAX_RETENTION_ACK_BYTES,
    ArtifactRetentionAcknowledgement,
)
from sandbox_science.contracts.child_environments import (
    ChildEnvironment,
    ChildEnvironmentEnd,
    ChildEnvironmentList,
    ChildEnvironmentRequest,
    ChildHandBack,
    HandBackRequest,
    InputPart,
    InputStaged,
    ReturnCopyRequest,
)
from sandbox_science.contracts.classifications import (
    MAX_DRAFTS,
    MAX_YAML_CHARS,
    ClassificationAcceptance,
    ClassificationAccepted,
    ClassificationDraft,
    ClassificationDrafts,
    ClassificationInForce,
    ClassificationsInForce,
    DraftRequest,
    DriftAcceptance,
    DriftAccepted,
    ListingReport,
    ListingReported,
    ReportedListing,
    ReportedListings,
    ToolClasses,
    ToolClassQuery,
)
from sandbox_science.contracts.environment_claims import (
    WORKER_OUTAGE_SECONDS,
    EnvironmentClaim,
    EnvironmentClaimResult,
)
from sandbox_science.contracts.mcp_traffic import WorkerMcpTraffic
from sandbox_science.contracts.monitor import MonitorWindow, WorkerMonitor
from sandbox_science.contracts.permission_requests import (
    AnsweredBy,
    GrantWithdrawal,
    GrantWithdrawn,
    PermissionConfirmation,
    PermissionConfirmed,
    PermissionRefusal,
    PermissionRefused,
    PermissionSuperseded,
    PermissionSupersession,
    WorkerPermissionAnswer,
    WorkerPermissionAnswered,
    WorkerPermissionListing,
)
from sandbox_science.contracts.readiness import WorkerReadiness
from sandbox_science.contracts.recovery import (
    EffectControl,
    OperationLookup,
    OperationLookupRequest,
    RecoveryFence,
)
from sandbox_science.contracts.revisions import (
    MAX_LOCKFILE_BYTES,
    MAX_REVISION_PAGE,
    MAX_REVISION_PAGE_BYTES,
)
from sandbox_science.contracts.worker import (
    EVENT_HEARTBEAT_SECONDS,
    MAX_EVENT_BYTES,
    MAX_SESSION_KERNELS,
    PROTOCOL_HEADER,
    PROTOCOL_VERSION,
    Language,
)

from .aio import stop_requested
from .transport_tls import client_tls

_log = logging.getLogger(__name__)
_EVENT: Final = TypeAdapter[Event](Event)
MAX_KERNEL_OBSERVATION_BYTES: Final = 1024 + 512 * MAX_SESSION_KERNELS
"""An observation holds up to ``MAX_SESSION_KERNELS`` kernels, its own and its runs'."""
KERNEL_OBSERVATION_TIMEOUT: Final = 5.0
RECONNECT_DELAY: Final = 0.5
"""The first wait before an event stream that dropped is followed again; it doubles."""
RECONNECT_MAX_DELAY: Final = 10.0
"""The longest wait between two tries at an event stream the worker does not serve."""
_RESTARTING: Final = frozenset({502, 503, 504})
"""Statuses a proxy answers for a worker that is not there, as while its Pod restarts."""
CALL_TIMEOUT: Final = 600.0
"""Seconds a request may go without data from the worker before it is given up."""
STREAM_TIMEOUT: Final = 4 * EVENT_HEARTBEAT_SECONDS
"""Seconds an event stream may go without even a heartbeat before it counts as dropped."""
TRANSFER_TIMEOUT: Final = 300.0
"""Seconds an artifact publication or content transfer may take as a whole."""
RESULT_GRACE: Final = 300.0
"""Seconds past an execution's own limit that ``run`` waits for its result. The worker's
watchdog ends an overdue execution within 90 seconds of its limit."""
PROTOCOL: Final = {PROTOCOL_HEADER: str(PROTOCOL_VERSION)}
MAX_CLASSIFICATION_DRAFTS_BYTES: Final = MAX_DRAFTS * (MAX_YAML_CHARS + 512 * 1024)
_SERVER_RE: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_HEX_RE: Final = re.compile(r"[0-9a-f]{64}")
"""Sent with every request, so that a worker of another protocol version refuses it."""
_Model = TypeVar("_Model", bound=BaseModel)


UNSUPPORTED_FILE_TOOLS: Final = (
    "this worker predates edit_file, glob and grep; upgrade the worker to use them, or "
    "use write_file, list_files and the shell meanwhile"
)


class WorkerAPIError(Exception):
    """The worker answered with an error, or could not be reached (``unavailable``)."""

    def __init__(
        self,
        kind: ErrorKind,
        message: str,
        status: int | None = None,
        *,
        uncertain: bool = False,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status = status
        self.uncertain = uncertain


class WorkerProtocolError(WorkerAPIError):
    """The worker speaks another protocol version (``unsupported``). Releases are lockstep,
    so no caller may read it as a missing feature, fall back, or retry."""


@dataclass(frozen=True)
class WorkerObservationTransport:
    """Private in-memory observer binding; the shared session is borrowed, never owned.

    This is not a browser/tool DTO. All configuration and session values are hidden
    from repr; consumers must not persist or log the copied authorization metadata.
    """

    base_url: str = field(repr=False)
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    session: aiohttp.ClientSession = field(repr=False)


class WorkerClient:
    """The worker API. The keyword arguments set its timeouts and delays, in seconds;
    ``clock`` paces reconnection attempts."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        session: aiohttp.ClientSession | None = None,
        ca_file: Path | None = None,
        stream_timeout: float = STREAM_TIMEOUT,
        reconnect_delay: float = RECONNECT_DELAY,
        max_reconnect_delay: float = RECONNECT_MAX_DELAY,
        outage_seconds: float = WORKER_OUTAGE_SECONDS,
        result_grace: float = RESULT_GRACE,
        observation_timeout: float = KERNEL_OBSERVATION_TIMEOUT,
        transfer_timeout: float = TRANSFER_TIMEOUT,
        clock: Clock = SYSTEM_CLOCK,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        if ca_file is not None and (session is not None or not base_url.startswith("https://")):
            raise ValueError("worker CA requires HTTPS and an owned HTTP session")
        self._tls = client_tls(ca_file) if ca_file is not None else None
        self.stream_timeout = stream_timeout
        self.reconnect_delay = reconnect_delay
        self.max_reconnect_delay = max_reconnect_delay
        self.outage_seconds = outage_seconds
        """How long an event stream is followed again while the worker does not serve it
        (``WORKER_OUTAGE_SECONDS``): a worker restart's minutes."""
        self.result_grace = result_grace
        self.observation_timeout = observation_timeout
        self.transfer_timeout = transfer_timeout
        self.clock = clock
        self._headers = {"Authorization": f"Bearer {token}"}
        self._session = session
        self._owns_session = session is None
        self._run_closing = False
        self._run_work: set[asyncio.Task[BaseModel]] = set()
        self._run_close_task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> WorkerClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        """Drain selected request owners before closing this client's owned session."""
        if self._run_close_task is None or (
            self._run_close_task.done() and self._owns_session and self._session is not None
        ):
            self._run_closing = True

            async def actual() -> None:
                work = tuple(self._run_work)
                for task in work:
                    task.cancel()
                if work:
                    await asyncio.gather(*work, return_exceptions=True)
                if self._owns_session and self._session is not None:
                    await self._session.close()
                    self._session = None

            self._run_close_task = asyncio.create_task(actual())
        await _selected_owned(self._run_close_task, cancel_on_interrupt=False)

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None:
            connector = aiohttp.TCPConnector(ssl=self._tls) if self._tls is not None else None
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(sock_connect=10),
                connector=connector,
            )
        return self._session

    def _observation_configuration(self) -> tuple[str, tuple[tuple[str, str], ...]]:
        if (
            type(self.base_url) is not str
            or not 1 <= len(self.base_url) <= 4096
            or type(self._headers) is not dict
            or len(self._headers) != 1
            or set(self._headers) != {"Authorization"}
        ):
            raise WorkerAPIError(ErrorKind.UNAVAILABLE, "worker configuration is unavailable")
        authorization = self._headers["Authorization"]
        if type(authorization) is not str or not 1 <= len(authorization) <= 8192:
            raise WorkerAPIError(ErrorKind.UNAVAILABLE, "worker configuration is unavailable")
        return self.base_url, (("Authorization", authorization),)

    def observation_transport(self) -> WorkerObservationTransport:
        """Copy bounded trusted configuration and borrow the existing HTTP session.

        Creating the HTTP client does not contact a worker or open an executor.
        The original WorkerClient still owns session shutdown; an observer owns
        only its individual request and must drain it before that shutdown.
        """
        endpoint, headers = self._observation_configuration()
        session = self._http()
        if session.closed:
            raise WorkerAPIError(ErrorKind.UNAVAILABLE, "worker transport is closed")
        return WorkerObservationTransport(endpoint, headers, session)

    async def _call(
        self,
        method: str,
        path: str,
        model: type[_Model],
        body: BaseModel | None = None,
        params: dict[str, str] | None = None,
        max_bytes: int | None = None,
    ) -> _Model:
        return (await self._request(method, path, model, body, params, max_bytes))[0]

    async def _request(
        self,
        method: str,
        path: str,
        model: type[_Model],
        body: BaseModel | None = None,
        params: dict[str, str] | None = None,
        max_bytes: int | None = None,
        *,
        total_timeout: float | None = None,
        allow_redirects: bool = True,
    ) -> tuple[_Model, int]:
        """The response as ``model``, and its status; a body over ``max_bytes`` is an error."""
        if isinstance(body, WriteFileRequest) and len(body.content_b64) > 8 * 1024 * 1024:
            data = await _selected_owned(
                asyncio.create_task(asyncio.to_thread(body.model_dump_json)),
                cancel_on_interrupt=False,
            )
        else:
            data = body.model_dump_json() if body else None
        try:
            async with self._http().request(
                method,
                self.base_url + path,
                data=data,
                params=params,
                headers={**self._headers, **PROTOCOL, "Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(
                    total=total_timeout, sock_connect=10, sock_read=CALL_TIMEOUT
                ),
                allow_redirects=allow_redirects,
            ) as response:
                await check_protocol(response)
                if max_bytes is None:
                    payload = await response.read()
                else:
                    payload = await _bounded_body(response.content, max_bytes)
                if response.status >= 400 or (not allow_redirects and 300 <= response.status < 400):
                    raise _error(payload, response.status)
        except WorkerAPIError as exc:
            # A proxy failure or malformed successful reply cannot establish whether
            # a submitted effect ran. A definite application refusal can be shown to
            # the model as an ordinary error.
            if method != "GET" and (exc.status is None or exc.status >= 500):
                exc.uncertain = True
            raise
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise WorkerAPIError(
                ErrorKind.UNAVAILABLE,
                f"cannot reach the worker: {exc}",
                uncertain=method != "GET",
            ) from exc
        try:
            return model.model_validate_json(payload), response.status
        except ValidationError as exc:
            raise WorkerAPIError(
                ErrorKind.INTERNAL,
                f"unexpected worker response: {str(exc)[:500]}",
                uncertain=method != "GET",
            ) from exc

    # Environments (D73): the worker creates sandboxes under stored policy revisions.

    async def readiness(self) -> WorkerReadiness:
        """Check authentication/protocol without starting any environment or executor."""
        reply = (
            await self._request(
                "GET",
                "/v1/ready",
                WorkerReadiness,
                max_bytes=4096,
                total_timeout=10.0,
                allow_redirects=False,
            )
        )[0]
        if reply.protocol != PROTOCOL_VERSION:
            raise WorkerProtocolError(ErrorKind.UNSUPPORTED, "worker readiness protocol mismatch")
        return reply

    async def create_environment(self, request: EnvironmentRequest) -> EnvironmentInfo:
        return await self._call("POST", "/v1/environments", EnvironmentInfo, request)

    async def claim_environment(self, request: EnvironmentClaim) -> EnvironmentClaimResult:
        """Grant, renew or release a bounded idle-retention claim."""
        return (
            await self._request(
                "POST",
                "/v1/environment-claims",
                EnvironmentClaimResult,
                request,
                max_bytes=4096,
                total_timeout=10.0,
                allow_redirects=False,
            )
        )[0]

    async def environment(self, environment_id: str) -> EnvironmentInfo:
        return await self._call("GET", f"/v1/environments/{environment_id}", EnvironmentInfo)

    async def revise_environment(self, environment_id: str, policy: str) -> EnvironmentInfo:
        return await self._call(
            "POST",
            f"/v1/environments/{environment_id}/policy",
            EnvironmentInfo,
            PolicyRevisionRequest(policy=policy),
        )

    async def delete_environment(self, environment_id: str) -> EnvironmentInfo:
        return await self._call("DELETE", f"/v1/environments/{environment_id}", EnvironmentInfo)

    async def admit_hosts(
        self,
        environment_id: str,
        hosts: Sequence[HostPort],
        *,
        context: ExecutionContext | None = None,
    ) -> AdmissionResult:
        """Have the worker admit hosts before code contacts them (D69)."""
        return await self._call(
            "POST",
            f"/v1/environments/{environment_id}/admissions",
            AdmissionResult,
            AdmissionRequest(hosts=tuple(hosts), context=context),
        )

    async def revisions(
        self, environment_id: str, *, after: int = -1, limit: int = MAX_REVISION_PAGE
    ) -> RevisionHistory:
        """A page of the environment's revisions after revision ``after``, oldest first: how
        each change to its packages came, and its lockfile. The page's ``next_after`` is the
        ``after`` of the next page, while there is one."""
        return await self._call(
            "GET",
            f"/v1/environments/{environment_id}/revisions",
            RevisionHistory,
            params={"after": str(after), "limit": str(limit)},
            max_bytes=MAX_REVISION_PAGE_BYTES,
        )

    async def lockfile(self, environment_id: str, revision: int) -> Lockfile:
        """The packages of one revision of the environment (Conda provisioning, CP-18)."""
        return await self._call(
            "GET",
            f"/v1/environments/{environment_id}/revisions/{revision}/lockfile",
            Lockfile,
            max_bytes=MAX_LOCKFILE_BYTES,
        )

    async def fence(self, request: RecoveryFence) -> RecoveryFence:
        """Install a session epoch; requires the host service's recovery-control credential."""
        return (
            await self._request(
                "POST",
                "/v1/recovery/fence",
                RecoveryFence,
                request,
                max_bytes=4096,
                total_timeout=10,
                allow_redirects=False,
            )
        )[0]

    async def lookup(self, context: ExecutionContext, operation_id: str) -> OperationLookup:
        """Observe an original operation without resubmission, wake or executor connection."""
        return (
            await self._request(
                "POST",
                "/v1/operations/lookup",
                OperationLookup,
                OperationLookupRequest(context=context, operation_id=operation_id),
                max_bytes=32 * 1024 * 1024,
                total_timeout=10,
                allow_redirects=False,
            )
        )[0]

    # Provisioning operations (Conda provisioning, CP-1 to CP-25).

    async def provision(self, request: ProvisionRequest) -> tuple[ProvisionOperation, bool]:
        """Ask for a capability or packages; True when the worker created the operation,
        False when it had one from an earlier submission with the same operation ID."""
        operation, status = await self._request(
            "POST", "/v1/provisioning", ProvisionOperation, request
        )
        return operation, status == 201

    async def provision_status(
        self,
        provision_id: str,
        *,
        after: int = -1,
        wait: float = 0.0,
        project_id: str | None = None,
    ) -> ProvisionOperation:
        """The operation; with ``after``, once its record is newer than that ``seq``, it has
        finished, or ``wait`` seconds (at most 60) have passed."""
        params = {"after": str(after), "wait": str(max(0, min(60, int(wait))))}
        return await self._call(
            "GET",
            f"/v1/provisioning/{provision_id}",
            ProvisionOperation,
            params={**params, **_project(project_id)},
        )

    async def cancel_provision(
        self,
        provision_id: str,
        *,
        project_id: str | None = None,
        context: ExecutionContext | None = None,
    ) -> ProvisionOperation:
        return await self._call(
            "POST",
            f"/v1/provisioning/{provision_id}/cancel",
            ProvisionOperation,
            EffectControl(context=context) if context is not None else None,
            params=_project(project_id),
        )

    async def provisioning_queue(
        self, environment_id: str, *, project_id: str | None = None
    ) -> ProvisioningQueue:
        """The environment's operations that have not finished, in request order; with
        ``project_id``, only if the environment is that project's."""
        return await self._call(
            "GET",
            f"/v1/environments/{environment_id}/provisioning",
            ProvisioningQueue,
            params=_project(project_id),
        )

    # Network and package permission requests, for the workspace (D97).

    async def permission_requests(self, project_id: str) -> WorkerPermissionListing:
        """The project's unanswered network and package permission requests."""
        return await self._call(
            "GET",
            "/v1/permission-requests",
            WorkerPermissionListing,
            params={"project": project_id},
            max_bytes=4 * 1024 * 1024,
        )

    async def answer_permission_request(
        self, seq: int, answer: WorkerPermissionAnswer
    ) -> WorkerPermissionAnswered:
        """Relay the user's answer to one of them."""
        return await self._call(
            "POST", f"/v1/permission-requests/{seq}/answer", WorkerPermissionAnswered, answer
        )

    async def withdraw_permission_grant(self, asked: GrantWithdrawal) -> GrantWithdrawn:
        """End the live answers of a grant the user revoked (D97): the requests they answer
        ask again on their next try."""
        return await self._call("POST", "/v1/permission-grants/withdraw", GrantWithdrawn, asked)

    async def confirm_permission_request(
        self, seq: int, asked: PermissionConfirmation
    ) -> PermissionConfirmed:
        """Whether MCP request ``seq`` is ``asked``'s call and stands as its refusal said
        (D98): any client, for its own projects."""
        return await self._call(
            "POST", f"/v1/permission-requests/{seq}/confirm", PermissionConfirmed, asked
        )

    async def supersede_permission_request(
        self, seq: int, asked: PermissionSupersession
    ) -> PermissionSuperseded:
        """Withdraw MCP request ``seq`` for the later request a retry of the same call made
        under another policy revision (docs/specs/connector-sandboxes.md, CS-37): any
        client, for its own projects."""
        return await self._call(
            "POST", f"/v1/permission-requests/{seq}/supersede", PermissionSuperseded, asked
        )

    async def refuse_permission_request(
        self, seq: int, asked: PermissionRefusal
    ) -> PermissionRefused:
        """Deny MCP request ``seq``, one call's, for the run that delegated its caller (D99),
        while nobody has answered it: any client, for its own projects. ``conflict`` when
        the user answered it first."""
        return await self._call(
            "POST", f"/v1/permission-requests/{seq}/refuse", PermissionRefused, asked
        )

    async def report_mcp_listing(self, report: ListingReport) -> ListingReported:
        """Report a listing the agent runtime's direct client read, for the worker to compare
        with the project's pin and record a drift (D98): any client, for its own projects."""
        return await self._call("POST", "/v1/mcp-listings", ListingReported, report)

    async def mcp_tool_classes(self, query: ToolClassQuery) -> ToolClasses:
        """The class the project's classification in force gives each listed tool, by name
        and the digest the host computed (DA-7): any client, for its own projects."""
        return await self._call(
            "POST", "/v1/mcp-tool-classes", ToolClasses, query, max_bytes=1024 * 1024
        )

    async def mcp_listings(self, project_id: str) -> list[ReportedListing]:
        """The latest listing the agent runtime's client reported of each of the project's
        servers, each tool as the policy and classification in force decide it: an operator
        client's read, for the workspace's MCP services view (D98)."""
        found = await self._call(
            "GET",
            "/v1/mcp-listings",
            ReportedListings,
            params={"project": project_id},
            max_bytes=8 * 1024 * 1024,
        )
        return list(found.root)

    # Monitor figures, for the workspace's Monitor view (D103).

    async def monitor(self, project_id: str, window: MonitorWindow) -> WorkerMonitor:
        """The project's monitor figures for the window: an operator client's read."""
        return await self._call(
            "GET",
            "/v1/monitor",
            WorkerMonitor,
            params={"project": project_id, "window": window},
            max_bytes=4 * 1024 * 1024,
        )

    async def mcp_traffic(
        self,
        project_id: str,
        *,
        session: str | None = None,
        run: str | None = None,
        tool: str | None = None,
        after: int = 0,
    ) -> WorkerMcpTraffic:
        """A page of the project's inspected MCP calls, oldest first after ``after``: an
        operator client's read."""
        params: dict[str, str] = {"project": project_id}
        for name, value in (("session", session), ("run", run), ("tool", tool)):
            if value is not None:
                params[name] = value
        if after:
            params["after"] = str(after)
        return await self._call(
            "GET", "/v1/mcp-traffic", WorkerMcpTraffic, params=params, max_bytes=16 * 1024 * 1024
        )

    # MCP servers' classifications, for the workspace's review view (D96, CL-6).

    async def classifications(self, project_id: str) -> list[ClassificationInForce]:
        """Each configured server's classification in force for the project."""
        found = await self._call(
            "GET",
            "/v1/classifications",
            ClassificationsInForce,
            params={"project": project_id},
            max_bytes=8 * 1024 * 1024,
        )
        return list(found.root)

    async def classification_drafts(
        self, project_id: str, server: str
    ) -> list[ClassificationDraft]:
        """The drafts a model wrote for the project's server, newest first."""
        found = await self._call(
            "GET",
            f"/v1/classifications/{_server(server)}/drafts",
            ClassificationDrafts,
            params={"project": project_id},
            max_bytes=MAX_CLASSIFICATION_DRAFTS_BYTES,
        )
        return list(found.root)

    async def make_classification_draft(
        self, project_id: str, server: str, by: AnsweredBy | None = None
    ) -> ClassificationDraft:
        """Have the worker draft the project's server's classification from the latest
        listing a check of it reported, from its hints alone (MC-32), as ``by`` asked."""
        return await self._call(
            "POST",
            f"/v1/classifications/{_server(server)}/drafts",
            ClassificationDraft,
            DraftRequest(project=project_id, source="hints", by=by),
            max_bytes=MAX_CLASSIFICATION_DRAFTS_BYTES // MAX_DRAFTS,
        )

    async def accept_classification_draft(
        self, server: str, draft: str, acceptance: ClassificationAcceptance
    ) -> ClassificationAccepted:
        """Relay the user's acceptance of a draft, edited or not."""
        return await self._call(
            "POST",
            f"/v1/classifications/{_server(server)}/drafts/{_draft(draft)}/accept",
            ClassificationAccepted,
            acceptance,
        )

    async def accept_classification_drift(
        self, server: str, acceptance: DriftAcceptance
    ) -> DriftAccepted:
        """Relay the user's re-acceptance of a server's drifted tool list."""
        return await self._call(
            "POST",
            f"/v1/classifications/{_server(server)}/drift/accept",
            DriftAccepted,
            acceptance,
        )

    async def export_classification(
        self, project_id: str, server: str, revision: str
    ) -> ClassificationExport:
        """A project's accepted classification revision, its YAML exactly as stored, to
        check in; WorkerAPIError when its bytes do not hash to ``revision``."""
        try:
            async with self._http().get(
                f"{self.base_url}/v1/classifications/{_server(server)}/revisions/"
                f"{_draft(revision)}/export",
                params={"project": project_id},
                headers={**self._headers, **PROTOCOL},
                timeout=aiohttp.ClientTimeout(sock_connect=10, sock_read=CALL_TIMEOUT),
            ) as response:
                await check_protocol(response)
                data = await _bounded_body(response.content, MAX_YAML_CHARS + 1)
                if response.status >= 400:
                    raise _error(data, response.status)
                accepted = response.headers.get("X-Classification-Accepted-At")
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise WorkerAPIError(ErrorKind.UNAVAILABLE, f"cannot reach the worker: {exc}") from exc
        if hashlib.sha256(data).hexdigest() != revision:
            raise WorkerAPIError(ErrorKind.INTERNAL, "the exported revision fails its digest")
        try:
            at = datetime.fromisoformat(accepted) if accepted is not None else None
        except ValueError:
            at = None
        return ClassificationExport(server, revision, data, at)

    # Executions.

    async def submit(self, request: ExecutionRequest) -> Execution:
        return await self._call("POST", "/v1/executions", Execution, request)

    async def get(self, execution_id: str, *, project_id: str | None = None) -> Execution:
        return await self._call(
            "GET",
            f"/v1/executions/{execution_id}",
            Execution,
            params=_project(project_id),
            max_bytes=MAX_EVENT_BYTES,
        )

    async def cancel(
        self,
        execution_id: str,
        *,
        project_id: str | None = None,
        context: ExecutionContext | None = None,
    ) -> Execution:
        return await self._call(
            "POST",
            f"/v1/executions/{execution_id}/cancel",
            Execution,
            EffectControl(context=context) if context is not None else None,
            params=_project(project_id),
        )

    async def events(
        self, execution_id: str, after: int = 0, *, project_id: str | None = None
    ) -> AsyncGenerator[Event, None]:
        """Yield the execution's events after ``after``, reconnecting as needed.

        The worker sends an empty line while an execution is quiet; a stream that
        carries nothing at all for ``stream_timeout`` seconds counts as dropped. A dropped
        stream, or one the worker does not serve, is followed again by the execution's ID
        from the last event it gave, with a growing wait, for ``outage_seconds`` since it
        last carried anything, an event or a heartbeat; an answer ``unavailable``, such as a
        proxy's 503 before a restarting worker, counts as a drop. A restarted worker
        reattaches its executions, so the
        result reaches the caller as usual. Past that, the stream is lost.
        """
        failures = 0
        away: float | None = None
        """When the stream last stopped carrying anything, by the monotonic clock."""

        async def again(exc: Exception | None) -> None:
            nonlocal failures, away
            stop_requested()  # a cancel the failed request absorbed still stops
            failures += 1
            away = self.clock.monotonic() if away is None else away
            if self.clock.monotonic() - away >= self.outage_seconds:
                raise WorkerAPIError(
                    ErrorKind.UNAVAILABLE,
                    f"lost the worker's event stream for {self.outage_seconds:g} s: "
                    + (str(exc) if exc is not None else "it kept ending early"),
                    uncertain=True,
                ) from exc
            _log.info("event stream dropped (%s); resuming after %d", exc, after)
            delay = self.reconnect_delay * 2 ** min(failures - 1, 16)
            await self.clock.sleep(min(delay, self.max_reconnect_delay))

        while True:
            try:
                async with self._http().get(
                    f"{self.base_url}/v1/executions/{execution_id}/events",
                    params={"after": str(after), **_project(project_id)},
                    headers={**self._headers, **PROTOCOL},
                    timeout=aiohttp.ClientTimeout(
                        total=None, sock_connect=10, sock_read=self.stream_timeout
                    ),
                ) as response:
                    await check_protocol(response)
                    if response.status in _RESTARTING:
                        raise aiohttp.ClientResponseError(
                            response.request_info, (), status=response.status
                        )
                    if response.status >= 400:
                        raise _error(await response.read(), response.status)
                    async for line in _lines(response.content, MAX_EVENT_BYTES):
                        # The worker serves the stream: an outage, if there was one, is over.
                        failures, away = 0, None
                        if not line.strip():
                            continue  # a heartbeat
                        try:
                            event = _EVENT.validate_json(line)
                        except ValidationError as exc:
                            raise WorkerAPIError(
                                ErrorKind.INTERNAL, f"unexpected event from the worker: {exc}"
                            ) from exc
                        after = event.seq
                        yield event
                        if isinstance(event, ResultEvent):
                            return
            except (TimeoutError, aiohttp.ClientError) as exc:
                await again(exc)
                continue
            except WorkerAPIError as exc:
                # A proxy's 502/503/504 before a restarting worker, or the worker's own
                # ``unavailable``: followed again within the window, as a drop is.
                if exc.kind is not ErrorKind.UNAVAILABLE or isinstance(exc, WorkerProtocolError):
                    raise
                await again(exc)
                continue
            # The stream ended without a result: ask again from where it stopped.
            await again(None)

    async def run(
        self,
        request: ExecutionRequest,
        on_event: Callable[[Event], Awaitable[None]] | None = None,
        *,
        on_submitted: Callable[[Execution, bool], None] | None = None,
    ) -> Execution:
        """Submit ``request`` and follow it to its end.

        ``on_submitted`` learns whether the worker created the execution (True) or
        had one from an earlier submission with the same operation ID (False).
        """
        execution, status = await self._request("POST", "/v1/executions", Execution, request)
        created = status == 201
        if not created:
            _log.warning(
                "operation %s was submitted before: following its execution %s",
                request.operation_id,
                execution.execution_id,
            )
        if on_submitted is not None:
            on_submitted(execution, created)
        project_id = request.context.project_id
        events = self.events(execution.execution_id, project_id=project_id)
        limit = request.timeout_seconds
        if limit is None:
            # A job without a limit of its own has the policy's default, which the worker set.
            limit = execution.job.timeout_seconds if execution.job is not None else 0.0
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout(limit + self.result_grace) as scope:
                async with contextlib.aclosing(events):
                    async for event in events:
                        if on_event is not None:
                            await on_event(event)
                        if isinstance(event, ResultEvent):
                            return event.execution
                        if isinstance(event, StateEvent) and event.state == "running":
                            # The limit counts from the start: waiting behind a package
                            # command in the environment does not count (CP-12).
                            when = scope.when() or 0.0
                            scope.reschedule(max(when, loop.time() + limit + self.result_grace))
        except TimeoutError as exc:
            raise WorkerAPIError(
                ErrorKind.UNAVAILABLE,
                f"no result from the worker {self.result_grace:g} s after the execution's limit",
                uncertain=True,
            ) from exc
        except WorkerAPIError as exc:
            exc.uncertain = True
            raise
        try:
            return await self.get(execution.execution_id, project_id=project_id)
        except WorkerAPIError as exc:
            exc.uncertain = True
            raise

    async def jobs(
        self, context: ExecutionContext, *, limit: int = 100, after: str | None = None
    ) -> JobListing:
        """List this session's jobs, never another session's or environment's."""
        return await self._call(
            "GET",
            "/v1/jobs",
            JobListing,
            params={
                "project_id": context.project_id,
                "session_id": context.session_id,
                "environment_id": context.environment_id,
                "limit": str(limit),
                **({"after": after} if after is not None else {}),
            },
            max_bytes=8 * 1024 * 1024,
        )

    async def job_status(self, execution_id: str, *, project_id: str) -> JobStatus:
        return await self._call(
            "GET",
            f"/v1/jobs/{execution_id}",
            JobStatus,
            params=_project(project_id),
            max_bytes=1024 * 1024,
        )

    async def release_job_sandbox(
        self, execution_id: str, context: ExecutionContext, operation_id: str
    ) -> JobSandboxReleased:
        """Release a retained job sandbox now (JS-24): the user's action, for an operator
        client; the worker refuses a sandbox that is not retained."""
        return await self._call(
            "POST",
            f"/v1/job-sandboxes/{execution_id}/release",
            JobSandboxReleased,
            JobSandboxRelease(context=context, operation_id=operation_id),
        )

    # Child environments (docs/specs/child-environments.md).

    async def create_child_environment(self, request: ChildEnvironmentRequest) -> ChildEnvironment:
        """Admit a delegation's own environment, made from the session's in the
        background; refused at once, with the reason, when it may not have one (CE-9)."""
        return await self._call("POST", "/v1/child-environments", ChildEnvironment, request)

    async def child_environment(
        self, environment_id: str, context: ExecutionContext
    ) -> ChildEnvironment:
        """A child environment of the session ``context`` names."""
        return await self._call(
            "GET",
            f"/v1/child-environments/{environment_id}",
            ChildEnvironment,
            params=_session(context),
            max_bytes=8 * 1024 * 1024,
        )

    async def child_environments(self, context: ExecutionContext) -> ChildEnvironmentList:
        """The session's child environments, ended ones included."""
        return await self._call(
            "GET",
            "/v1/child-environments",
            ChildEnvironmentList,
            params=_session(context),
            max_bytes=32 * 1024 * 1024,
        )

    async def hand_back(self, environment_id: str, request: HandBackRequest) -> ChildHandBack:
        """Copy a delegation's files into the session's ``work/<delegation_id>/`` (CE-6)."""
        return await self._call(
            "POST",
            f"/v1/child-environments/{environment_id}/hand-back",
            ChildHandBack,
            request,
            max_bytes=8 * 1024 * 1024,
        )

    async def copy_returned(self, environment_id: str, request: ReturnCopyRequest) -> ChildHandBack:
        """Copy a returned task's result files into the session's
        ``work/<delegation_id>/.handback/returned/<result>/`` (CE-6, PD-46)."""
        return await self._call(
            "POST",
            f"/v1/child-environments/{environment_id}/returned",
            ChildHandBack,
            request,
            max_bytes=8 * 1024 * 1024,
        )

    async def stage_child_input(self, environment_id: str, part: InputPart) -> InputStaged:
        """Part of an input from control's retained content, into a ready child
        environment's ``inputs/`` (CE-7)."""
        return await self._call(
            "POST", f"/v1/child-environments/{environment_id}/inputs", InputStaged, part
        )

    async def end_child_environment(
        self, environment_id: str, request: ChildEnvironmentEnd
    ) -> ChildEnvironment:
        """Release a child environment, or keep it after an incomplete hand-back (CE-4)."""
        return await self._call(
            "POST",
            f"/v1/child-environments/{environment_id}/end",
            ChildEnvironment,
            request,
            max_bytes=8 * 1024 * 1024,
        )

    # Kernels, files and artifacts.

    async def capabilities(self, environment_id: str) -> Capabilities:
        return await self._call(
            "GET", "/v1/capabilities", Capabilities, params={"environment_id": environment_id}
        )

    async def kernel_status(self, context: ExecutionContext) -> KernelListing:
        """This context's running kernels with durable birth/current package revisions."""
        result = await self._call(
            "POST", "/v1/kernels/status", KernelListing, KernelStatusRequest(context=context)
        )
        if (result.environment_id, result.session_id) != (
            context.environment_id,
            context.session_id,
        ):
            raise WorkerAPIError(ErrorKind.UNAVAILABLE, "worker returned another kernel scope")
        return result

    async def observe_kernels(self, context: ExecutionContext) -> KernelObservation:
        """Observe an already connected executor; never fall back to waking status."""
        result, _ = await self._request(
            "POST",
            "/v1/kernels/observe",
            KernelObservation,
            KernelStatusRequest(context=context),
            max_bytes=MAX_KERNEL_OBSERVATION_BYTES,
            total_timeout=self.observation_timeout,
            allow_redirects=False,
        )
        if (result.environment_id, result.session_id) != (
            context.environment_id,
            context.session_id,
        ):
            raise WorkerAPIError(ErrorKind.UNAVAILABLE, "worker returned another kernel scope")
        return result

    async def restart_kernel(
        self,
        context: ExecutionContext,
        language: Language = "python",
        run: str | None = None,
        *,
        only_if_absent: bool = False,
    ) -> KernelInfo:
        """Restart the session's kernel of ``language``, or ``run``'s own."""
        request = KernelRestartRequest(
            context=context, language=language, run=run, only_if_absent=only_if_absent
        )
        return await self._call("POST", "/v1/kernels/restart", KernelInfo, request)

    async def close_session(
        self, context: ExecutionContext, run: str | None = None
    ) -> SessionClosed:
        """Stop the session's kernels, or only ``run``'s own when it ends; the next cell
        starts a new generation."""
        request = SessionCloseRequest(context=context, run=run)
        return await self._call("POST", "/v1/sessions/close", SessionClosed, request)

    async def read_file(self, request: ReadFileRequest) -> FileContent:
        return await self._call("POST", "/v1/files/read", FileContent, request)

    async def write_file(self, request: WriteFileRequest) -> WriteFileResult:
        return await self._call("POST", "/v1/files/write", WriteFileResult, request)

    async def list_files(self, request: ListFilesRequest) -> FileListing:
        return await self._call("POST", "/v1/files/list", FileListing, request)

    async def edit_file(self, request: EditFileRequest) -> EditFileResult:
        return await self._file_tool("/v1/files/edit", EditFileResult, request)

    async def glob_files(self, request: GlobRequest) -> GlobListing:
        return await self._file_tool("/v1/files/glob", GlobListing, request)

    async def grep_files(self, request: GrepRequest) -> GrepResult:
        return await self._file_tool("/v1/files/grep", GrepResult, request)

    async def _file_tool(self, path: str, model: type[_Model], request: BaseModel) -> _Model:
        """A route of ``edit_file``, ``glob`` or ``grep``. A worker that predates them
        answers 404 without an error of its own: it ran nothing, so that is
        ``unsupported``, never an unknown effect (docs/COMPATIBILITY.md)."""
        try:
            return await self._call("POST", path, model, request)
        except WorkerAPIError as error:
            if error.status == 404 and error.kind is ErrorKind.INTERNAL:
                raise WorkerAPIError(
                    ErrorKind.UNSUPPORTED, UNSUPPORTED_FILE_TOOLS, error.status
                ) from error
            raise

    async def stage_check(self, request: StageCheckRequest) -> StageCheck:
        """Whether a skill pack is staged as expected, sealed once it is (SK-16)."""
        return await self._call("POST", "/v1/skills/check", StageCheck, request)

    async def stage_put(self, request: StagePutRequest) -> StagePutResult:
        return await self._call("POST", "/v1/skills/put", StagePutResult, request)

    async def publish(self, request: PublishRequest) -> ArtifactRef:
        return await self._call("POST", "/v1/artifacts", ArtifactRef, request)

    async def acknowledge_artifact_retention(
        self, acknowledgement: ArtifactRetentionAcknowledgement, *, timeout: float = 5.0
    ) -> ArtifactRetentionAcknowledgement:
        """Idempotent trusted control ACK; it never recaptures a workspace path."""
        body = acknowledgement.model_dump_json()
        if len(body.encode()) > MAX_RETENTION_ACK_BYTES or not 0 < timeout <= 5:
            raise WorkerAPIError(ErrorKind.INVALID_REQUEST, "artifact retention request too large")
        try:
            async with self._http().post(
                f"{self.base_url}/v1/artifacts/{acknowledgement.snapshot.artifact_id}/retention",
                params={"project_id": acknowledgement.snapshot.project_id},
                data=body,
                headers={**self._headers, **PROTOCOL, "Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(total=timeout),
                allow_redirects=False,
                auto_decompress=False,
            ) as response:
                await check_protocol(response)
                if response.headers.get("Content-Encoding", "identity") != "identity" or (
                    response.content_length is not None
                    and response.content_length > MAX_RETENTION_ACK_BYTES
                ):
                    raise WorkerAPIError(ErrorKind.INTERNAL, "invalid retention response bound")
                payload = await _bounded_body(response.content, MAX_RETENTION_ACK_BYTES)
                if response.status >= 400:
                    raise _error(payload, response.status)
                if response.status != 200:
                    raise WorkerAPIError(ErrorKind.INTERNAL, "unexpected retention status")
                echoed = ArtifactRetentionAcknowledgement.model_validate_json(payload)
                if echoed != acknowledgement:
                    raise WorkerAPIError(ErrorKind.CONFLICT, "retention acknowledgement differs")
                return echoed
        except (aiohttp.ClientError, TimeoutError) as error:
            raise WorkerAPIError(
                ErrorKind.UNAVAILABLE, "retention transport failed; acknowledgement remains pending"
            ) from error
        except (ValidationError, RecursionError, UnicodeError) as error:
            raise WorkerAPIError(ErrorKind.INTERNAL, "invalid retention acknowledgement") from error

    async def publish_snapshot(self, request: PublishRequest) -> ArtifactRef:
        """Bounded metadata publication for durable control ingestion; never redirect."""
        body = request.model_dump_json()
        if len(body.encode()) > 16 * 1024:
            raise WorkerAPIError(ErrorKind.INVALID_REQUEST, "artifact publish request is too large")
        try:
            async with self._http().post(
                f"{self.base_url}/v1/artifacts",
                data=body,
                headers={**self._headers, **PROTOCOL, "Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(total=self.transfer_timeout),
                allow_redirects=False,
            ) as response:
                await check_protocol(response)
                payload = await _bounded_body(
                    response.content, 16 * 1024 if response.status == 201 else 8192
                )
                if response.status >= 400:
                    raise _error(payload, response.status)
                if response.status != 201:
                    raise WorkerAPIError(
                        ErrorKind.INTERNAL, "unexpected artifact publication status"
                    )
                return ArtifactSnapshot.model_validate_json(payload)
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise WorkerAPIError(
                ErrorKind.UNAVAILABLE,
                "artifact publication transport failed; outcome may be unknown",
            ) from exc
        except (ValidationError, RecursionError, UnicodeError) as exc:
            raise WorkerAPIError(
                ErrorKind.INTERNAL, "invalid artifact publication metadata; outcome may be unknown"
            ) from exc

    async def verified_artifact_content(
        self, reference: ArtifactRef, *, max_bytes: int = 8 * 1024 * 1024
    ) -> bytes:
        """Fetch exact project/hash/size-bound bytes, with total deadline and hard cap."""
        data = bytearray()

        async def write(chunk: bytes) -> None:
            data.extend(chunk)

        await self.stream_artifact_content(reference, write, max_bytes=max_bytes)
        return bytes(data)

    async def stream_artifact_content(
        self,
        reference: ArtifactRef,
        write: Callable[[bytes], Awaitable[None]],
        *,
        max_bytes: int = MAX_ARTIFACT_BYTES,
    ) -> None:
        """Verify a pinned download into a bounded sink; partial sinks are never committed."""
        try:
            snapshot = ArtifactSnapshot.model_validate(reference.model_dump())
        except (ValidationError, UnicodeError) as exc:
            raise WorkerAPIError(
                ErrorKind.INVALID_REQUEST, "invalid supplied artifact reference"
            ) from exc
        if (
            type(max_bytes) is not int
            or not 0 <= max_bytes <= MAX_ARTIFACT_BYTES
            or snapshot.size > max_bytes
        ):
            raise WorkerAPIError(
                ErrorKind.INVALID_REQUEST, "artifact exceeds control transfer limit"
            )
        try:
            async with self._http().get(
                f"{self.base_url}/v1/artifacts/{snapshot.artifact_id}/content",
                params={"project_id": snapshot.project_id},
                headers={**self._headers, **PROTOCOL},
                timeout=aiohttp.ClientTimeout(total=self.transfer_timeout),
                allow_redirects=False,
                auto_decompress=False,
            ) as response:
                await check_protocol(response)
                if response.status >= 400:
                    raise _error(await _bounded_body(response.content, 8192), response.status)
                if response.status != 200:
                    raise WorkerAPIError(ErrorKind.INTERNAL, "unexpected artifact content status")
                if response.headers.get("X-Content-SHA256") != snapshot.sha256:
                    raise WorkerAPIError(ErrorKind.INTERNAL, "artifact content hash header differs")
                if response.content_length is not None and response.content_length != snapshot.size:
                    raise WorkerAPIError(ErrorKind.INTERNAL, "artifact content size header differs")
                if response.headers.get("Content-Encoding", "identity") != "identity":
                    raise WorkerAPIError(
                        ErrorKind.INTERNAL, "encoded artifact transfer is unsupported"
                    )
                size, digest = 0, hashlib.sha256()
                async for chunk in response.content.iter_chunked(512 * 1024):
                    size += len(chunk)
                    if size > snapshot.size:
                        raise WorkerAPIError(ErrorKind.INTERNAL, "artifact exceeds pinned size")
                    digest.update(chunk)
                    await write(chunk)
                if size != snapshot.size or digest.hexdigest() != snapshot.sha256:
                    raise WorkerAPIError(
                        ErrorKind.INTERNAL, "artifact content fails exact size/hash verification"
                    )
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise WorkerAPIError(
                ErrorKind.UNAVAILABLE, "artifact content transport failed"
            ) from exc

    async def artifact_content(self, artifact_id: str, *, project_id: str | None = None) -> bytes:
        try:
            async with self._http().get(
                f"{self.base_url}/v1/artifacts/{artifact_id}/content",
                params=_project(project_id),
                headers={**self._headers, **PROTOCOL},
                timeout=aiohttp.ClientTimeout(sock_connect=10, sock_read=CALL_TIMEOUT),
            ) as response:
                await check_protocol(response)
                if response.status >= 400:
                    raise _error(await response.read(), response.status)
                return await response.read()
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise WorkerAPIError(ErrorKind.UNAVAILABLE, f"cannot reach the worker: {exc}") from exc


async def _bounded_body(content: aiohttp.StreamReader, limit: int) -> bytes:
    """A response body of up to ``limit`` bytes; a longer one is an error."""
    body = bytearray()
    async for chunk in content.iter_chunked(64 * 1024):
        body += chunk
        if len(body) > limit:
            raise WorkerAPIError(
                ErrorKind.INTERNAL, f"a response from the worker is over {limit} bytes"
            )
    return bytes(body)


async def _lines(content: aiohttp.StreamReader, limit: int) -> AsyncIterator[bytes]:
    """A response body's lines, each up to ``limit`` bytes; a longer one is an error.

    aiohttp's own line reader stops at a few hundred KiB, and a result event, which
    carries the output, can be as long as MAX_EVENT_BYTES.
    """
    buffer = bytearray()
    async for chunk in content.iter_any():
        start = len(buffer)  # the buffer before this chunk holds no newline
        buffer += chunk
        begin = 0
        while (end := buffer.find(b"\n", start)) != -1:
            yield bytes(buffer[begin:end])
            begin = start = end + 1
        del buffer[:begin]
        if len(buffer) > limit:
            raise WorkerAPIError(
                ErrorKind.INTERNAL, f"an event from the worker is over {limit} bytes"
            )
    if buffer:
        yield bytes(buffer)


async def check_protocol(response: aiohttp.ClientResponse) -> None:
    """Refuse a response from a worker of another protocol version (docs/COMPATIBILITY.md).

    Releases are lockstep, so there is nothing to negotiate: the orchestrator, the
    workspace and the worker are upgraded together. An error without the header did not
    come from the worker's application (a proxy or TLS terminator in front of it, or the
    HTTP parser), so it is reported as that error, not as a version mismatch.
    """
    spoken = response.headers.get(PROTOCOL_HEADER)
    if spoken == str(PROTOCOL_VERSION):
        return
    if spoken is None and response.status >= 400:
        text = (await response.content.read(200)).decode("utf-8", "replace")
        kind = ErrorKind.UNAVAILABLE if response.status in (502, 503, 504) else ErrorKind.INTERNAL
        raise WorkerAPIError(kind, f"worker returned {response.status}: {text}", response.status)
    found = "no protocol version" if spoken is None else f"protocol {spoken[:16]!r}"
    raise WorkerProtocolError(
        ErrorKind.UNSUPPORTED,
        f"version mismatch: the worker reports {found}, this client speaks protocol "
        f"{PROTOCOL_VERSION}; upgrade the orchestrator, workspace and worker together",
        response.status,
    )


def _session(context: ExecutionContext) -> dict[str, str]:
    return {
        "project_id": context.project_id,
        "session_id": context.session_id,
        "environment_id": context.environment_id,
    }


def _project(project_id: str | None) -> dict[str, str]:
    return {"project_id": project_id} if project_id is not None else {}


def _error(payload: bytes, status: int) -> WorkerAPIError:
    try:
        error = WorkerErrorResponse.model_validate_json(payload).error
    except ValidationError:
        text = payload[:200].decode("utf-8", "replace")
        return WorkerAPIError(ErrorKind.INTERNAL, f"worker returned {status}: {text}", status)
    return WorkerAPIError(error.kind, error.message, status)


def dump(value: Any) -> str:
    """Compact JSON, for tool results the model reads."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


async def _selected_owned[T](work: asyncio.Task[T], *, cancel_on_interrupt: bool) -> T:
    """Retain the real HTTP/body owner through repeated caller cancellation."""
    first: asyncio.CancelledError | None = None
    while not work.done():
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError as error:
            if first is None:
                first = error
                if cancel_on_interrupt:
                    work.cancel()
        except BaseException:
            if first is None:
                raise
            break  # retrieve below without masking the original caller cancellation
    if first is not None:
        with contextlib.suppress(BaseException):
            work.result()
        raise first
    return work.result()


@dataclass(frozen=True, slots=True)
class ClassificationExport:
    """An accepted classification revision as exported: its file's bytes, as stored."""

    server: str
    revision: str
    yaml: bytes
    accepted_at: datetime | None


def _server(name: str) -> str:
    """An MCP server's name for a route's path; ValueError for anything else."""
    if not _SERVER_RE.fullmatch(name):
        raise ValueError(f"{name!r} is not an MCP server name")
    return name


def _draft(name: str) -> str:
    """A classification draft's name (hex SHA-256) for a route's path."""
    if not _HEX_RE.fullmatch(name):
        raise ValueError(f"{name!r} is not a classification draft")
    return name
