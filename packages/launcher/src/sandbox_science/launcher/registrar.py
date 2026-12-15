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
- **A write the registrar saw before the one it last applied** is refused, ``failed``: a
  store of control's restored to an earlier state could otherwise put an old value back.
  The registrar keeps, in a file of its own (``Memory``), each server's last write applied
  and every write it saw before it.
- **A provider of its own that no server uses** (its credential withdrawn or removed, or
  its server moved to an adopted provider): deleted once no connector sandbox of the
  owner's may attach it (``attaching``), which the owners know only after they have fenced
  and replaced the connectors that attach it and deleted the old ones, so the calls in
  flight finish first (CS-30); control is then told. Only ``ss-mcp-<server>`` with a
  profile the registrar generates is deleted, whatever control names: an adopted provider,
  or one an operator made by hand, is the operator's.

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
from pathlib import Path
from typing import Final, Protocol, cast
from urllib.parse import urlsplit

from pydantic import Field, ValidationError

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.contracts.model import Contract
from sandbox_science.contracts.sealing import (
    CredentialReport,
    ManagedCredentials,
    PendingCredential,
    RemovedProvider,
    SealingKey,
    WriteId,
    generate,
    public,
)

from . import access_provider, sealed_provider
from .access_provider import provider_names
from .config import LauncherError, error_text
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
MEMORY_WRITES: Final = 256
"""The writes the registrar keeps of each server, the newest."""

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


def public_file(path: Path) -> Path:
    """Where the public half of the registrar's key at ``path`` is kept beside it."""
    return path.with_name(path.stem + ".public.json")


def make_key(path: Path, deployment: str) -> SealingKey:
    """The public half of the registrar's key at ``path``; the pair made when there is
    none, the private half mode 600, the public half beside it (MC-19). This process reads
    only the public half: the private one is the registrar's process's (``sealed_provider``).
    A new pair fails the envelopes still pending under the old one."""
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
    """One server's writes as the registrar saw them: the last one applied, with the
    provider's revision then, and every one it saw before that (``retired``), never to be
    applied again; and the ones seen since (``seen``)."""

    last: WriteId | None = None
    revision: str | None = Field(default=None, max_length=128)
    retired: tuple[WriteId, ...] = Field(default=(), max_length=MEMORY_WRITES)
    seen: tuple[WriteId, ...] = Field(default=(), max_length=MEMORY_WRITES)


class Memory(Contract):
    servers: dict[str, Written] = Field(default_factory=dict[str, Written])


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
        no server uses deleted once nothing attaches it; each apart from the others."""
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
        written = self._memory().servers.get(job.server, Written())
        if job.write == written.last:
            # Applied before, its report lost: told again, the provider left alone.
            said = CredentialReport(
                state="applied", provider=job.provider, write=job.write, revision=written.revision
            )
            await asyncio.to_thread(self.report, job.server, said)
            return
        if job.write in written.retired:
            reason = (
                "it is a write from before the one last applied, which control gives again "
                "(its store restored to an earlier state?): set the credential again"
            )
            said = CredentialReport(
                state="failed", provider=job.provider, write=job.write, reason=reason
            )
            await asyncio.to_thread(self.report, job.server, said)
            self.say(f"server {job.server}'s credential failed: {reason}")
            return
        if job.write not in written.seen:
            self._remember(job.server, written, seen=job.write)
            written = self._memory().servers[job.server]
        outcome = await self.apply(job)
        if outcome.report is None:
            reason = outcome.waiting or "it waits"
            if self.said.new(f"server:{job.server}", reason):
                self.say(f"server {job.server}'s credential waits: {reason}")
                said = CredentialReport(
                    state="waiting", provider=job.provider, write=job.write, reason=reason
                )
                await asyncio.to_thread(self.report, job.server, said)
            return
        if outcome.report.state == "applied":
            # Remembered before control is told, so that a report lost is made again
            # rather than the provider updated again.
            self._remember(job.server, written, applied=job.write, revision=outcome.report.revision)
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

    async def apply(self, job: PendingCredential) -> _Outcome:
        """``job`` put into its provider by ``sealed_provider`` in a process of its own: the
        report it comes to, and whether an existing provider was updated; or none, and why
        it waits, for trouble that is not the credential's."""
        argv = [
            self.python, "-I", "-m", sealed_provider.__name__, "--key", str(self.key_file),
            "--openshell", absolute(self.cli.cli, self.cli.env),
            *(item for provider in self.attachable for item in ("--attachable", provider)),
        ]  # fmt: skip
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=dict(self.cli.env), start_new_session=True,
        )  # fmt: skip
        try:
            output, errors = await asyncio.wait_for(
                process.communicate(job.model_dump_json().encode()), self.timeout
            )
        except TimeoutError:
            await _ended(process)
            return self._tried(job, f"its provider took over {self.timeout:g} s")
        except BaseException:
            await _ended(process)
            raise
        said = _CONTROL.sub(" ", errors[-_ERROR_BYTES:].decode("utf-8", "replace")).strip()
        said = said.removeprefix("error: ")[-1000:]
        if process.returncode == sealed_provider.REFUSED:
            return _Outcome(self._failed(job, said or "it failed"))
        if process.returncode == sealed_provider.TRIED:
            return self._tried(job, said or "its provider's command failed")
        if process.returncode != 0:
            # Its process could not finish (the gateway, a signal): not the credential's.
            return _Outcome(None, waiting=said or f"its process ended with {process.returncode}")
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

    # The registrar's memory of the writes it saw and applied (``Written``).

    def _memory(self) -> Memory:
        if self.memory is None:
            try:
                self.memory = Memory.model_validate_json(self.memory_file.read_bytes())
            except FileNotFoundError:
                self.memory = Memory()
            except (OSError, ValidationError) as exc:
                # Said, and begun anew: refusing every write would keep every credential
                # from its provider, for a file only the registrar writes.
                self.say(
                    f"the registrar's memory {self.memory_file} cannot be read "
                    f"({error_text(exc)}): it begins anew, without the writes it held"
                )
                self.memory = Memory()
        return self.memory

    def _remember(
        self,
        server: str,
        written: Written,
        *,
        seen: str | None = None,
        applied: str | None = None,
        revision: str | None = None,
    ) -> None:
        if applied is not None:
            retired = (*written.retired, *written.seen, applied)
            written = Written(
                last=applied,
                revision=revision,
                retired=tuple(dict.fromkeys(retired))[-MEMORY_WRITES:],
            )
        elif seen is not None:
            written = written.model_copy(update={"seen": (*written.seen, seen)[-MEMORY_WRITES:]})
        memory = self._memory()
        self.memory = Memory(servers={**memory.servers, server: written})
        write_private(self.memory_file, self.memory.model_dump_json() + "\n")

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
            if kind is not None and GENERATED.fullmatch(kind) is None:
                if self.said.new(f"provider:{gone.provider}", "not generated"):
                    self.say(
                        f"the provider {gone.provider} has the profile {kind}, not one the "
                        "registrar generates: it is the operator's, and left"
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


async def _ended(process: asyncio.subprocess.Process) -> None:
    """``process`` and every command it started killed: it leads a session of its own, so
    its process group is theirs too, the ``openshell`` command with the values among them."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        process.kill()
    await process.wait()
