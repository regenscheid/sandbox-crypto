# SPDX-License-Identifier: MIT
"""The transfer reservations the control store holds, and their release by an operator
(``sandbox-science-artifacts transfers``; docs/ARTIFACTS.md, "Held reservations").

A reservation of a publication's transfer (``artifact_transfers``) or of an upload's
(``user_upload_transfers``) takes one of a project's two slots while it is ``active``.
The code releases it after its own failures, or marks it ``orphaned``; a crash, or a
store that failed at that moment, leaves it active. ``held`` lists them with their
owner, age and the publications still pinned to a reservation's bytes. ``release``
releases one in one write, and refuses while its project may still be using it: a run
of the project holds a live lease, or an active reservation this version made is held
less than ``HELD_SECONDS``, or, for an upload, a request owns its upload ID. It
completes the publication the reservation was made for when it still can (that
operation is still a pinned transfer of the reservation's bytes, and the installed blob
verifies); otherwise it deletes only the reservation, never content, and marks the
publications pinned to its bytes failed, so that a retry starts fresh. Each release is
kept in ``transfer_releases`` with its reason.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from sandbox_science.contracts import SYSTEM_CLOCK, ArtifactRef, Clock
from sandbox_science.contracts.artifact_inventory import (
    ArtifactPublicationSource,
    ArtifactReceipt,
)
from sandbox_science.contracts.slots import HELD_SECONDS, SlotKind

from .artifact_blobs import Blob
from .artifact_references import referenced
from .artifacts import RELEASED, ArtifactInventory, live_holder, stale_transfer
from .documents.errors import CONFLICT, INVALID_REQUEST, NOT_FOUND, DocumentError
from .runstate import LEASE_SECONDS
from .upload_streams import acquire

MAX_REASON: Final = 400
"""Bytes of an operator's reason, which a released publication's receipt quotes."""
MAX_LISTED: Final = 100
"""Reservations one listing shows of each kind: more than there are slots."""

Action = Literal["complete", "release"]


@dataclass(frozen=True)
class HeldTransfer:
    """One reservation as an operator reads it: whose, since when, and what it touches.
    ``holder`` is the run that held a publication's session lease when it was made, and
    ``live`` whether that run still holds it (``None`` for an upload, whose request holds
    its upload ID's lock instead); ``operations`` are the publications still pinned to
    its bytes (state ``transfer``), each with its latest hold observation and whether a
    run of its session holds a live lease (``live``), whose publication a release leaves
    alone; ``referenced`` whether a committed revision or upload references its blob,
    which then charges its bytes."""

    kind: SlotKind
    identity: str
    project: str
    bytes: int
    sha256: str | None
    owner: dict[str, str]
    created_at: str
    state: str
    age_seconds: int | None
    referenced: bool
    operations: tuple[dict[str, str | bool | None], ...] = ()
    holder: str = ""
    live: bool | None = None

    def shown(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "identity": self.identity,
            "project": self.project,
            "bytes": self.bytes,
            "sha256": self.sha256,
            "owner": self.owner,
            "holder": self.holder or None,
            "live": self.live,
            "created_at": self.created_at or None,
            "age_seconds": self.age_seconds,
            "state": self.state,
            "referenced": self.referenced,
            "operations": list(self.operations),
        }


@dataclass(frozen=True)
class Release:
    """What ``release`` did (``applied``), or would do: complete the publication
    (``completed`` names its operation), or release the reservation and mark the
    operations in ``failed`` failed; or why it refuses (``refused``)."""

    transfer: HeldTransfer
    action: Action
    applied: bool
    refused: str | None = None
    failed: tuple[str, ...] = ()
    completed: str | None = None

    def shown(self) -> dict[str, object]:
        found: dict[str, object] = {"action": self.action, "applied": self.applied}
        if self.refused is not None:
            found["refused"] = self.refused
        if self.completed is not None:
            found["completed"] = self.completed
        if self.failed:
            found["failed"] = list(self.failed)
        return {**found, "transfer": self.transfer.shown()}


def held(inventory: ArtifactInventory, *, clock: Clock = SYSTEM_CLOCK) -> list[HeldTransfer]:
    """The transfer reservations of both kinds, the oldest first: at most ``MAX_LISTED``
    of each kind."""
    with inventory.documents.control.read() as tx:
        return _held(tx.sql, clock.now())


def _held(db: sqlite3.Connection, now: datetime, identity: str | None = None) -> list[HeldTransfer]:
    found: list[HeldTransfer] = []
    for key, project, size, sha256, actor, operation, holder, created, state in db.execute(
        "SELECT identity,project,bytes,sha256,actor,operation,holder,created_at,state "
        "FROM artifact_transfers WHERE ? IS NULL OR identity=? "
        "ORDER BY created_at,identity LIMIT ?",
        (identity, identity, MAX_LISTED),
    ).fetchall():
        found.append(
            HeldTransfer(
                "artifact_transfer",
                key,
                project,
                size,
                sha256,
                {"actor": actor, "operation": operation},
                created,
                state,
                _age(created, now),
                referenced(db, Blob(sha256, size)),
                _pinned(db, project, sha256, size, now),
                holder,
                live_holder(db, project, actor, holder, now),
            )
        )
    for key, project, session, upload, size, sha256, created, state in db.execute(
        "SELECT identity,project,session,upload_id,bytes,sha256,created_at,state "
        "FROM user_upload_transfers WHERE ? IS NULL OR identity=? "
        "ORDER BY created_at,identity LIMIT ?",
        (identity, identity, MAX_LISTED),
    ).fetchall():
        found.append(
            HeldTransfer(
                "upload_transfer",
                key,
                project,
                size,
                sha256,
                {"session": session, "upload_id": upload},
                created,
                state,
                _age(created, now),
                sha256 is not None and referenced(db, Blob(sha256, size)),
            )
        )
    return sorted(found, key=lambda transfer: (transfer.created_at, transfer.identity))


def _one(db: sqlite3.Connection, now: datetime, identity: str) -> HeldTransfer:
    found = _held(db, now, identity)
    if not found:
        raise DocumentError(NOT_FOUND, f"no transfer reservation {identity}")
    return found[0]


def _age(created: str, now: datetime) -> int | None:
    """Whole seconds since ``created``; ``None`` for a reservation that kept no time."""
    try:
        return max(0, int((now - datetime.fromisoformat(created)).total_seconds()))
    except ValueError:
        return None


def _pinned(
    db: sqlite3.Connection, project: str, sha256: str, size: int, now: datetime
) -> tuple[dict[str, str | bool | None], ...]:
    """The project's publications still pinned to these bytes, each with its latest
    hold observation and whether a run of its session holds a live lease (``live``):
    a release marks failed those whose session has none, and its own."""
    rows = db.execute(
        "SELECT o.actor,o.operation,json_extract(o.receipt,'$.message'),EXISTS(SELECT 1 "
        "FROM run_leases l WHERE l.project_id=o.project AND l.session_id=o.actor "
        "AND l.renewed_at>?) FROM artifact_operations o WHERE o.project=? "
        "AND o.state='transfer' AND json_extract(o.worker,'$.sha256')=? "
        "AND json_extract(o.worker,'$.size')=? ORDER BY o.rowid",
        (now.timestamp() - LEASE_SECONDS, project, sha256, size),
    ).fetchall()
    return tuple(
        {"actor": a, "operation": o, "held": message, "live": bool(live)}
        for a, o, message, live in rows
    )


def release(
    inventory: ArtifactInventory,
    identity: str,
    *,
    reason: str,
    apply: bool = False,
    clock: Clock = SYSTEM_CLOCK,
) -> Release:
    """Release the reservation ``identity`` in one write; without ``apply``, only say
    what that would do. ``not_found`` for no such reservation; ``reason`` is kept with
    the release, and a publication it marks failed quotes it."""
    reason = " ".join(reason.split())
    if not 1 <= len(reason.encode()) <= MAX_REASON:
        raise DocumentError(
            INVALID_REQUEST, f"a release gives its reason in 1 to {MAX_REASON} bytes"
        )
    with inventory.documents.control.read() as tx:
        transfer = _one(tx.sql, clock.now(), identity)
    if transfer.kind == "upload_transfer":
        return _release_upload(inventory, transfer, reason, apply, clock)
    # The bytes are read whole before the write, never inside it, as ``finish`` does.
    verified = _verified(inventory, transfer)
    if not apply:
        with inventory.documents.control.read() as tx:
            return _decided(tx.sql, transfer, verified, clock)
    if verified and transfer.sha256 is not None:
        verified = _archived(inventory, Blob(transfer.sha256, transfer.bytes))
    with inventory.documents.control.write() as tx:
        db = tx.sql
        current = _one(db, clock.now(), identity)
        if (current.state, current.created_at) != (transfer.state, transfer.created_at):
            raise DocumentError(CONFLICT, f"transfer reservation {identity} changed meanwhile")
        decided = _decided(db, current, verified, clock)
        if decided.refused is not None:
            return decided
        completed = _complete(inventory, db, current) if decided.action == "complete" else None
        if completed is not None:
            operations = [{"actor": current.owner["actor"], "operation": completed}]
        else:
            operations = _release_artifact(db, current, reason)
        outcome: Literal["completed", "released"] = "completed" if completed else "released"
        _record(db, current, outcome, operations, reason, clock)
        action: Action = "complete" if completed is not None else "release"
        failed = () if completed is not None else tuple(o["operation"] for o in operations)
        return Release(current, action, True, None, failed, completed)


def _verified(inventory: ArtifactInventory, transfer: HeldTransfer) -> bool:
    """Whether the reservation's blob is installed and its bytes verify."""
    if transfer.sha256 is None:
        return False
    try:
        with inventory.blobs.open(Blob(transfer.sha256, transfer.bytes)):
            return True
    except (DocumentError, ValueError):
        return False


def _archived(inventory: ArtifactInventory, blob: Blob) -> bool:
    """Whether, with S3 backing, the blob's remote copy is uploaded and reads back whole,
    as it must be before a publication commits and its acknowledgement lets the worker
    free its replica (durable-artifact-blobs); always so without backing."""
    try:
        if inventory.blobs.backing is None:
            return True
        inventory.blobs.archive(blob)
    except DocumentError:
        return False
    return True


def _decided(
    db: sqlite3.Connection, transfer: HeldTransfer, verified: bool, clock: Clock
) -> Release:
    """What a release of ``transfer`` does now: complete its publication when that is
    still a pinned transfer of its verified bytes, else release it; or why it refuses."""
    owner = transfer.owner
    completes = (
        verified
        and bool(owner["actor"] and owner["operation"])  # its owner was recorded
        and any(
            (pinned["actor"], pinned["operation"]) == (owner["actor"], owner["operation"])
            for pinned in transfer.operations
        )
    )
    return Release(
        transfer, "complete" if completes else "release", False, _in_use(db, transfer, clock)
    )


def _in_use(db: sqlite3.Connection, transfer: HeldTransfer, clock: Clock) -> str | None:
    """Why the reservation's publication may still be in progress: an active one's while
    the run that held its session's lease still holds it, however long its transfer
    takes, or, made with no run holding the lease, while it is held less than
    ``HELD_SECONDS``. An orphaned one's owner gave it up, and one made before its owner
    was recorded waits for no run. ``None`` when it is not in use."""
    owner = transfer.owner
    if transfer.state != "active" or stale_transfer(
        db,
        transfer.project,
        owner["actor"],
        transfer.holder,
        owner["operation"],
        transfer.created_at,
        clock.now(),
    ):
        return None
    if transfer.holder:
        return (
            f"its run {transfer.holder} in session {owner['actor']} is live: release once "
            "it has ended"
        )
    return (
        f"it has been held for {transfer.age_seconds} s, under {HELD_SECONDS}, with no run "
        "recorded: its publication may still be in progress"
    )


def _complete(
    inventory: ArtifactInventory, db: sqlite3.Connection, transfer: HeldTransfer
) -> str | None:
    """Commit the reservation's own publication with its verified blob, in the open
    write, and name its operation; ``None``, with nothing changed, when it cannot."""
    actor, operation = transfer.owner["actor"], transfer.owner["operation"]
    row = db.execute(
        "SELECT request,worker FROM artifact_operations WHERE project=? AND actor=? "
        "AND operation=? AND state='transfer'",
        (transfer.project, actor, operation),
    ).fetchone()
    if row is None or transfer.sha256 is None:
        return None
    db.execute("SAVEPOINT transfer_complete")
    try:
        request = json.loads(row[0])
        receipt = inventory.finish_in(
            db,
            ArtifactPublicationSource.model_validate(request["source"]),
            operation,
            request["path"],
            request["media_type"],
            ArtifactRef.model_validate_json(row[1]),
            b"",
            blob=Blob(transfer.sha256, transfer.bytes),
            transfer=transfer.identity,
        )
    except (DocumentError, ValueError, KeyError, TypeError, sqlite3.DatabaseError):
        # The quota, the operation or the store refuses it now: released instead.
        db.execute("ROLLBACK TO SAVEPOINT transfer_complete")
        db.execute("RELEASE SAVEPOINT transfer_complete")
        return None
    db.execute("RELEASE SAVEPOINT transfer_complete")
    return operation if receipt.state == "recorded" else None


def _release_artifact(
    db: sqlite3.Connection, transfer: HeldTransfer, reason: str
) -> list[dict[str, str]]:
    """Delete only the reservation, and mark failed its own publication and the others
    pinned to its bytes whose session no run holds a live lease of: each by its session
    and operation. A live run's publication of the same bytes, waiting for a slot or in
    progress, as the recorder's keeping of a file's bytes is, goes on."""
    db.execute("DELETE FROM artifact_transfers WHERE identity=?", (transfer.identity,))
    own = (transfer.owner.get("actor"), transfer.owner.get("operation"))
    failed: list[dict[str, str]] = []
    for pinned in transfer.operations:
        actor, operation = pinned["actor"], pinned["operation"]
        if not isinstance(actor, str) or not isinstance(operation, str):
            continue
        if pinned["live"] and (actor, operation) != own:
            continue
        receipt = ArtifactReceipt(
            state="failed", operation_id=operation, message=(RELEASED + reason)[:512]
        )
        db.execute(
            "UPDATE artifact_operations SET state='done',receipt=? "
            "WHERE project=? AND actor=? AND operation=? AND state='transfer'",
            (receipt.model_dump_json(), transfer.project, actor, operation),
        )
        failed.append({"actor": actor, "operation": operation})
    return failed


def _release_upload(
    inventory: ArtifactInventory,
    transfer: HeldTransfer,
    reason: str,
    apply: bool,
    clock: Clock,
) -> Release:
    """Release an upload's reservation while holding its upload ID's lock, which a
    request receiving the upload holds for as long as it lives; a retry of the upload
    is admitted again."""
    owner = transfer.owner
    if not apply:
        # A preview takes no lock: it may run on a store opened to read.
        return Release(transfer, "release", False)
    try:
        lease = acquire(
            inventory.blobs.root, transfer.project, owner["session"], owner["upload_id"]
        )
    except DocumentError as error:
        return Release(transfer, "release", False, f"an upload is in progress: {error.message}")
    try:
        with inventory.documents.control.write() as tx:
            gone = tx.sql.execute(
                "DELETE FROM user_upload_transfers WHERE identity=? AND state=? AND created_at=?",
                (transfer.identity, transfer.state, transfer.created_at),
            ).rowcount
            if gone != 1:
                raise DocumentError(
                    CONFLICT, f"transfer reservation {transfer.identity} changed meanwhile"
                )
            _record(tx.sql, transfer, "released", [], reason, clock)
        return Release(transfer, "release", True)
    finally:
        lease.close()


def _record(
    db: sqlite3.Connection,
    transfer: HeldTransfer,
    outcome: Literal["completed", "released"],
    operations: list[dict[str, str]],
    reason: str,
    clock: Clock,
) -> None:
    db.execute(
        "INSERT INTO transfer_releases VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            clock.now().isoformat(),
            transfer.kind,
            transfer.identity,
            transfer.project,
            transfer.bytes,
            transfer.sha256,
            json.dumps(transfer.owner, sort_keys=True),
            transfer.created_at,
            transfer.state,
            outcome,
            json.dumps(operations),
            reason,
        ),
    )
