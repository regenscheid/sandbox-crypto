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
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import tomllib
from pathlib import Path
from typing import Annotated, Final, Literal, Self

from pydantic import Field, StringConstraints, ValidationError, model_validator

from sandbox_science.contracts import Contract
from sandbox_science.contracts.model import Sha256
from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.control.errors import CONFLICT, INVALID_REQUEST
from sandbox_science.orchestrator.control.store import store_path

from . import store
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
_ORDER: Final[tuple[Kind, ...]] = ("server", "credential", "project", "assignment", "source")
UNAPPLIED: Final = (
    "the connectors follow the records as they stand, so a connector project the file names "
    "and the records do not loses its connector at the owners' next poll"
)
"""What a refused apply of the site's or the launcher's file means (MC-25, MC-50)."""
NO_SEALING: Final = (
    "credential_file is sealed to the registrar's public key (MC-9, MC-19), which this "
    "version does not have yet: until it does, the operator registers the provider "
    '(credential = "external")'
)


class FileServer(Server):
    credential: Literal["external"] | None = None
    """``external``: the operator registers the server's provider (MC-50)."""
    credential_file: Text | None = None
    """A file of ``KEY=VALUE`` lines, sealed on the operator's machine (MC-9)."""


class FileProject(Contract):
    connectors: bool = True
    servers: tuple[ServerName, ...] = Field(default=(), max_length=MAX_SERVERS)
    pins: dict[str, str] = Field(default_factory=dict[str, str])

    @model_validator(mode="after")
    def _connectors(self) -> Self:
        if self.servers and not self.connectors:
            raise ValueError("a project without connectors is assigned no servers")
        if self.pins:
            raise ValueError(
                "a file's pins wait for fetched revisions (MC-38): pin with skills pin"
            )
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
    kind: Kind
    name: str
    revision: int
    """The record's revision the step starts from: 0 for none."""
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
    return found.model_copy(update={"sources": sources}), hashlib.sha256(raw).hexdigest()


def wanted(found: ManagedFile) -> dict[tuple[Kind, str], Body | str]:
    """The records the file lists, each a body, or why it cannot be made (a string)."""
    records: dict[tuple[Kind, str], Body | str] = {}
    for name, server in found.servers.items():
        records["server", name] = Server.model_validate(
            server.model_dump(exclude={"credential", "credential_file"})
        )
        if server.credential_file is not None:
            records["credential", name] = NO_SEALING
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
) -> Plan:
    """What applying the file would do (``--dry-run``): its steps made in a transaction
    that is then rolled back, so that a step the apply's checks would refuse is
    ``refused`` here too, and the dry run's digest is the apply's while nothing changes."""
    try:
        # Nothing it makes stands, so its events are not logged either.
        with store.held(), records.control.write() as tx:
            raise _DryRunEndError(_tried(tx.sql, found, digest, adopt))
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
) -> Plan:
    """Make the plan's changes in one transaction, attributed to ``file:<label>`` with the
    file's digest, and ``by`` (who ran it) in the apply's event. ``expected`` is a dry
    run's plan digest, which must still be the plan; a plan with a refused step changes
    nothing."""
    actor = _actor(found, digest)
    try:
        with store.held() as lines:
            with records.control.write() as tx:
                made = _tried(tx.sql, found, digest, adopt)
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


def _tried(db: sqlite3.Connection, found: ManagedFile, digest: str, adopt: frozenset[str]) -> Plan:
    """The plan, its steps made in ``db`` through the operations, each in a savepoint: a
    step a check refuses is rolled back and becomes ``refused``, with the check's reason,
    and the later steps go on, so that the plan names every refusal."""
    with store.tolerant():  # a record that no longer parses is changed to the file's
        return _tried_steps(db, found, digest, adopt)


def _tried_steps(
    db: sqlite3.Connection, found: ManagedFile, digest: str, adopt: frozenset[str]
) -> Plan:
    actor = _actor(found, digest)
    steps = _steps(db, found, adopt)
    bodies = wanted(found)
    order = sorted(
        range(len(steps)), key=lambda i: (steps[i].action == "remove", _removal(steps[i]))
    )
    for index in order:
        step = steps[index]
        body = bodies.get((step.kind, step.name))
        if step.action not in ("add", "change", "adopt", "remove"):
            continue
        db.execute("SAVEPOINT managed_step")
        try:
            if step.action == "remove":
                store.remove(db, actor, step.kind, step.name, expected=step.revision)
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


def _removal(step: Step) -> int:
    # Dependents go first: an assignment before its project and server.
    return -_ORDER.index(step.kind) if step.action == "remove" else _ORDER.index(step.kind)


def _steps(db: sqlite3.Connection, found: ManagedFile, adopt: frozenset[str]) -> list[Step]:
    """What each record the file lists, or its label owns, comes to, by owner alone."""
    own = f"file:{found.label}"
    steps: list[Step] = []
    listed = wanted(found)
    for (kind, name), body in listed.items():
        current = store.row(db, kind, name)
        revision = 0 if current is None else current.revision
        reason = None
        if isinstance(body, str):
            action, reason = "refused", body
        elif current is None or (
            current.status == "removed" and current.detached_from != found.label
        ):
            action = "add"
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
    return steps


def _migrated(db: sqlite3.Connection, kind: str, name: str) -> bool:
    """Whether the control store's migration made the record and nothing changed it since."""
    made, since = db.execute(
        "SELECT count(*) FILTER (WHERE way='migration'), count(*) FILTER (WHERE way!='migration') "
        "FROM managed_events WHERE kind=? AND name=? AND outcome='done'",
        (kind, name),
    ).fetchone()
    return bool(made) and not since
