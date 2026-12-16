# SPDX-License-Identifier: MIT
"""The auth sandboxes the Kubernetes runtime manager makes for the registrar's auth jobs
(docs/specs/managed-connectors-and-skills.md, MC-52), as it makes fetch sandboxes
(``fetches``, MC-36): no trusted Pod reaches the internet, so a connection's discovery,
registration and exchange are made from a sandbox of their own.

The auth hosts are the helper policy's ``http`` rules (``policy add --helpers``, the project
``HELPERS``), read through the worker and checked against their digest; while there is no
helper policy every job waits. For a job, the policy is compiled as a research sandbox's
under the pool ceiling, the targets and the deployment's floor, and narrowed to the auth
hosts' endpoints on port 443 and to no platform service; an auth sandbox, ``ss-auth-<10
hex>``, is made from it, recorded under ``auth/`` before it is created, under Kata, labelled
for ``HELPERS`` and the job, mounting the fetches' claim read-only (one helper sandbox at a
time, ``lock``, since that claim attaches to one node), attached to no provider, and bound
through the worker to the revision it was compiled from. The job's process
(``oauth_job``) makes its requests there, through ``oauth_http``; the sandbox is deleted and
unbound once it is done, and a record whose deletion is not confirmed is deleted again
before the next job.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Final

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.launcher.config import LauncherError, error_text
from sandbox_science.launcher.runtime_binding import BindingApi, ConnectorBinding, WorkerBinding
from sandbox_science.launcher.runtime_owner import (
    FileOwnership,
    SandboxCli,
    create_owned,
    delete_recorded,
)
from sandbox_science.launcher.state import private_dir, write_private
from sandbox_science.policy import LoadedPolicy, PolicyLoadError, load_ceiling, parse_policy
from sandbox_science.policy.helpers import HELPERS, helper_hosts
from sandbox_science.policy.openshell import CompileError, Endpoint, compile_sandbox, load_targets

from .fence import Reader
from .fetches import FETCH_SECONDS
from .settings import ManagerFetches, RuntimeManagerSettings

AUTH_PREFIX: Final = "ss-auth-"
AUTH_LABEL: Final = "sandbox-science.io/auth"
_EGRESS: Final = "sandbox-science-egress"


class AuthSandboxes:
    """The runtime manager's auth sandboxes, one at a time (``oauth_registrar.AuthHelpers``)."""

    def __init__(
        self,
        settings: RuntimeManagerSettings,
        *,
        cli: SandboxCli,
        api: BindingApi,
        read: Reader,
        lock: asyncio.Lock,
        clock: Clock = SYSTEM_CLOCK,
        say: Callable[[str], None] = print,
    ) -> None:
        if settings.fetches is None:
            raise LauncherError("the runtime manager has no helper sandboxes ([fetches])")
        self.fetches: ManagerFetches = settings.fetches
        self.root = private_dir(settings.state_dir / "auth")
        self.cli, self.api, self.read, self.lock = cli, api, read, lock
        self.clock, self.say, self.timeout = clock, say, settings.start_timeout
        self._policy: tuple[LoadedPolicy, str] | None = None

    @property
    def python(self) -> str:
        return self.fetches.python

    @property
    def longest_wait(self) -> float:
        """The longest a job waits for the helper sandboxes while a fetch holds them: its
        sandbox's start, the fetch program's run and its deletion, in seconds."""
        return FETCH_SECONDS + 2 * self.timeout

    async def hosts(self) -> frozenset[str]:
        """The helper policy's auth hosts; a ``LauncherError`` saying why there are none."""
        found = (await self.read(HELPERS, ())).policy
        if found.revision is None or found.policy is None:
            raise LauncherError(
                found.error or "the deployment has no helper policy (policy add --helpers)"
            )
        try:
            loaded = parse_policy(found.policy.encode(), stored=True, source="the helper policy")
            hosts = helper_hosts(loaded).auth
        except PolicyLoadError as exc:
            raise LauncherError(error_text(exc)) from None
        if loaded.digest != found.revision:
            raise LauncherError(f"the helper policy the worker sent is not {found.revision}")
        self._policy = (loaded, found.revision)
        return hosts

    @asynccontextmanager
    async def sandbox(self, job: str) -> AsyncGenerator[str]:
        """An auth sandbox for ``job``, deleted and unbound once it is done."""
        async with self.lock:
            await self.sweep()
            if self._policy is None:
                await self.hosts()
            assert self._policy is not None  # noqa: S101 - read just now
            loaded, revision = self._policy
            policy = self.root / f"{job}.yaml"
            try:
                write_private(policy, await asyncio.to_thread(self._compiled, loaded))
            except (CompileError, PolicyLoadError, OSError) as exc:
                raise LauncherError(
                    f"the helper policy does not compile: {error_text(exc)}"
                ) from None
            store = FileOwnership(self.root / f"{job}.json")
            try:
                owned = await create_owned(
                    store, self.cli, image=self.fetches.image, policy=policy,
                    timeout=self.timeout, driver_config=self.fetches.driver_config(),
                    clock=self.clock,
                    binding=ConnectorBinding(self.api, HELPERS, revision, say=self.say),
                    project=HELPERS, labels={AUTH_LABEL: job}, prefix=AUTH_PREFIX,
                    subject="auth job", shielded=True,
                )  # fmt: skip
                yield owned.name
            finally:
                policy.unlink(missing_ok=True)
                try:
                    await self._delete(store, job)
                except LauncherError as exc:
                    self.say(f"auth job {job}'s sandbox is not deleted yet: {error_text(exc)}")

    async def sweep(self) -> None:
        """Delete each recorded auth sandbox; one whose deletion is not confirmed holds the
        next job back, as a fetch's does."""
        for record in sorted(self.root.glob("*.json")):
            await self._delete(FileOwnership(record), record.stem)

    def _compiled(self, loaded: LoadedPolicy) -> str:
        """The helper policy compiled for a sandbox, narrowed to its auth hosts on 443: no
        skill source's host, no package cache, no platform service."""
        fetches = self.fetches
        hosts = helper_hosts(loaded).auth
        compiled = compile_sandbox(
            loaded,
            load_targets(fetches.targets_file).sandbox,
            ceiling=load_ceiling(fetches.ceiling_file),
            floor=fetches.floor(),
            kubernetes_placement=True,
        ).policy
        egress = compiled.network_policies.get(_EGRESS)
        kept: tuple[Endpoint, ...] = tuple(
            e.model_copy(update={"ports": (443,)})
            for e in (egress.endpoints if egress is not None else ())
            if e.host in hosts
        )
        if egress is None or not kept:
            raise LauncherError("the helper policy compiles no endpoint for its auth hosts")
        narrowed = {_EGRESS: egress.model_copy(update={"endpoints": kept})}
        return compiled.model_copy(update={"network_policies": narrowed}).to_yaml()

    async def _delete(self, store: FileOwnership, job: str) -> None:
        owned = store.read()
        await delete_recorded(
            store, self.cli, timeout=self.timeout, clock=self.clock,
            binding=WorkerBinding(self.api, HELPERS, say=self.say),
            reconcile_absent=True, subject=f"auth job {job}",
        )  # fmt: skip
        if owned is not None:
            self.say(f"deleted auth job {job}'s sandbox {owned.name}")
