# SPDX-License-Identifier: MIT
"""Control-issued runtime generations and tokens for the cluster's runtime manager.

Control is the only authority that mints them, so "never an older value, never while a
runtime holds the connection" is enforced where generations are already fenced. The
token itself lives only in the memory-volume file that the per-frame check rereads;
the durable journal keeps request IDs, generations and token digests.

Each connector project's token (docs/specs/connector-sandboxes.md, CS-10) is issued the
same way, with a list of issues of its own, so that one project's issue never touches
another's: the token lives in a memory-volume file beside the registration the connector
listener reads (its SHA-256 and the servers), and the journal keeps request IDs, servers
and digests. Unlike the runtime's, a connector's issue is never refused while its
connector is connected or draining: it supersedes the project's last token at once, since
a replacement needs the next token before the old connector is gone.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import stat
import tempfile
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import Field, StringConstraints, field_validator

from sandbox_science.contracts.managed_connectors import Reason, listed_apart
from sandbox_science.contracts.model import Contract, Identifier, Sha256, StrictContract

JOURNAL: Final = "runtime-credentials.json"
"""The issue journal's name in control's state directory."""
CONNECTOR_JOURNAL: Final = "connector-credentials.json"
"""The connector projects' issue journal's name in control's state directory."""
MAX_REQUEST_BYTES: Final = 1024
MAX_CONNECTOR_REQUEST_BYTES: Final = 16 * 1024
"""A connector token request's bound: its request ID, a project of up to 128 characters,
up to 64 servers of up to 63 characters each and as many left out with their reasons, and
a policy revision, about 11 KiB of JSON, with room."""
REGISTRATION: Final = "registration.json"
"""A connector project's registration, in its directory under ``connectors.directory``."""
CONNECTOR_TOKEN: Final = "connector.token"  # noqa: S105 - the token file's name, not a token
MAX_JOURNAL_BYTES: Final = 16 * 1024 * 1024
KEPT_ISSUES: Final = 256
"""The journal keeps the latest issues only: the latest is what replays, and the window
refuses the manager's recent requests as superseded. A request older than the window is
treated as new, which mints fresh values and revokes, never handing out older ones."""

RequestId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]


class CredentialsRequest(StrictContract):
    """The manager's journaled request ID; it chooses no value control issues."""

    request: RequestId


class Issued(Contract):
    generation: Identifier
    token: str = Field(min_length=64, max_length=64, repr=False)


RefusalKind = Literal["invalid_request", "superseded", "occupied", "unavailable"]


class Refused(Contract):
    error: RefusalKind
    message: str = Field(default="", max_length=512)


class Issue(Contract):
    """One request. ``revoked``: the previous token is replaced, no value issued yet."""

    request: RequestId
    state: Literal["revoked", "issued", "superseded"]
    generation: Identifier | None = None
    token_sha256: Sha256 | None = None


class Journal(Contract):
    issues: tuple[Issue, ...] = ()


class CredentialsError(Exception):
    """A refused issue; ``kind`` is the wire error kind."""

    def __init__(
        self, kind: Literal["superseded", "occupied", "invalid_request"], message: str
    ) -> None:
        super().__init__(message)
        self.kind: Literal["superseded", "occupied", "invalid_request"] = kind


def _publish(path: Path, data: bytes) -> None:
    """Fsync a private file and atomically replace ``path``; readers see old or new."""
    descriptor, temporary = tempfile.mkstemp(prefix=".credentials-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _private_text(path: Path, maximum: int) -> str | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode) or mode & 0o077:
        raise ValueError("runtime credential state must be a private regular file")
    if path.stat().st_size > maximum:
        raise ValueError("runtime credential state exceeds its size bound")
    return path.read_text(encoding="utf-8").strip()


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class RuntimeCredentials:
    """The KRB-7 issue states over the journal, the token file and the generation file.

    Every method is synchronous and called from the event loop, so requests are
    serialized and the occupancy observed by ``issue`` cannot change while it runs.
    """

    def __init__(
        self,
        journal: Path,
        token_file: Path,
        generation_file: Path,
        *,
        placeholder: str,
        entropy: Callable[[int], bytes] = secrets.token_bytes,
    ) -> None:
        self._journal_file = journal
        self._token_file = token_file
        self._generation_file = generation_file
        self._placeholder = placeholder
        self._entropy = entropy
        self._journal = Journal()

    def start(self) -> None:
        """Revoke at process start: a fresh unissued token, the last issue superseded.

        A request left ``revoked`` by a crash stays so: its retry mints fresh values.
        """
        self._journal_file.parent.mkdir(parents=True, exist_ok=True)
        text = _private_text(self._journal_file, MAX_JOURNAL_BYTES)
        self._journal = Journal.model_validate_json(text) if text is not None else Journal()
        self._revoke()
        latest = self._journal.issues[-1] if self._journal.issues else None
        if latest is not None and latest.state == "issued":
            self._save_latest(latest.model_copy(update={"state": "superseded"}))

    def issue(self, request: str, *, occupied: bool) -> Issued:
        """Replay the latest issue, refuse an older one, or revoke and mint new values.

        ``occupied`` is whether a runtime is connected or draining; it is checked after
        the revocation, so a connected runtime is refused at its next frame either way.
        """
        issues = self._journal.issues
        latest = issues[-1] if issues else None
        if latest is not None and latest.request == request and latest.state == "issued":
            current = self._current(latest)
            if current is not None:
                return current
            self._save_latest(latest.model_copy(update={"state": "superseded"}))
            raise CredentialsError("superseded", "the issued credentials are no longer current")
        retry = latest is not None and latest.request == request and latest.state == "revoked"
        if not retry:
            if any(issue.request == request for issue in issues):
                raise CredentialsError("superseded", "the request was superseded")
            if latest is not None:
                issues = (*issues[:-1], latest.model_copy(update={"state": "superseded"}))
            self._save((*issues, Issue(request=request, state="revoked")))
        self._revoke()
        if occupied:
            raise CredentialsError("occupied", "a runtime is connected or draining")
        generation = self._mint_generation()
        token = self._entropy(32).hex()
        # A crash before the journal write leaves this request revoked, and control's
        # restart replaces the token, so these values are never handed out later.
        _publish(self._generation_file, generation.encode() + b"\n")
        _publish(self._token_file, token.encode() + b"\n")
        self._save_latest(
            Issue(
                request=request, state="issued", generation=generation, token_sha256=_digest(token)
            )
        )
        return Issued(generation=generation, token=token)

    def _current(self, latest: Issue) -> Issued | None:
        token = _private_text(self._token_file, 258)
        generation = _private_text(self._generation_file, 130)
        if token is None or generation is None:
            return None
        if _digest(token) != latest.token_sha256 or generation != latest.generation:
            return None
        return Issued(generation=generation, token=token)

    def _mint_generation(self) -> str:
        used = {issue.generation for issue in self._journal.issues if issue.generation}
        used.add(self._placeholder)
        stray = _private_text(self._generation_file, 130)
        if stray is not None:
            used.add(stray)
        while (generation := f"runtime-{self._entropy(12).hex()}") in used:
            pass
        return generation

    def _revoke(self) -> None:
        _publish(self._token_file, self._entropy(32).hex().encode() + b"\n")

    def _save_latest(self, issue: Issue) -> None:
        self._save((*self._journal.issues[:-1], issue))

    def _save(self, issues: tuple[Issue, ...]) -> None:
        # Bounded, so control never refuses to start on its own history; generations
        # are 96 random bits, so one beyond the window being current again is negligible
        # beside the retained ones and the generation file that are still checked.
        journal = Journal(issues=issues[-KEPT_ISSUES:])
        _publish(self._journal_file, journal.model_dump_json().encode())
        self._journal = journal


class ConnectorCredentialsRequest(StrictContract):
    """The manager's journaled request for one project's connector token (CS-10): the
    project, and the servers its connector serves, which control registers beside the
    token's SHA-256; none for a project its policy leaves with no server, which is
    registered with none and gets no token. Beside them, why it left out each other
    server the records assign to the project, and the policy revision it compiled against
    (MC-15)."""

    request: RequestId
    project: Identifier
    servers: tuple[Identifier, ...] = Field(default=(), max_length=64)
    left_out: dict[Identifier, Reason] = Field(default_factory=dict[str, Reason], max_length=64)
    policy: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")

    @field_validator("servers")
    @classmethod
    def distinct(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("a connector request names each server once")
        return value


class ConnectorUnregisterRequest(StrictContract):
    """The manager's journaled request to unregister one project's connector (CS-10): its
    fence, a teardown or the operator's ``replace-connector``. The project's registration
    and token go at once, so that its connector is down (CS-34) until the manager's next
    issue, and every earlier request of the project is superseded."""

    request: RequestId
    project: Identifier


class ConnectorIssued(Contract):
    """A project's connector token, or none for a project that gets no server."""

    project: Identifier
    token: str | None = Field(default=None, min_length=64, max_length=64, repr=False)


class ConnectorIssue(Contract):
    """One request of a project's. ``revoked``: its values are being made, none issued yet;
    ``unregistered``: the project has no registration since it."""

    request: RequestId
    state: Literal["revoked", "issued", "superseded", "unregistered"]
    servers: tuple[Identifier, ...] = ()
    token_sha256: Sha256 | None = None
    left_out: dict[Identifier, Reason] = Field(default_factory=dict[str, Reason])
    policy: str | None = None


class ConnectorJournal(Contract):
    projects: dict[Identifier, tuple[ConnectorIssue, ...]] = Field(
        default_factory=dict[str, tuple[ConnectorIssue, ...]]
    )


@dataclass(frozen=True)
class ConnectorFiles:
    """Where a project's connector registration and token are: in its own directory under
    one directory of control's memory volume, named by the project (MC-26)."""

    registration: Path
    token: Path

    @classmethod
    def of(cls, directory: Path, project: str) -> ConnectorFiles:
        return cls(directory / project / REGISTRATION, directory / project / CONNECTOR_TOKEN)


class ConnectorCredentials:
    """Each connector project's token as control issues it to the runtime manager (CS-10).

    As the runtime's: the latest issue of a project replays while its values are current,
    an older one is refused as superseded, and a new one mints a token, publishes it and
    the registration (its SHA-256 and servers) in one step each, and journals it. Never
    refused as occupied: the registration it replaces is the project's old token's
    supersession, which takes no new relay from then on. An unregister removes both files
    at once and journals itself as the project's latest request, so that no replay or late
    request of an earlier one registers anything again. Called from the event loop, so
    requests are serialized.
    """

    def __init__(
        self,
        journal: Path,
        directory: Path,
        projects: Collection[str],
        assigned: Callable[[str], tuple[str, ...] | None],
        *,
        entropy: Callable[[int], bytes] = secrets.token_bytes,
    ) -> None:
        self._journal_file = journal
        self._projects = {project: ConnectorFiles.of(directory, project) for project in projects}
        self._assigned = assigned
        """The servers the managed records give a connector project's owner, or None for a
        project that is not one (MC-25): the most a registration may name."""
        self._entropy = entropy
        self._journal = ConnectorJournal()

    def start(self) -> None:
        """Revoke at process start: no project is registered until the manager asks again,
        so its connector is down until then (CS-31), and each latest issue is superseded."""
        self._journal_file.parent.mkdir(parents=True, exist_ok=True)
        text = _private_text(self._journal_file, MAX_JOURNAL_BYTES)
        found = ConnectorJournal.model_validate_json(text) if text is not None else None
        self._journal = found or ConnectorJournal()
        for files in self._projects.values():
            for path in (files.registration, files.token):
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                path.unlink(missing_ok=True)
        superseded = {
            project: (*issues[:-1], issues[-1].model_copy(update={"state": "superseded"}))
            for project, issues in self._journal.projects.items()
            if issues and issues[-1].state == "issued"
        }
        if superseded:
            self._save(self._journal.projects | superseded)

    def issue(
        self,
        request: str,
        project: str,
        servers: tuple[str, ...],
        left_out: Mapping[str, Reason] | None = None,
        policy: str | None = None,
    ) -> ConnectorIssued:
        """Replay the project's latest issue, refuse an older one, or mint its next token.
        The servers, and those left out, must be the ones the managed records assign to the
        connector project now: an owner never registers more (MC-25)."""
        files = self._projects.get(project)
        if files is None:
            raise CredentialsError(
                "invalid_request", f"{project} is not a project control issues connector tokens for"
            )
        if len(set(servers)) != len(servers):
            raise CredentialsError("invalid_request", "a connector request names each server once")
        left: dict[str, Reason] = dict(left_out or {})
        assigned = self._assigned(project)
        if assigned is None:
            raise CredentialsError(
                "invalid_request", f"the managed records make {project} no connector project"
            )
        unknown = sorted((set(servers) | set(left)) - set(assigned))
        if unknown:
            raise CredentialsError(
                "invalid_request",
                f"servers the records do not assign to {project}: {', '.join(unknown)}"[:500],
            )
        try:
            # A server named in both is one its connector holds for listings only (MC-31).
            listed_apart(servers, left)
        except ValueError as error:
            raise CredentialsError("invalid_request", str(error)) from None
        issues = self._journal.projects.get(project, ())
        latest = issues[-1] if issues else None
        if latest is not None and latest.request == request and latest.state == "issued":
            if (latest.servers, latest.left_out, latest.policy) != (servers, left, policy):
                raise CredentialsError("invalid_request", "the request named other servers")
            current = self._current(project, files, latest)
            if current is not None:
                return current
            self._replace(project, latest.model_copy(update={"state": "superseded"}))
            raise CredentialsError("superseded", "the issued token is no longer current")
        retry = latest is not None and latest.request == request and latest.state == "revoked"
        if not retry:
            if any(issue.request == request for issue in issues):
                raise CredentialsError("superseded", "the request was superseded")
            if latest is not None:
                issues = (*issues[:-1], latest.model_copy(update={"state": "superseded"}))
            issues = (*issues, ConnectorIssue(request=request, state="revoked", servers=servers))
            self._save(self._journal.projects | {project: issues})
        token = self._entropy(32).hex() if servers else None
        digest = _digest(token) if token is not None else None
        files.registration.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A crash before the journal write leaves this request revoked, and control's
        # restart unregisters the project, so this token is never handed out later.
        if token is not None:
            _publish(files.token, token.encode() + b"\n")
        else:
            files.token.unlink(missing_ok=True)
        registration = ConnectorRegistrationFile(
            token_sha256=digest, servers=servers, left_out=left, policy=policy
        )
        _publish(files.registration, registration.model_dump_json().encode() + b"\n")
        self._replace(
            project,
            ConnectorIssue(
                request=request,
                state="issued",
                servers=servers,
                token_sha256=digest,
                left_out=left,
                policy=policy,
            ),
        )
        return ConnectorIssued(project=project, token=token)

    def unregister(self, request: str, project: str) -> None:
        """The project unregistered under ``request``: its registration and token removed,
        so that its connector is down (CS-34) and its token takes no new relay; replayed
        while it is the project's latest request, and refused as superseded once it is not."""
        files = self._projects.get(project)
        if files is None:
            raise CredentialsError(
                "invalid_request", f"{project} is not a project control issues connector tokens for"
            )
        issues = self._journal.projects.get(project, ())
        latest = issues[-1] if issues else None
        replay = latest is not None and latest.request == request
        if (replay and latest is not None and latest.state != "unregistered") or (
            not replay and any(issue.request == request for issue in issues)
        ):
            raise CredentialsError("superseded", "the request was superseded")
        # Removed before the journal names the request: a crash between leaves the project
        # unregistered, as control's restart does anyway.
        for path in (files.registration, files.token):
            path.unlink(missing_ok=True)
        if replay:
            return
        if latest is not None:
            issues = (*issues[:-1], latest.model_copy(update={"state": "superseded"}))
        issues = (*issues, ConnectorIssue(request=request, state="unregistered"))
        self._save(self._journal.projects | {project: issues})

    def _current(
        self, project: str, files: ConnectorFiles, latest: ConnectorIssue
    ) -> ConnectorIssued | None:
        """The latest issue's token, while the registration and the token file are still
        its own; None when either is gone, changed or not a private file."""
        try:
            text = _private_text(files.registration, 64 * 1024)
            if text is None:
                return None
            registered = ConnectorRegistrationFile.model_validate_json(text)
            token = _private_text(files.token, 258) if latest.token_sha256 is not None else None
        except ValueError:
            return None
        if (registered.token_sha256, registered.servers, registered.left_out) != (
            latest.token_sha256,
            latest.servers,
            latest.left_out,
        ):
            return None
        if latest.token_sha256 is None:
            return ConnectorIssued(project=project)
        if token is None or _digest(token) != latest.token_sha256:
            return None
        return ConnectorIssued(project=project, token=token)

    def _replace(self, project: str, issue: ConnectorIssue) -> None:
        issues = self._journal.projects.get(project, ())
        self._save(self._journal.projects | {project: (*issues[:-1], issue)})

    def _save(self, projects: dict[str, tuple[ConnectorIssue, ...]]) -> None:
        journal = ConnectorJournal(
            projects={project: issues[-KEPT_ISSUES:] for project, issues in projects.items()}
        )
        _publish(self._journal_file, journal.model_dump_json().encode())
        self._journal = journal


class ConnectorRegistrationFile(Contract):
    """A registration as control writes it, in the shape the connector listener reads
    (``connector_hub.ConnectorRegistration``)."""

    token_sha256: Sha256 | None = None
    servers: tuple[Identifier, ...] = ()
    left_out: dict[Identifier, Reason] = Field(default_factory=dict[str, Reason])
    policy: str | None = None
