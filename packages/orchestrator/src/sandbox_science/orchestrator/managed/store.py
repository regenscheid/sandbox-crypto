# SPDX-License-Identifier: MIT
"""The managed-records operations (docs/specs/managed-connectors-and-skills.md, MC-3 to
MC-8, MC-43 to MC-45): the one module the web app, the CLI and a declarative file all
write through, so that each change is checked, written and audited the same way.

Each change names the revision it read (``expected``, 0 for a record never made) and is
one store transaction with its event; a refusal by a check is an event too, written on
its own. A removed record stays as a tombstone with its last revision (MC-3). A record a
file owns changes only by that file's apply, until it is detached (MC-8). The states are
computed, never set (MC-15): what the owners report is control's status
(``GET /mcp-status``, lane M2), so a state that needs their report is ``unknown`` here.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, Final, cast

from pydantic import ValidationError

from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.control.errors import (
    CONFLICT,
    INTERNAL,
    INVALID_REQUEST,
    NOT_FOUND,
    POLICY_DENIED,
)
from sandbox_science.orchestrator.documents import DocumentStore

from .records import (
    BODIES,
    INTERACTIVE,
    KINDS,
    MAX_BODY,
    MAX_PROJECTS,
    MAX_SERVERS,
    MAX_SOURCES,
    NAMES,
    Actor,
    Assignment,
    Body,
    Credential,
    Event,
    Kind,
    Project,
    Record,
    Server,
    Status,
)

_log = logging.getLogger(__name__)

_REFUSALS: Final = (INVALID_REQUEST, NOT_FOUND, CONFLICT, POLICY_DENIED)
_REASON: Final = 2000
"""A refusal's reason as its event keeps it, in characters at most."""
_COUNTED: Final = {"server": MAX_SERVERS, "project": MAX_PROJECTS, "source": MAX_SOURCES}
_INVERSE: Final = {
    ("add", "assignment"): "remove",
    ("remove", "assignment"): "add",
    ("add", "project"): "remove",
    ("remove", "project"): "add",
    ("disable", "server"): "restore",
    ("restore", "server"): "disable",
}
"""The changes undo reverses besides a change of fields (MC-44); a removal of a server, a
source or a credential, and a credential's setting, have none."""


def has_undo(operation: str, kind: str | None) -> bool:
    """Whether undo reverses a change of this operation and kind (MC-44), as ``undo`` does
    for a record's latest change: a change of a record's fields, but a credential's, and
    the changes ``_INVERSE`` names. A removal of a server, a source or a credential, a
    credential's setting and the registrar's outcomes, a detach, a fetch, a pin and an
    unpin have none."""
    if kind is None:
        return False
    return (operation == "change" and kind != "credential") or (operation, kind) in _INVERSE


_OPERATORS: Final = frozenset({"provider", "behind"})
"""A server's fields that are the operator's alone (MC-50): the app sets neither."""


def undo_refusal(
    way: str, operation: str, kind: str | None, detail: Mapping[str, Any], current: Record
) -> tuple[str, str] | None:
    """Why an undo made the way ``way`` (an actor's: ``app``, ``cli``…) does not reverse a
    change of ``operation`` and ``kind`` whose event holds ``detail``, of the record now
    ``current`` (its error kind and reason), or None: what a page asks to offer Undo, with
    no actor of its own to name. A removal that went with another record's (``with``) has
    none for anyone: the removal it went with may have none (a server's, MC-44), and
    another record may hold that name by now, which the undo would take it into. And the
    app's undo makes nothing its routes refuse it: no change of a server's adopted
    provider or of the servers behind a portal, which are the operator's (MC-50), and no
    archive source, since the app adds and changes git sources alone (MC-34)."""
    if "with" in detail:
        return (
            INVALID_REQUEST,
            f"it went with the removal of {detail['with']}: make it again, if it should be, "
            "as a new change",
        )
    if way != "app" or operation != "change":
        return None
    changes = detail.get("changes")
    before = cast(dict[str, list[Any]], changes) if isinstance(changes, dict) else {}
    if kind == "server" and _OPERATORS & before.keys():
        return (
            POLICY_DENIED,
            "it changed a server's adopted provider or the servers behind it, which are the "
            "operator's (MC-50): the CLI undoes it",
        )
    body = current.body
    if kind == "source" and before.get("kind", [getattr(body, "kind", None)])[0] == "archive":
        return (
            POLICY_DENIED,
            "it would leave an archive source, which the app does not write (MC-34): the CLI "
            "undoes it",
        )
    return None


_ROW: Final = (
    "SELECT kind,name,revision,owner,status,body,detached_from,changed FROM managed_records"
)

_SECURE_DELETE: Final = {0: "OFF", 1: "ON", 2: "FAST"}
_HELD: ContextVar[list[tuple[object, ...]] | None] = ContextVar("managed_log", default=None)
"""The log lines of the change being made, which are logged once it commits."""
_CLEARED: ContextVar[list[str] | None] = ContextVar("managed_cleared", default=None)
"""The servers whose envelope the change being made cleared, after which the store's
write-ahead log is truncated (``truncated``)."""
_TOLERANT: ContextVar[bool] = ContextVar("managed_tolerant", default=False)
"""Whether reads take a stored record that no longer parses (``tolerant``)."""
LIVE: Final = ("connected", "scope_needed", "reconnect_needed")
"""The states of an ``oauth`` server's connection whose provider holds a token its
connectors use (``connections``)."""
UNREADABLE: Final = "unreadable"
"""The state of a stored record that no longer parses as its kind, or whose name its kind
no longer takes: shown, held back from the owners, and removable or disabled, never
changed."""


class ManagedRecords:
    """The managed records and their events in one control store."""

    def __init__(self, control: ControlStore) -> None:
        self.control = control

    @classmethod
    def of(cls, documents: DocumentStore) -> ManagedRecords:
        """The records kept in the documents' control store, as the workspace reads and
        changes them: through its read-only store for a view, its writer for a change."""
        return cls(documents.control)

    def records(
        self, kind: str | None = None, *, removed: bool = False, strict: bool = False
    ) -> list[Record]:
        """The records, of ``kind`` or all: a stored record that no longer parses is listed
        in the state ``unreadable``, unless ``strict``, which refuses the whole read."""
        if self.control.missing:
            return []
        with self.control.read() as tx, tolerant(not strict):
            rows = tx.sql.execute(
                f"{_ROW} WHERE (? IS NULL OR kind=?) AND (? OR status!='removed') "
                "ORDER BY kind,name",
                (kind, kind, removed),
            ).fetchall()
            return [_record(tx.sql, row) for row in rows]

    def record(self, kind: str, name: str) -> Record:
        with self.control.read() as tx, tolerant():
            found = row(tx.sql, kind, name)
            if found is None:
                raise ControlError(NOT_FOUND, f"there is no {kind} {name}")
            return found

    def applied(self, label: str) -> str | None:
        """The SHA-256 of the file ``label`` at its last apply, which a file's record is
        shown with (MC-8)."""
        if self.control.missing:
            return None
        with self.control.read() as tx:
            found = tx.sql.execute(
                "SELECT json_extract(detail, '$.file') FROM managed_events WHERE kind IS NULL "
                "AND operation='apply' AND outcome='done' AND name=? ORDER BY event_id DESC",
                (label,),
            ).fetchone()
        return None if found is None else str(found[0])

    def events(
        self,
        *,
        kind: str | None = None,
        name: str | None = None,
        way: str | None = None,
        actor: str | None = None,
        before: int | None = None,
        limit: int = 100,
    ) -> list[Event]:
        """The events, newest first, of one record or all: of one way (``app``, ``cli``,
        ``file``…) or one actor's (by the name it is shown by, such as ``cli:andy``),
        before the event ``before``, for a page after another."""
        if self.control.missing:
            return []
        with self.control.read() as tx:
            rows = tx.sql.execute(
                "SELECT event_id,at,actor,operation,kind,name,before,after,outcome,detail "
                "FROM managed_events WHERE (? IS NULL OR kind=?) AND (? IS NULL OR name=?) "
                "AND (? IS NULL OR way=?) AND (? IS NULL OR event_id<?) "
                "AND (? IS NULL OR CASE way WHEN 'cli' THEN 'cli:' WHEN 'file' THEN 'file:' "
                "ELSE '' END || json_extract(actor, '$.name')=?) "
                "ORDER BY event_id DESC LIMIT ?",
                (kind, kind, name, name, way, way, before, before, actor, actor,
                 max(1, min(limit, 1000))),
            ).fetchall()  # fmt: skip
        return [
            Event(
                event=r[0],
                at=r[1],
                actor=Actor.model_validate_json(r[2]),
                operation=r[3],
                kind=r[4],
                name=r[5],
                before=r[6],
                after=r[7],
                outcome=r[8],
                detail=json.loads(r[9]),
            )
            for r in rows
        ]

    def event(self, event_id: int) -> Event | None:
        """The event ``event_id``; None for one there is not."""
        found = self.events(before=event_id + 1, limit=1)
        return found[0] if found and found[0].event == event_id else None

    def add(self, actor: Actor, kind: Kind, name: str, body: Body, *, expected: int = 0) -> Record:
        return self.write(
            actor, "add", kind, name, lambda db: put(db, actor, kind, name, body, expected=expected)
        )

    def change(self, actor: Actor, kind: Kind, name: str, body: Body, *, expected: int) -> Record:
        return self.write(
            actor, "change", kind, name,
            lambda db: put(db, actor, kind, name, body, expected=expected, operation="change"),
        )  # fmt: skip

    def disable(self, actor: Actor, server: str, *, expected: int) -> Record:
        return self.write(
            actor, "disable", "server", server,
            lambda db: status(db, actor, server, "disabled", expected=expected),
        )  # fmt: skip

    def restore(self, actor: Actor, server: str, *, expected: int) -> Record:
        return self.write(
            actor, "restore", "server", server,
            lambda db: status(db, actor, server, "active", expected=expected),
        )  # fmt: skip

    def remove(self, actor: Actor, kind: Kind, name: str, *, expected: int) -> Record:
        return self.write(
            actor, "remove", kind, name, lambda db: remove(db, actor, kind, name, expected=expected)
        )

    def detach(self, actor: Actor, kind: Kind, name: str, *, expected: int) -> Record:
        """Make a file's record interactive (MC-8): the app's or the operator's explicit
        action, which that file's later applies leave alone."""

        def detach(db: sqlite3.Connection) -> Record:
            with tolerant():  # a file's record that no longer parses is detached to repair
                found = _current(db, actor, kind, name, expected, owned=False, repair=True)
                if (
                    found is None
                    or found.status == "removed"
                    or not found.owner.startswith("file:")
                ):
                    raise ControlError(INVALID_REQUEST, f"{kind} {name} is not a file's record")
                if actor.way == "file":
                    raise ControlError(POLICY_DENIED, "a file does not detach records")
                label = found.owner.removeprefix("file:")
                return _store(
                    db, actor, "detach", found, INTERACTIVE, found.status, found.body, label
                )

        return self.write(actor, "detach", kind, name, detach)

    def undo(self, actor: Actor, event_id: int) -> Record:
        """Make the inverse of a record's latest change, as a new change (MC-44)."""

        def undo(db: sqlite3.Connection) -> Record:
            found = db.execute(
                "SELECT operation,kind,name,after,outcome,detail FROM managed_events "
                "WHERE event_id=?",
                (event_id,),
            ).fetchone()
            if found is None or found[1] is None or found[4] != "done":
                raise ControlError(NOT_FOUND, f"event {event_id} is no change of a record")
            operation, kind, name, after, _, detail = found
            current = row(db, kind, name)
            if current is None or current.revision != after:
                raise ControlError(
                    CONFLICT, f"event {event_id} is not {kind} {name}'s latest change"
                )
            said = json.loads(detail)
            refused = undo_refusal(actor.way, operation, kind, said, current)
            if refused is not None:
                raise ControlError(refused[0], f"event {event_id} has no undo: {refused[1]}")
            note = {"undoes": event_id}
            if operation == "change" and kind != "credential":
                fields = {key: value[0] for key, value in said["changes"].items()}
                body = BODIES[kind].model_validate({**current.body.model_dump(), **fields})
                return put(
                    db, actor, kind, name, body, expected=after, operation="change", note=note
                )
            inverse = _INVERSE.get((operation, kind))
            if inverse is None:
                raise ControlError(INVALID_REQUEST, f"{operation} of a {kind} has no undo")
            if inverse in ("disable", "restore"):
                wanted = "disabled" if inverse == "disable" else "active"
                return status(db, actor, name, wanted, expected=after, note=note)
            if inverse == "remove":
                return remove(db, actor, kind, name, expected=after, note=note)
            again = Assignment() if kind == "assignment" else Project()
            return put(db, actor, kind, name, again, expected=after, note=note)

        return self.write(actor, "undo", None, str(event_id), undo)

    def write[T](
        self,
        actor: Actor,
        operation: str,
        kind: Kind | None,
        name: str,
        action: Callable[[sqlite3.Connection], T],
        refusal: Mapping[str, object] | None = None,
    ) -> T:
        """Make ``action``'s change in one transaction, once ``actor`` may change records
        at all, its log lines logged once it commits; a refusal by a check is an event of
        its own (MC-43), with ``refusal`` beside its reason (who asked for it, when that is
        not ``actor``)."""
        try:
            authorized(actor)
            with held() as lines:
                try:
                    with self.control.write() as tx:
                        made = action(tx.sql)
                except sqlite3.IntegrityError as error:
                    raise ControlError(INVALID_REQUEST, refused(error)) from None
                emit(lines)
                truncated(self.control)
            return made
        except ControlError as error:
            if error.kind in _REFUSALS:
                # A refusal can repeat what it was given, such as a name: bounded, so
                # its event fits.
                said = error.message
                reason: dict[str, object] = {
                    "reason": said if len(said) <= _REASON else f"{said[:_REASON]}…",
                    **(refusal or {}),
                }
                with self.control.write() as tx:
                    event(tx.sql, actor, operation, kind, name, 0, 0, reason, "refused")
            raise


def put(
    db: sqlite3.Connection,
    actor: Actor,
    kind: Kind,
    name: str,
    body: Body,
    *,
    expected: int,
    operation: str = "add",
    note: Mapping[str, object] | None = None,
    adopt: bool = False,
    sealed: bool = False,
) -> Record:
    """Make or change a record, in the open change ``db``: ``add`` makes one that is not
    there or is a tombstone, ``change`` one that is, ``set`` either, and ``adopt`` (a file's
    apply with ``--adopt``) takes an interactive record into the file. Only ``sealed``, the
    setting of a credential with its envelope (``credentials.set_sealed``), writes a
    credential that is not ``external``."""
    with tolerant():  # a change writes a sound body over one that no longer parses
        found = _current(db, actor, kind, name, expected, owned=not adopt)
    live = found is not None and found.status != "removed"
    if not adopt and operation != "set" and (operation == "change") != live:
        raise ControlError(
            NOT_FOUND if operation == "change" else CONFLICT,
            f"there is {'no' if operation == 'change' else 'already a'} {kind} {name}",
        )
    if not isinstance(body, BODIES[kind]):
        raise ControlError(INVALID_REQUEST, f"not a {kind}'s body")
    if isinstance(body, Server):
        _adoption(db, actor, name, body, found if live else None)
    if len(_json(body).encode()) > MAX_BODY:
        raise ControlError(INVALID_REQUEST, f"a {kind} is at most {MAX_BODY} bytes as JSON")
    if not live and kind in _COUNTED:
        (count,) = db.execute(
            "SELECT count(*) FROM managed_records WHERE kind=? AND status!='removed'", (kind,)
        ).fetchone()
        if count >= _COUNTED[kind]:
            raise ControlError(
                CONFLICT, f"a deployment has at most {_COUNTED[kind]} of kind {kind}"
            )
    _check(db, kind, name, body, sealed=sealed)
    if isinstance(body, Credential) and body.state == "external":
        # The operator's provider now: an envelope pending is no one's to open.
        clear_envelopes(db, name)
    if found is None:
        found = Record(
            kind=kind, name=name, revision=0, owner=actor.owner, status="removed",
            body=body, changed="", state="removed",
        )  # fmt: skip
    detached = None if adopt else found.detached_from
    keep = found.status if live else "active"
    stored = _store(db, actor, operation, found, actor.owner, keep, body, detached, note)
    if (
        isinstance(body, Server)
        and live
        and found.state != UNREADABLE  # a record mended: what it named is not known
        and isinstance(found.body, Server)
    ):
        before = found.body.provider or f"ss-mcp-{name}"
        if (body.provider or f"ss-mcp-{name}") != before:
            _moved(db, actor, name, before)
    if isinstance(body, Server):
        _connection(db, actor, name)
    return stored


def _connection(db: sqlite3.Connection, actor: Actor, server: str) -> None:
    """An ``oauth`` connection that its server's change, or removal, leaves stale is
    retired in the same change (``connections.retired``, MC-45, MC-53)."""
    from . import connections  # which imports this module

    connections.retired(db, actor, server)


def _moved(db: sqlite3.Connection, actor: Actor, name: str, before: str) -> None:
    """Server ``name`` moved from the provider ``before`` to another: the operator's value
    its credential stands for (``external``, or ``inherited`` by a setting pending) is in
    ``before``, which it names from now on, so that the server waits for a credential in
    its new provider rather than being served from one that may hold none (MC-15, MC-50).
    A value the registrar applied names its provider already."""
    with tolerant():
        held = row(db, "credential", name)
    if held is None or held.status != "active" or not isinstance(held.body, Credential):
        return
    body = held.body
    if (body.state == "external" or body.inherited) and body.provider is None:
        moved = Credential.model_validate({**body.model_dump(), "provider": before})
        kept_as(db, actor, "change", held, moved, {"server_moved_from": before})


def _adoption(
    db: sqlite3.Connection,
    actor: Actor,
    name: str,
    body: Server,
    found: Record | None,
) -> None:
    """Who may name a server's adopted provider (MC-50): the operator's provider, which
    the registrar would write a value into. The app names none, changes none and drops
    none: a server the app adds gets ``ss-mcp-<name>``. And a record the app and the CLI
    own (``interactive``) may not newly name a provider a record of another owner, a
    file's, adopts, so that no interactive record writes a file's provider."""
    before = getattr(found.body, "provider", None) if found is not None else None
    if body.provider == before:
        return
    if actor.way == "app":
        raise ControlError(
            POLICY_DENIED,
            "a server's adopted provider is the operator's (MC-50): the CLI or a file names, "
            "changes or drops it; a server the app adds gets ss-mcp-<name>",
        )
    if body.provider is None or actor.owner != INTERACTIVE:
        return  # dropped, or a file's record: the record ``put`` makes is its owner's
    for other, held_by in db.execute(
        "SELECT name, owner FROM managed_records WHERE kind='server' AND status!='removed' "
        "AND name!=? AND json_extract(body, '$.provider')=?",
        (name, body.provider),
    ).fetchall():
        if held_by != INTERACTIVE:
            raise ControlError(
                CONFLICT,
                f"the provider {body.provider} is adopted by server {other}, owned by "
                f"{held_by}: an interactive server may not name it",
            )


def status(
    db: sqlite3.Connection,
    actor: Actor,
    server: str,
    wanted: Status,
    *,
    expected: int,
    note: Mapping[str, object] | None = None,
) -> Record:
    """Disable a server, which every assignment then takes as unassigned, or restore it,
    which assigns it again (MC-45); one whose stored record no longer parses too, so that
    the operator can repair it."""
    with tolerant():
        found = _current(db, actor, "server", server, expected, repair=True)
        if found is None or found.status == "removed":
            raise ControlError(NOT_FOUND, f"there is no server {server}")
        if found.status == wanted:
            raise ControlError(CONFLICT, f"server {server} is {wanted} already")
        operation = "disable" if wanted == "disabled" else "restore"
        return _store(
            db, actor, operation, found, found.owner, wanted, found.body, found.detached_from, note
        )


def remove(
    db: sqlite3.Connection,
    actor: Actor,
    kind: Kind,
    name: str,
    *,
    expected: int,
    note: Mapping[str, object] | None = None,
) -> Record:
    """Remove a record, as a tombstone, with the assignments and the credential that
    depend on it (MC-45), any that no longer parses too, so that the operator can repair
    it. A source a project pins is refused, naming the projects."""
    with tolerant():
        return _removed(db, actor, kind, name, expected=expected, note=note)


def _removed(
    db: sqlite3.Connection,
    actor: Actor,
    kind: Kind,
    name: str,
    *,
    expected: int,
    note: Mapping[str, object] | None = None,
) -> Record:
    found = _current(db, actor, kind, name, expected, repair=True)
    if found is None or found.status == "removed":
        raise ControlError(NOT_FOUND, f"there is no {kind} {name}")
    if kind == "credential":
        # Its envelope pending, if any, is no one's to open now (MC-45).
        clear_envelopes(db, name)
    if kind == "source":
        pinned = [
            p
            for (p,) in db.execute("SELECT project FROM project_skill_pins WHERE source=?", (name,))
        ]
        if pinned:
            raise ControlError(CONFLICT, f"source {name} is pinned in {', '.join(sorted(pinned))}")
        # Its fetches stop (MC-45): one still open ends failed, with its event (MC-43), and
        # its owner drops it.
        gone = {"reason": "its source was removed"}
        for (fetch,) in db.execute(
            "SELECT fetch_id FROM managed_fetches WHERE source=? "
            "AND state IN ('asked','running','awaiting_source_host')",
            (name,),
        ).fetchall():
            db.execute(
                "UPDATE managed_fetches SET state='failed',changed=?,detail=? WHERE fetch_id=?",
                (now(), json.dumps(gone), fetch),
            )
            ended: dict[str, object] = {"fetch": fetch, "state": "failed", "commit": None, **gone}
            event(db, actor, "fetched", "source", name, found.revision, found.revision, ended)
    pattern = {"server": f"*/{name}", "project": f"{name}/*"}.get(kind)
    if pattern is not None:
        for depending in [
            _record(db, listed)
            for listed in db.execute(
                f"{_ROW} WHERE status!='removed' AND ((kind='assignment' AND name GLOB ?) "
                "OR (kind='credential' AND ?='server' AND name=?))",
                (pattern, kind, name),
            ).fetchall()
        ]:
            with_it = {"with": f"{kind}/{name}"}
            _removed(
                db, actor, depending.kind, depending.name, expected=depending.revision, note=with_it
            )
    gone = _store(
        db, actor, "remove", found, found.owner, "removed", found.body, found.detached_from, note
    )
    if kind == "server":
        _connection(db, actor, name)
    return gone


def kept_as(
    db: sqlite3.Connection,
    actor: Actor,
    operation: str,
    found: Record,
    body: Body,
    note: Mapping[str, object] | None = None,
) -> Record:
    """A change of ``found``'s body alone, its owner, status and detachment kept: the
    registrar's outcome of a credential (``credentials.report``), whoever owns it."""
    return _store(
        db, actor, operation, found, found.owner, found.status, body, found.detached_from, note
    )


def clear_envelopes(db: sqlite3.Connection, server: str) -> None:
    """Clear ``server``'s envelope pending, if any: its row, and so its write ID, is kept.
    SQLite overwrites what it clears with zeros (``secure_delete``), so that its ciphertext
    stays in no free page of the file; once the change commits, the write-ahead log, which
    still holds the pages that held it, is checkpointed and truncated (``truncated``)."""
    securely(
        db,
        server,
        "UPDATE managed_envelopes SET envelope=NULL WHERE server=? AND envelope IS NOT NULL",
        (server,),
    )


def securely(
    db: sqlite3.Connection, server: str, statement: str, parameters: tuple[object, ...]
) -> int:
    """Run ``statement``, which clears or replaces something sealed of ``server``'s, with
    SQLite's ``secure_delete`` on, so that what it held is overwritten in the file; and, if
    it changed a row, owe the truncation of the write-ahead log that still holds it, made
    once the change commits (``truncated``) or at control's next poll (``settle``). The rows
    it changed."""
    (was,) = db.execute("PRAGMA secure_delete").fetchone()
    db.execute("PRAGMA secure_delete=ON")
    try:
        done = db.execute(statement, parameters)
    finally:
        db.execute(f"PRAGMA secure_delete={_SECURE_DELETE.get(int(was), 'OFF')}")
    if done.rowcount:
        db.execute(
            "INSERT INTO managed_wal_debt VALUES(1, 1, 0) "
            "ON CONFLICT(id) DO UPDATE SET cleared=cleared+1"
        )
        if (cleared := _CLEARED.get()) is not None:
            cleared.append(server)
    return done.rowcount


def row(db: sqlite3.Connection, kind: str, name: str) -> Record | None:
    found = db.execute(f"{_ROW} WHERE kind=? AND name=?", (kind, name)).fetchone()
    return None if found is None else _record(db, found)


def event(
    db: sqlite3.Connection,
    actor: Actor,
    operation: str,
    kind: Kind | None,
    name: str,
    before: int,
    after: int,
    detail: dict[str, object],
    outcome: str = "done",
) -> None:
    """Keep one event, which no route or command updates or deletes (MC-43), and log it
    once its change commits. A refused change's kind and name are as they were given, so
    they are bounded here and logged quoted."""
    kind = kind if kind in KINDS else None
    named = name[:200] or "-"
    db.execute(
        "INSERT INTO managed_events(at,actor,way,operation,kind,name,before,after,outcome,detail) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (now(), actor.model_dump_json(), actor.way, operation, kind, named, before, after,
         outcome, json.dumps(detail, sort_keys=True)),
    )  # fmt: skip
    line = (outcome, operation, kind or "-", named, before, after, actor.shown, actor.way)
    if (lines := _HELD.get()) is not None:
        lines.append(line)
    else:
        emit([line])


@contextmanager
def tolerant(on: bool = True) -> Generator[None]:
    """Reads within take a stored record that no longer parses, in the state
    ``unreadable``, rather than refusing: what the CLI shows, control holds back, and the
    operator removes or disables."""
    token = _TOLERANT.set(on)
    try:
        yield
    finally:
        _TOLERANT.reset(token)


@contextmanager
def held() -> Generator[list[tuple[object, ...]]]:
    """Hold back the log lines of the events written within, for ``emit`` to log once their
    change has committed: a change rolled back, such as a dry run, logs none."""
    lines: list[tuple[object, ...]] = []
    token = _HELD.set(lines)
    cleared = _CLEARED.set([])
    try:
        yield lines
    finally:
        _CLEARED.reset(cleared)
        _HELD.reset(token)


def truncated(control: ControlStore) -> None:
    """After a change ``held`` that cleared an envelope has committed: the store's
    write-ahead log checkpointed and truncated, so that the pages that held the envelope
    are left in neither file (``settle``)."""
    if _CLEARED.get():
        settle(control)


def settle(control: ControlStore) -> None:
    """The store's write-ahead log checkpointed and truncated if a change cleared an
    envelope since it last was, whichever process made it (``managed_wal_debt``): one a
    reader kept from finishing then, in the CLI's or the workspace's process, is made at
    control's next poll for the registrar (``credentials.pending``)."""
    with control.read() as tx:
        found = tx.sql.execute(
            "SELECT cleared, truncated FROM managed_wal_debt WHERE id=1"
        ).fetchone()
    if found is None or found[0] <= found[1] or not control.truncate_log():
        return
    with control.write() as tx:
        tx.sql.execute(
            "UPDATE managed_wal_debt SET truncated=max(truncated, ?) WHERE id=1", (found[0],)
        )


def emit(lines: list[tuple[object, ...]]) -> None:
    for line in lines:
        _log.info("managed change: %s %s %s %r %d->%d by %s (%s)", *line)


def refused(error: sqlite3.Error) -> str:
    """What a refusal by the store's own checks says: the check, never a value."""
    return f"the control store refused it: {error}"


def _current(
    db: sqlite3.Connection,
    actor: Actor,
    kind: str,
    name: str,
    expected: int,
    *,
    owned: bool = True,
    repair: bool = False,
) -> Record | None:
    """The record a change of ``actor`` starts from, once the checks every change makes
    pass: who may change records at all (MC-42), the name, the revision read (MC-3), and
    that a live record is the actor's own way's to change (MC-8). A ``repair`` (a removal
    or a status change) also takes a stored record whose name its kind no longer takes, or
    whose body no longer parses."""
    authorized(actor)
    live = db.execute(
        "SELECT 1 FROM managed_records WHERE kind=? AND name=? AND status!='removed'",
        (kind, name),
    ).fetchone()
    if (
        kind not in NAMES
        or (re.fullmatch(NAMES[kind], name) is None and not (repair and live))
        or (kind, name) == ("source", "builtin")
    ):
        raise ControlError(INVALID_REQUEST, f"{name!r} cannot name a {kind}")
    with tolerant(repair or _TOLERANT.get()):
        found = row(db, kind, name)
    revision = 0 if found is None else found.revision
    if revision != expected:
        # The revision it is at: a page tells a record changed since it was read so.
        raise ControlError(
            CONFLICT,
            f"{kind} {name} is at revision {revision}, not {expected}: read it again",
            {"revision": revision},
        )
    if owned and found is not None and found.status != "removed" and found.owner != actor.owner:
        label = found.owner.removeprefix("file:")
        raise ControlError(
            CONFLICT,
            f"{kind} {name} is owned by the file {label}: change it there, or detach it first"
            if found.owner != INTERACTIVE
            else f"{kind} {name} is not the file's: apply with --adopt {name} to take it",
            {"owner": found.owner},
        )
    return found


def authorized(actor: Actor) -> None:
    if actor.way == "migration":
        # Only the control store's migration writes as itself, in SQL: a record an
        # operation made this way would stay the file's to take without --adopt (MC-50).
        raise ControlError(POLICY_DENIED, "no operation is the control store's migration")
    if actor.way == "owner":
        # Only control's observations of the owners' registrations are the owners' way
        # (``approvals``): they change no record, and no change may pass for one.
        raise ControlError(POLICY_DENIED, "no operation is an observation of an owner's")
    if actor.way == "app" and not actor.admin:
        raise ControlError(
            POLICY_DENIED, "changing the managed records is for the workspace's admins"
        )


def _check(db: sqlite3.Connection, kind: str, name: str, body: Body, *, sealed: bool) -> None:
    """What a record's body must agree with in the other records; an ``oauth`` server's,
    that a connection can be made for it (``connections.oauth_record``), so that no record
    stops the jobs of every other (MC-53)."""
    if isinstance(body, Server) and body.auth == "oauth" and body.url is not None:
        from . import connections  # which imports this module

        if (why := connections.oauth_record(body)) is not None:
            raise ControlError(INVALID_REQUEST, f"server {name}: {why}")
    if isinstance(body, Credential):
        server = row(db, "server", name)
        if server is None or server.status == "removed" or not isinstance(server.body, Server):
            raise ControlError(NOT_FOUND, f"there is no server {name}")
        if body.keys != server.body.keys():
            raise ControlError(
                INVALID_REQUEST, f"server {name}'s credential holds {server.body.keys()}"
            )
        if body.state != "external" and not sealed:
            raise ControlError(
                INVALID_REQUEST,
                "a credential is set with its sealed envelope (credential set), or is external",
            )
        if body.state == "external" and server.body.provider is None:
            # Its own provider, ss-mcp-<name>, is the registrar's alone to make (MC-50).
            raise ControlError(
                INVALID_REQUEST,
                f"server {name} adopts no provider: an external credential is in the "
                "operator's provider the server adopts (provider); its own, ss-mcp-<name>, "
                "takes a sealed one (credential set)",
            )
    if isinstance(body, Assignment):
        project, server = name.split("/")
        for wanted, named in (("project", project), ("server", server)):
            found = row(db, wanted, named)
            if found is None or found.status == "removed":
                raise ControlError(NOT_FOUND, f"there is no {wanted} {named}")


def _store(
    db: sqlite3.Connection,
    actor: Actor,
    operation: str,
    found: Record,
    owner: str,
    wanted: Status,
    body: Body,
    detached: str | None,
    note: Mapping[str, object] | None = None,
) -> Record:
    old = found.body.model_dump(mode="json", warnings=False) if found.revision else {}
    new = json.loads(_json(body))
    changes = {
        key: [old.get(key), new.get(key)]
        for key in new.keys() | old.keys()
        if old.get(key) != new.get(key)
    }
    revision = found.revision + 1
    db.execute(
        "INSERT INTO managed_records VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(kind,name) DO UPDATE SET "
        "revision=excluded.revision,owner=excluded.owner,status=excluded.status,body=excluded.body,"
        "detached_from=excluded.detached_from,changed=excluded.changed",
        (found.kind, found.name, revision, owner, wanted, _json(body), detached, now()),
    )  # fmt: skip
    detail: dict[str, object] = {"changes": changes, **(note or {})}
    if owner != found.owner and found.revision:
        detail["owner"] = [found.owner, owner]
    if wanted != found.status and found.revision:
        detail["status"] = [found.status, wanted]
    event(db, actor, operation, found.kind, found.name, found.revision, revision, detail)
    stored = row(db, found.kind, found.name)
    assert stored is not None  # noqa: S101 - written just now
    return stored


def _record(db: sqlite3.Connection, found: tuple[object, ...]) -> Record:
    kind, name, revision, owner, wanted, body, detached, changed = found
    fields: dict[str, object] = {
        "kind": kind,
        "name": name,
        "revision": revision,
        "owner": owner,
        "status": wanted,
        "detached_from": detached,
        "changed": changed,
    }
    try:
        if re.fullmatch(NAMES[str(kind)], str(name)) is None:
            raise ValueError(f"{kind} {name} is not a name its kind takes")
        parsed = BODIES[str(kind)].model_validate_json(str(body))
        made = state(db, str(kind), str(name), str(wanted), parsed)
        return Record.model_validate({**fields, "body": parsed, "state": made})
    except (KeyError, ValueError):  # a ValidationError is one
        if not _TOLERANT.get():
            raise ControlError(INTERNAL, f"invalid stored {kind} {name}") from None
    # As it is stored, unchecked: only shown, held back, removed or disabled.
    model = BODIES.get(str(kind), Server)
    try:
        raw = cast(dict[str, object], json.loads(str(body)))
    except ValueError:
        raw = {}
    kept: dict[str, Any] = {k: v for k, v in raw.items() if k in model.model_fields}
    return Record.model_construct(
        kind=kind, name=name, revision=revision, owner=owner, status=wanted,
        detached_from=detached, changed=changed, body=model.model_construct(**kept),
        state=UNREADABLE,
    )  # fmt: skip


def state(db: sqlite3.Connection, kind: str, name: str, status: str, body: Body) -> str:
    """A record's state as far as the records tell it (MC-15): a server or an assignment
    ``awaiting_credential`` (a ``headers`` or ``bearer`` server whose credential is not
    applied or the operator's), an ``oauth`` server's connection while it is live
    (``connected``, ``scope_needed``, ``reconnect_needed``) and ``awaiting_connection``
    otherwise, ``disabled`` or ``removed``; a credential its own state; anything else
    ``unknown``: the owners' reasons (``awaiting_policy``, ``served``…) are control's
    status's, per project (lane M2)."""
    if status != "active":
        return status
    if isinstance(body, Credential):
        return body.state
    if kind == "assignment":
        with tolerant():  # an assignment reads, whatever its server's record does
            server = row(db, "server", name.split("/")[1])
        if server is None:
            return "removed"
        return "invalid_record" if server.state == UNREADABLE else server.state
    if isinstance(body, Server):
        if body.auth == "oauth":
            # Its connection's (``connections``): served while it is live (MC-51, MC-58).
            (seen,) = db.execute(
                "SELECT (SELECT json_extract(body, '$.state') FROM managed_connections "
                "WHERE server=?)",
                (name,),
            ).fetchone()
            return str(seen) if seen in LIVE else "awaiting_connection"
        if body.auth in ("headers", "bearer"):
            found = db.execute(
                "SELECT body FROM managed_records WHERE kind='credential' AND name=? "
                "AND status='active'",
                (name,),
            ).fetchone()
            try:
                held = None if found is None else Credential.model_validate_json(found[0])
            except ValidationError:
                held = None  # one that no longer parses applies nothing
            provider = body.provider or f"ss-mcp-{name}"
            if held is None or held.keys != body.keys() or not held.holds_value(provider):
                return "awaiting_credential"
    return "unknown"


def _json(body: Body) -> str:
    return json.dumps(body.model_dump(mode="json", warnings=False), sort_keys=True)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
