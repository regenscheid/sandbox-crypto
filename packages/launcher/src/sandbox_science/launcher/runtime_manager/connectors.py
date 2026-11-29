# SPDX-License-Identifier: MIT
"""The connector sandboxes the Kubernetes runtime manager owns, one for each project its
``connectors`` names (docs/specs/connector-sandboxes.md, CS-25, CS-28 to CS-31, CS-39).

They exist only while the runtime's record does: the manager makes a project's connector
without an operator command whenever the runtime has a record and the project's connector
is missing, and never otherwise, so ``request stop --delete`` ends them and nothing makes
them again until a bootstrap.

- **Its fence**: the project's policy revision in force with its file and its servers'
  classification revisions in force, read through the worker (``GET
  /v1/runtime-classifications``, the manager's ``binding_only`` client), compiled into
  control's connector listener and nothing else (``compile_connector``) beside the
  project's MCP egress, which leaves out each server the project cannot have (CS-22). A
  project left with no server gets no sandbox, and control registers it with none.
- **Its sandbox**, ``ss-conn-<10 hex>``, recorded under ``connectors/<project>/records/``
  before it is created, labelled for its project, with the providers its endpoints bind and
  one of its project's two anchor claims mounted read-only under ``/sandbox``, so that
  OpenShell makes it no workspace claim (``settings.connector_driver_config``); once Ready,
  bound through the worker to the revision its fence was compiled from. A read-write-once
  claim a sandbox holds on one node cannot be attached on another, so the project's
  connectors mount the two in turn: each record's name says which it mounts, and a new
  sandbox mounts the one no record names. With both named, by a connector still draining
  and its successor, a replacement waits for the older one's retirement, within
  ``claim_wait`` seconds, and status says so.
- **Its token**: every attach asks control for the project's next token first
  (``POST /connectors/credentials``), under a request ID journaled in
  ``connectors/<project>/credentials.json``, so that a process that outlived its exec is
  fenced (CS-10). Its settings, the token and control's CA then go into ``REMOTE``, a
  directory of mode 700 under ``/tmp`` in the container, uploaded again at every attach
  since they do not outlive it, and its process runs as an exec session the manager holds,
  which ends when its control connection does (CS-35). The token is held in memory, and in
  a private temporary file only while it is uploaded.

Every ``FENCE_POLL`` seconds each project's fence inputs are read, and a read that fails
changes nothing. Any change fences first: the next token is issued before the new sandbox
is made, so control sends the old connector nothing more whatever comes of the new one,
which is bound and run once Ready; the old one is deleted once its process ends, at most
``DRAIN`` seconds later (CS-29, CS-30). A connector whose process ends, or that runs under
an earlier control, is attached again, and one whose sandbox is gone or dead replaced,
within ``InfrastructureRecovery``'s ten-attempt bound, whatever ``recover_infrastructure``
says, since it holds no state (CS-31); each start of the manager begins the bound anew. A
record with no ID, or whose name the gateway reports under another ID, blocks that project
alone (CS-25), until the operator's ``request stop --delete`` settles it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import secrets
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NoReturn

from pydantic import Field

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.classifications import RuntimeClassifications
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.contracts.logs import relayed_line
from sandbox_science.contracts.model import Contract
from sandbox_science.launcher import direct_mcp, orchestrator, runtime_owner
from sandbox_science.launcher.config import LauncherError, error_text
from sandbox_science.launcher.connectors import Compiled, Fence, inputs
from sandbox_science.launcher.infrastructure import InfrastructureRecovery
from sandbox_science.launcher.mcp import DEAD_PHASES
from sandbox_science.launcher.runtime_binding import BindingApi, ConnectorBinding, WorkerBinding
from sandbox_science.launcher.runtime_owner import FileOwnership, Owned, SandboxCli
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
    anchor_claims,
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
_CURRENT_BYTES: Final = 1024 * 1024


class BlockedError(LauncherError):
    """A project's connector record is uncertain: only the operator may settle it."""


class TokenRecord(Contract):
    """The in-flight token request of a project's connector, journaled before control is
    asked, so that a crash replays it; a new one once an exec used it or its servers
    changed."""

    request: str = Field(pattern=r"^[0-9a-f]{32}$")
    servers: tuple[str, ...] = Field(default=(), max_length=64)
    started: bool = False


class CurrentRecord(Contract):
    """The sandbox a project's connector runs in, with what its fence was compiled from and
    its settings, so that a later manager attaches it again rather than making another."""

    sandbox: str = Field(pattern=r"^ss-conn-[0-9a-f]{10}$")
    policy: str = Field(min_length=1, max_length=256)
    classifications: dict[str, str | None] = Field(max_length=64)
    servers: tuple[str, ...] = Field(min_length=1, max_length=64)
    settings: str = Field(min_length=2, max_length=_CURRENT_BYTES // 2)


@dataclass
class Held:
    """A project's connector as the manager holds it: its sandbox, fence, settings and exec."""

    fence: Fence
    servers: tuple[str, ...]
    settings: str
    owned: Owned
    record: Path
    process: asyncio.subprocess.Process | None = None
    instance: str | None = None
    """The control instance it was attached under."""
    output: asyncio.Task[None] | None = None


@dataclass
class Deleted:
    """What ``teardown`` did: the sandboxes deleted, and the projects whose record of a
    sandbox could not be confirmed gone, each with why."""

    names: list[str]
    blocked: dict[str, str]


def _say(text: str) -> None:
    print(text, flush=True)


def compile_fence(
    settings: RuntimeManagerSettings, project: str, answer: RuntimeClassifications
) -> Compiled:
    """``project``'s connector fence from the fence inputs the worker answered: control's
    connector listener, relayed with the connector's own TLS, beside the project's MCP
    egress. Raises LauncherError when its policy revision cannot be read or compile."""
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
    egress = direct_mcp.compile_connector_egress(
        policy=loaded,
        ceiling=connectors.ceiling_file,
        targets=connectors.targets_file,
        project=project,
        servers={name: connectors.servers[name] for name in connectors.projects[project]},
        python=settings.python,
        classifications=direct_mcp.worker_classifications(answer),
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


def _configured(settings: RuntimeManagerSettings) -> ManagerConnectors:
    connectors = settings.connectors
    if connectors is None:
        raise LauncherError("the runtime manager has no connector sandboxes to own")
    return connectors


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
        say: Callable[[str], None] = _say,
    ) -> None:
        self.settings, self.connectors = settings, _configured(settings)
        self.cli, self.env, self.control, self.api, self.read = cli, env, control, api, read
        self.clock, self.poll, self.drain, self.say = clock, poll, drain, say
        self.claim_wait = (
            claim_wait
            if claim_wait is not None
            else drain + 2 * settings.stop_timeout + CLAIM_MARGIN
        )
        """How long a replacement waits for one of its project's anchor claims to come free:
        a predecessor's drain, its exec's stop and its sandbox's deletion, and a margin."""
        self.steady, self.delays = steady, delays
        self.projects = tuple(self.connectors.projects)
        self.root = settings.state_dir / "connectors"
        self.held: dict[str, Held] = {}
        self.fences: dict[str, Fence] = {}
        """Each project's fence inputs at its last compile, with a sandbox or without."""
        self.tried: dict[str, Fence] = {}
        """Each project's fence inputs at its last attempt, whatever came of it."""
        self.wanted: set[str] = set(self.projects)
        """The projects that should have a connector: all but those with no server."""
        self.busy: set[str] = set()
        self.blocked: dict[str, str] = {}
        """The projects whose record of a sandbox is uncertain, with why (CS-25)."""
        self.waiting: dict[str, str] = {}
        """The projects whose replacement waits for an anchor claim, with what it waits for."""
        self.locks = {project: asyncio.Lock() for project in self.projects}
        self.retiring: set[asyncio.Task[None]] = set()
        self.retiring_held: dict[Path, Held] = {}
        """The replaced connectors whose retirement deletes them, by their records."""
        self.allowed: Callable[[], bool] = lambda: False
        """Whether connectors may be made now: the runtime has a record, and control and
        the gateway answer."""
        self.instance: Callable[[], str | None] = lambda: None
        """Control's instance as the manager last read it."""

    def directory(self, project: str) -> Path:
        return private_dir(private_dir(self.root) / project)

    async def keep(
        self,
        stopping: asyncio.Event,
        *,
        allowed: Callable[[], bool],
        instance: Callable[[], str | None],
    ) -> None:
        """While the manager serves: each project's fence inputs every ``poll`` seconds,
        and its connector's recovery, which makes it once the runtime has a record."""
        self.allowed, self.instance = allowed, instance
        for project in self.projects:
            # Each start of the manager begins each connector's bound anew; an uncertain
            # record blocks it again on its own.
            (self.directory(project) / "infrastructure-recovery.json").unlink(missing_ok=True)
        tasks = [
            asyncio.ensure_future(work(project, stopping))
            for work in (self._fenced, self._recovered)
            for project in self.projects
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
        servers = sorted(self.connectors.projects[project])
        while not await wait_or_sleep(self.clock, stopping, self.poll):
            async with self.locks[project]:
                if stopping.is_set() or not self.allowed() or project in self.blocked:
                    continue
                if project not in self.held and project in self.wanted:
                    continue  # the recovery's to make: it has none yet
                try:
                    answer = await self.read(project, servers)
                except Exception as exc:  # whatever it is: said, and the next poll reads again
                    self.say(f"project {project}'s fence inputs were not read: {_reason(exc)}")
                    continue  # a read that fails changes nothing (CS-28)
                now = inputs(answer)
                if now is None or self.tried.get(project) == now:
                    continue  # tried for these inputs: its recovery tries again, within its bound
                last = self.fences.get(project)
                change = last.change(now) if last is not None else "policy"
                if change is None:
                    continue
                self.say(
                    f"project {project}'s {change} revision in force changed: its connector "
                    "is replaced"
                )
                self.busy.add(project)
                try:
                    await self._replace(project, answer)
                except Exception as exc:  # said; the poll tries again for new inputs only
                    self.say(
                        f"project {project}'s connector was not replaced: {_reason(exc)}; its "
                        "recovery makes it again, within its bound"
                    )
                finally:
                    self.busy.discard(project)

    async def _recovered(self, project: str, stopping: asyncio.Event) -> None:
        recovery = InfrastructureRecovery(
            self.directory(project) / "infrastructure-recovery.json",
            enabled=True,
            alive=lambda: self._alive(project),
            replace=lambda: self._recover(project),
            stopping=stopping,
            clock=self.clock,
            steady=self.steady,
            delays=self.delays,
            subject=f"project {project}'s connector",
            kept="the other connectors and the runtime retained",
            say=self.say,
        )
        while not stopping.is_set():
            try:
                await recovery.wait()
                if stopping.is_set():
                    return
                async with self.locks[project]:
                    if self._alive(project):
                        continue  # mended while it waited, or no longer wanted now
                    await recovery.replace()
                    why = self.blocked.get(project)
                    if why is not None:
                        recovery.save(
                            recovery.state.model_copy(update={"blocked": True, "error": why[:512]})
                        )
                        self.say(
                            f"project {project}'s connector is blocked: {why}; request stop "
                            "--delete settles its record"
                        )
            except Exception as exc:  # its journal, say: said, and its watch goes on
                self.say(f"project {project}'s connector recovery failed: {_reason(exc)}")
                await wait_or_sleep(self.clock, stopping, self.poll)

    def _alive(self, project: str) -> bool:
        """Whether the project's connector runs as it should (True) or needs the recovery
        (False). While connectors may not be made, one being replaced, a blocked project
        and one whose policy gives it none all count as running: none is the recovery's to
        act on."""
        if (
            not self.allowed()
            or project in self.busy
            or project in self.blocked
            or project not in self.wanted
        ):
            return True
        held = self.held.get(project)
        if held is None or held.process is None or held.process.returncode is not None:
            return False
        current = self.instance()
        return current is None or held.instance == current

    async def _recover(self, project: str) -> None:
        """Attach the connector again while its sandbox is Ready, else replace it; with no
        connector held, take up the one recorded, or make one."""
        held = self.held.get(project)
        if held is None:
            await self._adopt(project)
            return
        found = await self.cli.sandbox(held.owned.name)
        if found is not None and (found.get("id"), found.get("phase")) == (held.owned.id, "Ready"):
            await self._attach(project, held)
            return
        if found is not None and found.get("id") != held.owned.id:
            self._block(project, f"its sandbox {held.owned.name} is reported under another ID")
        if found is not None and found.get("phase") not in DEAD_PHASES:
            raise LauncherError(f"project {project}'s connector sandbox is {found.get('phase')}")
        await self._replace(project)

    async def _adopt(self, project: str) -> None:
        """The recorded sandbox of an earlier manager attached again when the gateway
        confirms it Ready under its ID and its fence and settings are recorded; every other
        record's sandbox deleted by its identity, but for a replaced one whose retirement
        deletes it once its relays end; then, if none was taken up, a new one. A record with
        no ID, or under another ID, blocks the project (CS-25)."""
        current = self._current(project)
        taken: Held | None = None
        others: list[tuple[Path, Owned]] = []
        for record, owned in self._records(project):
            if record in self.retiring_held:
                continue
            if owned.id is None:
                self._block(project, f"the creation outcome of {owned.name} is unknown")
            found = await self.cli.sandbox(owned.name)
            if found is not None and found.get("id") != owned.id:
                self._block(project, f"the gateway reports {owned.name} under another ID")
            ready = found is not None and found.get("phase") == "Ready"
            if taken is None and current is not None and current.sandbox == owned.name and ready:
                taken = Held(
                    Fence(current.policy, current.classifications),
                    current.servers,
                    current.settings,
                    owned,
                    record,
                )
            else:
                others.append((record, owned))
        for record, owned in others:
            await self._delete_record(project, record, owned)
        if taken is None:
            await self._replace(project)
            return
        self.held[project] = taken
        self.fences[project] = taken.fence
        await self._attach(project, taken)
        self.say(f"project {project}'s connector attached again in {taken.owned.name}")

    def _records(self, project: str) -> list[tuple[Path, Owned]]:
        records = self.directory(project) / "records"
        found: list[tuple[Path, Owned]] = []
        for record in sorted(records.glob("*.json")) if records.is_dir() else ():
            owned = FileOwnership(record).read()
            if owned is not None:
                found.append((record, owned))
        return found

    def _current(self, project: str) -> CurrentRecord | None:
        try:
            data = read_bounded(self.directory(project) / "current.json", _CURRENT_BYTES)
            return None if data is None else CurrentRecord.model_validate_json(data)
        except (LauncherError, ValueError):
            return None

    def _block(self, project: str, why: str) -> NoReturn:
        self.blocked[project] = why
        raise BlockedError(why)

    async def _replace(self, project: str, answer: RuntimeClassifications | None = None) -> None:
        """A new connector for ``project``, and the old one, if any, retired after it. Any
        change of its fence inputs fences the old one first: the next token is issued
        before the new sandbox is made, so control sends the old one nothing more whatever
        comes of it, and no later manager takes it up again; the new one mounts the
        project's anchor claim no record names, waiting for one within ``claim_wait``
        seconds, and is bound and run once Ready (CS-29). Should the new one fail, the old
        one is retired all the same: the project's calls wait for a connector, then fail
        ``connector_unavailable``, rather than going out under looser rules."""
        servers = sorted(self.connectors.projects[project])
        if answer is None:
            answer = await self.read(project, servers)
        if (found := inputs(answer)) is not None:
            self.tried[project] = found
        compiled = await asyncio.to_thread(compile_fence, self.settings, project, answer)
        for warning in compiled.egress.warnings():
            self.say(f"project {project}'s connector: {warning}")
        for note in compiled.egress.fence_notes():
            self.say(f"project {project}'s connector: {note}")
        old = self.held.get(project)
        directory = self.directory(project)
        if not compiled.egress.servers:
            # Its policy, the floor or the ceiling leaves every server out (CS-22).
            await self._token(project, ())
            (directory / "current.json").unlink(missing_ok=True)
            self.fences[project] = compiled.fence
            self.wanted.discard(project)
            self.say(f"project {project} gets no connector: its policy leaves every server out")
            if old is not None:
                del self.held[project]
                self._retire(project, old)
            return
        self.wanted.add(project)
        # Refused without the project's anchor claims, before anything is fenced or made.
        pair = anchor_claims(self.connectors, project)
        served = tuple(sorted(compiled.egress.servers))
        policy = directory / f"policy-{secrets.token_hex(4)}.yaml"
        write_private(policy, compiled.policy.to_yaml())
        fenced = False
        try:
            # Fenced first, whatever changed: should no successor be made, the old
            # connector takes no new relay under superseded inputs (CS-29), and no later
            # manager attaches it again.
            issued = await self._token(project, served)
            fenced = True
            (directory / "current.json").unlink(missing_ok=True)
            index, waited = await self._idle_claim(project)
            if waited and inputs(await self.read(project, servers)) != found:
                raise LauncherError(
                    f"project {project}'s fence inputs changed while its replacement waited "
                    "for an anchor claim: it is made again from them"
                )
            # The one place a connector's driver config is made.
            driver = connector_driver_config(self.connectors, project, pair[index])
            name = f"{secrets.token_hex(6)}-{_CLAIMS[index]}.json"
            record = private_dir(directory / "records") / name
            owned = await runtime_owner.create_owned(
                FileOwnership(record),
                self.cli,
                image=self.settings.image,
                policy=policy,
                timeout=self.settings.start_timeout,
                driver_config=driver,
                clock=self.clock,
                providers=self._providers(project, compiled.egress),
                project=project,
                prefix=runtime_owner.CONNECTOR_PREFIX,
                subject=f"project {project}'s connector",
            )
            fresh = Held(
                compiled.fence,
                served,
                connector_settings(self.connectors, project, compiled.egress),
                owned,
                record,
            )
            try:
                await self._bind(project, owned, compiled)
                self._remember(project, fresh)
                await self._install(project, fresh, issued)
                await self._run(project, fresh)
            except BaseException:
                await self._delete(project, fresh)  # the half-made sandbox
                raise
        except BaseException:
            if fenced and old is not None:
                # Its token is superseded, so it takes no new relay (CS-10): it goes.
                self.held.pop(project, None)
                self._retire(project, old)
            raise
        finally:
            policy.unlink(missing_ok=True)
        self.held[project] = fresh
        self.fences[project] = compiled.fence
        if old is not None:
            self._retire(project, old)

    async def _idle_claim(self, project: str) -> tuple[int, bool]:
        """Which of the project's two anchor claims a new sandbox mounts, and whether it was
        waited for: one no record of its names, since a record stays until its sandbox is
        confirmed gone. With both named, by a connector still draining and its successor,
        the replacement waits for the older one's retirement, within ``claim_wait`` seconds,
        and status says so."""
        deadline = self.clock.monotonic() + self.claim_wait
        waited = False
        try:
            while True:
                held = self._held_claims(project)
                for index in range(len(_CLAIMS)):
                    if index not in held:
                        return index, waited
                if not self.allowed():
                    raise LauncherError(
                        f"connector sandboxes are not made now: project {project}'s waits no "
                        "longer for an anchor claim"
                    )
                if self.clock.monotonic() >= deadline:
                    raise LauncherError(
                        f"neither of project {project}'s anchor claims came free within "
                        f"{self.claim_wait:g} s: each is mounted by a connector sandbox of its "
                        "not yet deleted"
                    )
                self.waiting[project] = (
                    "waiting for an anchor claim: both are mounted, by its connector and by "
                    "one draining or not yet deleted"
                )
                waited = True
                await self.clock.sleep(min(1.0, self.poll))
        finally:
            self.waiting.pop(project, None)

    def _held_claims(self, project: str) -> set[int]:
        """The project's anchor claims a recorded sandbox of its may mount, by index; a
        record that does not say which holds both."""
        held: set[int] = set()
        for record, _ in self._records(project):
            index = _claim_index(record)
            if index is None:
                return set(range(len(_CLAIMS)))
            held.add(index)
        return held

    def _providers(self, project: str, egress: direct_mcp.DirectEgress) -> tuple[str, ...]:
        """The providers the connector's endpoints bind that the site names (CS-6); a
        binding of another is said, and is not attached."""
        named = set(self.connectors.providers)
        for provider in egress.providers:
            if provider not in named:
                self.say(
                    f"project {project}'s policy binds the provider {provider}, which the "
                    "site does not name: it is not attached"
                )
        return tuple(provider for provider in egress.providers if provider in named)

    def _remember(self, project: str, held: Held) -> None:
        current = CurrentRecord(
            sandbox=held.owned.name,
            policy=held.fence.policy,
            classifications=dict(held.fence.classifications),
            servers=held.servers,
            settings=held.settings,
        )
        write_private(self.directory(project) / "current.json", current.model_dump_json() + "\n")

    async def _token(self, project: str, servers: Sequence[str]) -> ConnectorIssued:
        """Control's next token for the project, under a journaled request: one whose
        token no exec used is replayed, a superseded one asked anew once (CS-10)."""
        path = self.directory(project) / "credentials.json"
        named = tuple(servers)
        record: TokenRecord | None = None
        with contextlib.suppress(LauncherError, ValueError):
            data = read_bounded(path)
            record = None if data is None else TokenRecord.model_validate_json(data)
        if record is None or record.started or record.servers != named:
            record = self._new_token(path, named)
        try:
            return await asyncio.to_thread(
                self.control.issue_connector, record.request, project, named
            )
        except SupersededError:
            record = self._new_token(path, named)
            return await asyncio.to_thread(
                self.control.issue_connector, record.request, project, named
            )

    @staticmethod
    def _new_token(path: Path, servers: tuple[str, ...]) -> TokenRecord:
        record = TokenRecord(request=secrets.token_hex(16), servers=servers)
        write_private(path, record.model_dump_json() + "\n")
        return record

    def _used(self, project: str) -> None:
        path = self.directory(project) / "credentials.json"
        with contextlib.suppress(LauncherError, ValueError, OSError):
            data = read_bounded(path)
            if data is not None:
                record = TokenRecord.model_validate_json(data)
                write_private(path, record.model_copy(update={"started": True}).model_dump_json())

    async def _bind(self, project: str, owned: Owned, compiled: Compiled) -> None:
        if owned.id is None:
            raise LauncherError(f"project {project}'s connector sandbox {owned.name} has no ID")
        binding = ConnectorBinding(self.api, project, compiled.fence.policy, self.say)
        await binding.bind(owned.id)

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
        """Run a connector whose sandbox is still Ready again, with its next token issued
        first (CS-10, CS-31) and everything uploaded again."""
        await self._stop_exec(held)
        issued = await self._token(project, held.servers)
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
        self._used(project)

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

    def _retire(self, project: str, old: Held) -> None:
        """Delete a replaced connector once its process ends, which control makes it do
        once its relays in flight end (CS-30), and at most ``drain`` seconds from now."""

        async def retire() -> None:
            process = old.process
            deadline = self.clock.monotonic() + self.drain
            while process is not None and process.returncode is None:
                if self.clock.monotonic() >= deadline:
                    break
                await self.clock.sleep(1)
            await self._stop_exec(old)
            await self._delete(project, old)

        def retired(task: asyncio.Task[None]) -> None:
            self.retiring.discard(task)
            self.retiring_held.pop(old.record, None)

        self.retiring_held[old.record] = old
        task = asyncio.ensure_future(retire())
        self.retiring.add(task)
        task.add_done_callback(retired)

    async def _delete(self, project: str, held: Held) -> None:
        try:
            await self._delete_record(project, held.record, held.owned)
        except LauncherError as exc:
            self.say(
                f"project {project}'s connector sandbox {held.owned.name} is kept: "
                f"{error_text(exc)}"
            )

    async def _delete_record(self, project: str, record: Path, owned: Owned) -> bool:
        """Delete a recorded sandbox by its identity and unbind it (``runtime_owner``)."""
        gone = await runtime_owner.delete_recorded(
            FileOwnership(record),
            self.cli,
            timeout=self.settings.stop_timeout,
            clock=self.clock,
            binding=WorkerBinding(self.api, project, self.say),
            reconcile_absent=True,
            subject=f"project {project}'s connector",
        )
        if gone:
            self.say(f"deleted project {project}'s connector sandbox {owned.name}")
        return gone

    async def stop(self) -> None:
        """At the manager's stop: each connector's exec ended, a replaced one's too, its
        sandbox kept (KRB-15)."""
        retiring = list(self.retiring_held.values())
        for task in list(self.retiring):
            task.cancel()
        await asyncio.gather(*self.retiring, return_exceptions=True)
        for held in (*self.held.values(), *retiring):
            await self._stop_exec(held)

    async def teardown(self) -> Deleted:
        """The operator's ``request stop --delete``: every connector's exec ended and every
        recorded sandbox, of whichever project, deleted by its identity and unbound; a record
        with no ID whose name the gateway reports absent is cleared, the operator's
        request being the reconciliation. A record that cannot be confirmed gone stays,
        and is said; the other projects' go all the same."""
        await self.stop()
        deleted = Deleted([], {})
        for project in self.projects:
            async with self.locks[project]:
                # A replacement that ended as the teardown began, a wait for an anchor claim
                # say, may have left its fenced predecessor to a retirement: this deletes it.
                await self.stop()
                self.held.pop(project, None)
                for record, owned in self._records(project):
                    try:
                        if await self._delete_record(project, record, owned):
                            deleted.names.append(owned.name)
                    except (LauncherError, OSError, ValueError) as exc:
                        deleted.blocked.setdefault(project, error_text(exc))
                directory = self.directory(project)
                for name in ("current.json", "credentials.json", "infrastructure-recovery.json"):
                    (directory / name).unlink(missing_ok=True)
                self.fences.pop(project, None)
                self.tried.pop(project, None)
                self.wanted.add(project)
                if project not in deleted.blocked:
                    self.blocked.pop(project, None)
                else:
                    self.blocked[project] = deleted.blocked[project]
        return deleted

    def status(self) -> dict[str, str]:
        """Each project's connector, for ``status.json``: blocked and why; its replacement
        waiting for an anchor claim; with no connector, its policy leaving every server out;
        running in its sandbox; or not running."""
        shown: dict[str, str] = {}
        for project in self.projects:
            held = self.held.get(project)
            if project in self.blocked:
                shown[project] = f"blocked: {self.blocked[project]}"[:512]
            elif project in self.waiting:
                shown[project] = self.waiting[project]
            elif project not in self.wanted:
                shown[project] = "no connector: its policy leaves every server out"
            elif held is not None and held.process is not None and held.process.returncode is None:
                shown[project] = f"running in {held.owned.name}"
            else:
                shown[project] = "not running"
        return shown


def _claim_index(record: Path) -> int | None:
    """Which of its project's anchor claims a record's sandbox mounts, by its name's suffix,
    or None for a record whose name does not say."""
    stem, _, suffix = record.stem.rpartition("-")
    return _CLAIMS.index(suffix) if stem and suffix in _CLAIMS else None


def _reason(exc: BaseException) -> str:
    """A failure as a line says it: a launcher error's own words, else its type and text."""
    return error_text(exc) if isinstance(exc, LauncherError) else f"{type(exc).__name__}: {exc}"
