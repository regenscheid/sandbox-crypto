# SPDX-License-Identifier: MIT
"""The host launcher's connector sandboxes, one for each project that gets connectors
(docs/specs/connector-sandboxes.md, CS-1 to CS-8, CS-25, CS-28 to CS-31).

With ``[mcp_direct]``, ``up`` gives each project of ``LauncherConfig.connector_projects`` a
connector sandbox of its own, once control runs and before the agent runtime's sandbox,
which has no MCP egress (orchestrator.py):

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
seconds, and a read that fails changes nothing; a project whose connector never started is
made again by its recovery, and by the poll only once for each new set of inputs, which may
mend it. A new policy revision fences the old
connector first: the new sandbox is made and Ready, then the next token is registered, so
control sends the old one nothing more, and only then is the new one bound and run. A new
classification revision makes, binds and installs the new one first, and switches the
token as it starts. The old one is deleted once its process ends, which control makes it
do once its relays in flight end, and at most ``DRAIN`` seconds later (CS-29, CS-30). A
connector whose process ends is attached again, and one whose sandbox is gone replaced,
within ``InfrastructureRecovery``'s ten-attempt bound, whatever ``recover_infrastructure``
says, since it holds no state (CS-31). The stop of ``up``, and ``down`` after a launcher
that was killed, delete each by its identity and unbind it; ``up`` first deletes what an
earlier launcher left.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import secrets
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.classifications import RuntimeClassifications
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.policy import parse_policy
from sandbox_science.policy.errors import PolicyLoadError
from sandbox_science.policy.openshell import (
    ConnectorTarget,
    OpenShellPolicy,
    SandboxFilesystem,
    compile_connector,
)

from . import direct_mcp, mcp, orchestrator, parts, runtime_owner, sandboxes
from .config import LauncherConfig, LauncherError, error_text
from .infrastructure import InfrastructureRecovery
from .runtime_binding import BindingApi, ConnectorBinding, WorkerBinding
from .state import Layout, private_dir, write_private
from .supervise import Part, Running, StopRequested, Supervisor

FENCE_POLL: Final = 30.0
"""Seconds between reads of each project's fence inputs (CS-28)."""
DRAIN: Final = 1800.0 + 60.0
"""How long a replaced connector may keep its relays in flight before it is stopped: the
host's bound on one relayed request (``RELAY_SECONDS``), and a margin."""
PART: Final = "connector-"
"""A connector's exec session's part name, before its project."""
TOKEN: Final = "connector.token"  # noqa: S105 - the token file's name, not a token
SETTINGS: Final = "connector.json"

Reader = Callable[[str, Sequence[str]], Awaitable[RuntimeClassifications]]
"""Reads a project's fence inputs for the servers named (``WorkerApi.runtime_classifications``)."""
Change = Literal["policy", "classification"]
FAILURES: Final = (LauncherError, OSError, ValueError)
"""What a connector's start, read or replacement may fail with: said, and never the end of
the other projects' connectors or of ``up``, as ``InfrastructureRecovery`` takes them."""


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
        """How ``now`` differs: a policy revision fences first, a classification revision
        creates first (CS-29). A server the worker could not read now changes nothing."""
        if now.policy != self.policy:
            return "policy"
        moved = any(
            self.classifications.get(server, revision) != revision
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
class Compiled:
    """A project's connector fence: its inputs, its MCP egress and its whole policy."""

    fence: Fence
    egress: direct_mcp.DirectEgress
    policy: OpenShellPolicy


@dataclass
class Held:
    """A project's connector as the owner holds it: its sandbox and its exec session."""

    compiled: Compiled
    owned: runtime_owner.Owned
    record: Path
    running: Running | None = None


def compile_fence(config: LauncherConfig, project: str, answer: RuntimeClassifications) -> Compiled:
    """``project``'s connector fence from the fence inputs the worker answered. Raises
    LauncherError when its policy revision cannot be read, or does not compile."""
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
    egress = direct_mcp.compile_connector_egress(
        policy=loaded,
        ceiling=environments.ceiling,
        targets=environments.targets,
        project=project,
        servers=config.connector_servers(project),
        python=runtime.python,
        classifications=direct_mcp.worker_classifications(answer),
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


def register(path: Path, token: str | None, servers: Sequence[str] = ()) -> None:
    """The owner's registration of a project's connector, which control reads (CS-10): its
    token's SHA-256, never the token, and its servers, or neither for a project that gets
    no server. It replaces the last in one step (``write_private``), so control never reads
    half of one."""
    digest = hashlib.sha256(token.encode()).hexdigest() if token is not None else None
    write_private(path, json.dumps({"token_sha256": digest, "servers": list(servers)}) + "\n")


async def delete_recorded(
    config: LauncherConfig, layout: Layout, api: BindingApi | None = None
) -> list[str]:
    """Delete every connector sandbox the records name, of whichever project, each by its
    identity, and unbind it: what an earlier launcher left, or this one's at its stop. The
    names deleted; a record whose sandbox cannot be confirmed gone stays and raises."""
    found = root(layout)
    if not found.is_dir():
        return []
    cli = mcp.OpenShell(config)
    if api is None:
        api = sandboxes.WorkerApi(parts.worker_url(config), layout.token("launcher-worker"))
    deleted: list[str] = []
    for directory in sorted(path for path in found.iterdir() if path.is_dir()):
        project = directory.name
        records = directory / "records"
        for record in sorted(records.glob("*.json")) if records.is_dir() else ():
            store = runtime_owner.FileOwnership(record)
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
            if gone:
                deleted.append(owned.name)
        with contextlib.suppress(FileNotFoundError):
            (directory / "registration.json").unlink()
    return deleted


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
    ) -> None:
        self.config, self.layout, self.supervisor = config, layout, supervisor
        self.clock, self.poll, self.drain, self.say = clock, poll, drain, say
        self.cli = mcp.OpenShell(config)
        worker = sandboxes.WorkerApi(parts.worker_url(config), layout.token("launcher-worker"))
        self.api: BindingApi = api or worker
        self.read: Reader = read or worker.runtime_classifications
        self.projects = config.connector_projects()
        self.held: dict[str, Held] = {}
        self.fences: dict[str, Fence] = {}
        """Each project's fence inputs at its last compile, with a sandbox or without."""
        self.tried: dict[str, Fence] = {}
        """Each project's fence inputs at its last attempt, whatever came of it."""
        self.wanted: set[str] = set(self.projects)
        """The projects that should have a connector: all but those with no server."""
        self.busy: set[str] = set()
        self.locks = {project: asyncio.Lock() for project in self.projects}
        self.retiring: set[asyncio.Task[None]] = set()

    def directory(self, project: str) -> Path:
        return private_dir(private_dir(root(self.layout)) / project)

    def registration(self, project: str) -> Path:
        """The file control reads for ``project`` (``control.json``'s ``connectors``)."""
        return root(self.layout) / project / "registration.json"

    async def start(self) -> None:
        """Delete what an earlier launcher left, then give each project its connector at
        once, the projects together. A connector that does not start is said, and its
        recovery tries again (``keep``); it never stops ``up``."""
        for name in await delete_recorded(self.config, self.layout, self.api):
            self.say(f"deleted the connector sandbox {name} an earlier launcher made")
        for project in self.projects:
            journal = self.directory(project) / "infrastructure-recovery.json"
            journal.unlink(missing_ok=True)  # each up starts the connectors' bound anew
        self.supervisor.on_stop("delete the connector sandboxes", self.stop)
        await asyncio.gather(*(self._first(project) for project in self.projects))

    async def _first(self, project: str) -> None:
        async with self.locks[project]:
            self.busy.add(project)
            try:
                await self._replace(project, "policy")
            except FAILURES as exc:
                self.say(f"project {project}'s connector did not start: {error_text(exc)}")
            finally:
                self.busy.discard(project)

    async def keep(self, stopping: asyncio.Event) -> None:
        """While ``up`` runs: each project's fence inputs every ``poll`` seconds, and its
        connector's recovery."""
        tasks = [
            asyncio.ensure_future(work(project, stopping))
            for work in (self._fenced, self._recovered)
            for project in self.projects
        ]
        try:
            await asyncio.gather(*tasks)
        except StopRequested:
            pass  # the stop of up, while a connector was starting: its sandbox is deleted
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _fenced(self, project: str, stopping: asyncio.Event) -> None:
        servers = sorted(self.config.connector_servers(project))
        while not await wait_or_sleep(self.clock, stopping, self.poll):
            async with self.locks[project]:
                if stopping.is_set():
                    return
                try:
                    answer = await self.read(project, servers)
                except FAILURES as exc:
                    self.say(f"project {project}'s fence inputs were not read: {error_text(exc)}")
                    continue  # a read that fails changes nothing (CS-28)
                now = inputs(answer)
                if now is None:
                    continue
                last = self.fences.get(project)
                if last is None:
                    # It never started: its recovery tries again within its bound (CS-31),
                    # and the poll only once for each new set of inputs, which may mend it.
                    if self.tried.get(project) == now:
                        continue
                    change: Change | None = "policy"
                    self.say(f"project {project}'s revisions in force changed: its connector "
                             "is made again")  # fmt: skip
                else:
                    change = last.change(now)
                    if change is None:
                        continue
                    self.say(f"project {project}'s {change} revision in force changed: its "
                             "connector is replaced")  # fmt: skip
                self.busy.add(project)
                try:
                    await self._replace(project, change, answer)
                except FAILURES as exc:
                    self.say(f"project {project}'s connector was not replaced: {error_text(exc)}")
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
            subject=f"project {project}'s connector",
            kept="the other connectors and the runtime retained",
            say=self.say,
        )
        while not stopping.is_set():
            await recovery.wait()
            if stopping.is_set():
                return
            async with self.locks[project]:
                if self._alive(project):
                    continue  # mended while it waited, by a replacement for new revisions
                await recovery.replace()

    def _alive(self, project: str) -> bool:
        """Whether the project's connector runs (True) or has ended or is missing although it
        should run (False). One being replaced, and a project whose policy gives it none,
        count as running: neither is the recovery's to act on, and ``None`` would have the
        recovery act once it has made an attempt."""
        if project in self.busy or project not in self.wanted:
            return True
        held = self.held.get(project)
        if held is None or held.running is None:
            return False
        return held.running.process.returncode is None

    async def _recover(self, project: str) -> None:
        """Attach the connector again while its sandbox is Ready, else replace it."""
        held = self.held.get(project)
        running = held.running if held is not None else None
        if running is not None and running.process.returncode is None:
            return  # it runs: nothing to recover
        if held is not None:
            found = await self.cli.sandbox(held.owned.name)
            if found is not None and (found.get("id"), found.get("phase")) == (
                held.owned.id,
                "Ready",
            ):
                await self._attach(project, held)
                return
        await self._replace(project, "policy")

    async def _replace(
        self, project: str, change: Change, answer: RuntimeClassifications | None = None
    ) -> None:
        """A new connector for ``project``, and the old one, if any, retired after it. A
        policy revision fences the old one first: the new sandbox is Ready, then the next
        token is registered, and only then is the new one bound and run; a classification
        revision makes, binds and installs the new one first, and switches the token as it
        starts (CS-29). Should the new one fail after its token was registered, the old one
        is retired all the same: control sends it nothing more."""
        if answer is None:
            answer = await self.read(project, sorted(self.config.connector_servers(project)))
        if (found := inputs(answer)) is not None:
            self.tried[project] = found
        compiled = await asyncio.to_thread(compile_fence, self.config, project, answer)
        for warning in compiled.egress.warnings():
            self.say(f"project {project}'s connector: {warning}")
        for note in compiled.egress.fence_notes():
            self.say(f"project {project}'s connector: {note}")
        old = self.held.get(project)
        if not compiled.egress.servers:
            # Its policy, the floor or the ceiling leaves every server out (CS-22).
            self.fences[project] = compiled.fence
            self.wanted.discard(project)
            register(self.registration(project), None)
            self.say(f"project {project} gets no connector: its policy leaves every server out")
            if old is not None:
                del self.held[project]
                self._retire(project, old)
            return
        self.wanted.add(project)
        directory = self.directory(project)
        policy = directory / f"policy-{secrets.token_hex(4)}.yaml"
        write_private(policy, compiled.policy.to_yaml())
        record = private_dir(directory / "records") / f"{secrets.token_hex(6)}.json"
        fenced = False
        try:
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
            fresh = Held(compiled, owned, record)
            try:
                if change == "policy":
                    self._next_token(project, compiled.egress)
                    fenced = True
                    await self._bind(project, owned, compiled)
                    await self._install(project, owned, compiled, token=True)
                else:
                    await self._bind(project, owned, compiled)
                    await self._install(project, owned, compiled, token=False)
                    self._next_token(project, compiled.egress)
                    fenced = True
                    await self._install_token(project, owned)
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

    def _providers(self, project: str, egress: direct_mcp.DirectEgress) -> tuple[str, ...]:
        """The providers the connector's endpoints bind that ``[mcp_direct] providers``
        names (CS-6); a binding of another is said, and is not attached."""
        named = set(self.config.mcp_direct.providers if self.config.mcp_direct else ())
        for provider in egress.providers:
            if provider not in named:
                self.say(
                    f"project {project}'s policy binds the provider {provider}, which "
                    "[mcp_direct] providers does not name: it is not attached"
                )
        return tuple(provider for provider in egress.providers if provider in named)

    def _token_file(self, project: str) -> Path:
        return self.directory(project) / TOKEN

    def _next_token(self, project: str, egress: direct_mcp.DirectEgress) -> None:
        """A new token, registered for the project before anything uses it (CS-10): the
        connection that holds the last one takes no new relay from now on."""
        token = secrets.token_urlsafe(32)
        write_private(self._token_file(project), token + "\n")
        register(self.registration(project), token, sorted(egress.servers))

    async def _bind(self, project: str, owned: runtime_owner.Owned, compiled: Compiled) -> None:
        if owned.id is None:
            raise LauncherError(f"project {project}'s connector sandbox {owned.name} has no ID")
        binding = ConnectorBinding(self.api, project, compiled.fence.policy, self.say)
        await binding.bind(owned.id)

    async def _install(
        self, project: str, owned: runtime_owner.Owned, compiled: Compiled, *, token: bool
    ) -> None:
        """The connector's settings, and its token when it has one yet, into its sandbox."""
        directory = self.directory(project)
        write_private(directory / SETTINGS, settings(self.config, project, compiled.egress) + "\n")
        files = [(directory / SETTINGS, SETTINGS)]
        if token:
            files.append((self._token_file(project), TOKEN))
        await runtime_owner.install(
            self.cli,
            owned.name,
            files,
            private=(TOKEN,) if token else (),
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
        self._next_token(project, held.compiled.egress)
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
            while running is not None and running.process.returncode is None:
                if self.clock.monotonic() >= deadline:
                    break
                await self.clock.sleep(1)
            if running is not None:
                await self.supervisor.stop_running(running)
            await self._delete(project, old)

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
        its identity and unbound, and its registration removed."""
        for task in list(self.retiring):
            task.cancel()
        await asyncio.gather(*self.retiring, return_exceptions=True)
        for held in self.held.values():
            if held.running is not None:
                await self.supervisor.stop_running(held.running)
        self.held.clear()
        for name in await delete_recorded(self.config, self.layout, self.api):
            self.say(f"deleted the connector sandbox {name}")
