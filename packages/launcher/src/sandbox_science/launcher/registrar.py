# SPDX-License-Identifier: MIT
"""The registrar (docs/specs/managed-connectors-and-skills.md, MC-18 to MC-23, MC-45): the
Kubernetes runtime manager, or the launcher on a host, puts each managed server's sealed
credential into its OpenShell provider, and deletes a provider of its own that no server
uses.

At each poll it asks control what there is to do (``GET /managed/credentials``):

- **An envelope pending.** A process of its own (``sealed_provider``), hardened as
  ``access_provider``'s is, opens it with the registrar's key file and creates the
  provider ``ss-mcp-<server>`` from a generated profile, or updates the provider; this
  process never holds a value. The outcome goes to control (``POST
  /managed/credentials/{server}``): ``applied`` with the provider's revision, which clears
  the envelope; ``failed`` with the reason, which names no value; or ``waiting``, why it
  is not applied yet, which the record shows. Trouble that is not the credential's leaves
  it pending; a create or update that got the values and failed is tried ``TRIES`` times,
  then ``failed``, since each try puts the values in a command's environment and an update
  closes every attached sandbox's connections (CS-31). After an update each connector that
  attaches the provider, whichever server it serves, is attached again (``reattach``), its
  new process taking the new value. A rotation is not a revocation (MC-23).
- **An envelope sealed no later than the last one it took for its server** is refused,
  ``failed``, whether the registrar saw it before or not: a store of control's restored to
  an earlier state, or a control that kept an envelope back, could otherwise put an old
  value back. The time an envelope was sealed is in its associated data, so control can
  change neither it nor its order. The registrar keeps, in a file of its own (``Memory``),
  the newest write it took for each server, saved before it applies it; and the time from
  which it takes any: begun anew, when the file is missing or cannot be read, it takes no
  envelope sealed before then, so that what it forgot is refused rather than replayed,
  each credential to be set again. One sealed more than ``AHEAD`` ahead of its clock is
  refused too, so that no clock moves a server's order far ahead.
- **A provider of its own that no server uses** (its credential withdrawn or removed, or
  its server moved to an adopted provider): deleted once no connector sandbox of the
  owner's may attach it (``attaching``), which the owners know only after they have fenced
  and replaced the connectors that attach it and deleted the old ones, so the calls in
  flight finish first (CS-30); control is then told. Only ``ss-mcp-<server>`` with a
  profile the registrar generates is deleted, whatever control names: an adopted provider,
  or one an operator made by hand, is the operator's, and one whose profile the gateway's
  listing does not name is left too.

Each item is tried apart: one that fails is said, once for each new reason, and tried at the
next poll, the others going on.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import os
import re
import shutil
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol, cast
from urllib.parse import urlsplit

from pydantic import Field, ValidationError

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.contracts.managed_connectors import ProviderName, ServerName
from sandbox_science.contracts.model import Contract
from sandbox_science.contracts.oauth import (
    CallsAnswer,
    CallsAsked,
    ConnectionReport,
    ManagedConnections,
    Reported,
)
from sandbox_science.contracts.sealing import (
    CredentialReport,
    ManagedCredentials,
    PendingCredential,
    RemovedProvider,
    SealedAt,
    SealingKey,
    WriteId,
    generate,
    public,
)

from . import access_provider, sealed_provider
from .access_provider import provider_names
from .config import LauncherError, ReportRefusedError, error_text
from .state import write_private

POLL: Final = 30.0
TIMEOUT: Final = sealed_provider.COMMANDS * access_provider.TIMEOUT + 60.0
"""How long one credential's process may take: each of its OpenShell commands within its
own bound, and a margin; past it the process and every command it started are killed."""
TRIES: Final = 3
"""The tries of a create or update that got the values and failed, for one write."""
_ERROR_BYTES: Final = 4096
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
GENERATED: Final = re.compile(r"ss-mcp-[0-9a-f]{24}")
"""The profiles the registrar generates (``sealed_provider.provider_type``)."""
AHEAD: Final = 2 * 60 * 1000
"""How far ahead of the registrar's clock an envelope's sealing may be, in milliseconds:
generous for clocks kept by NTP, and the most a clock running ahead holds a server's
rotations back."""
MEMORY: Final = "written.json"
"""The registrar's memory beside its key file on a host (``memory_file``)."""

MAX_ANSWER: Final = 4 * 1024 * 1024
"""Control's answer of what there is to do: 64 envelopes, well within."""


class OpenShellCli(Protocol):
    """What the registrar runs OpenShell with (``mcp.OpenShell``)."""

    cli: str

    @property
    def env(self) -> Mapping[str, str]: ...

    async def json(self, *args: str) -> object: ...

    async def run(self, *args: str, timeout: float = ...) -> str: ...


class HostControl:
    """Control's registrar routes on its own listener on a host (``http://``), with the
    launcher's fence token, as the owner reads the managed connectors there."""

    def __init__(self, url: str, token_file: Path, *, timeout: float = 10.0) -> None:
        parsed = urlsplit(url)
        if parsed.scheme != "http" or parsed.hostname is None:
            raise LauncherError("the registrar reads control's http:// listener on a host")
        self.host, self.port, self.token_file, self.timeout = (
            parsed.hostname, parsed.port, token_file, timeout,
        )  # fmt: skip

    def _call(self, method: str, path: str, body: bytes | None = None) -> bytes:
        token = self.token_file.read_text(encoding="utf-8").strip()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        connection = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read(MAX_ANSWER + 1)
        except (OSError, http.client.HTTPException) as exc:
            raise LauncherError(f"control did not answer {path}: {exc}") from None
        finally:
            connection.close()
        if response.status == 409:
            raise ReportRefusedError(f"control refused {path} (409)")
        if response.status != 200 or len(data) > MAX_ANSWER:
            raise LauncherError(f"control answered {path} with {response.status}")
        return data

    def credentials(self) -> ManagedCredentials:
        try:
            return ManagedCredentials.model_validate_json(self._call("GET", "/managed/credentials"))
        except ValueError:
            raise LauncherError("control's credentials are not ones the registrar reads") from None

    def report(self, server: str, outcome: CredentialReport) -> None:
        self._call("POST", f"/managed/credentials/{server}", outcome.model_dump_json().encode())

    def connections(self) -> ManagedConnections:
        """What the registrar has to do of the ``oauth`` connections (MC-52)."""
        try:
            return ManagedConnections.model_validate_json(self._call("GET", "/managed/connections"))
        except ValueError:
            raise LauncherError("control's connections are not ones the registrar reads") from None

    def connection_report(self, server: str, report: ConnectionReport) -> None:
        body = Reported(report=report).model_dump_json().encode()
        self._call("POST", f"/managed/connections/{server}", body)

    def calls(self, server: str, asked: CallsAsked) -> CallsAnswer:
        """Pause or resume the server's new calls (MC-57): its requests in flight."""
        found = self._call(
            "POST", f"/managed/connections/{server}/calls", asked.model_dump_json().encode()
        )
        try:
            return CallsAnswer.model_validate_json(found)
        except ValueError:
            raise LauncherError("control's answer to a pause is not one taken") from None


public_file = sealed_provider.public_file


def memory_file(path: Path) -> Path:
    """Where the registrar keeps its memory beside its key at ``path`` on a host."""
    return path.with_name(MEMORY)


def make_key(path: Path, deployment: str) -> SealingKey:
    """The public half of the registrar's key at ``path``; the pair made when there is
    none, the private half mode 600, the public half beside it (MC-19), and the registrar's
    memory begun with it, since no envelope sealed to the new key can be older. This
    process reads only the public half: the private one is the registrar's process's
    (``sealed_provider``). A new pair fails the envelopes still pending under the old
    one."""
    if path.exists():
        try:
            return SealingKey.model_validate_json(public_file(path).read_bytes())
        except (OSError, ValueError) as exc:  # a ValidationError is one
            raise LauncherError(
                f"the registrar's public key {public_file(path)} cannot be read "
                f"({error_text(exc)}): remove {path.parent} to make a new pair, and enter the "
                "credentials pending under the old one again"
            ) from None
    made = generate(deployment)
    write_private(memory_file(path), Memory(since=0).model_dump_json() + "\n")
    write_private(path, made.model_dump_json() + "\n")
    found = public(made)
    write_private(public_file(path), found.model_dump_json() + "\n")
    return found


def absolute(cli: str, env: Mapping[str, str]) -> str:
    """The CLI's absolute path, found as running it would find it."""
    if os.sep in cli:
        return os.path.abspath(cli)
    found = shutil.which(cli, path=env.get("PATH"))
    if found is None:
        raise LauncherError(f"no OpenShell CLI {cli} to register providers with")
    return os.path.abspath(found)


class Written(Contract):
    """The newest write of one server the registrar took, saved before it applied it: when
    it was sealed, which no other write of the server's may be at or before, the provider
    it was for, and, once applied, the provider's revision then."""

    write: WriteId
    sealed_at: SealedAt
    provider: ProviderName
    applied: bool = False
    revision: str | None = Field(default=None, max_length=128)


class Memory(Contract):
    since: SealedAt
    """No envelope sealed before this is taken: 0 for a memory begun with its key, else
    when it was begun anew."""
    servers: dict[ServerName, Written] = Field(default_factory=dict[str, Written])


@dataclass
class _Outcome:
    """What one credential's process came to: a report for control, or none."""

    report: CredentialReport | None
    updated: bool = False
    waiting: str | None = None


@dataclass
class _Said:
    """What was said once, by its subject, so that a repeat is not said again."""

    last: dict[str, str] = field(default_factory=dict[str, str])

    def new(self, subject: str, text: str) -> bool:
        if self.last.get(subject) == text:
            return False
        self.last[subject] = text
        return True


class Registrar:
    """One owner's registrar: its key file, its OpenShell CLI, its own memory and its
    owner's connectors."""

    def __init__(
        self,
        *,
        key_file: Path,
        cli: OpenShellCli,
        attachable: Sequence[str],
        read: Callable[[], ManagedCredentials],
        report: Callable[[str, CredentialReport], None],
        attaching: Callable[[str], bool],
        reattach: Callable[[str], Awaitable[None]],
        memory: Path,
        say: Callable[[str], None] = print,
        python: str = sys.executable,
        timeout: float = TIMEOUT,
        clock: Clock = SYSTEM_CLOCK,
        poll: float = POLL,
    ) -> None:
        self.key_file, self.cli, self.attachable = key_file, cli, tuple(attachable)
        self.read, self.report, self.attaching, self.reattach = read, report, attaching, reattach
        self.memory_file, self.say, self.python, self.timeout = memory, say, python, timeout
        self.clock, self.poll = clock, poll
        self.said = _Said()
        self.tries: dict[str, int] = {}
        """The failed tries of each write's create or update (``TRIES``)."""
        self.memory: Memory | None = None
        self.begun_at: int | None = None
        """When it first found its memory missing or unreadable, which a memory begun anew
        takes no envelope sealed before, however long it takes to save it."""

    async def keep(self, stopping: asyncio.Event) -> None:
        """Do what control asks at each poll until ``stopping``; trouble is said and tried
        again at the next."""
        while True:
            try:
                await self.once()
            except (LauncherError, OSError, ValueError) as exc:
                if self.said.new("poll", error_text(exc)):
                    self.say(f"credentials: {error_text(exc)}")
            if await wait_or_sleep(self.clock, stopping, self.poll):
                return

    async def once(self) -> None:
        """One poll: every envelope pending applied, every provider of the registrar's that
        no server uses deleted once nothing attaches it; each apart from the others. The
        memory is read, or begun anew, first, before anything sealed after it is asked;
        begun anew again if its file was deleted, the way out of one begun while the clock
        ran ahead."""
        if self.memory is not None and not self.memory_file.exists():
            self.memory = None
        with contextlib.suppress(OSError):  # each credential waits for it, and says why
            self._memory()
        answer = await asyncio.to_thread(self.read)
        self.said.last.pop("poll", None)
        asked = {job.write for job in answer.pending}
        self.tries = {write: tries for write, tries in self.tries.items() if write in asked}
        for job in answer.pending:
            try:
                await self._pending(job)
            except (LauncherError, OSError, ValueError) as exc:
                if self.said.new(f"server:{job.server}", error_text(exc)):
                    self.say(f"server {job.server}'s credential: {error_text(exc)}")
        for gone in answer.removed:
            try:
                await self._removed(gone)
            except (LauncherError, OSError, ValueError) as exc:
                if self.said.new(f"provider:{gone.provider}", error_text(exc)):
                    self.say(f"the provider {gone.provider} is not deleted: {error_text(exc)}")

    # An envelope pending.

    async def _pending(self, job: PendingCredential) -> None:
        try:
            memory = self._memory()
        except OSError as exc:
            await self._waits(job, self._unsaved(exc))
            return
        written = memory.servers.get(job.server)
        if written is not None and job.write == written.write:
            if written.applied and job.provider == written.provider:
                # Applied before, its report lost: told again, the provider left alone.
                said = CredentialReport(
                    state="applied",
                    provider=job.provider,
                    write=job.write,
                    revision=written.revision,
                )
                await asyncio.to_thread(self.report, job.server, said)
                return
            # Taken, not applied yet, or now for another provider, which it does not open
            # for: tried again.
        else:
            if (refused := self._older(memory, written, job)) is not None:
                said = CredentialReport(
                    state="failed", provider=job.provider, write=job.write, reason=refused
                )
                await asyncio.to_thread(self.report, job.server, said)
                self.say(f"server {job.server}'s credential failed: {refused}")
                return
        taken = Written(write=job.write, sealed_at=job.envelope.sealed_at, provider=job.provider)
        kept = memory.model_copy(update={"servers": {**memory.servers, job.server: taken}})

        def taking() -> None:
            # Once the envelope opened, which vouches for when it was sealed, and before any
            # command gets its values: never a value the registrar would forget, and never a
            # server's order moved by an envelope that does not open.
            self._save(kept)

        outcome = await self.apply(job, taking)
        if outcome.report is None:
            await self._waits(job, outcome.waiting or "it waits")
            return
        if outcome.report.state == "applied":
            # Remembered before control is told, so that a report lost is made again
            # rather than the provider updated again.
            memory = self._memory()
            done = Written(
                write=job.write,
                sealed_at=job.envelope.sealed_at,
                provider=job.provider,
                applied=True,
                revision=outcome.report.revision,
            )
            kept = memory.model_copy(update={"servers": {**memory.servers, job.server: done}})
            try:
                self._save(kept)
            except OSError as exc:
                # Applied all the same: kept in memory, and said, its connectors attached
                # again and control told below.
                self.memory = kept
                self.say(
                    f"the registrar's memory {self.memory_file} cannot be saved: "
                    f"{error_text(exc)}; server {job.server}'s write is held in memory alone"
                )
        self.tries.pop(job.write, None)
        self.said.last.pop(f"server:{job.server}", None)
        reason = outcome.report.reason
        self.say(
            f"server {job.server}'s credential {outcome.report.state} to {job.provider}"
            + (f": {reason}" if reason else "")
        )
        if outcome.updated:
            # An update closes every attached sandbox's connections (CS-31), whichever
            # server's they are: several servers may adopt one provider (MC-50). Before
            # control is told, which may fail and not be tried again for this write.
            await self.reattach(job.provider)
        await asyncio.to_thread(self.report, job.server, outcome.report)

    def _older(self, memory: Memory, written: Written | None, job: PendingCredential) -> str | None:
        """Why ``job``, a write the registrar has not taken, is refused for its time, if it
        is: sealed before its memory was begun anew, no later than the last write of its
        server it took, or too far ahead of the registrar's clock. Both clocks are named:
        which is wrong, neither can tell."""
        sealed_at, now = job.envelope.sealed_at, self._now()
        clocks = (
            f"it was sealed at {_at(sealed_at)} by its sealer's clock, the registrar's "
            f"reading {_at(now)}"
        )
        if sealed_at <= memory.since:  # in the very millisecond it was begun, too
            ahead = (
                f"; that is ahead of the registrar's clock now, which ran ahead when it was "
                f"begun: delete {self.memory_file}, then set the credentials again"
                if memory.since > now
                else ""
            )
            return (
                f"{clocks}: not after the registrar's memory was begun anew at "
                f"{_at(memory.since)} by its clock, its file missing or unreadable then; set the "
                f"credential again{ahead}"
            )
        if written is not None and sealed_at <= written.sealed_at:
            last = (
                "the last write the registrar took for the server, sealed at "
                f"{_at(written.sealed_at)}"
            )
            if written.sealed_at > now:
                return (
                    f"{clocks}: no later than {last}, which is ahead of the registrar's clock: "
                    "the clock that sealed that one ran ahead, or the registrar's runs behind; "
                    "set the credential again once the registrar's clock is past it"
                )
            return (
                f"{clocks}: no later than {last}: an older envelope given again (control's "
                "store restored to an earlier state), or a clock running behind where this one "
                "was sealed; set the credential again from a machine whose clock is right"
            )
        if sealed_at > now + AHEAD:
            return (
                f"{clocks}: more than {AHEAD // 60000} minutes ahead of it; the sealer's clock "
                "runs ahead, or the registrar's behind: check both, and set the credential again"
            )
        return None

    def _now(self) -> int:
        """The registrar's clock, in milliseconds since the Unix epoch."""
        return int(self.clock.now().timestamp() * 1000)

    def _unsaved(self, exc: OSError) -> str:
        return (
            f"the registrar's memory {self.memory_file} cannot be saved ({error_text(exc)}): "
            "it applies nothing it could not remember"
        )

    async def _waits(self, job: PendingCredential, reason: str) -> None:
        """``job`` is not applied yet: control told why, once for each new reason, in words
        that do not change from one poll to the next (``steady``)."""
        reason = steady(reason)
        if self.said.new(f"server:{job.server}", reason):
            self.say(f"server {job.server}'s credential waits: {reason}")
            said = CredentialReport(
                state="waiting", provider=job.provider, write=job.write, reason=reason
            )
            await asyncio.to_thread(self.report, job.server, said)

    async def apply(
        self, job: PendingCredential, taking: Callable[[], None] = lambda: None
    ) -> _Outcome:
        """``job`` put into its provider by ``sealed_provider`` in a process of its own: the
        report it comes to, and whether an existing provider was updated; or none, and why
        it waits, for trouble that is not the credential's. Once the envelope opened, and
        before any command gets its values, ``taking`` remembers the write; if it cannot,
        nothing is applied."""
        argv = [
            self.python, "-I", "-m", sealed_provider.__name__, "--key", str(self.key_file),
            "--openshell", absolute(self.cli.cli, self.cli.env),
            *(item for provider in self.attachable for item in ("--attachable", provider)),
        ]  # fmt: skip
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=dict(self.cli.env), start_new_session=True,
        )  # fmt: skip
        unsaved: list[str] = []
        try:
            output, errors = await asyncio.wait_for(
                self._exchange(process, job, taking, unsaved), self.timeout
            )
        except TimeoutError:
            await _ended(process)
            return self._tried(job, f"its provider took over {self.timeout:g} s")
        except BaseException:
            await _ended(process)
            raise
        if unsaved:
            return _Outcome(None, waiting=unsaved[0])
        raw = errors[-_ERROR_BYTES:].decode("utf-8", "replace")
        said = _CONTROL.sub(" ", raw).strip().removeprefix("error: ")[-1000:]
        # Why it waits, as the same trouble says it at each poll: its first line.
        first = steady(raw.strip().removeprefix("error: "))
        if process.returncode == sealed_provider.REFUSED:
            return _Outcome(self._failed(job, said or "it failed"))
        if process.returncode == sealed_provider.TRIED:
            return self._tried(job, first or "its provider's command failed")
        if process.returncode != 0:
            # Its process could not finish (the gateway, a signal): not the credential's.
            return _Outcome(None, waiting=first or f"its process ended with {process.returncode}")
        try:
            done = cast(dict[str, object], json.loads(output))
            revision, warning = done.get("revision"), done.get("warning")
            made = CredentialReport(
                state="applied",
                provider=job.provider,
                write=job.write,
                revision=revision if isinstance(revision, str) else None,
                reason=warning[:2000] if isinstance(warning, str) else "",
            )
        except (ValueError, AttributeError):
            return self._tried(job, "its process answered no outcome")
        return _Outcome(made, updated=done.get("action") == "updated")

    async def _exchange(
        self,
        process: asyncio.subprocess.Process,
        job: PendingCredential,
        taking: Callable[[], None],
        unsaved: list[str],
    ) -> tuple[bytes, bytes]:
        """Give ``job`` to its process and, once it says the envelope opened, its leave to
        give the values to a command (``go``), after ``taking`` remembered the write; else
        ``stop``, and why in ``unsaved``. Its output and its errors, once it ended."""
        stdin = cast(asyncio.StreamWriter, process.stdin)
        stdout = cast(asyncio.StreamReader, process.stdout)
        errors = asyncio.ensure_future(cast(asyncio.StreamReader, process.stderr).read())
        output = b""
        try:
            stdin.write(job.model_dump_json().encode() + b"\n")
            await stdin.drain()
            first = await stdout.readline()
            if first.strip() == sealed_provider.OPENED.encode():
                try:
                    taking()
                except OSError as exc:
                    unsaved.append(self._unsaved(exc))
                stdin.write(b"stop\n" if unsaved else b"go\n")
                await stdin.drain()
            else:
                output = first
        except (BrokenPipeError, ConnectionResetError):
            pass  # it ended first: what it said tells why
        finally:
            stdin.close()
        output += await stdout.read()
        await process.wait()
        return output, await errors

    def _tried(self, job: PendingCredential, reason: str) -> _Outcome:
        """A try that may have put the values in a command's environment: waiting until
        ``TRIES`` of them, then failed."""
        tries = self.tries.get(job.write, 0) + 1
        self.tries[job.write] = tries
        if tries < TRIES:
            return _Outcome(None, waiting=f"{reason} (try {tries} of {TRIES})")
        return _Outcome(self._failed(job, f"{reason}, {TRIES} times"))

    @staticmethod
    def _failed(job: PendingCredential, reason: str) -> CredentialReport:
        return CredentialReport(
            state="failed", provider=job.provider, write=job.write, reason=reason[:2000]
        )

    # The registrar's memory of the newest write of each server it took (``Written``).

    def _memory(self) -> Memory:
        """The memory, read at the first poll; begun anew, at that time, when its file is
        missing or cannot be read, so that an envelope sealed before then is refused, not
        replayed, and saved so before anything is applied."""
        if self.memory is not None:
            return self.memory
        try:
            found = Memory.model_validate_json(self.memory_file.read_bytes())
        except (OSError, ValidationError) as exc:
            if self.begun_at is None:
                self.begun_at = self._now()  # its loss first noticed
            begun = Memory(since=self.begun_at)
            missing = isinstance(exc, FileNotFoundError)
            self._save(begun)  # raises, and nothing is applied, until it can be saved
            self.begun_at = None
            self.say(
                f"registrar memory begun at {_at(begun.since)} ({self.memory_file} "
                + ("is missing" if missing else f"cannot be read: {error_text(exc)}")
                + "): it takes no credential sealed before then; set again any it refuses"
            )
            return begun
        self.memory = found
        return found

    def _save(self, memory: Memory) -> None:
        """``memory`` written to its file, and then held: one that cannot be written is
        not held either, and raises."""
        write_private(self.memory_file, memory.model_dump_json() + "\n")
        self.memory = memory

    # A provider of the registrar's that no server uses.

    async def _removed(self, gone: RemovedProvider) -> None:
        if gone.provider != f"ss-mcp-{gone.server}":
            # Control names a provider that is not the registrar's: never deleted.
            if self.said.new(f"provider:{gone.provider}", "not ours"):
                self.say(
                    f"control lists the provider {gone.provider} for deletion for server "
                    f"{gone.server}, whose provider would be ss-mcp-{gone.server}: the "
                    "registrar deletes only its own, and leaves it"
                )
            return
        if self.attaching(gone.provider):
            if self.said.new(f"provider:{gone.provider}", "attached"):
                self.say(
                    f"the provider {gone.provider} is deleted once no connector sandbox attaches it"
                )
            return
        listing = await self.cli.json("provider", "list")
        if gone.provider in provider_names(listing):
            kind = sealed_provider.type_of(listing, gone.provider)
            if kind is None or GENERATED.fullmatch(kind) is None:
                if self.said.new(f"provider:{gone.provider}", f"not generated: {kind}"):
                    self.say(
                        f"the provider {gone.provider} "
                        + (
                            "has no profile the gateway's listing names"
                            if kind is None
                            else f"has the profile {kind}"
                        )
                        + ", not one the registrar generates: it may be the operator's, and "
                        "is left"
                    )
                return
            await self.cli.run("provider", "delete", gone.provider)
        report = CredentialReport(state="deleted", provider=gone.provider)
        await asyncio.to_thread(self.report, gone.server, report)
        self.said.last.pop(f"provider:{gone.provider}", None)
        self.say(
            f"deleted the provider {gone.provider}: no server uses it; revoke its value "
            "upstream if it must stop working"
        )


_VARYING: Final = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"
    r"|\b(?:0x)?[0-9a-f]{12,}\b"
    r"|\b\d+(?:\.\d+)?(?:ns|us|µs|ms|s)\b",
    re.IGNORECASE,
)
"""What a command's error says that changes from one try to the next: times, IDs and
durations."""


def steady(reason: str) -> str:
    """``reason`` as the same trouble says it at each poll, so that control records it once:
    its first line, without the times, IDs and durations a command's error may carry, at
    most 500 characters."""
    first = next((line.strip() for line in reason.splitlines() if line.strip()), "")
    return " ".join(_VARYING.sub("…", first).split())[:500]


def _at(milliseconds: int) -> str:
    """A sealing time, as a reason says it."""
    return datetime.fromtimestamp(milliseconds / 1000, UTC).isoformat(timespec="seconds")


async def _ended(process: asyncio.subprocess.Process) -> None:
    """``process`` and every command it started killed: it leads a session of its own, so
    its process group is theirs too, the ``openshell`` command with the values among them."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        process.kill()
    await process.wait()
