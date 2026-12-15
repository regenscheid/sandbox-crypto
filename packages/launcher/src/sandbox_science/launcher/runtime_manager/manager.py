# SPDX-License-Identifier: MIT
"""``sandbox-science-runtime-manager serve``: the one owner of the agent runtime's sandbox.

The sandbox's main process is ``sleep infinity``; the manager holds one ``openshell
sandbox exec`` session running the runtime in it (KRB-10). It never creates a sandbox
on its own: the first one comes from the operator's ``request bootstrap`` (KRB-12).

- **Reconnect** (Attach, KRB-13) is automatic at start, for a recorded sandbox that
  the gateway reports under the recorded ID and Ready, and after control restarts,
  seen as a new ``control_instance`` in its health. Each attach journals a fresh
  request ID before asking control for credentials, uploads them with the settings,
  and runs the exec; ready is the runtime's ready line plus ``runtime_ready``.
- A runtime exit under the same control is reattached only with
  ``recover_infrastructure``. A recorded sandbox that is confirmed gone or dead is
  replaced only with it too, after a confirmed identity-checked deletion (KRB-14).
- Every automatic action is journaled pending before any effect, with at most ten
  attempts (``InfrastructureRecovery``); a pending replacement at start, an unknown or
  changed ID, or a foreign name blocks every automatic action until an operator request
  about the runtime (``bootstrap``, ``replace``, ``forget`` or ``stop``) succeeds (KRB-16,
  KRB-17); one about the connectors or their provider leaves the journal as it is. A
  pending reattach is retried: it deletes and creates nothing, and control revokes the
  previous token at each issue.
- An operator request that created a sandbox but could not attach the runtime leaves
  the attach to the serve loop, under the same journal.
- The gateway is waited for, never a reason to exit: while ``openshell sandbox get``
  gets no answer from it, no automatic action starts and none of the ten attempts is
  used; it is asked again after 5 s, doubling to at most 60 s, without limit.
- ``status.json``'s note says what needs attention now, with its kind and since when,
  and is cleared when that ends (control or the gateway answers again, an action
  succeeds after a failed one). A create the gateway rolled back is marked on the
  record; ``request bootstrap`` clears such a record once the gateway confirms the
  name absent, as ``forget`` would.
- SIGTERM ends the exec session and exits; nothing is deleted (KRB-15).
- One ``serve`` per state directory: it holds ``serve.lock`` while it runs.
- With ``volumes`` in its settings, every create is preceded by a check that its volume has
  room, which may delete old runtime volumes first or refuse the create before anything is
  stopped, and the runtime it makes is followed, once it runs, by the deletion of all but
  the newest previous runtime volumes; a look every ``volumes_interval`` counts the room
  that is left (``volumes``).
- With ``connectors`` in its settings, it also owns a connector sandbox for each project
  named there, made without an operator command while the runtime has a record and kept
  as ``connectors`` says; ``request stop --delete`` deletes them too, and replacing the
  runtime leaves them alone. The runtime's sandbox then has no MCP egress, provider,
  project label or binding, and its deletion removes the binding an earlier one of the
  direct path kept.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import re
import secrets
import signal
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final, Literal, NoReturn, cast

import yaml

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.contracts.logs import json_line, log_format, relayed_line
from sandbox_science.launcher import runtime_owner
from sandbox_science.launcher.config import LauncherError, error_text
from sandbox_science.launcher.direct_mcp import DirectEgress, merged
from sandbox_science.launcher.infrastructure import InfrastructureRecovery, RecoveryState
from sandbox_science.launcher.mcp import DEAD_PHASES, OpenShell, SandboxMissingError
from sandbox_science.launcher.oauth_registrar import MEMORY as OAUTH_MEMORY
from sandbox_science.launcher.oauth_registrar import OAuthRegistrar
from sandbox_science.launcher.registrar import Registrar
from sandbox_science.launcher.runtime_binding import BindingApi, WorkerBinding
from sandbox_science.launcher.runtime_owner import CreateRolledBackError, Owned
from sandbox_science.launcher.sandboxes import WorkerApi
from sandbox_science.launcher.state import private_dir, write_private
from sandbox_science.policy.openshell import compile_orchestrator

from .auth import AuthSandboxes
from .cluster import MAX_ITEMS, PAGE, Cluster, KubernetesApi
from .connectors import (
    DELETE_BOUND,
    DELETE_DELAYS,
    DRAIN,
    FENCE_POLL,
    ConnectorSandboxes,
    delete_unnamed,
    prune,
)
from .control import ControlClient, ControlError, Issued, OccupiedError, SupersededError
from .fence import Reader, compile_egress, worker_reader
from .fetches import FetchSandboxes
from .lines import LINE_BYTES, Lines, relay
from .records import (
    PROVIDER_DIRECTORY,
    PROVIDER_REFRESH,
    PROVIDER_REFRESHED,
    CredentialsRecord,
    ManagerOwnership,
    ManagerRequest,
    NoteKind,
    Placement,
    Result,
    RuntimeHistory,
    Status,
    VolumeReport,
    read_bounded,
)
from .settings import RuntimeManagerSettings
from .volumes import (
    PASS_BOUND,
    ROOM_POLL,
    ROOM_WAIT,
    WAITING_RETRY,
    RoomError,
    RuntimeVolumes,
    attention,
    needs_room,
    refusal,
    short,
)

_CLAIMED = "request.claimed.json"
"""``request.json`` once the serving process has taken it."""
NAME = re.compile(r"ss-orch-[0-9a-f]{10}")
"""The only sandbox names the manager acts on (KRB-3)."""
READY_LINE = "confined agent runtime ready"
_CLI_CALL = 120.0
"""``OpenShell.run``'s own bound on one CLI call, which no setting changes."""
_CONTROL_CALL = 10.0
"""``ControlClient``'s bound on one call to control."""
_GATEWAY_CALL = 30.0
"""The bound on one look at the gateway (``RuntimeManager._gateway``)."""
_CLUSTER_CALL = 10.0
"""``KubernetesApi``'s bound on one call to the Kubernetes API."""
_PROBE = "ss-orch-gateway-probe"
"""The name the gateway is asked about when none is recorded: one ``NAME`` never
matches, so its answer is only ever a sign of life."""
_PRIORITY: tuple[NoteKind, ...] = (
    "blocked",
    "gateway_unreachable",
    "control_unreachable",
    "action_failed",
    "connector_waiting",
    "replacing",
    "volumes",
)
"""Which note ``status.json`` shows when several conditions hold at once."""


CONNECTOR_REQUESTS: Final = ("refresh-provider", "replace-connector")
"""The operator's requests about the connectors or their provider, not the runtime: they
leave the runtime's recovery journal and its notes as they are."""


def request_deadline(settings: RuntimeManagerSettings) -> float:
    """How long an operator's request may take at most: a replace, the longest one,
    with each step at its bound, and a first reconcile before it, with a margin."""
    stop, start = settings.stop_timeout, settings.start_timeout
    stop_exec = stop + 1  # terminate, then the relay's last second
    delete = 3 * _CLI_CALL + stop  # look up, delete, then poll until confirmed
    drain = stop + 2  # the drain wait and its last check
    create = 3 * _CLI_CALL + 2 * start  # look up, create, then poll until Ready
    attach = 3 * _CONTROL_CALL + stop + 6 * _CLI_CALL + start  # credentials, upload, exec
    replace = stop_exec + delete + drain + create + attach
    reconcile = stop_exec + 2 * _CLI_CALL + attach  # an automatic attempt under way
    # A teardown deletes the connector sandboxes too, every project's at once, each after an
    # attempt of its under way, at most three records, then has control unregister it; one
    # that waits for an anchor claim stops waiting within a second. Those of projects the
    # settings no longer name go within three deletions' bound, after the start's pass ends.
    connectors = (
        1 + stop_exec + create + attach + 3 * delete + 2 * _CONTROL_CALL + 3 * delete
        if settings.connectors is not None
        else 0
    )
    # Room before the create (a look, the retention, the wait and its last look) and the
    # retention after it, each confirming the runtime's sandbox with the gateway first; a
    # look's last list may page past its bound.
    look = PASS_BOUND + (MAX_ITEMS // PAGE) * _CLUSTER_CALL
    volumes = 4 * look + ROOM_WAIT + 2 * _CLI_CALL if settings.volumes is not None else 0
    return replace + reconcile + volumes + connectors + _GATEWAY_CALL + 30


def say(text: str) -> None:
    """One line of the manager's own log: as written, or, with ``SS_LOG_FORMAT=json``, a JSON
    record of the ``runtime-manager`` service."""
    print(json_line("runtime-manager", text) if log_format() == "json" else text, flush=True)


def _mcp_endpoints(policy: object) -> bool:
    """Whether a sandbox's policy, as the gateway reports it (YAML text or its JSON form),
    has an MCP endpoint: a ``protocol: mcp`` one, or a network policy the direct path
    compiles (``mcp-<server>``)."""
    if isinstance(policy, str):
        try:
            policy = yaml.safe_load(policy)
        except yaml.YAMLError:
            return "mcp-" in policy
    if not isinstance(policy, dict):
        return False
    networks = cast(dict[str, object], policy).get("network_policies")
    if not isinstance(networks, dict):
        return False
    for key, network in cast(dict[str, object], networks).items():
        if key.startswith("mcp-"):
            return True
        endpoints = (
            cast(dict[str, object], network).get("endpoints") if isinstance(network, dict) else None
        )
        for endpoint in cast(list[object], endpoints) if isinstance(endpoints, list) else ():
            if (
                isinstance(endpoint, dict)
                and cast(dict[str, object], endpoint).get("protocol") == "mcp"
            ):
                return True
    return False


NOTE_EVENT = "runtime_manager_note"
"""The log event of a condition that needs attention (``status.json``'s note), which the
rendered Loki alerts read (docs/KUBERNETES-BUNDLE.md, "Alert rules")."""
NOTE_REPEAT = 300.0
"""Seconds between a held condition's log records: logged when it starts, then again every
five minutes while it holds, so an alert can tell one that lasts from one that passed."""


def say_note(kind: NoteKind, text: str, since: datetime) -> None:
    """A note's record: ``event: runtime_manager_note`` with its ``kind`` and ``since`` in
    JSON, or a plain line."""
    if log_format() == "json":
        line = json_line(
            "runtime-manager",
            text,
            level="warning",
            event=NOTE_EVENT,
            kind=kind,
            since=since.isoformat(),
        )
    else:
        line = f"note {kind} since {since.isoformat()}: {text}"
    print(line, flush=True)


class BlockedError(LauncherError):
    """An automatic action found what only an operator may settle."""


@dataclass(frozen=True)
class _Note:
    kind: NoteKind
    text: str
    since: datetime


def _ours(owned: Owned) -> None:
    if not NAME.fullmatch(owned.name):
        raise LauncherError("the recorded sandbox name is not one the runtime manager makes")


RUNTIME_MCP = "runtime-mcp.json"
"""The direct path's servers and tool admissions as the recorded sandbox's fence was
compiled, which each attach gives the runtime (``runtime.json``'s ``mcp``)."""
MAX_RUNTIME_MCP = 1024 * 1024


class RuntimeManager:
    """One serving manager: its record, its exec session and its recovery journal."""

    def __init__(
        self,
        settings: RuntimeManagerSettings,
        *,
        cli: OpenShell | None = None,
        control: ControlClient | None = None,
        binding: runtime_owner.Binding | None = None,
        classifications: Reader | None = None,
        cluster: Cluster | None = None,
        connector_api: BindingApi | None = None,
        clock: Clock = SYSTEM_CLOCK,
        poll: float = 1.0,
        health_interval: float = 5.0,
        steady: float = 60.0,
        delays: tuple[float, ...] = (2, 4, 8, 16, 32, 60),
        gateway_backoff: tuple[float, float] = (5.0, 60.0),
        gateway_interval: float = 60.0,
        volumes_interval: float = 600.0,
        room_wait: float = ROOM_WAIT,
        room_poll: float = ROOM_POLL,
        connector_poll: float = FENCE_POLL,
        connector_drain: float = DRAIN,
        connector_claim_wait: float | None = None,
        connector_delete_delays: tuple[float, ...] = DELETE_DELAYS,
        connector_delete_bound: float = DELETE_BOUND,
    ) -> None:
        self.settings = settings
        self.root = private_dir(settings.state_dir)
        self.models = settings.models()
        self.cli = cli or OpenShell.at(settings.openshell.cli, settings.openshell.env)
        self.control = control or ControlClient(
            settings.manager_url,
            ca_file=settings.control_ca_file,
            token_file=settings.manager_token_file,
        )
        self.binding = binding or self._worker_binding(settings)
        self.classifications = classifications or worker_reader(settings)
        """Reads the project's classification revisions in force for the fence (``fence``)."""
        link = settings.worker
        self.connector_threads = (
            ThreadPoolExecutor(max_workers=8, thread_name_prefix="connectors")
            if settings.connectors is not None
            else None
        )
        """The connectors' worker, control and compile calls, apart from the runtime's: with
        ``connectors`` alone, and shut down when the manager stops."""
        made = (
            WorkerApi(link.url, link.token_file, link.ca_file, executor=self.connector_threads)
            if link is not None and connector_api is None
            else None
        )
        api = connector_api or made
        self.connector_api = api
        """What unbinds connector sandboxes, those of projects no longer named included."""
        read = made.runtime_classifications if made is not None else self.classifications
        self.connectors = (
            ConnectorSandboxes(
                settings,
                cli=self.cli,
                env=self.cli.env,
                control=self.control,
                api=api,
                read=read,
                clock=clock,
                poll=connector_poll,
                drain=connector_drain,
                claim_wait=connector_claim_wait,
                steady=steady,
                delays=delays,
                delete_delays=connector_delete_delays,
                delete_bound=connector_delete_bound,
                executor=self.connector_threads,
                say=say,
                note=self._connector_note,
            )
            if settings.connectors is not None and api is not None and read is not None
            else None
        )
        """Each connector project's connector sandbox, with ``connectors`` (``connectors``)."""
        helpers = asyncio.Lock()
        """Held while a helper sandbox lives: fetch and auth sandboxes share one claim."""
        self.fetches = (
            FetchSandboxes(
                settings, cli=self.cli, control=self.control, api=api, read=read,
                clock=clock, poll=connector_poll, say=say, lock=helpers,
            )
            if settings.fetches is not None and api is not None and read is not None
            else None
        )  # fmt: skip
        """The managed skill sources' fetch sandboxes, with ``fetches`` (``fetches``)."""
        key = settings.connectors.sealing_key_file if settings.connectors is not None else None
        self.registrar = (
            Registrar(
                key_file=key,
                cli=self.cli,
                attachable=settings.connectors.providers,
                read=self.control.credentials,
                report=self.control.credential_report,
                attaching=self.connectors.attaching,
                reattach=self.connectors.reattach,
                memory=self.root / "registrar-writes.json",
                say=say,
                clock=clock,
                poll=connector_poll,
            )
            if key is not None and self.connectors is not None and settings.connectors
            else None
        )
        """The registrar of the managed servers' credentials, with the sealing key (MC-20)."""
        auth = (
            AuthSandboxes(
                settings, cli=self.cli, api=api, read=read, lock=helpers, clock=clock, say=say
            )
            if settings.fetches is not None and api is not None and read is not None
            else None
        )
        self.oauth = (
            OAuthRegistrar(
                key_file=key,
                cli=self.cli,
                control=self.control,
                reattach=self.connectors.reattach,
                memory=self.root / OAUTH_MEMORY,
                helpers=auth,
                sandboxed=True,
                say=say,
                clock=clock,
                poll=connector_poll,
            )
            if key is not None and self.connectors is not None and settings.connectors
            else None
        )
        """The registrar of the managed oauth servers' connections, its auth jobs in auth
        sandboxes (MC-52), with the sealing key and the fetches' helper sandboxes."""
        self.connector_delete_delays = connector_delete_delays
        self.connector_delete_bound = connector_delete_bound
        self._pruning: asyncio.Task[None] | None = None
        """The start's pass over the projects the settings no longer name (``_prune``)."""
        self._control_instance: str | None = None
        """Control's instance as its health last named it."""
        self._tearing = False
        """A teardown is under way: no connector is made meanwhile."""
        self.clock, self.poll = clock, poll
        self.health_interval, self.steady = health_interval, steady
        self.gateway_backoff, self.gateway_interval = gateway_backoff, gateway_interval
        self.history = RuntimeHistory(self.root / "runtimes.json", clock, warn=say)
        self.ownership = ManagerOwnership(self.root / "sandbox.json", self.history)
        self.instance = "instance-" + secrets.token_hex(16)
        configured = settings.volumes
        self.volumes = (
            RuntimeVolumes(
                configured,
                settings.runtime,
                self.root,
                self.history,
                cluster
                or KubernetesApi(
                    configured.api_url,
                    token_file=configured.token_file,
                    ca_file=configured.ca_file,
                    timeout=_CLUSTER_CALL,
                ),
                by=f"runtime-manager {self.instance}",
                clock=clock,
                say=say,
            )
            if configured is not None
            else None
        )
        """The runtime's workspace volumes, with ``volumes`` in the settings."""
        self.volumes_interval = volumes_interval
        self.room_wait, self.room_poll = room_wait, room_poll
        self._volumes_next = 0.0
        """When the next look at the runtime's volumes is due (monotonic)."""
        self.stopping = asyncio.Event()
        self.requested = asyncio.Event()
        self.recovery = InfrastructureRecovery(
            self.root / "infrastructure-recovery.json",
            enabled=True,
            alive=self.alive,
            replace=self._automatic,
            stopping=self.stopping,
            clock=clock,
            steady=steady,
            delays=delays,
            retryable=True,
            say=say,  # a record of the manager's, like its other lines
        )
        self.process: asyncio.subprocess.Process | None = None
        self.attached: str | None = None
        """The control instance the running runtime was attached under."""
        self._notes: dict[str, _Note] = {}
        """What needs attention now, by its source; ``status.json`` shows one."""
        self._note_logged: dict[str, float] = {}
        """When each source's note was last logged (monotonic), for ``NOTE_REPEAT``."""
        self._output: asyncio.Task[None] | None = None
        self._exited = False
        self._control_up = False
        self._gateway_up = False
        self._gateway_due = 0.0
        self._gateway_delay: float | None = None
        self._wanted = False
        self._blocking: str | None = None
        self._next_health = 0.0
        self._alive_since: float | None = None
        self._shown = ""
        self._created = False
        """An operator request created a sandbox, so its attach is the serve loop's."""

    def alive(self) -> bool | None:
        """Whether the exec session runs (True), has ended (False) or is not held (None)."""
        return None if self.process is None else self.process.returncode is None

    def _noted(self, source: str, kind: NoteKind, text: str) -> None:
        """Note a condition from ``source``; one that goes on keeps its since time."""
        found = self._notes.get(source)
        held = found is not None and found.kind == kind
        since = found.since if held and found is not None else self.clock.now()
        self._notes[source] = _Note(kind, text[:512], since)
        now = self.clock.monotonic()
        logged = self._note_logged.get(source)
        if not held or logged is None or now - logged >= NOTE_REPEAT:
            self._note_logged[source] = now
            say_note(kind, text[:512], since)

    def _repeat(self) -> None:
        """Log again each logged note that still holds once ``NOTE_REPEAT`` has passed,
        noted again or not since (a runtime that exited is noted once)."""
        now = self.clock.monotonic()
        for source, note in self._notes.items():
            logged = self._note_logged.get(source)
            if logged is not None and now - logged >= NOTE_REPEAT:
                self._note_logged[source] = now
                say_note(note.kind, note.text, note.since)

    def _cleared(self, *sources: str) -> None:
        for source in sources:
            self._notes.pop(source, None)
            self._note_logged.pop(source, None)

    def _connector_note(self, project: str, why: str | None) -> None:
        """A project's connector waits for the worker's side alone (``connector_waiting``),
        or no longer does (None): noted as the runtime's conditions are, so that the alert
        on the manager's notes fires once the wait lasts (CS-31)."""
        source = f"connector-wait:{project}"
        if why is None:
            self._cleared(source)
            return
        self._noted(
            source,
            "connector_waiting",
            f"project {project}'s connector waits: {why}; no attempt is spent meanwhile",
        )

    def _attachable(self) -> bool:
        """A sandbox is recorded that an automatic action may attach: not one whose
        create the gateway rolled back, which waits for the operator's bootstrap."""
        return self.ownership.read() is not None and self.ownership.rolled_back() is None

    async def run(self) -> None:
        """Serve until ``stopping`` is set, then end the exec sessions; never delete."""
        self._wanted = self._attachable()
        try:
            self.history.start(self.ownership.read())  # the record made before the history
        except (LauncherError, ValueError) as exc:
            say(f"warning: {error_text(exc)}; runtimes are not recorded until it is mended")
        (self.root / _CLAIMED).unlink(missing_ok=True)  # a dead process's request
        if self.settings.connectors is not None:
            self._provider_directory()
        self._status("starting")  # names this process before the first reconcile
        serving = asyncio.create_task(self._serve())
        stopped = asyncio.create_task(self.stopping.wait())
        tasks: list[asyncio.Task[object]] = [serving, stopped]
        if self.connectors is not None:
            tasks.append(
                asyncio.create_task(
                    self.connectors.keep(
                        self.stopping,
                        allowed=self._connectors_not_now,
                        fence_allowed=self._fence_not_now,
                        instance=lambda: self._control_instance,
                    )
                )
            )
        if self.fetches is not None:
            tasks.append(asyncio.create_task(self.fetches.keep(self.stopping)))
        if self.registrar is not None:
            tasks.append(asyncio.create_task(self.registrar.keep(self.stopping)))
        if self.oauth is not None:
            tasks.append(asyncio.create_task(self.oauth.keep(self.stopping)))
        # Beside the serve loop, never its end when it is done; a teardown takes it over.
        self._pruning = (
            asyncio.create_task(self._prune()) if (self.root / "connectors").is_dir() else None
        )
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task is not stopped:
                    await task
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._stop_pruning()
            await self._stop_exec()
            if self.connectors is not None:
                await self.connectors.stop()
            if self.connector_threads is not None:
                # Queued calls are dropped; one under way ends within its own bound.
                self.connector_threads.shutdown(wait=False, cancel_futures=True)
            self._status()
            say("runtime manager stopped; the runtime sandbox is kept")

    def _provider_directory(self) -> None:
        """The directory of ``request refresh-provider``'s marker, the one of the state
        directory the registering init container mounts, made before the Pod's next start
        asks for it; and what that init container answered at this start."""
        try:
            directory = private_dir(self.root / PROVIDER_DIRECTORY)
        except (LauncherError, OSError) as exc:
            say(f"warning: request refresh-provider cannot leave its marker: {error_text(exc)}")
            return
        if (directory / PROVIDER_REFRESHED).exists():
            say("the MCP provider was updated at this start: every sandbox it is attached to "
                "is attached again")  # fmt: skip
            (directory / PROVIDER_REFRESHED).unlink(missing_ok=True)

    async def _prune(self) -> None:
        """The connector sandboxes recorded for projects the settings no longer name, every
        one without ``connectors``, deleted by identity and unbound, tried again with backoff."""
        named = tuple(self.settings.connectors.projects) if self.settings.connectors else ()
        with contextlib.suppress(asyncio.CancelledError):
            await prune(
                self.root / "connectors",
                named,
                self.cli,
                self.connector_api,
                stopping=self.stopping,
                timeout=self.settings.stop_timeout,
                create_bound=self.settings.start_timeout,
                clock=self.clock,
                delays=self.connector_delete_delays,
                bound=self.connector_delete_bound,
                say=say,
            )

    async def _stop_pruning(self) -> None:
        """The start's pass over the projects the settings no longer name ended, so that a
        teardown's pass is the one owner of their records' deletion."""
        pruning, self._pruning = self._pruning, None
        if pruning is not None:
            pruning.cancel()
            await asyncio.gather(pruning, return_exceptions=True)

    def _connectors_not_now(self) -> str | None:
        """Why connector sandboxes may not be made now, or None: they may while the runtime
        has a record of a sandbox the gateway gave an ID and did not roll back, control and
        the gateway answer, and no teardown is under way (CS-25)."""
        why = self._fence_not_now()
        if why is not None:
            return why
        if not self._gateway_up:
            return "the gateway does not answer"
        return None

    def _fence_not_now(self) -> str | None:
        """Why a connector cannot be fenced now, or None: a fence needs the runtime's record
        and control alone, so that a new revision fences while the gateway is away."""
        if self._tearing:
            return "a teardown is under way"
        owned = self.ownership.read()
        if owned is None or owned.id is None:
            return "the runtime has no sandbox recorded"
        if self.ownership.rolled_back() is not None:
            return "the gateway rolled the runtime sandbox's creation back"
        if not self._control_up:
            return "control does not answer"
        return None

    async def _serve(self) -> None:
        while True:
            if self.requested.is_set() or (self.root / "request.json").exists():
                self.requested.clear()
                await self._answer()
            await self._observe()
            gateway = await self._gateway()
            state = self.recovery.state
            if (
                self._wanted
                and self._control_up
                and gateway
                and not state.blocked
                and self.clock.now().timestamp() >= state.retry_after
            ):
                self._blocking = None
                await self.recovery.replace()
                if self._blocking is not None:
                    self.recovery.save(
                        self.recovery.state.model_copy(
                            update={"blocked": True, "error": self._blocking}
                        )
                    )
                self._wanted = self.alive() is not True and self._attachable()
            await self._look()
            self._steady()
            self._status()
            await wait_or_sleep(self.clock, self.requested, self.poll)

    async def _observe(self) -> None:
        """Notice the exec's end and control's restarts, and decide what is wanted."""
        if self.process is not None and self.process.returncode is not None:
            say(f"runtime exec ended with status {self.process.returncode}")
            await self._stop_exec()
            self._exited = True
        now = self.clock.monotonic()
        if now < self._next_health and not (self._exited or self._wanted):
            return
        self._next_health = now + self.health_interval
        try:
            health = await asyncio.to_thread(self.control.health)
        except LauncherError as exc:
            self._control_up = False
            self._noted("control", "control_unreachable", error_text(exc))
            return
        self._control_up = True
        self._control_instance = health.control_instance
        self._cleared("control")
        if self.attached is not None and health.control_instance != self.attached:
            say("control restarted; reconnecting the runtime to its sandbox")
            await self._stop_exec()
            self.attached, self._exited = None, False
            self._wanted = self._attachable()
        elif self._exited:
            self._exited = False
            if self.settings.recover_infrastructure:
                self._wanted = True
            else:
                self._noted(
                    "exited",
                    "blocked",
                    "the runtime exited under the same control; recover_infrastructure is "
                    "off (request replace, or a control restart, starts it again)",
                )

    async def _gateway(self) -> bool:
        """Whether the OpenShell gateway answers, asked when due: every
        ``gateway_interval`` while it does, else after a backoff from
        ``gateway_backoff``'s first value doubling to its second, without limit. Any
        answer counts, the gateway's NotFound too; a failure is noted, never fatal."""
        now = self.clock.monotonic()
        if now < self._gateway_due:
            return self._gateway_up
        owned = self.ownership.read()
        name = owned.name if owned is not None and NAME.fullmatch(owned.name) else _PROBE
        try:
            await self.cli.run("sandbox", "get", name, "-o", "json", timeout=_GATEWAY_CALL)
        except SandboxMissingError:
            pass
        except (LauncherError, OSError, ValueError) as exc:
            first, cap = self.gateway_backoff
            delay = first if self._gateway_delay is None else min(2 * self._gateway_delay, cap)
            if self._gateway_up or self._gateway_delay is None:
                say(f"the OpenShell gateway does not answer; waiting for it ({error_text(exc)})")
            self._gateway_up, self._gateway_delay = False, delay
            self._gateway_due = self.clock.monotonic() + delay
            self._noted(
                "gateway", "gateway_unreachable", "the OpenShell gateway is unreachable: "
                + error_text(exc),
            )  # fmt: skip
            return False
        if not self._gateway_up and self._gateway_delay is not None:
            say("the OpenShell gateway answers again")
        self._gateway_up, self._gateway_delay = True, None
        self._gateway_due = self.clock.monotonic() + self.gateway_interval
        self._cleared("gateway")
        return True

    def _recheck_gateway(self) -> None:
        """Ask the gateway again before the next automatic action: a failure may have
        been the gateway's."""
        self._gateway_due = 0.0

    def _steady(self) -> None:
        if self.alive() is not True:
            self._alive_since = None
            return
        now = self.clock.monotonic()
        if self._alive_since is None:
            self._alive_since = now
        state = self.recovery.state
        if state.attempts and not state.blocked and now - self._alive_since >= self.steady:
            self.recovery.save(RecoveryState())

    def _block(self, reason: str) -> NoReturn:
        self._blocking = reason
        raise BlockedError(reason)

    async def _automatic(self) -> None:
        """``_recover`` under the journal, its outcome noted: a failure until an action
        succeeds."""
        try:
            await self._recover()
        except (LauncherError, OSError, ValueError) as exc:
            self._noted("action", "action_failed", "automatic action failed: " + error_text(exc))
            self._recheck_gateway()
            raise
        if self.alive():
            self._cleared("action", "request")

    async def _recover(self) -> None:
        """One automatic action, under the recovery journal: attach, or with the opt-in
        replace a sandbox confirmed gone or dead."""
        owned = self.ownership.read()
        if owned is None:
            return
        if not NAME.fullmatch(owned.name):
            self._block("the recorded sandbox name is not one the runtime manager makes")
        if self.ownership.rolled_back() is not None:
            self._block("the gateway rolled back the runtime sandbox's creation; request bootstrap")
        if owned.id is None:
            self._block("the runtime sandbox's creation outcome is unknown; request replace")
        found = await self.cli.sandbox(owned.name)
        if found is not None and found.get("id") != owned.id:
            self._block("the runtime sandbox's identity changed; automatic action refused")
        phase = found.get("phase") if found is not None else None
        if phase == "Ready" and found is not None:
            leftover = self._direct_leftover(owned, found)
            if leftover is not None:
                # Beside connector sandboxes the runtime holds no MCP egress or provider
                # (CS-8): one the direct path made is replaced, as a request replace does.
                text = (
                    f"the runtime sandbox {owned.name} was made for the direct MCP path "
                    f"({leftover}); beside connector sandboxes it is replaced"
                )
                say(text)
                self._noted("runtime", "replacing", text)
                self.recovery.irreversible()
                await self._replace(self.settings.driver_config())
                self._cleared("runtime")
                return
            await self._attach(owned)
            return
        if found is not None and phase not in DEAD_PHASES:
            raise LauncherError(f"the runtime sandbox is {phase}, not Ready")
        if not self.settings.recover_infrastructure:
            self._block(
                "the runtime sandbox is gone or dead; replacing it needs "
                "recover_infrastructure or request replace"
            )
        placement = self.ownership.placement()
        recorded = placement.driver_config if placement is not None else None
        self.recovery.irreversible()  # a deletion and a creation are never replayed
        await self._replace(recorded or self.settings.driver_config())

    def _direct_leftover(self, owned: Owned, found: dict[str, object]) -> str | None:
        """With ``connectors``, what a Ready runtime sandbox holds of the direct path, as the
        gateway reports it and as the manager recorded it: providers, a project label, MCP
        endpoints, or the direct path's record of its tool admission; None for none."""
        if self.settings.connectors is None:
            return None
        held: list[str] = []
        providers = found.get("providers")
        if isinstance(providers, list) and providers:
            held.append(
                "providers " + ", ".join(str(item) for item in cast(list[object], providers))
            )
        labels = found.get("labels")
        if isinstance(labels, dict) and runtime_owner.PROJECT_LABEL in labels:
            held.append("a project label")
        if _mcp_endpoints(found.get("policy")):
            held.append("MCP endpoints")
        data = read_bounded(self.root / RUNTIME_MCP, MAX_RUNTIME_MCP)
        with contextlib.suppress(ValueError):
            record: object = json.loads(data) if data is not None else None
            if (
                isinstance(record, dict)
                and cast(dict[str, object], record).get("sandbox") == owned.name
            ):
                held.append("the direct path's record of its tools")
        return ", ".join(held) or None

    async def _attach(self, owned: Owned) -> None:
        """Start the runtime in the recorded sandbox with fresh credentials (KRB-13)."""
        await self._stop_exec()
        instance = (await asyncio.to_thread(self.control.health)).control_instance
        if instance is None:
            raise ControlError("control's health names no control_instance")
        issued = await self._credentials()
        settings = self.root / "runtime.json"
        mcp = await self._runtime_mcp(owned)
        write_private(settings, self.settings.runtime_json(self.models, issued.generation, mcp))
        with tempfile.TemporaryDirectory(prefix="runtime-manager-") as scratch:
            token = Path(scratch) / "runtime.token"
            write_private(token, issued.token + "\n")
            await runtime_owner.install(
                self.cli,
                owned.name,
                (
                    (token, "runtime.token"),
                    (self.settings.model_key_file, "model.key"),
                    (self.settings.control_ca_file, "control-ca.crt"),
                    (settings, "runtime.json"),
                ),
                private=("runtime.token", "model.key"),
            )
        record = self._credentials_record()
        if record is not None:
            self._journal(record.model_copy(update={"started": True}))
        await self._exec(owned.name)
        self.attached, self._exited = instance, False
        self._cleared("exited", "action", "request")
        say(f"runtime attached in {owned.name} ({issued.generation})")

    async def _runtime_mcp(self, owned: Owned) -> dict[str, object] | None:
        """The direct path's servers as this sandbox's fence was compiled at its creation.
        None is recorded for it when an earlier manager made it, or when the manager
        stopped between its creation and the record: the checked-in classification is
        compiled again then, which the fence of a sandbox made from the site's files had.
        The record only narrows what the model is offered; the fence and the middleware
        decide every call whatever it says."""
        if self.settings.mcp is None:
            return None
        data = read_bounded(self.root / RUNTIME_MCP, MAX_RUNTIME_MCP)
        found: object = None
        if data is not None:
            try:
                found = json.loads(data)
            except ValueError:
                found = None
        if isinstance(found, dict):
            record = cast(dict[str, object], found)
            mcp = record.get("mcp")
            if record.get("sandbox") == owned.name and isinstance(mcp, dict):
                return cast(dict[str, object], mcp)
        say(f"no tool admission is recorded for {owned.name}; the checked-in one is offered")
        egress = await compile_egress(self.settings, None, say, revisions=False)
        if egress is None:
            return None
        record = {"sandbox": owned.name, "mcp": egress.runtime()}
        write_private(self.root / RUNTIME_MCP, json.dumps(record) + "\n")
        return egress.runtime()

    def _credentials_record(self) -> CredentialsRecord | None:
        data = read_bounded(self.root / "credentials.json")
        return None if data is None else CredentialsRecord.model_validate_json(data)

    def _journal(self, record: CredentialsRecord) -> None:
        write_private(self.root / "credentials.json", record.model_dump_json() + "\n")

    def _new_request(self) -> CredentialsRecord:
        record = CredentialsRecord(request=secrets.token_hex(16))
        self._journal(record)
        return record

    async def _credentials(self) -> Issued:
        """Control's values for a journaled request: a request whose values no exec used
        is replayed; on 409 the same request is retried once the old runtime drained."""
        record = self._credentials_record()
        if record is None or record.started:
            record = self._new_request()
        deadline = self.clock.monotonic() + self.settings.stop_timeout
        renewed = False
        while True:
            try:
                return await asyncio.to_thread(self.control.issue, record.request)
            except SupersededError:
                if renewed:
                    raise
                renewed, record = True, self._new_request()
            except OccupiedError:
                # The issue revoked the old runtime's token; it ends at its next frame.
                await runtime_owner.wait_unoccupied(
                    self.settings.manager_url + "/health",
                    timeout=max(0.0, deadline - self.clock.monotonic()),
                    ca_file=self.settings.control_ca_file,
                    clock=self.clock,
                )

    async def _exec(self, name: str) -> None:
        argv = runtime_owner.exec_argv(self.cli.cli, name, self.settings.python)
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, env=self.cli.env, start_new_session=True,
            limit=LINE_BYTES,
        )  # fmt: skip
        self.process = process
        try:
            await asyncio.wait_for(self._ready(process), self.settings.start_timeout)
        except TimeoutError:
            await self._stop_exec()
            raise LauncherError("the runtime did not become ready in time") from None
        except BaseException:
            await self._stop_exec()
            raise

    async def _ready(self, process: asyncio.subprocess.Process) -> None:
        stream = process.stdout
        if stream is None:
            raise LauncherError("the runtime exec has no output to watch")
        lines = Lines(stream)
        while True:
            text = await lines.next()
            if text is None:
                await process.wait()
                raise LauncherError(
                    f"the runtime exec ended before it was ready (status {process.returncode})"
                )
            print(_relayed(text), flush=True)
            if READY_LINE in text:
                break
        self._output = asyncio.create_task(relay(lines, _relayed))
        while not (await asyncio.to_thread(self.control.health)).runtime_ready:
            if process.returncode is not None:
                raise LauncherError("the runtime exec ended before control saw it ready")
            await self.clock.sleep(0.1)

    async def _stop_exec(self) -> None:
        """End the exec session; OpenShell then ends the runtime (KRB-11).

        The handle is kept until the process has ended, so a stop interrupted by
        SIGTERM leaves it for ``run``'s own stop to end."""
        process = self.process
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), self.settings.stop_timeout)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        if self.process is process:
            self.process = None
        output, self._output = self._output, None
        if output is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(output), 1)
            output.cancel()
            await asyncio.gather(output, return_exceptions=True)

    @staticmethod
    def _worker_binding(settings: RuntimeManagerSettings) -> runtime_owner.Binding | None:
        link = settings.worker
        if link is None:
            return None
        api = WorkerApi(link.url, link.token_file, link.ca_file)
        return WorkerBinding(api, link.project, say)

    async def _egress(self) -> DirectEgress | None:
        """The direct MCP path's servers (D98) with the classification in force for the
        project now (A3), compiled before anything is deleted, so that a site whose files
        do not compile leaves the running sandbox alone."""
        return await compile_egress(self.settings, self.classifications, say)

    async def _create_and_attach(self, driver_config: str, egress: DirectEgress | None) -> None:
        policy = self.root / "policy.yaml"
        compiled = compile_orchestrator(self.settings.policy)
        if egress is not None:
            # Beside the platform services.
            compiled = merged(compiled, egress.fragment)
        write_private(policy, compiled.to_yaml())
        self.ownership.creating = Placement.of(
            self.settings.image, self.settings.revision, driver_config
        )
        try:
            direct = self.settings.connectors is None
            # Beside connector sandboxes, no provider, project label or binding (CS-8).
            owned = await runtime_owner.create_owned(
                self.ownership,
                self.cli,
                image=self.settings.image,
                policy=policy,
                timeout=self.settings.start_timeout,
                driver_config=driver_config,
                clock=self.clock,
                binding=self.binding if direct else None,
                providers=self.settings.mcp.providers if self.settings.mcp is not None else (),
                project=self.settings.worker.project if self.settings.worker and direct else None,
            )
        except CreateRolledBackError as exc:
            self.ownership.mark_rolled_back(exc.reason, self.clock.now())
            say(f"{exc}; recorded as create_rolled_back")
            raise LauncherError(f"{exc}; request bootstrap to create another") from None
        finally:
            self.ownership.creating = None
        if egress is not None:
            # Only once the sandbox exists: the runtime's client is given the tools this
            # very fence admits, at every attach to it.
            record = {"sandbox": owned.name, "mcp": egress.runtime()}
            write_private(self.root / RUNTIME_MCP, json.dumps(record) + "\n")
        self._created = True
        self._volumes_next = 0.0  # its retention, as soon as it runs
        await self._attach(owned)

    async def _delete(self) -> bool:
        owned = self.ownership.read()
        if owned is None:
            return False
        _ours(owned)
        deleted = await runtime_owner.delete_recorded(
            self.ownership,
            self.cli,
            timeout=self.settings.stop_timeout,
            clock=self.clock,
            binding=self.binding,
        )
        self.attached = None
        return deleted

    async def _replace(self, driver_config: str) -> None:
        """Compile, room for the new volume, stop, confirmed identity-checked deletion,
        drain, create, attach (KRB-14)."""
        egress = await self._egress()
        owned = self.ownership.read()
        if owned is not None:
            await self._room(owned, "replace")
        await self._stop_exec()
        if not await self._delete():
            raise LauncherError("no runtime sandbox is recorded; request bootstrap")
        try:
            await runtime_owner.wait_unoccupied(
                self.settings.manager_url + "/health",
                timeout=self.settings.stop_timeout,
                ca_file=self.settings.control_ca_file,
                clock=self.clock,
            )
        except OSError as exc:
            # Control is unreachable, so no runtime holds its connection, and it revokes
            # at its start; Attach's issue fences any survivor (KRB-7). Creating now
            # keeps a record, which the serve loop attaches once control answers.
            say(f"control did not answer the drain check ({exc}); creating")
        except LauncherError as exc:
            raise LauncherError(f"{exc}; the old sandbox is deleted: request bootstrap") from None
        await self._create_and_attach(driver_config, egress)

    async def _bootstrap(self) -> None:
        if self.ownership.read() is not None and self.ownership.rolled_back() is None:
            raise LauncherError(
                "a runtime sandbox is already recorded; bootstrap needs none (request replace)"
            )
        egress = await self._egress()
        if self.ownership.read() is not None:
            await self._clear_rolled_back()
        await self._room(None, "bootstrap")
        self.recovery.save(RecoveryState())
        (self.root / "credentials.json").unlink(missing_ok=True)
        await self._stop_exec()
        await self._create_and_attach(self.settings.driver_config(), egress)

    async def _clear_rolled_back(self) -> None:
        """Clear a record whose create the gateway rolled back, as ``forget`` clears one
        whose create never happened: only once the gateway answers that the name is
        absent, the proof ``delete_recorded`` accepts for a deletion too."""
        owned, rolled = self.ownership.read(), self.ownership.rolled_back()
        if owned is None or rolled is None:
            return
        _ours(owned)
        if await self.cli.sandbox(owned.name) is not None:
            raise LauncherError(
                "the gateway has a sandbox of the recorded name again; bootstrap refused "
                "(request stop --delete deletes it)"
            )
        self.ownership.remove()
        (self.root / "credentials.json").unlink(missing_ok=True)
        why = rolled.reason or "the gateway gave no reason"
        say(
            f"cleared {owned.name}: the gateway rolled back its creation at "
            f"{rolled.at.isoformat()} ({why}) and answers that it has no sandbox of that name"
        )

    async def _forget(self) -> None:
        """Clear a record whose create never happened: no ID was ever observed, and the
        gateway answers that the name is absent. Observed absence without an identity
        is no proof of deletion, so this is the operator's decision, never automatic."""
        owned = self.ownership.read()
        if owned is None:
            raise LauncherError("no runtime sandbox is recorded; nothing to forget")
        if owned.id is not None:
            raise LauncherError(
                "the recorded sandbox has a gateway ID; forget refused (request stop --delete)"
            )
        if await self.cli.sandbox(owned.name) is not None:
            raise LauncherError(
                "the gateway has a sandbox of the recorded name; forget refused "
                "(request stop --delete adopts and deletes it)"
            )
        self.ownership.remove()
        (self.root / "credentials.json").unlink(missing_ok=True)
        say(f"forgot {owned.name}: the gateway has no sandbox of that name")

    async def _teardown(self) -> None:
        """The runtime and every connector sandbox deleted by identity, those of projects the
        settings no longer name too; a connector record that cannot be confirmed gone is kept
        and refuses the request, after the rest."""
        self._tearing = True
        try:
            kept = await self.connectors.teardown() if self.connectors is not None else None
            await self._stop_pruning()  # this pass is the one owner of those records
            unnamed = await self._delete_unnamed()
            await self._stop_exec()
            if not await self._delete():
                say("no runtime sandbox is recorded; nothing to delete")
            (self.root / "credentials.json").unlink(missing_ok=True)
        finally:
            self._tearing = False
        blocked = {**(kept.blocked if kept is not None else {}), **unnamed}
        if blocked:
            listed = "; ".join(f"project {project}'s: {why}" for project, why in blocked.items())
            raise LauncherError(f"connector sandboxes are kept, their records uncertain: {listed}")

    async def _delete_unnamed(self) -> dict[str, str]:
        """One pass over the connector sandboxes of projects the settings no longer name,
        within three deletions' bound; what is kept, by project."""
        root = self.root / "connectors"
        if not root.is_dir():
            return {}
        named = tuple(self.settings.connectors.projects) if self.settings.connectors else ()
        bound = 3 * (3 * _CLI_CALL + self.settings.stop_timeout)
        try:
            deleted = await asyncio.wait_for(
                delete_unnamed(
                    root,
                    named,
                    self.cli,
                    self.connector_api,
                    timeout=self.settings.stop_timeout,
                    create_bound=self.settings.start_timeout,
                    clock=self.clock,
                    say=say,
                ),
                bound,
            )
        except TimeoutError:
            return {
                "unnamed": "their deletion did not end within its bound; the next start's goes on"
            }
        return deleted.blocked

    def _replace_connector(self, project: str | None) -> None:
        """The operator's ``request replace-connector --project``, answered at once: that
        project's connector fenced, its sandboxes deleted by identity and its block and
        recovery cleared in its own task, so that it is made again; nothing a connector
        waits on holds the serve loop."""
        if self.connectors is None or project is None:
            raise LauncherError("the runtime manager has no connector sandboxes to replace")
        say(self.connectors.replace_connector(project))

    def _refresh_provider(self) -> None:
        """Ask for the MCP provider's update at the Pod's next start, which its registering
        init container makes: only it holds the provider's values (``PROVIDER_REFRESH``)."""
        if self.settings.connectors is None:
            raise LauncherError(
                "without connector sandboxes the MCP provider is updated at each start of the "
                "manager's Pod: restart it (kubectl rollout restart deployment/<name>-runtime-"
                "manager)"
                if self.settings.mcp is not None
                else "the runtime manager has no MCP provider to refresh"
            )
        write_private(
            private_dir(self.root / PROVIDER_DIRECTORY) / PROVIDER_REFRESH,
            json.dumps({"requested_at": self.clock.now().isoformat()}) + "\n",
        )
        say("the MCP provider is updated at the manager Pod's next start: restart the Pod")

    def _uncertain(self) -> str | None:
        """Why the manager's record of its runtime is uncertain, which blocks deleting any
        runtime volume: a create whose outcome is unknown, or one the gateway rolled back."""
        owned = self.ownership.read()
        if owned is not None and self.ownership.rolled_back() is not None:
            return "the gateway rolled back the runtime sandbox's creation"
        if owned is not None and owned.id is None:
            return "the runtime sandbox's creation outcome is unknown"
        return None

    async def _confirmed(self, owned: Owned) -> str | None:
        """Why the gateway does not confirm ``owned`` as the running runtime's sandbox, Ready
        under its recorded ID, if it does not."""
        try:
            found = await self.cli.sandbox(owned.name)
        except (LauncherError, OSError, ValueError) as exc:
            return f"the gateway gave no answer for {owned.name}: {error_text(exc)}"
        if found is None or found.get("id") != owned.id or found.get("phase") != "Ready":
            return f"the gateway does not report {owned.name} Ready under its recorded ID"
        return None

    async def _room(self, current: Owned | None, action: str) -> None:
        """Before a create: room for its volume on every node the runtime may land on. Where
        a node has none, the old runtime volumes go first, then the create waits up to
        ``room_wait`` for Longhorn to show the space; where one still has none, it is
        refused, before anything is stopped or deleted. Room that cannot be counted never
        refuses a create (``volumes``)."""
        volumes = self.volumes
        if volumes is None:
            return
        report = await asyncio.to_thread(volumes.run, current, delete=False)
        if report.error is not None:
            say(f"room for the new runtime volume cannot be counted ({report.error}); creating")
            return
        if not needs_room(report):
            return
        blocked = self._uncertain()
        if blocked is None and current is not None:
            try:
                found = await self.cli.sandbox(current.name)
            except (LauncherError, OSError, ValueError) as exc:
                blocked = f"the gateway gave no answer for {current.name}: {error_text(exc)}"
            else:
                if found is None:
                    current = None  # confirmed gone: its volume is a previous runtime's
                elif found.get("id") != current.id:
                    blocked = f"the gateway reports {current.name} under another ID"
        say(f"runtime volumes: room is short for the {action}; the old runtime volumes go first")
        report = await asyncio.to_thread(volumes.run, current, delete=True, blocked=blocked)
        self._volumes_noted(report)
        kept = "" if current is None else "the running runtime is left as it was: "
        if short(report):  # even with the deleted volumes' space counted as freed
            why = report.blocked or report.error
            left = f"; the old runtime volumes were not all deleted: {why}" if why else ""
            raise RoomError(kept + refusal(report, action) + left)
        deadline = self.clock.monotonic() + self.room_wait
        while True:
            report = await asyncio.to_thread(volumes.run, current, delete=False)
            if report.error is not None or not short(report):
                return
            if self.clock.monotonic() >= deadline:
                late = "; Longhorn had not freed the deleted volumes' space in time"
                raise RoomError(kept + refusal(report, action) + late)
            await self.clock.sleep(self.room_poll)

    async def _look(self) -> None:
        """A look at the runtime's volumes when one is due and the runtime runs: at once
        after a create, then every ``volumes_interval``. Until a look has deleted the
        current runtime's old volumes, each one deletes, once the gateway confirms the
        runtime's sandbox; the others count room. It never fails what called it."""
        volumes, owned = self.volumes, self.ownership.read()
        if volumes is None or owned is None or self.alive() is not True:
            return
        if self.clock.monotonic() < self._volumes_next:
            return
        self._volumes_next = self.clock.monotonic() + self.volumes_interval
        try:
            due = volumes.due(owned)
            blocked = (self._uncertain() or await self._confirmed(owned)) if due else None
            report = await asyncio.to_thread(volumes.run, owned, delete=due, blocked=blocked)
        except (LauncherError, OSError, ValueError, TypeError, RecursionError) as exc:
            report = VolumeReport(at=self.clock.now(), error=error_text(exc)[:512])
        if report.waiting is not None:  # a replaced runtime's claim, most likely still going
            soon = self.clock.monotonic() + WAITING_RETRY
            self._volumes_next = min(self._volumes_next, soon)
        self._volumes_noted(report)

    def _volumes_noted(self, report: VolumeReport) -> None:
        text = attention(report)
        if text is None:
            self._cleared("volumes")
        else:
            self._noted("volumes", "volumes", text)

    async def _answer(self) -> None:
        """Carry out the operator's request and write its receipt (``operations.request``)."""
        # Claimed by a rename, so a newer request written meanwhile is the next one.
        path = self.root / _CLAIMED
        try:
            (self.root / "request.json").rename(path)
        except FileNotFoundError:
            return
        try:
            data = read_bounded(path)
            if data is None:
                return
            request = ManagerRequest.model_validate_json(data)
        except (LauncherError, ValueError) as exc:
            say(f"ignored a malformed operator request: {str(exc)[:200]}")
            path.unlink(missing_ok=True)
            return
        error: str | None = None
        self._created = False
        try:
            if not request.owned_by(self.instance):
                raise LauncherError("the request names another runtime manager process")
            say(f"operator request: {request.action}")
            if request.action == "bootstrap":
                await self._bootstrap()
            elif request.action == "replace":
                await self._replace(self.settings.driver_config())
            elif request.action == "forget":
                await self._forget()
            elif request.action == "refresh-provider":
                self._refresh_provider()
            elif request.action == "replace-connector":
                self._replace_connector(request.project)
            else:
                await self._teardown()
            if request.action in CONNECTOR_REQUESTS:
                self._cleared("connector-request")  # the runtime's recovery and notes kept
            else:
                self.recovery.save(RecoveryState())
                self._wanted = False
                self._cleared("request", "action", "exited")
            await self._look()  # the retention of a runtime just made, before the receipt
        except (LauncherError, OSError, ValueError) as exc:
            error = error_text(exc)
            if self._created and self.ownership.read() is not None:
                # The operator asked for a runtime and a sandbox of theirs is recorded:
                # attaching it is the serve loop's, journaled and bounded.
                self.recovery.save(RecoveryState())
                self._wanted = True
                error = (
                    error[:400] + "; the new sandbox is kept and the manager keeps trying "
                    "to attach the runtime"
                )
            say(f"operator {request.action} failed: {error}")
            self._noted(
                "connector-request" if request.action in CONNECTOR_REQUESTS else "request",
                "action_failed",
                f"operator {request.action} failed: {error}",
            )
        finally:
            self._created = False
            self._recheck_gateway()  # the request used the gateway, or found it silent
        receipt = Result(nonce=request.nonce, error=error)
        write_private(self.root / "result.json", receipt.model_dump_json() + "\n")
        path.unlink(missing_ok=True)

    def _note(self) -> _Note | None:
        """The note ``status.json`` shows: the journal's block and a rolled-back create
        as they stand now, else what was noted, by ``_PRIORITY``."""
        state = self.recovery.state
        if state.blocked:
            self._noted(
                "journal", "blocked", "automatic action blocked: "
                + (state.error or "attempts exhausted"),
            )  # fmt: skip
        else:
            self._cleared("journal")
        owned, rolled = self.ownership.read(), self.ownership.rolled_back()
        if owned is not None and rolled is not None:
            why = rolled.reason or "the gateway gave no reason"
            self._notes["rolled_back"] = _Note(
                "action_failed",
                f"the gateway rolled back the creation of {owned.name} ({why}); "
                "request bootstrap creates another",
                rolled.at,
            )
        else:
            self._cleared("rolled_back")
        self._repeat()
        found = sorted(self._notes.values(), key=lambda note: _PRIORITY.index(note.kind))
        return found[0] if found else None

    def _status(self, runtime: Literal["starting"] | None = None) -> None:
        owned = self.ownership.read()
        note = self._note()
        status = Status(
            instance=self.instance,
            pid=os.getpid(),
            runtime=runtime or ("running" if self.alive() else "stopped"),
            sandbox=owned.name if owned is not None else None,
            control_instance=self.attached,
            note=note.text[:512] if note is not None else None,
            note_kind=note.kind if note is not None else None,
            note_since=note.since if note is not None else None,
            connectors=self.connectors.status() if self.connectors is not None else {},
        )
        shown = status.model_dump_json()
        if shown != self._shown:
            write_private(self.root / "status.json", shown + "\n")
            self._shown = shown


def _relayed(text: str) -> str:
    """One line of the runtime's output as the manager's log shows it: after ``runtime: ``,
    or, with ``SS_LOG_FORMAT=json``, a record of the service ``runtime`` whatever the line
    holds. The runtime is research-facing: a line it writes as another service's record
    (control's canary, the manager's note) must not pass for one in Loki."""
    return relayed_line("runtime", text, prefix="runtime: ")


def _hold_serve_lock(root: Path) -> int:
    """Hold ``serve.lock`` for this process's life: two managers sharing one state
    directory would each act on the same record and journal."""
    descriptor = os.open(
        root / "serve.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        raise LauncherError(
            f"another runtime manager is serving from {root} (it holds serve.lock)"
        ) from None
    return descriptor


async def serve(settings: RuntimeManagerSettings) -> None:
    """Serve with SIGTERM and SIGINT stopping (never deleting) and SIGUSR2 waking the
    manager for an operator request. A second ``serve`` on the same state directory is
    refused."""
    lock = _hold_serve_lock(private_dir(settings.state_dir))
    try:
        await _serve_locked(settings)
    finally:
        os.close(lock)


async def _serve_locked(settings: RuntimeManagerSettings) -> None:
    manager = RuntimeManager(settings)
    loop = asyncio.get_running_loop()
    handlers = {
        signal.SIGTERM: manager.stopping.set,
        signal.SIGINT: manager.stopping.set,
        signal.SIGUSR2: manager.requested.set,
    }
    for number, handler in handlers.items():
        loop.add_signal_handler(number, handler)
    say(f"runtime manager serving ({manager.instance})")
    try:
        await manager.run()
    finally:
        for number in handlers:
            loop.remove_signal_handler(number)
