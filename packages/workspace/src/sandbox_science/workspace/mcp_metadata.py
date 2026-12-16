# SPDX-License-Identifier: MIT
"""The control service's MCP routes, which the workspace asks with a token of its own: the
user's "Check availability" of a service (D98) and, on connector sandboxes, the status of
each project's connector and services (docs/specs/connector-sandboxes.md, CS-20).

No trusted service can reach an MCP server: the client, OpenShell's proxy and the
provider's placeholders are in each project's connector sandbox, or on the direct path in
the agent runtime's sandbox. So the workspace asks the control service, which holds their
connections (``POST /mcp-check``, naming the project whose page asked); control asks that
project's connector, or on the direct path the runtime, to list the one server, as a
scheduled canary does (``list_mcp_tools``: ``tools/list`` only, never a tool call), and
answers the outcome, never the tools. The result is kept in this process's memory only,
by project and server, beside the scheduled canaries' rows, which the control store keeps.
Neither the token nor anything the control service says but the status enters a browser
response. A project's server is checked at most once in ``CHECK_INTERVAL`` seconds: a
check asked sooner answers the kept outcome, so that clicking cannot spend a connector's
listings (the worker counts a check's listing against the canaries' report budget, not the
runs'). Each project's checks run one at a time, as control runs them.

``GET /mcp-status`` names, for each connector project, the servers the deployment names
for it, each ``served``, ``not_in_policy`` or ``connector_unavailable``, one left out with
its reason and what approves it (docs/specs/managed-connectors-and-skills.md, MC-15,
MC-16), and the project's connection; and the operator's bound on connector projects. The
views share one read of it for ``STATUS_INTERVAL`` seconds, each shown
with the time it was read; a read that fails says why, and nothing older stands in for it.
Each project's entry is read apart, so that one the workspace cannot read leaves the
others' readable, and of a project's superseded connections at most ``MAX_DRAINING`` are
listed, the rest counted.

The MCP proxy, through which this check listed until it retired (2026-10-26), also served
each server's tools and policy summary (``/metadata/{server}``); the view now reads the
latest listing reported, from the worker (``mcp_services``).
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, cast
from urllib.parse import urlsplit

import aiohttp
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    model_validator,
)

from sandbox_science.contracts import Contract, Identifier
from sandbox_science.contracts.managed_connectors import LISTED
from sandbox_science.orchestrator.confinement.canaries import MARGIN
from sandbox_science.orchestrator.mcp_canaries import LIST_SECONDS
from sandbox_science.orchestrator.transport_tls import client_tls

CONNECTION_SECONDS: Final = 5.0
"""The margin the workspace allows beyond control's own bounds, for the connection."""
CHECK_SECONDS: Final = 2 * LIST_SECONDS + MARGIN + CONNECTION_SECONDS
"""The bound on one check, longer than control's longest, so that the workspace never
gives up before control answers: on connector sandboxes control waits up to
``LIST_SECONDS`` for a slot of the project's connector, then the listing's
``LIST_SECONDS`` and its ``MARGIN`` (on the direct path the listing alone)."""
CHECK_INTERVAL: Final = 30.0
"""Seconds before a server may be checked again; a check asked sooner answers the last."""
STATUS_SECONDS: Final = 5.0
"""The bound on one read of control's status, connection included."""
STATUS_INTERVAL: Final = 2.0
"""Seconds a read of control's status answers the views for, so that polling pages share
one."""
MAX_CHECK_BYTES: Final = 64 * 1024
"""A check's answer: one outcome."""
MAX_STATUS_BYTES: Final = 1024 * 1024
"""Control's status: 32 connector projects of 64 servers each fit well within."""
MAX_PROJECTS: Final = 128
"""Projects a status may name: control's own bound on the projects it serves."""
MAX_SERVERS: Final = 64
"""Servers a status may name for one project: control's bound on a connector's."""
MAX_DRAINING: Final = 64
"""Superseded connections of one project a status lists; any more are counted."""
MAX_COMMAND: Final = 4096
"""An approval's command as control's status gives it, in characters at most."""
_TOKEN: Final = re.compile(r"[\x21-\x7e]{32,256}")


def _loopback(host: str) -> bool:
    """Whether ``host`` is this computer: ``localhost`` or a loopback address (127.0.0.0/8,
    ``::1``), any of which a host's control may listen on."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class AvailabilityCheck(Contract):
    checked_at: datetime
    status: Literal["listed", "unavailable", "denied", "timeout"]
    tool_count: int | None = Field(default=None, ge=0)
    """The tools the client shows of the listing, those the native rules admit."""


class _Answer(BaseModel):
    """Control's word, of which only the fields named are read."""

    model_config = ConfigDict(extra="ignore", frozen=True)


class _Checked(_Answer):
    """The control service's answer to a check (``ToolsListed``)."""

    status: Literal["listed", "unavailable", "denied", "timeout"]
    tool_count: int | None = Field(default=None, ge=0)


class DrainingConnection(_Answer):
    """A superseded connection of a project's connector, still in use."""

    since: AwareDatetime
    requests: int = Field(ge=0)
    """Its relays' requests in flight."""


class ConnectorConnection(_Answer):
    """A project's connector as control sees it: whether one is connected and current,
    since when, or since when none has been, and the superseded ones that still drain."""

    connected: bool
    since: AwareDatetime | None = None
    draining: tuple[DrainingConnection, ...] = Field(default=(), max_length=MAX_DRAINING)
    """The first ``MAX_DRAINING`` of them, as control lists them."""
    more_draining: int = Field(default=0, ge=0)
    """How many more control named: counted, not listed."""

    @model_validator(mode="before")
    @classmethod
    def _bounded(cls, value: object) -> object:
        """Past ``MAX_DRAINING`` superseded connections, the rest are counted, so that a
        project with many still has its page."""
        if not isinstance(value, dict):
            return value
        found = cast(dict[str, object], value)
        draining = found.get("draining")
        if not isinstance(draining, list) or len(cast(list[object], draining)) <= MAX_DRAINING:
            return found
        listed = cast(list[object], draining)
        return {
            **found,
            "draining": listed[:MAX_DRAINING],
            "more_draining": len(listed) - MAX_DRAINING,
        }


class Approval(_Answer):
    """What approves a server an owner left out, as control's status says it
    (docs/specs/managed-connectors-and-skills.md, MC-16): the policy entry it needs, the
    policy revision in force it was compared with and the operator's command; or, for the
    pool ceiling, the anchor slots and a provider, the change to make. The operator copies
    it; nothing here runs it."""

    entry: dict[str, JsonValue] | None = None
    compared: str | None = Field(default=None, max_length=256)
    command: str | None = Field(default=None, max_length=MAX_COMMAND)


class ServerState(_Answer):
    """A server the deployment names for a project, as control finds it: ``served`` by its
    connector, ``not_in_policy`` when the project's revision in force, the floor or the
    ceiling leaves it out, or ``connector_unavailable`` since ``since``. One left out says
    why (``reason``, MC-15) and, where the operator approves it, how (``approval``).
    ``listed``: left out awaiting its classification, which its connector holds for
    listings only, so that it is checked and has canaries, while no run is offered it
    (MC-31)."""

    state: Literal["served", "not_in_policy", "connector_unavailable"]
    since: AwareDatetime | None = None
    reason: str | None = Field(default=None, max_length=64)
    approval: Approval | None = None

    @property
    def listed(self) -> bool:
        return self.state == "not_in_policy" and self.reason == LISTED


class ProjectStatus(_Answer):
    """A connector project's connector and the servers the deployment names for it."""

    connector: ConnectorConnection
    servers: dict[Identifier, ServerState] = Field(max_length=MAX_SERVERS)


class _Projects(_Answer):
    """``GET /mcp-status`` as first read: each project's entry, read apart afterwards, and
    the operator's bound on connector projects."""

    projects: dict[Identifier, JsonValue] = Field(max_length=MAX_PROJECTS)
    max: int | None = Field(default=None, ge=0, le=MAX_PROJECTS)


@dataclass(frozen=True)
class ConnectorsStatus:
    """``GET /mcp-status``: each connector project's connector and servers, the projects
    whose entries the workspace could not read, and the operator's bound on connector
    projects (``max``, the anchor slots, MC-28), which the page shows as "3 of 8"."""

    projects: Mapping[str, ProjectStatus]
    unreadable: frozenset[str] = frozenset()
    max: int | None = None


@dataclass(frozen=True)
class StatusRead:
    """Control's status as the workspace read it at ``at``, or why it could not, in the
    workspace's own words (``unavailable``)."""

    at: datetime
    status: ConnectorsStatus | None = None
    unavailable: str | None = None


async def _body(response: aiohttp.ClientResponse, limit: int) -> bytes | None:
    """The answer's body, read to its end, or None past ``limit`` bytes: one read returns
    only what has arrived."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.content.iter_chunked(64 * 1024):
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


class AvailabilityClient:
    """The control service's check and status routes, with the workspace's own token. One
    check at a time for each project, and of each project's server one in ``interval``
    seconds; a failure to reach the control service is ``unavailable``. ``ca_file`` is the
    private CA that signed an https control service's certificate (the Kubernetes
    bundle's)."""

    def __init__(
        self,
        url: str,
        token: str,
        *,
        interval: float = CHECK_INTERVAL,
        status_interval: float = STATUS_INTERVAL,
        check_seconds: float = CHECK_SECONDS,
        status_seconds: float = STATUS_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        ca_file: Path | None = None,
    ) -> None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("the control service's address is an http or https URL")
        if parts.scheme == "http" and not _loopback(parts.hostname):
            raise ValueError("the control service is reached over https, or http on loopback")
        if parts.username is not None or parts.query or parts.fragment:
            raise ValueError("the control service's address has no credentials or query")
        if not _TOKEN.fullmatch(token):
            raise ValueError("the check token is one line of 32 to 256 visible characters")
        if ca_file is not None and parts.scheme != "https":
            raise ValueError("a CA file is for a control service reached over https")
        self._tls = client_tls(ca_file) if ca_file is not None else None
        self.url, self._token = url.rstrip("/"), token
        self.checks: dict[tuple[str, str], AvailabilityCheck] = {}
        """Each project's servers' last check, by project and server."""
        self._interval, self._status_interval, self._clock = interval, status_interval, clock
        self._check_seconds, self._status_seconds = check_seconds, status_seconds
        self._asked: dict[tuple[str, str], float] = {}
        self._checking: dict[str, asyncio.Lock] = {}
        self._reading = asyncio.Lock()
        self._status: tuple[float, StatusRead] | None = None

    async def check(self, project: str, server: str) -> AvailabilityCheck:
        """List ``project``'s ``server`` once through that project's client; the outcome,
        also kept. Within the interval of the last check of it, that check's outcome."""
        key = (project, server)
        async with self._checking.setdefault(project, asyncio.Lock()):
            last, kept = self._asked.get(key), self.checks.get(key)
            if last is not None and kept is not None and self._clock() - last < self._interval:
                return kept
            answer = await self._ask(project, server)
            self._asked[key] = self._clock()
            checked = AvailabilityCheck(checked_at=datetime.now(UTC), **answer.model_dump())
            self.checks[key] = checked
            return checked

    async def status(self) -> StatusRead:
        """Control's status of each project's connector and services: read anew at most
        once in the status interval, a read within it answering the last."""
        async with self._reading:
            last = self._status
            if last is not None and self._clock() - last[0] < self._status_interval:
                return last[1]
            read = await self._read_status()
            self._status = (self._clock(), read)
            return read

    def _session(self, seconds: float) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=seconds),
            trust_env=False,
            connector=aiohttp.TCPConnector(ssl=self._tls) if self._tls else None,
        )

    async def _ask(self, project: str, server: str) -> _Checked:
        try:
            async with (
                self._session(self._check_seconds) as http,
                http.post(
                    self.url + "/mcp-check",
                    json={"server": server, "project": project},
                    headers={"Authorization": "Bearer " + self._token},
                    allow_redirects=False,
                ) as response,
            ):
                if response.status != 200:
                    return _Checked(status="unavailable")
                raw = await _body(response, MAX_CHECK_BYTES)
                if raw is None:
                    return _Checked(status="unavailable")
                return _Checked.model_validate_json(raw)
        except (aiohttp.ClientError, TimeoutError, ValidationError, ValueError):
            return _Checked(status="unavailable")

    async def _read_status(self) -> StatusRead:
        at = datetime.now(UTC)
        try:
            async with (
                self._session(self._status_seconds) as http,
                http.get(
                    self.url + "/mcp-status",
                    headers={"Authorization": "Bearer " + self._token},
                    allow_redirects=False,
                ) as response,
            ):
                if response.status != 200:
                    return StatusRead(
                        at, unavailable=f"control refused it (HTTP {response.status})"
                    )
                raw = await _body(response, MAX_STATUS_BYTES)
        except (aiohttp.ClientError, TimeoutError):
            return StatusRead(at, unavailable="control cannot be reached")
        if raw is None:
            return StatusRead(at, unavailable="control's answer exceeds its bound")
        try:
            listed = _Projects.model_validate_json(raw)
        except ValidationError:
            return StatusRead(
                at, unavailable="control's answer is not a status the workspace reads"
            )
        # Each project's entry apart: one the workspace cannot read is that project's alone.
        projects: dict[str, ProjectStatus] = {}
        unreadable: set[str] = set()
        for project, entry in listed.projects.items():
            try:
                projects[project] = ProjectStatus.model_validate(entry)
            except ValidationError:
                unreadable.add(project)
        return StatusRead(at, ConnectorsStatus(projects, frozenset(unreadable), listed.max))
