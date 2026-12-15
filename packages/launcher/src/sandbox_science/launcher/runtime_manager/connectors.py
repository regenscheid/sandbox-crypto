# SPDX-License-Identifier: MIT
"""The connector sandboxes the Kubernetes runtime manager owns, one for each connector
project of the managed records (docs/specs/connector-sandboxes.md, CS-25, CS-28 to CS-31,
CS-39; docs/specs/managed-connectors-and-skills.md, MC-25 to MC-28).

They exist only while the runtime's record does: the manager makes a project's connector
without an operator command whenever the runtime has a record and the project's connector
is missing, and never otherwise, so ``request stop --delete`` ends them and nothing makes
them again until a bootstrap. Which of the deployment's projects (``connectors.projects``)
are connector projects, and their servers with their URLs, headers and providers, the
manager reads from control at each poll (``GET /managed/connectors``); a read that fails
changes nothing. A project the records no longer make a connector project is fenced at
the next poll, its connector retired and its sandboxes deleted (``_drop``); one the
settings no longer name loses its connector sandboxes at the next start, deleted by
identity and unbound (``prune``).

- **What it is made from** (``MadeFrom``): the image, the servers the records give the
  project and their settings, the providers, the pool ceiling and the targets (the
  floor), control's connector URL, the placement, and the project's policy revision and
  classification revisions in force, read through the worker (``GET
  /v1/runtime-classifications``, the manager's ``binding_only`` client); and the anchor
  claim it mounts. A connector is current only while all of it equals what the manager
  wants now, at the poll, at the adopt after a start and in its recovery alike; any
  difference is a change of fence inputs, which fences first, and a connector is never
  attached again under inputs it was not made from.
- **The fence comes first** (CS-29): before anything that can fail, the project's current
  record goes, synced, and control unregisters the project, so that no connector it had
  takes a new relay and no later manager attaches one again; its runs are offered its
  servers and wait for its connector meanwhile, as for one that is down (CS-34). A fence
  that fails is tried again at every poll. The old connector is retired at once, which
  drains it first (CS-30). Only then is its fence compiled, control's listener and the
  project's MCP egress beside it (``compile_connector``), leaving out each server the
  project cannot have (CS-22); a revision that does not compile gives the project no
  connector, its servers ``connector_unavailable``, and one that leaves every server out
  has control register it with none, so that its runs are told so. A project blocked, or
  not yet attached again since the start, is fenced as well: unregistered once, and its
  current record fenced once what it was made from is no longer wanted.
- **Its anchor slot** (MC-28): the bundle renders ``[connectors] max`` slots of two anchor
  claims each. A connector project is given a free slot when its first connector is made,
  recorded in ``connectors/<project>/slot.json``, and keeps it until it is no connector
  project and no record of a sandbox of its is left, every one confirmed deleted; a
  project that finds every slot held waits, its servers ``awaiting_slot``, and is made
  once one frees.
- **Its sandbox**, ``ss-conn-<10 hex>``, recorded under ``connectors/<project>/records/``
  before it is created, the create shielded from cancellation so that the record names
  what the gateway made; labelled for its project and with its slot's claims' digest
  (``CLAIMS_LABEL``), with the providers its endpoints bind and one of its slot's two
  anchor claims mounted read-only under ``/sandbox`` (``settings.connector_driver_config``);
  once Ready, bound through the worker to the revision its fence was compiled from. A
  read-write-once claim a sandbox holds on one node cannot be attached on another, so the
  project's connectors mount the two in turn: each record's name says which it mounts, a
  record stays until the gateway confirms its sandbox gone, and a new sandbox mounts the
  claim no record names. A claim is free only once no sandbox can still come up on it: a
  record without an ID whose sandbox the gateway does not show is kept until the create's
  bound and OpenShell's own (``CREATE_GRACE``) have passed, and any connector sandbox the
  gateway lists with this manager's name and labels and no record is recorded and deleted
  by its ID at each adopt. With both claims named, a replacement waits, within
  ``claim_wait`` seconds, for one that can free, and status says what for.
- **Its token**: every attach asks control for the project's next token, under a request
  ID journaled in ``connectors/<project>/credentials.json`` and marked used as soon as the
  token is in hand, so that no later attach is given it again (CS-10). Its settings, the
  token and control's CA then go into ``REMOTE``, a directory of mode 700 under ``/tmp``
  in the container, uploaded again at every attach, and its process runs as an exec
  session the manager holds, which ends when its control connection does (CS-35).

A replaced connector is deleted once its process ends, at most ``DRAIN`` seconds after its
fence (CS-30); a deletion the gateway does not confirm is tried again with backoff, within
``DELETE_BOUND`` seconds, then kept, shown in status, and tried again by the next adopt,
``request replace-connector`` or ``request stop --delete``; a binding the worker could not
remove is tried at each poll. A project's connector whose process ends, that runs under an
earlier control, or whose sandbox is gone, dead or made from other inputs, is attached
again or made anew within ten attempts (CS-31): one the worker, control or the gateway
being away stops does not count, nor does the time a replacement holds the project toward
the minute of running that begins the count anew; a teardown, ``request replace-connector``
and a new set of inputs begin it anew too. Only a record whose name the gateway reports
under another ID, or without an ID, blocks its project, which ``request replace-connector
--project`` settles: answered at once, in the project's own task, which a replacement
waiting for an anchor claim gives way to.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import functools
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import tempfile
from collections.abc import AsyncGenerator, Callable, Collection, Mapping, Sequence
from concurrent.futures import Executor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal, NoReturn, TypeVar, cast

from pydantic import Field

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.classifications import RuntimeClassifications
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.contracts.logs import relayed_line
from sandbox_science.contracts.managed_connectors import ManagedConnectors
from sandbox_science.contracts.model import Contract
from sandbox_science.launcher import direct_mcp, orchestrator, runtime_owner
from sandbox_science.launcher.config import LauncherError, error_text
from sandbox_science.launcher.connectors import (
    NO_PROJECT,
    Compiled,
    Fence,
    attachable,
    granted,
    inputs,
    managed_servers,
    older,
    servers_digest,
    unnamed,
)
from sandbox_science.launcher.mcp import DEAD_PHASES
from sandbox_science.launcher.runtime_binding import BindingApi, ConnectorBinding
from sandbox_science.launcher.runtime_owner import FileOwnership, Owned, SandboxCli
from sandbox_science.launcher.sandboxes import WorkerNotFoundError, WorkerUnreachableError
from sandbox_science.launcher.state import private_dir, write_private
from sandbox_science.policy import parse_policy
from sandbox_science.policy.errors import PolicyLoadError
from sandbox_science.policy.openshell import ConnectorTarget, SandboxFilesystem, compile_connector

from .control import ConnectorIssued, ControlClient, SupersededError
from .fence import Reader
from .lines import LINE_BYTES, Lines, relay
from .records import read_bounded
from .settings import (
    ManagerConnectors,
    RuntimeManagerSettings,
    anchor_slots,
    connector_driver_config,
)

FENCE_POLL: Final = 30.0
"""Seconds between reads of each project's fence inputs (CS-28)."""
DRAIN: Final = 1800.0 + 60.0
"""How long a replaced connector may keep its relays in flight before it is stopped:
control's bound on one relayed request (``RELAY_SECONDS``), and a margin."""
CLAIM_MARGIN: Final = 60.0
"""What a replacement waits for an anchor claim beyond a predecessor's drain and its stop
and deletion."""
DELETE_DELAYS: Final = (5.0, 10.0, 20.0, 40.0, 60.0)
"""Seconds between the tries of a deletion the gateway did not confirm, the last repeated."""
DELETE_BOUND: Final = 1800.0
"""How long a deletion is tried again before its record is kept and said."""
CREATE_GRACE: Final = 420.0
"""How long after a create's own bound a sandbox of its name may still appear: OpenShell's
5-minute bootstrap grace, within which the gateway shows a sandbox it took or rolls it
back, and a margin, as the worker's ``creation_grace``."""
ATTEMPTS: Final = 10
"""A project's connector's recovery attempts before it gives up (CS-31)."""
CLAIMS_LABEL: Final = "sandbox-science.io/connector-claims"
"""The label of a connector sandbox the manager makes: its project's anchor claims' digest,
which names this deployment's connectors of that project alone (``claims_label``)."""
CLAIM_LABEL: Final = "sandbox-science.io/connector-claim"
"""The label that says which of its project's two anchor claims a connector sandbox mounts
(``a`` or ``b``), so that one the sweep finds holds that claim alone while it is deleted."""
LIST_PAGE_SIZE: Final = 100
MAX_LIST_PAGES: Final = 32
"""A sandbox listing's pages, read at most, of ``LIST_PAGE_SIZE`` each, as the worker reads
them."""
_CONNECTOR_NAME: Final = re.compile(r"^ss-conn-[0-9a-f]{10}$")
REMOTE: Final = "/tmp/connector"  # noqa: S108 - a directory in the connector's sandbox
"""Where a connector's settings, token and control's CA go in its sandbox. Without a
workspace claim ``/sandbox`` is the image's, which the sandbox's user cannot write, so they
go under ``/tmp``, which the connector's policy lets it write (OpenShell's baseline), in a
directory of mode 700; nothing in the image depends on the sandbox's user."""
_CLAIMS: Final = ("a", "b")
"""The suffixes of a record's name that say which of its project's anchor claims its
sandbox mounts (``<12 hex>-a.json``), in the order of the project's pair."""
READY_LINE: Final = "connector ready"
SETTINGS: Final = "connector.json"
TOKEN: Final = "connector.token"  # noqa: S105 - the token file's name, not a token
CA: Final = "control-ca.crt"
CURRENT: Final = "current.json"
SLOT: Final = "slot.json"
"""The anchor slot a connector project holds (MC-28)."""
CREDENTIALS: Final = "credentials.json"
RECOVERY: Final = "infrastructure-recovery.json"
UNBINDS: Final = "unbinds.json"
_CURRENT_BYTES: Final = 1024 * 1024
_Result = TypeVar("_Result")


class BlockedError(LauncherError):
    """A project's connector record is uncertain: only the operator may settle it."""


class NotNowError(LauncherError):
    """The worker, control or the gateway is away, or a teardown is under way: nothing can
    be decided for the connector now, and the attempt does not count."""


class StillComingError(LauncherError):
    """A record without an ID is kept: its create's outcome is unknown, and a sandbox may
    still come up under it (``_still_coming``). It settles by itself, blocking nothing."""


class TokenRecord(Contract):
    """The in-flight token request of a project's connector, or its unregister, journaled
    before control is asked, so that a crash replays it; used once control answered it,
    and a new one asked then, or once what it asks for changed."""

    request: str = Field(pattern=r"^[0-9a-f]{32}$")
    servers: tuple[str, ...] = Field(default=(), max_length=64)
    left_out: dict[str, str] = Field(default_factory=dict[str, str], max_length=64)
    policy: str | None = None
    started: bool = False
    registered: bool = True
    """False for the fence's request, which unregisters the project."""


class MadeFrom(Contract):
    """Everything a connector is made from but its anchor claim: what the manager wants for
    the project, or what a held connector was made from."""

    image: str = Field(min_length=1, max_length=2048)
    python: str = Field(min_length=1, max_length=4096)
    servers: tuple[str, ...] = Field(max_length=64)
    """The servers the deployment names for the project, before its policy leaves any out."""
    server_settings: str = Field(pattern=r"^[0-9a-f]{64}$")
    providers: tuple[str, ...] = Field(max_length=16)
    ceiling: str = Field(pattern=r"^[0-9a-f]{64}$")
    targets: str = Field(pattern=r"^[0-9a-f]{64}$")
    """The targets file, which holds the floor the compile applies."""
    control_url: str = Field(min_length=1, max_length=2048)
    placement: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy: str = Field(min_length=1, max_length=256)
    classifications: dict[str, str | None] = Field(max_length=64)

    def change(self, now: MadeFrom) -> str | None:
        """What differs in ``now``, as a line says it, or None: a classification the worker
        could not read now changes nothing (``Fence.change``)."""
        for name in (
            "image",
            "python",
            "servers",
            "server_settings",
            "providers",
            "ceiling",
            "targets",
            "control_url",
            "placement",
        ):
            if getattr(self, name) != getattr(now, name):
                return name.replace("_", " ")
        fence = Fence(self.policy, self.classifications)
        changed = fence.change(Fence(now.policy, now.classifications))
        return None if changed is None else f"{changed} revision in force"


class CurrentRecord(Contract):
    """The sandbox a project's connector runs in, with what it was made from, its claim and
    its settings, so that a later manager attaches it again only while all are current."""

    sandbox: str = Field(pattern=r"^ss-conn-[0-9a-f]{10}$")
    made_from: MadeFrom
    claim: str = Field(min_length=1, max_length=253)
    servers: tuple[str, ...] = Field(min_length=1, max_length=64)
    settings: str = Field(min_length=2, max_length=_CURRENT_BYTES // 2)
    left_out: dict[str, str] = Field(default_factory=dict[str, str], max_length=64)
    """The servers its compile left out, by reason, which each attach registers (MC-15)."""
    providers: tuple[str, ...] | None = Field(default=None, max_length=16)
    """The providers its sandbox attaches; None in a record of before, which may attach
    any (MC-45)."""


class SlotRecord(Contract):
    """The anchor slot a connector project holds, by its index in ``connectors.anchor``."""

    slot: int = Field(ge=0, lt=32)


class RecoveryJournal(Contract):
    """A project's connector recovery as ``request status`` shows it (the shape of
    ``infrastructure.RecoveryState``): its attempts, whether it gave up, and why."""

    attempts: int = Field(default=0, ge=0, le=ATTEMPTS)
    retry_after: float = Field(default=0, ge=0)
    pending: bool = False
    retryable: bool = False
    blocked: bool = False
    """It gave up after ``ATTEMPTS``: a teardown, ``replace-connector`` or new inputs try
    again."""
    error: str | None = Field(default=None, max_length=512)


@dataclass
class Recovery:
    """A project's connector recovery, held by the manager and journaled for status."""

    path: Path
    attempts: int = 0
    gave_up: bool = False
    error: str | None = None
    next_at: float = 0.0
    """When the next attempt may begin (monotonic)."""
    since: float | None = None
    """Since when it is seen running (monotonic): not while paused or a replacement holds it."""
    waiting: str | None = None
    """What the connector waits for, when the last look found nothing could be decided for
    it now: its project's first policy revision, say; no attempt is spent on it."""
    waits: int = 0
    """The looks in a row that found it waiting, which back the next one off."""

    def save(self, clock: Clock) -> None:
        wait = max(0.0, self.next_at - clock.monotonic())
        journal = RecoveryJournal(
            attempts=min(self.attempts, ATTEMPTS),
            retry_after=clock.now().timestamp() + wait if self.attempts else 0.0,
            blocked=self.gave_up,
            error=self.error[:512] if self.error is not None else None,
        )
        write_private(self.path, journal.model_dump_json() + "\n")

    def reset(self, clock: Clock) -> None:
        self.attempts, self.gave_up, self.error, self.next_at, self.since = 0, False, None, 0, None
        self.waiting, self.waits = None, 0
        self.save(clock)

    def observe(self, state: str, clock: Clock, steady: float) -> None:
        """A minute of running, the paused and replaced time aside, begins the count anew."""
        now = clock.monotonic()
        if state != "running":
            self.since = None
            return
        if self.since is None:
            self.since = now
        if self.attempts and not self.gave_up and now - self.since >= steady:
            self.reset(clock)


@dataclass
class Held:
    """A project's connector as the manager holds it: what it was made from, its claim, its
    servers and settings, its sandbox and its exec."""

    made_from: MadeFrom
    claim: str
    servers: tuple[str, ...]
    settings: str
    owned: Owned
    record: Path
    left_out: dict[str, str] = field(default_factory=dict[str, str])
    process: asyncio.subprocess.Process | None = None
    instance: str | None = None
    """The control instance it was attached under."""
    output: asyncio.Task[None] | None = None
    providers: tuple[str, ...] | None = None
    """The providers its sandbox attaches; None when not known, which may be any."""


@dataclass
class Deletion:
    """A recorded sandbox's deletion, tried again until the gateway confirms it gone."""

    project: str
    record: Path
    task: asyncio.Task[None] | None = None
    tries: int = 0
    error: str | None = None


@dataclass(frozen=True)
class Kept:
    """A recorded sandbox whose deletion gave up after its bound: it holds its claim until
    the next adopt, ``request replace-connector`` or ``request stop --delete`` deletes it."""

    project: str
    name: str
    error: str


@dataclass
class Deleted:
    """What a teardown did: the sandboxes deleted, and the projects whose record of a
    sandbox could not be confirmed gone, each with why."""

    names: list[str] = field(default_factory=list[str])
    blocked: dict[str, str] = field(default_factory=dict[str, str])


def _say(text: str) -> None:
    print(text, flush=True)


def compile_fence(
    settings: RuntimeManagerSettings,
    project: str,
    answer: RuntimeClassifications,
    managed: ManagedConnectors,
) -> Compiled:
    """``project``'s connector fence from the fence inputs the worker answered: control's
    connector listener, relayed with the connector's own TLS, beside the project's MCP
    egress to the servers the records give it. Raises LauncherError when its policy
    revision cannot be read or compile."""
    connectors = _configured(settings)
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
    servers, providers = managed_servers(managed, project, connectors.providers)
    egress = direct_mcp.compile_connector_egress(
        policy=loaded,
        ceiling=connectors.ceiling_file,
        targets=connectors.targets_file,
        project=project,
        servers=servers,
        python=settings.python,
        classifications=direct_mcp.worker_classifications(answer),
        providers=providers,
        attachable=attachable(managed, project, connectors.providers),
        granted=granted(managed, project),
    )
    platform = compile_connector(
        ConnectorTarget(
            control=orchestrator.endpoint(connectors.url).model_copy(update={"relay_tls": True}),
            binaries=(settings.python + "*",),
            filesystem=SandboxFilesystem(
                read_only=("/opt/sandbox-science", "/usr/share/sandbox-science")
            ),
        )
    )
    fence = inputs(answer)
    assert fence is not None  # noqa: S101 - its revision was read above
    return Compiled(fence, egress, direct_mcp.merged(platform, egress.fragment))


def connector_settings(
    connectors: ManagerConnectors, project: str, egress: direct_mcp.DirectEgress
) -> str:
    """A connector's ``connector.json`` (CS-7): control's connector listener as its sandbox
    reaches it, the CA that verifies it, its token's file, its project and each server's
    URL, credential headers and the tool names its compiled endpoint admits."""
    return json.dumps(
        {
            "control_url": connectors.url + "/connector",
            "control_ca_file": f"{REMOTE}/{CA}",
            "token_file": f"{REMOTE}/{TOKEN}",
            "project": project,
            "servers": egress.servers,
        }
    )


def made_from(
    settings: RuntimeManagerSettings, project: str, fence: Fence, managed: ManagedConnectors
) -> MadeFrom:
    """What the manager wants ``project``'s connector made from now, with the fence inputs
    in force and the servers the records give it. Raises LauncherError when the ceiling or
    the targets cannot be read."""
    connectors = _configured(settings)
    return MadeFrom(
        image=settings.image,
        python=settings.python,
        servers=tuple(sorted(managed.projects[project])),
        server_settings=servers_digest(managed, project),
        providers=tuple(sorted(connectors.providers)),
        ceiling=_file_digest(connectors.ceiling_file),
        targets=_file_digest(connectors.targets_file),
        control_url=connectors.url,
        placement=_digest(connectors.placement.model_dump_json().encode()),
        policy=fence.policy,
        classifications=dict(fence.classifications),
    )


def _configured(settings: RuntimeManagerSettings) -> ManagerConnectors:
    connectors = settings.connectors
    if connectors is None:
        raise LauncherError("the runtime manager has no connector sandboxes to own")
    return connectors


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_digest(path: Path) -> str:
    try:
        return _digest(path.read_bytes())
    except OSError as exc:
        raise LauncherError(f"the connectors' {path.name} cannot be read: {exc}") from None


def _synced(directory: Path) -> None:
    """``directory``'s entries on disk, so that an unlink survives a crash of the node."""
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def claims_label(pair: Sequence[str]) -> str:
    """``CLAIMS_LABEL``'s value for a project's anchor claims: their names' digest. Each
    claim's name holds the namespace, the OpenShell workspace and the project's digest, so
    this names one deployment's connectors of one project, on a gateway others share."""
    return _digest("\n".join(pair).encode())[:16]


def _labels(entry: Mapping[str, object]) -> dict[str, object]:
    """A sandbox's labels, as ``sandbox get`` or ``sandbox list`` gives them: at the top
    level, or under ``metadata``."""
    labels = entry.get("labels")
    metadata = entry.get("metadata")
    if not isinstance(labels, dict) and isinstance(metadata, dict):
        labels = cast(dict[str, object], metadata).get("labels")
    return cast(dict[str, object], labels) if isinstance(labels, dict) else {}


def unknown_for(record: Path, bound: float, clock: Clock) -> float:
    """How many more seconds a sandbox may come up under a record without an ID, from its
    last write, made just before the create: the create's own ``bound``, then
    ``CREATE_GRACE``; 0 once both have passed, or for a record that is gone."""
    try:
        written = record.stat().st_mtime
    except FileNotFoundError:
        return 0.0
    return max(0.0, written + bound + CREATE_GRACE - clock.now().timestamp())


async def _still_coming(
    record: Path, owned: Owned, cli: SandboxCli, bound: float, clock: Clock
) -> str | None:
    """Why a record without an ID is kept: the gateway shows no sandbox of its name, but its
    create's outcome is unknown and one may still come up; None for any other record. A
    gateway that does not answer raises."""
    if owned.id is not None:
        return None
    left = unknown_for(record, bound, clock)
    if left <= 0 or await cli.sandbox(owned.name) is not None:
        return None
    return (
        f"the gateway has no sandbox {owned.name} yet, but its create's outcome is unknown: "
        f"one may still come up on its claim for {left:.0f} s, so its record is kept"
    )


PASS_LOCK: Final = ".unnamed.lock"  # noqa: S105 - a lock file's name
"""The file whose lock makes each pass over the projects no longer named the one owner of
their records."""


@contextlib.asynccontextmanager
async def _one_pass(root: Path, clock: Clock) -> AsyncGenerator[None]:
    """The records under ``root`` to one pass at a time, whether in this process or not: each
    record's deletion has one owner, whose report rests on the gateway's answers alone."""
    descriptor = os.open(
        root / PASS_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                await clock.sleep(0.05)
            else:
                break
        yield
    finally:
        os.close(descriptor)


def _claim_index(record: Path) -> int | None:
    """Which of its project's anchor claims a record's sandbox mounts, by its name's suffix,
    or None for a record whose name does not say."""
    stem, _, suffix = record.stem.rpartition("-")
    return _CLAIMS.index(suffix) if stem and suffix in _CLAIMS else None


def _reason(exc: BaseException) -> str:
    """A failure as a line says it: a launcher error's own words, else its type and text."""
    return error_text(exc) if isinstance(exc, LauncherError) else f"{type(exc).__name__}: {exc}"


def recorded(directory: Path) -> list[tuple[Path, Owned]]:
    """The sandboxes recorded under a project's ``directory``. Raises LauncherError for a
    record that cannot be read, which no write of the manager's leaves."""
    records = directory / "records"
    found: list[tuple[Path, Owned]] = []
    for record in sorted(records.glob("*.json")) if records.is_dir() else ():
        try:
            owned = FileOwnership(record).read()
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise LauncherError(
                f"the connector record {record.name} cannot be read: {type(exc).__name__}"
            ) from None
        if owned is not None:
            found.append((record, owned))
    return found


class JournaledUnbind:
    """``runtime_owner.Binding`` of a deleted connector sandbox: an unbind the worker could
    not make is journaled in the project's ``unbinds.json``, and tried again (``retry``).
    For a project the settings no longer name (``named`` false) the worker refuses every
    unbind, since the manager's client lists only the projects named now: a refusal is said
    once and left, the binding inert with its sandbox gone, and only an unbind the worker did
    not answer is journaled, for the next pass."""

    def __init__(
        self,
        api: BindingApi | None,
        directory: Path,
        project: str,
        say: Callable[[str], None],
        *,
        named: bool = True,
    ) -> None:
        self.api, self.directory, self.project, self.say = api, directory, project, say
        self.named = named

    @property
    def journal(self) -> Path:
        return self.directory / UNBINDS

    def pending(self) -> list[str]:
        try:
            data = read_bounded(self.journal)
            found: object = json.loads(data) if data is not None else []
        except (LauncherError, ValueError):
            return []
        if not isinstance(found, list):
            return []
        return [item for item in cast(list[object], found) if isinstance(item, str)]

    def _keep(self, ids: Sequence[str]) -> None:
        if ids:
            write_private(self.journal, json.dumps(sorted(set(ids))) + "\n")
        else:
            self.journal.unlink(missing_ok=True)

    async def bind(self, sandbox_id: str) -> None:
        raise LauncherError(f"{sandbox_id} is bound when made, never by its deletion")

    async def unbind(self, sandbox_id: str) -> None:
        if self.api is None:
            self.say(
                f"project {self.project}'s connector sandbox {sandbox_id} is not unbound: the "
                "runtime manager has no worker client; remove its binding by hand"
            )
            return
        try:
            await self.api.unbind_runtime(sandbox_id)
        except WorkerNotFoundError:
            pass  # it had none
        except LauncherError as exc:
            if self._refused_for_good(exc, sandbox_id):
                return
            self._keep([*self.pending(), sandbox_id])
            self.say(
                f"the binding of project {self.project}'s connector sandbox {sandbox_id} "
                f"remains: {error_text(exc)}; it is removed at the next "
                + ("poll" if self.named else "pass over the projects the settings no longer name")
            )

    def _refused_for_good(self, exc: LauncherError, sandbox_id: str) -> bool:
        """Whether the worker refused the unbind of a project the settings no longer name,
        which it always will: said, once."""
        if self.named or isinstance(exc, WorkerUnreachableError):
            return False
        self.say(
            f"the binding of project {self.project}'s connector sandbox {sandbox_id} is left: "
            f"the worker refuses it for a project the settings no longer name "
            f"({error_text(exc)}); it is inert, its sandbox gone"
        )
        return True

    async def retry(self) -> None:
        """Each journaled unbind tried once more; those the worker still cannot make stay."""
        if self.api is None:
            return
        left: list[str] = []
        for sandbox_id in self.pending():
            try:
                await self.api.unbind_runtime(sandbox_id)
            except WorkerNotFoundError:
                pass
            except LauncherError as exc:
                if not self._refused_for_good(exc, sandbox_id):
                    left.append(sandbox_id)
            else:
                self.say(f"unbound project {self.project}'s connector sandbox {sandbox_id}")
        self._keep(left)


async def delete_unnamed(
    root: Path,
    named: Collection[str],
    cli: SandboxCli,
    api: BindingApi | None,
    *,
    timeout: float,
    create_bound: float = 0.0,
    clock: Clock = SYSTEM_CLOCK,
    say: Callable[[str], None] = _say,
) -> Deleted:
    """Each connector sandbox recorded under ``root`` for a project not ``named``, deleted
    by identity and unbound, its records and journals going with it, once; a record whose
    name the gateway reports under another ID is kept, and its sandbox left alone, and so
    is one without an ID while a sandbox may still come up under it (``create_bound``, the
    create's own, and ``CREATE_GRACE``). One pass at a time (``_one_pass``)."""
    deleted = Deleted()
    if not root.is_dir():
        return deleted
    async with _one_pass(root, clock):
        for directory in sorted(path for path in root.iterdir() if path.is_dir()):
            project = directory.name
            if project in named:
                continue
            unbind = JournaledUnbind(api, directory, project, say, named=False)
            try:
                for record, owned in recorded(directory):
                    kept = await _still_coming(record, owned, cli, create_bound, clock)
                    if kept is not None:
                        raise StillComingError(kept)
                    if await runtime_owner.delete_recorded(
                        FileOwnership(record),
                        cli,
                        timeout=timeout,
                        clock=clock,
                        binding=unbind,
                        reconcile_absent=True,
                        subject=f"project {project}'s connector",
                    ):
                        deleted.names.append(owned.name)
                        say(
                            f"deleted project {project}'s connector sandbox {owned.name}: the "
                            "settings no longer name the project"
                        )
                await unbind.retry()
            except (LauncherError, OSError, ValueError) as exc:
                deleted.blocked[project] = error_text(exc)
                continue
            if not recorded(directory) and not unbind.pending():
                shutil.rmtree(directory, ignore_errors=True)
    return deleted


async def prune(
    root: Path,
    named: Collection[str],
    cli: SandboxCli,
    api: BindingApi | None,
    *,
    stopping: asyncio.Event,
    timeout: float,
    create_bound: float = 0.0,
    clock: Clock = SYSTEM_CLOCK,
    delays: Sequence[float] = DELETE_DELAYS,
    bound: float = DELETE_BOUND,
    say: Callable[[str], None] = _say,
) -> None:
    """At the manager's start: ``delete_unnamed`` until nothing is left, tried again with
    backoff within ``bound`` seconds, and what is kept then said."""
    deadline = clock.monotonic() + bound
    tries = 0
    while True:
        left = await delete_unnamed(
            root, named, cli, api, timeout=timeout, create_bound=create_bound, clock=clock, say=say
        )
        if not left.blocked:
            return
        tries += 1
        if clock.monotonic() >= deadline:
            for project, why in sorted(left.blocked.items()):
                say(
                    f"the connector sandboxes of project {project}, which the settings no "
                    f"longer name, are kept: {why}; request stop --delete tries again"
                )
            return
        delay = delays[min(tries, len(delays)) - 1]
        if await wait_or_sleep(clock, stopping, delay):
            return


class ConnectorSandboxes:
    """The connector sandboxes of one serving manager, each project's held apart."""

    def __init__(
        self,
        settings: RuntimeManagerSettings,
        *,
        cli: SandboxCli,
        env: Mapping[str, str],
        control: ControlClient,
        api: BindingApi,
        read: Reader,
        clock: Clock = SYSTEM_CLOCK,
        poll: float = FENCE_POLL,
        drain: float = DRAIN,
        claim_wait: float | None = None,
        steady: float = 60.0,
        delays: tuple[float, ...] = (2, 4, 8, 16, 32, 60),
        delete_delays: Sequence[float] = DELETE_DELAYS,
        delete_bound: float = DELETE_BOUND,
        executor: Executor | None = None,
        say: Callable[[str], None] = _say,
        note: Callable[[str, str | None], None] | None = None,
    ) -> None:
        self.settings, self.connectors = settings, _configured(settings)
        self.note: Callable[[str, str | None], None] = note or (lambda project, why: None)
        """Notes that a project's connector waits for the worker's side alone, or no longer
        does (``Manager._connector_note``)."""
        self.noted: dict[str, str] = {}
        """What each project's connector waits for that is noted now (``_lasting``)."""
        self.cli, self.env, self.control, self.api, self.read = cli, env, control, api, read
        self.clock, self.poll, self.drain, self.say = clock, poll, drain, say
        self.tick = min(1.0, poll)
        """Seconds between the recovery's looks at each project."""
        self.claim_wait = (
            claim_wait
            if claim_wait is not None
            else drain + 2 * settings.stop_timeout + CLAIM_MARGIN
        )
        """How long a replacement waits for one of its project's anchor claims to come free:
        a predecessor's drain, its exec's stop and its sandbox's deletion, and a margin."""
        self.steady, self.delays = steady, delays
        self.delete_delays, self.delete_bound = tuple(delete_delays), delete_bound
        self.executor = executor
        """The threads of the connectors' compiles and control calls, apart from the
        runtime's (the event loop's default ones unless given)."""
        self.projects = tuple(self.connectors.projects)
        """The deployment's projects, any of which the records may make a connector project."""
        self.root = settings.state_dir / "connectors"
        self.managed: ManagedConnectors | None = None
        """The managed connectors as last read, which a read that fails leaves standing."""
        self.managed_at = -math.inf
        self.unread_records: str | None = None
        self.reading = asyncio.Lock()
        self.awaiting_slot: set[str] = set()
        """The connector projects whose connector waits for an anchor slot (MC-28)."""
        self.dropped: set[str] = set()
        """The projects the records no longer make connector projects, said once each."""
        self.unread_slots: set[Path] = set()
        """The slot records that could not be read, said once each."""
        self.held: dict[str, Held] = {}
        self.tried: dict[str, MadeFrom] = {}
        """Each project's inputs at the last attempt the poll fenced for, whatever came of it."""
        self.wanted: set[str] = set(self.projects)
        """The projects that should have a connector: all but those its inputs give none."""
        self.no_connector: dict[str, str] = {}
        """Why the inputs of a project not wanted give it no connector."""
        self.blocked: dict[str, str] = {}
        """The projects whose record of a sandbox is uncertain, with why (CS-25)."""
        self.waiting: dict[str, str] = {}
        """The projects whose replacement waits for an anchor claim, with what it waits for."""
        self.adopted: set[str] = set()
        """The projects whose records the recovery examined since the manager's start: until
        then their connectors are the recovery's to attach again, never the poll's to make,
        and the poll only fences them."""
        self.fenced: set[str] = set()
        """The projects control unregistered since their last token: none of their
        connectors takes a relay."""
        self.worker_away: dict[str, str] = {}
        """Why the worker did not answer the last call of each project's connector to it."""
        self.unread: dict[str, str] = {}
        """Why the worker's last answer for a project's fence inputs could not be used."""
        self.unlisted: str | None = None
        """Why the gateway's last sandbox listing could not be used, or None: the sweep is
        skipped meanwhile, and the connectors made all the same."""
        self.listing_cut = False
        """Whether the last listing stopped at ``MAX_LIST_PAGES``, which is said once."""
        self.locks = {project: asyncio.Lock() for project in self.projects}
        self.recovery = {
            project: Recovery(self.root / project / RECOVERY) for project in self.projects
        }
        self.retiring: set[asyncio.Task[None]] = set()
        self.retiring_held: dict[Path, Held] = {}
        """The replaced connectors whose retirement deletes them, by their records."""
        self.deleting: dict[Path, Deletion] = {}
        """The recorded sandboxes whose deletion is under way or tried again, by record."""
        self.kept: dict[Path, Kept] = {}
        """The recorded sandboxes whose deletion gave up after its bound, by record."""
        self.create_bound = settings.start_timeout
        """The bound a connector's create is given, after which ``CREATE_GRACE`` runs."""
        self.giving_way: set[str] = set()
        """The projects whose replacement, waiting for an anchor claim, gives way to the
        operator's ``request replace-connector``."""
        self.replacing: dict[str, asyncio.Task[None]] = {}
        """Each project's ``request replace-connector`` under way, in its own task."""
        self.replace_failed: dict[str, str] = {}
        """Why the operator's last ``request replace-connector`` of a project stopped."""
        self.allowed: Callable[[], str | None] = lambda: "the manager does not serve"
        """Why connectors may not be made now, or None: the runtime has a record, and
        control and the gateway answer."""
        self.fence_allowed: Callable[[], str | None] = lambda: "the manager does not serve"
        """Why a fence cannot be made now, or None: it needs the runtime's record and
        control alone."""
        self.instance: Callable[[], str | None] = lambda: None
        """Control's instance as the manager last read it."""

    def directory(self, project: str) -> Path:
        return private_dir(private_dir(self.root) / project)

    async def _thread(self, call: Callable[..., _Result], *args: Any) -> _Result:
        if self.executor is None:
            return await asyncio.to_thread(call, *args)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.executor, functools.partial(call, *args))

    # The watch: each project's poll and recovery while the manager serves.

    async def keep(
        self,
        stopping: asyncio.Event,
        *,
        allowed: Callable[[], str | None],
        fence_allowed: Callable[[], str | None],
        instance: Callable[[], str | None],
    ) -> None:
        """While the manager serves: each project's fence inputs every ``poll`` seconds,
        and its connector's recovery, which makes it once the runtime has a record. Each
        start of the manager begins each project's bound anew."""
        self.allowed, self.fence_allowed, self.instance = allowed, fence_allowed, instance
        projects: list[str] = []
        for project in self.projects:
            try:
                if (self.root / project).is_dir():
                    self.directory(project)
                    self.recovery[project].reset(self.clock)
            except (LauncherError, OSError) as exc:
                self._block_quietly(project, f"its directory cannot be used: {_reason(exc)}")
                self.say(f"project {project}'s connector is blocked: {self.blocked[project]}")
                continue
            projects.append(project)
        tasks = [
            asyncio.ensure_future(work(project, stopping))
            for work in (self._fenced, self._recovered)
            for project in projects
        ]
        try:
            # Each task catches its own failures, each round, so that one project's never
            # ends another's watch.
            for ended in await asyncio.gather(*tasks, return_exceptions=True):
                if isinstance(ended, BaseException) and not isinstance(
                    ended, asyncio.CancelledError
                ):
                    raise ended
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _fenced(self, project: str, stopping: asyncio.Event) -> None:
        """The poll (CS-28): a change of what the project's connector is made from fences
        first, and is then made; a new set of inputs is tried once for a project with no
        connector held, and begins its recovery's count anew. A fence that fails is tried
        again at the next poll."""
        while not await wait_or_sleep(self.clock, stopping, self.poll):
            try:
                async with self.locks[project]:
                    if stopping.is_set():
                        return
                    if (self.root / project).is_dir():  # never a connector project's else
                        await self._unbind_later(project).retry()
                    await self._poll(project)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # said, and the next poll reads again
                self.say(f"project {project}'s connector poll failed: {_reason(exc)}")

    async def _poll(self, project: str) -> None:
        if self.fence_allowed() is not None:
            return
        managed = await self._read_managed()
        if managed is None:
            return  # a read that fails changes nothing (MC-25)
        if not managed.projects.get(project):
            # No connector project, or none of its servers given: the worker is not asked,
            # and the connector goes, as for a policy that leaves every server out.
            await self._drop(project, unnamed(managed, project))
            return
        self.dropped.discard(project)
        if project not in self.wanted and project not in self.held:
            self._release_slot(project)  # it holds no connector: its slot frees once none is left
        if project in self.blocked or project not in self.adopted:
            await self._fence_unheld(project)
            return
        answer = await self._read(project)
        if answer is None:
            return  # a read that fails changes nothing (CS-28)
        fence = inputs(answer)
        if fence is None:
            return
        now = made_from(self.settings, project, fence, managed)
        held = self.held.get(project)
        slot = project in self.awaiting_slot and self._free_slot() is not None
        if held is not None:
            changed = held.made_from.change(now) or self._unclaimed(project, held.claim)
            if changed is None:
                return
            self.say(f"project {project}'s connector's {changed} changed: it is replaced")
        elif project in self.wanted and self.tried.get(project) == now:
            return  # tried for these inputs: the recovery's, within its bound
        elif project not in self.wanted and self.tried.get(project) == now and not slot:
            return  # these inputs give it no connector, nor a slot
        else:
            self.say(f"project {project}'s connector is made from its new inputs")
        self.recovery[project].since = None  # the replacement's time is not running time
        try:
            await self._fence(project)
        except Exception as exc:  # said; the next poll fences again
            self.say(
                f"project {project}'s connector could not be fenced: {_reason(exc)}; the next "
                "poll tries again"
            )
            return
        self.tried[project] = now
        self.recovery[project].reset(self.clock)
        old = self.held.pop(project, None)
        try:
            await self._make(project, answer, now, old)
        except NotNowError as exc:
            self.say(f"project {project}'s connector is made once {error_text(exc)}")
        except Exception as exc:  # said; its recovery makes it, within its bound
            self.say(
                f"project {project}'s connector was not made: {_reason(exc)}; its recovery "
                "makes it again, within its bound"
            )

    async def _fence_unheld(self, project: str) -> None:
        """A project blocked, or not attached again since the start, has no connector the
        manager holds, though a process of an earlier manager's may outlive its exec
        (KRB-11): a blocked one, or one with no current record, is unregistered once, and
        one whose current record was made from inputs no longer wanted is fenced."""
        if project in self.fenced:
            return
        current = self._current(project)
        if current is not None and project not in self.blocked:
            answer = await self._read(project)
            fence = inputs(answer) if answer is not None else None
            if fence is None or self.managed is None:
                return  # a read that fails changes nothing (CS-28)
            now = made_from(self.settings, project, fence, self.managed)
            changed = current.made_from.change(now) or self._unclaimed(project, current.claim)
            if changed is None:
                return
            self.say(
                f"project {project}'s connector's {changed} changed before it was attached "
                "again: it is fenced"
            )
        try:
            await self._revoke(project)
        except Exception as exc:  # said; the next poll fences again
            self.say(
                f"project {project}'s connector could not be fenced: {_reason(exc)}; the next "
                "poll tries again"
            )

    async def _recovered(self, project: str, stopping: asyncio.Event) -> None:
        """The recovery: a project's connector that should run and does not is attached
        again or made anew, at most ``ATTEMPTS`` times, the delays apart."""
        recovery = self.recovery[project]
        while not await wait_or_sleep(self.clock, stopping, self.tick):
            try:
                await self._read_managed()
                async with self.locks[project]:
                    if stopping.is_set():
                        return
                    state = self._state(project)
                    recovery.observe(state, self.clock, self.steady)
                    self._lasting(project)
                    if state != "down" or recovery.gave_up:
                        continue
                    self.directory(project)  # a connector project's, from its first attempt
                    if self.clock.monotonic() < recovery.next_at:
                        continue
                    await self._attempt(project, recovery)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # its journal, say: said, and its watch goes on
                self.say(f"project {project}'s connector recovery failed: {_reason(exc)}")

    async def _attempt(self, project: str, recovery: Recovery) -> None:
        try:
            answer, fence = await self._looked(project)
        except NotNowError as exc:
            self._wait(project, recovery, exc)
            return
        recovery.waiting, recovery.waits = None, 0
        recovery.attempts += 1
        recovery.next_at = (
            self.clock.monotonic() + self.delays[min(recovery.attempts, len(self.delays)) - 1]
        )
        recovery.save(self.clock)
        self.say(
            f"automatic project {project}'s connector replacement attempt "
            f"{recovery.attempts}/{ATTEMPTS}; the other connectors and the runtime retained"
        )
        try:
            await self._recover(project, answer, fence)
        except NotNowError as exc:
            # The worker, control or the gateway went away mid-attempt: not an attempt.
            recovery.attempts -= 1
            self._wait(project, recovery, exc)
            return
        except BlockedError:
            recovery.attempts -= 1
            recovery.save(self.clock)
            # Blocked, it is fenced: no connector of its takes a relay until the operator
            # settles it; a fence that cannot be made now is the poll's.
            if self.fence_allowed() is None:
                await self._fence_unheld(project)
            raise
        except Exception as exc:  # counted, and said
            recovery.error = _reason(exc)[:512]
            self.say(
                f"automatic project {project}'s connector replacement failed: " + recovery.error
            )
            if recovery.attempts >= ATTEMPTS:
                recovery.gave_up = True
                self.say(
                    f"automatic project {project}'s connector replacement stopped after "
                    f"{ATTEMPTS} attempts: {recovery.error}; the other connectors and the "
                    "runtime retained"
                )
            recovery.save(self.clock)
            return
        recovery.error = None
        recovery.save(self.clock)

    def _lasting(self, project: str) -> None:
        """While the worker does not answer the manager's calls for the project, refuses them
        (a scope its client lacks, say), or answers what cannot be used, the project's
        connector waits for the worker's side alone, which nothing of the runtime's notes:
        the manager notes it (``connector_waiting``) for as long as it holds, so that the
        alert on its notes fires once the wait lasts. The runtime's own conditions, control
        or the gateway away, have notes of their own, and a project with no policy revision
        in force yet waits as it should (CS-27), unnoted."""
        why = self.worker_away.get(project) or (
            f"the worker's answer cannot be used: {self.unread[project]}"
            if project in self.unread
            else None
        )
        if why == self.noted.get(project):
            return
        if why is None:
            self.noted.pop(project, None)
        else:
            self.noted[project] = why
        self.note(project, why)

    def _wait(self, project: str, recovery: Recovery, exc: NotNowError) -> None:
        """A look that found nothing can be decided for the connector now spends no attempt:
        the next one is backed off as an attempt would be, what it waits for is shown in
        status, and said once for each new reason."""
        why = error_text(exc)
        recovery.waits += 1
        recovery.next_at = (
            self.clock.monotonic() + self.delays[min(recovery.waits, len(self.delays)) - 1]
        )
        if why != recovery.waiting:
            self.say(f"project {project}'s connector waits: {why}; no attempt is spent meanwhile")
        recovery.waiting = recovery.error = why[:512]
        recovery.save(self.clock)

    async def _looked(self, project: str) -> tuple[RuntimeClassifications, Fence]:
        """What an attempt needs before it acts: connectors may be made now, and the worker
        answers the project's fence inputs, naming its policy revision in force. NotNowError
        otherwise, which spends no attempt."""
        why = self.allowed()
        if why is not None:
            raise NotNowError(why)
        if not self._named(project):
            raise NotNowError("the managed records give it no connector now")
        answer = await self._read(project)
        if answer is None:
            raise NotNowError(
                self.worker_away.get(project)
                or (
                    f"the worker's answer cannot be used: {self.unread[project]}"
                    if project in self.unread
                    else "the worker does not answer"
                )
            )
        fence = inputs(answer)
        if fence is None:
            raise NotNowError("the worker names no policy revision in force for it")
        return answer, fence

    def _state(self, project: str) -> Literal["running", "paused", "down"]:
        """``running``: its connector runs under control's current instance; ``paused``:
        nothing is the recovery's to do now (blocked, no connector wanted, or connectors
        not made now); ``down``: it should run and does not."""
        if project in self.blocked or project not in self.wanted or not self._named(project):
            return "paused"
        if self.allowed() is not None or project in self.worker_away:
            return "paused"
        held = self.held.get(project)
        if held is not None and held.process is not None and held.process.returncode is None:
            current = self.instance()
            if current is None or held.instance == current:
                return "running"
        return "down"

    async def _recover(self, project: str, answer: RuntimeClassifications, fence: Fence) -> None:
        """Attach the connector again while its sandbox is Ready and it is current, else
        fence and make it anew; with none held, take up the one recorded."""
        if self.managed is None or not self._named(project):
            raise NotNowError("the managed records give it no connector now")
        now = made_from(self.settings, project, fence, self.managed)
        held = self.held.get(project)
        if held is None:
            await self._adopt(project, answer, now)
            return
        found = await self._look(held.owned.name)
        if found is not None and found.get("id") != held.owned.id:
            self._block(project, f"its sandbox {held.owned.name} is reported under another ID")
        phase = found.get("phase") if found is not None else None
        changed = held.made_from.change(now) or self._unclaimed(project, held.claim)
        if found is not None and phase == "Ready" and changed is None:
            await self._attach(project, held)
            return
        if found is not None and phase != "Ready" and phase not in DEAD_PHASES and changed is None:
            raise LauncherError(f"project {project}'s connector sandbox is {phase}")
        if changed is not None:
            self.say(f"project {project}'s connector's {changed} changed: it is replaced")
        await self._fence(project)
        self.tried[project] = now
        del self.held[project]
        await self._make(project, answer, now, held)

    async def _adopt(self, project: str, answer: RuntimeClassifications, now: MadeFrom) -> None:
        """At a start, or with none held: the recorded current connector attached again
        when the gateway confirms it Ready under its ID and it is current; every other
        recorded sandbox deleted by its identity, tried again until confirmed, never ending
        the adopt; then, if none was taken up, a new one, fenced first. A record without
        an ID is looked up: absent, it is cleared once no sandbox can come up under it any
        more, and deleted in the background until then; present, its ID is taken. A name
        the gateway reports under another ID, or without one, blocks the project (CS-25).
        A sandbox the gateway lists as this manager's connector of the project, which no
        record names, is recorded and deleted (``_sweep``)."""
        current = self._current(project)
        taken: Held | None = None
        others: list[tuple[Path, Owned]] = []
        names: set[str] = set()
        for record, owned in self._records(project):
            names.add(owned.name)
            if record in self.retiring_held or record in self.deleting:
                continue
            found = await self._look(owned.name)
            if owned.id is None:
                if found is None and unknown_for(record, self.create_bound, self.clock) > 0:
                    others.append((record, owned))  # its claim held until it settles
                    continue
                if found is None:
                    record.unlink(missing_ok=True)
                    self.say(
                        f"cleared project {project}'s record of {owned.name}: the gateway "
                        "has no sandbox of that name"
                    )
                    continue
                identity = found.get("id")
                if not isinstance(identity, str) or not identity:
                    self._block(project, f"the gateway reports {owned.name} without an ID")
                owned = Owned(owned.name, identity)
                FileOwnership(record).write(owned)
            elif found is not None and found.get("id") != owned.id:
                self._block(project, f"the gateway reports {owned.name} under another ID")
            ready = found is not None and found.get("phase") == "Ready"
            if (
                taken is None
                and current is not None
                and current.sandbox == owned.name
                and ready
                and current.made_from.change(now) is None
                and self._unclaimed(project, current.claim) is None
            ):
                taken = Held(
                    current.made_from,
                    current.claim,
                    current.servers,
                    current.settings,
                    owned,
                    record,
                    dict(current.left_out),
                    providers=current.providers,
                )
            else:
                others.append((record, owned))
        swept = await self._sweep(project, names)
        self.adopted.add(project)
        for record, owned in [*others, *swept]:
            self._delete_later(project, record, owned)
        if taken is not None:
            self.held[project] = taken
            await self._attach(project, taken)
            self.say(f"project {project}'s connector attached again in {taken.owned.name}")
            return
        await self._fence(project)
        self.tried[project] = now
        await self._make(project, answer, now, None)

    def _unclaimed(self, project: str, claim: str) -> str | None:
        """Whether ``claim``, the one the project's connector mounts, is no longer one of
        its slot's anchor claims, as a line says it. A slot record of the project's that
        cannot be read is written again from that claim, when no other record holds its
        slot, rather than taken for a change that would retire the running connector and
        leave it waiting for a slot its own record keeps from every project."""
        try:
            pair = self._claims(project)
        except LauncherError:
            pair = self._reclaim(project, claim)
        return None if pair is not None and claim in pair else "anchor claim"

    def _reclaim(self, project: str, claim: str) -> tuple[str, str] | None:
        """The slot whose claims hold ``claim``, which ``project``'s connector mounts,
        recorded again as the project's in place of a record that cannot be read; None
        when no slot holds it, or another project's record does."""
        pairs = self.connectors.anchor.slots if self.connectors.anchor is not None else ()
        slot = next((i for i, pair in enumerate(pairs) if claim in pair), None)
        if slot is None:
            return None
        for found in self.root.glob(f"*/{SLOT}") if self.root.is_dir() else ():
            if found.parent.name != project:
                with contextlib.suppress(LauncherError):
                    if self._slot(found.parent.name) == slot:
                        return None
        write_private(self.directory(project) / SLOT, SlotRecord(slot=slot).model_dump_json())
        self.unread_slots.discard(self.root / project / SLOT)
        self.say(
            f"project {project}'s anchor slot record is written again from the claim its "
            f"connector mounts: slot {slot}"
        )
        return pairs[slot]

    # The anchor slots (MC-28).

    def _slot(self, project: str) -> int | None:
        """The slot ``project`` holds, by its record, or None for none. Raises LauncherError
        for a record that cannot be read, which says nothing of which slot it held."""
        path = self.root / project / SLOT
        try:
            data = read_bounded(path)
            return None if data is None else SlotRecord.model_validate_json(data).slot
        except (LauncherError, ValueError) as exc:
            if path not in self.unread_slots:
                self.unread_slots.add(path)
                self.say(
                    f"project {project}'s anchor slot record cannot be read ({_reason(exc)}): "
                    "no slot is given to any project until it is mended or removed"
                )
            raise LauncherError(f"project {project}'s anchor slot record cannot be read") from None

    def _pair(self, project: str) -> tuple[str, str] | None:
        """The anchor claims of the slot ``project`` holds, or None: none for a record that
        cannot be read."""
        try:
            return self._claims(project)
        except LauncherError:
            return None

    def _claims(self, project: str) -> tuple[str, str] | None:
        """The anchor claims of the slot ``project`` holds, or None. Raises LauncherError
        for a record that cannot be read."""
        slot = self._slot(project)
        pairs = self.connectors.anchor.slots if self.connectors.anchor is not None else ()
        return pairs[slot] if slot is not None and slot < len(pairs) else None

    def _free_slot(self) -> int | None:
        """A slot no project holds, or None: each held one is recorded on the volume, a
        project's the settings no longer name included, whose claim a sandbox it left may
        still mount until its start's pass deletes it, and its directory with it. A record
        that cannot be read may hold any slot, so none is free while one is there."""
        held: set[int] = set()
        for found in self.root.glob(f"*/{SLOT}") if self.root.is_dir() else ():
            try:
                slot = self._slot(found.parent.name)
            except LauncherError:
                return None
            if slot is not None:
                held.add(slot)
        return next((i for i in range(len(anchor_slots(self.connectors))) if i not in held), None)

    def _take_slot(self, project: str) -> tuple[str, str] | None:
        """The anchor claims of ``project``'s slot, given a free one now if it holds none
        (without awaiting, so that no two projects take one slot), or None while every
        slot is held."""
        pair = self._pair(project)
        if pair is not None:
            return pair
        free = self._free_slot()
        if free is None:
            return None
        write_private(self.directory(project) / SLOT, SlotRecord(slot=free).model_dump_json())
        self.say(f"project {project}'s connector is given anchor slot {free}")
        return anchor_slots(self.connectors)[free]

    def _release_slot(self, project: str) -> None:
        """Free ``project``'s slot once it has no connector and no record of a sandbox of its
        is left, every one confirmed deleted (MC-28)."""
        try:
            if self._slot(project) is None or project in self.held:
                return
        except LauncherError:
            return  # kept, and said: it is the operator's to mend
        if self._named(project) and project in self.wanted:
            return
        if recorded(self.directory(project)):
            return
        (self.root / project / SLOT).unlink(missing_ok=True)
        self.say(f"project {project}'s anchor slot is free: none of its sandboxes is left")

    def _named(self, project: str) -> bool:
        """Whether the records, as last read, make ``project`` a connector project with a
        server its owner may be given."""
        return self.managed is not None and bool(self.managed.projects.get(project))

    async def _read_managed(self) -> ManagedConnectors | None:
        """The managed connectors, read from control again at most every half ``poll``; a
        read that fails is said once and keeps the last, and None before any is read."""
        async with self.reading:
            if self.clock.monotonic() - self.managed_at < self.poll / 2:
                return self.managed
            try:
                found = await self._thread(self.control.managed_connectors)
                if (later := older(self.managed, found)) is not None:
                    raise LauncherError(later)
            except (LauncherError, OSError) as exc:
                why = _reason(exc)[:400]
                if why != self.unread_records:
                    self.say(f"the managed connectors were not read: {why}; the last read stands")
                self.unread_records = why
                return self.managed
            if self.unread_records is not None:
                self.say("the managed connectors are read again")
            self.managed, self.unread_records = found, None
            self.managed_at = self.clock.monotonic()
            return found

    async def _drop(self, project: str, why: str) -> None:
        """A project the records no longer make a connector project, or give no server, as
        a project dropped from the settings at a start (CS-25), but at once: fenced, its
        connector retired and every other sandbox of its deleted by its ID, its slot freed
        once none is left. The worker is not asked for its fence inputs."""
        if not (self.root / project).is_dir():
            return
        held = self.held.get(project)
        records = self._records(project)
        if held is None and project in self.fenced and not records:
            self._release_slot(project)
            return
        if project not in self.dropped:
            self.dropped.add(project)
            self.say(f"project {project} gets no connector: {why}; its connector is retired")
        self.awaiting_slot.discard(project)
        self.tried.pop(project, None)
        if held is not None or project not in self.fenced:
            await self._fence(project)
        if held is not None:
            # Only once fenced: a fence that fails leaves it held, for the next poll's.
            self.held.pop(project, None)
            self._retire(project, held)
        for record, owned in records:
            if record not in self.retiring_held and record not in self.deleting:
                self._delete_later(project, record, owned)
        self._release_slot(project)

    async def _sweep(self, project: str, names: Collection[str]) -> list[tuple[Path, Owned]]:
        """The connector sandboxes the gateway lists with this manager's name scheme and the
        project's labels, its own and ``CLAIMS_LABEL``'s, that none of ``names`` (its
        records) is: such a one came up after its create's record went. Each is recorded
        as mounting the claim its ``CLAIM_LABEL`` names, or either without one, to be
        deleted by its ID; one listed without an ID yet is the next adopt's. A listing the
        manager cannot read skips the sweep, said once for each new reason, and the
        connector is made all the same: the sweep is a backstop, never a precondition."""
        pair = self._pair(project)
        if pair is None:
            return []
        label = claims_label(pair)
        try:
            listed = await self._listed()
        except NotNowError as exc:
            why = error_text(exc)
            if why != self.unlisted:
                self.say(f"the sweep of unrecorded connector sandboxes is skipped: {why}")
            self.unlisted = why
            return []
        self.unlisted = None
        swept: list[tuple[Path, Owned]] = []
        for entry in listed:
            name, identity = entry.get("name"), entry.get("id")
            labels = _labels(entry)
            if (
                not isinstance(name, str)
                or not _CONNECTOR_NAME.fullmatch(name)
                or name in names
                or labels.get(runtime_owner.PROJECT_LABEL) != project
                or labels.get(CLAIMS_LABEL) != label
                or not isinstance(identity, str)
                or not identity
            ):
                continue
            owned = Owned(name, identity)
            suffix = labels.get(CLAIM_LABEL)
            mounts = f"-{suffix}" if isinstance(suffix, str) and suffix in _CLAIMS else ""
            record = private_dir(self.directory(project) / "records") / (
                f"{secrets.token_hex(6)}{mounts}.json"
            )
            FileOwnership(record).write(owned)
            self.say(
                f"project {project}'s connector sandbox {name} has no record: a create of "
                "unknown outcome made it; it is recorded and deleted by its ID"
            )
            swept.append((record, owned))
        return swept

    async def _listed(self) -> list[dict[str, Any]]:
        """Every sandbox the gateway lists, page by page, up to ``MAX_LIST_PAGES`` pages,
        past which what is left is said once and the next adopt's; NotNowError while the
        gateway does not answer, or answers what the manager cannot read."""
        entries: list[dict[str, Any]] = []
        token = ""
        for _ in range(MAX_LIST_PAGES):
            args = ["sandbox", "list", "--page-size", str(LIST_PAGE_SIZE)]
            if token:
                args += ["--page-token", token]
            try:
                document: object = json.loads(await self.cli.run(*args, "-o", "json"))
            except (LauncherError, OSError, ValueError) as exc:
                raise NotNowError(f"the gateway's sandbox listing: {_reason(exc)}") from None
            found = cast(dict[str, object], document) if isinstance(document, dict) else {}
            page, token = found.get("sandboxes"), found.get("next_page_token") or ""
            if not isinstance(page, list) or not isinstance(token, str):
                raise NotNowError("the gateway's sandbox listing is not one the manager reads")
            entries += [
                cast(dict[str, Any], item)
                for item in cast(list[object], page)
                if isinstance(item, dict)
            ]
            if not token:
                self.listing_cut = False
                return entries
        if not self.listing_cut:
            self.say(
                f"the gateway lists more than {MAX_LIST_PAGES * LIST_PAGE_SIZE} sandboxes: "
                "the sweep reads the first of them, and the next adopt the rest as it lists"
            )
        self.listing_cut = True
        return entries

    async def _look(self, name: str) -> dict[str, Any] | None:
        """The gateway's record of ``name``; NotNowError while it does not answer."""
        try:
            return await self.cli.sandbox(name)
        except (LauncherError, OSError, ValueError) as exc:
            raise NotNowError(f"the gateway answers for {name}: {_reason(exc)}") from None

    async def _read(self, project: str) -> RuntimeClassifications | None:
        """The project's fence inputs from the worker, or None, said, when it did not read."""
        servers = sorted(self.managed.projects.get(project, ()) if self.managed else ())
        try:
            answer = await self.read(project, servers)
        except WorkerUnreachableError as exc:
            self.worker_away[project] = f"the worker answers: {error_text(exc)}"
            return None
        except Exception as exc:  # whatever it is: said once, and the next poll reads again
            why = _reason(exc)[:400]
            if self.unread.get(project) != why:
                self.say(f"project {project}'s fence inputs were not read: {why}")
            self.unread[project] = why
            return None
        self.worker_away.pop(project, None)
        self.unread.pop(project, None)
        return answer

    def _records(self, project: str) -> list[tuple[Path, Owned]]:
        try:
            return recorded(self.directory(project))
        except LauncherError as exc:
            self._block(project, error_text(exc))

    def _current(self, project: str) -> CurrentRecord | None:
        try:
            data = read_bounded(self.directory(project) / CURRENT, _CURRENT_BYTES)
            return None if data is None else CurrentRecord.model_validate_json(data)
        except (LauncherError, ValueError):
            return None

    def _block(self, project: str, why: str) -> NoReturn:
        self._block_quietly(project, why)
        raise BlockedError(why)

    def _block_quietly(self, project: str, why: str) -> None:
        self.blocked[project] = why

    # Making a connector: the fence first, then everything that can fail.

    async def _fence(self, project: str) -> None:
        """Fence every connector the project has (CS-29), once the runtime has a record and
        control answers: ``_revoke``."""
        why = self.fence_allowed()
        if why is not None:
            raise NotNowError(why)
        await self._revoke(project)

    async def _revoke(self, project: str) -> None:
        """The project's current record goes and is synced, so that no later manager
        attaches its connector again, then control unregisters the project, so that no
        connector of its takes a new relay, and its runs wait for its connector as for one
        that is down, never told its policy leaves every server out (CS-34)."""
        directory = self.directory(project)
        current = directory / CURRENT
        if current.exists():
            current.unlink()
            _synced(directory)
        await self._unregister(project)

    async def _make(
        self,
        project: str,
        answer: RuntimeClassifications,
        now: MadeFrom,
        old: Held | None,
    ) -> None:
        """After the fence: ``old``, if any, retired at once, which drains it first: fenced,
        it takes no new relay (CS-30), and its claim frees once its sandbox is gone; then
        the project's connector made from ``now``. Meanwhile, and should that fail, the
        project's calls wait for a connector, and fail ``connector_unavailable``, rather
        than going out under looser rules (CS-29). A revision that does not compile gives
        the project no connector; one that leaves every server out has control register it
        with none."""
        if old is not None:
            self._retire(project, old)
        await self._made(project, answer, now)

    async def _made(self, project: str, answer: RuntimeClassifications, now: MadeFrom) -> None:
        managed = self.managed
        if managed is None or not managed.projects.get(project):
            raise NotNowError("the managed records give it no connector now")
        try:
            compiled = await self._thread(compile_fence, self.settings, project, answer, managed)
        except LauncherError as exc:
            # Unregistered, as the fence left it: its runs' calls are connector_unavailable.
            self._none(project, f"its policy revision does not compile: {error_text(exc)}")
            return
        for warning in compiled.egress.warnings():
            self.say(f"project {project}'s connector: {warning}")
        for note in compiled.egress.fence_notes():
            self.say(f"project {project}'s connector: {note}")
        egress, revision = compiled.egress, compiled.fence.policy
        if not egress.servers:
            # Its runs are told its policy leaves them out, and why each (MC-15).
            await self._token(project, (), egress.left_out, revision)
            self._none(project, "its policy leaves every server out")
            return
        why = self.allowed()
        if why is not None:
            raise NotNowError(why)
        pair = self._take_slot(project)
        if pair is None:
            # Every slot is held (MC-28): its servers wait, and its runs are told so.
            waiting = {**egress.left_out, **dict.fromkeys(egress.servers, "awaiting_slot")}
            await self._token(project, (), waiting, revision)
            self.awaiting_slot.add(project)
            self._none(project, "awaiting_slot: every anchor slot is held by another project")
            return
        self.awaiting_slot.discard(project)
        self.wanted.add(project)
        self.no_connector.pop(project, None)
        served = tuple(sorted(egress.servers))
        directory = self.directory(project)
        policy = directory / f"policy-{secrets.token_hex(4)}.yaml"
        write_private(policy, compiled.policy.to_yaml())
        try:
            issued = await self._token(project, served, egress.left_out, revision)
            index, waited = await self._idle_claim(project)
            if waited:
                again = await self._read(project)
                fence = inputs(again) if again is not None else None
                managed = await self._read_managed()
                if (
                    fence is None
                    or managed is None
                    or not managed.projects.get(project)
                    or made_from(self.settings, project, fence, managed).change(now)
                ):
                    raise LauncherError(
                        f"project {project}'s fence inputs changed while its replacement "
                        "waited for an anchor claim: it is made again from them"
                    )
            claim = pair[index]
            # The one place a connector's driver config is made.
            driver = connector_driver_config(self.connectors, pair, claim)
            record = private_dir(directory / "records") / (
                f"{secrets.token_hex(6)}-{_CLAIMS[index]}.json"
            )
            attached = self._providers(project, compiled.egress)
            try:
                owned = await runtime_owner.create_owned(
                    FileOwnership(record),
                    self.cli,
                    image=self.settings.image,
                    policy=policy,
                    timeout=self.settings.start_timeout,
                    driver_config=driver,
                    clock=self.clock,
                    providers=attached,
                    project=project,
                    labels={CLAIMS_LABEL: claims_label(pair), CLAIM_LABEL: _CLAIMS[index]},
                    prefix=runtime_owner.CONNECTOR_PREFIX,
                    subject=f"project {project}'s connector",
                    shielded=True,
                )
            except BaseException:
                if record.exists():
                    self._delete_later(project, record, None)  # whatever the gateway made
                raise
            fresh = Held(
                now,
                claim,
                served,
                connector_settings(self.connectors, project, egress),
                owned,
                record,
                dict(egress.left_out),
                providers=attached,
            )
            try:
                await self._bind(project, owned, compiled)
                self._remember(project, fresh)
                await self._install(project, fresh, issued)
                await self._run(project, fresh)
            except BaseException:
                (directory / CURRENT).unlink(missing_ok=True)
                self._delete_later(project, record, owned)  # the half-made sandbox
                raise
        finally:
            policy.unlink(missing_ok=True)
        self.held[project] = fresh
        self.say(f"project {project}'s connector runs in {owned.name}, mounting {claim}")

    def _none(self, project: str, why: str) -> None:
        """The project's inputs give it no connector."""
        self.wanted.discard(project)
        self.no_connector[project] = why
        self.say(f"project {project} gets no connector: {why}")

    async def _idle_claim(self, project: str) -> tuple[int, bool]:
        """Which of the project's two anchor claims a new sandbox mounts, and whether it was
        waited for: one no record of its names, since a record stays until the gateway
        confirms its sandbox gone. With both named, the replacement waits, within
        ``claim_wait`` seconds, and status says what for."""
        deadline = self.clock.monotonic() + self.claim_wait
        waited = False
        try:
            while True:
                holders = self._holders(project)
                for index in range(len(_CLAIMS)):
                    if not holders[index]:
                        return index, waited
                why = self.allowed()
                if why is not None:
                    raise NotNowError(why)
                if project in self.giving_way:
                    raise LauncherError(
                        "its replacement gave way to the operator's request replace-connector"
                    )
                if all(record in self.kept for found in holders for record in found):
                    raise LauncherError(
                        f"both of project {project}'s anchor claims are mounted by sandboxes "
                        "kept after their deletion's bound: request replace-connector "
                        f"--project {project}, or stop --delete, tries their deletion again"
                    )
                if self.clock.monotonic() >= deadline:
                    raise LauncherError(
                        f"neither of project {project}'s anchor claims came free within "
                        f"{self.claim_wait:g} s: each is mounted by a connector sandbox of its "
                        "not yet deleted"
                    )
                self.waiting[project] = self._waiting_for(project)
                waited = True
                await self.clock.sleep(min(1.0, self.poll))
        finally:
            self.waiting.pop(project, None)

    def _waiting_for(self, project: str) -> str:
        failing = next(
            (
                deletion.error
                for deletion in self.deleting.values()
                if deletion.project == project and deletion.error is not None
            ),
            None,
        )
        if failing is not None:
            return (
                "waiting for an old sandbox's deletion, which the gateway has not confirmed: "
                + failing[:300]
            )
        return (
            "waiting for an anchor claim: both are mounted, by connectors draining or not yet "
            "deleted"
        )

    def _holders(self, project: str) -> list[list[Path]]:
        """The records of the project's sandboxes that may mount each of its anchor claims,
        by index; a record that does not say which may mount either."""
        holders: list[list[Path]] = [[] for _ in _CLAIMS]
        for record, _ in self._records(project):
            index = _claim_index(record)
            for found in range(len(_CLAIMS)) if index is None else (index,):
                holders[found].append(record)
        return holders

    def _providers(self, project: str, egress: direct_mcp.DirectEgress) -> tuple[str, ...]:
        """The providers the connector's endpoints bind that the site names, or the
        registrar made for the project's servers (CS-6, MC-20): the compile left out a
        server whose policy binds any other, so a binding of another is said, and is not
        attached."""
        named = set(attachable(self.managed, project, self.connectors.providers))
        for provider in egress.providers:
            if provider not in named:
                self.say(
                    f"project {project}'s policy binds the provider {provider}, which the "
                    "site does not name: it is not attached"
                )
        return tuple(provider for provider in egress.providers if provider in named)

    def attaching(self, provider: str) -> bool:
        """Whether a connector sandbox this manager records may attach ``provider``
        (MC-45): its held connector or a retiring one that attaches it, or one recorded
        whose making it does not hold (at a start, or in its deletion), or whose providers
        it does not know (a record of before), which may. A record that cannot be read may
        too."""
        for project in self.projects:
            folder = self.root / project
            if not folder.is_dir():
                continue
            try:
                found = recorded(folder)
            except LauncherError:
                return True
            held = self.held.get(project)
            for record, _ in found:
                made = held if held is not None and held.record == record else None
                made = made or self.retiring_held.get(record)
                if made is None or made.providers is None or provider in made.providers:
                    return True
        return False

    async def reattach(self, provider: str) -> None:
        """Each running connector that attaches ``provider``, whichever server it is for,
        attached again after its update, which closed its connections (CS-31): its new
        process takes the new value. One whose providers are not known is attached again
        too; one that does not attach is its recovery's."""
        for project in self.projects:
            async with self.locks[project]:
                held = self.held.get(project)
                if held is None or held.process is None:
                    continue
                if held.providers is not None and provider not in held.providers:
                    continue
                try:
                    await self._attach(project, held)
                except Exception as exc:  # said; its recovery attaches it
                    self.say(f"project {project}'s connector was not attached again after "
                             f"its provider's update: {_reason(exc)}")  # fmt: skip

    def _remember(self, project: str, held: Held) -> None:
        current = CurrentRecord(
            sandbox=held.owned.name,
            made_from=held.made_from,
            claim=held.claim,
            servers=held.servers,
            settings=held.settings,
            left_out=held.left_out,
            providers=held.providers,
        )
        write_private(self.directory(project) / CURRENT, current.model_dump_json() + "\n")

    async def _token(
        self,
        project: str,
        servers: Sequence[str],
        left_out: Mapping[str, str] | None = None,
        policy: str | None = None,
    ) -> ConnectorIssued:
        """Control's next registration of the project with ``servers``, and why each other
        server is left out (MC-15), and its token, under a journaled request: one control
        never answered is asked again (CS-10), one superseded is asked anew once, and one
        answered is marked used at once, so that no later call is given the same token."""
        path = self.directory(project) / CREDENTIALS
        asked = TokenRecord(
            request="0" * 32, servers=tuple(servers), left_out=dict(left_out or {}), policy=policy
        )
        record = self._in_flight(path)
        if (
            record is None
            or record.started
            or not record.registered
            or (record.servers, record.left_out, record.policy)
            != (asked.servers, asked.left_out, asked.policy)
        ):
            record = self._new_token(path, asked)

        def issue(record: TokenRecord) -> ConnectorIssued:
            return self.control.issue_connector(
                record.request, project, record.servers, record.left_out, record.policy
            )

        try:
            issued = await self._thread(issue, record)
        except SupersededError:
            record = self._new_token(path, asked)
            issued = await self._thread(issue, record)
        write_private(path, record.model_copy(update={"started": True}).model_dump_json() + "\n")
        self.fenced.discard(project)
        return issued

    async def _unregister(self, project: str) -> None:
        """Control's unregister of the project, under a journaled request as ``_token``'s:
        its registration and token go at once, and every earlier request of the project is
        superseded, so that no replay or late answer registers a fenced token again."""
        path = self.directory(project) / CREDENTIALS
        record = self._in_flight(path)
        fence = TokenRecord(request="0" * 32, registered=False)
        if record is None or record.started or record.registered:
            record = self._new_token(path, fence)
        try:
            await self._thread(self.control.unregister_connector, record.request, project)
        except SupersededError:
            record = self._new_token(path, fence)
            await self._thread(self.control.unregister_connector, record.request, project)
        write_private(path, record.model_copy(update={"started": True}).model_dump_json() + "\n")
        self.fenced.add(project)

    @staticmethod
    def _in_flight(path: Path) -> TokenRecord | None:
        with contextlib.suppress(LauncherError, ValueError):
            data = read_bounded(path)
            return None if data is None else TokenRecord.model_validate_json(data)
        return None

    @staticmethod
    def _new_token(path: Path, asked: TokenRecord) -> TokenRecord:
        """``asked`` under a new request ID, journaled before control is asked."""
        record = asked.model_copy(update={"request": secrets.token_hex(16)})
        write_private(path, record.model_dump_json() + "\n")
        return record

    async def _bind(self, project: str, owned: Owned, compiled: Compiled) -> None:
        if owned.id is None:
            raise LauncherError(f"project {project}'s connector sandbox {owned.name} has no ID")
        binding = ConnectorBinding(self.api, project, compiled.fence.policy, self.say)
        try:
            await binding.bind(owned.id)
        except WorkerUnreachableError as exc:
            self.worker_away[project] = f"the worker answers: {error_text(exc)}"
            raise NotNowError(self.worker_away[project]) from None

    async def _install(self, project: str, held: Held, issued: ConnectorIssued) -> None:
        """The connector's settings, its token, registered already, and control's CA into
        ``REMOTE`` in its sandbox, made mode 700 first, which does not outlive the
        container: every attach uploads them again."""
        if issued.token is None:
            raise LauncherError(f"control issued no token for project {project}'s connector")
        directory = self.directory(project)
        write_private(directory / SETTINGS, held.settings + "\n")
        with tempfile.TemporaryDirectory(prefix="runtime-manager-") as scratch:
            token = Path(scratch) / TOKEN
            write_private(token, issued.token + "\n")
            await runtime_owner.install(
                self.cli,
                held.owned.name,
                (
                    (directory / SETTINGS, SETTINGS),
                    (token, TOKEN),
                    (self.settings.control_ca_file, CA),
                ),
                private=(TOKEN,),
                remote=REMOTE,
                private_directory=True,
            )

    async def _attach(self, project: str, held: Held) -> None:
        """Run a current connector whose sandbox is still Ready again, with its next token
        issued first (CS-10, CS-31) and everything uploaded again."""
        await self._stop_exec(held)
        issued = await self._token(project, held.servers, held.left_out, held.made_from.policy)
        await self._install(project, held, issued)
        await self._run(project, held)

    async def _run(self, project: str, held: Held) -> None:
        argv = runtime_owner.connector_argv(
            self.cli.cli, held.owned.name, self.settings.python, remote=REMOTE
        )
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, env=dict(self.env), start_new_session=True,
            limit=LINE_BYTES,
        )  # fmt: skip
        held.process = process
        stream = process.stdout
        assert stream is not None  # noqa: S101 - piped above
        lines = Lines(stream)

        def relayed(text: str) -> str:
            # A connector is research-facing: what it writes is its own record, never
            # another service's.
            return relayed_line("connector", text, prefix=f"connector {project}: ")

        async def ready() -> None:
            while (text := await lines.next()) is not None:
                print(relayed(text), flush=True)
                if READY_LINE in text:
                    return
            await process.wait()
            raise LauncherError(
                f"project {project}'s connector ended before it was ready "
                f"(status {process.returncode})"
            )

        try:
            await asyncio.wait_for(ready(), self.settings.start_timeout)
        except TimeoutError:
            await self._stop_exec(held)
            raise LauncherError(f"project {project}'s connector did not become ready") from None
        except BaseException:
            await self._stop_exec(held)
            raise
        held.output = asyncio.create_task(relay(lines, relayed))
        held.instance = self.instance()
        self.replace_failed.pop(project, None)  # it runs: what stopped before is settled

    async def _stop_exec(self, held: Held) -> None:
        """End the connector's exec session; OpenShell then ends its process."""
        process = held.process
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), self.settings.stop_timeout)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        held.process = None
        output, held.output = held.output, None
        if output is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(output), 1)
            output.cancel()
            await asyncio.gather(output, return_exceptions=True)

    # Retiring and deleting.

    def _retire(self, project: str, old: Held) -> None:
        """Delete a replaced connector once its process ends, which control makes it do
        once its relays in flight end (CS-30), and at most ``drain`` seconds from now; the
        deletion is tried again until the gateway confirms it."""

        async def retire() -> None:
            process = old.process
            deadline = self.clock.monotonic() + self.drain
            while process is not None and process.returncode is None:
                if self.clock.monotonic() >= deadline:
                    break
                await self.clock.sleep(min(1.0, self.drain))
            await self._stop_exec(old)
            await self._deleted(project, old.record, old.owned)

        def retired(task: asyncio.Task[None]) -> None:
            self.retiring.discard(task)
            self.retiring_held.pop(old.record, None)

        self.retiring_held[old.record] = old
        task = asyncio.ensure_future(retire())
        self.retiring.add(task)
        task.add_done_callback(retired)

    def _delete_later(self, project: str, record: Path, owned: Owned | None) -> None:
        """Delete a recorded sandbox by its identity in the background, tried again until the
        gateway confirms it gone; its claim is held meanwhile."""
        if record in self.deleting:
            return

        async def deleting() -> None:
            await self._deleted(project, record, owned)

        deletion = Deletion(project, record)
        self.deleting[record] = deletion
        deletion.task = asyncio.ensure_future(deleting())
        deletion.task.add_done_callback(lambda _: self.deleting.pop(record, None))

    async def _deleted(self, project: str, record: Path, owned: Owned | None) -> None:
        """One recorded sandbox deleted by identity and unbound, tried again with backoff
        within ``delete_bound`` seconds while the gateway does not confirm it; then kept,
        and said."""
        deletion = self.deleting.get(record) or Deletion(project, record)
        self.deleting[record] = deletion
        self.kept.pop(record, None)
        deadline = self.clock.monotonic() + self.delete_bound
        if owned is None:
            with contextlib.suppress(KeyError, TypeError, ValueError, OSError):
                owned = FileOwnership(record).read()
        name = owned.name if owned is not None else record.stem
        try:
            while True:
                try:
                    if await self._delete_record(project, record):
                        self.say(f"deleted project {project}'s connector sandbox {name}")
                    return
                except (LauncherError, OSError, ValueError) as exc:
                    deletion.tries += 1
                    deletion.error = error_text(exc)
                    if deletion.tries == 1:
                        self.say(
                            f"project {project}'s connector sandbox {name} is not deleted "
                            f"yet: {deletion.error}; it is tried again"
                        )
                if self.clock.monotonic() >= deadline:
                    self.kept[record] = Kept(project, name, deletion.error or "not confirmed")
                    self.say(
                        f"project {project}'s connector sandbox {name} is kept: "
                        f"{deletion.error}; it holds its anchor claim until the next adopt, "
                        f"request replace-connector --project {project} or stop --delete "
                        "tries again"
                    )
                    return
                delay = self.delete_delays[min(deletion.tries, len(self.delete_delays)) - 1]
                await self.clock.sleep(delay)
        finally:
            if deletion.task is None:
                self.deleting.pop(record, None)

    async def _delete_record(self, project: str, record: Path) -> bool:
        """Delete a recorded sandbox by its identity and unbind it (``runtime_owner``); a
        record whose name the gateway reports absent is cleared, one without an ID only once
        no sandbox can come up under it any more (``_still_coming``)."""
        try:
            owned = FileOwnership(record).read()
        except (KeyError, TypeError, ValueError) as exc:
            raise LauncherError(
                f"the connector record {record.name} cannot be read: {type(exc).__name__}"
            ) from None
        if owned is not None:
            try:
                kept = await _still_coming(record, owned, self.cli, self.create_bound, self.clock)
            except (LauncherError, OSError, ValueError) as exc:
                raise LauncherError(
                    f"the gateway answers for {owned.name}: {_reason(exc)}"
                ) from None
            if kept is not None:
                raise StillComingError(kept)
        deleted = await runtime_owner.delete_recorded(
            FileOwnership(record),
            self.cli,
            timeout=self.settings.stop_timeout,
            clock=self.clock,
            binding=self._unbind_later(project),
            reconcile_absent=True,
            subject=f"project {project}'s connector",
        )
        self.kept.pop(record, None)  # its record is gone
        return deleted

    def _unbind_later(self, project: str) -> JournaledUnbind:
        return JournaledUnbind(self.api, self.directory(project), project, self.say)

    # The operator's requests and the manager's stop.

    async def stop(self) -> None:
        """At the manager's stop: each connector's exec ended, a replaced one's too, its
        sandbox kept (KRB-15); deletions and the operator's replacements under way end,
        later ones are the next start's."""
        retiring = list(self.retiring_held.values())
        for task in list(self.retiring):
            task.cancel()
        deletions = [d.task for d in self.deleting.values() if d.task is not None]
        replacing = list(self.replacing.values())
        for task in (*deletions, *replacing):
            task.cancel()
        await asyncio.gather(*self.retiring, *deletions, *replacing, return_exceptions=True)
        for held in (*self.held.values(), *retiring):
            await self._stop_exec(held)

    async def teardown(self) -> Deleted:
        """The operator's ``request stop --delete``: every connector's exec ended and every
        recorded sandbox, of whichever project, deleted by its identity and unbound; a record
        with no ID whose name the gateway reports absent is cleared, the operator's
        request being the reconciliation, once no sandbox can come up under it any more.
        Control then unregisters each project, so that no token of a connector's stays
        valid. A record that cannot be confirmed gone stays, and is said; the other
        projects' go all the same."""
        await self.stop()
        deleted = Deleted()

        async def one(project: str) -> None:
            async with self.locks[project]:
                # A replacement that ended as the teardown began, a wait for an anchor
                # claim say, may have left its fenced predecessor to a retirement: this
                # deletes it instead.
                await self.stop()
                self.held.pop(project, None)
                uncertain: str | None = None
                try:
                    for record, owned in recorded(self.directory(project)):
                        try:
                            if await self._delete_record(project, record):
                                deleted.names.append(owned.name)
                        except StillComingError as exc:  # kept, and said, blocking nothing
                            deleted.blocked.setdefault(project, error_text(exc))
                    await self._unbind_later(project).retry()
                except (LauncherError, OSError, ValueError) as exc:
                    uncertain = error_text(exc)
                    deleted.blocked.setdefault(project, uncertain)
                try:
                    await self._revoke(project)
                except (LauncherError, OSError, ValueError) as exc:
                    self.say(
                        f"control did not unregister project {project}'s connector: "
                        f"{error_text(exc)}; control's next start does, or the manager's "
                        "next poll once control answers"
                    )
                directory = self.directory(project)
                for name in (CURRENT, CREDENTIALS):
                    (directory / name).unlink(missing_ok=True)
                self._settled(project)
                if uncertain is not None:
                    self.blocked[project] = uncertain

        # Only the projects a connector was ever made or recorded for: the others have none.
        touched = [project for project in self.projects if (self.root / project).is_dir()]
        await asyncio.gather(*(one(project) for project in touched))
        return deleted

    def replace_connector(self, project: str) -> str:
        """The operator's ``request replace-connector --project``, answered at once with what
        it started: a replacement of the project's that waits for an anchor claim gives way,
        and the project's own task (``_replaced``) does the rest, which nothing of the
        runtime's serve loop waits for."""
        if project not in self.locks:
            raise LauncherError(f"the settings name no connector project {project}")
        running = self.replacing.get(project)
        if running is not None and not running.done():
            return f"project {project}'s connector is being replaced at the operator's request"
        self.replace_failed.pop(project, None)
        self.giving_way.add(project)
        self.replacing[project] = asyncio.ensure_future(self._replaced(project))
        return (
            f"project {project}'s connector is replaced: it is fenced, its sandboxes are "
            "deleted by their IDs and it is made again; request status shows how it goes"
        )

    async def _replaced(self, project: str) -> None:
        """``replace-connector``'s work, under the project's lock: the fence first, then the
        project's connector stopped, each recorded sandbox of its deleted by identity and
        unbound (in the background where the gateway does not confirm it at once), and a
        record whose name the gateway reports under another ID dropped, that sandbox left
        alone; its block and its recovery are then cleared, and the poll and the recovery
        make its connector again. Why it stopped, if it did, is said and shown in status."""
        try:
            async with self.locks[project]:
                self.giving_way.discard(project)
                said = await self._replace_now(project)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # said, and shown until the next request
            self.replace_failed[project] = _reason(exc)[:400]
            self.say(
                f"request replace-connector of project {project} stopped: "
                f"{self.replace_failed[project]}; request it again"
            )
            return
        finally:
            self.giving_way.discard(project)
        for line in said:
            self.say(f"project {project}'s connector: {line}")

    async def _replace_now(self, project: str) -> list[str]:
        said: list[str] = []
        held = self.held.pop(project, None)
        if held is not None:
            await self._stop_exec(held)
        await self._revoke(project)
        for record, owned in recorded(self.directory(project)):
            if record in self.retiring_held or record in self.deleting:
                continue
            try:
                found = await self.cli.sandbox(owned.name)
            except (LauncherError, OSError, ValueError) as exc:
                raise LauncherError(
                    f"the gateway answers for {owned.name}: {_reason(exc)}"
                ) from None
            if found is not None and owned.id is not None and found.get("id") != owned.id:
                record.unlink(missing_ok=True)
                said.append(f"dropped the record of {owned.name}, another sandbox's now")
                continue
            try:
                if await self._delete_record(project, record):
                    said.append(f"deleted {owned.name}")
            except (LauncherError, OSError, ValueError) as exc:
                self._delete_later(project, record, owned)  # its claim held meanwhile
                said.append(f"{owned.name} is deleted in the background: {error_text(exc)}")
        self._settled(project)
        return said

    def _settled(self, project: str) -> None:
        """What a teardown or ``replace-connector`` begins anew for a project."""
        self.adopted.discard(project)
        self.blocked.pop(project, None)
        self.tried.pop(project, None)
        self.no_connector.pop(project, None)
        self.waiting.pop(project, None)
        self.replace_failed.pop(project, None)
        self.wanted.add(project)
        self.recovery[project].reset(self.clock)

    def status(self) -> dict[str, str]:
        """Each project's connector, for ``status.json``: running in its sandbox, or under an
        earlier control; blocked, and why; replaced at the operator's request, or why that
        stopped; waiting for an anchor claim or an old sandbox's deletion; no connector, and
        why; given up, and why; waiting for what nothing can be decided without, such as its
        project's first policy revision; recovering, its attempt and why; or not made yet,
        and why. Then each sandbox of the project kept after its deletion's bound, and what
        to do."""
        shown: dict[str, str] = {}
        for project in self.projects:
            if not self._named(project) and not (self.root / project).is_dir():
                continue  # never a connector project of this manager's
            held = self.held.get(project)
            recovery = self.recovery[project]
            why = self.allowed() or self.worker_away.get(project)
            replacing = self.replacing.get(project)
            if project in self.replace_failed:
                text = (
                    f"request replace-connector stopped: {self.replace_failed[project]}; "
                    "request it again"
                )
            elif replacing is not None and not replacing.done():
                text = "replaced at the operator's request"
            elif project in self.blocked:
                text = (
                    f"blocked: {self.blocked[project]}; request replace-connector --project "
                    f"{project} settles it"
                )
            elif project in self.waiting:
                text = self.waiting[project]
            elif not self._named(project) and held is None:
                none = unnamed(self.managed, project) if self.managed else NO_PROJECT
                text = f"no connector: {none}"
            elif project not in self.wanted:
                text = f"no connector: {self.no_connector.get(project, 'its inputs give none')}"
            elif held is not None and held.process is not None and held.process.returncode is None:
                current = self.instance()
                text = (
                    f"attached again in {held.owned.name} shortly: control restarted since it "
                    "was attached"
                    if current is not None and held.instance != current
                    else f"running in {held.owned.name}"
                )
            elif recovery.gave_up:
                text = (
                    f"gave up after {ATTEMPTS} attempts: {recovery.error}; request "
                    f"replace-connector --project {project} tries again"
                )
            elif why is not None:
                text = f"not made: {why}"
            elif recovery.waiting is not None:
                text = f"waiting: {recovery.waiting}" + (
                    f"; {recovery.attempts} of {ATTEMPTS} attempts spent"
                    if recovery.attempts
                    else ""
                )
            elif recovery.attempts:
                text = f"recovering (attempt {recovery.attempts} of {ATTEMPTS})" + (
                    f": {recovery.error}" if recovery.error else ""
                )
            else:
                text = "not made yet"
            kept = [found for found in self.kept.values() if found.project == project]
            if kept:
                text = text[:200] + (
                    f"; kept {', '.join(found.name for found in kept)} after its deletion's "
                    f"bound ({kept[0].error[:120]}), holding an anchor claim: request "
                    f"replace-connector --project {project}, or stop --delete, tries again"
                )
            shown[project] = text[:512]
        return shown
