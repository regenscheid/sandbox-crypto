# SPDX-License-Identifier: MIT
"""Durable review windows and immutable evidence in the shared control store.

No read follows a mutable worker path. Executions/transcript entries are copied as bounded
observations; document reads pin immutable revision numbers and verify their hashes.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Final, Literal, NamedTuple, cast

from pydantic import ValidationError

from sandbox_science.contracts import new_id
from sandbox_science.contracts.artifact_inventory import ArtifactRevisionRef
from sandbox_science.orchestrator import jsontext
from sandbox_science.orchestrator.artifacts import ArtifactInventory
from sandbox_science.orchestrator.control import EventLog
from sandbox_science.orchestrator.control.feeds import FeedCursor
from sandbox_science.orchestrator.documents import DocumentStore
from sandbox_science.orchestrator.documents.errors import (
    CONFLICT,
    INVALID_REQUEST,
    NOT_FOUND,
    POLICY_DENIED,
    DocumentError,
)
from sandbox_science.orchestrator.documents.project_macros import response_view
from sandbox_science.orchestrator.pricing import CostSource, source_of
from sandbox_science.orchestrator.projects import ProjectError, recorded, stored_project
from sandbox_science.orchestrator.session_plans import SessionPlans

from . import snapshot_reads
from .actions import Earlier, plan_item
from .models import (
    DISPATCH_CALLS,
    FINAL_CITED_ENTRIES,
    FINAL_FEED_BYTES,
    FINAL_FEED_ITEMS,
    FINAL_RECHECK_CALLS,
    FINAL_RECHECK_SECONDS,
    FINAL_REVIEW_CALLS,
    FINAL_REVIEW_SECONDS,
    FINAL_REVIEW_TOKENS,
    RECHECK_ATTEMPTS,
    REVIEW_CALLS_CEILING,
    REVIEW_CHARS_CEILING,
    REVIEW_SECONDS_CEILING,
    WINDOW_GROWTH,
    ReviewConfig,
    ReviewOutcome,
    ReviewType,
    Scope,
)
from .prompt_bundle import (
    MAX_PROVENANCE_BYTES,
    ProvenanceRead,
    ReviewerProvenance,
    encode_provenance,
)
from .response_bodies import pin as response_pin
from .rubric import RUBRIC_VERSION

# Keep the facade's existing limit and JSON imports available to its callers.
from .snapshot import ITEM_OVERHEAD as ITEM_OVERHEAD
from .snapshot import MAX_ITEM_BYTES as MAX_ITEM_BYTES
from .snapshot import MAX_SNAPSHOT_BYTES as MAX_SNAPSHOT_BYTES
from .snapshot import MAX_SNAPSHOT_FINDINGS as MAX_SNAPSHOT_FINDINGS
from .snapshot import MAX_SNAPSHOT_ITEMS as MAX_SNAPSHOT_ITEMS
from .snapshot import PRIOR_BYTES as PRIOR_BYTES
from .snapshot import PRIOR_ITEMS as PRIOR_ITEMS
from .snapshot import (
    EvidenceGrant,
    EvidenceItem,
    FindingGroup,
    SnapshotInputs,
    SnapshotLimits,
    SnapshotPlan,
    SnapshotPlanner,
    SnapshotWindow,
)
from .values import RECEIPTS as RECEIPTS
from .values import Json as Json
from .values import agent_text as agent_text
from .values import digest as digest
from .values import dump as dump
from .values import identifier as identifier
from .values import stored_json as stored_json
from .values import text as text


def _reported_cost(cost: object) -> bool:
    """Whether ``cost`` is one the gateway could report: none, or a finite amount, not
    negative."""
    return cost is None or (
        type(cost) in (int, float) and math.isfinite(cast(float, cost)) and cast(float, cost) >= 0
    )


MANIFEST_PAGE: Final = 50
"""The most items one manifest page lists."""
CONFIRMATION_ATTEMPTS: Final = RECHECK_ATTEMPTS
"""Failed or dropped re-checks of the same targets before they are given up (CR-42)."""
LEASE_SECONDS: Final = 120
FAILURE_COOLDOWN_SECONDS: Final = 300
"""Minimum wait between attempts after repeated reviewer failures."""


DOCUMENT_FEED: Final = FeedCursor("document")
"""How far each session's reviewer has read the project's document events."""
FeedKind = Literal[
    "transcript",
    "execution",
    "document",
    "artifact",
    "ledger",
    "source",
    "action",
    "delegation",
    "unobserved",
]
"""The kinds of item a live run's observation copies into the review feed; ``unobserved``
is the marker of one it could not copy (CR-50)."""
REQUEST_PAGE: Final = 50
"""The most of the user's entries one listing of ``read_request`` gives."""
UNREVIEWED_SHOWN: Final = 16
"""The most unreviewed ranges a summary or a final review's record lists."""
_HANDLE: Final = re.compile(r"(?<![\w-])(?:REF|[ICRADT])-[1-9][0-9]{0,8}(?![\w-])")
"""A ledger entry's handle as a final answer names it."""
RESERVE_HOLD_SECONDS: Final = 1800
"""How long the calls a waiting re-check is left (``ReviewStore._reserved``) may hold the
session's own work back, from when that work's wait was recorded: half the hour the calls
are counted over. The hour's calls age out within it; a hold that outlasts half of it
means other sessions, or final reviews outside the hourly calls, take calls as fast as
they free, so holding the work longer would starve it without bringing the re-check its
calls sooner. Then one review of the work goes through on its own calls, and the next is
held again (CR-42 as amended)."""
_AUTHOR_WORK: Final = ("checkpoint", "terminal")
"""The kinds of review of the session's work."""
_WAIT_TARGETS: Final = 100
"""The most queued re-checks a recorded re-check wait names (a page of them)."""
_WAITS_READ: Final = 32
"""The most recent re-check waits read to find those still open; each names every re-check
queued when it was recorded, so the latest open one names any that waits."""


def _wait_targets(payload: Json) -> set[tuple[str, int]]:
    """The findings a recorded re-check wait names, each at its revision."""
    found = payload.get("targets")
    named: set[tuple[str, int]] = set()
    for target in cast(list[object], found) if isinstance(found, list) else []:
        if isinstance(target, list) and len(cast(list[object], target)) == 2:
            finding, revision = cast(list[object], target)
            if isinstance(finding, str) and type(revision) is int:
                named.add((finding, revision))
    return named


class _Wait(NamedTuple):
    """A session's recorded wait for the hour's calls (``ReviewStore._waiting``): its
    event, what it recorded, and when, in epoch seconds."""

    seq: int
    payload: Json
    since: float


def final_config(config: ReviewConfig) -> ReviewConfig:
    """The settings a final review runs with: its own calls, tokens, time and window
    (CR-48), the operator's token cap, when lower, kept."""
    tokens = FINAL_REVIEW_TOKENS
    if config.token_budget is not None:
        tokens = min(tokens, config.token_budget)
    return config.model_copy(
        update={
            "max_turns": FINAL_REVIEW_CALLS,
            "token_budget": tokens,
            "time_seconds": float(FINAL_REVIEW_SECONDS),
            "max_feed_items": FINAL_FEED_ITEMS,
            "max_feed_bytes": FINAL_FEED_BYTES,
        }
    )


def window_config(config: ReviewConfig, backlog: int, calls: int | None = None) -> ReviewConfig:
    """The settings a checkpoint runs with when ``backlog`` new items wait after the
    watermark (CR-49): its window grows to hold them, up to ``WINDOW_GROWTH`` times its
    configured ``max_feed_items``, and its calls, time, context, bytes and any token cap
    grow in proportion, each within its ceiling; a backlog that fits the configured
    window changes nothing. Given the ``calls`` left in the project's hour, it grows only
    as far as they cover (CR-31 as amended)."""
    base = config.max_feed_items
    items = min(backlog, base * WINDOW_GROWTH, _FEED_ITEMS_BOUND)
    if calls is not None:
        items = min(items, calls * base // config.max_turns)
    if items <= base:
        return config
    scale = items / base
    update: dict[str, object] = {
        "max_feed_items": items,
        "max_feed_bytes": min(8 * 1024 * 1024, math.ceil(config.max_feed_bytes * scale)),
        "max_turns": max(
            config.max_turns, min(REVIEW_CALLS_CEILING, math.ceil(config.max_turns * scale))
        ),
        "time_seconds": max(
            config.time_seconds, min(REVIEW_SECONDS_CEILING, config.time_seconds * scale)
        ),
        "max_input_chars": max(
            config.max_input_chars,
            min(REVIEW_CHARS_CEILING, math.ceil(config.max_input_chars * scale)),
        ),
    }
    if config.token_budget is not None:
        update["token_budget"] = max(
            config.token_budget, min(4_000_000, math.ceil(config.token_budget * scale))
        )
    # Validated as the runner will load it, so a grown window never stores what it refuses.
    return ReviewConfig.model_validate({**config.model_dump(), **update})


def window_calls(config: ReviewConfig, items: int, kind: ReviewType = "checkpoint") -> int:
    """The calls a review of ``kind`` holding ``items`` new items needs left in the
    project's hour to start (CR-31 as amended): an author-work review its calls scaled to
    its items as a grown window's are (``window_config``), at least ``DISPATCH_CALLS``; a
    re-check, which holds no new item and may use every call it is given, its call limit
    (CR-42 as amended); neither more than its own call limit or the hour's."""
    if kind == "confirmation":
        return min(config.max_turns, config.calls_per_hour)
    scaled = math.ceil(config.max_turns * items / config.max_feed_items)
    return min(max(DISPATCH_CALLS, scaled), config.max_turns, config.calls_per_hour)


def _window_estimate(
    db: sqlite3.Connection, project: str, session: str, config: ReviewConfig
) -> int:
    """The new items after the watermark an author-work review's configured window would
    hold, at most: a failed window's shrunk as its retry shrinks it."""
    window = snapshot_reads.dispatch_window(db, project, session)
    (waiting,) = snapshot_reads.items_in(db, project, session, [(window.watermark + 1, window.end)])
    shrink = 4 ** min(window.failures, 2)
    return min(waiting, max(1, config.max_feed_items // shrink))


def _field_bound(name: str) -> int:
    """The upper bound ``ReviewConfig`` gives a field."""
    for rule in ReviewConfig.model_fields[name].metadata:
        bound = getattr(rule, "le", None)
        if isinstance(bound, int):
            return bound
    raise AssertionError(f"{name} has no upper bound")  # pragma: no cover


_FEED_ITEMS_BOUND: Final = _field_bound("max_feed_items")
"""The most items a window may hold, as the review's settings bound it."""


def recheck_config(config: ReviewConfig) -> ReviewConfig:
    """The settings of the one re-check after a final review's answering turn (CR-48):
    ``FINAL_RECHECK_CALLS`` calls in ``FINAL_RECHECK_SECONDS``, outside the hourly calls."""
    return config.model_copy(
        update={"max_turns": FINAL_RECHECK_CALLS, "time_seconds": float(FINAL_RECHECK_SECONDS)}
    )


def _recheck_answer(status: str, checked: object, dismissal: str | None) -> str:
    """How a final review's finding ended, for its summary (CR-48): ``resolved``,
    ``unresolved``, ``dismissal_accepted`` or ``dismissal_rejected`` as its re-check, or
    a later review, decided it; ``dismissed`` by the user; ``inconclusive`` when the last
    re-check could not decide; otherwise ``not_rechecked``."""
    if status == "fixed":
        return "resolved"
    if status == "superseded":
        return "unresolved"
    if status == "dismissed":
        found = stored_json(dismissal) if dismissal else {}
        decided = found.get("review")
        if isinstance(decided, dict):
            accepted = cast(Json, decided).get("decision") == "accepted"
            return "dismissal_accepted" if accepted else "dismissal_rejected"
        return "not_rechecked" if found.get("by") == "agent" else "dismissed"
    return "inconclusive" if checked == "inconclusive" else "not_rechecked"


def is_final(run: Json) -> bool:
    """Whether ``run``, a review as ``load_run`` reads it, is a run's final review."""
    classifier = run.get("classifier")
    found: object = json.loads(classifier) if isinstance(classifier, str) else classifier
    return isinstance(found, dict) and cast(Json, found).get("final") is True


def _length(value: object) -> int | None:
    """The length of a revision event's ``structural_added`` list, or None when the event
    has none (an event that is not a revision's)."""
    return len(cast(list[object], value)) if isinstance(value, list) else None


def clipped(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    half = max(0, (limit - 30) // 2)
    return value[:half] + "\n… evidence omitted …\n" + value[-half:]


_FINDING_FIELDS: Final = (
    "finding",
    "severity",
    "category",
    "statement",
    "anchors",
    "remedy",
    "status",
    "revision",
    "reflags",
    "supersedes",
    "recheck",
    "dismissal",
    "session",
)
"""An open finding as a snapshot copies it, with its queued re-check and the author's
dismissal, which the review decides (CR-42, CR-43); all but ``session``, the session it
was raised in, an earlier one for a stale finding's re-check (CR-44)."""


def _archived(items: Sequence[EvidenceItem]) -> Json:
    """The first and last archive positions of the messages a snapshot's transcript
    items copy, when they name them (CR-14 as amended); nothing otherwise."""
    found = [
        cast(Json, stored_json(item.locator).get("archive") or {}).get("position")
        for item in items
        if item.kind == "transcript"
    ]
    positions = [position for position in found if isinstance(position, int)]
    return {"archive": {"from": min(positions), "to": max(positions)}} if positions else {}


def scoped(db: sqlite3.Connection, project: str, session: str) -> None:
    """``ReviewStore.scope``'s check in an open transaction of the control store: the
    project's record is whole and holds the session."""
    try:
        Scope(project_id=project, session_id=session)
    except ValidationError:
        raise DocumentError(INVALID_REQUEST, "invalid review scope") from None
    try:
        found = stored_project(db, project)
    except ProjectError:
        found = None  # a damaged record is no project here either, as ``scope`` says
    if found is None:
        raise DocumentError(NOT_FOUND, "no such review project")
    if session not in found.sessions:
        raise DocumentError(NOT_FOUND, "no such review session")


class ReviewStore:
    """The bounded review repository; DocumentStore initializes the shared database first."""

    def __init__(
        self,
        documents: DocumentStore,
        *,
        clock: Callable[[], float] = time.time,
        artifacts: ArtifactInventory | None = None,
        defaults: ReviewConfig | None = None,
    ) -> None:
        self.documents, self.clock, self.artifacts = documents, clock, artifacts
        self.defaults = defaults or ReviewConfig()
        """The settings of a project that has none of its own: the deployment's, which the
        run service takes from its options."""
        self.review_log = EventLog(documents.control, "review", documents.producer)
        self.finding_log = EventLog(documents.control, "finding", documents.producer)
        if artifacts is None and not documents.control.missing:
            self.artifacts = ArtifactInventory(documents)
        if artifacts is not None and artifacts.documents is not documents:
            raise ValueError("artifact evidence must share the control connection")
        self._plans: SessionPlans | None = None

    def _session_plans(self) -> SessionPlans | None:
        """The session plans a snapshot's plan item reads, made once, since making them
        checks their budgets in a change of their own; None when they cannot be made."""
        if self._plans is None:
            try:
                self._plans = SessionPlans(self.documents)
            except DocumentError:
                return None
        return self._plans

    def scope(self, project: str, session: str) -> None:
        try:
            Scope(project_id=project, session_id=session)
        except ValidationError:
            raise DocumentError(INVALID_REQUEST, "invalid review scope") from None
        try:
            found = recorded(self.documents.path.parent, project)
        except ProjectError:
            raise DocumentError(NOT_FOUND, "no such review project") from None
        if session not in found.sessions:
            raise DocumentError(NOT_FOUND, "no such review session")

    def config(self, project: str) -> tuple[ReviewConfig, str]:
        """The project's effective review settings and their digest: its own, over the
        deployment's (``defaults``) for those it does not set. A row ``configure`` wrote
        sets them all."""
        own = self.project_settings(project)
        value = (
            ReviewConfig.model_validate({**self.defaults.model_dump(), **own})
            if own
            else self.defaults
        )
        return value, digest(value.model_dump_json())

    def project_settings(self, project: str) -> Json:
        """The review settings the project sets itself, as its latest row holds them."""
        if self.documents.control.missing:
            return {}
        with self.documents.control.read() as tx:
            row = tx.sql.execute(
                "SELECT payload FROM review_config WHERE project=? ORDER BY number DESC LIMIT 1",
                (project,),
            ).fetchone()
        return stored_json(row[0]) if row else {}

    def set_project(self, project: str, **settings: object) -> Json:
        """Set some of the project's own review settings, keeping the others it set: those
        it never set follow the deployment's (an operator's ``project review``). Returns
        the project's own settings."""
        try:
            recorded(self.documents.path.parent, project)
        except ProjectError:
            raise DocumentError(NOT_FOUND, "no such review project") from None
        with self.documents.control.write() as tx:
            db = tx.sql
            row = db.execute(
                "SELECT payload,number FROM review_config WHERE project=? "
                "ORDER BY number DESC LIMIT 1",
                (project,),
            ).fetchone()
            own = {**(stored_json(row[0]) if row else {}), **settings}
            try:
                ReviewConfig.model_validate({**self.defaults.model_dump(), **own})
            except ValidationError:
                raise DocumentError(INVALID_REQUEST, "invalid review settings") from None
            db.execute(
                "INSERT INTO review_config VALUES(?,?,?,?)",
                (project, (row[1] if row else 0) + 1, dump(own), self.clock()),
            )
        return own

    def configure(self, project: str, session: str, config: ReviewConfig) -> str:
        self.scope(project, session)
        with self.documents.control.write() as tx:
            db = tx.sql
            number = db.execute(
                "SELECT coalesce(max(number),0)+1 FROM review_config WHERE project=?", (project,)
            ).fetchone()[0]
            db.execute(
                "INSERT INTO review_config VALUES(?,?,?,?)",
                (
                    project,
                    number,
                    config.model_dump_json(),
                    self.clock(),
                ),
            )
        return digest(config.model_dump_json())

    def _window(self, db: sqlite3.Connection, project: str, session: str) -> None:
        db.execute(
            "INSERT OR IGNORE INTO review_windows(project,session) VALUES(?,?)", (project, session)
        )

    def observe(
        self,
        project: str,
        session: str,
        key: str,
        kind: FeedKind,
        locator: Json,
        payload: Json,
        *,
        complete: bool = True,
        characters: int = 0,
        structural: int = 0,
        artifacts: int = 0,
        cells: int = 0,
        effects: bool = False,
    ) -> int:
        """Copy one platform observation. A duplicate source key has one immutable value.
        The scope is checked in the change itself (``scoped``), which needs no connection
        of its own, as every tool call's observation would."""
        with self.documents.control.write() as tx:
            db = tx.sql
            scoped(db, project, session)
            return self.record_observation(
                db,
                project,
                session,
                key,
                kind,
                locator,
                payload,
                complete=complete,
                characters=characters,
                structural=structural,
                artifacts=artifacts,
                cells=cells,
                effects=effects,
            )

    def record_observation(
        self,
        db: sqlite3.Connection,
        project: str,
        session: str,
        key: str,
        kind: str,
        locator: Json,
        payload: Json,
        *,
        complete: bool = True,
        characters: int = 0,
        structural: int = 0,
        artifacts: int = 0,
        cells: int = 0,
        effects: bool = False,
    ) -> int:
        """Insert an immutable observation inside the caller's owned transaction."""
        if (
            not key
            or len(key) > 256
            or any(type(n) is not int or n < 0 for n in (characters, structural, artifacts, cells))
        ):
            raise DocumentError(INVALID_REQUEST, "invalid review observation")
        encoded, location = dump(payload), dump(locator)
        if len(encoded.encode()) > MAX_ITEM_BYTES or len(location.encode()) > 4096:
            raise DocumentError(INVALID_REQUEST, "review observation exceeds its bound")
        sha = digest(encoded)
        self._window(db, project, session)
        previous = db.execute(
            "SELECT seq,sha256 FROM review_feed WHERE project=? AND session=? AND source_key=?",
            (project, session, key),
        ).fetchone()
        if previous:
            if previous[1] != sha:
                raise DocumentError(CONFLICT, "observation key names different evidence")
            return previous[0]
        cursor = db.execute(
            """INSERT INTO review_feed(project,session,source_key,kind,locator,payload,
            sha256,complete,characters,structural,artifacts,cells,effects,created)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                project,
                session,
                key,
                kind,
                location,
                encoded,
                sha,
                int(complete),
                characters,
                structural,
                artifacts,
                cells,
                int(effects),
                self.clock(),
            ),
        )
        assert cursor.lastrowid is not None  # noqa: S101
        return cursor.lastrowid

    def ingest_documents(self, project: str, session: str, *, drain: bool = False) -> Json:
        """Consume bounded pages through a pinned event head, preserving overflow.

        Terminal boundaries drain at most 10,000 events. Any remaining backlog is
        explicit incomplete coverage and is resumed at the next boundary. Each page's
        observations and its cursor commit together.
        """
        self.scope(project, session)
        with self.documents.control.read() as tx:
            target = self.documents.event_log.head(tx.sql, project)
        after, pages = 0, 50 if drain else 1
        # A page another ingestor wrote first does not count: it moved the cursor, so
        # every retry starts further on, and the loop ends at the target at the latest.
        while pages:
            after, rows = self._document_page(project, session, target)
            if not rows:
                break
            observations = [
                (self._document_observation(project, document, number), chars, structural)
                for _seq, document, owner, kind, author, number, chars, structural in rows
                if kind == "document.revision_created"
                and owner == session
                and author in ("agent", "worker")
            ]
            end = rows[-1][0]
            with self.documents.control.write() as tx:
                db = tx.sql
                if not DOCUMENT_FEED.advance(db, project, session, after, end):
                    continue  # another ingestor wrote this page; read on from its cursor
                for (key, locator, payload), chars, structural in observations:
                    self.record_observation(
                        db,
                        project,
                        session,
                        key,
                        "document",
                        locator,
                        payload,
                        characters=chars or 0,
                        structural=structural or 0,
                        effects=True,
                    )
                self._window(db, project, session)
            after, pages = end, pages - 1
            if after >= target:
                break
        return {"cursor": after, "target": target, "complete": after >= target}

    def _document_page(
        self, project: str, session: str, target: int
    ) -> tuple[int, list[tuple[Any, ...]]]:
        """The session's document cursor and the next 200 project events up to ``target``."""
        with self.documents.control.read() as tx:
            db = tx.sql
            after = DOCUMENT_FEED.position(db, project, session)
            events = self.documents.event_log.page(db, project, after, 200, through=target)
        return after, [
            (
                event.seq,
                event.subject,
                event.session,
                event.kind,
                event.payload.get("author_kind"),
                event.payload.get("revision"),
                event.payload.get("agent_characters"),
                _length(event.payload.get("structural_added")),
            )
            for event in events
        ]

    def _document_observation(
        self, project: str, document: str, number: int
    ) -> tuple[str, Json, Json]:
        """The source key, locator and payload of an agent's document revision."""
        from .actions import changed_blocks

        revision = self.documents.revision(project, document, number)
        common = {"document": document, "revision": number, "sha256": revision.info.sha256}
        return (
            f"document:{document}:{number}",
            {**common, "run": revision.info.author.run_id},
            {
                **common,
                "author": revision.info.author.model_dump(mode="json"),
                "reason": revision.info.reason,
                "tombstone": revision.info.tombstone,
                "blocks": changed_blocks(self.documents, project, document, number),
            },
        )

    def run_effects(self, project: str, session: str, run: str) -> bool:
        """Derive effects from durable run-attributed observations, not callbacks: an
        observation of the run's with effects, a call of its that changed something (an
        ``action``: a delegation or its acceptance, a ledger or document change), or its
        delegated runs' work, observed for it (``for_run``)."""
        self.scope(project, session)
        with self.documents.control.read() as tx:
            db = tx.sql
            return (
                db.execute(
                    "SELECT 1 FROM review_feed WHERE project=? AND session=? AND (("
                    "(effects=1 OR kind='action') AND json_extract(locator,'$.run')=?) "
                    "OR json_extract(locator,'$.for_run')=?) LIMIT 1",
                    (project, session, run, run),
                ).fetchone()
                is not None
            )

    def finding_states(self, project: str, session: str) -> Json:
        """The session's review findings by status, without math and figure findings
        and suggestions; an open finding at its re-flag bound counts as ``open at bound``."""
        self.scope(project, session)
        with self.documents.control.read() as tx:
            db = tx.sql
            return dict(
                db.execute(
                    "SELECT CASE WHEN status='open' AND at_bound=1 THEN 'open at bound' "
                    "ELSE status END,count(*) FROM review_findings WHERE project=? AND session=? "
                    "AND category NOT IN ('math','figure','handle_citation') "
                    "GROUP BY 1",
                    (project, session),
                )
            )

    def progress(self, project: str, session: str) -> Json:
        self.scope(project, session)
        with self.documents.control.read() as tx:
            db = tx.sql
            row = db.execute(
                "SELECT watermark,retry_end,failures FROM review_windows WHERE project=? "
                "AND session=?",
                (project, session),
            ).fetchone()
            watermark, retry, failures = row if row else (0, None, 0)
            remaining = (
                db.execute(
                    "SELECT 1 FROM review_feed WHERE project=? AND session=? AND seq>? LIMIT 1",
                    (project, session, watermark),
                ).fetchone()
                is not None
            )
            # Work before the watermark that no review covered: a range a checkpoint
            # skipped, a final review's budget left out, or an inconclusive review read.
            ranges = snapshot_reads.reviewed_ranges(db, project, session)
            unrecorded = snapshot_reads.unrecorded_through(db, project, session)
            historical_holes = bool(
                snapshot_reads.uncovered(db, project, session, ranges, unrecorded, watermark)
            )
        return {
            "watermark": watermark,
            "retry_end": retry,
            "failures": failures,
            "remaining": remaining,
            "historical_holes": historical_holes,
        }

    @staticmethod
    def _covered_range(
        db: sqlite3.Connection,
        project: str,
        session: str,
        reviewed: Sequence[tuple[int, int]],
        payload: Json,
    ) -> bool:
        """Whether every feed row of an unreviewed range ``payload`` names is in a range
        a review covered."""
        start, end = payload.get("start"), payload.get("end")
        if not isinstance(start, int) or not isinstance(end, int):
            return False
        return not snapshot_reads.uncovered(db, project, session, reviewed, start - 1, end)

    def answered(self, project: str, session: str, review: str) -> list[str]:
        """The findings of review ``review`` whose fix waits for its re-check: those the
        turn answering a final review claimed fixed (CR-48)."""
        self.scope(project, session)
        with self.documents.control.read() as tx:
            return [
                finding
                for (finding,) in tx.sql.execute(
                    "SELECT finding_id FROM review_findings WHERE review_id=? "
                    "AND recheck IS NOT NULL AND status IN ('open','stale') ORDER BY rowid",
                    (review,),
                )
            ]

    def dismissed(self, project: str, session: str, review: str) -> list[str]:
        """The ``fail`` and ``warn`` findings of review ``review`` that the author
        dismissed and no review has decided yet (CR-43): those the turn answering a final
        review set aside, which its re-check accepts or rejects (CR-48)."""
        self.scope(project, session)
        with self.documents.control.read() as tx:
            return [
                finding
                for (finding,) in tx.sql.execute(
                    "SELECT finding_id FROM review_findings WHERE review_id=? "
                    "AND severity IN ('fail','warn') AND status='dismissed' "
                    "AND json_extract(dismissal,'$.by')='agent' "
                    "AND json_type(dismissal,'$.review') IS 'null' ORDER BY rowid",
                    (review,),
                )
            ]

    def record_unreviewed(
        self, project: str, session: str, start: int, end: int, reason: str, review: str | None
    ) -> None:
        """Record feed positions ``start`` to ``end`` as unreviewed, and why, as the
        session's ``review.unreviewed`` event (CR-48): such as the work of the turn that
        answered a final review."""
        if start > end:
            return
        self.scope(project, session)
        with self.documents.control.write() as tx:
            self.review_log.append(
                tx.sql,
                "review.unreviewed",
                project,
                session,
                review or session,
                {"review": review, "start": start, "end": end, "reason": reason},
                datetime.fromtimestamp(self.clock(), UTC),
            )

    def coverage(self, project: str, session: str) -> Json:
        """The session's review position and coverage (CR-49): the feed position reviewed
        up to (the watermark) and the feed's end; whether the ranges its reviews covered
        reach the end with nothing left between (``complete``); and the ranges left
        unreviewed, the first ``UNREVIEWED_SHOWN``, how many there are and why
        (``unreviewed_reasons``: how many meet each reason recorded), each range with its
        new items and its reasons, a range of no review item (actions and raw sources
        alone) left out; and the session's new items by how they were read (``items``:
        ``reviewed`` whole, ``read_in_part``, ``not_read`` for nothing to read, and the
        files recorded by their hash, ``agent_reads_given`` and ``read_by_reference``, by
        the reviews' records, ``item_readings``), how many no review covered and how many
        predate recorded coverage: the position reviewed up to is no measure of coverage.
        Positions up to
        ``not_recorded_through`` were reviewed before reviews recorded their coverage: their
        coverage is not known, and neither complete nor unreviewed."""
        self.scope(project, session)
        if self.documents.control.missing:
            return {
                "reviewed_through": 0,
                "feed_end": 0,
                "complete": True,
                "unreviewed": [],
                "unreviewed_ranges": 0,
                "unreviewed_reasons": {},
                "items": {
                    "total": 0,
                    "reviewed": 0,
                    "read_in_part": 0,
                    "not_read": 0,
                    "agent_reads_given": 0,
                    "read_by_reference": 0,
                    "unreviewed": 0,
                    "not_recorded": 0,
                },
                "not_recorded_through": None,
            }
        with self.documents.control.read() as tx:
            db = tx.sql
            row = db.execute(
                "SELECT watermark FROM review_windows WHERE project=? AND session=?",
                (project, session),
            ).fetchone()
            (head,) = db.execute(
                "SELECT coalesce(max(seq),0) FROM review_feed WHERE project=? AND session=?",
                (project, session),
            ).fetchone()
            ranges = snapshot_reads.reviewed_ranges(db, project, session)
            unrecorded = snapshot_reads.unrecorded_through(db, project, session)
            found = snapshot_reads.uncovered(db, project, session, ranges, unrecorded, head)
            # A range of actions and raw sources alone holds no review item: not shown as
            # unreviewed work.
            sized = zip(found, snapshot_reads.items_in(db, project, session, found), strict=True)
            kept = [(span, n) for span, n in sized if n]
            left = [span for span, _ in kept]
            counts = [n for _, n in kept]
            reasons = snapshot_reads.unreviewed_reasons(db, project, session, left)
            named = snapshot_reads.range_reasons(db, project, session, left[:UNREVIEWED_SHOWN])
            total = snapshot_reads.backlog(db, project, session, 0)
            earlier = snapshot_reads.items_in(db, project, session, [(1, unrecorded)])[0]
            readings = snapshot_reads.item_readings(db, project, session)
        read = [r for seq, r in readings.items() if seq > unrecorded]
        whole, part, none, agent, hashed = (
            read.count(name)
            for name in ("whole", "partial", "unread", "agent_read", "by_reference")
        )
        return {
            "reviewed_through": row[0] if row else 0,
            "feed_end": head,
            "complete": not left,
            "unreviewed": [
                {"start": a, "end": b, "items": n, "reasons": why}
                for (a, b), n, why in zip(left[:UNREVIEWED_SHOWN], counts, named, strict=False)
            ],
            "unreviewed_ranges": len(left),
            "unreviewed_reasons": reasons,
            "items": {
                "total": total,
                "reviewed": whole,
                "read_in_part": part,
                "not_read": none,
                "agent_reads_given": agent,
                "read_by_reference": hashed,
                "unreviewed": total - whole - part - none - agent - hashed - earlier,
                "not_recorded": earlier,
            },
            "not_recorded_through": unrecorded or None,
        }

    def final_summary(
        self, project: str, session: str, review: str | None, *, answer: str = ""
    ) -> Json:
        """What a run's final review found, for its record and the workspace (CR-48): the
        review and how it ended, whether the session's work is reviewed to its end, the
        open findings by severity, those whose fix waits for its re-check, those whose
        re-check is no longer tried, its tries run out, with how each ended (CR-42 as
        amended), and the session's position and unreviewed ranges (``coverage``)."""
        from .findings import tries_ended

        state = "pending"
        if review is not None:
            state = str(self.run(project, session, review)["state"])
        with self.documents.control.read() as tx:
            db = tx.sql
            rows = db.execute(
                "SELECT severity,count(*) FROM review_findings "
                "WHERE project=? AND session=? AND status='open' "
                "AND category NOT IN ('math','figure','handle_citation') GROUP BY severity",
                (project, session),
            ).fetchall()
            claimed = 0
            ended: list[Json] = []
            for finding, severity, statement, queued in db.execute(
                "SELECT finding_id,severity,statement,recheck FROM review_findings "
                "WHERE project=? AND session=? AND status='open' AND recheck IS NOT NULL "
                "AND category NOT IN ('math','figure','handle_citation') ORDER BY rowid",
                (project, session),
            ):
                tries = tries_ended(db, finding, str(stored_json(queued).get("session") or session))
                if tries is None:
                    claimed += 1
                    continue
                ended.append(
                    {
                        "finding": finding,
                        "severity": severity,
                        "statement": clipped(statement, 256),
                        "ended": [t["ended"] for t in cast(list[Json], tries["tries"])],
                        # The limits other than the hour's that ended them, by name.
                        "limits": sorted(
                            {
                                str(t["limit"])
                                for t in cast(list[Json], tries["tries"])
                                if t["ended"] == "limit" and t.get("limit")
                            }
                        ),
                    }
                )
        coverage = self.coverage(project, session)
        found: list[Json] = []
        if review is not None:
            with self.documents.control.read() as tx:
                for finding, severity, status, latest, dismissal in tx.sql.execute(
                    "SELECT finding_id,severity,status,latest_recheck,dismissal "
                    "FROM review_findings "
                    "WHERE review_id=? AND category NOT IN ('math','figure','handle_citation') "
                    "ORDER BY rowid LIMIT ?",
                    (review, UNREVIEWED_SHOWN),
                ):
                    checked = stored_json(latest).get("answer") if latest else None
                    found.append(
                        {
                            "finding": finding,
                            "severity": severity,
                            "status": status,
                            "recheck": _recheck_answer(status, checked, dismissal),
                        }
                    )
        unread: list[Json] = []
        by_hash: list[Json] = []
        working = 0
        if review is not None:
            with self.documents.control.read() as tx:
                by_hash = self._named_by_hash(tx.sql, review)
                for item in self._named_unread(tx.sql, review):
                    # A deleted working file is nothing to read, not a gap (CR-49 as amended).
                    if self._working_deletion(tx.sql, project, session, item, answer):
                        working += 1
                    else:
                        unread.append(item)
        return {
            "review": review,
            "findings": found,
            "unread": unread,
            "by_hash": by_hash,
            "working_files_deleted": working,
            "outcome": "pending" if state == "running" else state,
            "finished": state not in ("pending", "running", "dropped", "failed"),
            "complete": coverage["complete"],
            "open": {str(severity): int(count) for severity, count in rows},
            # A queued re-check waits for its turn; one whose tries ran out is said apart.
            "fixes_claimed": claimed,
            "rechecks_ended": ended[:UNREVIEWED_SHOWN],
            "rechecks_ended_count": len(ended),
            **coverage,
            # A deleted working file is nothing to read, not an item not read.
            "items": {
                **coverage["items"],
                "not_read": max(0, coverage["items"]["not_read"] - working),
                "working_files_deleted": working,
            },
        }

    @staticmethod
    def _working_deletion(
        db: sqlite3.Connection, project: str, session: str, item: Json, answer: str
    ) -> bool:
        """Whether an unread item is the deletion of a working file, which has nothing to
        read: every recorded revision of the file one the session's main run's commands
        reported (``execution_record``), none published, declared a result or written by a
        delegated run's job; and the file named nowhere that relies on it, by its artifact,
        its path or its name alone: not in any ledger entry's evidence of the project (its
        target, its locator, a quote's text included, or its scope), not in the final answer
        ``answer``, not in a document's latest revision. A file once
        published or cited stays unread, with why."""
        artifact, path = item.get("item"), item.get("path")
        if item.get("kind") != "artifact" or not isinstance(artifact, str):
            return False
        if not isinstance(path, str) or item.get("why") != "the file was deleted":
            return False
        sources = db.execute(
            "SELECT coalesce(json_extract(record,'$.source.kind'),'agent_publication'),"
            "coalesce(json_extract(record,'$.source.role'),'main'),"
            "json_extract(record,'$.source.context.session_id') FROM artifact_events "
            "WHERE project=? AND json_extract(record,'$.revision.artifact_id')=?",
            (project, artifact),
        ).fetchall()
        if not sources or any(
            (kind, role, owner) != ("execution_record", "main", session)
            for kind, role, owner in sources
        ):
            return False
        prefix = f"sessions/{session}/"
        # Its path, its path in the session, or its name alone: an answer that says "the
        # numbers are in results.json" names it, and so does a quote of a command's output
        # in a ledger entry's evidence; a name several deleted files share keeps them all.
        names = {path, path.removeprefix(prefix), path.rsplit("/", 1)[-1]} - {""}
        if any(name in answer for name in names):
            return False
        for name in (artifact, *names):
            if db.execute(
                "SELECT 1 FROM ledger_evidence v JOIN ledger_entries e USING(entry_id) "
                "WHERE e.project=? AND (v.target_id=? OR instr(coalesce(v.locator,''),?)>0 "
                "OR instr(coalesce(v.scope,''),?)>0) LIMIT 1",
                (project, name, name, name),
            ).fetchone():
                return False
        for name in names:
            if db.execute(
                "SELECT 1 FROM documents d JOIN revisions r ON r.document_id=d.document_id "
                "AND r.number=d.head WHERE d.project_id=? AND d.deleted=0 "
                "AND instr(r.text,?)>0 LIMIT 1",
                (project, name),
            ).fetchone():
                return False
        return True

    @staticmethod
    def _named_by_hash(db: sqlite3.Connection, review: str) -> list[Json]:
        """The files ``review``'s coverage names recorded by their hash, their bytes not
        kept (CR-49 as amended), the first ``UNREVIEWED_SHOWN``: each one's path, why its
        bytes were not kept, and whether the review was given the agent's own reads of it
        (``agent_reads_given``) or read it by reference."""
        row = db.execute(
            "SELECT payload FROM review_records WHERE review_id=? AND kind='coverage' "
            "ORDER BY rowid DESC LIMIT 1",
            (review,),
        ).fetchone()
        coverage = stored_json(row[0]) if row else {}
        listed = [
            (evidence, name == "agent_read")
            for name in ("by_reference", "agent_read")
            for evidence in cast(list[str], coverage.get(name) or [])
        ]
        named: list[Json] = []
        for evidence, given in listed[:UNREVIEWED_SHOWN]:
            found = db.execute(
                "SELECT locator,payload FROM review_evidence WHERE evidence_id=?", (evidence,)
            ).fetchone()
            if found is None:
                continue
            artifact = cast(Json, stored_json(found[0]).get("artifact") or {})
            path = db.execute(
                "SELECT path FROM artifact_objects WHERE id=?", (artifact.get("artifact_id"),)
            ).fetchone()
            named.append(
                {
                    "path": path[0] if path else None,
                    "why": clipped(str(stored_json(found[1]).get("reason") or ""), 256),
                    "agent_reads_given": given,
                }
            )
        return named

    @staticmethod
    def _named_unread(db: sqlite3.Connection, review: str) -> list[Json]:
        """The items ``review``'s coverage names unread (CR-49 as amended), the first
        ``UNREVIEWED_SHOWN``: each one's evidence, kind, what it copies (the artifact, the
        execution or the run's message its locator names), an artifact's path, and why it
        held nothing to read."""
        row = db.execute(
            "SELECT payload FROM review_records WHERE review_id=? AND kind='coverage' "
            "ORDER BY rowid DESC LIMIT 1",
            (review,),
        ).fetchone()
        listed = cast(list[str], stored_json(row[0]).get("unread", [])) if row else []
        named: list[Json] = []
        for evidence in listed[:UNREVIEWED_SHOWN]:
            found = db.execute(
                "SELECT kind,locator,payload FROM review_evidence WHERE evidence_id=?",
                (evidence,),
            ).fetchone()
            if found is None:
                continue
            locator, payload = stored_json(found[1]), stored_json(found[2])
            artifact = locator.get("artifact")
            what = (
                cast(Json, artifact).get("artifact_id")
                if isinstance(artifact, dict)
                else locator.get("operation") or locator.get("execution") or locator.get("key")
            )
            why = payload.get("omitted") or payload.get("reason") or payload.get("contents")
            path = None
            if isinstance(artifact, dict):
                # The artifact's path, which the workspace names it by.
                named_path = db.execute(
                    "SELECT path FROM artifact_objects WHERE id=?",
                    (cast(Json, artifact).get("artifact_id"),),
                ).fetchone()
                path = named_path[0] if named_path else None
            named.append(
                {
                    "evidence": evidence,
                    "kind": found[0],
                    "item": what,
                    "path": path if isinstance(path, str) else None,
                    "why": clipped(str(why or payload.get("availability") or ""), 256),
                }
            )
        return named

    def request(self, project: str, session: str) -> None:
        self.scope(project, session)
        with self.documents.control.write() as tx:
            db = tx.sql
            self._window(db, project, session)
            db.execute(
                "UPDATE review_windows SET requested=1 WHERE project=? AND session=?",
                (project, session),
            )

    def _cooling(
        self,
        db: sqlite3.Connection,
        project: str,
        session: str,
        failures: int,
        retry_end: int | None,
    ) -> bool:
        if failures < 3 or retry_end is None:
            return False
        row = db.execute(
            "SELECT max(ended) FROM review_runs WHERE project=? AND session=? "
            "AND end_seq=? AND state IN ('failed','dropped','capped')",
            (project, session, retry_end),
        ).fetchone()
        return bool(
            row is not None
            and row[0] is not None
            and self.clock() - row[0] < FAILURE_COOLDOWN_SECONDS
        )

    @staticmethod
    def _triggered(db: sqlite3.Connection, project: str, session: str) -> int:
        """The session's feed position when its latest author-work review was dispatched,
        or 0: what the feed gained after it is what changed since that review."""
        row = db.execute(
            "SELECT json_extract(payload,'$.head') FROM control_events WHERE project=? "
            "AND subject_type='review' AND session=? AND kind='review.dispatched' "
            "AND json_extract(payload,'$.type') IN ('checkpoint','terminal') "
            "ORDER BY seq DESC LIMIT 1",
            (project, session),
        ).fetchone()
        return row[0] if row is not None and type(row[0]) is int else 0

    def due(self, project: str, session: str) -> bool:
        """Whether a checkpoint review is due (CR-10 as amended): the minimum interval since
        the last dispatch has passed and, since the latest author-work review was
        dispatched, enough has changed: artifact revisions, agent-written durable
        characters, a structural block, or kernel cells over their interval; or a review
        was asked for, or a window whose review covered nothing waits for its retry. Work
        an earlier review left pending makes none due by itself, unless it fills a grown
        window (``WINDOW_GROWTH``), which is due at once, so that a backlog is reviewed
        back to back (CR-49); otherwise the next review, when one is due, continues from
        the watermark."""
        config, _ = self.config(project)
        if not config.enabled:
            return False
        if self.documents.control.missing:
            return False
        with self.documents.control.read() as tx:
            db = tx.sql
            row = db.execute(
                (
                    "SELECT watermark,last_dispatch,retry_end,requested,failures FROM "
                    "review_windows WHERE project=? AND session=?"
                ),
                (project, session),
            ).fetchone()
            if row is None:
                return False
            if db.execute(
                "SELECT 1 FROM review_runs WHERE project=? AND session=? AND state='running'",
                (project, session),
            ).fetchone():
                return False
            since = max(row[0], self._triggered(db, project, session))
            chars, structure, artifacts, cells = db.execute(
                """SELECT coalesce(sum(characters),0),coalesce(sum(structural),0),
                coalesce(sum(artifacts),0),coalesce(sum(cells),0) FROM review_feed
                WHERE project=? AND session=? AND seq>?""",
                (project, session, since),
            ).fetchone()
            cooling = self._cooling(db, project, session, row[4], row[2])
            # Work piled up to a grown window is reviewed back to back, not skipped later.
            # Not after a review that could not start, which waits the minimum interval.
            failed = db.execute(
                "SELECT 1 FROM review_runs WHERE project=? AND session=? AND state='failed' "
                "AND json_extract(classifier,'$.dispatch_failed') AND created>=? LIMIT 1",
                (project, session, row[1] if row[1] is not None else float("inf")),
            ).fetchone()
            piled = (
                row[2] is None
                and not row[4]
                and failed is None
                and (
                    snapshot_reads.backlog(db, project, session, row[0])
                    >= config.max_feed_items * WINDOW_GROWTH
                )
            )
        elapsed = self.clock() - row[1] if row[1] is not None else float("inf")
        if cooling:
            return False
        return piled or (
            elapsed >= config.min_interval_seconds
            and (
                row[2] is not None
                or row[3]
                or chars >= config.text_characters
                or structure > 0
                or artifacts >= config.artifact_revisions
                or (cells >= config.kernel_cells and elapsed >= config.kernel_interval_seconds)
            )
        )

    def confirmation_targets(self, project: str, session: str) -> list[tuple[str, int]]:
        """The findings whose queued re-check the session's next dispatch carries (CR-42):
        open or stale, its own or a stale one of another session queued for it (CR-44),
        not math or suggestions, and not held by a running review, whose session's reviews
        have tried it fewer than ``RECHECK_ATTEMPTS`` times with a verdict, and fewer than
        as many times that a limit, a failure or a restart ended (CR-42 as amended). Each
        attempt that cannot decide is recorded on the finding, a new revision, so the next
        dispatch tries it again. All of them, read a page at a time; the snapshot admits
        what fits."""
        self.scope(project, session)
        found: list[tuple[str, int]] = []
        after = 0
        while True:
            with self.documents.control.read() as tx:
                rows = self._targets(tx.sql, project, session, after, 100)
            found.extend((row[1], row[2]) for row in rows)
            if len(rows) < 100:
                return found
            after = rows[-1][0]

    @staticmethod
    def _targets(
        db: sqlite3.Connection, project: str, session: str, after: int, limit: int
    ) -> list[tuple[int, str, int]]:
        """A page of ``confirmation_targets``: each queued re-check's finding by its row,
        after the row ``after``, with its ID and revision."""
        # A try recorded before tries were told apart counts as one with a verdict.
        return [
            (int(row[0]), str(row[1]), int(row[2]))
            for row in db.execute(
                "SELECT f.rowid,f.finding_id,f.revision FROM review_findings f WHERE "
                "f.project=:project AND recheck IS NOT NULL "
                "AND coalesce(json_extract(recheck,'$.session'),f.session)=:session "
                "AND category NOT IN ('math','figure','handle_citation') "
                "AND status IN ('open','stale') "
                "AND (SELECT count(*) FROM review_finding_history h JOIN review_runs r "
                "ON r.review_id=h.review_id WHERE h.finding_id=f.finding_id "
                "AND h.answer='inconclusive' AND r.session=:session "
                "AND coalesce(json_extract(h.recheck,'$.counted'),1))<:attempts "
                "AND (SELECT count(*) FROM review_finding_history h JOIN review_runs r "
                "ON r.review_id=h.review_id WHERE h.finding_id=f.finding_id "
                "AND h.answer='inconclusive' AND r.session=:session "
                "AND coalesce(json_extract(h.recheck,'$.stopped'),0))<:attempts "
                "AND NOT EXISTS(SELECT 1 FROM review_confirmation_targets t JOIN "
                "review_runs r USING(review_id) WHERE t.finding_id=f.finding_id "
                "AND t.revision=f.revision AND r.state='running') "
                "AND f.rowid>:after ORDER BY f.rowid LIMIT :limit",
                {
                    "project": project,
                    "session": session,
                    "attempts": RECHECK_ATTEMPTS,
                    "after": after,
                    "limit": limit,
                },
            ).fetchall()
        ]

    def dispatch(
        self,
        project: str,
        session: str,
        kind: ReviewType,
        *,
        author_run: str,
        owner: str,
        alias: str | None,
        classifier: Json | None = None,
        coverage_complete: bool = True,
        viewed: Sequence[tuple[str, str]] = (),
        final: bool = False,
        answer: str | None = None,
        recheck_of: Collection[str] | None = None,
        dismissals: Collection[str] = (),
    ) -> str | None:
        """Pin a bounded prefix. No unseen overflow item is skipped by the watermark,
        except by a checkpoint whose backlog it records as unreviewed (CR-49). ``viewed``
        are the earlier runs' calls whose results the run's view held, each its run's ID
        and its own: their actions are listed as context (CR-2 as amended).

        A confirmation whose fix groups do not fit the snapshot's bounds leaves those
        responses unconfirmed and serves author work instead, as incomplete coverage,
        rather than make an empty confirmation that would starve the feed.

        ``final`` makes the run's final review (CR-48), of kind ``terminal``: its final
        answer ``answer`` with the files and entries it names, the plan, the open findings
        and the work no review covered, newest first, within a budget of its own.
        ``recheck_of`` makes the one re-check after its answering turn: a confirmation of
        those findings only, and of the author's dismissals among ``dismissals``, whose
        reasons it accepts or rejects (CR-43), with a budget of its own
        (``recheck_config``).
        """
        self.scope(project, session)
        config, config_revision = self.config(project)
        if not config.enabled:
            return None
        if final:
            config = final_config(config)
            plan = self._plan_final(
                project, session, coverage_complete, author_run, viewed, config, answer
            )
            review = new_id("rev")
            with self.documents.control.write() as tx:
                committed = self._commit_snapshot(
                    tx.sql,
                    project,
                    session,
                    review,
                    plan,
                    author_run=author_run,
                    owner=owner,
                    alias=alias,
                    config=config,
                    config_revision=config_revision,
                    classifier={**(classifier or {}), "final": True},
                )
            return review if committed else None
        targets = self.confirmation_targets(project, session)
        if recheck_of is not None:
            targets = [target for target in targets if target[0] in recheck_of]
            config = recheck_config(config)
            classifier = {**(classifier or {}), "final": True, "recheck": True}
        if kind == "confirmation" and not targets and not (recheck_of is not None and dismissals):
            return None
        # What a re-check may use of the hour, which the session's author work leaves it
        # once a review of that work has taken a waiting re-check's place (``_reserved``).
        recheck = window_calls(config, 0, "confirmation")
        if (
            kind == "confirmation"
            and recheck_of is None
            and self._left(project, config) < window_calls(config, 0, kind)
        ):
            # The re-check waits for the hour to cover every call it may make, queued, and
            # its wait is recorded. The session's work may be reviewed in its place once,
            # as far as the hour covers it; after that, only a review that leaves the
            # re-check its calls starts, or one the re-check has held back for
            # ``RESERVE_HOLD_SECONDS``, and the work's wait is recorded too (CR-42 as
            # amended).
            self._short(project, session, kind, config)
            if not self._estimated_items(project, session, config):
                return None
            kind = "checkpoint"
        if recheck_of is None and self._short(project, session, kind, config):
            # No snapshot is planned while the hour has fewer calls than its window needs.
            return None
        grown: int | None = None
        if kind == "checkpoint" and recheck_of is None:
            # A backlog is skipped past eight grown windows of the configured window, however
            # far the hour lets this one grow: a short hour defers, it never skips (CR-49).
            grown = min(config.max_feed_items * WINDOW_GROWTH, _FEED_ITEMS_BOUND)
            config = self._grown(project, session, config, recheck)
        plan = self._plan(
            project,
            session,
            kind,
            targets,
            coverage_complete,
            author_run,
            viewed,
            config,
            only=None if recheck_of is None else {*recheck_of, *dismissals},
            grown=grown,
        )
        if recheck_of is not None:
            held = {
                stored_json(item.locator).get("finding")
                for item in plan.items
                if item.kind == "finding"
            }
            if not plan.targets and not held & set(dismissals):
                return None
        unfit: list[tuple[str, int]] = []
        if recheck_of is None and plan.kind == "confirmation" and not plan.targets:
            # Serve author work instead, with the configuration and targets as they are
            # now: the review may have been disabled or reconfigured meanwhile. None of
            # the re-checks fits a snapshot: each records a try the snapshot's bounds
            # ended, on the review in its place, which holds none of its calls back
            # (CR-42 as amended).
            self.scope(project, session)
            config, config_revision = self.config(project)
            if not config.enabled:
                return None
            tried = targets[:MAX_SNAPSHOT_FINDINGS]
            targets = self.confirmation_targets(project, session)
            unfit = [target for target in tried if target in targets]
            plan = self._plan(
                project, session, "terminal", targets, False, author_run, viewed, config
            )
        review = new_id("rev")
        with self.documents.control.write() as tx:
            committed = self._commit_snapshot(
                tx.sql,
                project,
                session,
                review,
                plan,
                author_run=author_run,
                owner=owner,
                alias=alias,
                config=config,
                config_revision=config_revision,
                classifier=classifier,
                recheck=recheck,
                unfit=unfit,
            )
        return review if committed else None

    def _grown(
        self, project: str, session: str, config: ReviewConfig, recheck: int
    ) -> ReviewConfig:
        """A checkpoint's settings for the backlog after the watermark (``window_config``),
        grown only as far as the calls left in the project's hour cover, less those it
        leaves the session's re-check (``_reserved``, of ``recheck``), or ``config`` while
        a failed window waits for its retry, whose window shrinks."""
        with self.documents.control.read() as tx:
            db = tx.sql
            window = snapshot_reads.dispatch_window(db, project, session)
            if window.retry is not None or window.failures:
                return config
            waiting = snapshot_reads.backlog(db, project, session, window.watermark)
            hourly, held = self._spent(db, project)
            reserved = self._reserved(db, project, session, recheck)
        return window_config(config, waiting, config.calls_per_hour - hourly - held - reserved)

    def _short(self, project: str, session: str, kind: ReviewType, config: ReviewConfig) -> bool:
        """Whether the project's hour has fewer calls left than a review of ``kind`` would
        need (``_estimated``), with, for author work, those it leaves the session's
        re-check (``_reserved``), which defers it (``_deferred``) before its snapshot is
        planned; the review as planned is checked again when it is committed."""
        with self.documents.control.write() as tx:
            db = tx.sql
            self._window(db, project, session)
            needed = self._estimated(db, project, session, kind, config)
            reserved = (
                0
                if kind == "confirmation"
                else self._reserved(db, project, session, window_calls(config, 0, "confirmation"))
            )
            return self._deferred(db, project, session, config, needed + reserved, kind, reserved)

    @staticmethod
    def _estimated(
        db: sqlite3.Connection, project: str, session: str, kind: ReviewType, config: ReviewConfig
    ) -> int:
        """The calls a review of ``kind`` dispatched now would need (``window_calls``): a
        re-check its call limit; an author-work review by the new items its configured
        window would hold, at most (``_window_estimate``)."""
        items = 0 if kind == "confirmation" else _window_estimate(db, project, session, config)
        return window_calls(config, items, kind)

    def _estimated_items(self, project: str, session: str, config: ReviewConfig) -> int:
        """The new items an author-work review dispatched now would hold, at most."""
        with self.documents.control.read() as tx:
            return _window_estimate(tx.sql, project, session, config)

    def dispatch_failed(
        self,
        project: str,
        session: str,
        kind: ReviewType,
        *,
        author_run: str,
        owner: str,
        alias: str | None,
        reason: str,
    ) -> str | None:
        """Record a review that could not start (CR-50 as amended): a ``failed`` review of
        the work after the watermark, with why, which the session's review list and the
        run's summary show, and that work named unreviewed (``dispatch_failed``) until a
        review covers it; the next dispatch waits the minimum interval. None when the
        store itself refuses the record."""
        config, config_revision = self.config(project)
        review = new_id("rev")
        summary = clipped(f"The review could not start: {reason}", 2000)
        try:
            with self.documents.control.write() as tx:
                db = tx.sql
                self._window(db, project, session)
                window = snapshot_reads.dispatch_window(db, project, session)
                now = self.clock()
                db.execute(
                    "INSERT INTO review_runs(review_id,project,session,kind,author_run,owner,"
                    "state,start_seq,end_seq,created,ended,lease_until,alias,rubric,config,"
                    "config_revision,classifier,summary,coverage_complete) "
                    "VALUES(?,?,?,?,?,?,'failed',?,?,?,?,NULL,?,?,?,?,?,?,0)",
                    (
                        review,
                        project,
                        session,
                        kind,
                        author_run,
                        owner,
                        window.watermark + 1,
                        window.end,
                        now,
                        now,
                        alias,
                        RUBRIC_VERSION,
                        config.model_dump_json(),
                        config_revision,
                        dump({"dispatch_failed": True}),
                        summary,
                    ),
                )
                db.execute(
                    "UPDATE review_windows SET last_dispatch=?,requested=0 WHERE project=? "
                    "AND session=?",
                    (now, project, session),
                )
                if window.end > window.watermark:
                    self.event(
                        db,
                        project,
                        session,
                        "review.unreviewed",
                        {
                            "review": review,
                            "type": kind,
                            "start": window.watermark + 1,
                            "end": window.end,
                            "reason": "dispatch_failed",
                        },
                    )
                self.event(
                    db, project, session, "review.ended", {"review": review, "outcome": "failed"}
                )
        except (sqlite3.Error, DocumentError):
            return None
        return review

    def _plan(
        self,
        project: str,
        session: str,
        kind: ReviewType,
        targets: list[tuple[str, int]],
        coverage_complete: bool,
        author_run: str,
        viewed: Sequence[tuple[str, str]] = (),
        config: ReviewConfig | None = None,
        *,
        only: Collection[str] | None = None,
        grown: int | None = None,
    ) -> SnapshotPlan:
        """Read scoped evidence for the planner, preserving both materialization passes.
        ``only`` limits the findings it holds to those named; ``grown``, a checkpoint's
        full grown window, sets where its backlog is skipped (CR-49).

        Repository reads stay outside the admission policy. In particular a finding
        rejected from the initial reservation is read again after selecting the feed,
        so its response and immutable body pin are as current as in the original path.
        """
        effective = config or self.config(project)[0]
        plans = self._session_plans()
        with self.documents.control.read() as tx:
            db = tx.sql
            window = snapshot_reads.dispatch_window(db, project, session)
            findings = snapshot_reads.open_findings(
                db, project, session, targets, limit=MAX_SNAPSHOT_FINDINGS
            )
            if only is not None:
                findings = [row for row in findings if row[0] in only]
            planned = None if plans is None else plan_item(plans, db, project, session, author_run)
            request = snapshot_reads.request_item(db, project, session)
            earlier = (
                snapshot_reads.earlier(db, project, session, window, author_run)
                if kind == "terminal"
                else None
            )
            runs = (
                snapshot_reads.viewed(db, project, session, viewed)
                if kind != "confirmation"
                else []
            )
            if runs:
                earlier = replace(earlier or Earlier([], [], 0, 0), runs=runs)
        shown: tuple[EvidenceItem, ...] = ()
        if planned is not None:
            encoded = dump(planned[1])
            shown = (EvidenceItem("plan", dump(planned[0]), encoded, digest(encoded), 1),)
        if request is not None:
            shown = (request, *shown)
        planner = SnapshotPlanner(
            SnapshotInputs(
                kind=kind,
                window=window,
                targets=tuple(targets),
                coverage_complete=coverage_complete,
                finding_count=len(findings),
                max_feed_bytes=effective.max_feed_bytes,
                max_feed_items=effective.max_feed_items,
                shown=shown,
                limits=SnapshotLimits(MAX_SNAPSHOT_BYTES, MAX_SNAPSHOT_ITEMS, MAX_ITEM_BYTES),
            )
        )
        for index, row in enumerate(findings[:MAX_SNAPSHOT_FINDINGS]):
            planner.reserve(index, self._finding_group(project, session, row, planner.granted))
        skipped: int | None = None
        if kind == "confirmation":
            planner.select_feed(window.watermark, ())
        else:
            with self.documents.control.read() as tx:
                if kind == "checkpoint":
                    skipped = snapshot_reads.backlog_skip(
                        tx.sql, project, session, window, grown or effective.max_feed_items
                    )
                read = window if skipped is None else replace(window, watermark=skipped)
                selected_end, pinned = snapshot_reads.feed_items(
                    tx.sql,
                    project,
                    session,
                    read,
                    earlier,
                    planner.feed_room,
                    ceiling_items=planner.feed_ceiling,
                    prior_items=PRIOR_ITEMS,
                    prior_bytes=PRIOR_BYTES,
                )
                # A file recorded by its hash comes with the agent's own reads of it, when
                # they show all of it (CR-49 as amended).
                pinned = [*pinned, *snapshot_reads.agent_reads(tx.sql, project, session, pinned)]
            planner.select_feed(selected_end, pinned)
        for index, row in enumerate(findings[:MAX_SNAPSHOT_FINDINGS]):
            if not planner.admitted(index):
                planner.admit(index, self._finding_group(project, session, row, planner.granted))
        fix_actions = (
            snapshot_reads.fix_actions(
                self.documents.control,
                project,
                session,
                [finding for finding, _ in planner.targets],
            )
            if kind == "confirmation" and planner.targets
            else None
        )
        return replace(planner.finish(fix_actions), skipped=skipped)

    def _plan_final(
        self,
        project: str,
        session: str,
        coverage_complete: bool,
        author_run: str,
        viewed: Sequence[tuple[str, str]],
        config: ReviewConfig,
        answer: str | None,
    ) -> SnapshotPlan:
        """A final review's snapshot (CR-48): what no review covered since the run began,
        or since the watermark if that is earlier, newest first within the final budget;
        the files and ledger entries the final answer names and the plan, ahead of the
        open findings; and the ranges its budget left out, which its record names."""
        plans = self._session_plans()
        with self.documents.control.read() as tx:
            db = tx.sql
            found = snapshot_reads.dispatch_window(db, project, session)
            (head,) = db.execute(
                "SELECT coalesce(max(seq),?) FROM review_feed WHERE project=? AND session=?",
                (found.watermark, project, session),
            ).fetchone()
            window = SnapshotWindow(found.watermark, found.retry, head, found.failures)
            (first,) = db.execute(
                "SELECT min(seq) FROM review_feed WHERE project=? AND session=? "
                "AND json_extract(locator,'$.run')=?",
                (project, session, author_run),
            ).fetchone()
            lower = window.watermark if first is None else min(window.watermark, first - 1)
            ranges = snapshot_reads.reviewed_ranges(db, project, session)
            # The run's own new work comes first, being newest; then what the session's
            # reviews recorded unreviewed, as the budget allows (CR-48).
            candidates = snapshot_reads.merged(
                [(lower + 1, head), *snapshot_reads.recorded_unreviewed(db, project, session)]
            )
            findings = snapshot_reads.open_findings(
                db, project, session, (), limit=MAX_SNAPSHOT_FINDINGS
            )
            planned = None if plans is None else plan_item(plans, db, project, session, author_run)
            request = snapshot_reads.request_item(db, project, session)
            acceptances = snapshot_reads.acceptances_item(db, project, session)
            start, pinned = snapshot_reads.final_items(
                db,
                project,
                session,
                candidates,
                head,
                ranges,
                (config.max_feed_bytes, config.max_feed_items),
                run=author_run,
                viewed=snapshot_reads.viewed(db, project, session, viewed),
            )
            pinned = [*pinned, *snapshot_reads.agent_reads(db, project, session, pinned)]
            known = snapshot_reads.recorded_unreviewed(db, project, session)
            left = [
                found
                for first_seq, last_seq in candidates
                if first_seq < start
                for found in snapshot_reads.uncovered(
                    db, project, session, ranges, first_seq - 1, min(last_seq, start - 1)
                )
                # A range already recorded unreviewed is not recorded again.
                if not any(a <= found[0] and found[1] <= b for a, b in known)
            ]
        shown: list[EvidenceItem] = [] if request is None else [request]
        if planned is not None:
            encoded = dump(planned[1])
            shown.append(EvidenceItem("plan", dump(planned[0]), encoded, digest(encoded), 1))
        if acceptances is not None:
            shown.append(acceptances)
        shown.extend(self._cited(project, session, author_run, answer or ""))
        planner = SnapshotPlanner(
            SnapshotInputs(
                kind="terminal",
                window=window,
                targets=(),
                coverage_complete=coverage_complete,
                finding_count=len(findings),
                max_feed_bytes=config.max_feed_bytes,
                max_feed_items=config.max_feed_items,
                shown=tuple(shown),
            )
        )
        for index, row in enumerate(findings[:MAX_SNAPSHOT_FINDINGS]):
            planner.reserve(index, self._finding_group(project, session, row, planner.granted))
        planner.select_feed(head, pinned)
        for index, row in enumerate(findings[:MAX_SNAPSHOT_FINDINGS]):
            if not planner.admitted(index):
                planner.admit(index, self._finding_group(project, session, row, planner.granted))
        return replace(planner.finish(), start=start, left=tuple(left))

    def _cited(self, project: str, session: str, run: str, answer: str) -> list[EvidenceItem]:
        """The files a final answer names by path, and the ledger entries it names by
        handle, at their latest revisions, as many as ``MAX_CITED`` and
        ``FINAL_CITED_ENTRIES``: context the final review checks the answer against, never
        items under review (CR-48). One that cannot be read whole brings nothing."""
        from sandbox_science.orchestrator.ledger import Ledger

        from .artifacts import cited_artifacts
        from .ledger import entry_item

        by: Json = {"answer": run}
        items: list[EvidenceItem] = []
        for locator, projection in cited_artifacts(self, project, session, [answer]):
            encoded = dump(projection)
            cited = dump({**locator, "cited_by": by})
            items.append(EvidenceItem("artifact", cited, encoded, digest(encoded), 1))
        handles = list(dict.fromkeys(_HANDLE.findall(answer[:65536])))
        for handle in handles[:FINAL_CITED_ENTRIES]:
            try:
                view = Ledger(self.documents).entry(project, handle)
            except DocumentError:
                continue
            located, payload, complete = entry_item(view)
            if complete:
                located.pop("run", None)
                encoded = dump(payload)
                cited = dump({**located, "cited_by": by})
                items.append(EvidenceItem("entry", cited, encoded, digest(encoded), 1))
        return items

    def _finding_group(
        self, project: str, session: str, row: tuple[Any, ...], granted: frozenset[str]
    ) -> FindingGroup:
        """A finding's group: the revisions and artifacts its response claims, the
        finding with its response, and grants for the evidence its anchors name that
        ``granted`` does not hold yet."""
        finding: Json = dict(zip(_FINDING_FIELDS, row, strict=True))
        raised_in = str(finding.pop("session"))
        finding["anchors"] = json.loads(finding["anchors"])
        for column in ("recheck", "dismissal"):
            if finding[column] is not None:
                finding[column] = json.loads(finding[column])
        queued = cast(Json, finding["recheck"] or {})
        dismissal = cast(Json, finding["dismissal"] or {})
        # The response the review decides on: a re-check's fix, the author's dismissal
        # awaiting its decision, or else the latest record (CR-42, CR-43).
        responding: int = finding["revision"]
        if type(queued.get("response")) is int:
            responding = cast(int, queued["response"])
        elif (
            finding["status"] == "dismissed"
            and dismissal.get("by") == "agent"
            and dismissal.get("review") is None
            and type(dismissal.get("response_revision")) is int
        ):
            responding = cast(int, dismissal["response_revision"])
        with self.documents.control.read() as tx:
            db = tx.sql
            response = db.execute(
                "SELECT reason,payload FROM review_transitions WHERE finding_id=? AND revision=?",
                (finding["finding"], responding),
            ).fetchone()
            body_pin = response_pin(db, finding["finding"], responding)
        finding["response"] = (
            {
                "reason": response[0],
                "payload": {
                    key: value
                    for key, value in json.loads(response[1]).items()
                    if key not in ("previous_assessment", "assessment")
                },
            }
            if response
            else None
        )
        if body_pin is not None and finding["response"] is not None:
            finding["response"]["body"] = body_pin
            finding["response"]["macro_context"] = response_view(
                self.documents, project, body_pin["source"]
            )
        items: list[EvidenceItem] = []
        anchors = list(finding["anchors"])
        places = cast(list[Json], queued.get("places", []))
        if finding["response"] or places:
            payload = cast(Json, (finding["response"] or {}).get("payload", {}))
            # What a queued re-check holds: the later revisions that replaced what the
            # finding reviewed, or that the author's fix names (CR-42), each once.
            named = {
                (str(pin.get("document")), pin.get("revision"))
                for pin in cast(list[Json], payload.get("revisions", []))
                + cast(list[Json], payload.get("replacements", []))
            }
            artifacts = cast(list[Json], payload.get("artifact_revisions", [])) + cast(
                list[Json], payload.get("artifact_replacements", [])
            )
            claimed: Json = {
                **payload,
                "replacements": payload.get("replacements", [])
                + [
                    {k: v for k, v in place["document"].items() if k != "block"}
                    for place in places
                    if "document" in place
                    and (str(place["document"]["document"]), place["document"]["revision"])
                    not in named
                ],
                "artifact_replacements": payload.get("artifact_replacements", [])
                + [
                    place["artifact"]
                    for place in places
                    if "artifact" in place and place["artifact"] not in artifacts
                ],
                "entry_revisions": payload.get("entry_revisions", [])
                + [
                    place["entry"]
                    for place in places
                    if "entry" in place and place["entry"] not in payload.get("entry_revisions", [])
                ],
            }
            anchors.extend(claimed.get("anchors", []))
            for locator in claimed.get("revisions", []) + claimed.get("replacements", []):
                revision = self.documents.revision(
                    project, locator["document"], locator["revision"]
                )
                if revision.info.sha256 != locator["sha256"]:
                    raise DocumentError(
                        CONFLICT, "changed revision digest differs from the claimed fix"
                    )
                encoded = dump(locator)
                items.append(EvidenceItem("document", encoded, encoded, digest(encoded), 1))
            if claimed.get("entry_revisions"):
                from sandbox_science.orchestrator.ledger import EntryView, Ledger

                from .ledger import context_items, entry_item, pinned_items
                from .quotes import quoted_items

                heads: set[str] = set()
                for pin in claimed["entry_revisions"]:
                    view = Ledger(self.documents).entry(project, pin["entry"], pin["revision"])
                    shown: list[tuple[EntryView, Json]] = [(view, {})]
                    if view.head != view.revision and view.entry_id not in heads:
                        # The entry as it reads now, so that a confirmation sees a revert.
                        heads.add(view.entry_id)
                        shown.append(
                            (
                                Ledger(self.documents).entry(project, view.entry_id),
                                {"current": True},
                            )
                        )
                    for each, more in shown:
                        location, item, ready = entry_item(each)
                        encoded = dump(item)
                        items.append(
                            EvidenceItem(
                                "ledger",
                                dump({**location, **more}),
                                encoded,
                                digest(encoded),
                                int(ready),
                            )
                        )
                        # What its evidence pins comes with it (CR-2 as amended).
                        for locator, projection in pinned_items(self, project, each):
                            encoded = dump(projection)
                            items.append(
                                EvidenceItem("artifact", dump(locator), encoded, digest(encoded), 1)
                            )
                        # And what else its evidence pins, as context (lab 40's B3).
                        for kind, _, locator, payload in context_items(self, project, each):
                            encoded = dump(payload)
                            items.append(
                                EvidenceItem(kind, dump(locator), encoded, digest(encoded), 1)
                            )
                        # And so do the recorded sources of its quotes (CR-4).
                        with self.documents.control.read() as tx:
                            quoted = quoted_items(tx.sql, project, session, each)
                        for locator, record in quoted:
                            encoded = dump(record)
                            items.append(
                                EvidenceItem("source", dump(locator), encoded, digest(encoded), 1)
                            )
            claimed_pins: set[tuple[str, int]] = set()
            for raw in claimed.get("artifact_revisions", []) + claimed.get(
                "artifact_replacements", []
            ):
                ref = ArtifactRevisionRef.model_validate(raw)
                claimed_pins.add((ref.artifact_id, ref.revision))
                try:
                    location, projection, ready = self.artifact_pin(project, session, ref)
                except DocumentError:
                    if raised_in == session:
                        raise
                    # A fix made in the finding's own, earlier session pinned it there.
                    location, projection, ready = self.artifact_pin(project, raised_in, ref)
                encoded = dump(projection)
                items.append(
                    EvidenceItem("artifact", dump(location), encoded, digest(encoded), int(ready))
                )
            # The files the fix names by path, so that what it says of them is checked
            # against them (lab 41: a "fix" that misstated results/ell.json was confirmed).
            from .artifacts import cited_artifacts

            texts = [str((finding["response"] or {}).get("reason") or ""), dump(claimed)]
            for locator in claimed.get("revisions", []) + claimed.get("replacements", []):
                texts.append(
                    self.documents.revision(project, locator["document"], locator["revision"]).text
                )
            for locator, projection in cited_artifacts(self, project, session, texts):
                pin = cast(Json, locator.get("artifact") or {})
                if (pin.get("artifact_id"), pin.get("revision")) in claimed_pins:
                    continue
                encoded = dump(projection)
                cited = {**locator, "cited_by": {"finding": finding["finding"]}}
                items.append(EvidenceItem("artifact", dump(cited), encoded, digest(encoded), 1))
        items.extend(self._recheck_messages(project, session, finding["finding"], queued))
        # Cross-snapshot access is an explicit immutable grant. Keeping the original ID
        # makes the retained finding/response anchors readable; it does not give the
        # reviewer ambient access to other reviews.
        grants: dict[str, Json] = {}
        for anchored in anchors:
            evidence = anchored["evidence"]
            if evidence not in granted and evidence not in grants:
                grants[evidence] = self.evidence(project, raised_in, anchored["review"], evidence)
        payload = dump(finding)
        held = bool(
            finding["response"] and finding["response"].get("macro_context", {}).get("held")
        )
        items.append(
            EvidenceItem(
                "finding",
                dump({"finding": finding["finding"], "revision": finding["revision"]}),
                payload,
                digest(payload),
                int(not held),
            )
        )
        return FindingGroup(
            finding["finding"],
            finding["revision"],
            tuple(items),
            tuple(
                EvidenceGrant.from_record(evidence, record) for evidence, record in grants.items()
            ),
            None if body_pin is None else dump(body_pin),
        )

    def _recheck_messages(
        self, project: str, session: str, finding: str, queued: Json
    ) -> list[EvidenceItem]:
        """The later archive messages a fix of a message-anchored finding names, as the
        transcript items its re-check reads (CR-42)."""
        named = cast(list[Json], queued.get("messages") or [])
        if not named:
            return []
        from sandbox_science.orchestrator.context.history import Archive

        archive = Archive(self.documents.control)
        items: list[EvidenceItem] = []
        for message in named:
            found = archive.message(project, str(message["id"]))
            if found.session != session:
                raise DocumentError(CONFLICT, "a re-check's message is outside its session")
            original = dump(found.chat())
            locator = {
                "run": found.run,
                "archive": {"id": found.message_id, "position": found.position},
                "recheck_of": finding,
            }
            payload: Json = {
                "role": found.entry.role,
                "content": clipped(original, 32000),
                "truncated": len(original) > 32000,
            }
            if found.entry.role == "user":
                # Labelled as the feed's items are: a brief is its agent's (CR-48 as amended).
                from sandbox_science.orchestrator.ledger.provenance import written_by

                with self.documents.control.read() as tx:
                    author = written_by(tx.sql, project, found.message_id)
                if author is not None:
                    payload["written_by"] = author
            encoded = dump(payload)
            items.append(
                EvidenceItem(
                    "transcript",
                    dump(locator),
                    encoded,
                    digest(encoded),
                    int(len(original) <= 32000),
                )
            )
        return items

    def _commit_snapshot(
        self,
        db: sqlite3.Connection,
        project: str,
        session: str,
        review: str,
        plan: SnapshotPlan,
        *,
        author_run: str,
        owner: str,
        alias: str | None,
        config: ReviewConfig,
        config_revision: str,
        classifier: Json | None,
        recheck: int = 0,
        unfit: Sequence[tuple[str, int]] = (),
    ) -> bool:
        """Commit the planned review, unless its window, a pinned response body or its
        macro context changed since, a review is already running, its confirmation failed
        too often, or the project's hour no longer has the calls it needs, with those an
        author-work review leaves the session's re-check (``_reserved``, of ``recheck``).
        ``unfit``: the re-checks that did not fit a snapshot, in whose place it reviews the
        session's work, leaving them nothing; each records a try (``_unfit``)."""
        self._window(db, project, session)
        window = plan.window
        actual = db.execute(
            "SELECT watermark,retry_end,failures FROM review_windows WHERE project=? AND session=?",
            (project, session),
        ).fetchone()
        if tuple(actual) != (window.watermark, window.retry, window.failures):
            return False
        if plan.kind != "confirmation" and self._cooling(
            db, project, session, window.failures, window.retry
        ):
            return False
        for pin in plan.response_pins:
            finding, pinned = pin.finding, stored_json(pin.record)
            current = response_pin(db, finding, pinned["response_revision"])
            if current is None or (current["revision"], current["sha256"]) != (
                pinned["revision"],
                pinned["sha256"],
            ):
                return False
            if current["macro_context"] != pinned["macro_context"]:
                return False
        if db.execute(
            "SELECT 1 FROM review_runs WHERE project=? AND session=? AND state='running'",
            (project, session),
        ).fetchone():
            return False
        if plan.confirmation_key is not None and self.confirmation_failed(
            db, project, session, plan.confirmation_key
        ):
            return False
        final = (classifier or {}).get("final") is True
        # A final review has a budget of its own; the hourly calls limit the run's others,
        # each starting only with the calls its window needs (CR-31 as amended), an
        # author-work review with those it leaves a re-check it took the place of (CR-42).
        if not final:
            reserved = (
                0
                if plan.kind == "confirmation" or unfit
                else self._reserved(db, project, session, recheck)
            )
            needed = self._needs(db, project, session, plan, config) + reserved
            if self._deferred(db, project, session, config, needed, plan.kind, reserved):
                return False
        db.execute(
            """INSERT INTO review_runs(review_id,project,session,kind,author_run,owner,state,
          start_seq,end_seq,created,lease_until,alias,rubric,config,config_revision,classifier,
          coverage_complete,confirmation_key)
          VALUES(?,?,?,?,?,?,'running',?,?,?,?,?,?,?,?,?,?,?)""",
            (
                review,
                project,
                session,
                plan.kind,
                author_run,
                owner,
                plan.first,
                plan.selected_end,
                self.clock(),
                self.clock() + LEASE_SECONDS,
                alias,
                RUBRIC_VERSION,
                config.model_dump_json(),
                config_revision,
                dump(classifier or {}),
                int(plan.complete),
                plan.confirmation_key,
            ),
        )
        for ordinal, item in enumerate(plan.items, 1):
            db.execute(
                "INSERT INTO review_evidence VALUES(?,?,?,?,?,?,?,?)",
                (
                    new_id("ev"),
                    review,
                    ordinal,
                    item.kind,
                    item.locator,
                    item.payload,
                    item.sha256,
                    item.complete,
                ),
            )
        if plan.kind == "confirmation":
            for finding, revision in plan.targets:
                db.execute(
                    "INSERT INTO review_confirmation_targets VALUES(?,?,?)",
                    (review, finding, revision),
                )
        for pin in plan.response_pins:
            finding, pinned = pin.finding, stored_json(pin.record)
            db.execute(
                "INSERT INTO review_response_pins VALUES(?,?,?,?,?,?)",
                (
                    review,
                    finding,
                    pinned["response_revision"],
                    pinned["revision"],
                    pinned["sha256"],
                    pinned["macro_context"]["revision"],
                ),
            )
        for ordinal, grant in enumerate(plan.grants, len(plan.items) + 1):
            db.execute("INSERT INTO review_grants VALUES(?,?,?)", (review, grant.evidence, ordinal))
        db.execute(
            "UPDATE review_windows SET last_dispatch=?,requested=0 WHERE project=? AND session=?",
            (self.clock(), project, session),
        )
        if unfit:
            self._unfit(db, project, session, review, unfit)
        if plan.kind != "confirmation" and self._recheck_waits(db, project, session):
            # A review of the session's work while its re-check waits leaves the re-check
            # asked for: the next safe point after it tries it again (CR-42 as amended).
            db.execute(
                "UPDATE review_windows SET requested=1 WHERE project=? AND session=?",
                (project, session),
            )
        # What the review is not given is said, not walked (CR-48, CR-49): a checkpoint's
        # skipped backlog, past which the watermark moves now, and a final review's ranges
        # its budget left out.
        left: list[tuple[int, int, str]] = [(a, b, "final_budget") for a, b in plan.left]
        if plan.skipped is not None:
            db.execute(
                "UPDATE review_windows SET watermark=? WHERE project=? AND session=?",
                (plan.skipped, project, session),
            )
            left.append((window.watermark + 1, plan.skipped, "backlog"))
        for start, end, reason in left[:UNREVIEWED_SHOWN]:
            self.event(
                db,
                project,
                session,
                "review.unreviewed",
                {"review": review, "type": plan.kind, "start": start, "end": end, "reason": reason},
            )
        # What the session's feed held when this review started: the work after it is what
        # changed since, which the next checkpoint's triggers count (CR-10 as amended).
        (head,) = db.execute(
            "SELECT coalesce(max(seq),0) FROM review_feed WHERE project=? AND session=?",
            (project, session),
        ).fetchone()
        self.event(
            db,
            project,
            session,
            "review.dispatched",
            {
                "review": review,
                "type": plan.kind,
                "start": plan.first,
                "end": plan.selected_end,
                "head": head,
                **({"final": True} if final else {}),
                "span_complete": plan.span_complete,
                "chronological_complete": (
                    plan.kind == "confirmation" or plan.selected_end == window.end
                ),
                **_archived(plan.items),
            },
        )
        return True

    def _deferred(
        self,
        db: sqlite3.Connection,
        project: str,
        session: str,
        config: ReviewConfig,
        needed: int,
        kind: ReviewType,
        reserved: int = 0,
    ) -> bool:
        """Whether the project's hour has fewer calls left than a review of ``kind`` needs
        (``needed``, ``window_calls``, of which ``reserved`` an author-work review leaves
        the session's re-check; lab 38, CR-31 as amended): what the last hour's calls and
        the project's running reviews hold is spent (``_spent``). Then no review starts,
        and the session's work waits as one pending review, covering all of it since the
        last, which the next safe point or run boundary starts once the calls are left; or
        its re-check waits, queued. The work's wait is recorded once until a review of it
        is dispatched again, one the user asked for included (``_work_waiting``); a
        re-check's names the findings whose re-checks wait, each at its revision, and is
        recorded again only for one that no recorded wait names (``_recheck_waits``): each
        with the calls it needs, which the session's review list gives as they stand when
        it is read (``listing``)."""
        hourly, held = self._spent(db, project)
        if config.calls_per_hour - hourly - held >= needed:
            return False
        db.execute(
            "UPDATE review_windows SET requested=1 WHERE project=? AND session=?",
            (project, session),
        )
        named: Json = {}
        if kind == "confirmation":
            waiting = [
                [finding, revision]
                for _, finding, revision in self._targets(db, project, session, 0, _WAIT_TARGETS)
            ]
            recorded = {
                target
                for wait in self._recheck_waits(db, project, session)
                for target in _wait_targets(wait.payload)
            }
            new = any((finding, revision) not in recorded for finding, revision in waiting)
            named = {"targets": waiting}
        else:
            new = self._work_waiting(db, project, session) is None
        if new:
            # No review exists yet: the event is the session's.
            self.review_log.append(
                db,
                "review.deferred",
                project,
                session,
                session,
                {
                    "reason": "calls_per_hour",
                    "type": kind,
                    "calls": hourly,
                    "running": held,
                    "needed": needed,
                    **({"reserved": reserved} if reserved else {}),
                    "limit": config.calls_per_hour,
                    **named,
                },
                datetime.fromtimestamp(self.clock(), UTC),
            )
        return True

    @staticmethod
    def _work_waiting(db: sqlite3.Connection, project: str, session: str) -> _Wait | None:
        """The session's recorded wait for the hour's calls of a review of its work
        (``_deferred``), when no review of that work, a final review included, was
        dispatched after it."""
        row = db.execute(
            "SELECT seq,time,payload FROM control_events WHERE project=? "
            "AND subject_type='review' AND session=? AND kind='review.deferred' "
            "AND json_extract(payload,'$.reason')='calls_per_hour' "
            "AND coalesce(json_extract(payload,'$.type'),'checkpoint') IN "
            "(SELECT value FROM json_each(?)) ORDER BY seq DESC LIMIT 1",
            (project, session, dump(list(_AUTHOR_WORK))),
        ).fetchone()
        if row is None or ReviewStore._dispatched_since(db, project, session, _AUTHOR_WORK, row[0]):
            return None
        return _Wait(int(row[0]), stored_json(row[2]), datetime.fromisoformat(row[1]).timestamp())

    @staticmethod
    def _recheck_waits(db: sqlite3.Connection, project: str, session: str) -> list[_Wait]:
        """The session's recorded re-check waits for the hour's calls (``_deferred``) that
        are still open, oldest first: each names the findings whose re-checks waited, each
        at its revision, and is open while one of them is queued at that revision
        (``confirmation_targets``). It ends with that finding's re-check: when one holds
        it, when it leaves the queue (set fixed or dismissed, or its tries run out), or
        when a try of it is recorded, one the snapshot's bounds ended among them, which
        each try records as a new revision (CR-42 as amended). A wait never passes to a
        re-check queued after it."""
        queued = {
            (finding, revision)
            for _, finding, revision in ReviewStore._targets(db, project, session, 0, _WAIT_TARGETS)
        }
        if not queued:
            return []
        rows = db.execute(
            "SELECT seq,time,payload FROM control_events WHERE project=? "
            "AND subject_type='review' AND session=? AND kind='review.deferred' "
            "AND json_extract(payload,'$.reason')='calls_per_hour' "
            "AND json_extract(payload,'$.type')='confirmation' ORDER BY seq DESC LIMIT ?",
            (project, session, _WAITS_READ),
        ).fetchall()
        return [
            _Wait(int(seq), payload, datetime.fromisoformat(time).timestamp())
            for seq, time, payload in (
                (row[0], row[1], stored_json(row[2])) for row in reversed(rows)
            )
            if _wait_targets(payload) & queued
        ]

    @staticmethod
    def _dispatched_since(
        db: sqlite3.Connection,
        project: str,
        session: str,
        kinds: Sequence[str],
        seq: int,
        *,
        hourly: bool = False,
    ) -> bool:
        """Whether a review of the session of one of ``kinds`` was dispatched after the
        event ``seq``; with ``hourly``, one under the project's hourly calls, not a run's
        final review or the re-check after it (CR-48)."""
        return (
            db.execute(
                "SELECT 1 FROM control_events WHERE project=? AND subject_type='review' "
                "AND session=? AND kind='review.dispatched' AND seq>? "
                "AND json_extract(payload,'$.type') IN (SELECT value FROM json_each(?)) "
                "AND (? OR json_extract(payload,'$.final') IS NULL) LIMIT 1",
                (project, session, seq, dump(list(kinds)), int(not hourly)),
            ).fetchone()
            is not None
        )

    @staticmethod
    def _passed_over_in(db: sqlite3.Connection, project: str, session: str) -> bool:
        """Whether a re-check of the session waits for the hour's calls (``_recheck_waits``)
        and a review of its work under those calls was dispatched after the wait was
        recorded: one took its place while it waited (CR-42 as amended). A run's final
        review, with a budget of its own, takes none of the calls the re-check waits for."""
        return any(
            ReviewStore._dispatched_since(db, project, session, _AUTHOR_WORK, wait.seq, hourly=True)
            for wait in ReviewStore._recheck_waits(db, project, session)
        )

    def _reserved(self, db: sqlite3.Connection, project: str, session: str, recheck: int) -> int:
        """The calls of the project's hour a review of the session's work leaves its
        re-check (CR-42 as amended): once one has taken the place of a re-check while it
        waits for the hour's calls (``_passed_over_in``), every call the re-check may make
        (``recheck``); otherwise none. A re-check waits behind the session's work once,
        then the session's work waits behind it, its wait recorded, but for no more than
        ``RESERVE_HOLD_SECONDS``: other sessions, and final reviews outside the hourly
        calls, may keep the hour short of the re-check's calls for ever, and then one
        review of the work goes through on its own calls."""
        if not self._passed_over_in(db, project, session):
            return 0
        work = self._work_waiting(db, project, session)
        if work is not None and self.clock() - work.since >= RESERVE_HOLD_SECONDS:
            return 0
        return recheck

    def _unfit(
        self,
        db: sqlite3.Connection,
        project: str,
        session: str,
        review: str,
        unfit: Sequence[tuple[str, int]],
    ) -> None:
        """Record, for each queued re-check that did not fit a snapshot (``unfit``, each
        finding at its revision), a try a limit ended, the snapshot's bounds
        (``snapshot``), on ``review``, which reviews the session's work in its place: a
        re-check that never fits runs out its tries and says so, and its wait ends with
        each try, so that it holds none of the session's calls back (CR-42 as amended)."""
        from .findings import Findings

        findings = Findings(self)
        run = self.load_run(db, project, session, review)
        why = (
            "The re-check did not fit a review's snapshot: the finding, the places its fix "
            "names and what they pin together pass the bounds of one snapshot. Review "
            f"{review} reviewed the session's work in its place."
        )
        for finding, revision in unfit:
            current = findings.load_in(db, project, finding)
            if current["revision"] == revision:
                findings.inconclusive(db, run, current, why, counted=False, limit="snapshot")

    def _hourly(self, db: sqlite3.Connection, project: str) -> int:
        """The project's reviewer calls in the last hour, over all its sessions."""
        return int(
            db.execute(
                "SELECT count(*) FROM review_calls WHERE project=? AND created>?",
                (project, self.clock() - 3600),
            ).fetchone()[0]
        )

    def _left(self, project: str, config: ReviewConfig) -> int:
        """The calls of the project's hour a review dispatched now may use (``_spent``)."""
        with self.documents.control.read() as tx:
            hourly, held = self._spent(tx.sql, project)
        return config.calls_per_hour - hourly - held

    def _spent(self, db: sqlite3.Connection, project: str) -> tuple[int, int]:
        """What a review dispatched now cannot use of the project's hour: the calls of the
        last hour, and those its running reviews whose owners hold their leases may still
        make, each up to its own call limit (CR-31 as amended)."""
        (held,) = db.execute(
            "SELECT coalesce(sum(max(0,json_extract(config,'$.max_turns')-calls)),0) "
            "FROM review_runs WHERE project=? AND state='running' AND lease_until>?",
            (project, self.clock()),
        ).fetchone()
        return self._hourly(db, project), int(held)

    @staticmethod
    def _needs(
        db: sqlite3.Connection,
        project: str,
        session: str,
        plan: SnapshotPlan,
        config: ReviewConfig,
    ) -> int:
        """The calls the planned review needs left in the project's hour (``window_calls``):
        a re-check every call it may make, as when it was dispatched; an author-work
        review by the new items its window holds."""
        if plan.kind == "confirmation":
            return window_calls(config, 0, "confirmation")
        (items,) = snapshot_reads.items_in(db, project, session, [(plan.first, plan.selected_end)])
        return window_calls(config, items, plan.kind)

    def off(self, project: str, session: str, reason: str) -> bool:
        """Record that the session's reviews are off, and why, once: not when its latest
        such record has had no review dispatched since; whether it recorded it."""
        self.scope(project, session)
        with self.documents.control.write() as tx:
            db = tx.sql
            said = self.review_log.recent(db, project, session, "review.off", 1)
            started = self.review_log.recent(db, project, session, "review.dispatched", 1)
            if said and (not started or started[0].seq < said[0].seq):
                return False
            self.review_log.append(
                db,
                "review.off",
                project,
                session,
                session,
                {"reason": reason},
                datetime.fromtimestamp(self.clock(), UTC),
            )
        return True

    @staticmethod
    def confirmation_failed(db: sqlite3.Connection, project: str, session: str, key: str) -> bool:
        rows = db.execute(
            "SELECT state FROM review_runs WHERE project=? AND session=? "
            "AND confirmation_key=? AND state!='running' ORDER BY rowid DESC LIMIT ?",
            (project, session, key, CONFIRMATION_ATTEMPTS),
        ).fetchall()
        return len(rows) == CONFIRMATION_ATTEMPTS and all(
            r[0] in ("failed", "dropped") for r in rows
        )

    def event(
        self, db: sqlite3.Connection, project: str, session: str, kind: str, payload: Json
    ) -> None:
        """Record a review's (``review.*``) or a finding's (``finding.*``) event in the
        open change ``db``; its payload names the review or the finding."""
        at = datetime.fromtimestamp(self.clock(), UTC)
        if kind.startswith("finding."):
            self.finding_log.append(db, kind, project, session, payload["finding"], payload, at)
        else:
            self.review_log.append(db, kind, project, session, payload["review"], payload, at)

    def load_run(self, db: sqlite3.Connection, project: str, session: str, review: str) -> Json:
        identifier(review, "rev")
        cursor = db.execute(
            "SELECT * FROM review_runs WHERE project=? AND session=? AND review_id=?",
            (project, session, review),
        )
        row = cursor.fetchone()
        if row is None:
            raise DocumentError(NOT_FOUND, "no such review")
        names = [column[0] for column in cursor.description]
        return dict(zip(names, row, strict=True))

    def run(self, project: str, session: str, review: str) -> Json:
        self.scope(project, session)
        if self.documents.control.missing:
            raise DocumentError(NOT_FOUND, "no such review")
        with self.documents.control.read() as tx:
            db = tx.sql
            found = self.load_run(db, project, session, review)
            # The author's dismissals this review rejected, which its record counts (CR-43).
            found["dismissals_rejected"] = db.execute(
                "SELECT count(*) FROM review_records WHERE review_id=? AND kind='dismissal' "
                "AND json_extract(payload,'$.decision')='rejected'",
                (review,),
            ).fetchone()[0]
            # What an ended author-work review covered of its window (CR-31 as amended).
            covered = db.execute(
                "SELECT payload FROM review_records WHERE review_id=? AND kind='coverage' "
                "ORDER BY seq DESC LIMIT 1",
                (review,),
            ).fetchone()
        found["coverage"] = json.loads(covered[0]) if covered is not None else None
        found["config"] = json.loads(found["config"])
        found["classifier"] = json.loads(found["classifier"])
        found.pop("owner", None)
        found.pop("lease_until", None)
        return found

    @staticmethod
    def _span_complete(db: sqlite3.Connection, project: str, session: str, review: str) -> bool:
        row = db.execute(
            "SELECT json_extract(payload,'$.span_complete') FROM control_events "
            "WHERE project=? AND session=? AND kind='review.dispatched' AND "
            "subject_type='review' AND subject_id=? ORDER BY seq DESC LIMIT 1",
            (project, session, review),
        ).fetchone()
        return bool(row is not None and row[0] == 1)

    def span_complete(self, project: str, session: str, review: str) -> bool:
        """Whether the immutable dispatch covered every item in its selected prefix."""
        self.scope(project, session)
        with self.documents.control.read() as tx:
            return self._span_complete(tx.sql, project, session, review)

    def chronological_complete(self, project: str, session: str, review: str) -> bool:
        """Whether dispatch reached its then-current chronological feed end.

        This is narrower than ``coverage_complete``: clipped evidence or an incomplete
        document scan may make evidence coverage partial even at the feed's end.
        """
        self.scope(project, session)
        with self.documents.control.read() as tx:
            row = tx.sql.execute(
                "SELECT json_extract(payload,'$.chronological_complete') FROM "
                "control_events WHERE project=? AND session=? AND "
                "kind='review.dispatched' AND subject_type='review' AND subject_id=? "
                "ORDER BY seq DESC LIMIT 1",
                (project, session, review),
            ).fetchone()
            if row is not None and row[0] is not None:
                return row[0] == 1
            # Legacy dispatch records predate the dedicated bit. Full aggregate
            # coverage proves chronological coverage; partial legacy coverage cannot.
            found = tx.sql.execute(
                "SELECT coverage_complete FROM review_runs WHERE project=? AND session=? "
                "AND review_id=?",
                (project, session, review),
            ).fetchone()
            return bool(found and found[0] == 1)

    def renew(self, project: str, session: str, review: str, owner: str) -> None:
        with self.documents.control.write() as tx:
            db = tx.sql
            result = db.execute(
                (
                    "UPDATE review_runs SET lease_until=? WHERE project=? AND "
                    "session=? AND review_id=? AND owner=? AND state='running' AND lease_until>?"
                ),
                (self.clock() + LEASE_SECONDS, project, session, review, owner, self.clock()),
            )
            if not result.rowcount:
                raise DocumentError(CONFLICT, "review owner lease is no longer live")

    def owner(self, found: Json, owner: str) -> None:
        if (
            found["state"] != "running"
            or found["owner"] != owner
            or found["lease_until"] <= self.clock()
        ):
            raise DocumentError(POLICY_DENIED, "this reviewer no longer owns a live grant")

    def grant(self, project: str, session: str, review: str, owner: str) -> None:
        with self.documents.control.read() as tx:
            db = tx.sql
            self.owner(self.load_run(db, project, session, review), owner)

    def finish(
        self,
        project: str,
        session: str,
        review: str,
        owner: str,
        outcome: ReviewOutcome,
        summary: str,
        *,
        cap_reached: bool = False,
        require_expired: bool = False,
        unreviewed: Sequence[str] = (),
        exhausted: bool = False,
        deadline: bool = False,
        limit: str | None = None,
    ) -> None:
        """End a review. ``deadline``: the end of a run ended it at its time limit
        (CR-48): it covered nothing, its findings stay, and its window is recorded as
        unreviewed (reason ``deadline``) with the watermark past it, not left to retry;
        so is a final review's that ended without covering anything. ``limit``: the limit
        that ended it, as the reviewer's loop met it (``calls``, ``calls_per_hour``,
        ``tokens``, ``context``, ``time``, ``replay``, ``findings``), which its
        ``review.ended`` event and the re-checks it held record (CR-42 as amended).

        An author-work review that ends with a verdict covers its window up to the first
        new item it names ``unreviewed``, and, when it was told its budget
        was running out (``exhausted``), up to the first it did not examine (CR-31 as
        amended). The watermark moves to the end of what it covered, and a later review
        continues from there; its coverage stays complete, if it was, for what it covered:
        the ledger gate leaves out the items its coverage names unreviewed.

        A review without a verdict (a limit ended it, or it failed or was dropped), or
        whose verdict covered nothing, keeps its window, with incomplete coverage: the
        next attempt shrinks its evidence allowance based on the failure count, and three
        failures defer further attempts. Its window stays pending until a review with a
        verdict covers it; failure never silently certifies or skips evidence.
        """
        if outcome == "running":
            raise DocumentError(INVALID_REQUEST, "a review must end with an outcome")
        # The reviewer's own summary was checked when it gave it (runner.py); the
        # platform's can quote an error, which must not keep the review from ending.
        text(summary)
        verdict = outcome in ("passed", "findings", "inconclusive")
        with self.documents.control.write() as tx:
            db = tx.sql
            found = self.load_run(db, project, session, review)
            if found["state"] != "running" or found["owner"] != owner:
                raise DocumentError(CONFLICT, "review is no longer owned by this run")
            if require_expired and found["lease_until"] > self.clock():
                raise DocumentError(CONFLICT, "the review owner renewed its lease")
            if outcome != "dropped":
                self.owner(found, owner)
            # A pass stays a pass when an item was cut short, could not be read, or
            # backlog waits before its window (CR-49 as amended): its coverage names the
            # items partial and those unread, and an incomplete span keeps the review's
            # coverage_complete false, so the ledger gate credits no entry it held. One
            # that had nothing it could read is inconclusive.
            if outcome == "passed" and self._unread(db, found)[1]:
                outcome = "inconclusive"
            cap_reached = cap_reached or bool(found["cap_reached"])
            if cap_reached and outcome in ("passed", "findings", "inconclusive"):
                outcome = "capped"
            coverage: Json | None = None
            if found["kind"] != "confirmation" and outcome not in ("failed", "dropped"):
                coverage = self._coverage(
                    db, found, verdict=verdict, examined_only=exhausted, named=unreviewed
                )
                if coverage["through"] is None:
                    # Nothing covered: no verdict on anything, whatever the reviewer said.
                    outcome = "capped"
            db.execute(
                (
                    "UPDATE review_runs SET "
                    "state=?,summary=?,cap_reached=?,ended=?,lease_until=NULL WHERE "
                    "review_id=?"
                ),
                (outcome, summary, int(cap_reached), self.clock(), review),
            )
            if found["kind"] == "confirmation":
                self._undecided(
                    db, project, session, found, outcome, summary, verdict=verdict, limit=limit
                )
                if outcome in ("failed", "dropped") and self.confirmation_failed(
                    db, project, session, found["confirmation_key"]
                ):
                    self.event(
                        db,
                        project,
                        session,
                        "review.unreviewed",
                        {
                            "review": review,
                            "type": "confirmation",
                            "failures": 3,
                            "confirmation_key": found["confirmation_key"],
                        },
                    )
            elif deadline or is_final(found):
                # A final review leaves no retry window either: what it did not cover is
                # named, for a later final review, and the next checkpoint starts after it.
                db.execute(
                    "UPDATE review_windows SET watermark=max(watermark,?),retry_end=NULL "
                    "WHERE project=? AND session=?",
                    (found["end_seq"], project, session),
                )
                self.event(
                    db,
                    project,
                    session,
                    "review.unreviewed",
                    {
                        "review": review,
                        "type": found["kind"],
                        "start": found["start_seq"],
                        "end": found["end_seq"],
                        "reason": "deadline" if deadline else f"final_{outcome}",
                    },
                )
            elif coverage is None or coverage["through"] is None:
                window = db.execute(
                    "SELECT failures FROM review_windows WHERE project=? AND session=?",
                    (project, session),
                ).fetchone()
                failures = min(window[0] + 1, 3)
                db.execute(
                    "UPDATE review_windows SET retry_end=?,failures=? WHERE "
                    "project=? AND session=?",
                    (found["end_seq"], failures, project, session),
                )
                if failures == 3:
                    self.event(
                        db,
                        project,
                        session,
                        "review.deferred",
                        {
                            "review": review,
                            "start": found["start_seq"],
                            "end": found["end_seq"],
                            "reason": summary,
                            "retry_after_seconds": FAILURE_COOLDOWN_SECONDS,
                        },
                    )
            else:
                db.execute(
                    (
                        "UPDATE review_windows SET "
                        "watermark=max(watermark,?),retry_end=NULL,failures=0 WHERE "
                        "project=? AND session=?"
                    ),
                    (coverage["through"], project, session),
                )
                first = coverage.get("from")
                if is_final(found) and isinstance(first, int) and first > found["start_seq"]:
                    # Newest first, it covered back to ``first``: the rest is named.
                    self.event(
                        db,
                        project,
                        session,
                        "review.unreviewed",
                        {
                            "review": review,
                            "type": found["kind"],
                            "start": found["start_seq"],
                            "end": first - 1,
                            "reason": "final_budget",
                        },
                    )
            if found["kind"] != "confirmation" and (
                coverage is None or not verdict or coverage["through"] is None
            ):
                # No verdict, or nothing covered: what the review held is reviewed for no
                # ledger entry, and its window is reviewed again. A verdict credits what it
                # covered, the gate leaving out what its coverage names unreviewed (CR-31
                # as amended).
                db.execute(
                    "UPDATE review_runs SET coverage_complete=0 WHERE review_id=?", (review,)
                )
            if coverage is not None:
                db.execute(
                    "INSERT INTO review_records(review_id,kind,payload,created) "
                    "VALUES(?,'coverage',?,?)",
                    (review, dump(coverage), self.clock()),
                )
            self.event(
                db,
                project,
                session,
                "review.ended",
                {
                    "review": review,
                    "outcome": outcome,
                    **({"covered_through": coverage["through"]} if coverage is not None else {}),
                    **({"limit": limit} if limit is not None else {}),
                },
            )

    @staticmethod
    def _window_items(db: sqlite3.Connection, run: Json) -> list[tuple[int, list[str]]]:
        """An author-work review's new feed items: each feed position in its window and the
        evidence IDs that copy it, in feed order. Context it carries from before the
        watermark, findings, the plan and derived items are none of them."""
        grouped: dict[int, list[str]] = {}
        for evidence, seq in db.execute(
            "SELECT e.evidence_id,f.seq FROM review_evidence e JOIN review_feed f "
            "ON f.project=? AND f.session=? AND f.seq>=? AND f.seq<=? AND f.kind=e.kind "
            "AND f.locator=e.locator AND f.sha256=e.sha256 WHERE e.review_id=? "
            "ORDER BY f.seq,e.ordinal",
            (run["project"], run["session"], run["start_seq"], run["end_seq"], run["review_id"]),
        ):
            grouped.setdefault(seq, []).append(evidence)
        return sorted(grouped.items())

    @staticmethod
    def _unread(db: sqlite3.Connection, run: Json) -> tuple[list[str], bool]:
        """The new items of an author-work review's window, or any items of a re-check,
        that hold no content to read (CR-49 as amended): an artifact whose text could not
        be copied, an observation left out for its size (``omitted``) or one that was not
        observed (CR-50); and whether the review had nothing else to read: a re-check
        given any such item, or a window whose new items are all such. An item cut short,
        which keeps its head and tail, is read; so is a window's file recorded by its hash,
        by reference (``_by_hash``), but not a re-check's, whose places are read whole."""
        rows = [
            evidence
            for (evidence,) in db.execute(
                "SELECT evidence_id FROM review_evidence WHERE review_id=? AND complete=0 "
                "AND ((kind='artifact' AND coalesce(json_extract(payload,'$.availability'),"
                "'text')!='text') OR json_type(payload,'$.omitted') IS NOT NULL "
                "OR json_extract(payload,'$.contents') LIKE 'Unavailable:%') ORDER BY ordinal",
                (run["review_id"],),
            )
        ]
        if not rows or run["kind"] == "confirmation":
            return rows, bool(rows)
        window = {e for _, copies in ReviewStore._window_items(db, run) for e in copies}
        hashed = ReviewStore._by_hash(db, run["review_id"])
        unread = [evidence for evidence in rows if evidence in window and evidence not in hashed]
        return unread, bool(window) and window <= set(unread)

    @staticmethod
    def _by_hash(db: sqlite3.Connection, review: str) -> dict[str, str | None]:
        """The files the review holds that the artifact store recorded by their hash, their
        bytes not kept (``hash_only``, CR-49 as amended), each by its evidence ID, with the
        ``agent_read`` item the review was given of it, the agent's own reads, or None:
        read by reference."""
        given = {
            dump(stored_json(locator).get("agent_read")): evidence
            for evidence, locator in db.execute(
                "SELECT evidence_id,locator FROM review_evidence WHERE review_id=? "
                "AND kind='agent_read'",
                (review,),
            )
        }
        found: dict[str, str | None] = {}
        for evidence, locator in db.execute(
            "SELECT evidence_id,locator FROM review_evidence WHERE review_id=? AND "
            "kind='artifact' AND json_extract(payload,'$.availability')='hash_only'",
            (review,),
        ):
            pinned = cast(Json, stored_json(locator).get("artifact") or {})
            key = dump({k: pinned.get(k) for k in ("artifact_id", "revision", "sha256")})
            found[evidence] = given.get(key)
        return found

    @staticmethod
    def _examined(db: sqlite3.Connection, review: str) -> set[str]:
        """The evidence the reviewer examined: what it read, and what a call of its that
        succeeded named, a checked claim's evidence, a finding's or a decision's anchors,
        an image it viewed or a citation's source. A file recorded by its hash is examined
        when the agent's reads of it are."""
        found = {
            evidence
            for (evidence,) in db.execute(
                "SELECT evidence_id FROM review_reads WHERE review_id=?", (review,)
            )
        }
        for (payload,) in db.execute(
            "SELECT payload FROM review_records WHERE review_id=? AND kind='tool'", (review,)
        ):
            record = stored_json(payload)
            result = record.get("result")
            try:
                arguments: object = jsontext.loads(str(record.get("arguments") or "{}"))
            except ValueError:
                continue
            if not isinstance(arguments, dict) or not isinstance(result, dict):
                continue
            if "error" in result:
                continue
            given = cast(Json, arguments)
            named: list[object] = [given.get("source")]
            evidence = given.get("evidence")
            named.extend(cast(list[object], evidence) if isinstance(evidence, list) else [evidence])
            anchors = given.get("anchors")
            if isinstance(anchors, list):
                named.extend(
                    cast(Json, a).get("evidence")
                    for a in cast(list[object], anchors)
                    if isinstance(a, dict)
                )
            found.update(n for n in named if isinstance(n, str))
        found.update(
            evidence
            for evidence, read in ReviewStore._by_hash(db, review).items()
            if read is not None and read in found
        )
        return found

    def _coverage(
        self,
        db: sqlite3.Connection,
        run: Json,
        *,
        verdict: bool,
        examined_only: bool,
        named: Sequence[str],
    ) -> Json:
        """What an ending author-work review covered: ``through``, the feed position up to
        which it covered its window (its end when it covered every new item), or None when
        it covered none, and ``from``, the first it covered; the new items it covered,
        those it left unreviewed, those it examined, those cut short or with nothing to
        read (``partial``), and of these the ones with nothing to read (``unread``,
        ``_unread``), and the files recorded by their hash, read through the agent's own
        reads (``agent_read``) or by reference (``by_reference``, ``_by_hash``). Without a
        verdict it covered none. With one, a new item is covered when the reviewer did not
        name it unreviewed and, when only what it examined counts, examined it
        (``_examined``). A checkpoint covers its window in feed order, up to the first item
        it did not cover; a final review newest first, back to the first it did not cover
        (CR-48)."""
        items = self._window_items(db, run)
        final = is_final(run)
        examined = self._examined(db, run["review_id"])
        unnamed = set(named)
        covered: list[str] = []
        unreviewed: list[str] = []
        through: int | None = None
        first: int | None = None
        for seq, copies in reversed(items) if final else items:
            if (
                verdict
                and not unreviewed
                and not unnamed & set(copies)
                and (not examined_only or examined & set(copies))
            ):
                covered.extend(copies)
                if final:
                    through, first = run["end_seq"], seq
                else:
                    through, first = seq, run["start_seq"]
            else:
                if final and not unreviewed and through is not None:
                    # Covered back to the item after this one: the rows between, an
                    # action or a raw source, are in the covered range, not a gap.
                    first = seq + 1
                unreviewed.extend(copies)
        if verdict and not unreviewed:
            through, first = run["end_seq"], run["start_seq"]
        window = {e for _, copies in items for e in copies}
        partial = [
            evidence
            for (evidence,) in db.execute(
                "SELECT evidence_id FROM review_evidence WHERE review_id=? AND complete=0 "
                "ORDER BY ordinal",
                (run["review_id"],),
            )
            if evidence in window
        ]
        hashed = {e: read for e, read in self._by_hash(db, run["review_id"]).items() if e in window}
        return {
            "through": through,
            "from": first,
            "end": run["end_seq"],
            "partial": partial,
            "unread": ReviewStore._unread(db, run)[0],
            "agent_read": [e for e, read in hashed.items() if read is not None],
            "by_reference": [e for e, read in hashed.items() if read is None],
            "verdict": verdict,
            "examined_only": examined_only,
            "covered": covered,
            "unreviewed": unreviewed,
            "examined": [e for _, copies in items for e in copies if e in examined],
            "named": sorted(unnamed),
        }

    def _undecided(
        self,
        db: sqlite3.Connection,
        project: str,
        session: str,
        run: Json,
        outcome: str,
        summary: str,
        *,
        verdict: bool,
        limit: str | None,
    ) -> None:
        """Record each re-check this review held and did not answer as inconclusive, and
        why: it was capped, failed, or gave no answer with a valid anchor (CR-42), with the
        limit that ended it, if one did. A review that reached a verdict uses up one of a
        finding's tries; one a limit, the project's hourly calls among them, a failure or
        a restart ended, one of a bound of its own (CR-42 as amended)."""
        from .findings import Findings

        findings = Findings(self)
        why = clipped(
            f"The re-check ended {outcome} without an answer with a valid anchor: {summary}",
            2000,
        )
        for finding, revision in db.execute(
            "SELECT finding_id,revision FROM review_confirmation_targets WHERE review_id=? "
            "ORDER BY rowid",
            (run["review_id"],),
        ).fetchall():
            # A target may be a stale finding of an earlier session (CR-44).
            current = findings.load_in(db, project, finding)
            if current["revision"] == revision:
                findings.inconclusive(db, run, current, why, counted=verdict, limit=limit)

    def recover(self, project: str, session: str) -> int:
        """Drop only expired owners, never another live harness process's review."""
        self.scope(project, session)
        with self.documents.control.read() as tx:
            db = tx.sql
            rows = list(
                db.execute(
                    (
                        "SELECT review_id,owner FROM review_runs WHERE project=? AND "
                        "session=? AND state='running' AND lease_until<=?"
                    ),
                    (project, session, self.clock()),
                )
            )
        for review, owner in rows:
            try:
                self.finish(
                    project,
                    session,
                    review,
                    owner,
                    "dropped",
                    "The review owner lease expired before a durable outcome.",
                    require_expired=True,
                )
            except DocumentError as error:
                if error.kind != CONFLICT:
                    raise
        return len(rows)

    def record(
        self, project: str, session: str, review: str, kind: str, payload: Json, *, owner: str
    ) -> None:
        encoded = dump(payload)
        if len(encoded.encode()) > MAX_ITEM_BYTES:
            raise DocumentError(INVALID_REQUEST, "review record exceeds its bound")
        with self.documents.control.write() as tx:
            db = tx.sql
            found = self.load_run(db, project, session, review)
            self.owner(found, owner)
            db.execute(
                "INSERT INTO review_records(review_id,kind,payload,created) VALUES(?,?,?,?)",
                (review, kind, encoded, self.clock()),
            )

    def reserve_call(
        self,
        project: str,
        session: str,
        review: str,
        estimated_tokens: int,
        *,
        owner: str,
        prompt_provenance: ReviewerProvenance | None = None,
    ) -> int | None:
        """Reserve before await, sharing the hourly project and per-review budgets."""
        if type(estimated_tokens) is not int or not 1 <= estimated_tokens <= 1000000000:
            raise DocumentError(INVALID_REQUEST, "invalid reviewer token reservation")
        pin = encode_provenance(prompt_provenance) if prompt_provenance is not None else None
        with self.documents.control.write() as tx:
            db = tx.sql
            found = self.load_run(db, project, session, review)
            self.owner(found, owner)
            if (
                prompt_provenance is not None
                and found["rubric"] != prompt_provenance.rubric_version
            ):
                raise DocumentError(CONFLICT, "reviewer rubric version changed before reservation")
            config = ReviewConfig.model_validate_json(found["config"])
            count = self._hourly(db, project)
            if found["calls"]:
                # The prompt's provenance is the review's, recorded with its first call.
                pin = None
            if (
                found["state"] != "running"
                or (count >= config.calls_per_hour and not is_final(found))
                or found["calls"] >= config.max_turns
                or (
                    config.token_budget is not None
                    and max(
                        found["estimated_tokens"], found["input_tokens"] + found["output_tokens"]
                    )
                    + estimated_tokens
                    > config.token_budget
                )
            ):
                return None
            cursor = db.execute(
                (
                    "INSERT INTO "
                    "review_calls(project,review_id,created,estimated_tokens,prompt_provenance) "
                    "VALUES(?,?,?,?,?)"
                ),
                (project, review, self.clock(), estimated_tokens, pin),
            )
            db.execute(
                (
                    "UPDATE review_runs SET "
                    "calls=calls+1,estimated_tokens=estimated_tokens+? WHERE "
                    "review_id=?"
                ),
                (estimated_tokens, review),
            )
            return cursor.lastrowid

    def calls_left(
        self, project: str, session: str, review: str, estimated_tokens: int
    ) -> tuple[int, str]:
        """How many more calls the review can make, the next of ``estimated_tokens``
        included, by the tightest of its call limit, the project's hourly calls and its
        token budget, if it has one; and which limit that is (CR-31 as amended)."""
        found = self.run(project, session, review)
        config = ReviewConfig.model_validate(found["config"])
        with self.documents.control.read() as tx:
            hourly = self._hourly(tx.sql, project)
        left = [(config.max_turns - found["calls"], "calls")]
        if not is_final(found):
            left.append((config.calls_per_hour - hourly, "calls_per_hour"))
        if config.token_budget is not None:
            used = max(found["estimated_tokens"], found["input_tokens"] + found["output_tokens"])
            left.append(((config.token_budget - used) // max(1, estimated_tokens), "tokens"))
        return min(left)

    def refusal(
        self,
        project: str,
        session: str,
        review: str,
        estimated_tokens: int,
        *,
        told: str | None = None,
    ) -> tuple[str, str]:
        """Why ``reserve_call`` refused a call of ``estimated_tokens``: the limit
        (``state``, ``calls_per_hour``, ``calls`` or ``tokens``), and in words, with what
        the review and the project used of it, for its summary (lab 38). With ``told``,
        the limit the review was told left it no call after its last, which is the one
        given (CR-42 as amended). Otherwise the one that refuses the call now; when none
        does, the hourly calls, the one limit that lapses, which refused it before the
        hour rolled over."""
        found = self.run(project, session, review)
        config = ReviewConfig.model_validate(found["config"])
        with self.documents.control.read() as tx:
            hourly = self._hourly(tx.sql, project)
        used = max(found["estimated_tokens"], found["input_tokens"] + found["output_tokens"])
        calls = f"after {found['calls']} {'call' if found['calls'] == 1 else 'calls'}"
        if told is None and found["state"] != "running":
            return "state", f"The review was no longer running ({found['state']}) {calls}."
        limit = told
        if limit is None:
            if hourly >= config.calls_per_hour and not is_final(found):
                limit = "calls_per_hour"
            elif found["calls"] >= config.max_turns:
                limit = "calls"
            elif config.token_budget is not None and used + estimated_tokens > config.token_budget:
                limit = "tokens"
            else:
                limit = "calls_per_hour"
        if limit == "calls":
            return limit, (
                f"The review's call limit was reached: {config.max_turns} calls without an outcome."
            )
        if limit == "tokens":
            return limit, (
                f"The review's token budget was reached: {used:,} of "
                f"{config.token_budget or 0:,} tokens used {calls}, and the next call needed "
                f"about {estimated_tokens:,} more."
            )
        if hourly >= config.calls_per_hour:
            return limit, (
                f"The project's reviewer call cap was reached: {hourly} of "
                f"{config.calls_per_hour} calls in the last hour, {calls} of this review."
            )
        return limit, (
            f"The project's reviewer call cap was reached: {config.calls_per_hour} calls in "
            f"an hour, {calls} of this review; the hour has rolled over since."
        )

    def call_provenance(self, project: str, session: str, review: str, call: int) -> ProvenanceRead:
        """Read one scoped bounded pin, including readonly pre-migration history. A review
        records its prompt's provenance with its first call: a later call's is that one's,
        and a call of a review with none is legacy."""
        self.scope(project, session)
        identifier(review, "rev")
        if type(call) is not int or not 1 <= call <= 2**63 - 1:
            raise DocumentError(INVALID_REQUEST, "invalid reviewer reservation ID")
        if self.documents.control.missing:
            return ProvenanceRead("absent")
        with self.documents.control.read() as tx:
            row = tx.sql.execute(
                "SELECT CASE WHEN c.prompt_provenance IS NULL THEN 0 "
                "WHEN typeof(c.prompt_provenance)='text' "
                "AND length(CAST(c.prompt_provenance AS BLOB))<=? THEN 1 ELSE 2 END,"
                "CASE WHEN typeof(c.prompt_provenance)='text' "
                "AND length(CAST(c.prompt_provenance AS BLOB))<=? "
                "THEN CAST(c.prompt_provenance AS BLOB) ELSE NULL END,"
                "r.rubric FROM review_calls c JOIN review_runs r "
                "ON c.review_id=r.review_id AND c.project=r.project "
                "WHERE r.project=? AND r.session=? AND r.review_id=? AND c.seq=? LIMIT 1",
                (MAX_PROVENANCE_BYTES, MAX_PROVENANCE_BYTES, project, session, review, call),
            ).fetchone()
            if row is not None and row[0] == 0:
                first = tx.sql.execute(
                    "SELECT CASE WHEN typeof(prompt_provenance)='text' "
                    "AND length(CAST(prompt_provenance AS BLOB))<=? THEN 1 ELSE 2 END,"
                    "CASE WHEN typeof(prompt_provenance)='text' "
                    "AND length(CAST(prompt_provenance AS BLOB))<=? "
                    "THEN CAST(prompt_provenance AS BLOB) ELSE NULL END FROM review_calls "
                    "WHERE project=? AND review_id=? AND seq<? AND prompt_provenance IS NOT NULL "
                    "ORDER BY seq LIMIT 1",
                    (MAX_PROVENANCE_BYTES, MAX_PROVENANCE_BYTES, project, review, call),
                ).fetchone()
                if first is not None:
                    row = (*first, row[2])
        if row is None:
            return ProvenanceRead("absent")
        if row[0] == 0:
            return ProvenanceRead("legacy")
        if row[0] == 1:
            try:
                pin = ReviewerProvenance.model_validate_json(row[1])
                if pin.rubric_version == row[2]:
                    return ProvenanceRead("complete", pin)
            except ValueError:
                pass
        return ProvenanceRead("corrupt")

    def call_usage(
        self,
        project: str,
        session: str,
        review: str,
        call: int,
        *,
        model: str | None,
        input_tokens: int | None,
        output_tokens: int | None,
        owner: str,
        cost: float | None = None,
        cost_source: CostSource | None = None,
        intent_id: str | None = None,
    ) -> None:
        """What the call used and cost, with where the cost came from (the gateway, or
        its model information): the project's cost and its daily limit count it
        (run-service spec RS-6a)."""
        if any(
            value is not None and (type(value) is not int or not 0 <= value <= 1000000000)
            for value in (input_tokens, output_tokens)
        ) or not _reported_cost(cost):
            raise DocumentError(INVALID_REQUEST, "invalid provider usage")
        with self.documents.control.write() as tx:
            db = tx.sql
            self.owner(self.load_run(db, project, session, review), owner)
            updated = db.execute(
                (
                    "UPDATE review_calls SET "
                    "input_tokens=?,output_tokens=?,resolved_model=?,cost=?,cost_source=?,"
                    "answered=1 "
                    "WHERE seq=? AND project=? AND review_id=? AND answered=0"
                ),
                (
                    input_tokens,
                    output_tokens,
                    clipped(model, 256) if model else None,
                    cost,
                    source_of(cost, cost_source),
                    call,
                    project,
                    review,
                ),
            )
            from sandbox_science.orchestrator.continuity.materializations import link

            link(db, "review_calls", call, intent_id)
            if updated.rowcount:
                # What the call used replaces its estimate, so the budget counts the
                # provider's usage rather than the estimates' overreach (lab 38).
                estimate = db.execute(
                    "SELECT estimated_tokens FROM review_calls WHERE seq=?", (call,)
                ).fetchone()[0]
                used = estimate if input_tokens is None else input_tokens + (output_tokens or 0)
                db.execute(
                    (
                        "UPDATE review_runs SET input_tokens=input_tokens+?,"
                        "output_tokens=output_tokens+?,resolved_model=coalesce(?,resolved_model),"
                        "estimated_tokens=max(estimated_tokens-?,0)+? WHERE review_id=?"
                    ),
                    (
                        input_tokens or 0,
                        output_tokens or 0,
                        clipped(model, 256) if model else None,
                        estimate,
                        used,
                        review,
                    ),
                )
                config = ReviewConfig.model_validate_json(
                    self.load_run(db, project, session, review)["config"]
                )
                if config.token_budget is not None:
                    db.execute(
                        "UPDATE review_runs SET cap_reached=1 WHERE review_id=? "
                        "AND input_tokens+output_tokens>=?",
                        (review, config.token_budget),
                    )

    def manifest(
        self, project: str, session: str, review: str, *, after: int = 0, limit: int = 10
    ) -> Json:
        if type(after) is not int or after < 0 or after > 1000000:
            raise DocumentError(INVALID_REQUEST, "invalid manifest cursor")
        if type(limit) is not int or not 1 <= limit <= MANIFEST_PAGE:
            raise DocumentError(INVALID_REQUEST, f"manifest limit is 1 to {MANIFEST_PAGE}")
        found = self.run(project, session, review)
        with self.documents.control.read() as tx:
            db = tx.sql
            rows = list(
                db.execute(
                    (
                        "SELECT evidence_id,ordinal,kind,locator,sha256,complete FROM ("
                        "SELECT evidence_id,ordinal,kind,locator,sha256,complete FROM "
                        "review_evidence WHERE review_id=? UNION ALL "
                        "SELECT e.evidence_id,g.ordinal,e.kind,e.locator,e.sha256,e.complete "
                        "FROM review_grants g JOIN review_evidence e USING(evidence_id) "
                        "WHERE g.review_id=?) WHERE ordinal>? ORDER BY ordinal LIMIT ?"
                    ),
                    (review, review, after, limit + 1),
                )
            )
            new: set[str] = (
                {e for _, copies in self._window_items(db, found) for e in copies}
                if found["kind"] != "confirmation"
                else set()
            )
        return {
            "review": found,
            "evidence": [
                {
                    "evidence": r[0],
                    "ordinal": r[1],
                    "kind": r[2],
                    "locator": stored_json(r[3]),
                    "sha256": r[4],
                    "complete": bool(r[5]),
                    # The window's own evidence, which its coverage counts (CR-31 as amended).
                    "new": r[0] in new,
                }
                for r in rows[:limit]
            ],
            "next_after": rows[limit - 1][1] if len(rows) > limit else None,
        }

    def evidence(self, project: str, session: str, review: str, evidence: str) -> Json:
        self.scope(project, session)
        identifier(evidence, "ev")
        with self.documents.control.read() as tx:
            db = tx.sql
            self.load_run(db, project, session, review)
            row = db.execute(
                (
                    "SELECT kind,locator,payload,sha256,complete FROM review_evidence "
                    "WHERE evidence_id=? AND (review_id=? OR EXISTS(SELECT 1 FROM "
                    "review_grants g WHERE g.review_id=? AND "
                    "g.evidence_id=review_evidence.evidence_id))"
                ),
                (evidence, review, review),
            ).fetchone()
        if row is None:
            raise DocumentError(NOT_FOUND, "evidence is outside this snapshot")
        location = stored_json(row[1])
        payload = stored_json(row[2])
        if row[0] == "artifact" and payload.get("projection") == 1:
            from .artifacts import artifact_text

            if (artifact_text(location, payload) is not None) != bool(row[4]):
                raise DocumentError(
                    CONFLICT, "artifact availability differs from evidence coverage"
                )
        return {
            "evidence": evidence,
            "kind": row[0],
            "locator": location,
            "payload": payload,
            "sha256": row[3],
            "complete": bool(row[4]),
        }

    def artifact_pin(
        self,
        project: str,
        session: str,
        reference: ArtifactRevisionRef,
    ) -> tuple[Json, Json, bool]:
        """Grant only an exact canonical artifact already observed for this session."""
        self.scope(project, session)
        if reference.project_id != project:
            raise DocumentError(NOT_FOUND, "artifact evidence is outside this project")
        with self.documents.control.read() as tx:
            db = tx.sql
            row = db.execute(
                "SELECT locator,payload,sha256,complete FROM review_feed "
                "WHERE project=? AND session=? AND kind='artifact' "
                "AND CASE WHEN json_valid(locator) THEN "
                "json_extract(locator,'$.artifact.artifact_id') END=? "
                "AND CASE WHEN json_valid(locator) THEN "
                "json_extract(locator,'$.artifact.revision') END=? ORDER BY seq LIMIT 1",
                (project, session, reference.artifact_id, reference.revision),
            ).fetchone()
        if row is None:
            raise DocumentError(NOT_FOUND, "exact artifact revision has no session evidence grant")
        location, payload = stored_json(row[0]), stored_json(row[1])
        if ArtifactRevisionRef.model_validate(location.get("artifact")) != reference:
            raise DocumentError(
                CONFLICT, "claimed artifact reference differs from session evidence"
            )
        from .artifacts import artifact_text

        if (artifact_text(location, payload) is not None) != bool(row[3]):
            raise DocumentError(CONFLICT, "artifact availability differs from evidence coverage")
        return location, payload, bool(row[3])

    def read_evidence(
        self,
        project: str,
        session: str,
        review: str,
        evidence: str,
        *,
        start: int = 0,
        count: int = 16000,
        block: object = None,
        owner: str | None = None,
    ) -> Json:
        if (
            type(start) is not int
            or type(count) is not int
            or not 0 <= start <= 100000000
            or not 1 <= count <= 16000
            or (
                block is not None
                and (not isinstance(block, str) or re.fullmatch(r"b[0-9]{1,9}", block) is None)
            )
        ):
            raise DocumentError(INVALID_REQUEST, "invalid evidence slice")
        item = self.evidence(project, session, review, evidence)
        locator = item["locator"]
        if item["kind"] == "document":
            revision = self.documents.revision(project, locator["document"], locator["revision"])
            if revision.info.sha256 != locator["sha256"]:
                raise DocumentError(CONFLICT, "pinned document digest changed")
            source = revision.text
            if not source:
                source = dump(
                    {"empty_document_revision": locator, "tombstone": revision.info.tombstone}
                )
            if block is not None:
                mapped = self.documents.mapped(project, locator["document"], locator["revision"])
                index = mapped.index(block)
                if index is None:
                    raise DocumentError(NOT_FOUND, "block is outside the pinned revision")
                b = mapped.parsed.blocks[index]
                source = mapped.parsed.text[b.start : b.end]
        else:
            if block is not None:
                raise DocumentError(INVALID_REQUEST, "block locators apply to documents only")
            source = dump(item["payload"])
            if item["kind"] == "artifact" and item["payload"].get("projection") == 1:
                from .artifacts import artifact_text

                copied = artifact_text(item["locator"], item["payload"])
                if copied is not None:
                    source = copied
                    # An empty source remains exact; exposure is recorded separately.
            elif item["kind"] == "agent_read" and isinstance(item["payload"].get("text"), str):
                # The agent's report of a file recorded by its hash, which the result
                # labels as the agent's (CR-49 as amended).
                source = item["payload"]["text"]

        result: Json = {
            "evidence": evidence,
            "sha256": item["sha256"],
            "locator": {**locator, "block": block, "start": start},
            "text": source[start : start + count],
            "start": start,
            "next_start": start + count if start + count < len(source) else None,
            "total_characters": len(source),
            "complete": item["complete"],
        }
        if item["kind"] == "artifact" and item["payload"].get("projection") == 1:
            result["source_sha256"] = locator.get("artifact", {}).get("sha256")
            result["availability"] = item["payload"].get("availability")
            result["locator"]["empty_source"] = source == "" and item["complete"]
        if item["kind"] == "agent_read":
            result["reported"] = item["payload"].get("label")
        result["locator"]["returned_characters"] = len(result["text"])
        result["locator"]["total_characters"] = len(source)
        if owner is None:
            return result
        with self.documents.control.write() as tx:
            db = tx.sql
            found = self.load_run(db, project, session, review)
            self.owner(found, owner)
            if not result["text"] and not result["locator"].get("empty_source"):
                return result
            db.execute(
                (
                    "INSERT INTO "
                    "review_reads(review_id,evidence_id,locator,sha256,created) "
                    "VALUES(?,?,?,?,?)"
                ),
                (review, evidence, dump(result["locator"]), item["sha256"], self.clock()),
            )
        return result

    def read_request(
        self,
        project: str,
        session: str,
        review: str,
        *,
        entry: str | None = None,
        page: int = 0,
        start: int = 0,
        count: int = 16000,
        owner: str | None = None,
    ) -> Json:
        """A message the user wrote, or an answer of the user's with its question and
        options, whole, in slices of ``count`` characters, by the ID the review's request
        item names (CR-48 as amended); or, with no ``entry``, a page of
        ``REQUEST_PAGE`` of the user's entries, each its ID, kind, time and length, so
        that a grouped range can be read. Only the user's own entries, up to the newest
        the review's request item names; a read is recorded as one of the request item's."""

        if (
            type(start) is not int
            or type(count) is not int
            or type(page) is not int
            or not 0 <= start <= 100000000
            or not 1 <= count <= 16000
            or not 0 <= page <= 100000
        ):
            raise DocumentError(INVALID_REQUEST, "invalid request read")
        with self.documents.control.read() as tx:
            db = tx.sql
            self.load_run(db, project, session, review)
            held = db.execute(
                "SELECT evidence_id,sha256,payload FROM review_evidence WHERE review_id=? "
                "AND kind='request' LIMIT 1",
                (review,),
            ).fetchone()
            if held is None:
                raise DocumentError(NOT_FOUND, "this review holds no request item")
            # The entries as they stood at dispatch: up to the newest the item names.
            named = {
                str(e.get("answer_to") or e.get("message") or e.get("last"))
                for e in cast(list[Json], stored_json(held[2]).get("messages", []))
            }
            entries = snapshot_reads.request_entries(db, project, session)
            last = max(
                (i for i, e in enumerate(entries) if snapshot_reads.entry_id(e) in named),
                default=-1,
            )
            entries = entries[: last + 1]
        if entry is None:
            listed = entries[page * REQUEST_PAGE : (page + 1) * REQUEST_PAGE]
            result: Json = {
                "entries": [
                    {
                        "id": snapshot_reads.entry_id(e),
                        "kind": "answer" if "answer_to" in e else "message",
                        "at": e.get("at"),
                        "characters": len(dump(e)),
                    }
                    for e in listed
                ],
                "next_page": page + 1 if (page + 1) * REQUEST_PAGE < len(entries) else None,
            }
            locator: Json = {"request_page": page}
        else:
            whole = next((e for e in entries if snapshot_reads.entry_id(e) == entry), None)
            if whole is None:
                raise DocumentError(
                    NOT_FOUND, f"{entry} is no message or answer of the user's in this review"
                )
            source = whole["text"] if "answer_to" not in whole else dump(whole)
            text = str(source)
            result = {
                "entry": entry,
                "text": text[start : start + count],
                "start": start,
                "next_start": start + count if start + count < len(text) else None,
                "total_characters": len(text),
            }
            locator = {"request_entry": entry, "start": start, "returned": len(result["text"])}
        if owner is not None:
            with self.documents.control.write() as tx:
                self.owner(self.load_run(tx.sql, project, session, review), owner)
                tx.sql.execute(
                    "INSERT INTO review_reads(review_id,evidence_id,locator,sha256,created) "
                    "VALUES(?,?,?,?,?)",
                    (review, held[0], dump(locator), held[1], self.clock()),
                )
        return result

    def records(self, project: str, session: str, review: str, *, after: int = 0) -> Json:
        if type(after) is not int or not 0 <= after <= 999999999:
            raise DocumentError(INVALID_REQUEST, "invalid review record cursor")
        with self.documents.control.read() as tx:
            db = tx.sql
            self.load_run(db, project, session, review)
            values: list[Json] = []
            size = 0
            more = False
            for seq, kind, payload, created in db.execute(
                "SELECT seq,kind,payload,created FROM review_records WHERE review_id=? "
                "AND seq>? ORDER BY seq LIMIT 21",
                (review, after),
            ):
                added = len(payload.encode()) + 256
                if len(values) == 20 or (values and size + added > 1024 * 1024):
                    more = True
                    break
                values.append(
                    {
                        "sequence": seq,
                        "kind": kind,
                        "payload": json.loads(payload),
                        "created": created,
                    }
                )
                size += added
        return {"records": values, "next_after": values[-1]["sequence"] if more else None}

    def listing(self, project: str, session: str, *, after: str | None = None) -> Json:
        self.scope(project, session)
        if after is not None:
            identifier(after, "rev")
        if self.documents.control.missing:
            return {
                "reviews": [],
                "next_after": None,
                "unreviewed": [],
                "waiting": None,
                "off": None,
                "coverage": self.coverage(project, session),
            }
        config, _ = self.config(project)
        with self.documents.control.read() as tx:
            db = tx.sql
            cursor = db.execute("SELECT coalesce(max(rowid),0)+1 FROM review_runs").fetchone()[0]
            if after is not None:
                row = db.execute(
                    "SELECT rowid FROM review_runs WHERE project=? AND session=? AND review_id=?",
                    (project, session, after),
                ).fetchone()
                if row is None:
                    raise DocumentError(NOT_FOUND, "no such review cursor")
                cursor = row[0]
            ids = [
                r[0]
                for r in db.execute(
                    (
                        "SELECT review_id FROM review_runs WHERE project=? AND session=? "
                        "AND rowid<? ORDER BY rowid DESC LIMIT 51"
                    ),
                    (project, session, cursor),
                )
            ]
            # A range a later review covered is no longer listed (CR-48).
            reviewed = snapshot_reads.reviewed_ranges(db, project, session)
            unreviewed = [
                event.payload
                for event in self.review_log.recent(db, project, session, "review.unreviewed", 50)
                if not self._covered_range(db, project, session, reviewed, event.payload)
            ]
            # A deferral no review was dispatched after: the session's work is waiting.
            deferred = self.review_log.recent(db, project, session, "review.deferred", 1)
            started = self.review_log.recent(db, project, session, "review.dispatched", 1)
            waiting = (
                {**deferred[0].payload, "since": deferred[0].time.timestamp()}
                if deferred
                and (not started or started[0].seq < deferred[0].seq)
                and deferred[0].payload.get("reason") != "calls_per_hour"
                else None
            )
            # A wait for the hour's calls lasts until a review that answers it: the oldest
            # open wait of the session's re-checks, which its work waits behind once a
            # review of that work took a re-check's place, shown with the work's own wait,
            # or else its work's (CR-42 as amended). Recorded once; their calls are given as
            # they stand now (CR-31 as amended).
            hourly, held = self._spent(db, project)
            work = self._work_waiting(db, project, session)
            reserved = self._reserved(db, project, session, window_calls(config, 0, "confirmation"))
            worked: Json | None = None
            if work is not None:
                kind = cast(ReviewType, work.payload.get("type") or "checkpoint")
                worked = {
                    **{k: v for k, v in work.payload.items() if k != "reserved"},
                    "since": work.since,
                    "calls": hourly,
                    "running": held,
                    "needed": self._estimated(db, project, session, kind, config) + reserved,
                    **({"reserved": reserved} if reserved else {}),
                    "limit": config.calls_per_hour,
                }
            waits = self._recheck_waits(db, project, session)
            if waits:
                queued = {
                    (finding, revision)
                    for _, finding, revision in self._targets(
                        db, project, session, 0, _WAIT_TARGETS
                    )
                }
                named = {target for wait in waits for target in _wait_targets(wait.payload)}
                first = waits[0]
                waiting = {
                    **{k: v for k, v in first.payload.items() if k != "targets"},
                    "since": first.since,
                    "calls": hourly,
                    "running": held,
                    "needed": self._estimated(db, project, session, "confirmation", config),
                    "limit": config.calls_per_hour,
                    "findings": sorted({finding for finding, _ in named & queued}),
                    **({"work": worked} if worked is not None else {}),
                }
            elif worked is not None:
                waiting = worked
            # Reviews off, and none dispatched since: the session's work goes unreviewed.
            stopped = self.review_log.recent(db, project, session, "review.off", 1)
            off = (
                {**stopped[0].payload, "since": stopped[0].time.timestamp()}
                if stopped and (not started or started[0].seq < stopped[0].seq)
                else None
            )
        values: list[Json] = []
        size = 0
        for review in ids[:50]:
            value = self.run(project, session, review)
            added = len(dump(value).encode()) + 32
            if values and size + added > 1024 * 1024:
                break
            values.append(value)
            size += added
        return {
            "reviews": values,
            "next_after": values[-1]["review_id"] if len(ids) > len(values) else None,
            "unreviewed": unreviewed,
            "waiting": waiting,
            "off": off,
            "coverage": self.coverage(project, session),
        }
