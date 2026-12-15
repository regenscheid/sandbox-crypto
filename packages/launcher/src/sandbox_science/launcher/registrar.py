# SPDX-License-Identifier: MIT
"""The registrar (docs/specs/managed-connectors-and-skills.md, MC-18 to MC-23, MC-45): the
Kubernetes runtime manager, or the launcher on a host, puts each managed server's sealed
credential into its OpenShell provider, and deletes the provider of one that is gone.

At each poll it asks control what there is to do (``GET /managed/credentials``):

- **An envelope pending.** A process of its own (``sealed_provider``), hardened as
  ``access_provider``'s is, opens it with the registrar's key file and creates the
  provider from a generated profile, or updates it; this process never holds a value. The
  outcome goes to control (``POST /managed/credentials/{server}``), which clears the
  envelope and records the state, ``applied`` with the provider's revision or ``failed``
  with the reason, which names no value. A provider update closes every connection of
  every sandbox it is attached to (CS-31), so each connector made with the server is then
  attached again, its new process taking the new value (``reattach``). A rotation is not
  a revocation (MC-23): a value copied before it keeps resolving in a running sandbox.
- **A provider whose credential is gone** (withdrawn, or removed with its server): deleted
  once no connector sandbox of the owner's may attach it (``attaching``), which the owners
  know only after they have fenced and replaced the connectors made with the server and
  deleted the old ones, so the calls in flight finish first (CS-30); control is then told.
  Only a provider the registrar made, ``ss-mcp-<server>``, is deleted: an adopted one is
  the operator's.

A read or report that fails changes nothing and is tried at the next poll.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import shutil
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Final, Protocol, cast
from urllib.parse import urlsplit

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.contracts.sealing import (
    CredentialReport,
    ManagedCredentials,
    PendingCredential,
    RegistrarKey,
    generate,
    public,
)

from . import sealed_provider
from .access_provider import provider_names
from .config import LauncherError, error_text
from .state import write_private

POLL: Final = 30.0
TIMEOUT: Final = 300.0
"""How long one credential's process may take: a profile's import, the provider's create
or update, and the update's wait for its attached sandboxes."""
_ERROR_BYTES: Final = 4096
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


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


def make_key(path: Path, deployment: str) -> RegistrarKey:
    """The registrar's key at ``path``, made, mode 600, when there is none (MC-19): a new
    key pair fails the envelopes still pending under the old one."""
    try:
        return RegistrarKey.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:  # a ValidationError is one
        raise LauncherError(
            f"the registrar's key {path} cannot be read: {error_text(exc)}"
        ) from None
    made = generate(deployment)
    write_private(path, made.model_dump_json() + "\n")
    return made


def public_key(path: Path) -> dict[str, object]:
    """The public half of the registrar's key at ``path``, as control's settings name it."""
    return public(RegistrarKey.model_validate_json(path.read_bytes())).model_dump(mode="json")


def absolute(cli: str, env: Mapping[str, str]) -> str:
    """The CLI's absolute path, found as running it would find it."""
    if os.sep in cli:
        return os.path.abspath(cli)
    found = shutil.which(cli, path=env.get("PATH"))
    if found is None:
        raise LauncherError(f"no OpenShell CLI {cli} to register providers with")
    return os.path.abspath(found)


class Registrar:
    """One owner's registrar: its key file, its OpenShell CLI and its owner's connectors."""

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
        say: Callable[[str], None] = print,
        python: str = sys.executable,
        timeout: float = TIMEOUT,
        clock: Clock = SYSTEM_CLOCK,
        poll: float = POLL,
    ) -> None:
        self.key_file, self.cli, self.attachable = key_file, cli, tuple(attachable)
        self.read, self.report, self.attaching, self.reattach = read, report, attaching, reattach
        self.say, self.python, self.timeout = say, python, timeout
        self.clock, self.poll = clock, poll
        self.waiting: set[str] = set()
        """The providers waiting for their connectors to go, said once each."""
        self.trouble: dict[str, str] = {}
        """Each server's credential that waits for trouble not its own, and why."""

    async def keep(self, stopping: asyncio.Event) -> None:
        """Do what control asks at each poll until ``stopping``; trouble is said and tried
        again at the next."""
        while True:
            try:
                await self.once()
            except (LauncherError, OSError, ValueError) as exc:
                self.say(f"credentials: {error_text(exc)}")
            if await wait_or_sleep(self.clock, stopping, self.poll):
                return

    async def once(self) -> None:
        """One poll: every envelope pending applied, every provider whose credential is
        gone deleted once nothing attaches it."""
        answer = await asyncio.to_thread(self.read)
        for job in answer.pending:
            applied = await self.apply(job)
            if applied is None:
                continue  # its trouble is not the credential's: tried again at the next poll
            outcome, updated = applied
            try:
                await asyncio.to_thread(self.report, job.server, outcome)
            except (LauncherError, OSError, ValueError) as exc:
                self.say(f"server {job.server}'s credential: control took no outcome: "
                         f"{error_text(exc)}")  # fmt: skip
                continue
            self.say(
                f"server {job.server}'s credential {outcome.state} to {job.provider}"
                + (f": {outcome.reason}" if outcome.reason else "")
            )
            if updated:
                # A provider update closes every attached sandbox's connections (CS-31).
                await self.reattach(job.server)
        for gone in answer.removed:
            if self.attaching(gone.server):
                if gone.provider not in self.waiting:
                    self.waiting.add(gone.provider)
                    self.say(
                        f"the provider {gone.provider} is deleted once no connector sandbox "
                        "attaches it"
                    )
                continue
            if gone.provider in provider_names(await self.cli.json("provider", "list")):
                await self.cli.run("provider", "delete", gone.provider)
            report = CredentialReport(state="deleted", provider=gone.provider)
            await asyncio.to_thread(self.report, gone.server, report)
            self.waiting.discard(gone.provider)
            self.say(f"deleted the provider {gone.provider}: server {gone.server}'s credential "
                     "is gone; revoke it upstream if it must stop working")  # fmt: skip

    async def apply(self, job: PendingCredential) -> tuple[CredentialReport, bool] | None:
        """``job`` put into its provider by ``sealed_provider`` in a process of its own; the
        outcome, and whether an existing provider was updated; or None when its trouble is
        not the credential's (the gateway, the CLI, the key file), which is said once, and
        leaves it pending."""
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
            process.kill()
            await process.wait()
            return self._waits(job, f"its provider took over {self.timeout:g} s")
        said = _CONTROL.sub(" ", errors[-_ERROR_BYTES:].decode("utf-8", "replace")).strip()
        said = said.removeprefix("error: ")[-1000:]
        if process.returncode == sealed_provider.REFUSED:
            return self._failed(job, said or "it failed"), False
        if process.returncode != 0:
            # Its process could not finish (the gateway, a signal): not the credential's.
            return self._waits(job, said or f"its process ended with {process.returncode}")
        self.trouble.pop(job.server, None)
        try:
            done = cast(dict[str, object], json.loads(output))
            revision = done.get("revision")
            made = CredentialReport(
                state="applied",
                provider=job.provider,
                write=job.write,
                revision=revision if isinstance(revision, str) else None,
            )
        except (ValueError, AttributeError):
            return self._failed(job, "its process answered no outcome"), False
        return made, done.get("action") == "updated"

    def _waits(self, job: PendingCredential, reason: str) -> None:
        if self.trouble.get(job.server) != reason:
            self.trouble[job.server] = reason
            self.say(f"server {job.server}'s credential waits: {reason}; tried again at each poll")

    @staticmethod
    def _failed(job: PendingCredential, reason: str) -> CredentialReport:
        return CredentialReport(
            state="failed", provider=job.provider, write=job.write, reason=reason[:2000]
        )
