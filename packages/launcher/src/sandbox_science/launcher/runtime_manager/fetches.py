# SPDX-License-Identifier: MIT
"""The fetch sandboxes the Kubernetes runtime manager makes for the managed skill sources
(docs/specs/managed-connectors-and-skills.md, MC-35 to MC-37).

At each poll the manager asks control for the open fetches (``GET /managed/fetches`` on
its listener) and makes them one at a time. It reads the helper policy in force through
the worker (``policy add --helpers``, the project ``HELPERS``): a source whose origin is not
an HTTPS URL on a host the policy's git rules list is ``awaiting_source_host``, and no
sandbox is made for it (F10). Otherwise the policy, compiled under the pool ceiling and
the targets, is narrowed to that one host on port 443 and to no platform service, and a
fetch sandbox, ``ss-fetch-<10 hex>``, is made from it: recorded under ``fetches/`` before it
is created, under Kata, labelled for ``HELPERS`` and the fetch, mounting the fetches' claim
read-only so that OpenShell gives it no workspace claim, attached to no provider, and
bound through the worker to the revision it was compiled from, so that the middleware
admits only git upload-pack to the listed hosts. The fetch program (``fetch_program``) runs
there with today's limits and writes its result, which the manager reads, at most
``RESULT_BYTES``, then deletes and unbinds the sandbox and hands the result to control
(``POST /managed/fetches/{id}/result``), which checks it against its commit before it
keeps anything. A sandbox whose deletion is not confirmed keeps its record, and is
deleted again at each poll before any other fetch is made.

What the sandbox answers decides nothing but the result's bytes: the manager parses none
of it.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.clock import wait_or_sleep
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
from sandbox_science.policy.openshell import (
    CompileError,
    Endpoint,
    compile_sandbox,
    load_targets,
)

from . import fetch_program
from .control import ControlClient, PendingFetch
from .fence import Reader
from .settings import ManagerFetches, RuntimeManagerSettings

FETCH_PREFIX: Final = "ss-fetch-"
FETCH_LABEL: Final = "sandbox-science.io/fetch"
RESULT_BYTES: Final = 48 * 1024 * 1024
"""A fetch's result, read from the sandbox at most."""
FETCH_SECONDS: Final = 600.0
"""How long the fetch program may run in its sandbox."""
BATCH: Final = 4
"""The most fetches made at one poll: the rest wait for the next, each fetch's sandbox up
to ``FETCH_SECONDS``, so that a poll's batch never holds the helper sandboxes for long."""
_ERROR_BYTES: Final = 4096
_EGRESS: Final = "sandbox-science-egress"
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def https_host(origin: str) -> str | None:
    """The host of an ``https://`` origin without a user name, in lower case; None for any
    other, which no fetch sandbox reaches."""
    try:
        parts = urlsplit(origin)
        host = parts.hostname
    except ValueError:
        return None
    return host if parts.scheme == "https" and host and "@" not in parts.netloc else None


class FetchSandboxes:
    """The fetches the manager owns, made one at a time at each poll."""

    def __init__(
        self,
        settings: RuntimeManagerSettings,
        *,
        cli: SandboxCli,
        control: ControlClient,
        api: BindingApi,
        read: Reader,
        clock: Clock = SYSTEM_CLOCK,
        poll: float = 30.0,
        say: Callable[[str], None] = print,
        result_bytes: int = RESULT_BYTES,
        fetch_seconds: float = FETCH_SECONDS,
        lock: asyncio.Lock | None = None,
    ) -> None:
        if settings.fetches is None:
            raise LauncherError("the runtime manager has no fetch sandboxes to own")
        self.fetches: ManagerFetches = settings.fetches
        self.root = private_dir(settings.state_dir / "fetches")
        self.cli, self.control, self.api, self.read = cli, control, api, read
        self.clock, self.poll, self.say = clock, poll, say
        self.timeout, self.result_bytes = settings.start_timeout, result_bytes
        self.fetch_seconds = fetch_seconds
        self.lock = lock or asyncio.Lock()
        """Held while a fetch's sandbox lives: the helper sandboxes share one claim, which
        attaches to one node, so an auth sandbox waits for it (``auth``). It is taken for
        one fetch at a time, and ``asyncio.Lock`` hands it to its waiters in turn, so an
        auth job that waits (a refresh before its token's expiry) goes next, not after
        the whole batch."""

    async def keep(self, stopping: asyncio.Event) -> None:
        """Make the open fetches at each poll until ``stopping``, at most ``BATCH`` a poll,
        the helper sandboxes' lock taken for each apart; a fetch's trouble is said and
        tried again at the next."""
        while True:
            try:
                for pending in (await asyncio.to_thread(self.control.fetches))[:BATCH]:
                    async with self.lock:
                        if not await self.sweep():
                            break
                        await self.fetch(pending)
            except (LauncherError, OSError, ValueError) as exc:
                self.say(f"fetches: {error_text(exc)}")
            if await wait_or_sleep(self.clock, stopping, self.poll):
                return

    async def sweep(self) -> bool:
        """Delete each recorded fetch sandbox; whether none is left, as a new one needs."""
        left = False
        for record in sorted(self.root.glob("*.json")):
            store = FileOwnership(record)
            try:
                await self._delete(store, record.stem)
            except LauncherError as exc:
                self.say(f"fetch sandbox of {record.name} is not deleted yet: {error_text(exc)}")
                left = True
        return not left

    async def fetch(self, pending: PendingFetch) -> None:
        """Make one fetch, or say why it waits or failed."""
        answer = await self.read(HELPERS, ())
        found = answer.policy
        if found.revision is None or found.policy is None:
            why = found.error or "the deployment has no helper policy (policy add --helpers)"
            await self._state(pending, "awaiting_source_host", why)
            return
        try:
            loaded = parse_policy(found.policy.encode(), stored=True, source="the helper policy")
            hosts = helper_hosts(loaded).sources
        except PolicyLoadError as exc:
            await self._state(pending, "awaiting_source_host", error_text(exc))
            return
        if loaded.digest != found.revision:
            raise LauncherError(f"the helper policy the worker sent is not {found.revision}")
        host = https_host(pending.origin)
        if host is None or host not in hosts:
            why = f"{host or 'an origin that is not an https URL'} is not in the helper policy"
            await self._state(pending, "awaiting_source_host", why)
            return
        policy = self.root / f"{pending.fetch}.yaml"
        try:
            write_private(policy, await asyncio.to_thread(self._compiled, loaded, host))
        except (LauncherError, CompileError, PolicyLoadError, OSError) as exc:
            # The floor or the ceiling refuses the host, or the operator's files do not
            # compile: it waits for the operator, as a host the policy lacks does.
            await self._state(pending, "awaiting_source_host", error_text(exc))
            return
        record = self.root / f"{pending.fetch}.json"
        store = FileOwnership(record)
        await self._state(pending, "running")
        result: bytes | None = None
        try:
            owned = await create_owned(
                store, self.cli, image=self.fetches.image, policy=policy, timeout=self.timeout,
                driver_config=self.fetches.driver_config(), clock=self.clock,
                binding=ConnectorBinding(self.api, HELPERS, found.revision, say=self.say),
                project=HELPERS, labels={FETCH_LABEL: str(pending.fetch)},
                prefix=FETCH_PREFIX, subject="fetch", shielded=True,
            )  # fmt: skip
            result = await self._run(owned.name, pending)
        except (LauncherError, TimeoutError) as exc:
            # A fetch past its time fails as one git refused does: it is asked again.
            await self._state(pending, "failed", error_text(exc))
        finally:
            policy.unlink(missing_ok=True)
            try:
                await self._delete(store, str(pending.fetch))
            except LauncherError as exc:
                self.say(f"fetch {pending.fetch}'s sandbox is not deleted yet: {error_text(exc)}")
        if result is not None:
            try:
                state = await asyncio.to_thread(self.control.fetched, pending.fetch, result)
            except LauncherError as exc:
                # Control did not take the result, or did not answer in time: the fetch
                # fails rather than being made again at every poll, each time holding one
                # more of control's threads on what it was sent (asked again, it is new).
                await self._state(pending, "failed", f"control did not take the result: {exc}")
                return
            self.say(f"fetch {pending.fetch} of {pending.source}: {state}")

    def _compiled(self, loaded: LoadedPolicy, host: str) -> str:
        """The helper policy compiled for a sandbox, then narrowed to ``host`` on port 443:
        no other source's host, no package cache, no platform service."""
        fetches = self.fetches
        compiled = compile_sandbox(
            loaded,
            load_targets(fetches.targets_file).sandbox,
            ceiling=load_ceiling(fetches.ceiling_file),
            # The deployment's floor, as the worker compiles under it (policy add).
            floor=fetches.floor(),
            kubernetes_placement=True,
        ).policy
        egress = compiled.network_policies.get(_EGRESS)
        kept: tuple[Endpoint, ...] = tuple(
            e.model_copy(update={"ports": (443,)})
            for e in (egress.endpoints if egress is not None else ())
            if e.host == host
        )
        if egress is None or not kept:
            raise LauncherError(f"the helper policy compiles no endpoint for {host}")
        narrowed = {_EGRESS: egress.model_copy(update={"endpoints": kept})}
        return compiled.model_copy(update={"network_policies": narrowed}).to_yaml()

    async def _run(self, name: str, pending: PendingFetch) -> bytes:
        """The fetch program's result, read to its end within ``result_bytes``."""
        argv = [
            self.cli.cli, "sandbox", "exec", "-n", name, "--no-tty", "--no-login-shell", "--",
            self.fetches.python, "-I", "-c", Path(fetch_program.__file__).read_text(),
            pending.origin, pending.ref or "", pending.path or "", "https",
        ]  # fmt: skip
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=dict(self.cli.env), start_new_session=True,
        )  # fmt: skip
        stdout, stderr = process.stdout, process.stderr
        if stdout is None or stderr is None:  # pragma: no cover - both are piped above
            raise LauncherError("the fetch program's output is not piped")

        async def ended() -> tuple[bytes, bytes, int]:
            out, err = await asyncio.gather(
                _bounded(stdout, self.result_bytes), _bounded(stderr, _ERROR_BYTES)
            )
            return out, err, await process.wait()

        try:
            # One deadline for its output and its exit: a program that closes its output and
            # goes on, or a CLI that stalls after it, is stopped as one that writes on.
            out, err, code = await asyncio.wait_for(ended(), self.fetch_seconds)
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        if code != 0:
            # The sandbox's words, shown in the manager's log and control's record: no
            # control or escape character of them.
            said = err.decode(errors="replace").strip().splitlines() or [""]
            last = " ".join(_CONTROL.sub(" ", said[-1]).split()) or f"exit {code}"
            raise LauncherError(f"the fetch program failed: {last[:300]}")
        return out

    async def _delete(self, store: FileOwnership, fetch: str) -> None:
        owned = store.read()
        await delete_recorded(
            store, self.cli, timeout=self.timeout, clock=self.clock,
            binding=WorkerBinding(self.api, HELPERS, say=self.say),
            reconcile_absent=True, subject=f"fetch {fetch}",
        )  # fmt: skip
        if owned is not None:
            self.say(f"deleted fetch {fetch}'s sandbox {owned.name}")

    async def _state(self, pending: PendingFetch, state: str, why: str = "") -> None:
        await asyncio.to_thread(self.control.fetch_state, pending.fetch, state, why)
        if why:
            self.say(f"fetch {pending.fetch} of {pending.source}: {state}: {why}")


async def _bounded(stream: asyncio.StreamReader, limit: int) -> bytes:
    """``stream`` to its end; past ``limit`` bytes, refused."""
    read = bytearray()
    while chunk := await stream.read(1 << 20):
        read += chunk
        if len(read) > limit:
            raise LauncherError(f"the fetch's output is over {limit} bytes")
    return bytes(read)
