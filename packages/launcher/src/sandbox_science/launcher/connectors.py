# SPDX-License-Identifier: MIT
"""The host launcher's connector sandboxes, one for each project that gets connectors
(docs/specs/connector-sandboxes.md, CS-1 to CS-8, CS-25, CS-28 to CS-31).

With ``[mcp_direct]``, ``up`` gives each connector project a connector sandbox of its own,
once control runs and before the agent runtime's sandbox, which has no MCP egress
(orchestrator.py). Which of the config's projects are connector projects, and which
servers each gets with their URLs, headers and providers, are the managed records'
(docs/specs/managed-connectors-and-skills.md, MC-25), which the owner reads from control
(``GET /managed/connectors``, with its fence token) at each poll: a change of a project's
servers replaces its connector as a new revision does, a project made a connector project
gets one within a poll, and one no longer a connector project is fenced and its connector
retired. A read that fails changes nothing. At most ``[mcp_direct] max_connectors``
projects hold a connector; another waits, its servers ``awaiting_slot``, until one goes.

- its fence: the project's policy revision in force with its file and its servers'
  classification revisions in force, read through the worker
  (``GET /v1/runtime-classifications``, CS-28), compiled into control's connector listener
  and nothing else (``compile_connector``) beside the project's MCP egress
  (``compile_connector_egress``), which leaves out each server the project cannot have
  (CS-22). A project left with no server gets no sandbox, and control is told so: its
  registration names no token and no server, and its runs say ``policy``;
- its sandbox, ``ss-conn-<10 hex>``, recorded under ``connectors/<project>/records/``
  before it is created (``runtime_owner``), labelled for the project, with the providers
  its endpoints bind; once Ready, bound through the worker to the revision its fence was
  compiled from (``ConnectorBinding``), which the worker refuses once another is in force;
- its token: every attach registers a new one first in ``connectors/<project>/
  registration.json``, by its SHA-256, which control reads at each connection and relay
  (CS-10), so that a process that outlived its exec is fenced; then its settings
  (``connector.json``) and its
  token go into the sandbox, and its process runs as an exec session the launcher holds
  (``connector-<project>``), which ends when its control connection does (CS-35).

While ``up`` runs, the owner reads each project's fence inputs every ``FENCE_POLL``
seconds, and a read that fails changes nothing; the poll tries each new set of inputs once,
and a connector that never started, or whose successor could not be made, is made again by
its recovery. A connector is current only while everything it was made from that can change
while ``up`` runs is what is wanted (``MadeFrom``): its fence inputs, and the pool ceiling
and the targets its fence applies; the image, the servers, their settings, the providers
and control's listener are the configuration's, which each ``up`` makes its connectors
from anew. Any change fences the old connector first, before anything that can fail, the
read of what changed aside: its registration goes, so control sends it nothing more and
the project's runs wait for its connector, as for one that is down (CS-34), control is
told at once (``fence_control``), and it is retired at once, deleted once its process
ends, which control's close of its connection makes it do once its relays in flight end,
and at most ``DRAIN`` seconds later (CS-10, CS-29, CS-30). Only then is the new
fence compiled: a revision that does not compile gives the project no connector, its calls
``connector_unavailable``, one that leaves every server out has control told so, and any
other gets a new connector, its next token registered before its sandbox is made, bound and
run once Ready. A connector whose process ends is attached again, while its sandbox is Ready
and it is current, and replaced otherwise, within ``InfrastructureRecovery``'s ten-attempt
bound, whatever ``recover_infrastructure`` says, since it holds no state (CS-31): a worker
or a gateway that does not answer, and a project with no policy revision in force yet, use
no attempt, each said once and written for ``status`` (``WAITING``), and a
new set of inputs begins the bound anew, as each ``up`` does. The stop of ``up``, and
``down`` after a launcher that was
killed, delete each by its identity and unbind it; ``up`` first deletes what an earlier
launcher left, of every project, named still or not.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import http.client
import json
import math
import secrets
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.classifications import RuntimeClassifications
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.contracts.managed_connectors import ManagedConnectors
from sandbox_science.policy import parse_policy
from sandbox_science.policy.errors import PolicyLoadError
from sandbox_science.policy.openshell import (
    ConnectorTarget,
    OpenShellPolicy,
    SandboxFilesystem,
    compile_connector,
)

from . import direct_mcp, mcp, orchestrator, parts, runtime_owner, sandboxes
from .config import LauncherConfig, LauncherError, McpDirectServer, error_text
from .infrastructure import InfrastructureRecovery, RecoveryState
from .runtime_binding import BindingApi, ConnectorBinding, WorkerBinding
from .state import Layout, private_dir, write_private
from .supervise import Part, Running, StopRequested, Supervisor

FENCE_POLL: Final = 30.0
"""Seconds between reads of each project's fence inputs (CS-28)."""
LOOK_AGAIN: Final = 5.0
"""Seconds between a recovery's looks while the worker or the gateway does not answer."""
DRAIN: Final = 1800.0 + 60.0
"""How long a replaced connector may keep its relays in flight before it is stopped: the
host's bound on one relayed request (``RELAY_SECONDS``), and a margin."""
PART: Final = "connector-"
"""A connector's exec session's part name, before its project."""
TOKEN: Final = "connector.token"  # noqa: S105 - the token file's name, not a token
SETTINGS: Final = "connector.json"
NO_CONNECTOR: Final = "no-connector.json"
"""Why a project's inputs give it no connector, for ``status``: its revision does not
compile, or leaves every server out."""
WAITING: Final = "waiting.json"
"""What a project's connector waits for while its recovery spends no attempt, for
``status``, which reads it from another process: kept apart from the recovery's journal,
whose shape the runtime's recovery shares."""
NO_REVISION: Final = "the worker names no policy revision in force for it"
"""What a project's connector waits for while its policy has no revision in force yet
(CS-27): it is made once one is, and its recovery spends no attempt meanwhile."""

Reader = Callable[[str, Sequence[str]], Awaitable[RuntimeClassifications]]
"""Reads a project's fence inputs for the servers named (``WorkerApi.runtime_classifications``)."""
Records = Callable[[], Awaitable[ManagedConnectors]]
"""Reads the managed connectors from control (``read_managed``)."""
NO_PROJECT: Final = "the managed records make it no connector project"
NO_SERVER: Final = "the managed records give its connector no server"
"""Why a connector project has no connector when the records assign it none it may be
given: its last assignment removed, or each server held back (awaiting its credential)."""


def unnamed(managed: ManagedConnectors, project: str) -> str:
    """Why the records give ``project`` no connector: no connector project, or no server."""
    return NO_SERVER if project in managed.projects else NO_PROJECT


def older(managed: ManagedConnectors | None, found: ManagedConnectors) -> str | None:
    """Why ``found`` is not to be followed after ``managed``, the last answer followed: an
    answer at an earlier revision, such as control's before its first read of the records,
    is no newer word of theirs, and changes nothing. None for one to follow."""
    if managed is None or found.revision >= managed.revision:
        return None
    return (
        f"control answered the managed connectors at revision {found.revision}, before "
        f"{managed.revision}, which the owner follows"
    )


MAX_MANAGED_BYTES: Final = 1024 * 1024
"""Control's answer of the managed connectors: 64 servers, 32 projects, well within."""
Change = Literal["policy", "classification"]


def _reason(exc: BaseException) -> str:
    """A failure as a line says it: a launcher error's own words, else its type and text."""
    return error_text(exc) if isinstance(exc, LauncherError) else f"{type(exc).__name__}: {exc}"


def _say(text: str) -> None:
    print(text, flush=True)


def root(layout: Layout) -> Path:
    """Where the connectors' records, registrations and settings are."""
    return layout.root / "connectors"


@dataclass(frozen=True)
class Fence:
    """What a project's connector fence was compiled from (CS-28): its policy revision in
    force, and each server's classification revision in force (none: the checked-in file),
    of those the worker could read."""

    policy: str
    classifications: Mapping[str, str | None]

    def change(self, now: Fence) -> Change | None:
        """How ``now`` differs, for what the owner says: a policy or a classification
        revision, either of which fences first (CS-29). A server the worker could not read
        now changes nothing; one it could not read at the last compile, whose fence fell
        back on the checked-in file, and whose revision it reads now, is a classification
        change."""
        if now.policy != self.policy:
            return "policy"
        moved = any(
            (self.classifications[server] != revision)
            if server in self.classifications
            else revision is not None
            for server, revision in now.classifications.items()
        )
        return "classification" if moved else None


def inputs(answer: RuntimeClassifications) -> Fence | None:
    """The fence inputs an answer of the worker's names, or None while it names no policy
    revision in force."""
    if answer.policy.revision is None:
        return None
    return Fence(
        answer.policy.revision,
        {entry.server: entry.revision for entry in answer.servers if entry.error_kind is None},
    )


@dataclass(frozen=True)
class MadeFrom:
    """What a project's connector is made from that can change while ``up`` runs: its fence
    inputs, the digests of the pool ceiling and the targets its fence applies, and the
    digest of its servers as the managed records give them (MC-25)."""

    fence: Fence
    ceiling: str
    targets: str
    servers: str = ""

    def change(self, now: MadeFrom) -> str | None:
        """What differs in ``now``, as a line says it, or None (``Fence.change``)."""
        if now.ceiling != self.ceiling:
            return "pool ceiling"
        if now.targets != self.targets:
            return "targets"
        if now.servers != self.servers:
            return "servers in the managed records"
        changed = self.fence.change(now.fence)
        return None if changed is None else f"{changed} revision in force"


def made_from(
    config: LauncherConfig, fence: Fence, managed: ManagedConnectors, project: str
) -> MadeFrom:
    """What ``config`` and the records want a project's connector made from now, with
    ``fence``. Raises LauncherError when the ceiling or the targets cannot be read."""
    environments = config.openshell.environments
    digests: list[str] = []
    for path in (environments.ceiling, environments.targets):
        try:
            digests.append(hashlib.sha256(Path(path).read_bytes()).hexdigest())
        except OSError as exc:
            raise LauncherError(
                f"the connectors' {Path(path).name} cannot be read: {exc}"
            ) from None
    ceiling, targets = digests
    return MadeFrom(fence, ceiling, targets, servers_digest(managed, project))


def servers_digest(managed: ManagedConnectors, project: str) -> str:
    """The digest of ``project``'s servers as the records give them, settings included."""
    named = {
        name: managed.servers[name].model_dump(mode="json") for name in managed.projects[project]
    }
    return hashlib.sha256(json.dumps(named, sort_keys=True).encode()).hexdigest()


def managed_servers(
    managed: ManagedConnectors, project: str, configured: tuple[str, ...]
) -> tuple[dict[str, McpDirectServer], dict[str, frozenset[str]]]:
    """``project``'s servers as its connector's compile takes them, and the providers its
    policy may bind each to (MC-13): the record's own, or ``ss-mcp-<name>`` or one of
    ``configured``, the operator's, which the compile then gates on ``configured``."""
    names = managed.projects.get(project, ())
    servers = {
        name: McpDirectServer(
            url=managed.servers[name].url,
            credentials=managed.servers[name].headers,
            scheme=managed.servers[name].scheme,
        )
        for name in names
    }
    return servers, {name: managed.servers[name].providers(name, configured) for name in names}


def granted(managed: ManagedConnectors, project: str) -> dict[str, tuple[str, ...]]:
    """The scopes each managed ``oauth`` server given ``project`` holds of its connection,
    which the project's policy must approve when it names the server's (MC-58): none named
    is a connection whose scopes are not known."""
    found: dict[str, tuple[str, ...]] = {}
    for name in managed.projects.get(project, ()):
        held = managed.servers[name].scopes
        if held is not None:
            found[name] = held
    return found


def attachable(
    managed: ManagedConnectors | None, project: str, configured: Sequence[str]
) -> tuple[str, ...]:
    """The providers an owner attaches to ``project``'s connector (MC-13, MC-20): the
    operator's, ``configured``, and the registrar's ``ss-mcp-<name>`` of each server the
    records give the project that adopts no provider, its own and no other server's."""
    names = managed.projects.get(project, ()) if managed is not None else ()
    made = (f"ss-mcp-{name}" for name in names if managed and not managed.servers[name].provider)
    return tuple(dict.fromkeys((*configured, *made)))


@dataclass(frozen=True)
class Compiled:
    """A project's connector fence: its inputs, its MCP egress and its whole policy."""

    fence: Fence
    egress: direct_mcp.DirectEgress
    policy: OpenShellPolicy


@dataclass
class Held:
    """A project's connector as the owner holds it: what it was made from, its sandbox and
    its exec session."""

    compiled: Compiled
    owned: runtime_owner.Owned
    record: Path
    made_from: MadeFrom
    running: Running | None = None


def compile_fence(
    config: LauncherConfig,
    project: str,
    answer: RuntimeClassifications,
    managed: ManagedConnectors,
) -> Compiled:
    """``project``'s connector fence from the fence inputs the worker answered, for the
    servers the records give it. Raises LauncherError when its policy revision cannot be
    read, or does not compile."""
    found = answer.policy
    if found.error_kind is not None or found.revision is None or found.policy is None:
        why = found.error or "the project has no policy revision"
        raise LauncherError(f"project {project}'s policy revision in force cannot be read: {why}")
    data = found.policy.encode()
    if "sha256:" + hashlib.sha256(data).hexdigest() != found.revision:
        raise LauncherError(f"the policy the worker sent for {project} is not {found.revision}")
    try:
        loaded = parse_policy(data, stored=True, source=f"{project}'s {found.revision}")
    except PolicyLoadError as exc:
        raise LauncherError(f"project {project}'s policy revision does not load: {exc}") from None
    runtime = orchestrator.configured(config)
    environments = config.openshell.environments
    configured = config.mcp_direct.providers if config.mcp_direct is not None else ()
    servers, providers = managed_servers(managed, project, configured)
    egress = direct_mcp.compile_connector_egress(
        policy=loaded,
        ceiling=environments.ceiling,
        targets=environments.targets,
        project=project,
        servers=servers,
        python=runtime.python,
        classifications=direct_mcp.worker_classifications(answer),
        providers=providers,
        attachable=attachable(managed, project, configured),
        granted=granted(managed, project),
    )
    platform = compile_connector(
        ConnectorTarget(
            control=orchestrator.endpoint(f"http://{runtime.connector_listen}"),
            binaries=(runtime.python + "*",),
            filesystem=SandboxFilesystem(
                read_only=("/opt/sandbox-science", "/usr/share/sandbox-science")
            ),
        )
    )
    fence = inputs(answer)
    assert fence is not None  # noqa: S101 - its revision was read above
    return Compiled(fence, egress, direct_mcp.merged(platform, egress.fragment))


def settings(config: LauncherConfig, project: str, egress: direct_mcp.DirectEgress) -> str:
    """A connector's ``connector.json`` (CS-7): control's connector listener as its sandbox
    reaches it, its token's file, its project and each server's URL, credential headers and
    the tool names its compiled endpoint admits."""
    listen = orchestrator.configured(config).connector_listen
    return json.dumps(
        {
            "control_url": orchestrator.reachable(f"http://{listen}") + "/connector",
            "token_file": f"{runtime_owner.CONNECTOR_REMOTE}/{TOKEN}",
            "project": project,
            "servers": egress.servers,
        }
    )


def register(
    path: Path,
    token: str | None,
    servers: Sequence[str] = (),
    left_out: Mapping[str, str] | None = None,
    policy: str | None = None,
) -> None:
    """The owner's registration of a project's connector, which control reads (CS-10): its
    token's SHA-256, never the token, and its servers, or neither for a project that gets
    no server; why it left out each other server the records assign it, and the policy
    revision it compiled against (MC-15). It replaces the last in one step
    (``write_private``), so control never reads half of one."""
    digest = hashlib.sha256(token.encode()).hexdigest() if token is not None else None
    found = {
        "token_sha256": digest,
        "servers": list(servers),
        "left_out": dict(left_out or {}),
        "policy": policy,
    }
    write_private(path, json.dumps(found) + "\n")


def read_managed(url: str, token_file: Path, *, timeout: float = 5.0) -> ManagedConnectors:
    """The managed connectors from control at ``url``, its listener on this host (``GET
    /managed/connectors``, with the launcher's fence token), bounded and checked. Raises
    LauncherError unless control answered them."""
    parsed = urlsplit(url)
    if parsed.scheme != "http" or parsed.hostname is None:
        raise LauncherError("the managed connectors are read from control's http:// listener")
    token = token_file.read_text(encoding="utf-8").strip()
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    try:
        connection.request(
            "GET", "/managed/connectors", headers={"Authorization": f"Bearer {token}"}
        )
        response = connection.getresponse()
        data = response.read(MAX_MANAGED_BYTES + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise LauncherError(f"control did not answer the managed connectors: {exc}") from None
    finally:
        connection.close()
    if response.status != 200 or len(data) > MAX_MANAGED_BYTES:
        raise LauncherError(f"control answered the managed connectors with {response.status}")
    try:
        return ManagedConnectors.model_validate_json(data)
    except ValueError:
        raise LauncherError("control's managed connectors are not ones the owner reads") from None


def unregister(path: Path) -> None:
    """The fence (CS-29): the project's registration goes, so that control takes no relay
    and no connection on the token it named, and the project's runs wait for its connector
    as for one that is down (CS-34), never told its policy leaves every server out."""
    path.unlink(missing_ok=True)


def fence_control(url: str, token_file: Path, project: str, *, timeout: float = 5.0) -> None:
    """Tell control at ``url``, its listener on this host, that the launcher fenced
    ``project`` (``POST /connectors/fence``, with the launcher's token), so that control
    reads its registration at once and supersedes each connection it no longer names,
    which closes as soon as its relays in flight end (CS-30). Raises LauncherError unless
    control took it."""
    parsed = urlsplit(url)
    if parsed.scheme != "http" or parsed.hostname is None:
        raise LauncherError("the connector fence needs control's http:// listener")
    token = token_file.read_text(encoding="utf-8").strip()
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    try:
        connection.request(
            "POST",
            "/connectors/fence",
            body=json.dumps({"project": project}),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        response.read(4096)
        if response.status != 200:
            raise LauncherError(f"control answered the fence with {response.status}")
    except (OSError, http.client.HTTPException) as exc:
        raise LauncherError(f"control did not take the fence: {exc}") from None
    finally:
        connection.close()


@dataclass
class Deleted:
    """What ``delete_recorded`` did: the sandboxes deleted, and the projects whose record of
    a sandbox could not be confirmed gone, each with why, which stay blocked alone (CS-25)."""

    names: list[str]
    blocked: dict[str, str]


async def delete_recorded(
    config: LauncherConfig, layout: Layout, api: BindingApi | None = None
) -> Deleted:
    """Delete every connector sandbox the records name, of whichever project, each by its
    identity, and unbind it: what an earlier launcher left, or this one's at its stop. A
    record whose sandbox cannot be confirmed gone stays, and blocks its project alone: the
    other projects' are deleted all the same. Every project's registration and token go,
    so control takes no connection on them until a new one is registered."""
    found = root(layout)
    if not found.is_dir():
        return Deleted([], {})
    cli = mcp.OpenShell(config)
    if api is None:
        api = sandboxes.WorkerApi(parts.worker_url(config), layout.token("launcher-worker"))
    deleted = Deleted([], {})
    for directory in sorted(path for path in found.iterdir() if path.is_dir()):
        project = directory.name
        records = directory / "records"
        for record in sorted(records.glob("*.json")) if records.is_dir() else ():
            store = runtime_owner.FileOwnership(record)
            try:
                owned = store.read()
                if owned is None:
                    continue
                gone = await runtime_owner.delete_recorded(
                    store,
                    cli,
                    timeout=config.stop_timeout,
                    binding=WorkerBinding(api, project),
                    reconcile_absent=True,
                    subject=f"project {project}'s connector",
                )
            except (LauncherError, OSError, ValueError) as exc:
                deleted.blocked.setdefault(project, error_text(exc))
                continue
            if gone:
                deleted.names.append(owned.name)
        for name in ("registration.json", TOKEN, NO_CONNECTOR, WAITING):
            with contextlib.suppress(FileNotFoundError):
                (directory / name).unlink()
    return deleted


def states(config: LauncherConfig, layout: Layout) -> dict[str, str]:
    """Each connector project's connector as the state directory shows it, for ``status``:
    blocked, and why; with no connector, its revision not compiling or leaving every server
    out; waiting, spending no attempt, for the worker or the gateway to answer or for a
    policy revision in force, and what for; recovering, while an attempt is under way or the
    last one failed, in the sandbox recorded if one is, and why; running in its recorded
    sandbox, an attempt that succeeded included, which the bound counts until it has run a
    minute; or not running."""
    shown: dict[str, str] = {}
    sandboxes_of = recorded(layout)
    for project in (project.id for project in config.projects):
        directory = root(layout) / project
        if not directory.is_dir():
            continue  # never a connector project of this up's
        journal = directory / "infrastructure-recovery.json"
        found: RecoveryState | None = None
        with contextlib.suppress(OSError, ValueError):
            found = RecoveryState.model_validate_json(journal.read_bytes())
        names = ", ".join(sandboxes_of.get(project, ()))
        none = _no_connector(directory / NO_CONNECTOR)
        if found is not None and found.blocked:
            after = f" after {found.attempts} attempts" if found.attempts else ""
            shown[project] = f"blocked{after}: {found.error or 'see the launcher log'}"
        elif none is not None:
            shown[project] = f"no connector: {none}"
        elif _registered_none(directory / "registration.json"):
            shown[project] = "no connector: its policy leaves every server out"
        elif (waiting := _waiting(directory / WAITING)) is not None and not (
            found is not None and found.pending
        ):
            spent = f"; {found.attempts} of 10 attempts spent" if found and found.attempts else ""
            shown[project] = f"waiting: {waiting}{spent}"
        elif found is not None and found.attempts and (found.pending or found.error):
            where = f" in {names}" if names else ""
            why = f": {found.error}" if found.error else ""
            shown[project] = f"recovering{where}, attempt {found.attempts}/10{why}"
        elif names:
            shown[project] = f"running in {names}"
        else:
            shown[project] = "not running"
    return shown


def _no_connector(path: Path) -> str | None:
    """Why the project's inputs give it no connector, as the owner wrote it, or None."""
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        return str(json.loads(path.read_text())["why"])[:400]
    return None


def _waiting(path: Path) -> str | None:
    """What the project's connector waits for, as the owner wrote it, or None."""
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        return str(json.loads(path.read_text())["why"])[:512]
    return None


def _registered_none(path: Path) -> bool:
    """Whether the registration says the project gets no server."""
    with contextlib.suppress(OSError, ValueError):
        found = ConnectorRegistrationFile.model_validate_json(path.read_bytes())
        return found.token_sha256 is None and not found.servers
    return False


class ConnectorRegistrationFile(BaseModel):
    """What ``status`` reads of a registration: whether it names a token and servers."""

    token_sha256: str | None = None
    servers: tuple[str, ...] = ()


def recorded(layout: Layout) -> dict[str, list[str]]:
    """The connector sandboxes the records name, by project."""
    found = root(layout)
    listed: dict[str, list[str]] = {}
    if not found.is_dir():
        return listed
    for directory in sorted(path for path in found.iterdir() if path.is_dir()):
        records = directory / "records"
        for record in sorted(records.glob("*.json")) if records.is_dir() else ():
            with contextlib.suppress(OSError, ValueError, KeyError):
                owned = runtime_owner.FileOwnership(record).read()
                if owned is not None:
                    listed.setdefault(directory.name, []).append(owned.name)
    return listed


class ConnectorOwner:
    """The connector sandboxes of one ``up``, each project's held apart."""

    def __init__(
        self,
        config: LauncherConfig,
        layout: Layout,
        supervisor: Supervisor,
        *,
        clock: Clock = SYSTEM_CLOCK,
        poll: float = FENCE_POLL,
        drain: float = DRAIN,
        read: Reader | None = None,
        api: BindingApi | None = None,
        say: Callable[[str], None] = _say,
        fence: Callable[[str], Awaitable[None]] | None = None,
        records: Records | None = None,
    ) -> None:
        self.config, self.layout, self.supervisor = config, layout, supervisor
        self.clock, self.poll, self.drain, self.say = clock, poll, drain, say
        self.cli = mcp.OpenShell(config)
        worker = sandboxes.WorkerApi(parts.worker_url(config), layout.token("launcher-worker"))
        self.api: BindingApi = api or worker
        self.read: Reader = read or worker.runtime_classifications
        control = f"http://{orchestrator.configured(config).control_listen}"
        token = layout.token(parts.FENCE_CALLER)
        self.fence: Callable[[str], Awaitable[None]] = fence or (
            lambda project: asyncio.to_thread(fence_control, control, token, project)
        )
        """Tells control of a fence at once (``fence_control``)."""
        self.read_records: Records = records or (
            lambda: asyncio.to_thread(read_managed, control, token)
        )
        self.managed: ManagedConnectors | None = None
        """The managed connectors as last read, which a read that fails leaves standing."""
        self.managed_at = -math.inf
        self.unread_records: str | None = None
        self.max = config.mcp_direct.max_connectors if config.mcp_direct is not None else 0
        self.placed: set[str] = set()
        """The projects that hold a connector's place, of at most ``max`` (MC-28)."""
        self.waiting_place: set[str] = set()
        """The connector projects that wait for a place, their servers ``awaiting_slot``."""
        self.unread: dict[str, str] = {}
        """Why the poll could not read a project's fence inputs, while it cannot: said once
        for each new reason."""
        self.projects = tuple(project.id for project in config.projects)
        """The deployment's projects, any of which the records may make a connector
        project (MC-27)."""
        self.held: dict[str, Held] = {}
        self.made: dict[str, MadeFrom] = {}
        """What each project's connector was last made from, or the inputs that last gave it
        none."""
        self.tried: dict[str, MadeFrom] = {}
        """What each project's last attempt was made from, whatever came of it."""
        self.wanted: set[str] = set()
        """The projects that should have a connector: the records' connector projects but
        those whose inputs give none."""
        self.busy: set[str] = set()
        self.blocked: dict[str, str] = {}
        """The projects whose record of a sandbox could not be confirmed gone, with why: no
        connector is made for them, by this ``up`` (CS-25)."""
        self.locks = {project: asyncio.Lock() for project in self.projects}
        self.retiring: set[asyncio.Task[None]] = set()
        self.retiring_held: dict[Path, Held] = {}
        """The replaced connectors being retired, by their records (``attaching``)."""
        self.recoveries: dict[str, InfrastructureRecovery] = {}
        """Each project's recovery while ``keep`` runs, which new inputs begin anew."""
        self.away: dict[str, str] = {}
        """Why the worker or the gateway did not answer a project's recovery, while it does
        not: no attempt is made, or counted, meanwhile."""

    def directory(self, project: str) -> Path:
        return private_dir(private_dir(root(self.layout)) / project)

    def registration(self, project: str) -> Path:
        """The file control reads for ``project`` (``control.json``'s ``connectors``)."""
        return root(self.layout) / project / "registration.json"

    def _servers(self, project: str) -> list[str]:
        managed = self.managed
        return sorted(managed.projects.get(project, ())) if managed is not None else []

    async def records(self) -> ManagedConnectors | None:
        """The managed connectors, read again at most every half ``poll``; a read that fails
        is said once and keeps the last, and None before any is read (MC-25)."""
        if self.clock.monotonic() - self.managed_at < self.poll / 2:
            return self.managed
        try:
            found = await self.read_records()
            if (later := older(self.managed, found)) is not None:
                raise LauncherError(later)
        except StopRequested:
            raise
        except Exception as exc:  # said once; the last read stands
            why = _reason(exc)
            if why != self.unread_records:
                self.say(f"the managed connectors were not read: {why}; the last read stands")
            self.unread_records = why
            return self.managed
        if self.unread_records is not None:
            self.say("the managed connectors are read again")
        self.managed, self.managed_at, self.unread_records = found, self.clock.monotonic(), None
        return found

    async def start(self) -> None:
        """Delete what an earlier launcher left, then give each project its connector at
        once, the projects together. A connector that does not start is said, and its
        recovery tries again (``keep``); it never stops ``up``. A project whose earlier
        record cannot be confirmed gone is blocked alone, said, and shown by ``status``."""
        deleted = await delete_recorded(self.config, self.layout, self.api)
        for name in deleted.names:
            self.say(f"deleted the connector sandbox {name} an earlier launcher made")
        for project in self.projects:
            directory = root(self.layout) / project
            # Each up starts the connectors' bound anew, and says anew what they wait for.
            for name in ("infrastructure-recovery.json", WAITING, NO_CONNECTOR):
                (directory / name).unlink(missing_ok=True)
            if project in deleted.blocked:
                why = deleted.blocked[project]
                self.blocked[project] = why
                write_private(
                    self.directory(project) / "infrastructure-recovery.json",
                    RecoveryState(blocked=True, error=why[:512]).model_dump_json(),
                )
                self.say(
                    f"project {project}'s connector is blocked: {why}; sandbox-science down "
                    "deletes its sandbox once it can be confirmed"
                )
        self.supervisor.on_stop("delete the connector sandboxes", self.stop)
        managed = await self.records()
        named = [p for p in self.projects if managed is not None and managed.projects.get(p)]
        self.wanted.update(named)
        await asyncio.gather(*(self._first(p) for p in named if p not in self.blocked))

    async def _first(self, project: str) -> None:
        async with self.locks[project]:
            self.busy.add(project)
            try:
                await self._replace(project)
            except StopRequested:
                raise
            except Exception as exc:  # said, and never the end of another's start or up's
                self.say(f"project {project}'s connector did not start: {_reason(exc)}")
            finally:
                self.busy.discard(project)

    async def keep(self, stopping: asyncio.Event) -> None:
        """While ``up`` runs: each project's fence inputs every ``poll`` seconds, and its
        connector's recovery."""
        watched = [project for project in self.projects if project not in self.blocked]
        for project in watched:
            try:
                self.recoveries[project] = InfrastructureRecovery(
                    # Not made here: a project's directory is made once it is a connector
                    # project, before its recovery writes.
                    root(self.layout) / project / "infrastructure-recovery.json",
                    enabled=True,
                    alive=functools.partial(self._alive, project),
                    replace=functools.partial(self._recover, project),
                    stopping=stopping,
                    clock=self.clock,
                    subject=f"project {project}'s connector",
                    kept="the other connectors and the runtime retained",
                    say=self.say,
                )
            except (LauncherError, OSError, ValueError) as exc:  # that project's alone
                self.say(f"project {project}'s connector is not recovered: {_reason(exc)}")
        tasks = [
            *(asyncio.ensure_future(self._fenced(project, stopping)) for project in watched),
            *(
                asyncio.ensure_future(self._recovered(project, stopping))
                for project in watched
                if project in self.recoveries
            ),
        ]
        try:
            # Each task catches its own failures, each round, so that one project's never
            # ends another's watch; one that ends anyway leaves the others running.
            for ended in await asyncio.gather(*tasks, return_exceptions=True):
                if isinstance(ended, BaseException) and not isinstance(ended, StopRequested):
                    raise ended
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _fenced(self, project: str, stopping: asyncio.Event) -> None:
        """The poll (CS-28): a change of what the project's connector is made from fences
        it first, and is then made; a new set of inputs is tried once, and begins the
        recovery's bound anew."""
        while not await wait_or_sleep(self.clock, stopping, self.poll):
            async with self.locks[project]:
                if stopping.is_set():
                    return
                try:
                    await self._poll(project)
                except StopRequested:
                    raise
                except Exception as exc:  # said; the next poll reads again
                    self.say(f"project {project}'s connector poll failed: {_reason(exc)}")

    async def _poll(self, project: str) -> None:
        managed = await self.records()
        if managed is None:
            return  # a read that fails changes nothing (MC-25)
        if not managed.projects.get(project):
            # No connector project, or none of its servers given: the worker is not asked,
            # and the connector goes, as for a policy that leaves every server out.
            await self._drop(project, unnamed(managed, project))
            return
        if project in self.waiting_place and not self._place(project):
            return  # it waits for a connector's place, which none has freed
        try:
            answer = await self.read(project, self._servers(project))
        except Exception as exc:  # whatever it is: said once, and the next poll reads again
            why = _reason(exc)
            if self.unread.get(project) != why:
                self.say(f"project {project}'s fence inputs were not read: {why}")
            self.unread[project] = why
            return  # a read that fails changes nothing (CS-28)
        if self.unread.pop(project, None) is not None:
            self.say(f"project {project}'s fence inputs are read again")
        fence = inputs(answer)
        if fence is None:
            return
        now = made_from(self.config, fence, managed, project)
        if self.tried.get(project) == now and project not in self.waiting_place:
            # Tried for these inputs already, whether it never started or its successor
            # could not be made: its recovery tries again within its bound (CS-31), and the
            # poll only once for each new set of inputs.
            return
        last = self.made.get(project)
        if last is None:
            self.say(f"project {project}'s connector is made from its new inputs")
        else:
            change = last.change(now)
            if change is None:
                return
            self.say(f"project {project}'s {change} changed: its connector is replaced")
        recovery = self.recoveries.get(project)
        if recovery is not None:
            self.directory(project)
            recovery.save(RecoveryState())  # new inputs begin its bound anew
        self.busy.add(project)
        try:
            await self._replace(project, answer)
        except StopRequested:
            raise
        except Exception as exc:  # said; the poll tries again for new inputs only
            self.say(
                f"project {project}'s connector was not replaced: {_reason(exc)}; its "
                "recovery makes it again, within its bound"
            )
        finally:
            self.busy.discard(project)

    async def _recovered(self, project: str, stopping: asyncio.Event) -> None:
        recovery = self.recoveries[project]
        while not stopping.is_set():
            try:
                await recovery.wait()
                if stopping.is_set():
                    return
                async with self.locks[project]:
                    if self._alive(project):
                        continue  # mended while it waited, by a replacement for new inputs
                    looked = await self._looked(project)
                    if looked is not None:
                        recovery.replacement = functools.partial(self._recover, project, *looked)
                        await recovery.replace()
                        continue
                # The worker or the gateway does not answer: no attempt, and none counted.
                await wait_or_sleep(self.clock, stopping, LOOK_AGAIN)
            except StopRequested:
                raise
            except Exception as exc:  # its journal, say: said, and its watch goes on
                self.say(f"project {project}'s connector recovery failed: {_reason(exc)}")
                await wait_or_sleep(self.clock, stopping, self.poll)

    async def _looked(
        self, project: str
    ) -> tuple[RuntimeClassifications, dict[str, Any] | None] | None:
        """Before a recovery attempt: the project's fence inputs, and its held sandbox as the
        gateway reports it, or None while the worker or the gateway does not answer, or the
        worker names no policy revision in force for it: nothing can be decided for the
        connector then, and no attempt is spent. Each new reason is said once, and
        written for ``status`` (``WAITING``)."""
        try:
            if await self.records() is None:
                raise LauncherError("the managed connectors have not been read")
            answer = await self.read(project, self._servers(project))
            if inputs(answer) is None:
                self._waits(project, NO_REVISION)
                return None
            held = self.held.get(project)
            found = await self.cli.sandbox(held.owned.name) if held is not None else None
        except StopRequested:
            raise
        except Exception as exc:  # the worker or the gateway is away: not an attempt
            self._waits(project, f"the worker or the gateway does not answer: {_reason(exc)}")
            return None
        if self.away.pop(project, None) is not None:
            self.say(f"project {project}'s connector recovery goes on: the worker answers")
            self._journal_wait(project, None)
        return answer, found

    def _waits(self, project: str, why: str) -> None:
        """The project's connector waits, for ``why``, spending no attempt: said once for
        each new reason, and journaled, so that ``status``, in another process, says what
        it waits for rather than that it runs (``WAITING``)."""
        if self.away.get(project) != why:
            if why == NO_REVISION:
                self.say(
                    f"project {project}'s connector waits: {why}; it is made once one is in "
                    "force, and no attempt is spent meanwhile"
                )
            else:
                reason = why.removeprefix("the worker or the gateway does not answer: ")
                self.say(
                    f"project {project}'s connector is recovered once the worker and the "
                    f"gateway answer: {reason}; no attempt is spent meanwhile"
                )
        self.away[project] = why
        self._journal_wait(project, why)

    def _journal_wait(self, project: str, why: str | None) -> None:
        """What the project's connector waits for, for ``status`` (``WAITING``), or no wait;
        the recovery's journal is left as it is."""
        path = self.directory(project) / WAITING
        if why is None:
            path.unlink(missing_ok=True)
        else:
            write_private(path, json.dumps({"why": why[:512]}) + "\n")

    def _alive(self, project: str) -> bool:
        """Whether the project's connector runs (True) or has ended or is missing although it
        should run (False). One being replaced, and a project whose inputs give it none,
        count as running: neither is the recovery's to act on, and ``None`` would have the
        recovery act once it has made an attempt."""
        if project in self.busy or project not in self.wanted:
            return True
        held = self.held.get(project)
        if held is None or held.running is None:
            return False
        return held.running.process.returncode is None

    async def _recover(
        self,
        project: str,
        answer: RuntimeClassifications | None = None,
        found: dict[str, Any] | None = None,
    ) -> None:
        """Attach the connector again while its sandbox is Ready under its ID and it is
        current, so that none is ever attached again under inputs it was not made from;
        else fence it and replace it."""
        held = self.held.get(project)
        running = held.running if held is not None else None
        if running is not None and running.process.returncode is None:
            return  # it runs: nothing to recover
        fence = inputs(answer) if answer is not None else None
        managed = self.managed
        if held is not None and fence is not None and managed is not None:
            if not managed.projects.get(project):
                await self._drop(project, unnamed(managed, project))
                return
            changed = held.made_from.change(made_from(self.config, fence, managed, project))
            ready = found is not None and (found.get("id"), found.get("phase")) == (
                held.owned.id,
                "Ready",
            )
            if changed is None and ready:
                await self._attach(project, held)
                return
            if changed is not None:
                self.say(f"project {project}'s {changed} changed: its connector is replaced")
        await self._replace(project, answer)

    async def _replace(self, project: str, answer: RuntimeClassifications | None = None) -> None:
        """The project's connector fenced first, before anything that can fail, whatever
        changed, since any change may narrow what it may do and none can be told apart as
        only widening it: its registration goes, so control sends the old connector nothing
        more and the project's runs wait for its connector as for one that is down (CS-34),
        and the old one is retired at once, deleted once its relays in flight have ended
        (CS-29, CS-30). Then its fence inputs are read, unless given, and compiled: a
        revision that does not compile gives the project no connector, its calls
        ``connector_unavailable``, rather than going out under looser rules; one that leaves
        every server out has control told so (CS-22); any other gets a new connector, its
        next token registered before its sandbox is made, and bound and run once Ready. A
        project whose policy has no revision in force yet waits for one, which the poll
        makes it from, and shows as waiting, never as one whose revision does not compile."""
        await self._fence(project)
        managed = await self.records()
        if managed is None or not managed.projects.get(project):
            await self._drop(project, NO_PROJECT if managed is None else unnamed(managed, project))
            return
        if answer is None:
            answer = await self.read(project, self._servers(project))
        fence = inputs(answer)
        if fence is None:
            self.wanted.discard(project)  # the poll's, once a revision is in force
            (self.directory(project) / NO_CONNECTOR).unlink(missing_ok=True)
            self._waits(project, NO_REVISION)
            return
        if self.away.pop(project, None) is not None:
            self._journal_wait(project, None)  # the worker answers, with a revision
        now = made_from(self.config, fence, managed, project)
        self.tried[project] = now
        if not self._place(project):
            # Every place is held (MC-28): its servers wait, and its runs are told so.
            self.waiting_place.add(project)
            slots = dict.fromkeys(self._servers(project), "awaiting_slot")
            register(self.registration(project), None, (), slots, fence.policy)
            self._none(project, f"awaiting_slot: {self.max} projects hold connectors")
            return
        self.waiting_place.discard(project)
        self.placed.add(project)
        try:
            compiled = await asyncio.to_thread(compile_fence, self.config, project, answer, managed)
        except LauncherError as exc:
            self.made[project] = now
            self.placed.discard(project)  # it holds no connector, so no place of max's
            self._none(project, f"its policy revision does not compile: {error_text(exc)}")
            return
        for warning in compiled.egress.warnings():
            self.say(f"project {project}'s connector: {warning}")
        for note in compiled.egress.fence_notes():
            self.say(f"project {project}'s connector: {note}")
        if not compiled.egress.servers:
            # Its policy, the floor or the ceiling leaves every server out (CS-22).
            self.made[project] = now
            self.placed.discard(project)
            register(self.registration(project), None, (), compiled.egress.left_out, fence.policy)
            self._none(project, "its policy leaves every server out")
            return
        self.wanted.add(project)
        directory = self.directory(project)
        (directory / NO_CONNECTOR).unlink(missing_ok=True)
        policy = directory / f"policy-{secrets.token_hex(4)}.yaml"
        write_private(policy, compiled.policy.to_yaml())
        record = private_dir(directory / "records") / f"{secrets.token_hex(6)}.json"
        try:
            self._next_token(project, compiled)
            owned = await runtime_owner.create_owned(
                runtime_owner.FileOwnership(record),
                self.cli,
                image=orchestrator.configured(self.config).image,
                policy=policy,
                timeout=self.config.start_timeout,
                providers=self._providers(project, compiled.egress),
                project=project,
                prefix=runtime_owner.CONNECTOR_PREFIX,
                subject=f"project {project}'s connector",
            )
            fresh = Held(compiled, owned, record, now)
            try:
                await self._bind(project, owned, compiled)
                await self._install(project, owned, compiled)
                await self._run(project, fresh)
            except BaseException:
                await self._delete(project, fresh)  # the half-made sandbox
                raise
        finally:
            policy.unlink(missing_ok=True)
        self.held[project] = fresh
        self.made[project] = now

    async def _fence(self, project: str) -> None:
        """The fence: the project's registration and token go (``unregister``), and its
        connector, if it has one, is retired at once, taking no new relay (CS-10, CS-29),
        and control is told at once (``fence``), so that the old connection closes as soon
        as its relays in flight end (CS-30), as on Kubernetes, whether or not anything
        asks for the project's connection then: a teardown whose revision leaves every
        server out asks nothing. Control's own reads of the registration, at a connection,
        a relay, a canary, a check and a status, fence it later should control not take
        the call."""
        unregister(self.registration(project))
        self._token_file(project).unlink(missing_ok=True)
        old = self.held.pop(project, None)
        if old is None:
            return  # no connector of this up's to fence at control
        self._retire(project, old)
        try:
            await self.fence(project)
        except StopRequested:
            raise
        except Exception as exc:  # said; control fences it at its next read instead
            self.say(
                f"control was not told of project {project}'s fence at once: {_reason(exc)}; "
                "it fences the old connection when it next reads the registration"
            )

    def _none(self, project: str, why: str) -> None:
        """The project's inputs give it no connector: said, and shown by ``status``."""
        self.wanted.discard(project)
        write_private(self.directory(project) / NO_CONNECTOR, json.dumps({"why": why[:400]}) + "\n")
        self.say(f"project {project} gets no connector: {why}")

    def _place(self, project: str) -> bool:
        """Whether ``project`` holds a connector's place, or one is free (MC-28)."""
        return project in self.placed or len(self.placed) < self.max

    async def _drop(self, project: str, why: str) -> None:
        """A project the records no longer make a connector project, or give no server:
        fenced, its connector retired as a dropped project's (CS-25), its place freed, and
        said once."""
        registered = self.registration(project).exists()
        if project not in self.held and not registered and project not in self.wanted:
            return
        await self._fence(project)
        for found in (self.wanted, self.placed, self.waiting_place):
            found.discard(project)
        self.tried.pop(project, None)
        self.made.pop(project, None)
        self._journal_wait(project, None)
        self._none(project, why)

    def _providers(self, project: str, egress: direct_mcp.DirectEgress) -> tuple[str, ...]:
        """The providers the connector's endpoints bind that ``[mcp_direct] providers``
        names, or the registrar made for the project's servers (CS-6, MC-20): the compile
        left out a server whose policy binds any other, so a binding of another is said,
        and is not attached."""
        configured = self.config.mcp_direct.providers if self.config.mcp_direct else ()
        named = set(attachable(self.managed, project, configured))
        for provider in egress.providers:
            if provider not in named:
                self.say(
                    f"project {project}'s policy binds the provider {provider}, which "
                    "[mcp_direct] providers does not name: it is not attached"
                )
        return tuple(provider for provider in egress.providers if provider in named)

    def attaching(self, provider: str) -> bool:
        """Whether a connector sandbox this ``up`` records may attach ``provider`` (MC-45):
        its held connector or a retiring one whose endpoints bind it, or one recorded that it
        holds no connector of, which may."""
        for project in self.projects:
            records = root(self.layout) / project / "records"
            held = self.held.get(project)
            for record in sorted(records.glob("*.json")) if records.is_dir() else ():
                made = held if held is not None and held.record == record else None
                made = made or self.retiring_held.get(record)
                if made is None or provider in made.compiled.egress.providers:
                    return True
        return False

    async def reattach(self, provider: str) -> None:
        """Each held connector whose endpoints bind ``provider`` attached again after its
        update, which closed its connections (CS-31), whichever server it is for: its new
        process takes the new value."""
        for project in self.projects:
            async with self.locks[project]:
                held = self.held.get(project)
                if held is None or provider not in held.compiled.egress.providers:
                    continue
                try:
                    await self._attach(project, held)
                except StopRequested:
                    raise
                except Exception as exc:  # said; its recovery attaches it
                    self.say(f"project {project}'s connector was not attached again after "
                             f"its provider's update: {_reason(exc)}")  # fmt: skip

    def _token_file(self, project: str) -> Path:
        return self.directory(project) / TOKEN

    def _next_token(self, project: str, compiled: Compiled) -> None:
        """A new token, registered for the project before anything uses it (CS-10), with the
        servers left out and why (MC-15): the connection that holds the last one takes no
        new relay from now on."""
        token = secrets.token_urlsafe(32)
        write_private(self._token_file(project), token + "\n")
        egress = compiled.egress
        register(
            self.registration(project),
            token,
            sorted(egress.servers),
            egress.left_out,
            compiled.fence.policy,
        )

    async def _bind(self, project: str, owned: runtime_owner.Owned, compiled: Compiled) -> None:
        if owned.id is None:
            raise LauncherError(f"project {project}'s connector sandbox {owned.name} has no ID")
        binding = ConnectorBinding(self.api, project, compiled.fence.policy, self.say)
        await binding.bind(owned.id)

    async def _install(self, project: str, owned: runtime_owner.Owned, compiled: Compiled) -> None:
        """The connector's settings and its token, registered already, into its sandbox."""
        directory = self.directory(project)
        write_private(directory / SETTINGS, settings(self.config, project, compiled.egress) + "\n")
        await runtime_owner.install(
            self.cli,
            owned.name,
            [(directory / SETTINGS, SETTINGS), (self._token_file(project), TOKEN)],
            private=(TOKEN,),
            remote=runtime_owner.CONNECTOR_REMOTE,
        )

    async def _install_token(self, project: str, owned: runtime_owner.Owned) -> None:
        await runtime_owner.install(
            self.cli,
            owned.name,
            [(self._token_file(project), TOKEN)],
            private=(TOKEN,),
            remote=runtime_owner.CONNECTOR_REMOTE,
        )

    async def _attach(self, project: str, held: Held) -> None:
        """Run a connector whose sandbox is still Ready again, with a new token registered
        first (CS-10, CS-31)."""
        if held.running is not None:
            await self.supervisor.stop_running(held.running)
            held.running = None
        self._next_token(project, held.compiled)
        await self._install_token(project, held.owned)
        await self._run(project, held)

    async def _run(self, project: str, held: Held) -> None:
        runtime = orchestrator.configured(self.config)
        held.running = await self.supervisor.start(
            Part(
                PART + project,
                runtime_owner.connector_argv(self.cli.cli, held.owned.name, runtime.python),
                self.directory(project),
                ready_line="connector ready",
                required=False,
                owned=True,
                env=mcp.tooling(self.config),
            ),
            self.config.start_timeout,
        )

    def _retire(self, project: str, old: Held) -> None:
        """Delete a replaced connector once its process ends, which control makes it do
        once its relays in flight end (CS-30), and at most ``drain`` seconds from now."""

        async def retire() -> None:
            running = old.running
            deadline = self.clock.monotonic() + self.drain
            try:
                while running is not None and running.process.returncode is None:
                    if self.clock.monotonic() >= deadline:
                        break
                    await self.clock.sleep(1)
                if running is not None:
                    await self.supervisor.stop_running(running)
                await self._delete(project, old)
            finally:
                self.retiring_held.pop(old.record, None)

        self.retiring_held[old.record] = old

        task = asyncio.ensure_future(retire())
        self.retiring.add(task)
        task.add_done_callback(self.retiring.discard)

    async def _delete(self, project: str, held: Held) -> None:
        try:
            await runtime_owner.delete_recorded(
                runtime_owner.FileOwnership(held.record),
                self.cli,
                timeout=self.config.stop_timeout,
                binding=WorkerBinding(self.api, project, self.say),
                reconcile_absent=True,
                subject=f"project {project}'s connector",
            )
        except LauncherError as exc:
            self.say(f"project {project}'s connector sandbox {held.owned.name} is kept: "
                     f"{error_text(exc)}")  # fmt: skip

    async def stop(self) -> None:
        """At the stop of ``up``: each connector's process stopped, its sandbox deleted by
        its identity and unbound, and its registration and token removed. A record that
        cannot be confirmed gone is kept, and said, without keeping another project's."""
        for task in list(self.retiring):
            task.cancel()
        await asyncio.gather(*self.retiring, return_exceptions=True)
        for held in self.held.values():
            if held.running is not None:
                await self.supervisor.stop_running(held.running)
        self.held.clear()
        deleted = await delete_recorded(self.config, self.layout, self.api)
        for name in deleted.names:
            self.say(f"deleted the connector sandbox {name}")
        for project, why in deleted.blocked.items():
            self.say(f"project {project}'s connector sandbox is kept: {why}")
