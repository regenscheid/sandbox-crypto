# SPDX-License-Identifier: MIT
"""A declarative file of managed records, its dry run and its apply
(docs/specs/managed-connectors-and-skills.md, MC-8, MC-9, MC-11).

The file names a ``label`` and lists servers, connector projects with their servers, and
skill sources. Each record it makes or adopts is owned by ``file:<label>``. A plan says,
for each record, what an apply would do: ``add``, ``change``, ``remove`` (a record the
label owns that the file no longer lists), ``unchanged``, ``adopt`` (an interactive record
taken back with ``--adopt``), ``diverged`` (detached from this file, left alone), ``gone``
(detached, then removed: not made again) or ``refused``. An apply is one transaction,
which refuses a plan with a refusal, and a plan other than the dry run's whose digest it
is given; applying the same file again changes nothing.

A server's ``credential_file`` is read and sealed by the operator's apply, in its own
process, to the registrar's public key (MC-9, MC-19), at the dry run too, and only the
envelope is stored: a new write when the file's credential has none, holds other keys,
failed or was sealed to another key, or when the apply is told to ``rotate`` it; it is
``unchanged`` otherwise, since its values cannot be compared with what was sealed. Control's
own apply at its start seals nothing: a file that names a credential file is refused there.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Final, Literal, Self

from pydantic import Field, StringConstraints, ValidationError, model_validator

from sandbox_science.contracts import Contract
from sandbox_science.contracts.model import Sha256
from sandbox_science.contracts.sealing import Envelope
from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.control.errors import CONFLICT, INVALID_REQUEST
from sandbox_science.orchestrator.control.store import store_path

from . import credentials, pins, store
from .records import (
    INTERACTIVE,
    MAX_PROJECTS,
    MAX_SERVERS,
    MAX_SOURCES,
    SOURCE,
    Actor,
    Assignment,
    Body,
    Credential,
    Kind,
    Label,
    Origin,
    Project,
    ProjectName,
    Record,
    Server,
    ServerName,
    Source,
    Text,
)

_log = logging.getLogger(__name__)

MAX_BYTES: Final = 262144
GENERATED: Final = frozenset({"launcher", "site"})
"""The labels of the files the launcher and the site generator write from today's
configuration, which take what the control store's migration made from it (MC-50)."""
_ORDER: Final[tuple[str, ...]] = ("server", "credential", "project", "assignment", "source", "pin")
UNAPPLIED: Final = (
    "the connectors follow the records as they stand, so a connector project the file names "
    "and the records do not loses its connector at the owners' next poll"
)
"""What a refused apply of the site's or the launcher's file means (MC-25, MC-50)."""
NO_SEALER: Final = (
    "credential_file is read and sealed by the operator's managed apply, in their own "
    "process (MC-9); this apply seals nothing"
)

type Sealer = Callable[[str, Server, Path], Envelope]
"""Reads a server's credential file and seals its values for a new write (MC-9)."""


@dataclass(frozen=True)
class FileCredential:
    """A server's credential as a file gives it: the file its values are read from."""

    path: Path
    keys: tuple[str, ...]


class FileServer(Server):
    credential: Literal["external"] | None = None
    """``external``: the operator registers the server's provider (MC-50)."""
    credential_file: Text | None = None
    """A file of ``KEY=VALUE`` lines, the operator's own and mode 600, against the managed
    file's directory, sealed on the operator's machine at each apply that sets it (MC-9)."""

    @model_validator(mode="after")
    def _credential(self) -> Self:
        if self.credential is not None and self.credential_file is not None:
            raise ValueError("a server's credential is external or read from a file, not both")
        if self.credential_file is not None and self.auth not in credentials.STATIC:
            raise ValueError("only a headers or bearer server takes a credential file")
        return self


class FileProject(Contract):
    connectors: bool = True
    servers: tuple[ServerName, ...] = Field(default=(), max_length=MAX_SERVERS)
    pins: dict[
        Annotated[str, StringConstraints(pattern=rf"^{SOURCE}$")],
        Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")],
    ] = Field(default_factory=dict[str, str], max_length=MAX_SOURCES)
    """Each source's fetched revision the project pins (MC-41), by its full hash: its
    commit's, or its archive's or snapshot's SHA-256. A file is applied again and again,
    so a prefix, which a later fetch could match as well, is no pin of a revision."""

    @model_validator(mode="after")
    def _connectors(self) -> Self:
        if self.servers and not self.connectors:
            raise ValueError("a project without connectors is assigned no servers")
        if "builtin" in self.pins:
            raise ValueError("the built-in skills are pinned at each run's start")
        return self


class FileSource(Contract):
    git: Origin | None = None
    archive: Origin | None = None
    ref: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    path: Annotated[str, StringConstraints(max_length=1024)] | None = None
    model_pass: bool = False

    @model_validator(mode="after")
    def _origin(self) -> Self:
        if (self.git is None) == (self.archive is None):
            raise ValueError("a source names one of git and archive")
        return self


class ManagedFile(Contract):
    label: Label
    servers: dict[ServerName, FileServer] = Field(
        default_factory=dict[str, FileServer], max_length=MAX_SERVERS
    )
    projects: dict[ProjectName, FileProject] = Field(
        default_factory=dict[str, FileProject], max_length=MAX_PROJECTS
    )
    sources: dict[Annotated[str, StringConstraints(pattern=rf"^{SOURCE}$")], FileSource] = Field(
        default_factory=dict[str, FileSource], max_length=MAX_SOURCES
    )

    @model_validator(mode="after")
    def _named(self) -> Self:
        if "builtin" in self.sources:
            raise ValueError("builtin names the built-in skills")
        for project, listed in self.projects.items():
            if stray := sorted(set(listed.servers) - set(self.servers)):
                raise ValueError(f"projects.{project}.servers names no server of the file: {stray}")
        return self


class Step(Contract):
    action: Literal["add", "change", "remove", "unchanged", "adopt", "diverged", "gone", "refused"]
    kind: Kind | Literal["pin"]
    name: str
    """A pin's is ``PROJECT/SOURCE``."""
    revision: int
    """The record's or the pin's revision the step starts from: 0 for none."""
    reason: str | None = None


class Plan(Contract):
    label: Label
    file: Sha256
    """The file's SHA-256."""
    steps: tuple[Step, ...]
    digest: Sha256
    """What ``--plan`` names: of the file's digest and every step."""
    applied: bool = False


def load(path: Path) -> tuple[ManagedFile, str]:
    """The file at ``path`` and its SHA-256. An archive's path is against the file's
    directory. A key the form does not have, such as a value, is refused (MC-9)."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
    except OSError as error:
        raise ControlError(INVALID_REQUEST, f"cannot read {path}: {error.strerror}") from None
    if len(raw) > MAX_BYTES:
        raise ControlError(INVALID_REQUEST, f"{path} is over {MAX_BYTES} bytes")
    try:
        found = ManagedFile.model_validate(tomllib.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ControlError(INVALID_REQUEST, f"{path} is not TOML: {error}") from None
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or 'the file'}: {item['msg']}"
            for item in error.errors()
        )
        raise ControlError(INVALID_REQUEST, f"{path} is not a managed file: {problems}") from None
    sources = {
        name: source.model_copy(update={"archive": str(path.parent.absolute() / source.archive)})
        if source.archive is not None
        else source
        for name, source in found.sources.items()
    }
    servers = {
        name: server.model_copy(
            update={"credential_file": str(path.parent.absolute() / server.credential_file)}
        )
        if server.credential_file is not None
        else server
        for name, server in found.servers.items()
    }
    found = found.model_copy(update={"sources": sources, "servers": servers})
    return found, hashlib.sha256(raw).hexdigest()


def wanted(found: ManagedFile) -> dict[tuple[Kind, str], Body | FileCredential | str]:
    """The records the file lists, each a body, a credential read from a file, or why it
    cannot be made (a string)."""
    records: dict[tuple[Kind, str], Body | FileCredential | str] = {}
    for name, server in found.servers.items():
        records["server", name] = Server.model_validate(
            server.model_dump(exclude={"credential", "credential_file"})
        )
        if server.credential_file is not None:
            records["credential", name] = FileCredential(
                Path(server.credential_file), server.keys()
            )
        elif server.credential == "external" and server.keys():
            records["credential", name] = Credential(keys=server.keys(), state="external")
    for project, listed in found.projects.items():
        if listed.connectors:
            records["project", project] = Project()
        for server in listed.servers:
            records["assignment", f"{project}/{server}"] = Assignment()
    for name, source in found.sources.items():
        kind = "git" if source.git is not None else "archive"
        records["source", name] = Source(
            kind=kind, origin=source.git or source.archive or "", ref=source.ref,
            path=source.path, model_pass=source.model_pass,
        )  # fmt: skip
    return dict(sorted(records.items(), key=lambda item: _ORDER.index(item[0][0])))


def plan(
    records: store.ManagedRecords,
    found: ManagedFile,
    digest: str,
    adopt: frozenset[str] = frozenset(),
    *,
    rotate: frozenset[str] = frozenset(),
    sealer: Sealer | None = None,
) -> Plan:
    """What applying the file would do (``--dry-run``): its steps made in a transaction
    that is then rolled back, so that a step the apply's checks would refuse is
    ``refused`` here too, and the dry run's digest is the apply's while nothing changes."""
    tried = _Tried(credentials.state_dir(records), adopt, rotate, sealer)
    try:
        # Nothing it makes stands, so its events are not logged either.
        with store.held(), records.control.write() as tx:
            raise _DryRunEndError(_tried(tx.sql, found, digest, tried))
    except _DryRunEndError as dry:
        return dry.made


def apply(
    records: store.ManagedRecords,
    found: ManagedFile,
    digest: str,
    *,
    by: str,
    expected: str | None = None,
    adopt: frozenset[str] = frozenset(),
    rotate: frozenset[str] = frozenset(),
    sealer: Sealer | None = None,
) -> Plan:
    """Make the plan's changes in one transaction, attributed to ``file:<label>`` with the
    file's digest, and ``by`` (who ran it) in the apply's event. ``expected`` is a dry
    run's plan digest, which must still be the plan; a plan with a refused step changes
    nothing. ``sealer`` reads and seals a server's credential file, the operator's apply's
    alone; ``rotate`` names the servers whose credential file is sealed again anyway."""
    actor = _actor(found, digest)
    tried = _Tried(credentials.state_dir(records), adopt, rotate, sealer)
    try:
        with store.held() as lines:
            with records.control.write() as tx:
                made = _tried(tx.sql, found, digest, tried)
                if expected is not None and expected != made.digest:
                    raise ControlError(
                        CONFLICT, "the records changed since the dry run: run it again"
                    )
                refused = [
                    f"{s.kind} {s.name}: {s.reason}" for s in made.steps if s.action == "refused"
                ]
                if refused:
                    raise ControlError(
                        CONFLICT, "the file cannot be applied: " + "; ".join(refused)
                    )
                actions = [step.action for step in made.steps]
                counts = {action: actions.count(action) for action in sorted(set(actions))}
                detail: dict[str, object] = {
                    "file": digest,
                    "plan": made.digest,
                    "by": by,
                    "counts": counts,
                }
                store.event(tx.sql, actor, "apply", None, found.label, 0, 0, detail)
            store.emit(lines)
            store.truncated(records.control)
        return made.model_copy(update={"applied": True})
    except ControlError as error:
        said: dict[str, object] = {"file": digest, "by": by, "reason": error.message}
        with records.control.write() as tx:
            store.event(tx.sql, actor, "apply", None, found.label, 0, 0, said, "refused")
        raise


def apply_at_start(state_dir: Path, path: Path) -> Plan | None:
    """Control's apply of the site's file at each start (MC-50). A refusal, or any trouble
    of the store's, leaves the records as they were, which control and the owners follow
    (MC-25, MC-26): it is logged, and control starts all the same."""
    control = ControlStore(store_path(state_dir))
    try:
        found, digest = load(path)
        made = apply(store.ManagedRecords(control), found, digest, by="control at its start")
    except ControlError as error:
        _log.error("managed records: %s was not applied: %s; %s", path, error.message, UNAPPLIED)
        return None
    except sqlite3.Error as error:
        _log.error(
            "managed records: %s was not applied: the control store: %s; %s", path, error, UNAPPLIED
        )
        return None
    finally:
        control.close()
    changed = sum(step.action in ("add", "change", "remove", "adopt") for step in made.steps)
    _log.info("managed records: applied the file %s (%s): %d changes", found.label, digest, changed)
    return made


class _DryRunEndError(Exception):
    """Ends a dry run's transaction, rolling back what its steps made."""

    def __init__(self, made: Plan) -> None:
        super().__init__("dry run")
        self.made = made


def _actor(found: ManagedFile, digest: str) -> Actor:
    return Actor(way="file", name=found.label, digest=digest)


@dataclass(frozen=True)
class _Tried:
    """What a plan is made with besides the file: the control store's directory, where the
    sealing key is, the records to adopt, the credentials to seal again, and the sealer."""

    folder: Path
    adopt: frozenset[str]
    rotate: frozenset[str]
    sealer: Sealer | None


def _tried(db: sqlite3.Connection, found: ManagedFile, digest: str, tried: _Tried) -> Plan:
    """The plan, its steps made in ``db`` through the operations, each in a savepoint: a
    step a check refuses is rolled back and becomes ``refused``, with the check's reason,
    and the later steps go on, so that the plan names every refusal."""
    with store.tolerant():  # a record that no longer parses is changed to the file's
        return _tried_steps(db, found, digest, tried)


def _tried_steps(db: sqlite3.Connection, found: ManagedFile, digest: str, tried: _Tried) -> Plan:
    actor = _actor(found, digest)
    try:
        key: str | None = credentials.sealing_key(tried.folder).id
    except ControlError:
        key = None
    steps = _steps(db, found, tried.adopt, tried.rotate, key)
    bodies = wanted(found)
    order = sorted(
        range(len(steps)), key=lambda i: (steps[i].action == "remove", _removal(steps[i]))
    )
    for index in order:
        step = steps[index]
        if step.action not in ("add", "change", "adopt", "remove"):
            continue
        db.execute("SAVEPOINT managed_step")
        try:
            if step.kind == "pin":
                project, source = step.name.split("/")
                if step.action == "remove":
                    pins.unpinned(db, actor, project, source)
                else:
                    wanted_pin = found.projects[project].pins[source]
                    pins.pinned(
                        db, actor, project, source, wanted_pin, adopt=step.action == "adopt"
                    )
            elif step.action == "remove":
                store.remove(db, actor, step.kind, step.name, expected=step.revision)
            elif isinstance(body := bodies.get((step.kind, step.name)), FileCredential):
                if tried.sealer is None:
                    raise ControlError(INVALID_REQUEST, NO_SEALER)
                server = bodies["server", step.name]
                assert isinstance(server, Server)  # noqa: S101 - each credential's server
                envelope = tried.sealer(step.name, server, body.path)
                credentials.set_in(
                    db, tried.folder, actor, step.name, envelope,
                    expected=step.revision, adopt=step.action == "adopt",
                )  # fmt: skip
            elif not isinstance(body, str | None):
                store.put(
                    db, actor, step.kind, step.name, body, expected=step.revision,
                    operation=step.action, adopt=step.action == "adopt",
                )  # fmt: skip
        except (ControlError, sqlite3.IntegrityError) as error:
            db.execute("ROLLBACK TO managed_step")
            reason = error.message if isinstance(error, ControlError) else store.refused(error)
            steps[index] = step.model_copy(update={"action": "refused", "reason": reason})
        finally:
            db.execute("RELEASE managed_step")
    shown = [step.model_dump(mode="json") for step in steps]
    plan_digest = hashlib.sha256(
        json.dumps({"file": digest, "steps": shown}, sort_keys=True).encode()
    ).hexdigest()
    return Plan(label=found.label, file=digest, steps=tuple(steps), digest=plan_digest)


def _sealed(current: Record, body: FileCredential, key: str | None) -> bool:
    """Whether a file's credential stands as its credential file last set it: sealed to the
    registrar's key now, for its keys, and not failed. Its values cannot be compared."""
    held = current.body
    return (
        current.status == "active"
        and current.state != store.UNREADABLE
        and isinstance(held, Credential)
        and held.state in ("pending", "applied")
        and held.sealed_to == key
        and held.keys == body.keys
    )


def _removal(step: Step) -> int:
    # Dependents go first: an assignment before its project and server.
    return -_ORDER.index(step.kind) if step.action == "remove" else _ORDER.index(step.kind)


def _steps(
    db: sqlite3.Connection,
    found: ManagedFile,
    adopt: frozenset[str],
    rotate: frozenset[str] = frozenset(),
    key: str | None = None,
) -> list[Step]:
    """What each record the file lists, or its label owns, comes to, by owner alone; a
    credential read from a file by what was last sealed of it (``_sealed``)."""
    own = f"file:{found.label}"
    steps: list[Step] = []
    listed = wanted(found)
    for (kind, name), body in listed.items():
        current = store.row(db, kind, name)
        revision = 0 if current is None else current.revision
        reason = None
        if isinstance(body, str):
            action, reason = "refused", body
        elif isinstance(body, FileCredential) and key is None:
            action = "refused"
            reason = "credential_file is sealed to the registrar's key, which is not recorded"
        elif current is None or (
            current.status == "removed" and current.detached_from != found.label
        ):
            action = "add"
        elif current.owner == own and isinstance(body, FileCredential):
            action = "unchanged" if _sealed(current, body, key) and name not in rotate else "change"
        elif current.owner == own:
            sound = current.state != store.UNREADABLE
            action = "unchanged" if current.body == body and sound else "change"
        elif (
            current.owner == INTERACTIVE
            and current.detached_from == found.label
            and name not in adopt
        ):
            action = "gone" if current.status == "removed" else "diverged"
            reason = "detached from the file: --adopt it to take it back"
        elif current.owner == INTERACTIVE and (
            name in adopt
            or (_migrated(db, kind, name) and (found.label in GENERATED or current.body == body))
        ):
            # A record the store's migration made from the imports the configuration made
            # is the file's to take, as long as nothing has changed it since (MC-50): the
            # launcher's or the site's file, which the same configuration wrote, or any
            # file that leaves it as it is. Another file that would change it adopts it.
            action = "adopt"
            reason = "made by the control store's migration" if name not in adopt else None
            if current.status == "disabled":
                reason = "it stays disabled: restore it before it is adopted to serve it"
        else:
            action = "refused"
            reason = (
                f"owned by {current.owner}"
                if current.owner != INTERACTIVE
                else f"an interactive record has this name: --adopt {name} to take it"
            )
        steps.append(Step(action=action, kind=kind, name=name, revision=revision, reason=reason))
    for kind, name, revision in db.execute(
        "SELECT kind,name,revision FROM managed_records WHERE owner=? "
        "AND status!='removed' ORDER BY kind,name",
        (own,),
    ).fetchall():
        if (kind, name) not in listed:
            steps.append(Step(action="remove", kind=kind, name=name, revision=revision))
    return steps + _pin_steps(db, found, adopt)


def _pin_steps(db: sqlite3.Connection, found: ManagedFile, adopt: frozenset[str]) -> list[Step]:
    """What each pin the file lists comes to, and each pin it made that it no longer
    lists, which is removed (MC-8, MC-41): a pin is the file's while it pinned it last."""
    own = f"file:{found.label}"
    steps: list[Step] = []
    for project, listed in found.projects.items():
        for source, revision in listed.pins.items():
            name = f"{project}/{source}"
            held = db.execute(
                "SELECT p.revision,i.commit_id,i.archive_sha256,i.snapshot FROM "
                "project_skill_pins p JOIN skill_imports i USING(import_id) "
                "WHERE p.project=? AND p.source=?",
                (project, source),
            ).fetchone()
            fetched = db.execute(
                "SELECT 1 FROM skill_imports WHERE source=? AND (commit_id=? "
                "OR archive_sha256=? OR snapshot=?)",
                (source, revision, revision, revision),
            ).fetchone()
            owner = pins.owner(db, project, source) if held else own
            step = Step(action="add", kind="pin", name=name, revision=held[0] if held else 0)
            if fetched is None:
                reason = f"{source} has no fetched revision {revision}: fetch it first"
                step = step.model_copy(update={"action": "refused", "reason": reason})
            elif held is not None and owner == own:
                same = revision in held[1:]
                step = step.model_copy(update={"action": "unchanged" if same else "change"})
            elif held is not None and name in adopt and owner == INTERACTIVE:
                step = step.model_copy(update={"action": "adopt"})
            elif held is not None:
                reason = (
                    f"pinned by {owner}"
                    if owner != INTERACTIVE
                    else f"pinned interactively: --adopt {name} to take it"
                )
                step = step.model_copy(update={"action": "refused", "reason": reason})
            steps.append(step)
    listed = {f"{p}/{s}" for p, listed in found.projects.items() for s in listed.pins}
    for project, source, revision in db.execute(
        "SELECT p.project,p.source,p.revision FROM project_skill_pins p ORDER BY 1,2"
    ).fetchall():
        name = f"{project}/{source}"
        if name not in listed and pins.owner(db, project, source) == own:
            steps.append(Step(action="remove", kind="pin", name=name, revision=revision))
    return steps


def _migrated(db: sqlite3.Connection, kind: str, name: str) -> bool:
    """Whether the control store's migration made the record and nothing changed it since."""
    made, since = db.execute(
        "SELECT count(*) FILTER (WHERE way='migration'), count(*) FILTER (WHERE way!='migration') "
        "FROM managed_events WHERE kind=? AND name=? AND outcome='done'",
        (kind, name),
    ).fetchone()
    return bool(made) and not since
