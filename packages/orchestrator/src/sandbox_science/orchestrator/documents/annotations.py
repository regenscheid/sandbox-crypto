# SPDX-License-Identifier: MIT
"""Append-only document annotations and durable, scoped user work requests."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal

from pydantic import Field, TypeAdapter, ValidationError

from sandbox_science.contracts import Identifier, new_id
from sandbox_science.contracts.model import Contract
from sandbox_science.orchestrator.continuity.holds import (
    DISCARDED,
    RELEASED_FOR,
    RESEARCH_OFFER,
    RUNNING,
    STOP_HELD,
    USER_STOP,
    Release,
    live_roots,
    next_root,
    resumable,
    running_text,
    stop_tree,
    tree_live,
)
from sandbox_science.orchestrator.continuity.outage import UNAVAILABLE
from sandbox_science.orchestrator.control import Receipts, Tx
from sandbox_science.orchestrator.control.notices import LeasedNotices, NoticeTable
from sandbox_science.orchestrator.projects import ProjectError, recorded, run_id_of

from . import comment_bodies
from .agent_text import agent_text
from .blocks import check_text
from .errors import CONFLICT, INVALID_REQUEST, NOT_FOUND, POLICY_DENIED, DocumentError
from .identity import Mapped, compare, increasing
from .models import Author, DocumentInfo
from .operations import unlay
from .store import DocumentStore

# SQLite payloads are heterogeneous JSON, validated at the mutation boundary.
Json = dict[str, Any]
ID = Annotated[str, Field(pattern=r"^b[0-9]{1,9}$")]
THREAD: Final = re.compile(r"ann-[0-9a-f]{24}")
_RECEIPTS: Final = Receipts("comment", "operation ID already names another annotation change")
REQUESTS: Final = NoticeTable(
    "annotation_requests",
    "project_id",
    "session_id",
    "{0}request_id",
    ("request_id",),
    ("request_id",),
)
"""Where the user's work requests are leased to the addressed session's runs."""


_RELEASED_FOR: Final = RELEASED_FOR
_RESEARCH_OFFER: Final = RESEARCH_OFFER
_STOP_HELD: Final = STOP_HELD
_DISCARDED: Final = DISCARDED
_CONSUMED: Final = (
    "SELECT 1 FROM response_receipts r WHERE r.project={0}.project_id "
    "AND r.session={0}.session_id AND r.source='requests' AND r.notice={0}.request_id"
)
"""A model response consumed the request ``{0}``: reconciliation delivers it."""


def _requests_of(lease_seconds: float, now: float, *, only: bool) -> str:
    """The common table expressions of the session's open work requests and what holds
    them, read once per query and bounded by the session (the named parameters
    ``:project`` and ``:session``, and, with ``only``, ``:ids``, a JSON list of the
    requests to read): ``open``, its requests no run answered or delivered; ``live``, the
    roots of its research a run of which holds the session's lease
    (``continuity.holds.live_roots``); ``offers``, the runs of research work each was
    offered, and whether that attempt has ended (``continuity.holds.ended``); ``marks``,
    the user's holds, Send agains and Discards of them; ``consumed``, those a model response
    consumed, which reconciliation delivers."""
    ids = " AND request_id IN (SELECT value FROM json_each(:ids))" if only else ""
    return (
        "WITH open(request_id,thread_id,entry_id,place) AS MATERIALIZED (SELECT request_id,"  # noqa: S608 - fixed fragments
        "thread_id,entry_id,rowid FROM annotation_requests WHERE project_id=:project "
        f"AND session_id=:session AND state!='responded' AND delivered_run IS NULL{ids}), "
        f"live(root) AS MATERIALIZED ({live_roots(':project', ':session', lease_seconds, now)}), "
        f"following(root) AS MATERIALIZED (SELECT {next_root(':project', ':session')}), "
        # The session's offers of requests, read once, in their table's order.
        "offers(request,work,ended) AS MATERIALIZED (SELECT m.value,a.work,"
        "(a.outcome IS NOT NULL OR w.root NOT IN (SELECT root FROM live)) "
        "FROM run_members m CROSS JOIN research_attempts a ON a.project=m.project "
        "AND a.session=m.session AND a.run=m.run CROSS JOIN research_work w "
        "ON w.project=a.project AND w.session=a.session AND w.work=a.work "
        "WHERE m.project=:project AND m.session=:session AND m.collection='offered:requests' "
        "AND m.value IN (SELECT request_id FROM open)), "
        "marks(kind,request,work) AS MATERIALIZED (SELECT kind,identity,work "
        "FROM research_observations WHERE project=:project AND session=:session "
        "AND kind IN ('request_held','request_released','request_discarded') "
        "AND identity IN (SELECT request_id FROM open)), "
        "consumed(request) AS MATERIALIZED (SELECT notice FROM response_receipts "
        "WHERE project=:project AND session=:session AND source='requests' "
        "AND notice IN (SELECT request_id FROM open)) "
    )


def _held_requests(lease_seconds: float, now: float, *, only: bool) -> str:
    """The session's held work requests, as ``HeldRequest`` reads them, then the work
    each is held for, its root and the request's place: offered to a run of research work
    whose attempt has ended and that did not complete, or held by the user's Stop, and
    offered to no run that has not ended. The parameters are ``_requests_of``'s, and
    ``:user_stop``, ``:unavailable_glob`` and ``:unavailable`` for the reason."""
    return (
        _requests_of(lease_seconds, now, only=only)  # noqa: S608 - fixed fragments
        + "SELECT DISTINCT o.request_id,o.thread_id,t.document_id,e.body,e.created_at,w.work,"  # noqa: S608 - fixed fragments
        "w.root,CASE WHEN w.state IN ('completed','stopped') THEN :user_stop "
        "WHEN w.reason GLOB :unavailable_glob THEN :unavailable ELSE 'interrupted' END,"
        "CASE WHEN o.request_id IN (SELECT request FROM consumed) THEN NULL "
        "WHEN w.state IN ('completed','stopped') THEN 'send_again' "
        f"WHEN {resumable('w', '(SELECT root FROM following)')} THEN 'tree_resume' "
        "ELSE 'stops_research' END,o.place "
        # In this order: each open request's holds, then each hold's work by its key.
        "FROM open o CROSS JOIN (SELECT request,work FROM offers WHERE ended UNION "
        "SELECT request,work FROM marks WHERE kind='request_held') k "
        "ON k.request=o.request_id CROSS JOIN research_work w ON w.project=:project "
        "AND w.session=:session AND w.work=k.work "
        "JOIN annotation_threads t ON t.thread_id=o.thread_id "
        "JOIN annotation_entries e ON e.entry_id=o.entry_id WHERE w.state!='completed' "
        "AND NOT EXISTS (SELECT 1 FROM marks r WHERE r.kind='request_released' "
        "AND r.request=o.request_id AND r.work=w.work) AND NOT EXISTS (SELECT 1 FROM marks d "
        "WHERE d.kind='request_discarded' AND d.request=o.request_id) "
        "AND NOT EXISTS (SELECT 1 FROM offers f WHERE f.request=o.request_id AND NOT f.ended) "
        "ORDER BY o.place"
    )


def _lease_seconds() -> float:
    """How long a run lease lives unrenewed (``runstate.LEASE_SECONDS``)."""
    # Imported here: the run state imports this package.
    from sandbox_science.orchestrator.runstate import LEASE_SECONDS

    return LEASE_SECONDS


class HeldRequest(Contract):
    """A work request addressed to the session's main agent that a run of research work
    was offered and did not answer before that run ended, or that the user's Stop held as
    it waited: held for the user, as a held chat message is (RS-6b, RS-12; the owner's
    decision of 2026-12-15). ``release`` says what sends it again, as
    ``ChatMessage.release`` does; none for one a response consumed, which reconciliation
    delivers."""

    request_id: str
    thread_id: str
    document_id: str
    text: str
    """The comment, the user's own words."""
    created_at: float
    reason: str
    """Why it is held: ``user_stop``, ``model_unavailable`` or ``interrupted``."""
    release: Release | None
    root: str | None = None
    """The root of the unfinished research it is held for, which its Send again or Discard
    stops (``stops_research``) for every item held for it; none once that research has
    stopped."""


class SettledRequest(Contract):
    """A held work request the user sent again (``resend``) or discarded."""

    request_id: str
    action: Literal["resend", "discard"]


class AnchorInput(Contract):
    revision: int = Field(ge=1, le=999999999, strict=True)
    block: ID
    math: Annotated[str, Field(pattern=r"^m[0-9]{1,9}$")] | None = None
    start: int | None = Field(default=None, ge=0, strict=True)
    end: int | None = Field(default=None, ge=1, strict=True)


class CreateComment(Contract):
    action: Literal["create"]
    anchor: AnchorInput
    body: str = Field(min_length=1, max_length=8192)
    addressed_to: Identifier | None = None
    operation_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class ReplyComment(Contract):
    action: Literal["reply", "edit"]
    thread: str = Field(pattern=r"^ann-[0-9a-f]{24}$")
    expected: int = Field(ge=1, le=999999999, strict=True)
    body: str = Field(min_length=1, max_length=8192)
    addressed_to: Identifier | None = None
    revision: int | None = Field(default=None, ge=1, strict=True)
    request_id: str | None = Field(default=None, pattern=r"^req-[0-9a-f]{24}$")
    operation_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class ResolveComment(Contract):
    action: Literal["resolve", "reopen"]
    thread: str = Field(pattern=r"^ann-[0-9a-f]{24}$")
    expected: int = Field(ge=1, le=999999999, strict=True)
    operation_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class EditBody(Contract):
    action: Literal["edit_body"]
    thread: str = Field(pattern=r"^ann-[0-9a-f]{24}$")
    expected: int = Field(ge=1, le=999999999, strict=True)
    entry: str = Field(pattern=r"^cmt-[0-9a-f]{24}$")
    base: int = Field(ge=0, le=999999999, strict=True)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    body: str = Field(max_length=8192)
    operation_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


CHANGE: Final = TypeAdapter(
    Annotated[
        CreateComment | ReplyComment | ResolveComment | EditBody, Field(discriminator="action")
    ]
)


def _body(value: object) -> str:
    """A change's comment text: empty for a resolve or reopen."""
    return value.body if isinstance(value, (CreateComment, ReplyComment, EditBody)) else ""


def _thread_id(value: object, label: str) -> None:
    if not isinstance(value, str) or THREAD.fullmatch(value) is None:
        raise DocumentError(INVALID_REQUEST, f"invalid {label}")


def dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def own_text(mapped: Mapped, index: int) -> str:
    block = mapped.parsed.blocks[index]
    return unlay(block.text, block.continuation)


def anchor(mapped: Mapped, value: AnchorInput) -> Json:
    index = mapped.index(value.block)
    if index is None:
        raise DocumentError(INVALID_REQUEST, "the anchored revision has no such block")
    text = own_text(mapped, index)
    quote = text
    kind = "block"
    if value.math is not None:
        span = mapped.span_index(value.math)
        if span is None or mapped.parsed.spans[span].block != index:
            raise DocumentError(INVALID_REQUEST, "the formula must belong to the anchored block")
        if value.start is not None or value.end is not None:
            raise DocumentError(INVALID_REQUEST, "a math anchor cannot also name a text range")
        quote = unlay(mapped.parsed.spans[span].tex, mapped.parsed.blocks[index].continuation)
        kind = "math"
    elif value.start is not None or value.end is not None:
        if value.start is None or value.end is None or not value.start < value.end <= len(text):
            raise DocumentError(INVALID_REQUEST, "a range must lie inside the anchored block")
        if value.end - value.start > 2048:
            raise DocumentError(INVALID_REQUEST, "a range quote holds at most 2048 characters")
        quote = text[value.start : value.end]
        kind = "range"
    return {
        **value.model_dump(mode="json"),
        "kind": kind,
        "quote": quote[:2048],
        "quote_truncated": len(quote) > 2048,
        "sha256": digest(quote),
        "block_sha256": digest(text),
        "before": text[max(0, (value.start or 0) - 128) : value.start or 0],
        "after": text[value.end or len(text) : (value.end or len(text)) + 128],
    }


def attachment(original: Mapped, current: Mapped, saved: Json) -> Json:
    block = str(saved["block"])
    index = current.index(block)
    if index is None:
        return {"status": "orphaned", "quote": saved["quote"], "current": None}
    text = own_text(current, index)
    position: Json = {}
    if saved["kind"] == "math":
        span = current.span_index(str(saved["math"]))
        if span is None or current.parsed.spans[span].block != index:
            return {"status": "orphaned", "quote": saved["quote"], "current": None}
        text = unlay(current.parsed.spans[span].tex, current.parsed.blocks[index].continuation)
        old_span = original.span_index(str(saved["math"]))
        same = (
            digest(text) == saved["sha256"]
            and old_span is not None
            and original.parsed.spans[old_span].kind == current.parsed.spans[span].kind
        )
    elif saved["kind"] == "range":
        quote = str(saved["quote"])
        matches: list[int] = []
        start = text.find(quote)
        while start >= 0 and len(matches) < 2:
            matches.append(start)
            start = text.find(quote, start + 1)
        same = digest(text) == saved["block_sha256"] or len(matches) == 1
        if same:
            at = matches[0] if len(matches) == 1 else int(saved["start"])
            position = {"start": at, "end": at + len(quote)}
    else:
        same = digest(text) == saved["sha256"]
    positions = {b: i for i, b in enumerate(original.block_ids)}
    ordered = increasing(
        [(i, positions[b]) for i, b in enumerate(current.block_ids) if b in positions]
    )
    old_index = original.index(block)
    moved = block not in {current.block_ids[i] for i, _ in ordered} or (
        old_index is not None and original.parent_id(old_index) != current.parent_id(index)
    )
    return {
        "status": ("moved" if moved else "current") if same else "stale",
        "quote": saved["quote"],
        "current": text[:2048],
        **position,
    }


def scope_report(before: Mapped | None, after: Mapped, saved: Json, revision: int) -> Json:
    """Prove which changes stay inside the anchor; uncertain changes are disclosed.

    Compare immutable parent/revision source outside the anchored region. Container
    ancestors count as inside only when masking the region makes their bytes equal.
    Range replacements count as inside only when the original prefix and suffix agree.
    This is bounded linear work in two revisions, outside any write transaction.
    """
    changes = compare(before, after) if before is not None else None
    changed = (
        [b for b, state in changes.blocks.items() if state != "kept"]
        if changes
        else list(after.block_ids)
    )
    if before is None:
        return {
            "revision": revision,
            "changed_blocks": changed,
            "outside_anchor": changed,
            "anchor": {k: saved[k] for k in ("block", "math", "start", "end")},
        }
    block = str(saved["block"])
    old_index, new_index = before.index(block), after.index(block)
    region: list[tuple[int, int]] = []
    if old_index is not None and new_index is not None:
        old_block, new_block = before.parsed.blocks[old_index], after.parsed.blocks[new_index]
        if saved["kind"] == "block":
            region = [(old_block.start, old_block.end), (new_block.start, new_block.end)]
        elif saved["kind"] == "math":
            old_span, new_span = (
                before.span_index(str(saved["math"])),
                after.span_index(str(saved["math"])),
            )
            if old_span is not None and new_span is not None:
                spans = [before.parsed.spans[old_span], after.parsed.spans[new_span]]
                if all(
                    span.open_start is not None and span.close_end is not None for span in spans
                ):
                    region = [
                        (span.open_start, span.close_end)
                        for span in spans
                        if span.open_start is not None and span.close_end is not None
                    ]
        else:
            # Range offsets are in the block's unlaid text. In nested multiline
            # containers we cannot prove raw-source offsets without a provenance map.
            # Disclose those changes conservatively instead of hiding them.
            old_text, new_text = own_text(before, old_index), own_text(after, new_index)
            quote = str(saved["quote"])
            at = old_text.find(quote)
            if (
                at >= 0
                and old_text.count(quote) == 1
                and not old_block.continuation
                and not new_block.continuation
            ):
                prefix, suffix = old_text[:at], old_text[at + len(quote) :]
                if (
                    new_text.startswith(prefix)
                    and new_text.endswith(suffix)
                    and len(new_text) >= len(prefix) + len(suffix)
                ):
                    region = [
                        (old_block.start + at, old_block.start + at + len(quote)),
                        (new_block.start + len(prefix), new_block.end - len(suffix)),
                    ]
    inside: set[str] = set()
    old_indices = {b: i for i, b in enumerate(before.block_ids)}
    new_indices = {b: i for i, b in enumerate(after.block_ids)}
    if saved["kind"] == "block":
        old_allowed: set[str] = {block} if old_index is not None else set()
        new_allowed: set[str] = {block} if new_index is not None else set()
        if old_index is not None:
            old_allowed.update(before.block_ids[i] for i in before.parsed.descendants(old_index))
        if new_index is not None:
            new_allowed.update(after.block_ids[i] for i in after.parsed.descendants(new_index))
        for b in changed:
            if (
                (b in old_allowed and b in new_allowed)
                or (b in old_allowed and b not in new_indices)
                or (b in new_allowed and b not in old_indices)
            ):
                inside.add(b)
    if region and old_index is not None and new_index is not None:
        for b in changed:
            if b in inside:
                continue
            old_i, new_i = old_indices.get(b), new_indices.get(b)
            if old_i is None or new_i is None:
                continue
            masked: list[str] = []
            for mapped, i, (start, end) in zip(
                (before, after), (old_i, new_i), region, strict=True
            ):
                item = mapped.parsed.blocks[i]
                if not item.start <= start <= end <= item.end:
                    break
                masked.append(
                    mapped.parsed.text[item.start : start]
                    + "\0ANCHOR\0"
                    + mapped.parsed.text[end : item.end]
                )
            if len(masked) == 2 and masked[0] == masked[1]:
                inside.add(b)
    return {
        "revision": revision,
        "changed_blocks": changed,
        "outside_anchor": [b for b in changed if b not in inside],
        "anchor": {k: saved[k] for k in ("block", "math", "start", "end")},
    }


@dataclass(frozen=True, slots=True)
class _Prepared:
    """What a comment change works out before it takes the write lock."""

    document: str
    fingerprint: str
    body: str
    addressed: str | None
    anchor: Json | None = None
    """A new thread's anchor."""
    body_entry: str | None = None
    """The comment whose body an edit changes."""
    body_parent: Json | None = None
    """That body as the edit read it."""
    body_change: comment_bodies.PreparedBody | None = None
    report: Json | None = None
    """A reply's scope report on the revision it names."""


Change = CreateComment | ReplyComment | ResolveComment | EditBody


class Annotations:
    """Logical annotation store sharing DocumentStore's connection and transactions."""

    def __init__(self, store: DocumentStore, *, clock: Callable[[], float] = time.time) -> None:
        self.store, self.clock = store, clock
        self.leases = LeasedNotices(store.control, REQUESTS, clock)

    @staticmethod
    def _replay(
        db: sqlite3.Connection, project: str, author: Author, operation: str, fingerprint: str
    ) -> Json | None:
        """The first result of a change made under ``operation``, if it was made."""
        found = _RECEIPTS.find(db, project, author.actor, operation, fingerprint)
        return None if found is None else {**found, "replayed": True}

    def _thread(
        self, db: sqlite3.Connection, document: str, thread: str, before: int | None = None
    ) -> Json:
        row = db.execute(
            (
                "SELECT anchor,opener,created_at FROM annotation_threads WHERE "
                "document_id=? AND thread_id=?"
            ),
            (document, thread),
        ).fetchone()
        if row is None:
            raise DocumentError(NOT_FOUND, "no such document thread")
        head = db.execute(
            "SELECT max(number) FROM annotation_entries WHERE thread_id=?", (thread,)
        ).fetchone()[0]
        entries: list[Json] = []
        entry_bytes = 0
        for e in db.execute(
            "SELECT entry_id,number,kind,author,body,payload,created_at "
            "FROM annotation_entries WHERE thread_id=? AND number<? "
            "ORDER BY number DESC LIMIT 50",
            (thread, before or head + 1),
        ):
            payload = json.loads(e[5])
            for field in ("changed_blocks", "outside_anchor"):
                if field in payload:
                    payload[field + "_total"] = len(payload[field])
                    payload[field + "_truncated"] = len(payload[field]) > 100
                    payload[field] = payload[field][:100]
            entry = {
                "entry_id": e[0],
                "number": e[1],
                "kind": e[2],
                "author": json.loads(e[3]),
                "body": e[4],
                "payload": payload,
                "created_at": e[6],
            }
            if e[2] in ("create", "reply"):
                try:
                    source = comment_bodies.current(db, e[0], full=False, allow_legacy=True)
                    entry["body_source"] = {
                        k: source[k]
                        for k in (
                            "entry_id",
                            "revision",
                            "sha256",
                            "author",
                            "original_author",
                            "body",
                        )
                    }
                    if "held" in source:
                        entry["body_source"]["held"] = source["held"]
                except DocumentError as error:
                    entry["body_source"] = {"entry_id": e[0], "held": error.message}
            size = len(dump(entry).encode())
            if entries and entry_bytes + size > 256 * 1024:
                break
            if size > 256 * 1024:
                raise DocumentError(INVALID_REQUEST, "entry exceeds the response bound")
            entries.append(entry)
            entry_bytes += size
        entries.reverse()
        decision = db.execute(
            (
                "SELECT kind FROM annotation_entries WHERE thread_id=? AND kind "
                "IN ('resolve','reopen') ORDER BY number DESC LIMIT 1"
            ),
            (thread,),
        ).fetchone()
        status = "resolved" if decision and decision[0] == "resolve" else "open"
        rows = db.execute(
            "SELECT request_id,session_id,entry_id,state,delivered_run,responded_entry,"
            "project_id FROM annotation_requests WHERE thread_id=? ORDER BY rowid DESC LIMIT 50",
            (thread,),
        ).fetchall()
        # What holds a request for the user, as its session's chat lists it (RS-6b, RS-12).
        holds = {
            request: hold
            for project, session in sorted({(r[6], r[1]) for r in rows if r[3] != "responded"})
            for request, hold in self.holds(
                db, project, session, [r[0] for r in rows if (r[6], r[1]) == (project, session)]
            ).items()
        }
        requests = [
            {
                "request_id": r[0],
                "session_id": r[1],
                "entry_id": r[2],
                "state": r[3],
                "delivered_run": r[4],
                "responded_entry": r[5],
                "hold": holds.get(r[0]) if r[3] != "responded" and r[4] is None else None,
            }
            for r in rows
        ]
        return {
            "thread_id": thread,
            "anchor": json.loads(row[0]),
            "opener": json.loads(row[1]),
            "created_at": row[2],
            "revision": head,
            "entries_before": entries[0]["number"]
            if entries and entries[0]["number"] > 1
            else None,
            "status": status,
            "entries": entries,
            "requests": requests,
        }

    def list(
        self,
        project: str,
        reference: str,
        *,
        revision: int | None = None,
        after: str | None = None,
        limit: int = 10,
    ) -> Json:
        if type(limit) is not int or not 1 <= limit <= 20:
            raise DocumentError(INVALID_REQUEST, "annotation limit is 1 to 20")
        if after is not None:
            _thread_id(after, "annotation cursor")
        if revision is not None and (type(revision) is not int or not 1 <= revision <= 999999999):
            raise DocumentError(INVALID_REQUEST, "invalid document revision")
        info = self.store.document(project, reference)
        current = self.store.mapped(project, info.document_id, revision or info.head)
        with self.store.control.read() as tx:
            db = tx.sql
            start = 0
            if after is not None:
                row = db.execute(
                    "SELECT rowid FROM annotation_threads WHERE document_id=? AND thread_id=?",
                    (info.document_id, after),
                ).fetchone()
                if row is None:
                    raise DocumentError(NOT_FOUND, "no such annotation cursor")
                start = row[0]
            ids = [
                r[0]
                for r in db.execute(
                    (
                        "SELECT thread_id FROM annotation_threads WHERE document_id=? AND "
                        "rowid>? ORDER BY rowid LIMIT ?"
                    ),
                    (info.document_id, start, limit + 1),
                )
            ]
        shown: list[Json] = []
        cursor = ids[limit - 1] if len(ids) > limit else None
        previous = after
        size = len(dump({"threads": [], "next_after": "ann-" + "f" * 24}).encode())
        for thread_id in ids[:limit]:
            with self.store.control.read() as tx:
                db = tx.sql
                thread = self._thread(db, info.document_id, thread_id)
            saved = thread["anchor"]
            if saved["revision"] > (revision or info.head):
                previous = thread_id
                continue
            original = (
                current
                if saved["revision"] == (revision or info.head)
                else self.store.mapped(project, info.document_id, saved["revision"])
            )
            thread["attachment"] = attachment(original, current, saved)
            thread["view_revision"] = revision or info.head
            added = len(dump(thread).encode()) + 1
            if size + added > 1024 * 1024:
                # Do not advance past the unseen thread. Its entry page is bounded,
                # so it always fits as the first result of the next page.
                cursor = previous
                break
            shown.append(thread)
            size += added
            previous = thread_id
        return {"threads": shown, "next_after": cursor}

    def read_thread(
        self, project: str, reference: str, thread: str, before: int | None = None
    ) -> Json:
        _thread_id(thread, "thread ID")
        if before is not None and (type(before) is not int or not 1 <= before <= 999999999):
            raise DocumentError(INVALID_REQUEST, "invalid entry cursor")
        info = self.store.document(project, reference)
        current = self.store.mapped(project, info.document_id, info.head)
        with self.store.control.read() as tx:
            db = tx.sql
            found = self._thread(db, info.document_id, thread, before)
        original = self.store.mapped(project, info.document_id, found["anchor"]["revision"])
        found["attachment"] = attachment(original, current, found["anchor"])
        found["view_revision"] = info.head
        return found

    def body(self, project: str, reference: str, entry: object) -> Json:
        if not isinstance(entry, str) or re.fullmatch(r"cmt-[0-9a-f]{24}", entry) is None:
            raise DocumentError(INVALID_REQUEST, "invalid original comment entry")
        info = self.store.document(project, reference)
        with self.store.control.read() as tx:
            db = tx.sql
            if (
                db.execute(
                    "SELECT 1 FROM annotation_entries e JOIN annotation_threads t USING(thread_id) "
                    "WHERE t.document_id=? AND e.entry_id=?",
                    (info.document_id, entry),
                ).fetchone()
                is None
            ):
                raise DocumentError(NOT_FOUND, "no such scoped comment body")
            value = comment_bodies.current(db, entry, full=False, allow_legacy=True)
            value["expected"] = db.execute(
                "SELECT max(number) FROM annotation_entries WHERE thread_id=?",
                (value["thread"],),
            ).fetchone()[0]
        return value

    def change(self, project: str, reference: str, raw: object, author: Author) -> Json:
        """Create, reply to, edit, resolve or reopen a comment, in four steps: check the
        request, work out the change outside the write lock, then (unless the operation
        ID was used already) apply it and record its event and receipt in one change."""
        value = self._parse(raw, author)
        prepared = self._prepare(project, reference, value, author)
        if isinstance(prepared, dict):
            return prepared  # the operation ID was used already
        with self.store.control.write() as tx:
            db = tx.sql
            replay = self._replay(db, project, author, value.operation_id, prepared.fingerprint)
            if replay is not None:
                return replay
            return self._apply(db, project, value, author, prepared)

    def _parse(self, raw: object, author: Author) -> Change:
        """The change, with its author and body checked."""
        try:
            value = CHANGE.validate_python(raw)
        except ValidationError:
            raise DocumentError(INVALID_REQUEST, "invalid annotation change") from None
        if author.kind not in ("user", "agent"):
            raise DocumentError(POLICY_DENIED, "only users and agent runs comment")
        if len(author.model_dump_json().encode()) > 8192:
            raise DocumentError(INVALID_REQUEST, "comment author provenance exceeds its bound")
        body = _body(value)
        if author.kind == "agent" and body:
            body = agent_text(body, "the comment")  # threat model, A3
            value = value.model_copy(update={"body": body})
        check_text(body)
        if any(ord(char) < 32 and char not in "\n\r\t" for char in body):
            raise DocumentError(
                INVALID_REQUEST, "comment text contains an unsupported control character"
            )
        if len(body.encode()) > 16384:
            raise DocumentError(INVALID_REQUEST, "a comment holds at most 16 KiB of UTF-8")
        return value

    def _prepare(
        self, project: str, reference: str, value: Change, author: Author
    ) -> _Prepared | Json:
        """Work out the change outside the write lock: the addressed session, a new
        thread's anchor, an edited body's parent and new revision, and a reply's scope
        report. A change already made under its operation ID returns its receipt."""
        addressed = value.addressed_to if isinstance(value, (CreateComment, ReplyComment)) else None
        if addressed is not None:
            try:
                sessions = recorded(self.store.path.parent, project).sessions
            except ProjectError:
                raise DocumentError(NOT_FOUND, "no such addressed project session") from None
            if addressed not in sessions:
                raise DocumentError(NOT_FOUND, "no such addressed project session")
        anchored = (
            anchor(self.store.mapped(project, reference, value.anchor.revision), value.anchor)
            if isinstance(value, CreateComment)
            else None
        )
        info = self.store.document(project, reference)
        fingerprint = digest(dump([info.document_id, value.model_dump(mode="json")]))
        with self.store.control.read() as tx:
            replay = self._replay(tx.sql, project, author, value.operation_id, fingerprint)
            if replay is not None:
                return replay
        body_entry, body_parent = (
            self._body_parent(info.document_id, value, author)
            if isinstance(value, EditBody)
            or (isinstance(value, ReplyComment) and value.action == "edit")
            else (None, None)
        )
        body = _body(value)
        return _Prepared(
            document=info.document_id,
            fingerprint=fingerprint,
            body=body,
            addressed=addressed,
            anchor=anchored,
            body_entry=body_entry,
            body_parent=body_parent,
            body_change=comment_bodies.prepare(body, author, body_parent)
            if isinstance(value, (CreateComment, EditBody, ReplyComment))
            else None,
            report=self._scope_report(project, info.document_id, value, author)
            if isinstance(value, ReplyComment) and value.revision is not None
            else None,
        )

    def _body_parent(
        self, document: str, value: ReplyComment | EditBody, author: Author
    ) -> tuple[str, Json]:
        """The comment whose body an edit changes, and that body, which the edit's
        base must match and its author may edit."""
        with self.store.control.read() as tx:
            db = tx.sql
            if (
                db.execute(
                    "SELECT 1 FROM annotation_threads WHERE document_id=? AND thread_id=?",
                    (document, value.thread),
                ).fetchone()
                is None
            ):
                raise DocumentError(NOT_FOUND, "no such scoped comment thread")
            if isinstance(value, EditBody):
                entry = value.entry
            else:
                original = db.execute(
                    "SELECT entry_id FROM annotation_entries WHERE thread_id=? AND number=1",
                    (value.thread,),
                ).fetchone()
                if original is None:
                    raise DocumentError(NOT_FOUND, "no such original comment body")
                entry = original[0]
            parent = comment_bodies.current(db, entry, allow_legacy=True)
        if parent["thread"] != value.thread:
            raise DocumentError(NOT_FOUND, "the body belongs to another thread")
        if isinstance(value, EditBody) and (value.base, value.sha256) != (
            parent["revision"],
            parent["sha256"],
        ):
            raise DocumentError(CONFLICT, "the comment body changed; retain and review your draft")
        comment_bodies.authority(Author.model_validate(parent["original_author"]), parent, author)
        return entry, parent

    def _scope_report(
        self, project: str, document: str, value: ReplyComment, author: Author
    ) -> Json:
        """How the revision a reply names changed the thread's anchor; an agent names
        only a revision its own run made."""
        assert value.revision is not None  # noqa: S101 - the caller checked
        revised = self.store.revision(project, document, value.revision)
        if author.kind == "agent" and (
            revised.info.author.kind != "agent"
            or revised.info.author.run_id != author.run_id
            or revised.info.author.session_id != author.session_id
            or revised.info.author.role != author.role
        ):
            raise DocumentError(POLICY_DENIED, "name a revision this run made")
        thread = self.read_thread(project, document, value.thread)
        after = self.store.mapped(project, document, value.revision)
        before = (
            self.store.mapped(project, document, revised.info.parent)
            if revised.info.parent
            else None
        )
        return scope_report(before, after, thread["anchor"], value.revision)

    def _apply(
        self,
        db: sqlite3.Connection,
        project: str,
        value: Change,
        author: Author,
        prepared: _Prepared,
    ) -> Json:
        """The change in the open write: the thread, the entry, the body revision and
        the request, then its event and receipt."""
        found = self.store.find(db, project, prepared.document)
        payload: Json = {}
        if isinstance(value, CreateComment):
            thread_id = new_id("ann")
            assert prepared.anchor is not None  # noqa: S101 - prepared for a new thread
            db.execute(
                "INSERT INTO annotation_threads VALUES(?,?,?,?,?)",
                (
                    thread_id,
                    prepared.document,
                    dump(prepared.anchor),
                    author.model_dump_json(),
                    self.clock(),
                ),
            )
            number, kind = 1, "create"
        else:
            thread_id = value.thread
            number, kind = self._continue(db, prepared.document, value, author)
            payload.update(prepared.report or {})
            if isinstance(value, EditBody):
                payload.update(
                    entry=value.entry,
                    base=value.base,
                    sha256=value.sha256,
                    body_revision=value.base + 1,
                )
        if prepared.addressed is not None:
            payload["addressed_to"] = prepared.addressed
        entry_id = new_id("cmt")
        answered = value.request_id if isinstance(value, ReplyComment) else None
        if answered is not None:
            self._check_answer(db, project, answered, thread_id, author)
            payload["request_id"] = answered
        if prepared.body_parent is not None:
            latest = comment_bodies.current(
                db, prepared.body_entry or "", full=False, allow_legacy=True
            )
            if (latest["revision"], latest["sha256"]) != (
                prepared.body_parent["revision"],
                prepared.body_parent["sha256"],
            ):
                raise DocumentError(CONFLICT, "the comment body changed during preparation")
        db.execute(
            "INSERT INTO annotation_entries VALUES(?,?,?,?,?,?,?,?)",
            (
                entry_id,
                thread_id,
                number,
                kind,
                author.model_dump_json(),
                prepared.body,
                dump(payload),
                self.clock(),
            ),
        )
        if prepared.body_change is not None:
            comment_bodies.commit(
                db,
                prepared.body_entry or entry_id,
                entry_id,
                prepared.document,
                project,
                author,
                prepared.body_change,
            )
        request_id = None
        if prepared.addressed is not None and author.kind == "user":
            request_id = new_id("req")
            db.execute(
                "INSERT INTO annotation_requests(request_id,project_id,session_id,thread_id,"
                "entry_id,state) VALUES(?,?,?,?,?,'queued')",
                (request_id, project, prepared.addressed, thread_id, entry_id),
            )
        if answered is not None:
            db.execute(
                "UPDATE annotation_requests SET state='responded',responded_entry=? "
                "WHERE request_id=?",
                (entry_id, answered),
            )
        result = {
            "thread_id": thread_id,
            "entry_id": entry_id,
            "revision": number,
            "request_id": request_id,
            "outcome": kind,
        }
        self._record(db, project, found, author, value.operation_id, prepared.fingerprint, result)
        return result

    def _continue(
        self,
        db: sqlite3.Connection,
        document: str,
        value: ReplyComment | ResolveComment | EditBody,
        author: Author,
    ) -> tuple[int, str]:
        """The next entry's number and kind in an existing thread, whose revision the
        change must name; only its opener (or the user) resolves it, and only its
        opener edits the opening comment."""
        thread = self._thread(db, document, value.thread)
        if value.expected != thread["revision"]:
            raise DocumentError(
                CONFLICT,
                "the thread changed; read it before replying",
                {"current": thread["revision"]},
            )
        if isinstance(value, ResolveComment) or value.action == "edit":
            opener = Author.model_validate(thread["opener"])
            own = opener.actor == author.actor and opener.role == author.role
            if author.kind != "user" and not own:
                raise DocumentError(
                    POLICY_DENIED, "agents resolve or edit only threads they opened"
                )
            if value.action == "edit" and not own:
                raise DocumentError(POLICY_DENIED, "edit only your own opening comment")
        return thread["revision"] + 1, value.action

    def _check_answer(
        self, db: sqlite3.Connection, project: str, request: str, thread: str, author: Author
    ) -> None:
        """Only the addressed session's main agent answers a request, in its thread, and
        not one that waits for the user or that the user discarded: a run answers a held
        request only once it is offered it again (RS-6b, RS-12)."""
        found = db.execute(
            "SELECT session_id,thread_id FROM annotation_requests WHERE "
            "project_id=? AND request_id=?",
            (project, request),
        ).fetchone()
        if author.kind != "agent" or author.role != "main" or found != (author.session_id, thread):
            raise DocumentError(
                POLICY_DENIED, "only the addressed session's main agent answers this request"
            )
        hold = self.holds(db, project, str(found[0]), [request]).get(request)
        if hold == "discarded":
            raise DocumentError(POLICY_DENIED, "the user discarded this request: answer none")
        if hold == "held":
            raise DocumentError(
                POLICY_DENIED,
                "this request waits for the user to send it again: it is not this run's to answer",
            )

    def _record(
        self,
        db: sqlite3.Connection,
        project: str,
        found: DocumentInfo,
        author: Author,
        operation: str,
        fingerprint: str,
        result: Json,
    ) -> None:
        """The change's event and the receipt its operation ID replays."""
        self.store.record_event(
            db,
            "annotation.created" if result["revision"] == 1 else "annotation.changed",
            found,
            author,
            {**result, "author": author.model_dump(mode="json"), "action": result["outcome"]},
        )
        _RECEIPTS.record(db, project, author.actor, operation, fingerprint, result)

    def pending(
        self, project: str, session: str, run: str, *, seen: set[str], max_chars: int = 20000
    ) -> list[Json]:
        """Lease a bounded batch; acknowledge only after the enclosing run is durable."""

        self.reconcile_receipts(project, session)
        attempt = self._attempt(project, session, run)

        def notice(row: tuple[Any, ...]) -> Json:
            request_id, thread_id, document, body, saved, head = row
            found: Json = {
                "request_id": request_id,
                "thread_id": thread_id,
                "document_id": document,
                "request_text": body,
                "untrusted_context": {"anchor": json.loads(saved), "thread_revision": head},
            }
            if len(dump(found)) + 2 > max_chars:
                # Quoted document data can expand when JSON-escaped. Keep the
                # complete user request and immutable, retrievable anchor identity.
                found["untrusted_context"]["anchor"] = {
                    k: found["untrusted_context"]["anchor"][k]
                    for k in ("revision", "block", "math", "start", "end")
                }
                found["untrusted_context"]["context_omitted"] = True
            return found

        def retain(tx: Tx, offered: Sequence[Json]) -> None:
            # Original-work provenance and its transient lease commit together.
            tx.sql.executemany(
                "INSERT OR IGNORE INTO run_members SELECT project,session,run,'offered:requests',? "
                "FROM research_attempts WHERE project=? AND session=? AND run=?",
                [(item["request_id"], project, session, attempt or "") for item in offered],
            )

        return self.leases.offer(
            run,
            seen,
            batch=100,
            max_chars=max_chars,
            select=(
                "SELECT n.request_id,n.thread_id,t.document_id,e.body,t.anchor,"  # noqa: S608
                "(SELECT max(number) FROM annotation_entries WHERE thread_id=t.thread_id) "
                "FROM annotation_requests n JOIN annotation_threads t USING(thread_id) "
                "JOIN annotation_entries e ON e.entry_id=n.entry_id "
                "WHERE n.project_id=? AND n.session_id=? AND n.state!='responded' "
                "AND NOT EXISTS (" + _RESEARCH_OFFER.format("n") + " AND NOT EXISTS "
                "(SELECT 1 FROM research_attempts target WHERE target.project=a.project "
                "AND target.session=a.session AND target.run=? AND target.work=a.work)) "
                "AND NOT EXISTS (" + _STOP_HELD.format("n") + ") "
                "AND NOT EXISTS (" + _DISCARDED.format("n") + ") "
                "AND {leased} ORDER BY n.rowid LIMIT ?"
            ),
            parameters=(project, session, attempt or ""),
            project=notice,
            on_offer=retain,
        )

    def _attempt(self, project: str, session: str, run: str) -> str | None:
        # A caller-supplied short ID may be reused across distinct full run names.
        from sandbox_science.orchestrator.continuity.records import CURRENT

        owner = CURRENT.get()
        if (
            owner is not None
            and (owner.project, owner.session) == (project, session)
            and run_id_of(owner.run) == run
        ):
            return owner.run
        with self.store.control.read() as tx:
            row = tx.sql.execute(
                "SELECT run FROM run_leases WHERE project_id=? AND session_id=?",
                (project, session),
            ).fetchone()
        return str(row[0]) if row is not None and run_id_of(row[0]) == run else None

    def delivered_texts(self, project: str, session: str, run: str) -> list[tuple[float, str, str]]:
        """The requests ``run`` delivered, in the order they were written: each comment's
        time, in seconds since the epoch, its document and its text, as ``pending``
        offered it (run-service spec RS-10)."""
        with self.store.control.read() as tx:
            rows = tx.sql.execute(
                "SELECT e.created_at,t.document_id,e.body FROM annotation_requests n "
                "JOIN annotation_threads t USING(thread_id) "
                "JOIN annotation_entries e ON e.entry_id=n.entry_id "
                "WHERE n.project_id=? AND n.session_id=? AND n.delivered_run=? "
                "ORDER BY e.created_at,n.rowid",
                (project, session, run),
            ).fetchall()
        return [(float(at), str(document), str(body)) for at, document, body in rows]

    def reconcile_receipts(self, project: str, session: str) -> None:
        """A committed response still consumes a request after its transient lease ends."""
        with self.store.control.write() as tx:
            tx.sql.execute(
                "UPDATE annotation_requests AS n SET state=CASE WHEN state='queued' "
                "THEN 'delivered' ELSE state END,delivered_at=?,claimed_run=NULL,claim_until=NULL,"
                "delivered_run=(SELECT substr(r.run,instr(r.run,'-')+1) FROM response_receipts r "
                "WHERE r.project=n.project_id AND r.session=n.session_id AND r.source='requests' "
                "AND r.notice=n.request_id ORDER BY r.run LIMIT 1) "
                "WHERE n.project_id=? AND n.session_id=? AND n.delivered_run IS NULL "
                "AND n.state!='responded' AND EXISTS (SELECT 1 FROM response_receipts r "
                "WHERE r.project=n.project_id AND r.session=n.session_id AND r.source='requests' "
                "AND r.notice=n.request_id)",
                (self.clock(), project, session),
            )

    def waiting(self, scope: tuple[str, str] | None = None) -> list[tuple[str, str, str]]:
        """The requests that wait for a run, oldest first, as (project, session, request
        ID), in every session or in ``scope``'s alone: not answered, delivered by no saved
        run, and held by no run. A waiting request starts a run for its session, as a
        queued message does, and ends a job wait (run-service spec RS-6, RS-7)."""
        where, parameters = "", tuple[str, ...]()
        if scope is not None:
            where, parameters = "AND project_id=? AND session_id=? ", scope
        with self.store.control.read() as tx:
            rows = tx.sql.execute(
                "SELECT project_id,session_id,request_id FROM annotation_requests "  # noqa: S608
                "WHERE state!='responded' AND delivered_run IS NULL "
                f"AND (claimed_run IS NULL OR claim_until<=?) {where}"
                "AND NOT EXISTS (" + _RESEARCH_OFFER.format("annotation_requests") + ") "
                "AND NOT EXISTS (" + _STOP_HELD.format("annotation_requests") + ") "
                "AND NOT EXISTS (" + _DISCARDED.format("annotation_requests") + ") "
                "ORDER BY rowid",
                (self.clock(), *parameters),
            ).fetchall()
        return [(project, session, request) for project, session, request in rows]

    def _held(
        self,
        db: sqlite3.Connection,
        project: str,
        session: str,
        requests: Sequence[str] | None = None,
    ) -> list[tuple[Any, ...]]:
        """The session's held work requests (``_held_requests``), or, given ``requests``,
        those of them."""
        return db.execute(
            _held_requests(_lease_seconds(), self.clock(), only=requests is not None),
            {
                "project": project,
                "session": session,
                "ids": json.dumps(sorted(set(requests or ()))),
                "user_stop": USER_STOP,
                "unavailable_glob": f"{UNAVAILABLE}:*",
                "unavailable": UNAVAILABLE,
            },
        ).fetchall()

    def _offered_live(
        self, db: sqlite3.Connection, project: str, session: str, request: str
    ) -> bool:
        """Whether a run of research work that has not ended was offered ``request``: that
        run may still answer it."""
        return (
            db.execute(
                _requests_of(_lease_seconds(), self.clock(), only=True)  # noqa: S608 - fixed fragments
                + "SELECT 1 FROM offers WHERE request=:request AND NOT ended",
                {
                    "project": project,
                    "session": session,
                    "ids": json.dumps([request]),
                    "request": request,
                },
            ).fetchone()
            is not None
        )

    def held(self, project: str, session: str) -> list[HeldRequest]:
        """The session's work requests held for the user, oldest first: those a run of
        research work that did not complete was offered and did not answer before it
        ended, and those the user's Stop held as they waited, until the user sends them
        again or discards them (RS-6b, RS-12). One a run that has not ended was offered is
        not held: that run may still answer it. One held for more than one work is listed
        once, with what sends it again from all of them: none for one a response
        consumed, then the Resume of its tree, then a Send again that stops research, then
        a plain Send again."""
        with self.store.control.read() as tx:
            rows = self._held(tx.sql, project, session)
        found: dict[str, HeldRequest] = {}
        for row in rows:
            held = _held_request(row)
            known = found.get(held.request_id)
            if known is None or _FIRST[held.release] < _FIRST[known.release]:
                found[held.request_id] = held
        return list(found.values())

    def settle(
        self, project: str, session: str, request_id: str, action: Literal["resend", "discard"]
    ) -> SettledRequest:
        """The user's Send again (``resend``) or Discard of a held work request that the
        session's Resume would not send now: sent again, it may be offered to any run, and
        starts one by itself as a new request does; discarded, nothing offers it again,
        and no run answers it. The unfinished research it was offered to is stopped in the
        same write, so that no later Resume asks it again (``stops_research``). Refused,
        a conflict: one the Resume sends (``tree_resume``); one a run that has not ended
        was offered, or whose research runs now (``running``); and one a response
        consumed, which is delivered instead. Asked again, the answer is the same."""
        self.reconcile_receipts(project, session)
        now = self.clock()
        lease_seconds = _lease_seconds()
        kind = "request_released" if action == "resend" else "request_discarded"
        with self.store.control.write() as tx:
            db = tx.sql
            found = db.execute(
                "SELECT state,delivered_run FROM annotation_requests WHERE request_id=? "
                "AND project_id=? AND session_id=?",
                (request_id, project, session),
            ).fetchone()
            if found is None:
                raise DocumentError(
                    NOT_FOUND, f"session {session!r} has no work request {request_id!r}"
                )
            rows = self._held(db, project, session, [request_id])
            if not rows:
                done = db.execute(
                    "SELECT 1 FROM research_observations WHERE project=? AND session=? "
                    "AND kind=? AND identity=?",
                    (project, session, kind, request_id),
                ).fetchone()
                if done is not None:
                    return SettledRequest(request_id=request_id, action=action)
                state = (
                    "delivered"
                    if found[1] is not None
                    else RUNNING
                    if self._offered_live(db, project, session, request_id)
                    else str(found[0])
                )
                raise DocumentError(
                    CONFLICT,
                    running_text(db, lease_seconds, now)
                    if state == RUNNING
                    else f"work request {request_id!r} is not held",
                    {"reason": state},
                )
            if any(row[8] is None for row in rows):
                raise DocumentError(
                    CONFLICT, f"work request {request_id!r} was answered", {"reason": "delivered"}
                )
            if any(row[8] == "tree_resume" for row in rows):
                raise DocumentError(
                    CONFLICT,
                    "Resume sends this request: it continues the research it was offered to",
                    {"reason": "tree_resume"},
                )
            roots = sorted({str(row[6]) for row in rows if row[8] == "stops_research"})
            if any(tree_live(db, project, session, root, lease_seconds, now) for root in roots):
                raise DocumentError(
                    CONFLICT, running_text(db, lease_seconds, now), {"reason": RUNNING}
                )
            for root in roots:
                stop_tree(db, project, session, root, _iso(now))
            db.executemany(
                "INSERT OR IGNORE INTO research_observations VALUES (?,?,?,?,?,?,?)",
                [
                    (project, session, work, kind, request_id, now, json.dumps({"action": action}))
                    for work in sorted({str(row[5]) for row in rows})
                ],
            )
        return SettledRequest(request_id=request_id, action=action)

    def resume(self, project: str, session: str) -> int:
        """The session's Resume where no research tree waits for one: send again every held
        work request that no unfinished research was offered, as ``RunState.resume`` queues
        held messages; how many. Unfinished work's wait for the Resume of their tree, and
        one a response consumed is delivered instead."""
        now = self.clock()
        with self.store.control.write() as tx:
            rows = self._held(tx.sql, project, session)
            kept = {row[0] for row in rows if row[8] != "send_again"}
            released = [row for row in rows if row[0] not in kept]
            tx.sql.executemany(
                "INSERT OR IGNORE INTO research_observations VALUES "
                "(?,?,?,'request_released',?,?,?)",
                [
                    (project, session, row[5], row[0], now, json.dumps({"action": "resume"}))
                    for row in released
                ],
            )
        return len({row[0] for row in released})

    def holds(
        self, db: sqlite3.Connection, project: str, session: str, requests: Sequence[str]
    ) -> dict[str, str]:
        """In a transaction, what holds each of ``requests``, of the session's work
        requests, that waits for the user now (``held``) or that the user discarded
        (``discarded``), by request ID: no run answers these but one they are offered to
        (RS-6b, RS-12). Bounded by the requests asked about, as a thread lists them."""
        if not requests:
            return {}
        ids = json.dumps(sorted(set(requests)))
        found = {str(row[0]): "held" for row in self._held(db, project, session, requests)}
        for (request,) in db.execute(
            "SELECT identity FROM research_observations WHERE project=? AND session=? "
            "AND kind='request_discarded' AND identity IN (SELECT value FROM json_each(?))",
            (project, session, ids),
        ):
            found[str(request)] = "discarded"
        return found

    def consumed(self) -> list[tuple[str, str]]:
        """Every session with a work request a model response consumed that is not yet
        delivered, as (project, session): ``reconcile_receipts`` delivers it, which the run
        service does at its looks, so that reading the chat never has to."""
        with self.store.control.read() as tx:
            rows = tx.sql.execute(
                "SELECT DISTINCT n.project_id,n.session_id FROM annotation_requests n "  # noqa: S608 - fixed fragments
                "WHERE n.state!='responded' AND n.delivered_run IS NULL "
                f"AND EXISTS ({_CONSUMED.format('n')}) ORDER BY 1,2"
            ).fetchall()
        return [(str(project), str(session)) for project, session in rows]

    def released(self) -> set[str]:
        """The work requests the user sent again that still wait for a run: whatever an
        earlier run's end held of them in a service's memory, they start one by themselves,
        as a new request does."""
        with self.store.control.read() as tx:
            # From the few open requests, each checked by its session's observations.
            rows = tx.sql.execute(
                "SELECT n.request_id FROM annotation_requests n WHERE n.state!='responded' "
                "AND n.delivered_run IS NULL AND EXISTS (SELECT 1 FROM research_observations o "
                "WHERE o.project=n.project_id AND o.session=n.session_id "
                "AND o.kind='request_released' AND o.identity=n.request_id)"
            ).fetchall()
        return {str(row[0]) for row in rows}

    def claimed(self, project: str, session: str, run: str) -> list[str]:
        """The requests ``run`` was offered and no saved run delivered, its lease expired
        or not: those of a run that died (RS-12)."""
        with self.store.control.read() as tx:
            rows = tx.sql.execute(
                "SELECT request_id FROM annotation_requests WHERE project_id=? AND "
                "session_id=? AND claimed_run=? AND delivered_run IS NULL "
                "AND state!='responded' ORDER BY rowid",
                (project, session, run),
            ).fetchall()
        return [request for (request,) in rows]

    def renew(self, project: str, session: str, run: str) -> None:
        self.leases.renew(project, session, run)

    def release(
        self, project: str, session: str, run: str, *, keep: set[str] | None = None
    ) -> None:
        self.leases.release(project, session, run, keep)

    def acknowledge(self, project: str, session: str, run: str, requests: list[str]) -> None:
        with self.store.control.write() as tx:
            self.leases.acknowledge(
                tx.sql,
                project,
                session,
                run,
                requests,
                also="state=CASE WHEN state='queued' THEN 'delivered' ELSE state END,"
                "delivered_at=?,",
                parameters=(self.clock(),),
            )


_FIRST: Final[dict[Release | None, int]] = {
    None: 0,
    "tree_resume": 1,
    "stops_research": 2,
    "send_again": 3,
}
"""Which release of a request held for more than one work ``HeldRequest`` names."""


def _held_request(row: tuple[Any, ...]) -> HeldRequest:
    """A row of ``_held_requests`` as the user's listing shows it."""
    release = row[8]
    return HeldRequest(
        request_id=row[0],
        thread_id=row[1],
        document_id=row[2],
        text=row[3],
        created_at=row[4],
        reason=row[7],
        release=release,
        root=row[6] if release in ("tree_resume", "stops_research") else None,
    )


def _iso(seconds: float) -> str:
    """A time in seconds since the epoch, as the chat's records write their times."""
    return datetime.fromtimestamp(seconds, UTC).isoformat()
