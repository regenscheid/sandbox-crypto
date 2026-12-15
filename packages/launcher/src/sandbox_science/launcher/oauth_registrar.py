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
    PAUSE_MOST,
    CallsAnswer,
    CallsAsked,
    ConnectionReport,
    Discovered,
    DiscoveryJob,
    Exchanged,
    ExchangeJob,
    ManagedConnections,
    Refreshed,
    Revoke,
    Revoked,
    Watched,
)
from sandbox_science.contracts.sealing import Envelope, WriteId

from . import oauth_job
from .access_provider import provider_names
from .config import LauncherError, error_text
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

    async def hosts(self) -> frozenset[str]: ...

    def sandbox(self, job: str) -> AbstractAsyncContextManager[str]: ...


class Exchange(Contract):
    """An exchange the registrar made, remembered before control is told of it."""

    attempt: WriteId
    report: Exchanged


class Refresh(Contract):
    """A refresh the registrar made, remembered before control is told of it: the sealed
    refresh token it spent (its write), which the server may have replaced."""

    spent: WriteId
    report: Refreshed


class Memory(Contract):
    servers: dict[str, Exchange] = Field(default_factory=dict[str, Exchange])
    refreshes: dict[str, Refresh] = Field(default_factory=dict[str, Refresh])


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
    ) -> None:
        self.key_file, self.cli, self.control = key_file, cli, control
        self.memory_file, self.listed, self.helpers = memory, hosts, helpers
        self.private = private
        """The auth hosts that may resolve to addresses that are not public, on a host."""
        self.sandboxed = sandboxed
        """The requests are made from auth sandboxes alone (Kubernetes), never from here."""
        self.say, self.python, self.timeout = say, python, timeout
        self.clock, self.poll, self.drain = clock, poll, drain
        self.said = _Said()
        self.reported: dict[str, Refreshed] = {}
        self.rotated_at: dict[str, float] = {}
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
        work: list[tuple[str, Callable[[], Awaitable[None]]]] = [
            *((f"server:{job.server}", _bound(self._discover, job)) for job in answer.discover),
            *((f"server:{job.server}", _bound(self._exchange, job)) for job in answer.exchange),
            *((f"server:{job.server}", _bound(self._revoke, job)) for job in answer.revoke),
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
            await self._report(job.server, known.report)
            return
        if await self._told_first(job.server, job.refresh):
            return  # the old grant's current token, revoked once the new one is in, next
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
        # A reconnect's update is onto the stable placeholder: no connector is attached
        # again (lab F22).
        kept = Exchange(attempt=job.attempt, report=said)
        self._remember(memory.model_copy(update={"servers": {**memory.servers, job.server: kept}}))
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
        waits: bool = False,
    ) -> dict[str, object] | None:
        """``payload`` run by ``oauth_job`` in a process of its own, through an auth sandbox
        made for it in Kubernetes: what it came to; with ``waits``, None when it waits
        (said), else a ``LauncherError``. An exchange's process asks, just before it spends
        the code, whether it may: yes only while control still has ``spend``'s attempt
        exchanging, with time left past the process's own bound to take its outcome."""
        if self.helpers is None:
            return await self._process(payload, hosts, None, name, spend, waits=waits)
        async with self.helpers.sandbox(name) as sandbox:
            return await self._process(payload, hosts, sandbox, name, spend, waits=waits)

    async def _process(
        self,
        payload: Mapping[str, object],
        hosts: frozenset[str],
        sandbox: str | None,
        name: str,
        spend: ExchangeJob | None = None,
        *,
        waits: bool = False,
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

    async def _revoke(self, job: Revoke) -> None:
        """A disconnected server's grant revoked (MC-59): its new calls paused and those in
        flight drained first; trouble that passes tried again at each poll for
        ``REVOKE_TRYING``, then reported as a failure, never left silent."""
        if await self._told_first(job.server, job.refresh):
            return  # the token issued in place of the one held is revoked, at the next poll
        hosts: frozenset[str] = (
            await self._hosts() if job.registration is not None else frozenset[str]()
        )
        found: dict[str, object] | None
        if job.registration is None or job.refresh is None:
            found = Revoked(outcome="none", reason="the connection held no grant").model_dump(
                mode="json"
            )
        else:
            answer = await self._calls(job.server, CallsAsked(pause=PAUSE_MOST))
            try:
                await self._drained(job.server, answer)
                found = await self._job({"revoke": job.model_dump(mode="json")}, job.server,
                                        hosts, waits=True)  # fmt: skip
            finally:
                await self._resumed(job.server)
        if found is None:
            since = self.revoking_since.setdefault(job.server, self.clock.monotonic())
            if self.clock.monotonic() - since < REVOKE_TRYING:
                return  # said: tried again at the next poll
            found = Revoked(
                outcome="failed",
                reason=f"the revocation met trouble for {REVOKE_TRYING / 60:g} minutes: "
                f"{self.said.last.get(f'server:{job.server}', 'no answer')}",
            ).model_dump(mode="json")
        try:
            said = Revoked.model_validate(found)
        except ValidationError:
            raise LauncherError("the auth job answered no revocation") from None
        self.revoking_since.pop(job.server, None)
        self.reported.pop(job.server, None)
        await self._report(job.server, said)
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
        """A connected server's access token refreshed when due (MC-57), and its provider
        checked to be in the gateway, of the registrar's own profile."""
        if await self._told_first(watched.server, watched.refresh):
            # Even with the provider gone since: control then holds the grant's current
            # refresh token, which a reconnect revokes.
            return
        unserved = _unserved(watched, listing)
        if unserved is not None:
            gone = Refreshed(
                outcome="failed", failure="provider_missing", spent=watched.refresh.write,
                reason=unserved,
            )  # fmt: skip
            if gone != self.reported.get(watched.server):
                await self._report(watched.server, gone)
                self.reported[watched.server] = gone
            return
        now = self._now()
        due = self.due(watched, watched.expires_at, now)
        if due is None:
            return
        said = await self._refresh(watched, quiet=due == "quiet")
        if said is None:
            return  # calls stayed in flight, or the job waits: tried at the next poll
        if said.outcome == "refreshed":
            self.rotated_at[watched.server] = now
        if said.refresh is not None:
            # The old refresh token is spent: the one issued in its place must reach
            # control, so it is remembered until it has.
            memory = self._memory()
            spent = Refresh(spent=watched.refresh.write, report=said)
            refreshes = {**memory.refreshes, watched.server: spent}
            self._remember(memory.model_copy(update={"refreshes": refreshes}))
        await self._report(watched.server, said)
        self.reported[watched.server] = said
        self._forget(watched.server)
        if said.outcome == "failed":
            self.say(f"server {watched.server}'s refresh failed ({said.failure}): {said.reason}")

    async def _told_first(self, server: str, grant: Envelope | None) -> bool:
        """Whether a refresh of ``server`` made with ``grant``, whose report control did not
        take, is told now: the server may have spent ``grant`` and issued another in its
        place, which control must hold before anything refreshes with, revokes or replaces
        the grant; the job that would have is given it at the next poll."""
        known = self._memory().refreshes.get(server)
        if grant is None or known is None or known.spent != grant.write:
            return False
        await self._report(server, known.report)
        self._forget(server)
        return True

    def due(self, watched: Watched, expires: int | None, now: int) -> str | None:
        """Whether the server's token is refreshed now, ``quiet`` or ``forced``: within
        ``LEFT`` of its expiry, or past it, at once whatever the gap; else never within
        ``GAP`` of its last refresh; from ``FORCED`` before expiry whatever is in flight;
        once a 401 asked one, or from ``QUIET`` before expiry, at a quiet moment."""
        left = expires - now if expires is not None else None
        if left is not None and left <= LEFT:
            return "forced"
        if now - self.rotated_at.get(watched.server, -math.inf) < GAP:
            return None
        if left is not None and left <= FORCED:
            return "forced"
        if watched.rotate or (left is not None and left <= QUIET):
            return "quiet"
        return None

    async def _refresh(self, watched: Watched, *, quiet: bool) -> Refreshed | None:
        """The server's token refreshed at a quiet moment: its auth sandbox made first in
        Kubernetes, then its new calls paused, those in flight waited for up to ``DRAIN``
        (unless forced), the refresh made and its provider updated, and the calls let go
        as soon as the job returns; None when it waits for the next poll."""
        hosts = await self._hosts()
        payload = {"refresh": watched.model_dump(mode="json")}

        async def refreshed(sandbox: str | None) -> Refreshed | None:
            answer = await self._calls(watched.server, CallsAsked(pause=PAUSE_MOST))
            try:
                if quiet and not await self._drained(watched.server, answer):
                    return None
                found = await self._process(
                    payload, hosts, sandbox, watched.server, None, waits=True
                )
                if found is None:
                    return None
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
                    self.say(f"server {watched.server}'s token refreshed at a quiet moment")
                return said
            finally:
                await self._resumed(watched.server)

        if self.helpers is None:
            return await refreshed(None)
        async with self.helpers.sandbox(watched.server) as sandbox:
            return await refreshed(sandbox)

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

    def _forget(self, server: str) -> None:
        """A refresh control took: nothing of it to tell again."""
        memory = self._memory()
        if server in memory.refreshes:
            refreshes = {k: v for k, v in memory.refreshes.items() if k != server}
            self._remember(memory.model_copy(update={"refreshes": refreshes}))

    def _remember(self, memory: Memory) -> None:
        try:
            write_private(self.memory_file, memory.model_dump_json() + "\n")
        except OSError as exc:
            self.say(f"the registrar's memory {self.memory_file} cannot be saved: {exc.strerror}")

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


async def _ended(process: asyncio.subprocess.Process) -> None:
    """``process`` and every command it started killed: it leads a session of its own."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        process.kill()
    await process.wait()
