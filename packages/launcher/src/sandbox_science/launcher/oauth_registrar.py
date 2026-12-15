# SPDX-License-Identifier: MIT
"""The registrar's part of the managed ``oauth`` servers' connections
(docs/specs/managed-connectors-and-skills.md, MC-52 to MC-59): the Kubernetes runtime
manager, or the launcher on a host, makes the auth jobs control asks, hands each
connection's tokens to the gateway, and watches its refresh.

At each poll it asks control what there is to do (``GET /managed/connections``), each item
apart from the others, its trouble said once for each new reason:

- **A discovery or an exchange** runs in a process of its own (``oauth_job``), hardened
  as ``sealed_provider``'s is, which opens what is sealed with the registrar's key and makes
  the requests: in Kubernetes through an auth sandbox the runtime manager makes for the job
  and deletes after it (``AuthHelpers``, ``runtime_manager.auth``), on a host from the
  process itself to the hosts ``[mcp_direct] auth_hosts`` lists. A server whose URL is on
  no listed host waits, ``awaiting_auth_hosts``, and no process starts. This process never
  holds a code, a verifier or a token. Trouble met before a code was sent leaves the job to
  the next poll; an exchange's outcome is remembered before control is told
  (``oauth-exchanged.json``), so that a report lost is made again rather than a code spent
  twice; and after one that updated an existing provider (a reconnect, a new refresh
  epoch, whose handles fail closed in running processes), each connector that attaches it
  is attached again (``reattach``, MC-58).
- **A refresh configuration to delete** (a disconnect, MC-59): ``provider refresh delete``;
  the provider itself is deleted with the registrar's credentials' providers, once no
  connector sandbox attaches it (``registrar``, MC-45).
- **Each connected server** is watched: its access token's expiry, from the gateway's
  listing (``credential_expires_at_ms``), and its refresh's status, from ``provider refresh
  status``, reported when either changes; a refresh parked as ``reauthorize`` or
  ``fix_configuration`` makes it ``reconnect_needed`` (MC-58). A provider's revision moves
  at every mint, so it is read for nothing here (lab F21).
- **Quiet-moment rotation** (MC-57). Lab F21 found on OpenShell 0.1.12 that both the
  gateway's own refresh and ``provider refresh rotate`` close every established connection
  that carried the token, idle ones too, about 5 s after the mint, when each sandbox applies
  the change at its settings poll; that the gateway sweeps every 60 s, minting between
  ``refresh_before`` (120 s) and 60 s before expiry; and that a running process's
  placeholder resolves the new token on its next connection. So from ``QUIET`` before the
  token's expiry the registrar pauses new calls to the server's connectors (control's hub
  holds them within their own wait, CS-34), waits up to ``DRAIN`` for those in flight to
  end, and if they do, rotates, keeps the calls paused ``HOLD`` more, past the sandboxes'
  settings poll (``rotate`` takes no ``--wait`` on 0.1.12), and lets them go: a pause of
  seconds a token lifetime, costing only idle connections, which the connectors' client
  opens again. If calls stay in flight it lets them go and tries at its next poll; from
  ``FORCED`` before expiry it rotates whatever is in flight; within ``LEFT`` of it, the
  gateway's sweep may fire first, and it leaves the refresh to the gateway. No connector is
  attached again for a rotation: its control connection carries no credential, and its
  placeholder stays good. A call answered 401 has it rotate once at its next poll, and a
  rotation that then fails is ``reconnect_needed`` (MC-58).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol, cast
from urllib.parse import urlsplit

from pydantic import Field, ValidationError

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.contracts.model import Contract
from sandbox_science.contracts.oauth import (
    ACCESS_KEY,
    PAUSE_MOST,
    CallsAnswer,
    CallsAsked,
    ConnectionReport,
    Discovered,
    DiscoveryJob,
    Exchanged,
    ExchangeJob,
    ManagedConnections,
    Recovery,
    Refreshed,
    Unrefresh,
    Unrefreshed,
    Watched,
)
from sandbox_science.contracts.sealing import WriteId

from . import oauth_job
from .access_provider import provider_names
from .config import LauncherError, error_text
from .registrar import OpenShellCli, absolute, steady
from .state import write_private

POLL: Final = 30.0
TIMEOUT: Final = 900.0
"""How long one auth job's process may take: its requests, each within 30 s, and its
OpenShell commands, each within their own bound; past it, it is killed with every command
it started."""
QUIET: Final = 15 * 60 * 1000
"""How long before the access token's expiry the quiet window opens, in milliseconds."""
FORCED: Final = 4 * 60 * 1000
"""From this long before expiry the rotation is made whatever is in flight: a minute and
more before the gateway's sweep may fire (``LEFT`` and its 60 s)."""
LEFT: Final = 3 * 60 * 1000
"""Within this long of expiry the gateway's own refresh may come first (``refresh_before``
120 s, its sweep every 60 s, lab F21): the registrar leaves it the refresh."""
GAP: Final = 5 * 60 * 1000
"""A server's token is rotated again no sooner, whatever its lifetime."""
DRAIN: Final = 60.0
"""How long a quiet attempt waits for the server's calls in flight to end."""
HOLD: Final = 15.0
"""How long calls stay paused after the rotation: each sandbox applies it at its settings
poll, 4.2 to 6.2 s after the mint in lab F21, so at least 10 s."""
MEMORY: Final = "oauth-exchanged.json"
_ANSI: Final = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_WORD: Final = re.compile(r"[a-z0-9_-]{1,64}")
_RECOVERY: Final = frozenset({"retry", "reauthorize", "fix_configuration", "investigate"})


class ConnectionsControl(Protocol):
    """Control's routes for the registrar's connections (``HostControl``, the runtime
    manager's ``ControlClient``)."""

    def connections(self) -> ManagedConnections: ...

    def connection_report(self, server: str, report: ConnectionReport) -> None: ...

    def calls(self, server: str, asked: CallsAsked) -> CallsAnswer: ...


class AuthHelpers(Protocol):
    """The runtime manager's auth sandboxes (``runtime_manager.auth.AuthSandboxes``)."""

    @property
    def python(self) -> str: ...

    async def hosts(self) -> frozenset[str]: ...

    def sandbox(self, job: str) -> AbstractAsyncContextManager[str]: ...


class Exchange(Contract):
    """An exchange the registrar made, remembered before control is told of it."""

    attempt: WriteId
    report: Exchanged
    updated: bool = False


class Memory(Contract):
    servers: dict[str, Exchange] = Field(default_factory=dict[str, Exchange])


@dataclass
class _Said:
    last: dict[str, str] = field(default_factory=dict[str, str])

    def new(self, subject: str, text: str) -> bool:
        if self.last.get(subject) == text:
            return False
        self.last[subject] = text
        return True


class OAuthRegistrar:
    """One owner's registrar of the ``oauth`` connections."""

    def __init__(
        self,
        *,
        key_file: Path,
        cli: OpenShellCli,
        control: ConnectionsControl,
        reattach: Callable[[str], Awaitable[None]],
        memory: Path,
        hosts: frozenset[str] = frozenset(),
        private: frozenset[str] = frozenset(),
        helpers: AuthHelpers | None = None,
        sandboxed: bool = False,
        say: Callable[[str], None] = print,
        python: str = sys.executable,
        timeout: float = TIMEOUT,
        clock: Clock = SYSTEM_CLOCK,
        poll: float = POLL,
        drain: float = DRAIN,
        hold: float = HOLD,
    ) -> None:
        self.key_file, self.cli, self.control, self.reattach = key_file, cli, control, reattach
        self.memory_file, self.listed, self.helpers = memory, hosts, helpers
        self.private = private
        """The auth hosts that may resolve to addresses that are not public, on a host."""
        self.sandboxed = sandboxed
        """The requests are made from auth sandboxes alone (Kubernetes), never from here."""
        self.say, self.python, self.timeout = say, python, timeout
        self.clock, self.poll, self.drain, self.hold = clock, poll, drain, hold
        self.said = _Said()
        self.reported: dict[str, Refreshed] = {}
        self.rotated_at: dict[str, float] = {}
        self._never = asyncio.Event()

    async def keep(self, stopping: asyncio.Event) -> None:
        """Do what control asks at each poll until ``stopping``."""
        while True:
            try:
                await self.once()
            except (LauncherError, OSError, ValueError) as exc:
                if self.said.new("poll", error_text(exc)):
                    self.say(f"connections: {error_text(exc)}")
            if await wait_or_sleep(self.clock, stopping, self.poll):
                return

    async def once(self) -> None:
        answer = await asyncio.to_thread(self.control.connections)
        self.said.last.pop("poll", None)
        work: list[tuple[str, Callable[[], Awaitable[None]]]] = [
            *((f"server:{job.server}", _bound(self._discover, job)) for job in answer.discover),
            *((f"server:{job.server}", _bound(self._exchange, job)) for job in answer.exchange),
            *((f"server:{job.server}", _bound(self._unrefresh, job)) for job in answer.unrefresh),
        ]
        for subject, step in work:
            try:
                await step()
            except (LauncherError, OSError, ValueError) as exc:
                if self.said.new(subject, error_text(exc)):
                    self.say(f"{subject.replace(':', ' ')}'s connection: {error_text(exc)}")
        if not answer.watch:
            return
        listing = await self.cli.json("provider", "list")
        for watched in answer.watch:
            try:
                await self._watch(watched, listing)
            except (LauncherError, OSError, ValueError) as exc:
                if self.said.new(f"watch:{watched.server}", error_text(exc)):
                    self.say(f"server {watched.server}'s refresh: {error_text(exc)}")

    # Discovery and exchange.

    async def _hosts(self) -> frozenset[str]:
        return await self.helpers.hosts() if self.helpers is not None else self.listed

    async def _discover(self, job: DiscoveryJob) -> None:
        if self.sandboxed and self.helpers is None:
            why = (
                "the runtime manager makes a connection's requests from helper sandboxes "
                "alone, which the site's [fetches] configures"
            )
            await self._report(
                job.server, Discovered(write=job.write, outcome="failed", reason=why)
            )
            return
        host = (urlsplit(job.url).hostname or "").lower()
        try:
            hosts = await self._hosts()
        except LauncherError as exc:
            # No helper policy yet, or one that does not read: the operator's to store.
            said = Discovered(
                write=job.write, outcome="awaiting_auth_hosts", host=host, reason=error_text(exc)
            )
            await self._report(job.server, said)
            return
        if host not in hosts:
            # No process, no sandbox: the operator lists the host first (MC-13).
            said = Discovered(
                write=job.write,
                outcome="awaiting_auth_hosts",
                host=host,
                reason=f"{host} is not among the auth hosts this deployment's helper policy lists",
            )
            await self._report(job.server, said)
            return
        found = await self._job({"discover": job.model_dump(mode="json")}, job.write, hosts)
        if found is None:
            return
        try:
            said = Discovered.model_validate(found)
        except ValidationError:
            raise LauncherError("the auth job answered no discovery") from None
        await self._report(job.server, said)
        self.say(f"server {job.server}'s discovery: {said.outcome}")

    async def _exchange(self, job: ExchangeJob) -> None:
        memory = self._memory()
        known = memory.servers.get(job.server)
        if known is not None and known.attempt == job.attempt:
            # Made before, its report lost: told again, the code not spent twice.
            if known.updated:
                await self.reattach(job.provider)
            await self._report(job.server, known.report)
            return
        hosts = await self._hosts()
        found = await self._job(
            {"exchange": job.model_dump(mode="json")}, job.attempt, hosts, spend=job
        )
        if found is None:
            return
        try:
            said = Exchanged.model_validate({k: v for k, v in found.items() if k != "updated"})
        except ValidationError:
            raise LauncherError("the auth job answered no exchange") from None
        # A new refresh epoch, the exchange's or a failed reconnect's (``replaced``).
        updated = found.get("updated") is True and (said.outcome == "connected" or said.replaced)
        servers = {**memory.servers, job.server: Exchange(attempt=job.attempt, report=said,
                                                          updated=updated)}  # fmt: skip
        try:
            write_private(self.memory_file, Memory(servers=servers).model_dump_json() + "\n")
        except OSError as exc:
            self.say(f"the registrar's memory {self.memory_file} cannot be saved: {exc.strerror}")
        if updated:
            # A new refresh epoch: handles in running processes fail closed (OpenShell
            # 0.1.12), so each connector that attaches the provider starts again.
            await self.reattach(job.provider)
        await self._report(job.server, said)
        self.say(
            f"server {job.server}'s exchange: {said.outcome}"
            + (f": {said.reason}" if said.reason else "")
        )

    async def _job(
        self,
        payload: Mapping[str, object],
        name: str,
        hosts: frozenset[str],
        *,
        spend: ExchangeJob | None = None,
    ) -> dict[str, object] | None:
        """``payload`` run by ``oauth_job`` in a process of its own, through an auth sandbox
        made for it in Kubernetes: what it came to, or None when it waits (said). An
        exchange's process asks, just before it spends the code, whether it may: yes only
        while control still has ``spend``'s attempt exchanging, with time left past the
        process's own bound to take its outcome."""
        if self.helpers is None:
            return await self._process(payload, hosts, None, name, spend)
        async with self.helpers.sandbox(name) as sandbox:
            return await self._process(payload, hosts, sandbox, name, spend)

    async def _process(
        self,
        payload: Mapping[str, object],
        hosts: frozenset[str],
        sandbox: str | None,
        name: str,
        spend: ExchangeJob | None = None,
    ) -> dict[str, object] | None:
        argv = [
            self.python, "-I", "-m", oauth_job.__name__, "--key", str(self.key_file),
            "--openshell", absolute(self.cli.cli, self.cli.env),
            *(item for host in sorted(hosts) for item in ("--host", host)),
            *(item for host in sorted(self.private) for item in ("--private-host", host)),
        ]  # fmt: skip
        if sandbox is not None and self.helpers is not None:
            argv += ["--sandbox", sandbox, "--python", self.helpers.python]
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=dict(self.cli.env), start_new_session=True,
        )  # fmt: skip
        started = self.clock.monotonic()
        try:
            output, errors = await asyncio.wait_for(
                self._talked(process, payload, spend, started), self.timeout
            )
        except TimeoutError:
            await _ended(process)
            raise LauncherError(f"auth job {name} took over {self.timeout:g} s") from None
        except BaseException:
            await _ended(process)
            raise
        if process.returncode != 0:
            said = steady(errors[-4096:].decode("utf-8", "replace").removeprefix("error: "))
            raise LauncherError(f"auth job {name} waits: {said or process.returncode}")
        try:
            found = json.loads(output)
        except ValueError:
            raise LauncherError(f"auth job {name} answered no outcome") from None
        if not isinstance(found, dict) or "refused" in found:
            raise LauncherError(f"auth job {name} was refused: control's job is not one taken")
        return cast(dict[str, object], found)

    async def _talked(
        self,
        process: asyncio.subprocess.Process,
        payload: Mapping[str, object],
        spend: ExchangeJob | None,
        started: float,
    ) -> tuple[bytes, bytes]:
        """The job's process given ``payload``, each of its questions answered, until it
        ends: its last line of output, and its standard error."""
        stdin, stdout, stderr = process.stdin, process.stdout, process.stderr
        assert stdin is not None  # noqa: S101 - piped
        assert stdout is not None  # noqa: S101 - piped
        assert stderr is not None  # noqa: S101 - piped
        errors = asyncio.create_task(_tail(stderr))
        stdin.write(json.dumps(payload).encode() + b"\n")
        await stdin.drain()
        output = b""
        while line := await stdout.readline():
            try:
                asked = json.loads(line)
            except ValueError:
                asked = None
            if isinstance(asked, dict) and set(cast(dict[str, object], asked)) == {"spend"}:
                go = spend is not None and await self._spendable(spend, started)
                stdin.write(json.dumps({"go": go}).encode() + b"\n")
                await stdin.drain()
                continue
            output = line
        with contextlib.suppress(OSError):
            stdin.close()
        await process.wait()
        return output, await errors

    async def _spendable(self, job: ExchangeJob, started: float) -> bool:
        """Whether control still has ``job``'s attempt exchanging, as it answers now, with
        time left past this process's own bound for control to take its outcome."""
        try:
            answer = await asyncio.to_thread(self.control.connections)
        except (LauncherError, OSError, ValueError):
            return False
        left = self.timeout - (self.clock.monotonic() - started)
        return any(
            found.server == job.server
            and found.attempt == job.attempt
            and found.until - self._now() > left * 1000
            for found in answer.exchange
        )

    async def _unrefresh(self, job: Unrefresh) -> None:
        if job.provider in provider_names(await self.cli.json("provider", "list")):
            await self.cli.run(
                "provider", "refresh", "delete", job.provider, "--credential-key", ACCESS_KEY
            )
        self.reported.pop(job.server, None)
        await self._report(job.server, Unrefreshed())
        self.say(
            f"server {job.server} disconnected: the gateway's refresh configuration is deleted, "
            "and its provider will be once no connector sandbox attaches it"
        )

    async def _report(self, server: str, report: ConnectionReport) -> None:
        await asyncio.to_thread(self.control.connection_report, server, report)
        self.said.last.pop(f"server:{server}", None)

    # Watching, and quiet-moment rotation (MC-57).

    async def _watch(self, watched: Watched, listing: object) -> None:
        if watched.provider not in provider_names(listing):
            # Deleted under it (by hand, or a deletion that raced a reconnect): nothing
            # serves its calls until it is connected again.
            gone = Refreshed(
                status="missing",
                recovery="reauthorize",
                failure="provider_missing",
                reason=f"the gateway has no provider {watched.provider}: connect it again",
            )
            if gone != self.reported.get(watched.server):
                await self._report(watched.server, gone)
                self.reported[watched.server] = gone
            return
        expires = expiry_of(listing, watched.provider)
        now = self._now()
        due = self.due(watched, expires, now)
        rotated, reason = False, ""
        if due is not None:
            try:
                rotated = await self._rotate(watched, quiet=due == "quiet")
            except (LauncherError, OSError) as exc:
                reason = f"its rotation failed: {error_text(exc)}"
                rotated = watched.rotate  # a 401's one rotation was made, and failed
            if rotated:
                self.rotated_at[watched.server] = now
                expires = expiry_of(await self.cli.json("provider", "list"), watched.provider)
        text = await self.cli.run(
            "provider", "refresh", "status", watched.provider, "--credential-key", ACCESS_KEY
        )
        found = refresh_status(text, watched.provider)
        if found is None:
            reason = reason or "the gateway's refresh status of its token could not be read"
            found = (None, None, None)
        status, recovery, failure = found
        report = Refreshed(
            status=status,
            recovery=recovery,
            failure=failure,
            expires_at=expires,
            rotated=rotated,
            reason=reason,
        )
        if rotated or report != self.reported.get(watched.server):
            await self._report(watched.server, report)
            self.reported[watched.server] = report
            if recovery is not None:
                self.say(f"server {watched.server}'s refresh: {status}, {recovery} ({failure})")

    def due(self, watched: Watched, expires: int | None, now: int) -> str | None:
        """Whether the server's token is rotated now, ``quiet`` or ``forced``: never within
        ``LEFT`` of its expiry, when the gateway's own sweep may come first, nor within
        ``GAP`` of its last rotation; once a 401 asked one, at the next quiet moment, as any
        other; else by its expiry, from ``QUIET`` before it; and forced, whatever is in
        flight, from ``FORCED``."""
        left = expires - now if expires is not None else None
        if left is not None and left <= LEFT:
            return None
        if now - self.rotated_at.get(watched.server, -math.inf) < GAP:
            return None
        if left is not None and left <= FORCED:
            return "forced"
        if watched.rotate:
            return "quiet"
        if left is None:
            return None
        return "quiet" if left <= QUIET else None

    async def _rotate(self, watched: Watched, *, quiet: bool) -> bool:
        """Rotate the server's token at a quiet moment: its new calls paused, those in flight
        waited for up to ``DRAIN`` (unless forced), the rotation made, and the calls kept
        paused ``HOLD`` more; whether it was made."""
        answer = await self._calls(watched.server, CallsAsked(pause=PAUSE_MOST))
        try:
            if quiet:
                started = self.clock.monotonic()
                while answer.in_flight > 0:
                    if self.clock.monotonic() - started >= self.drain:
                        self.say(
                            f"server {watched.server}'s calls stayed in flight {self.drain:g} s: "
                            "its rotation waits for the next poll"
                        )
                        return False
                    await wait_or_sleep(self.clock, self._never, 1.0)
                    answer = await self._calls(watched.server, CallsAsked(pause=PAUSE_MOST))
            await self.cli.run(
                "provider", "refresh", "rotate", watched.provider, "--credential-key", ACCESS_KEY
            )
            # Each sandbox applies the new token at its settings poll, about 5 s after the
            # mint: a call begun before that would be cut, so they wait until it has.
            await wait_or_sleep(self.clock, self._never, self.hold)
            self.say(f"server {watched.server}'s token rotated at a quiet moment")
            return True
        finally:
            try:
                await self._calls(watched.server, CallsAsked(resume=True))
            except (LauncherError, OSError) as exc:
                # Control ends the pause at its own time whatever happens here.
                self.say(f"server {watched.server}'s calls are not resumed yet: {error_text(exc)}")

    async def _calls(self, server: str, asked: CallsAsked) -> CallsAnswer:
        return await asyncio.to_thread(self.control.calls, server, asked)

    def _now(self) -> int:
        return int(self.clock.now().timestamp() * 1000)

    def _memory(self) -> Memory:
        try:
            return Memory.model_validate_json(self.memory_file.read_bytes())
        except FileNotFoundError:
            return Memory()
        except (OSError, ValidationError) as exc:
            if self.said.new("memory", str(exc)[:200]):
                self.say(f"the registrar's memory {self.memory_file} is begun anew: {exc}")
            return Memory()


def expiry_of(listing: object, provider: str) -> int | None:
    """The access token's expiry the gateway's listing gives (``credential_expires_at_ms``,
    OpenShell 0.1.12), in milliseconds, or None."""
    found = cast(dict[str, object], listing) if isinstance(listing, dict) else {}
    items = found.get("providers")
    for item in cast(list[object], items) if isinstance(items, list) else []:
        entry = cast(dict[str, object], item) if isinstance(item, dict) else {}
        if entry.get("name") != provider:
            continue
        times = entry.get("credential_expires_at_ms")
        value = cast(dict[str, object], times).get(ACCESS_KEY) if isinstance(times, dict) else None
        if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 2**53:
            return value
    return None


def refresh_status(
    text: str, provider: str
) -> tuple[str | None, Recovery | None, str | None] | None:
    """The status, recovery action and failure code of ``provider``'s access token in
    ``provider refresh status``'s table (OpenShell 0.1.12 prints no JSON of it), each None
    for ``-`` or a word that is not one; None when no row names it, or the table cannot be
    read."""
    lines = [_ANSI.sub("", line).strip() for line in text.splitlines() if line.strip()]
    header = next(
        (i for i, line in enumerate(lines) if line.startswith("PROVIDER") and "RECOVERY" in line),
        None,
    )
    if header is None:
        return None
    names = re.split(r"\s{2,}", lines[header])
    for line in lines[header + 1 :]:
        row = dict(zip(names, re.split(r"\s{2,}", line, maxsplit=len(names) - 1), strict=False))
        if row.get("PROVIDER") == provider and row.get("CREDENTIAL_KEY") == ACCESS_KEY:
            recovery = row.get("RECOVERY")
            return (
                _word(row.get("STATUS")),
                cast(Recovery, recovery) if recovery in _RECOVERY else None,
                _word(row.get("FAILURE_CODE")),
            )
    return None


def _word(value: str | None) -> str | None:
    return value if value is not None and _WORD.fullmatch(value) and value != "-" else None


def memory_file(directory: Path) -> Path:
    return directory / MEMORY


def _bound[T](step: Callable[[T], Awaitable[None]], job: T) -> Callable[[], Awaitable[None]]:
    return lambda: step(job)


async def _tail(stream: asyncio.StreamReader, keep: int = 4096) -> bytes:
    """What ``stream`` gave until its end, its last ``keep`` bytes alone kept."""
    kept = b""
    while chunk := await stream.read(65536):
        kept = (kept + chunk)[-keep:]
    return kept


async def _ended(process: asyncio.subprocess.Process) -> None:
    """``process`` and every command it started killed: it leads a session of its own."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        process.kill()
    await process.wait()
