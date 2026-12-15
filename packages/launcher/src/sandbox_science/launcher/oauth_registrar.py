# SPDX-License-Identifier: MIT
"""The registrar's part of the managed ``oauth`` servers' connections
(docs/specs/managed-connectors-and-skills.md, MC-52 to MC-59): the Kubernetes runtime
manager, or the launcher on a host, makes the auth jobs control asks, installs each
connection's access token, refreshes it, and revokes the grant at a disconnect.

At each poll it asks control what there is to do (``GET /managed/connections``), each item
apart from the others, its trouble said once for each new reason:

- **A discovery, an exchange, a refresh or a revocation** runs in a process of its own
  (``oauth_job``), hardened as ``sealed_provider``'s is, which opens what is sealed with the
  registrar's key and makes the requests: in Kubernetes through an auth sandbox the runtime
  manager makes for the job and deletes after it (``AuthHelpers``, ``runtime_manager.auth``),
  on a host from the process itself to the hosts ``[mcp_direct] auth_hosts`` lists. A
  server whose URL is on no listed host waits, ``awaiting_auth_hosts``, and no process
  starts. This process never holds a code, a verifier or a token: what control keeps of a
  grant is its refresh token, sealed in the job's process to the registrar's key (the
  owner's decision of 2026-12-15, MC-57's option C). Trouble met before a code was sent
  leaves the job to the next poll; an exchange's or a refresh's outcome is remembered
  before control is told (``oauth-exchanged.json``), so that a report lost is made again
  rather than a code, or a refresh token the server replaces at each use, spent twice; a
  refresh's is told before anything else refreshes with, revokes or replaces its grant.
- **A revocation** (a disconnect, a server removed or changed, MC-59): the server's new
  calls paused and those in flight drained, the grant's refresh token revoked (RFC 7009)
  and the outcome reported, never silent; trouble that passes is tried again at each poll
  for ``REVOKE_TRYING`` before it is reported as a failure; the provider is deleted with the
  registrar's credentials' providers once no connector sandbox attaches it (``registrar``,
  MC-45).
- **Each connected server** is refreshed by its expiry, which control keeps from its token
  response, at a quiet moment (MC-57). On OpenShell 0.1.12 a token's change closes every
  established connection that carried it, idle ones too, when each sandbox applies the
  change at its settings poll, seconds after it (lab F21); with a stable placeholder,
  which the provider's generated profile declares, a running process's next connections
  carry the new value with no restart, and ``provider update --wait`` returns just after
  the apply, the old connections already closed (lab F22). So from ``QUIET`` before expiry
  the registrar pauses new calls to the server's connectors (control's hub holds them
  within their own wait, CS-34), waits up to ``DRAIN`` for those in flight to end, and if
  they do, refreshes (the job asks the ``refresh_token`` grant and updates the provider
  with ``--wait``) and lets the calls go on as soon as the job returns. If calls stay in
  flight it lets them go and tries at its next poll; from ``FORCED`` before expiry it
  refreshes whatever is in flight, no more often than once in ``GAP``, and within ``LEFT``
  of expiry whatever the gap. No connector is attached again: the registrar pushes onto
  the stable placeholder of its own profile alone, and a provider of another is
  ``reconnect_needed``. A call answered 401 asks one refresh, at the next quiet moment; a
  refresh the grant or the client was refused for, or a provider gone, is
  ``reconnect_needed`` (MC-58); a refresh that failed otherwise is tried again in the
  window, and past the token's expiry control relays none of the server's calls.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import signal
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal, Protocol, cast
from urllib.parse import urlsplit

from pydantic import Field, ValidationError

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.contracts.model import Contract
from sandbox_science.contracts.oauth import (
    PAUSE_MOST,
    CallsAnswer,
    CallsAsked,
    ConnectionReport,
    Discovered,
    DiscoveryJob,
    Exchanged,
    ExchangeJob,
    ManagedConnections,
    Millis,
    Refreshed,
    Registration,
    Revoke,
    Revoked,
    Watched,
)
from sandbox_science.contracts.sealing import Envelope, WriteId

from . import oauth_http, oauth_job
from .access_provider import provider_names
from .config import LauncherError, ReportRefusedError, error_text
from .registrar import OpenShellCli, absolute, steady
from .sealed_provider import type_of
from .state import write_private

POLL: Final = 30.0
TIMEOUT: Final = 900.0
"""How long one auth job's process may take: its requests, each within 30 s, and its
OpenShell commands, each within their own bound; past it, it is killed with every command
it started."""
QUIET: Final = 15 * 60 * 1000
"""How long before the access token's expiry the quiet window opens, in milliseconds."""
FORCED: Final = 4 * 60 * 1000
"""From this long before expiry the refresh is made whatever is in flight."""
LEFT: Final = 3 * 60 * 1000
"""Within this long of expiry a refresh is made whatever the ``GAP``: the margin before the
token expires, past which control relays none of the server's calls."""
GAP: Final = 5 * 60 * 1000
"""A server's token is refreshed again no sooner, but within ``LEFT`` of its expiry."""
DRAIN: Final = 60.0
"""How long a quiet attempt waits for the server's calls in flight to end."""
REVOKE_TRYING: Final = 30 * 60.0
"""How long a revocation that meets trouble that passes is tried again, at each poll,
before it is reported as failed."""
HOLD_MOST: Final = 30 * 60.0
"""How long a report control does not take holds its server's jobs back, in seconds: past
it, the grant the report holds is revoked here, said, and the server's jobs go on."""
RENEW: Final = PAUSE_MOST / 3
"""How often a pause is renewed while a refresh's or a revocation's job runs, in seconds."""
BACKOFF: Final = 60 * 1000
"""How long after a refresh that failed the next may be made, doubling at each that fails
in a row, up to ``BACKOFF_MOST`` (milliseconds): each pauses calls, and in Kubernetes makes
an auth sandbox, and may rotate the refresh token at the authorization server."""
BACKOFF_MOST: Final = 15 * 60 * 1000
UNTIMED: Final = 65 * 60 * 1000
"""The lifetime taken of an access token whose response named none, for its refresh alone
(milliseconds): it is refreshed at a quiet moment from 50 minutes after it was obtained,
and whatever is in flight from 61. Nothing closes its calls by it, and it is pushed with no
expiry, so the gateway places it until the next."""
SALVAGE: Final = 2.0
"""How long a job being stopped is read for a report it handed over to keep, in seconds."""
MEMORY: Final = "oauth-exchanged.json"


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

    @property
    def longest_wait(self) -> float:
        """The longest a job waits for the helper sandboxes another holds, in seconds."""
        ...

    async def hosts(self) -> frozenset[str]: ...

    def sandbox(self, job: str) -> AbstractAsyncContextManager[str]: ...


class Exchange(Contract):
    """An exchange's report the registrar keeps until control has taken it: the
    registration and client secret its grant was issued under, to revoke that grant should
    control refuse the report, and when it was first kept (milliseconds)."""

    attempt: WriteId
    report: Exchanged
    registration: Registration
    secret: Envelope | None = None
    since: Millis


class Refresh(Contract):
    """A refresh's report the registrar keeps until control has taken it: the sealed
    refresh token it spent (its write), which the server may have replaced, the
    registration and client secret the grant was issued under, and when it was first kept
    (milliseconds)."""

    spent: WriteId
    report: Refreshed
    registration: Registration
    secret: Envelope | None = None
    since: Millis


class Memory(Contract):
    servers: dict[str, Exchange] = Field(default_factory=dict[str, Exchange])
    refreshes: dict[str, Refresh] = Field(default_factory=dict[str, Refresh])


type Kind = Literal["servers", "refreshes"]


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
        renew: float = RENEW,
    ) -> None:
        self.key_file, self.cli, self.control = key_file, cli, control
        self.memory_file, self.listed, self.helpers = memory, hosts, helpers
        self.private = private
        """The auth hosts that may resolve to addresses that are not public, on a host."""
        self.sandboxed = sandboxed
        """The requests are made from auth sandboxes alone (Kubernetes), never from here."""
        self.say, self.python, self.timeout = say, python, timeout
        self.clock, self.poll, self.drain, self.renew = clock, poll, drain, renew
        self.said = _Said()
        self.unsaved: str | None = None
        """Why the registrar's memory cannot be saved, at this poll, if it cannot."""
        self.taken: set[tuple[Kind, str, str]] = set()
        """Reports control took that the memory could not be rewritten without."""
        self.helper_wait = int(helpers.longest_wait * 1000) if helpers is not None else 0
        """How much sooner the quiet window opens when each job waits for the helper
        sandboxes, which a fetch may hold that long (milliseconds)."""
        self.reported: dict[str, Refreshed] = {}
        self.rotated_at: dict[str, float] = {}
        self.backoff: dict[str, tuple[int, int]] = {}
        """A server's refreshes that failed in a row, and when the next may be made."""
        self.revoking_since: dict[str, float] = {}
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
        self.unsaved = self._unsaved()
        # A report control has not taken yet is told first; its server's jobs, which it
        # may change (a grant's token replaced, queued or revoked), wait for the next poll.
        waiting = await self._retold()
        steps: dict[str, list[tuple[str, str, Callable[[], Awaitable[None]]]]] = {}
        for subject, said, server, step in (
            *(("server", "connection", job.server, _bound(self._discover, job))
              for job in answer.discover),
            *(("server", "connection", job.server, _bound(self._exchange, job))
              for job in answer.exchange),
            *(("server", "connection", job.server, _bound(self._revoke, job))
              for job in answer.revoke),
        ):  # fmt: skip
            if server not in waiting:
                steps.setdefault(server, []).append((f"{subject}:{server}", said, step))
        watch = [watched for watched in answer.watch if watched.server not in waiting]
        if watch:
            listing = await self.cli.json("provider", "list")
            for watched in watch:
                step = _watched(self._watch, watched, listing)
                steps.setdefault(watched.server, []).append(
                    (f"watch:{watched.server}", "refresh", step)
                )
        # Each server's work apart from the others': one that waits (for the helper
        # sandboxes a fetch holds, say) holds no other back.
        await asyncio.gather(*(self._served(server, done) for server, done in steps.items()))

    async def _served(
        self, server: str, steps: list[tuple[str, str, Callable[[], Awaitable[None]]]]
    ) -> None:
        for subject, said, step in steps:
            try:
                await step()
            except (LauncherError, OSError, ValueError) as exc:
                if self.said.new(subject, error_text(exc)):
                    self.say(f"server {server}'s {said}: {error_text(exc)}")

    # Reports kept until control takes them (MC-57, MC-59).

    async def _retold(self) -> set[str]:
        """Each report kept, told control again: the servers whose jobs wait for the next
        poll, as one told changes what control asks of them. One taken whose memory could
        not be rewritten holds nothing back; it is forgotten again."""
        memory = self._memory()
        kept: list[tuple[str, Kind, Exchange | Refresh]] = [
            *((server, "servers", entry) for server, entry in memory.servers.items()),
            *((server, "refreshes", entry) for server, entry in memory.refreshes.items()),
        ]
        waiting: set[str] = set()
        for server, kind, entry in kept:
            if (kind, server, _identity(entry)) in self.taken:
                self._forget(server, kind)
                continue
            waiting.add(server)
            try:
                await self._retell(server, kind, entry)
            except (LauncherError, OSError, ValueError) as exc:
                if self.said.new(f"retell:{server}", error_text(exc)):
                    self.say(f"server {server}'s report kept: {error_text(exc)}")
        return waiting

    async def _retell(self, server: str, kind: Kind, entry: Exchange | Refresh) -> None:
        """``entry``'s report told: forgotten once control takes it; while control does not
        answer, or answers with trouble, kept for the next poll, for ``HOLD_MOST``; and when
        control refuses it (409, a report no connection can take), or its hold is over, the
        grant the report holds revoked here, as no connection holds it, and said."""
        try:
            await self._report(server, entry.report)
        except ReportRefusedError as exc:
            await self._unclaimed(server, kind, entry, error_text(exc))
            return
        except (LauncherError, OSError) as exc:
            if self._now() - entry.since >= HOLD_MOST * 1000:
                minutes = HOLD_MOST / 60
                why = f"control did not take it for {minutes:g} minutes: {error_text(exc)}"
                await self._unclaimed(server, kind, entry, why)
                return
            if self.said.new(f"retell:{server}", error_text(exc)):
                self.say(f"server {server}'s report is not taken yet: {error_text(exc)}")
            return
        self.said.last.pop(f"retell:{server}", None)
        self._forget(server, kind, entry)

    async def _unclaimed(
        self, server: str, kind: Kind, entry: Exchange | Refresh, why: str
    ) -> None:
        """A report control did not take: the grant it holds revoked, tried at each poll for
        ``REVOKE_TRYING`` while it meets trouble that passes; what came of it said, and told
        control (``Revoked.orphan``), which shows it, if it takes that; then the report
        forgotten, so that its server's jobs go on."""
        grant = entry.report.refresh
        if grant is None:
            self._forget(server, kind, entry)
            self.say(f"server {server}'s report was not taken, and held no grant: {why}")
            return
        job = Revoke(
            server=server, provider=f"ss-mcp-{server}", registration=entry.registration,
            refresh=grant, secret=entry.secret, retired=True,
        )  # fmt: skip
        found = await self._job(
            {"revoke": job.model_dump(mode="json")}, server, await self._hosts(), waits=True
        )
        subject = f"orphan:{grant.write}"
        if found is None:
            since = self.revoking_since.setdefault(subject, self.clock.monotonic())
            if self.clock.monotonic() - since < REVOKE_TRYING:
                return  # said: tried again at the next poll
            minutes = REVOKE_TRYING / 60
            said = Revoked(
                outcome="failed", reason=f"its revocation met trouble for {minutes:g} minutes",
                retired=grant.write, orphan=True,
            )  # fmt: skip
        else:
            try:
                said = Revoked.model_validate(found).model_copy(
                    update={"retired": grant.write, "orphan": True}
                )
            except ValidationError:
                raise LauncherError("the auth job answered no revocation") from None
        self.say(
            f"server {server}: control did not take a report holding a grant no connection "
            f"holds ({why}); that grant was {said.outcome}"
            + (f" ({said.reason})" if said.reason else "")
        )
        try:
            await self._report(server, said)  # shown with the connection's revocations
        except (LauncherError, OSError) as exc:
            # Said here alone: control takes none of it, and the server's jobs go on.
            self.say(f"server {server}: control was not told of it either: {error_text(exc)}")
        self.revoking_since.pop(subject, None)
        self._forget(server, kind, entry)

    def _kept_refresh(self, watched: Watched) -> Callable[[object], bool]:
        """What keeps the report a refresh's job hands over once the server issued a refresh
        token, before the job does anything else with it: kept here, synchronously, so that
        nothing between the line read and the memory saved can lose it."""

        def keep(raw: object) -> bool:
            try:
                report = Refreshed.model_validate(raw)
            except ValidationError:
                return False
            if report.spent != watched.refresh.write or report.refresh is None:
                return False
            return self._keep_refresh(watched, report)

        return keep

    def _kept_exchange(self, job: ExchangeJob) -> Callable[[object], bool]:
        """What keeps the report an exchange's job hands over once it has a grant."""

        def keep(raw: object) -> bool:
            try:
                report = Exchanged.model_validate(raw)
            except ValidationError:
                return False
            if report.attempt != job.attempt or report.refresh is None:
                return False
            return self._keep_exchange(job, report)

        return keep

    def _keep_refresh(self, watched: Watched, report: Refreshed) -> bool:
        """``report`` kept until control takes it: whether it was saved."""
        memory = self._memory()
        found = memory.refreshes.get(watched.server)
        since = found.since if found is not None and found.spent == report.spent else self._now()
        entry = Refresh(
            spent=report.spent, report=report, registration=watched.registration,
            secret=watched.secret, since=since,
        )  # fmt: skip
        refreshes = {**memory.refreshes, watched.server: entry}
        return self._remember(memory.model_copy(update={"refreshes": refreshes}))

    def _keep_exchange(self, job: ExchangeJob, report: Exchanged) -> bool:
        """``report`` kept until control takes it: whether it was saved."""
        memory = self._memory()
        found = memory.servers.get(job.server)
        since = found.since if found is not None and found.attempt == job.attempt else self._now()
        entry = Exchange(
            attempt=job.attempt, report=report, registration=job.registration,
            secret=job.secret, since=since,
        )  # fmt: skip
        servers = {**memory.servers, job.server: entry}
        return self._remember(memory.model_copy(update={"servers": servers}))

    def _forget(self, server: str, kind: Kind, entry: Exchange | Refresh | None = None) -> None:
        """A report control took: nothing of it is kept, the file's old bytes overwritten.
        One that cannot be forgotten (the memory not saved) is marked taken here, so that
        it holds its server back no more, and forgotten again at each poll."""
        memory = self._memory()
        found = getattr(memory, kind).get(server)
        if found is None:
            return
        if entry is not None and _identity(found) != _identity(entry):
            return  # another, newer, report of the server's: still to tell
        left = {k: v for k, v in getattr(memory, kind).items() if k != server}
        if self._remember(memory.model_copy(update={kind: left})):
            self.taken.discard((kind, server, _identity(found)))
        else:
            self.taken.add((kind, server, _identity(found)))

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
        if self.unsaved is not None:
            # No code is spent while a grant could not be kept: said, for a connect again.
            why = f"no code was exchanged: the registrar's {self.unsaved}; connect again"
            await self._report(
                job.server, Exchanged(attempt=job.attempt, outcome="failed", reason=why[:2000])
            )
            return
        hosts = await self._hosts()
        found = await self._job(
            {"exchange": job.model_dump(mode="json")}, job.attempt, hosts, spend=job,
            keeper=self._kept_exchange(job),
        )  # fmt: skip
        if found is None:
            return
        try:
            said = Exchanged.model_validate({k: v for k, v in found.items() if k != "updated"})
        except ValidationError:
            raise LauncherError("the auth job answered no exchange") from None
        entry = Exchange(
            attempt=job.attempt, report=said, registration=job.registration, secret=job.secret,
            since=self._now(),
        )  # fmt: skip
        if said.refresh is not None:
            # A grant: kept until control takes it, a report lost told again rather than a
            # code spent twice; a reconnect's update is onto the stable placeholder, so no
            # connector is attached again (lab F22).
            self._keep_exchange(job, said)
            entry = self._memory().servers.get(job.server) or entry
        await self._retell(job.server, "servers", entry)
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
        waits: bool = False,
        keeper: Callable[[object], bool] | None = None,
    ) -> dict[str, object] | None:
        """``payload`` run by ``oauth_job`` in a process of its own, through an auth sandbox
        made for it in Kubernetes: what it came to; with ``waits``, None when it waits
        (said), else a ``LauncherError``. An exchange's process asks, just before it spends
        the code, whether it may: yes only while control still has ``spend``'s attempt
        exchanging, with time left past the process's own bound to take its outcome; and a
        process with a new refresh token hands ``keeper`` the report to keep first."""
        if self.helpers is None:
            return await self._process(
                payload, hosts, None, name, spend, waits=waits, keeper=keeper
            )
        async with self.helpers.sandbox(name) as sandbox:
            return await self._process(
                payload, hosts, sandbox, name, spend, waits=waits, keeper=keeper
            )

    async def _process(
        self,
        payload: Mapping[str, object],
        hosts: frozenset[str],
        sandbox: str | None,
        name: str,
        spend: ExchangeJob | None = None,
        *,
        waits: bool = False,
        keeper: Callable[[object], bool] | None = None,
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
                self._talked(process, payload, spend, started, keeper), self.timeout
            )
        except TimeoutError:
            await _salvaged(process, keeper)
            await _ended(process)
            raise LauncherError(f"auth job {name} took over {self.timeout:g} s") from None
        except BaseException:
            # A report it handed over to keep, and the registrar had not read, is kept first.
            await _salvaged(process, keeper)
            await _ended(process)
            raise
        if process.returncode != 0:
            said = steady(errors[-4096:].decode("utf-8", "replace").removeprefix("error: "))
            why = f"auth job {name} waits: {said or process.returncode}"
            if waits and process.returncode == oauth_job.WAIT:
                if self.said.new(f"server:{name}", why):
                    self.say(why)
                return None
            raise LauncherError(why)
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
        keeper: Callable[[object], bool] | None,
    ) -> tuple[bytes, bytes]:
        """The job's process given ``payload``, each of its questions answered, until it
        ends: its last line of output, and its standard error. A report it hands over to
        keep is kept as the line is read, before anything is awaited."""
        stdin, stdout, stderr = process.stdin, process.stdout, process.stderr
        assert stdin is not None  # noqa: S101 - piped
        assert stdout is not None  # noqa: S101 - piped
        assert stderr is not None  # noqa: S101 - piped
        errors = asyncio.create_task(_tail(stderr))
        stdin.write(json.dumps(payload).encode() + b"\n")
        await stdin.drain()
        output = b""
        while line := await stdout.readline():
            asked = _question(line)
            if asked is not None and set(asked) == {"spend"}:
                go = spend is not None and await self._spendable(spend, started)
                stdin.write(json.dumps({"go": go}).encode() + b"\n")
                await stdin.drain()
                continue
            if asked is not None and set(asked) == {"keep"}:
                go = keeper is not None and keeper(asked["keep"])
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

    async def _revoke(self, job: Revoke) -> None:
        """A grant revoked (MC-59): a disconnected server's, its new calls paused, those in
        flight drained and the pause held while the job runs; or a retired one, which no
        connection holds, with no pause. Trouble that passes is tried again at each poll for
        ``REVOKE_TRYING``, then reported as a failure, never left silent."""
        retired = job.refresh.write if job.retired and job.refresh is not None else None
        subject = retired or job.server
        hosts: frozenset[str] = (
            await self._hosts() if job.registration is not None else frozenset[str]()
        )
        payload = {"revoke": job.model_dump(mode="json")}
        found: dict[str, object] | None
        if job.registration is None or job.refresh is None:
            found = Revoked(outcome="none", reason="the connection held no grant").model_dump(
                mode="json"
            )
        elif retired is not None:
            found = await self._job(payload, job.server, hosts, waits=True)
        else:
            answer = await self._calls(job.server, CallsAsked(pause=PAUSE_MOST))
            try:
                await self._drained(job.server, answer)
                async with self._held(job.server):
                    found = await self._job(payload, job.server, hosts, waits=True)
            finally:
                await self._resumed(job.server)
        if found is None:
            since = self.revoking_since.setdefault(subject, self.clock.monotonic())
            if self.clock.monotonic() - since < REVOKE_TRYING:
                return  # said: tried again at the next poll
            found = Revoked(
                outcome="failed",
                reason=f"the revocation met trouble for {REVOKE_TRYING / 60:g} minutes: "
                f"{self.said.last.get(f'server:{job.server}', 'no answer')}",
                retired=retired,
            ).model_dump(mode="json")
        try:
            said = Revoked.model_validate(found)
        except ValidationError:
            raise LauncherError("the auth job answered no revocation") from None
        self.revoking_since.pop(subject, None)
        if retired is None:
            self.reported.pop(job.server, None)
        await self._report(job.server, said)
        if retired is not None:
            self.say(f"server {job.server}: a grant it no longer held was {said.outcome}")
            return
        self.say(
            f"server {job.server} disconnected: its grant {said.outcome}"
            + (f" ({said.reason})" if said.reason else "")
            + "; its provider is deleted once no connector sandbox attaches it"
        )

    async def _report(self, server: str, report: ConnectionReport) -> None:
        await asyncio.to_thread(self.control.connection_report, server, report)
        self.said.last.pop(f"server:{server}", None)

    # Watching, and quiet-moment rotation (MC-57).

    async def _watch(self, watched: Watched, listing: object) -> None:
        """A connected server's access token refreshed when due (MC-57), no sooner than its
        backoff after refreshes that failed, and its provider checked to be in the gateway,
        of the registrar's own profile."""
        server = watched.server
        unserved = _unserved(watched, listing)
        if unserved is not None:
            gone = Refreshed(
                outcome="failed", failure="provider_missing", spent=watched.refresh.write,
                reason=unserved,
            )  # fmt: skip
            if gone != self.reported.get(server):
                await self._report(server, gone)
                self.reported[server] = gone
            return
        now = self._now()
        due = self.due(watched, watched.expires_at, now)
        failures, retry_at = self.backoff.get(server, (0, 0))
        if due is None or now < retry_at:
            return
        if self.unsaved is not None:
            # No refresh token is spent while the one issued in its place could not be kept.
            said = Refreshed(
                outcome="failed", failure="transient", spent=watched.refresh.write,
                reason=f"no refresh was made: the registrar's {self.unsaved}"[:2000],
            )  # fmt: skip
        else:
            found = await self._refresh(watched, quiet=due == "quiet")
            if found is None:
                return  # calls stayed in flight: tried at the next poll
            said = found
        if said.outcome == "refreshed" or said.refresh is not None:
            self.rotated_at[server] = now  # the gap, a push that failed too
        if said.outcome == "refreshed":
            self.backoff.pop(server, None)
        else:
            wait = min(BACKOFF * 2 ** min(failures, 16), BACKOFF_MOST)
            self.backoff[server] = (failures + 1, now + wait)
        entry = Refresh(
            spent=said.spent, report=said, registration=watched.registration,
            secret=watched.secret, since=now,
        )  # fmt: skip
        if said.refresh is not None:
            # The old refresh token is spent: the one issued in its place must reach
            # control, so it is kept until it has (as the job's hand-over kept it).
            self._keep_refresh(watched, said)
            entry = self._memory().refreshes.get(server) or entry
        await self._retell(server, "refreshes", entry)
        self.reported[server] = said
        if said.outcome == "failed":
            self.say(f"server {server}'s refresh failed ({said.failure}): {said.reason}")

    def due(self, watched: Watched, expires: int | None, now: int) -> str | None:
        """Whether the server's token is refreshed now, ``quiet`` or ``forced``: within
        ``LEFT`` of its expiry, or past it, at once whatever the gap; else never within
        ``GAP`` of its last refresh; from ``FORCED`` before expiry whatever is in flight;
        once a 401 asked one, or from ``QUIET`` before expiry, at a quiet moment. A token
        whose response named no lifetime is taken to expire ``UNTIMED`` after it was
        obtained, for its refresh alone."""
        if expires is None and watched.obtained_at is not None:
            expires = watched.obtained_at + UNTIMED
        quiet = QUIET + self.helper_wait
        left = expires - now if expires is not None else None
        if left is not None and left <= LEFT:
            return "forced"
        if now - self.rotated_at.get(watched.server, -math.inf) < GAP:
            return None
        if left is not None and left <= FORCED:
            return "forced"
        if watched.rotate or (left is not None and left <= quiet):
            return "quiet"
        return None

    async def _refresh(self, watched: Watched, *, quiet: bool) -> Refreshed | None:
        """The server's token refreshed at a quiet moment: none while its token endpoint is
        not an auth host, so that no sandbox is made and no call paused for nothing; else
        its auth sandbox made first in Kubernetes, then its new calls paused, those in
        flight waited for up to ``DRAIN`` (unless forced), the pause held while the job
        refreshes and updates the provider, and the calls let go as soon as the job
        returns; None when calls stayed in flight."""
        server = watched.server
        hosts = await self._hosts()
        if not oauth_http.allowed(watched.registration.token_endpoint, hosts):
            return Refreshed(
                outcome="failed", failure="transient", spent=watched.refresh.write,
                reason="the token endpoint is not among the auth hosts now",
            )  # fmt: skip
        payload = {"refresh": watched.model_dump(mode="json")}
        keeper = self._kept_refresh(watched)

        async def refreshed(sandbox: str | None) -> Refreshed | None:
            answer = await self._calls(server, CallsAsked(pause=PAUSE_MOST))
            try:
                if quiet and not await self._drained(server, answer):
                    return None
                async with self._held(server):
                    found = await self._process(
                        payload, hosts, sandbox, server, None, waits=True, keeper=keeper
                    )
                if found is None:
                    why = self.said.last.get(f"server:{server}") or "its auth job waits"
                    return Refreshed(
                        outcome="failed", failure="transient", spent=watched.refresh.write,
                        reason=why[:2000],
                    )  # fmt: skip
                try:
                    said = Refreshed.model_validate(
                        {k: v for k, v in found.items() if k != "updated"}
                    )
                except ValidationError:
                    raise LauncherError("the auth job answered no refresh") from None
                if found.get("updated") is True:
                    # The update's --wait returned once the sandboxes applied it, which
                    # closed the connections that carried the old token (lab F22: --wait
                    # 0.03 to 0.21 s after the apply, the closing 0.01 to 0.02 s after it):
                    # a call that goes on now opens a connection with the new one. No
                    # margin is kept: in every sample the closing came before --wait
                    # returned, and one short of a settings poll would not cover several
                    # sandboxes on one provider, which are M8's to try.
                    self.say(f"server {server}'s token refreshed at a quiet moment")
                return said
            finally:
                await self._resumed(server)

        if self.helpers is None:
            return await refreshed(None)
        async with self.helpers.sandbox(server) as sandbox:
            return await refreshed(sandbox)

    @contextlib.asynccontextmanager
    async def _held(self, server: str) -> AsyncGenerator[None]:
        """The server's pause renewed every ``renew`` while what it covers runs, so that no
        call goes on before that returns; control ends it at its own time should the
        registrar stop."""

        async def renewed() -> None:
            while True:
                await wait_or_sleep(self.clock, self._never, self.renew)
                try:
                    await self._calls(server, CallsAsked(pause=PAUSE_MOST))
                except (LauncherError, OSError) as exc:
                    if self.said.new(f"pause:{server}", error_text(exc)):
                        self.say(f"server {server}'s pause is not renewed: {error_text(exc)}")

        task = asyncio.create_task(renewed())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _drained(self, server: str, answer: CallsAnswer) -> bool:
        """Whether the server's calls in flight ended within ``DRAIN``, its pause renewed
        meanwhile; said when they did not."""
        started = self.clock.monotonic()
        while answer.in_flight > 0:
            if self.clock.monotonic() - started >= self.drain:
                self.say(
                    f"server {server}'s calls stayed in flight {self.drain:g} s: it waits for "
                    "the next poll"
                )
                return False
            await wait_or_sleep(self.clock, self._never, 1.0)
            answer = await self._calls(server, CallsAsked(pause=PAUSE_MOST))
        return True

    async def _resumed(self, server: str) -> None:
        try:
            await self._calls(server, CallsAsked(resume=True))
        except (LauncherError, OSError) as exc:
            # Control ends the pause at its own time whatever happens here.
            self.say(f"server {server}'s calls are not resumed yet: {error_text(exc)}")

    def _remember(self, memory: Memory) -> bool:
        """``memory`` saved: whether it was, said when it was not."""
        try:
            _scrubbed(self.memory_file, memory.model_dump_json() + "\n")
        except OSError as exc:
            if self.said.new("remember", str(exc.strerror)):
                self.say(
                    f"the registrar's memory {self.memory_file} cannot be saved: {exc.strerror}"
                )
            return False
        self.said.last.pop("remember", None)
        return True

    def _unsaved(self) -> str | None:
        """Why the registrar's memory cannot be saved now, if it cannot: a file beside it
        written and removed, so that no refresh token is spent, nor code, while a new grant
        could not be kept (as a full or read-only disk would have it)."""
        probe = self.memory_file.with_name(f".{self.memory_file.name}.probe")
        try:
            write_private(probe, "kept\n")
            probe.unlink()
        except OSError as exc:
            return f"its memory {self.memory_file} cannot be saved: {exc.strerror}"
        return None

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


def memory_file(directory: Path) -> Path:
    return directory / MEMORY


def _unserved(watched: Watched, listing: object) -> str | None:
    """Why the gateway's provider cannot take the server's refreshed token, if it cannot."""
    if watched.provider not in provider_names(listing):
        # Deleted under it (by hand, or a deletion that raced a reconnect): nothing serves
        # its calls until it is connected again.
        return f"the gateway has no provider {watched.provider}"
    if type_of(listing, watched.provider) != oauth_job.profile_id(watched.server):
        # The refreshed token goes onto the stable placeholder of the registrar's own
        # profile alone: a running process keeps an ordinary credential's old value
        # (CS-31, lab F22), and the refresh token would be spent for nothing.
        return (
            f"the gateway's provider {watched.provider} is of another profile than the "
            "registrar generates for the server's connection, whose placeholder stays one "
            "across refreshes; disconnect, and once it is deleted"
        )  # control adds ": connect it again"
    return None


def _bound[T](step: Callable[[T], Awaitable[None]], job: T) -> Callable[[], Awaitable[None]]:
    return lambda: step(job)


async def _tail(stream: asyncio.StreamReader, keep: int = 4096) -> bytes:
    """What ``stream`` gave until its end, its last ``keep`` bytes alone kept."""
    kept = b""
    while chunk := await stream.read(65536):
        kept = (kept + chunk)[-keep:]
    return kept


def _identity(entry: Exchange | Refresh) -> str:
    """What tells one report kept from another of its server's: its attempt, or the token
    it spent."""
    return entry.attempt if isinstance(entry, Exchange) else entry.spent


def _watched(
    watch: Callable[[Watched, object], Awaitable[None]], watched: Watched, listing: object
) -> Callable[[], Awaitable[None]]:
    return lambda: watch(watched, listing)


def _question(line: bytes) -> dict[str, object] | None:
    """A line of the job's that asks the registrar something, or None."""
    try:
        asked = json.loads(line)
    except ValueError:
        return None
    return cast(dict[str, object], asked) if isinstance(asked, dict) else None


async def _salvaged(
    process: asyncio.subprocess.Process, keeper: Callable[[object], bool] | None
) -> None:
    """A report the job handed over to keep that the registrar had not read when it stopped
    the job (its bound passed, or the registrar stopping) kept first, within ``SALVAGE``:
    a job ended once the server issued a refresh token loses no grant."""
    stdout = process.stdout
    if stdout is None or keeper is None:
        return
    with contextlib.suppress(Exception):
        async with asyncio.timeout(SALVAGE):
            while line := await stdout.readline():
                asked = _question(line)
                if asked is not None and set(asked) == {"keep"}:
                    keeper(asked["keep"])


def _scrubbed(path: Path, text: str) -> None:
    """``path`` replaced with ``text`` (``write_private``), and what it held overwritten in
    place once the new is in, so that no sealed token it no longer names stays in the old
    file's blocks, as far as the file system writes in place (a copy-on-write one, or a
    disk's own remapping, may keep it, as with SQLite's ``secure_delete``)."""
    try:
        old = os.open(path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
    except FileNotFoundError:
        old = None
    try:
        write_private(path, text)
        if old is not None:
            size, at = os.fstat(old).st_size, 0
            while at < size:
                at += os.pwrite(old, bytes(min(size - at, 65536)), at)
            os.fsync(old)
    finally:
        if old is not None:
            os.close(old)


async def _ended(process: asyncio.subprocess.Process) -> None:
    """``process`` and every command it started killed: it leads a session of its own."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        process.kill()
    await process.wait()
