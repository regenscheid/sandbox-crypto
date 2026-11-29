# SPDX-License-Identifier: MIT
"""Bounded immutable artifact inventory in the canonical control transaction.

Revisions come from explicit publication and from the files executions report
(research artifacts, RA-27 to RA-39): with their bytes, with only their hash and size
when the bytes are too large, the budget is full or no transfer is admitted, or as
tombstones. Source paths and worker last-writer hints never prove a producing execution
or observed input. Rich bytes are stored and hashed, never parsed. Unresolved
publication intents are retained rather than replayed.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import BinaryIO, Final, Literal

from pydantic import Field, TypeAdapter

from sandbox_science.contracts import SYSTEM_CLOCK, ArtifactRef, Clock, Identifier, new_id
from sandbox_science.contracts.artifact_inventory import (
    MAX_ARTIFACT_BYTES,
    NOT_KEPT,
    ArtifactEvent,
    ArtifactEventPage,
    ArtifactLink,
    ArtifactPage,
    ArtifactPublicationSource,
    ArtifactReceipt,
    ArtifactRevision,
    ArtifactRevisionRef,
    ArtifactSnapshot,
    ContentNote,
    artifact_path,
)
from sandbox_science.contracts.model import MAX_COUNTER, Contract
from sandbox_science.contracts.slots import HELD_SECONDS, since

from .artifact_blobs import INLINE_BYTES, ArtifactBlobs, Blob
from .artifact_references import referenced
from .artifact_retention import enqueue
from .control.migrations import WAITING_REVISION, WAITING_SESSION
from .documents.errors import CONFLICT, INTERNAL, INVALID_REQUEST, NOT_FOUND, DocumentError
from .documents.store import DocumentStore
from .runstate import LEASE_SECONDS

_IDENTIFIER = TypeAdapter[str](Identifier)
KEEP_CLAIM_SECONDS: Final = 3600.0
"""How long a run's claim to keep a waiting file's bytes lives unless it gives it up:
longer than a publication's whole transfer may take, so that it outlives only a run that
stopped while keeping, after which another run of the session takes it over."""
_MAX_RECORD: Final = 16 * 1024
_MAX_REQUEST: Final = 8 * 1024
_EMPTY: Final = hashlib.sha256(b"").hexdigest()
_GiB: Final = 1024**3

RELEASED: Final = "released by an operator: "
"""How a publication's failed receipt starts when an operator released the transfer it
held, so that a retry of it starts fresh (``sandbox-science-artifacts transfers``)."""
_ADMISSION: Final = ((None, 4, 4 * _GiB), ("project", 2, 2 * _GiB))
"""Transfers at once and their staged bytes, overall and per project."""


_RESULT_KINDS: Final = "('agent_publication','declared_result')"


def _result(objects: str) -> str:
    """SQL for an artifact that is a result (RA-37), with one parameter, the project: one
    with a published or declared revision, or one a publication found unchanged, which
    pins the head and adds no revision (RA-9), so only its receipt says so. The scans are
    bounded by the revision and operation caps (BACKLOG: a stored flag if they are raised);
    the second runs once per query."""
    published = "json_extract(p.receipt,'$.revision.artifact_id')"
    return (
        "(EXISTS(SELECT 1 FROM artifact_revisions k "  # noqa: S608 - a fixed alias
        f"WHERE k.artifact={objects}.id "
        f"AND json_extract(k.record,'$.publication.kind') IN {_RESULT_KINDS}) "
        f"OR {objects}.id IN (SELECT {published} FROM artifact_operations p "
        f"WHERE p.project=? AND p.state='done' AND {published} IS NOT NULL "
        "AND json_extract(p.receipt,'$.reproduced') "
        f"AND json_extract(p.request,'$.source.kind') IN {_RESULT_KINDS}))"
    )


Room = Literal["content", "metadata", "admission", "full"]
"""What the budget leaves for a new revision: its bytes, only its hash and size, only its
hash and size because no transfer of its bytes would be admitted now, or nothing."""


class TransferRefusedError(DocumentError):
    """The store's transfer admission or retention quota refused new bytes. ``note`` is
    what a revision without them says (``admission`` or ``quota``); ``retry`` whether
    retrying can succeed without an operator: only while the slots are held by transfers
    still in progress. The message names the cause and says which."""

    def __init__(self, message: str, *, note: ContentNote, retry: bool) -> None:
        super().__init__(INVALID_REQUEST, message, {"note": note, "retry": retry})
        self.note: ContentNote = note
        self.retry = retry


@dataclass(frozen=True)
class Reserved:
    """A scope's transfer reservations: ``active`` ones take a slot and stage ``staged``
    bytes; ``charged`` are the bytes of all of them, orphaned ones included, which count
    against the retention quota until they are released."""

    active: int
    staged: int
    charged: int


class ArtifactLimits(Contract):
    """Logical retention quotas; full retention refuses new work rather than evicting.
    Sized for every file executions write (research artifacts, decision 9)."""

    artifact_bytes: int = Field(
        default=MAX_ARTIFACT_BYTES, strict=True, ge=1, le=MAX_ARTIFACT_BYTES
    )
    project_bytes: int = Field(default=16 * _GiB, strict=True, ge=1, le=64 * _GiB)
    total_bytes: int = Field(default=64 * _GiB, strict=True, ge=1, le=256 * _GiB)
    project_revisions: int = Field(default=50_000, strict=True, ge=1, le=10_000_000)
    total_revisions: int = Field(default=200_000, strict=True, ge=1, le=10_000_000)
    project_operations: int = Field(default=100_000, strict=True, ge=1, le=10_000_000)
    total_operations: int = Field(default=400_000, strict=True, ge=1, le=10_000_000)
    metadata_bytes: int = Field(default=_GiB, strict=True, ge=1024, le=16 * _GiB)
    project_metadata_bytes: int = Field(
        default=256 * 1024 * 1024, strict=True, ge=1024, le=16 * _GiB
    )
    """One project's share of the metadata, so it cannot stop every project's recording."""


@dataclass(frozen=True)
class RetentionPressure:
    """Logical retention usage, including pending transfers; never research VM disk usage."""

    resource: Literal[
        "retention_bytes", "retention_revisions", "retention_operations", "retention_metadata_bytes"
    ]
    scope: Literal["project", "global"]
    used: int
    total: int


@dataclass(frozen=True)
class ArtifactOperation:
    state: Literal["intent", "transfer", "done"]
    worker: ArtifactRef | None
    receipt: ArtifactReceipt | None
    fresh: bool = False


@dataclass(frozen=True)
class ExecutionReplay:
    receipt: ArtifactReceipt
    content_retained: bool = False
    deleted: bool = False
    resume_original_transfer: bool = False


def _json(value: Contract, limit: int = _MAX_RECORD) -> str:
    text = value.model_dump_json()
    if len(text.encode()) > limit:
        raise DocumentError(INVALID_REQUEST, "artifact metadata exceeds its limit")
    return text


class ArtifactInventory:
    """Project-scoped internal ingestion/read boundary sharing DocumentStore ownership."""

    def __init__(
        self,
        documents: DocumentStore,
        *,
        limits: ArtifactLimits | None = None,
        clock: Clock = SYSTEM_CLOCK,
    ) -> None:
        self.documents = documents
        self.limits = limits or ArtifactLimits()
        self.blobs = ArtifactBlobs(documents.control.path)
        self.clock = clock
        """When a transfer reservation is made, and how long the ones it meets are held."""

    def pressure(self, project: str) -> tuple[RetentionPressure, ...]:
        """Report the existing hard quota counters without reading artifact contents."""
        self._scope(project)
        limits = self.limits
        found: list[RetentionPressure] = []
        with self.documents.control.read() as tx:
            for scope, maximums in (
                (
                    project,
                    (
                        limits.project_revisions,
                        limits.project_bytes,
                        limits.project_operations,
                        limits.project_metadata_bytes,
                    ),
                ),
                (
                    None,
                    (
                        limits.total_revisions,
                        limits.total_bytes,
                        limits.total_operations,
                        limits.metadata_bytes,
                    ),
                ),
            ):
                revisions, size, operations, metadata = self._usage(tx.sql, scope)
                reserved = self._reserved(tx.sql, scope)
                used = (revisions + reserved.active, size + reserved.charged, operations, metadata)
                for resource, current, maximum in zip(
                    (
                        "retention_revisions",
                        "retention_bytes",
                        "retention_operations",
                        "retention_metadata_bytes",
                    ),
                    used,
                    maximums,
                    strict=True,
                ):
                    if current * 5 >= maximum * 4:
                        found.append(
                            RetentionPressure(
                                resource, "project" if scope else "global", current, maximum
                            )
                        )
        return tuple(found)

    def _reserved(
        self, db: sqlite3.Connection, project: str | None, own: tuple[str, Blob] | None = None
    ) -> Reserved:
        """The reservations of ``project`` (``None``: of all projects). ``own`` is a
        transfer's project and blob: its project's orphaned reservations of the same
        bytes are not charged against it, since its commit releases them."""
        mine, blob = own if own is not None else ("", Blob(_EMPTY, 0))
        row = db.execute(
            "SELECT coalesce(sum(state='active'),0),"
            "coalesce(sum(CASE WHEN state='active' THEN bytes ELSE 0 END),0),"
            "coalesce(sum(CASE WHEN state='orphaned' AND project=? AND sha256=? AND bytes=? "
            "THEN 0 ELSE bytes END),0) FROM artifact_transfers WHERE (? IS NULL OR project=?)",
            (mine, blob.sha256, blob.size, project, project),
        ).fetchone()
        return Reserved(row[0], row[1], row[2])

    def _fits_after(self, db: sqlite3.Connection, project: str, blob: Blob) -> bool:
        """Whether a transfer of ``blob`` would fit the retention quotas once the
        transfers in progress have finished, their bytes released: then retrying helps."""
        for scope, limit in ((None, self.limits.total_bytes), (project, self.limits.project_bytes)):
            reserved = self._reserved(db, scope, (project, blob))
            kept = self._usage(db, scope)[1]
            if kept + reserved.charged - self._in_progress(db, scope) + blob.size > limit:
                return False
        return True

    def _in_progress(self, db: sqlite3.Connection, project: str | None) -> int:
        """The bytes of the active reservations of ``project`` (``None``: of all
        projects) whose transfers may still finish (``stale_transfer``)."""
        now = self.clock.now()
        rows = db.execute(
            "SELECT project,actor,holder,operation,created_at,bytes FROM artifact_transfers "
            "WHERE state='active' AND (? IS NULL OR project=?)",
            (project, project),
        ).fetchall()
        return sum(
            size
            for held, actor, holder, operation, created, size in rows
            if not stale_transfer(db, held, actor, holder, operation, created, now)
        )

    def _admits(self, db: sqlite3.Connection, project: str, size: int) -> bool:
        """Whether a transfer of ``size`` bytes would get a slot now."""
        for scope, count_limit, stage_limit in _ADMISSION:
            reserved = self._reserved(db, project if scope else None)
            if reserved.active >= count_limit or reserved.staged + size > stage_limit:
                return False
        return True

    def reserve_transfer(
        self, project: str, size: int, sha256: str, *, actor: str, operation: str
    ) -> str:
        """Hold a transfer slot, and staging and retention headroom, for the operation
        ``actor`` and ``operation`` name, until its transfer commits or fails
        (``release_transfer``).

        A crash leaves the reservation active, for an operator to release
        (``sandbox-science-artifacts transfers``): a timeout is never evidence that
        another process stopped writing its temporary file. A refusal is a
        ``TransferRefusedError`` that names the cause and says whether retrying helps.
        """
        self._scope(project)
        self.blobs.path(sha256)
        if type(size) is not int or not 0 <= size <= self.limits.artifact_bytes:
            raise DocumentError(INVALID_REQUEST, "artifact transfer exceeds its size limit")
        for name in (actor, operation):
            _IDENTIFIER.validate_python(name)
        identity = new_id("transfer")
        now = self.clock.now()
        with self.documents.control.write() as tx:
            db = tx.sql
            try:
                self._budget(db, project)
            except DocumentError as error:
                try:  # full only for the bytes of transfers in progress?
                    self._budget(db, project, in_progress=False)
                    retry = self._fits_after(db, project, Blob(sha256, size))
                except DocumentError:
                    retry = False
                raise TransferRefusedError(
                    f"{error.message}: {_quota_advice(retry)}", note="quota", retry=retry
                ) from None
            for scope, count_limit, stage_limit in _ADMISSION:
                scoped = project if scope else None
                reserved = self._reserved(db, scoped, (project, Blob(sha256, size)))
                if reserved.active >= count_limit or reserved.staged + size > stage_limit:
                    raise self._refusal(db, scoped, size, count_limit, stage_limit, now)
                kept = self._usage(db, scoped)[1]
                limit = self.limits.project_bytes if scoped else self.limits.total_bytes
                if kept + reserved.charged + size > limit:
                    retry = self._fits_after(db, project, Blob(sha256, size))
                    raise TransferRefusedError(
                        f"the artifact retention quota {_whose(scoped)} has no room for "
                        f"{size} more bytes: {kept} kept and {reserved.charged} reserved of "
                        f"{limit}, {reserved.staged} of them by transfers in progress; "
                        f"{_quota_advice(retry)}",
                        note="quota",
                        retry=retry,
                    )
            # The run holding the session's lease is the one whose process does the
            # transfer, a delegated run's included: its lease says whether it lives.
            lease = db.execute(
                "SELECT run FROM run_leases WHERE project_id=? AND session_id=? AND renewed_at>?",
                (project, actor, now.timestamp() - LEASE_SECONDS),
            ).fetchone()
            db.execute(
                "INSERT INTO artifact_transfers"
                "(identity,project,bytes,sha256,actor,operation,holder,created_at,state) "
                "VALUES (?,?,?,?,?,?,?,?,'active')",
                (
                    identity,
                    project,
                    size,
                    sha256,
                    actor,
                    operation,
                    lease[0] if lease is not None else "",
                    now.isoformat(),
                ),
            )
        return identity

    def _refusal(
        self,
        db: sqlite3.Connection,
        project: str | None,
        size: int,
        count_limit: int,
        stage_limit: int,
        now: datetime,
    ) -> TransferRefusedError:
        """A transfer the slots of ``project`` (``None``: of all projects) have no room
        for: who holds them, since when, and whether retrying helps, which it does only
        once those still in progress have finished (``stale_transfer``)."""
        rows = db.execute(
            "SELECT identity,operation,created_at,bytes,project,actor,holder "
            "FROM artifact_transfers WHERE state='active' AND (? IS NULL OR project=?) "
            "ORDER BY created_at,identity",
            (project, project),
        ).fetchall()
        times = [_moment(row[2]) for row in rows]
        stale = [
            row for row in rows if stale_transfer(db, row[4], row[5], row[6], row[1], row[2], now)
        ]
        retry = len(stale) < count_limit and sum(row[3] for row in stale) + size <= stage_limit
        owners = ", ".join(
            op or f"{identity} (no recorded operation)" for identity, op, *_ in rows[:2]
        )
        if len(rows) > 2:
            owners += f" and {len(rows) - 2} more"
        known = [at for at in times if at is not None]
        when = f" since {since(min(known))}" if known else ""
        staged = sum(row[3] for row in rows)
        count = f"{len(rows)} transfer{'' if len(rows) == 1 else 's'}"
        held = (
            f"{count} {_whose(project)} held{when} by operations {owners}"
            if rows
            else f"the transfers {_whose(project)}"
        )
        if len(rows) < count_limit:
            held += f", staging {staged} of {stage_limit} bytes, so {size} more do not fit"
        if retry:
            return TransferRefusedError(
                f"{held}; they are in progress: retry when they finish",
                note="admission",
                retry=True,
            )
        return TransferRefusedError(
            f"{held}; retrying will not help until they are released",
            note="admission",
            retry=False,
        )

    def release_transfer(
        self, project: str, identity: str, *, installed: Blob | None = None
    ) -> Literal["released", "orphaned"] | None:
        """Release this caller's reservation once its own transfer has drained, after a
        failure before its commit: delete it when nothing was ``installed``, or when the
        blob installed is referenced by a committed revision or upload, or an orphan of
        the project already charges its bytes; otherwise mark it ``orphaned``, which keeps
        its bytes charged but takes no slot. Content is never removed. ``None`` when there
        is no such reservation."""
        with self.documents.control.write() as tx:
            db = tx.sql
            if (
                db.execute(
                    "SELECT 1 FROM artifact_transfers WHERE identity=? AND project=?",
                    (identity, project),
                ).fetchone()
                is None
            ):
                return None
            # An orphan of the same bytes charges them already: a second would charge
            # them again.
            if (
                installed is None
                or referenced(db, installed)
                or db.execute(
                    "SELECT 1 FROM artifact_transfers WHERE project=? AND sha256=? AND bytes=? "
                    "AND state='orphaned' AND identity!=?",
                    (project, installed.sha256, installed.size, identity),
                ).fetchone()
                is not None
            ):
                db.execute(
                    "DELETE FROM artifact_transfers WHERE identity=? AND project=?",
                    (identity, project),
                )
                return "released"
            db.execute(
                "UPDATE artifact_transfers SET state='orphaned' WHERE identity=? AND project=?",
                (identity, project),
            )
            return "orphaned"

    def _scope(self, project: str) -> None:
        _IDENTIFIER.validate_python(project)

    def _usage(self, db: sqlite3.Connection, scope: str | None) -> tuple[int, int, int, int]:
        """Revisions, retained bytes, operations and metadata bytes, of one project or
        (``None``) of all, as the control store keeps them (its version 20)."""
        row = db.execute(
            "SELECT revisions,bytes,operations,metadata FROM artifact_usage WHERE project=?",
            (scope or "",),
        ).fetchone()
        return (0, 0, 0, 0) if row is None else (row[0], row[1], row[2], row[3])

    def _budget(self, db: sqlite3.Connection, project: str, *, in_progress: bool = True) -> None:
        """Refuse when a quota is over its limit; without ``in_progress``, as if the bytes
        of the transfers in progress were not reserved."""
        limits = self.limits
        for scope, byte_limit, revision_limit, operation_limit in (
            (None, limits.total_bytes, limits.total_revisions, limits.total_operations),
            (project, limits.project_bytes, limits.project_revisions, limits.project_operations),
        ):
            count, size, operations, _ = self._usage(db, scope)
            reserved = self._reserved(db, scope)
            charged = reserved.charged - (0 if in_progress else self._in_progress(db, scope))
            if (
                count > revision_limit
                or size + charged > byte_limit
                or operations > operation_limit
            ):
                raise DocumentError(
                    INVALID_REQUEST, "artifact retention quota is full or has tightened"
                )
        if (
            self._usage(db, None)[3] > limits.metadata_bytes
            or self._usage(db, project)[3] > limits.project_metadata_bytes
        ):
            raise DocumentError(INVALID_REQUEST, "artifact metadata retention quota is full")

    def room(self, project: str, size: int, *, requires_operation: bool = False) -> Room:
        """Whether a new revision of ``size`` bytes can keep them (``content``), only its
        hash and size (``metadata``), only its hash and size because the transfer slots
        would admit no transfer of its bytes now (``admission``), or cannot be recorded
        (``full``) (RA-31, RA-32)."""
        self._scope(project)
        limits = self.limits
        with self.documents.control.read() as tx:
            db = tx.sql
            reserve = 3 * _MAX_RECORD + _MAX_REQUEST + 1024
            spare = (
                self._usage(db, None)[3] + reserve <= limits.metadata_bytes
                and self._usage(db, project)[3] + reserve <= limits.project_metadata_bytes
            )
            room: Room = "content" if size <= limits.artifact_bytes else "metadata"
            for scope, byte_limit, revision_limit, operation_limit in (
                (None, limits.total_bytes, limits.total_revisions, limits.total_operations),
                (
                    project,
                    limits.project_bytes,
                    limits.project_revisions,
                    limits.project_operations,
                ),
            ):
                count, held, operations, _ = self._usage(db, scope)
                if count >= revision_limit or not spare:
                    return "full"
                if requires_operation and operations >= operation_limit:
                    return "full"
                if (
                    held + size + self._reserved(db, scope).charged > byte_limit
                    or operations >= operation_limit
                ):
                    room = "metadata"
            if room == "content" and not self._admits(db, project, size):
                room = "admission"
            return room

    def publication_request(
        self, source: ArtifactPublicationSource, path: str, media_type: str | None
    ) -> tuple[str, str]:
        artifact_path(path)
        if source.context.actor.casefold() == "user":
            raise DocumentError(INVALID_REQUEST, "agent publication cannot impersonate USER")
        text = json.dumps(
            {"source": source.model_dump(mode="json"), "path": path, "media_type": media_type},
            sort_keys=True,
            separators=(",", ":"),
        )
        if len(text.encode()) > _MAX_REQUEST:
            raise DocumentError(INVALID_REQUEST, "artifact publication intent exceeds its limit")
        return text, hashlib.sha256(text.encode()).hexdigest()

    def find_operation(
        self, db: sqlite3.Connection, source: ArtifactPublicationSource, operation: str, digest: str
    ) -> ArtifactOperation | None:
        _IDENTIFIER.validate_python(operation)
        row = db.execute(
            "SELECT digest,state,worker,receipt,request FROM artifact_operations "
            "WHERE project=? AND actor=? AND operation=?",
            (source.context.project_id, source.context.session_id, operation),
        ).fetchone()
        if row is None:
            return None
        if row[0] != digest:
            raise DocumentError(
                CONFLICT,
                "artifact operation was already used with another request or publisher binding",
            )
        worker = ArtifactRef.model_validate_json(row[2]) if row[2] is not None else None
        receipt = ArtifactReceipt.model_validate_json(row[3]) if row[3] is not None else None
        if row[1] == "done" and receipt is None:
            raise DocumentError(INTERNAL, "incomplete stored artifact acknowledgement")
        if row[1] == "done":
            assert receipt is not None  # noqa: S101 - validated above
            request = json.loads(row[4])
            path = request["path"]
            logical_path = _logical(path, source.context.session_id)
            revision = (
                self._revision(
                    db,
                    source.context.project_id,
                    receipt.revision.artifact_id,
                    receipt.revision.revision,
                )
                if receipt.revision is not None
                else None
            )
            valid_record = (
                receipt.state == "recorded"
                and receipt.revision is not None
                and receipt.revision.project_id == source.context.project_id
                and revision is not None
                and revision.reference == receipt.revision
                and revision.path == logical_path
                and (
                    (
                        worker is not None
                        and receipt.worker_snapshot is not None
                        and receipt.worker_snapshot.model_dump() == worker.model_dump()
                        and receipt.revision.sha256 == worker.sha256
                        and receipt.revision.size == worker.size
                        and worker.project_id == source.context.project_id
                        and worker.source_path == path
                    )
                    or (
                        receipt.worker_snapshot is None
                        and (not revision.content_retained or receipt.reproduced)
                        and (
                            worker is None
                            # A pinned transfer recorded by its snapshot's hash and size
                            # when its bytes could not be kept (``finish_unretained``).
                            or (
                                receipt.revision.sha256 == worker.sha256
                                and receipt.revision.size == worker.size
                                and worker.project_id == source.context.project_id
                                and worker.source_path == path
                            )
                        )
                    )
                )
            )
            valid_noop = (
                receipt.state == "failed"
                and receipt.revision is None
                and receipt.worker_snapshot is None
                and (
                    (worker is None and receipt.message == "no live artifact to delete")
                    or receipt.message.startswith(RELEASED)
                )
            )
            if receipt.operation_id != operation or not (valid_record or valid_noop):
                raise DocumentError(INTERNAL, "stored artifact acknowledgement identity differs")
        elif receipt is not None and (
            receipt.state != "held"
            or receipt.operation_id != operation
            or receipt.revision is not None
        ):
            raise DocumentError(INTERNAL, "invalid stored artifact hold observation")
        if row[1] == "transfer" and worker is None:
            raise DocumentError(INTERNAL, "missing pinned worker snapshot")
        return ArtifactOperation(row[1], worker, receipt)

    def prior_execution(
        self, source: ArtifactPublicationSource, operation: str, path: str
    ) -> ExecutionReplay | None:
        """Reuse a finished execution's capture when a later run observes its job.

        The operation is bound to the first observer's publisher. A second observer
        may read its verified receipt, but must never republish a mutable worker path
        under a new binding or turn an unfinished intent into a fresh capture.
        """
        if source.kind != "execution_record" or source.execution_id is None:
            return None
        artifact_path(path)
        _IDENTIFIER.validate_python(operation)
        with self.documents.control.read() as tx:
            db = tx.sql
            row = db.execute(
                "SELECT request FROM artifact_operations "
                "WHERE project=? AND actor=? AND operation=?",
                (source.context.project_id, source.context.session_id, operation),
            ).fetchone()
            if row is None:
                return None
            request = json.loads(row[0])
            original = ArtifactPublicationSource.model_validate(request["source"])
            if (
                request["path"] != path
                or original.kind != "execution_record"
                or original.context != source.context
                or original.execution_id != source.execution_id
                or original.tool_call != source.tool_call
                or original.worker_endpoint_sha256 != source.worker_endpoint_sha256
                or original.attempt_state != source.attempt_state
            ):
                raise DocumentError(CONFLICT, "artifact execution capture identity differs")
            _, digest = self.publication_request(original, request["path"], request["media_type"])
            found = self.find_operation(db, original, operation, digest)
            if found is None:
                raise DocumentError(INTERNAL, "stored execution capture is missing")
            if found.state == "done":
                assert found.receipt is not None  # noqa: S101 - validated by find_operation
                revision = found.receipt.revision
                if revision is None:
                    return ExecutionReplay(found.receipt)
                saved = self._revision(
                    db, source.context.project_id, revision.artifact_id, revision.revision
                )
                return ExecutionReplay(
                    found.receipt.model_copy(update={"reproduced": True}),
                    # A hash-only observation can reproduce a head whose bytes were
                    # retained by an earlier execution. Its own report stays hash-only.
                    content_retained=saved.content_retained
                    and found.receipt.worker_snapshot is not None,
                    deleted=saved.deleted,
                )
            if original == source:
                # Only an already-pinned transfer can safely resume without a new
                # operation reservation. An unknown intent must remain held.
                if found.state == "transfer":
                    return ExecutionReplay(
                        ArtifactReceipt(
                            state="held",
                            operation_id=operation,
                            message="original pinned transfer can resume",
                        ),
                        resume_original_transfer=True,
                    )
                return None
            return ExecutionReplay(
                ArtifactReceipt(
                    state="held",
                    operation_id=operation,
                    message="original execution capture is unfinished; path will not be recaptured",
                )
            )

    def hold(
        self,
        source: ArtifactPublicationSource,
        operation: str,
        path: str,
        media_type: str | None,
        message: str,
    ) -> ArtifactReceipt:
        """Retain the latest bounded failure observation without changing retry ownership."""
        _, digest = self.publication_request(source, path, media_type)
        receipt = ArtifactReceipt(state="held", operation_id=operation, message=message[:512])
        with self.documents.control.write() as tx:
            db = tx.sql
            found = self.find_operation(db, source, operation, digest)
            if found is None:
                raise DocumentError(NOT_FOUND, "no reserved artifact publication intent")
            if found.state == "done":
                assert found.receipt is not None  # noqa: S101 - done validated above
                return found.receipt
            db.execute(
                "UPDATE artifact_operations SET receipt=? "
                "WHERE project=? AND actor=? AND operation=?",
                (_json(receipt), source.context.project_id, source.context.session_id, operation),
            )
            return receipt

    def begin(
        self, source: ArtifactPublicationSource, operation: str, path: str, media_type: str | None
    ) -> ArtifactOperation:
        """Reserve before RPC; an earlier unknown intent is deliberately never replayed."""
        request, digest = self.publication_request(source, path, media_type)
        with self.documents.control.write() as tx:
            db = tx.sql
            found = self.find_operation(db, source, operation, digest)
            if found is not None:
                return found
            self._budget(db, source.context.project_id)
            db.execute(
                "INSERT INTO artifact_operations VALUES (?,?,?,?,?,'intent',NULL,NULL)",
                (source.context.project_id, source.context.session_id, operation, digest, request),
            )
            self._budget(db, source.context.project_id)
        return ArtifactOperation("intent", None, None, True)

    def pin(
        self,
        source: ArtifactPublicationSource,
        operation: str,
        path: str,
        media_type: str | None,
        worker: ArtifactRef,
    ) -> None:
        """Durably retain the known worker outcome before transferring any bytes."""
        _, digest = self.publication_request(source, path, media_type)
        encoded = _json(worker)
        with self.documents.control.write() as tx:
            db = tx.sql
            found = self.find_operation(db, source, operation, digest)
            if found is None or found.state != "intent" or found.worker is not None:
                raise DocumentError(CONFLICT, "artifact publication no longer owns its intent")
            db.execute(
                "UPDATE artifact_operations SET state='transfer',worker=? "
                "WHERE project=? AND actor=? AND operation=?",
                (encoded, source.context.project_id, source.context.session_id, operation),
            )
            # begin() reserved both bounded worker metadata and receipt space. Retain
            # the known remote outcome even when an operator has since tightened caps.

    def finish(
        self,
        source: ArtifactPublicationSource,
        operation: str,
        path: str,
        media_type: str | None,
        worker: ArtifactRef,
        data: bytes,
        *,
        blob: Blob | None = None,
        transfer: str | None = None,
        replaces: ArtifactRevisionRef | None = None,
    ) -> ArtifactReceipt:
        """Commit bytes, immutable revision, head, event and operation receipt atomically;
        with ``replaces``, only while that revision is still its path's head."""
        snapshot = self._snapshot(source, path, media_type, worker)
        if blob is not None:
            if data or (blob.sha256, blob.size) != (snapshot.sha256, snapshot.size):
                raise DocumentError(INVALID_REQUEST, "artifact blob differs from pinned snapshot")
            with self.blobs.open(blob):
                pass
        elif (
            len(data) > min(INLINE_BYTES, self.limits.artifact_bytes)
            or len(data) != snapshot.size
            or hashlib.sha256(data).hexdigest() != snapshot.sha256
        ):
            raise DocumentError(
                INVALID_REQUEST, "artifact bytes exceed quota or fail exact size/hash verification"
            )
        with self.documents.control.write() as tx:
            return self.finish_in(
                tx.sql,
                source,
                operation,
                path,
                media_type,
                worker,
                data,
                blob=blob,
                transfer=transfer,
                replaces=replaces,
            )

    def _snapshot(
        self,
        source: ArtifactPublicationSource,
        path: str,
        media_type: str | None,
        worker: ArtifactRef,
    ) -> ArtifactSnapshot:
        snapshot = ArtifactSnapshot.model_validate(worker.model_dump())
        if (
            snapshot.project_id != source.context.project_id
            or snapshot.source_path != path
            or (media_type is not None and snapshot.media_type != media_type)
        ):
            raise DocumentError(
                INVALID_REQUEST, "worker snapshot does not match publication scope/path/media"
            )
        if snapshot.size > self.limits.artifact_bytes:
            raise DocumentError(INVALID_REQUEST, "artifact exceeds its byte quota")
        return snapshot

    def finish_in(
        self,
        db: sqlite3.Connection,
        source: ArtifactPublicationSource,
        operation: str,
        path: str,
        media_type: str | None,
        worker: ArtifactRef,
        data: bytes,
        *,
        blob: Blob | None = None,
        transfer: str | None = None,
        replaces: ArtifactRevisionRef | None = None,
    ) -> ArtifactReceipt:
        """``finish`` inside the caller's open write, its bytes or ``blob`` verified first.

        The revision references the blob, so the project's orphaned reservations of the
        same bytes, which charged them meanwhile, are released with it."""
        _, digest = self.publication_request(source, path, media_type)
        snapshot = self._snapshot(source, path, media_type, worker)
        project, session = source.context.project_id, source.context.session_id
        logical_path = _logical(path, session)
        found = self.find_operation(db, source, operation, digest)
        if transfer is not None:
            row = db.execute(
                "SELECT bytes,sha256 FROM artifact_transfers WHERE identity=? AND project=?",
                (transfer, project),
            ).fetchone()
            if row != (snapshot.size, snapshot.sha256):
                raise DocumentError(CONFLICT, "artifact transfer reservation differs")
            db.execute("DELETE FROM artifact_transfers WHERE identity=?", (transfer,))
        if found is not None and found.state == "done" and found.receipt is not None:
            return found.receipt
        if (
            found is None
            or found.state != "transfer"
            or found.worker is None
            or found.worker.model_dump() != worker.model_dump()
        ):
            raise DocumentError(
                CONFLICT, "artifact transfer no longer matches its pinned worker outcome"
            )
        self._follows(db, project, logical_path, replaces)
        self._budget(db, project)
        appended = self._append(
            db,
            source,
            logical_path,
            sha256=snapshot.sha256,
            size=snapshot.size,
            media_type=snapshot.media_type,
            snapshot=snapshot,
            data=data,
            blob=blob,
        )
        assert appended is not None  # noqa: S101 - only a deletion appends nothing
        reference, reproduced = appended
        if blob is not None:
            # A reproduction of legacy inline content can use the durable
            # blob too, without rewriting the original immutable revision.
            db.execute(
                "INSERT OR IGNORE INTO artifact_revision_blobs VALUES (?,?,?,?,?)",
                (reference.artifact_id, reference.revision, project, blob.sha256, blob.size),
            )
            db.execute(
                "DELETE FROM artifact_transfers "
                "WHERE project=? AND sha256=? AND bytes=? AND state='orphaned'",
                (project, blob.sha256, blob.size),
            )
        receipt = ArtifactReceipt(
            state="recorded",
            operation_id=operation,
            worker_snapshot=snapshot,
            revision=reference,
            reproduced=reproduced,
        )
        db.execute(
            "UPDATE artifact_operations SET state='done',receipt=? "
            "WHERE project=? AND actor=? AND operation=?",
            (_json(receipt), project, session, operation),
        )
        enqueue(db, source, receipt)
        self._budget(db, project)
        return receipt

    def finish_unretained(
        self,
        source: ArtifactPublicationSource,
        operation: str,
        path: str,
        media_type: str | None,
        worker: ArtifactRef,
        note: ContentNote,
        *,
        replaces: ArtifactRevisionRef | None = None,
    ) -> ArtifactReceipt:
        """Commit a pinned transfer whose bytes the store could not keep (``note``) as a
        revision with the hash and size its worker snapshot gave, and its receipt, so that
        the file exists in the record (RA-31, RA-32): what recording does when no transfer
        is admitted. Its hash is the sandbox's, which the control store did not check.
        With ``replaces``, only while that revision is still its path's head."""
        _, digest = self.publication_request(source, path, media_type)
        snapshot = self._snapshot(source, path, media_type, worker)
        project, session = source.context.project_id, source.context.session_id
        logical_path = self._recording(source, path)
        with self.documents.control.write() as tx:
            db = tx.sql
            found = self.find_operation(db, source, operation, digest)
            if found is not None and found.state == "done" and found.receipt is not None:
                return found.receipt
            if (
                found is None
                or found.state != "transfer"
                or found.worker is None
                or found.worker.model_dump() != worker.model_dump()
            ):
                raise DocumentError(
                    CONFLICT, "artifact transfer no longer matches its pinned worker outcome"
                )
            self._follows(db, project, logical_path, replaces)
            self._budget(db, project)
            appended = self._append(
                db,
                source,
                logical_path,
                sha256=snapshot.sha256,
                size=snapshot.size,
                media_type=snapshot.media_type,
                note=note,
            )
            assert appended is not None  # noqa: S101 - only a deletion appends nothing
            reference, reproduced = appended
            receipt = ArtifactReceipt(
                state="recorded", operation_id=operation, revision=reference, reproduced=reproduced
            )
            db.execute(
                "UPDATE artifact_operations SET state='done',receipt=? "
                "WHERE project=? AND actor=? AND operation=?",
                (_json(receipt), project, session, operation),
            )
            self._budget(db, project)
            return receipt

    def _append(
        self,
        db: sqlite3.Connection,
        source: ArtifactPublicationSource,
        logical_path: str,
        *,
        sha256: str,
        size: int,
        media_type: str,
        snapshot: ArtifactSnapshot | None = None,
        data: bytes = b"",
        blob: Blob | None = None,
        note: ContentNote | None = None,
        deleted: bool = False,
    ) -> tuple[ArtifactRevisionRef, bool] | None:
        """Append a revision and its event, or only a reproduction event when the head
        holds the same content: the same hash and size and, for kept bytes, the same
        media type, so that a receipt and its worker snapshot always agree (a publication
        naming another media type for the same bytes is a new revision). A deletion of a
        missing or deleted artifact appends nothing (``None``)."""
        project = source.context.project_id
        row = db.execute(
            "SELECT id,head FROM artifact_objects WHERE project=? AND path=?",
            (project, logical_path),
        ).fetchone()
        artifact, head = (new_id("artifact"), 0) if row is None else row
        previous = self._revision(db, project, artifact, head) if head else None
        if deleted and (previous is None or previous.deleted):
            return None
        # Bytes kept now are no reproduction of a revision that kept only a hash: they
        # are recorded, and its hash, which the sandbox reported, is not taken on trust.
        reproduced = (
            not deleted
            and previous is not None
            and not previous.deleted
            and (previous.content_retained or snapshot is None)
            and (previous.reference.sha256, previous.reference.size) == (sha256, size)
            # Kept bytes reproduce only under the same media type, which their worker
            # acknowledgement repeats; a hash-only observation's type is a guess.
            and (snapshot is None or previous.reference.media_type == media_type)
        )
        now = datetime.now(UTC)
        if reproduced:
            assert previous is not None  # noqa: S101 - reproduced requires previous
            reference = previous.reference
            kind = "artifact.reproduced"
        else:
            reference = ArtifactRevisionRef(
                artifact_id=artifact,
                project_id=project,
                revision=head + 1,
                sha256=sha256,
                size=size,
                media_type=media_type,
            )
            revision = ArtifactRevision(
                reference=reference,
                path=logical_path,
                parent=head or None,
                created_at=now,
                publication=source,
                worker_snapshot=snapshot,
                worker_last_writer_hint=snapshot.produced_by if snapshot else None,
                content_retained=snapshot is not None,
                content_note=note,
                deleted=deleted,
                hash_source=None if deleted else "capture" if snapshot else "sandbox",
            )
            if row is None:
                db.execute(
                    "INSERT INTO artifact_objects VALUES (?,?,?,?)",
                    (artifact, project, logical_path, head + 1),
                )
            else:
                db.execute(
                    "UPDATE artifact_objects SET head=? WHERE id=? AND project=? AND head=?",
                    (head + 1, artifact, project, head),
                )
            db.execute(
                "INSERT INTO artifact_revisions VALUES (?,?,?,?,?,?)",
                (artifact, head + 1, project, size, _json(revision), data),
            )
            if blob is not None:
                db.execute(
                    "INSERT INTO artifact_revision_blobs VALUES (?,?,?,?,?)",
                    (artifact, head + 1, project, blob.sha256, blob.size),
                )
            kind = "artifact.deleted" if deleted else "artifact.revision_created"
        (sequence,) = db.execute("SELECT coalesce(max(seq),0)+1 FROM artifact_events").fetchone()
        event = ArtifactEvent(
            seq=sequence,
            project_id=project,
            kind=kind,
            revision=reference,
            source=source,
            worker_snapshot=snapshot,
            created_at=now,
        )
        db.execute(
            "INSERT INTO artifact_events(seq,project,record) VALUES (?,?,?)",
            (event.seq, project, _json(event)),
        )
        return reference, reproduced

    def waiting(
        self, project: str, session: str, *, after: int = 0, limit: int
    ) -> list[tuple[int, ArtifactRevision]]:
        """Up to ``limit`` of the session's files whose latest revision kept only their
        hash and size for want of a transfer slot or quota (``admission``, ``quota``),
        after row ``after``, the earliest first, each with its row: those whose bytes a
        later recording point of any run of the session keeps once there is room
        (``FileRecorder``). One another run has claimed to keep (``claim_keeping``), or
        that can no longer be kept, is left out."""
        self._scope(project)
        with self.documents.control.read() as tx:
            rows = tx.sql.execute(
                "SELECT r.rowid,r.record FROM artifact_revisions r JOIN artifact_objects o "  # noqa: S608 - fixed text
                "ON o.id=r.artifact AND o.head=r.number "
                f"WHERE r.project=? AND {WAITING_SESSION}=? AND {WAITING_REVISION} "
                "AND NOT EXISTS (SELECT 1 FROM artifact_keeping k WHERE k.project=r.project "
                "AND k.artifact=r.artifact AND k.revision=r.number "
                "AND (k.state='unkept' OR k.at>?)) "
                "AND r.rowid>? ORDER BY r.rowid LIMIT ?",
                (
                    project,
                    session,
                    self.clock.now().timestamp() - KEEP_CLAIM_SECONDS,
                    after,
                    limit,
                ),
            ).fetchall()
        return [
            (int(rowid), ArtifactRevision.model_validate_json(record)) for rowid, record in rows
        ]

    def claim_keeping(self, project: str, reference: ArtifactRevisionRef, run: str) -> bool:
        """Claim, for ``run``, the keeping of the bytes of ``reference``, a revision that
        kept only its file's hash: refused while another run's claim lives
        (``KEEP_CLAIM_SECONDS``) or once the bytes can no longer be kept, so that no two
        runs of the session capture, transfer and hold slots for the same file at once."""
        now = self.clock.now().timestamp()
        with self.documents.control.write() as tx:
            db = tx.sql
            row = db.execute(
                "SELECT state,run,at FROM artifact_keeping "
                "WHERE project=? AND artifact=? AND revision=?",
                (project, reference.artifact_id, reference.revision),
            ).fetchone()
            if row is not None and (
                row[0] == "unkept" or (row[1] != run and row[2] > now - KEEP_CLAIM_SECONDS)
            ):
                return False
            db.execute(
                "INSERT OR REPLACE INTO artifact_keeping VALUES (?,?,?,'keeping',?,?,'')",
                (project, reference.artifact_id, reference.revision, run, now),
            )
        return True

    def release_keeping(self, project: str, reference: ArtifactRevisionRef, run: str) -> None:
        """Give up ``run``'s claim to keep the bytes of ``reference``."""
        with self.documents.control.write() as tx:
            tx.sql.execute(
                "DELETE FROM artifact_keeping WHERE project=? AND artifact=? AND revision=? "
                "AND state='keeping' AND run=?",
                (project, reference.artifact_id, reference.revision, run),
            )

    def fits_after(self, project: str, blob: Blob) -> bool:
        """Whether a transfer of ``blob`` would fit the quota once the transfers in
        progress have finished (``_fits_after``): when not, only an operator frees room."""
        self._scope(project)
        with self.documents.control.read() as tx:
            return self._fits_after(tx.sql, project, blob)

    def unkeepable(
        self, project: str, reference: ArtifactRevisionRef, run: str, reason: str
    ) -> None:
        """Say that the bytes of ``reference``, a revision that kept only its file's hash,
        can no longer be kept, and why: the file is gone, or no longer holds them. It is
        no longer listed as waiting; the revision stays hash-only."""
        with self.documents.control.write() as tx:
            tx.sql.execute(
                "INSERT OR REPLACE INTO artifact_keeping VALUES (?,?,?,'unkept',?,?,?)",
                (
                    project,
                    reference.artifact_id,
                    reference.revision,
                    run,
                    self.clock.now().timestamp(),
                    reason.encode()[:512].decode(errors="ignore"),
                ),
            )

    def unkept_reason(self, project: str, reference: ArtifactRevisionRef) -> str | None:
        """Why the bytes of ``reference`` can no longer be kept; ``None`` while they may."""
        with self.documents.control.read() as tx:
            row = tx.sql.execute(
                "SELECT reason FROM artifact_keeping WHERE project=? AND artifact=? "
                "AND revision=? AND state='unkept'",
                (project, reference.artifact_id, reference.revision),
            ).fetchone()
        return None if row is None else str(row[0])

    def abandon(
        self,
        source: ArtifactPublicationSource,
        operation: str,
        path: str,
        media_type: str | None,
        message: str,
    ) -> ArtifactReceipt:
        """End a publication that keeps a file's bytes and cannot now: done and failed,
        with why, so that no operation stays pinned, as a held one would, for a keeping a
        later point or run does under an operation of its own."""
        _, digest = self.publication_request(source, path, media_type)
        receipt = ArtifactReceipt(state="failed", operation_id=operation, message=message[:512])
        with self.documents.control.write() as tx:
            db = tx.sql
            found = self.find_operation(db, source, operation, digest)
            if found is None:
                raise DocumentError(NOT_FOUND, "no reserved artifact publication intent")
            if found.state == "done":
                assert found.receipt is not None  # noqa: S101 - done validated above
                return found.receipt
            db.execute(
                "UPDATE artifact_operations SET state='done',receipt=? "
                "WHERE project=? AND actor=? AND operation=? AND state!='done'",
                (_json(receipt), source.context.project_id, source.context.session_id, operation),
            )
            return receipt

    def _follows(
        self,
        db: sqlite3.Connection,
        project: str,
        logical_path: str,
        replaces: ArtifactRevisionRef | None,
    ) -> None:
        """Refuse a commit meant to follow ``replaces`` once another revision has followed
        it at its path, unless that one kept the same bytes, as another run that kept them
        first did: then the commit is a reproduction of it. A recorder keeping the bytes
        of a file it recorded by their hash only never puts older bytes back at the head."""
        if replaces is None:
            return
        row = db.execute(
            "SELECT id,head FROM artifact_objects WHERE project=? AND path=?",
            (project, logical_path),
        ).fetchone()
        if row is not None and tuple(row) == (replaces.artifact_id, replaces.revision):
            return
        if row is not None and row[0] == replaces.artifact_id:
            head = self._revision(db, project, row[0], row[1])
            if (
                head.content_retained
                and not head.deleted
                and (head.reference.sha256, head.reference.size) == (replaces.sha256, replaces.size)
            ):
                return
        raise DocumentError(
            CONFLICT, f"revision {replaces.revision} of {logical_path} is no longer its head"
        )

    def _recording(self, source: ArtifactPublicationSource, path: str) -> str:
        artifact_path(path)
        if source.context.actor.casefold() == "user":
            raise DocumentError(INVALID_REQUEST, "an agent's record cannot impersonate USER")
        return _logical(path, source.context.session_id)

    def record_metadata(
        self,
        source: ArtifactPublicationSource,
        path: str,
        *,
        sha256: str,
        size: int,
        media_type: str,
        note: ContentNote,
    ) -> tuple[ArtifactRevisionRef, bool]:
        """Record a file's hash and size without its bytes (RA-31, RA-32); the same
        hash and size as the head only adds a reproduction."""
        logical_path = self._recording(source, path)
        with self.documents.control.write() as tx:
            self._budget(tx.sql, source.context.project_id)
            appended = self._append(
                tx.sql, source, logical_path, sha256=sha256, size=size,
                media_type=media_type, note=note,
            )  # fmt: skip
            assert appended is not None  # noqa: S101 - only a deletion appends nothing
            self._budget(tx.sql, source.context.project_id)
            return appended

    def finish_execution_metadata(
        self,
        source: ArtifactPublicationSource,
        operation: str,
        path: str,
        *,
        sha256: str,
        size: int,
        media_type: str,
        note: ContentNote,
    ) -> ArtifactReceipt:
        """Commit a hash-only observation and its operation receipt together."""
        if source.kind != "execution_record" or source.execution_id is None:
            raise DocumentError(INVALID_REQUEST, "execution metadata requires an execution source")
        _, digest = self.publication_request(source, path, media_type)
        logical_path = self._recording(source, path)
        with self.documents.control.write() as tx:
            db = tx.sql
            found = self.find_operation(db, source, operation, digest)
            if found is None or found.state != "intent" or found.worker is not None:
                raise DocumentError(CONFLICT, "execution metadata no longer owns its intent")
            self._budget(db, source.context.project_id)
            appended = self._append(
                db,
                source,
                logical_path,
                sha256=sha256,
                size=size,
                media_type=media_type,
                note=note,
            )
            assert appended is not None  # noqa: S101 - only deletion can append nothing
            reference, reproduced = appended
            receipt = ArtifactReceipt(
                state="recorded",
                operation_id=operation,
                revision=reference,
                reproduced=reproduced,
            )
            db.execute(
                "UPDATE artifact_operations SET state='done',receipt=? "
                "WHERE project=? AND actor=? AND operation=?",
                (_json(receipt), source.context.project_id, source.context.session_id, operation),
            )
            self._budget(db, source.context.project_id)
            return receipt

    def finish_execution_deletion(
        self, source: ArtifactPublicationSource, operation: str, path: str
    ) -> ArtifactReceipt:
        """Commit a tombstone or durable no-op for this execution's deletion."""
        if source.kind != "execution_record" or source.execution_id is None:
            raise DocumentError(INVALID_REQUEST, "execution deletion requires an execution source")
        _, digest = self.publication_request(source, path, None)
        logical_path = self._recording(source, path)
        with self.documents.control.write() as tx:
            db = tx.sql
            found = self.find_operation(db, source, operation, digest)
            if found is None or found.state != "intent" or found.worker is not None:
                raise DocumentError(CONFLICT, "execution deletion no longer owns its intent")
            self._budget(db, source.context.project_id)
            appended = self._append(
                db,
                source,
                logical_path,
                sha256=_EMPTY,
                size=0,
                media_type="application/octet-stream",
                deleted=True,
            )
            receipt = ArtifactReceipt(
                state="recorded" if appended is not None else "failed",
                operation_id=operation,
                revision=appended[0] if appended is not None else None,
                message="" if appended is not None else "no live artifact to delete",
            )
            db.execute(
                "UPDATE artifact_operations SET state='done',receipt=? "
                "WHERE project=? AND actor=? AND operation=?",
                (_json(receipt), source.context.project_id, source.context.session_id, operation),
            )
            self._budget(db, source.context.project_id)
            return receipt

    def record_deletion(
        self, source: ArtifactPublicationSource, path: str
    ) -> ArtifactRevisionRef | None:
        """A tombstone for a deleted file (RA-33); ``None`` when no live artifact is there."""
        logical_path = self._recording(source, path)
        with self.documents.control.write() as tx:
            row = tx.sql.execute(
                "SELECT head FROM artifact_objects WHERE project=? AND path=?",
                (source.context.project_id, logical_path),
            ).fetchone()
            if row is None:
                return None
            self._budget(tx.sql, source.context.project_id)
            appended = self._append(
                tx.sql, source, logical_path, sha256=_EMPTY, size=0,
                media_type="application/octet-stream", deleted=True,
            )  # fmt: skip
            self._budget(tx.sql, source.context.project_id)
            return appended[0] if appended else None

    def _revision(
        self, db: sqlite3.Connection, project: str, artifact: str, revision: int
    ) -> ArtifactRevision:
        row = db.execute(
            "SELECT record FROM artifact_revisions WHERE project=? AND artifact=? AND number=?",
            (project, artifact, revision),
        ).fetchone()
        if row is None:
            raise DocumentError(NOT_FOUND, "no such artifact revision in project")
        result = ArtifactRevision.model_validate_json(row[0])
        if (
            result.reference.project_id,
            result.reference.artifact_id,
            result.reference.revision,
        ) != (project, artifact, revision):
            raise DocumentError(INTERNAL, "stored artifact revision identity differs")
        return result

    def revision(self, project: str, artifact: str, number: int) -> ArtifactRevision:
        """One revision of an artifact of the project, by its number."""
        self._scope(project)
        if self.documents.control.missing:
            raise DocumentError(NOT_FOUND, "no artifact inventory")
        with self.documents.control.read() as tx:
            return self._revision(tx.sql, project, artifact, number)

    def published(self, project: str, worker_artifact: str) -> ArtifactRevisionRef | None:
        """The revision a publication recorded, by the worker's name for what it published
        (``art-…``): ``publish`` answers with that and with this inventory's revision of the
        file (``artifact-…`` and its number), two names of one file's one revision. ``None``
        when no finished publication of the project has that name."""
        self._scope(project)
        if self.documents.control.missing:
            return None
        with self.documents.control.read() as tx:
            row = tx.sql.execute(
                "SELECT receipt FROM artifact_operations WHERE project=? AND state='done' "
                "AND json_extract(receipt,'$.worker_snapshot.artifact_id')=? LIMIT 1",
                (project, worker_artifact),
            ).fetchone()
        if row is None:
            return None
        receipt = ArtifactReceipt.model_validate_json(row[0])
        return receipt.revision if receipt.state == "recorded" else None

    def resolve(self, project: str, link: ArtifactLink) -> ArtifactRevision:
        """Resolve latest in one snapshot, returning an exact pinned revision."""
        self._scope(project)
        if link.project_id != project:
            raise DocumentError(NOT_FOUND, "no such artifact in project")
        if self.documents.control.missing:
            raise DocumentError(NOT_FOUND, "no artifact inventory")
        with self.documents.control.read() as tx:
            db = tx.sql
            row = db.execute(
                "SELECT head FROM artifact_objects WHERE project=? AND id=?",
                (project, link.artifact_id),
            ).fetchone()
            if row is None:
                raise DocumentError(NOT_FOUND, "no such artifact in project")
            number = row[0] if link.mode == "latest" else link.revision
            if type(number) is not int or number < 1:
                raise DocumentError(INTERNAL, "invalid artifact head")
            result = self._revision(db, project, link.artifact_id, number)
            if link.mode == "pinned" and result.reference.sha256 != link.sha256:
                raise DocumentError(CONFLICT, "artifact pinned hash differs")
            return result

    def content(
        self, project: str, reference: ArtifactRevisionRef, *, max_bytes: int | None = None
    ) -> bytes:
        """Exact pinned bytes for future evidence consumers; never parse rich content."""
        self._scope(project)
        bound = min(INLINE_BYTES, self.limits.artifact_bytes) if max_bytes is None else max_bytes
        if type(bound) is not int or not 0 <= bound <= self.limits.artifact_bytes:
            raise DocumentError(INVALID_REQUEST, "invalid artifact content bound")
        if project != reference.project_id:
            raise DocumentError(NOT_FOUND, "no such artifact in project")
        if self.documents.control.missing:
            raise DocumentError(NOT_FOUND, "no artifact inventory")
        with self.documents.control.read() as tx:
            db = tx.sql
            revision = self._revision(db, project, reference.artifact_id, reference.revision)
            if revision.reference != reference:
                raise DocumentError(CONFLICT, "artifact revision reference differs")
            if not revision.content_retained:
                raise DocumentError(
                    NOT_FOUND,
                    "the file was deleted"
                    if revision.deleted
                    else f"the revision's bytes were not kept: {_not_kept(revision)}",
                )
            if reference.size > bound:
                raise DocumentError(INVALID_REQUEST, "artifact content exceeds consumer bound")
            external = db.execute(
                "SELECT sha256,size FROM artifact_revision_blobs "
                "WHERE project=? AND artifact=? AND number=?",
                (project, reference.artifact_id, reference.revision),
            ).fetchone()
            if external is not None:
                if external != (reference.sha256, reference.size):
                    raise DocumentError(INTERNAL, "artifact blob reference differs")
                data = None
            else:
                data = self._inline(db, project, reference, bound)
        if data is not None:
            return data
        with self.blobs.open(Blob(reference.sha256, reference.size)) as stream:
            return stream.read(bound + 1)

    def _inline(
        self, db: sqlite3.Connection, project: str, reference: ArtifactRevisionRef, bound: int
    ) -> bytes:
        row = db.execute(
            "SELECT CASE WHEN length(data)=0 THEN x'' ELSE substr(data,1,?) END "
            "FROM artifact_revisions "
            "WHERE project=? AND artifact=? AND number=?",
            (
                bound + 1,
                project,
                reference.artifact_id,
                reference.revision,
            ),
        ).fetchone()
        assert row is not None  # noqa: S101 - same read transaction validated revision
        data = row[0]
        if (
            not isinstance(data, bytes)
            or len(data) > bound
            or len(data) != reference.size
            or hashlib.sha256(data).hexdigest() != reference.sha256
        ):
            raise DocumentError(
                INTERNAL, "retained artifact content fails exact integrity verification"
            )
        return data

    @contextmanager
    def open_content(self, project: str, reference: ArtifactRevisionRef) -> Generator[BinaryIO]:
        """Yield verified pinned content at offset zero, without a held DB transaction.

        Opening and reading can block: async consumers perform both off their loop.
        A stream owns its descriptor until exit; container lifetime is irrelevant.
        """
        self._scope(project)
        if project != reference.project_id:
            raise DocumentError(NOT_FOUND, "no such artifact in project")
        with self.documents.control.read() as tx:
            revision = self._revision(tx.sql, project, reference.artifact_id, reference.revision)
            if revision.reference != reference:
                raise DocumentError(CONFLICT, "artifact revision reference differs")
            if not revision.content_retained:
                raise DocumentError(NOT_FOUND, "artifact bytes were not retained")
            external = tx.sql.execute(
                "SELECT sha256,size FROM artifact_revision_blobs "
                "WHERE project=? AND artifact=? AND number=?",
                (project, reference.artifact_id, reference.revision),
            ).fetchone()
        if external is not None:
            if external != (reference.sha256, reference.size):
                raise DocumentError(INTERNAL, "artifact blob reference differs")
            with self.blobs.open(Blob(reference.sha256, reference.size)) as stream:
                yield stream
        else:
            with io.BytesIO(
                self.content(
                    project, reference, max_bytes=min(INLINE_BYTES, self.limits.artifact_bytes)
                )
            ) as stream:
                yield stream

    def list(self, project: str, *, after: str = "") -> ArtifactPage:
        """At most ten head records, in stable ID order, without content allocation."""
        self._scope(project)
        if after:
            _IDENTIFIER.validate_python(after)
        if self.documents.control.missing:
            return ArtifactPage(entries=(), next_after=None)
        with self.documents.control.read() as tx:
            db = tx.sql
            rows = db.execute(
                "SELECT id,head FROM artifact_objects "
                "WHERE project=? AND id>? ORDER BY id LIMIT 11",
                (project, after),
            ).fetchall()
            entries = tuple(
                self._revision(db, project, artifact, number) for artifact, number in rows[:10]
            )
            return ArtifactPage(
                entries=entries,
                next_after=entries[-1].reference.artifact_id
                if entries and len(rows) > 10
                else None,
            )

    def recent(
        self,
        project: str,
        *,
        before: int | None = None,
        group: Literal["results", "files"] | None = None,
        session: str | None = None,
        run: str | None = None,
        contains: str | None = None,
        at_path: str | None = None,
        media_type: str | None = None,
    ) -> tuple[tuple[ArtifactRevision, ...], int | None]:
        """At most ten artifacts at their latest revision, the most recently changed
        first, and the next page's ``before`` (``None`` at the end). ``results`` are the
        artifacts with a published or declared revision, ``files`` the others (RA-37);
        ``session`` and ``run`` keep those with a revision of theirs, ``contains`` those
        whose path has it, ``at_path`` the one at that artifact path, and ``media_type``
        those whose latest revision's media type starts with it, such as ``image/``."""
        self._scope(project)
        for value in (session, run):
            if value is not None:
                _IDENTIFIER.validate_python(value)
        for value, what in ((contains, "path filter"), (media_type, "media type filter")):
            if value is not None and (
                not 1 <= len(value) <= 256 or any(ord(c) < 32 or ord(c) == 127 for c in value)
            ):
                raise DocumentError(INVALID_REQUEST, f"invalid {what}")
        if at_path is not None:
            _checked(at_path)
        if before is not None and (type(before) is not int or before < 1):
            raise DocumentError(INVALID_REQUEST, "invalid artifact cursor")
        if self.documents.control.missing:
            return (), None
        conditions: list[str] = ["r.project=?", "o.project=?"]
        values: list[object] = [project, project]
        if before is not None:
            conditions.append("r.rowid<?")
            values.append(before)
        if group is not None:
            conditions.append(("" if group == "results" else "NOT ") + _result("o"))
            values.append(project)
        for path, value in (
            ("$.publication.context.session_id", session),
            ("$.publication.run_id", run),
        ):
            if value is not None:
                conditions.append(
                    "EXISTS(SELECT 1 FROM artifact_revisions m "  # noqa: S608 - fixed paths
                    f"WHERE m.artifact=o.id AND json_extract(m.record,'{path}')=?)"
                )
                values.append(value)
        if contains is not None:
            conditions.append("instr(o.path,?)>0")
            values.append(contains)
        if at_path is not None:
            conditions.append("o.path=?")
            values.append(at_path)
        if media_type is not None:
            conditions.append("instr(json_extract(r.record,'$.reference.media_type'),?)=1")
            values.append(media_type)
        with self.documents.control.read() as tx:
            db = tx.sql
            # A revision's rowid grows with every insert (nothing vacuums the store), so
            # the head's says when the artifact last changed. The walk goes down the
            # project's revisions, newest first, and keeps the heads: a page of all
            # files stops at its eleventh, while a rare match reads them all.
            rows = db.execute(
                "SELECT o.id,o.head,r.rowid FROM artifact_revisions r CROSS JOIN "  # noqa: S608 - fixed conditions
                "artifact_objects o ON o.id=r.artifact AND o.head=r.number WHERE "
                + " AND ".join(conditions)
                + " ORDER BY r.rowid DESC LIMIT 11",
                values,
            ).fetchall()
            entries = tuple(
                self._revision(db, project, artifact, number) for artifact, number, _ in rows[:10]
            )
            return entries, (rows[9][2] if len(rows) > 10 else None)

    def history(
        self, project: str, artifact: str, *, before: int | None = None
    ) -> tuple[tuple[ArtifactRevision, ...], int | None]:
        """At most twenty revisions of one artifact, the newest first, tombstones and
        revisions whose bytes were not kept included, and the next page's ``before``
        (``None`` at the end): the artifact's history (RA-37)."""
        self._scope(project)
        _IDENTIFIER.validate_python(artifact)
        if before is not None and (type(before) is not int or before < 1):
            raise DocumentError(INVALID_REQUEST, "invalid revision cursor")
        if self.documents.control.missing:
            raise DocumentError(NOT_FOUND, "no artifact inventory")
        with self.documents.control.read() as tx:
            db = tx.sql
            if (
                db.execute(
                    "SELECT 1 FROM artifact_objects WHERE project=? AND id=?", (project, artifact)
                ).fetchone()
                is None
            ):
                raise DocumentError(NOT_FOUND, "no such artifact in project")
            rows = db.execute(
                "SELECT number FROM artifact_revisions WHERE project=? AND artifact=? "
                "AND number<? ORDER BY number DESC LIMIT 21",
                (project, artifact, before if before is not None else MAX_COUNTER + 1),
            ).fetchall()
            entries = tuple(self._revision(db, project, artifact, row[0]) for row in rows[:20])
            return entries, (entries[-1].reference.revision if len(rows) > 20 else None)

    def results(self, project: str, artifacts: Sequence[str]) -> set[str]:
        """Which of ``artifacts`` are results: published or declared (RA-37), with new
        bytes or the head's (RA-9)."""
        self._scope(project)
        if not artifacts or self.documents.control.missing:
            return set()
        with self.documents.control.read() as tx:
            marks = ",".join("?" * len(artifacts))
            rows = tx.sql.execute(
                f"SELECT id FROM artifact_objects WHERE project=? AND id IN ({marks}) AND "  # noqa: S608
                + _result("artifact_objects"),
                (project, *artifacts, project),
            ).fetchall()
        return {row[0] for row in rows}

    def events(self, project: str, *, after: int = 0) -> ArtifactEventPage:
        """Bounded immutable event pages, without guessing execution lineage."""
        self._scope(project)
        if type(after) is not int or not 0 <= after <= MAX_COUNTER:
            raise DocumentError(INVALID_REQUEST, "invalid artifact event cursor")
        if self.documents.control.missing:
            return ArtifactEventPage(entries=(), next_after=after)
        with self.documents.control.read() as tx:
            db = tx.sql
            rows = db.execute(
                "SELECT seq,record FROM artifact_events "
                "WHERE project=? AND seq>? ORDER BY seq LIMIT 10",
                (project, after),
            ).fetchall()
            events = tuple(ArtifactEvent.model_validate_json(record) for _, record in rows)
            if any(
                event.project_id != project or event.seq != row[0]
                for event, row in zip(events, rows, strict=True)
            ):
                raise DocumentError(INTERNAL, "stored artifact event identity differs")
            return ArtifactEventPage(entries=events, next_after=events[-1].seq if events else after)


def scoped_path(path: str, session: str) -> str:
    """The artifact path of a path as a session's tools name it: ``shared/…`` as it is,
    any other in the session's own area. A path in a session's area as the project's
    listing names it, ``sessions/<session>/…``, is taken as it is: an agent gives back
    the path ``find_artifacts`` showed it (lab 39)."""
    checked = _checked(path)
    return checked if checked.startswith("sessions/") else _logical(checked, session)


def _checked(path: str) -> str:
    try:
        return artifact_path(path)
    except ValueError:
        raise DocumentError(INVALID_REQUEST, "invalid artifact path") from None


def _logical(path: str, session: str) -> str:
    """The artifact path of a workspace path: ``shared/…`` as it is, any other in its session."""
    return path if path.startswith("shared/") else f"sessions/{session}/{path}"


def _not_kept(revision: ArtifactRevision) -> str:
    """Why a revision's bytes were not kept, in words."""
    note = revision.content_note
    return NOT_KEPT.get(note, "the store did not keep them") if note else "they were not kept"


def live_holder(
    db: sqlite3.Connection, project: str, actor: str, holder: str, now: datetime
) -> bool:
    """Whether the run ``holder`` still holds session ``actor``'s run lease, renewed within
    ``LEASE_SECONDS``: the transfer it holds a reservation for may still be in progress."""
    if not holder:
        return False
    found = db.execute(
        "SELECT 1 FROM run_leases WHERE project_id=? AND session_id=? AND run=? AND renewed_at>?",
        (project, actor, holder, now.timestamp() - LEASE_SECONDS),
    ).fetchone()
    return found is not None


def stale_transfer(
    db: sqlite3.Connection,
    project: str,
    actor: str,
    holder: str,
    operation: str,
    created: str,
    now: datetime,
) -> bool:
    """Whether an active reservation will not free by itself, so that retrying will not
    help until it is released: one made before its owner was recorded, or one whose run is
    gone, however long a transfer takes; one made with no run holding its session's lease
    by its age (``HELD_SECONDS``)."""
    if not operation:
        return True
    if holder:
        return not live_holder(db, project, actor, holder, now)
    at = _moment(created)
    return at is None or (now - at).total_seconds() >= HELD_SECONDS


def _quota_advice(retry: bool) -> str:
    """Whether retrying a transfer the retention quota refused can help: once the
    transfers in progress finish, it may, though they may commit new bytes rather than
    free any."""
    if retry:
        return "they are in progress: retrying may help once they finish"
    return "retrying will not help until an operator frees space or raises the quota"


def _whose(project: str | None) -> str:
    return f"of project {project}" if project else "of all projects"


def _moment(text: str) -> datetime | None:
    """When a reservation was made; ``None`` for one that kept no time."""
    try:
        return datetime.fromisoformat(text) if text else None
    except ValueError:
        return None
