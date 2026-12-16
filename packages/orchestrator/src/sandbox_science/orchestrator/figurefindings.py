# SPDX-License-Identifier: MIT
"""Findings of the figure check (docs/specs/figures.md, FG-22; consistency review, CR-17
and CR-36 to CR-38 as amended 2026-10-16).

A figure of a document block or a ledger statement that the check rejects (a chart the
pinned library refuses or that draws nothing, or a reference to a recorded file that does
not resolve) becomes a finding of category ``figure`` and severity ``warn`` for the
session of the agent run that last changed the block or the statement, as a rejected
formula becomes a ``math`` finding. Text the user wrote gets none. ``FigureFindings``
applies a text's check in the transaction that records it (``figurechecks``): the check
of a later revision makes the finding ``fixed`` when the figure is accepted, re-flags it
when its block or statement was changed and it still fails (twice, then it is open at its
re-flag bound), refreshes it without a re-flag when only its data or the checker changed,
and makes it ``fixed`` when the figure is gone from a revision read whole. ``unavailable``
raises and decides nothing. A figure finding is never superseded, and only the check, or
the user, decides it.

``FigureNotices`` leases the open findings to the runs of the author's session; the math
checks' turn hook hands them over in the closing response round, with the math findings
and the terminal review's (CR-37), and a saved run that left one open puts it at its
re-flag bound, as for math.

An agent's chat message cannot be changed once sent, so its figures make no finding
(FG-22): ``ChatFigures`` checks the figures of a run's new messages at its closing, and
the same hook tells the run which failed, in one notice, so that it can send a corrected
figure in a new message.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, Final

from pydantic import ValidationError

from .aio import threaded
from .consistency.findings import Findings
from .consistency.notices import FindingNotices
from .consistency.store import Json, clipped, digest, dump, scoped
from .control.notices import MAX_PER_RUN, NoticeTable
from .documents.errors import DocumentError
from .documents.models import Author
from .figurecheck import FigureCheck
from .figurechecks import Checked
from .ledger.models import PREFIXES
from .runstate import PAGE, RunEvent

if TYPE_CHECKING:
    from .figurechecks import FigureChecks

ACTOR: Final = "platform:figure"
"""Who the figure check's transitions name."""
FIGURE: Final = NoticeTable(
    "figure_notices",
    "project",
    "session",
    "{0}finding_id||'-r'||{0}revision",
    ("finding_id", "revision"),
    ("finding", "revision"),
)
"""Where figure findings are leased to the author's runs."""
EXCLUDED: Final = (
    "The block or statement was last changed by the user, or by no agent run with an "
    "established session. Its finding stays, but is not offered to an agent."
)
"""Why a finding whose figure a user or an unknown writer last changed is not delivered."""
ERRORS_SHOWN: Final = 4
"""A failed figure's errors a finding's statement or a chat notice names."""
CHAT_SHOWN: Final = 20
"""The failed chat figures one closing's notice names."""
MESSAGE_CHARS: Final = 300
"""An error's message as a chat notice gives it."""


def _said(result: FigureCheck) -> str:
    return "; ".join(
        (f"line {e.line}: " if e.line else "") + e.message for e in result.errors[:ERRORS_SHOWN]
    )


def _statement(item: Checked, anchors: list[Json]) -> str:
    """What the finding states: the figure, where it is, and the check's errors."""
    locator = anchors[0]["locator"]
    where = (
        f"block {item.place} of document {locator['document']} revision {locator['revision']}"
        if "document" in locator
        else f"the statement of ledger entry {locator['handle'] or locator['entry']}"
    )
    path = f" ({item.path[:200]})" if item.path else ""
    return clipped(
        f"The figure check rejected {item.figure}{path} in {where}: {_said(item.result)}",
        2048,
    )


def _author(db: sqlite3.Connection, project: str, raw: object) -> Author | None:
    """The agent run's author ``raw`` names, when a finding may be raised for it: an agent
    or a worker, of a main or delegated run, with a session of the project (CR-36)."""
    try:
        author = Author.model_validate_json(raw) if isinstance(raw, str) else None
    except (ValidationError, ValueError):
        return None
    if (
        author is None
        or author.kind not in ("agent", "worker")
        or author.role not in ("main", "delegated")
        or author.session_id is None
    ):
        return None
    try:
        scoped(db, project, author.session_id)
    except DocumentError:
        return None
    return author


def _user_resolved(db: sqlite3.Connection, finding: str, status: str) -> bool:
    """Whether the user, not the check, last settled the finding: dismissed, or made
    ``fixed`` by anyone but the check's acceptance or removal."""
    if status == "dismissed":
        return True
    if status != "fixed":
        return False
    action = "CASE WHEN json_valid(payload) THEN json_extract(payload,'$.action') END"
    row = db.execute(
        f"SELECT actor,{action} FROM review_transitions WHERE finding_id=? "  # noqa: S608 - fixed SQL
        f"AND coalesce({action},'')!='mechanical_dependency_refresh' "
        "ORDER BY revision DESC LIMIT 1",
        (finding,),
    ).fetchone()
    return row is None or not (
        row[0] == ACTOR and row[1] in ("mechanical_accept", "mechanical_removal")
    )


class FigureFindings:
    """The figure findings of one control store, which its figure checks apply."""

    def __init__(self, findings: Findings) -> None:
        self.findings = findings

    def observe(
        self,
        db: sqlite3.Connection,
        kind: str,
        subject: str,
        project: str,
        revision: int,
        figures: Sequence[Checked],
        *,
        complete: bool,
    ) -> None:
        """Apply the check of revision ``revision`` of the text, in the open change ``db``
        that records it. ``figures`` holds every figure of the revision, so a finding of a
        figure not among them is resolved, when the revision was read ``complete``."""
        live: set[tuple[str, str]] = set()
        for item in figures:
            live.add((item.place, item.figure))
            owner = self._owner(db, kind, subject, item.place)
            author = None if owner is None else _author(db, project, owner[1])
            changed = None if owner is None else int(owner[0])
            # As a math finding's: a later change of its block or statement is new input.
            identity = digest(dump([item.digest, changed]))
            state = db.execute(
                "SELECT finding_id,input_sha256,owner_revision FROM figure_finding_state "
                "WHERE subject_type=? AND subject_id=? AND place=? AND figure=?",
                (kind, subject, item.place, item.figure),
            ).fetchone()
            if state is None:
                if item.result.status == "rejected" and author is not None:
                    assert changed is not None  # noqa: S101 - an author comes with its change
                    self._raise(db, kind, subject, project, revision, item, author, changed,
                                identity)  # fmt: skip
                continue
            finding, failed_on, previous = state
            db.execute(
                "UPDATE figure_finding_state SET checked_revision=?,excluded=? WHERE finding_id=?",
                (revision, None if author else EXCLUDED, finding),
            )
            current = self.findings.load_in(db, project, finding)
            if item.result.status == "accepted":
                self._accept(db, current, revision, identity, changed)
            elif item.result.status == "rejected" and author is not None and identity != failed_on:
                assert changed is not None  # noqa: S101 - an author comes with its change
                anchors = self._anchors(db, kind, subject, revision, item)
                self._reflag(db, project, revision, current, item, author, anchors, identity,
                             changed, previous)  # fmt: skip
        if complete:
            self._removed(db, kind, subject, project, revision, live)

    @staticmethod
    def _owner(
        db: sqlite3.Connection, kind: str, subject: str, place: str
    ) -> tuple[int, str] | None:
        """The revision of the last change to a figure's block, or to the statement, and
        its author's JSON; ``None`` when unknown."""
        if kind == "document":
            return db.execute(
                "SELECT revision,author FROM math_block_owners WHERE document=? AND block=?",
                (subject, place),
            ).fetchone()
        return db.execute(
            "SELECT t.revision,t.author FROM ledger_entries e JOIN ledger_revisions r "
            "ON r.entry_id=e.entry_id AND r.revision=e.head JOIN text_revisions t "
            "ON t.subject_type='statement' AND t.subject_id=e.entry_id AND t.revision=r.statement "
            "WHERE e.entry_id=?",
            (subject,),
        ).fetchone()

    @staticmethod
    def _anchors(
        db: sqlite3.Connection, kind: str, subject: str, revision: int, item: Checked
    ) -> list[Json]:
        """The figure's place: the document revision and block, or the ledger entry's
        statement at the entry's revision, with the figure and, for a file, its path."""
        if kind == "document":
            row = db.execute(
                "SELECT sha256 FROM revisions WHERE document_id=? AND number=?",
                (subject, revision),
            ).fetchone()
            locator: Json = {"document": subject, "revision": revision}
            if row is not None:
                locator["sha256"] = row[0]
            anchor: Json = {"locator": locator, "block": item.place}
        else:
            row = db.execute(
                "SELECT type,number FROM ledger_entries WHERE entry_id=?", (subject,)
            ).fetchone()
            handle = None if row is None else f"{PREFIXES.get(row[0], '?')}-{row[1]}"
            anchor = {
                "locator": {
                    "entry": subject,
                    "handle": handle,
                    "field": "statement",
                    "revision": revision,
                }
            }
        anchor["figure"] = item.figure
        if item.path is not None:
            anchor["path"] = item.path
        anchor["complete"] = True
        return [anchor]

    def _raise(
        self, db: sqlite3.Connection, kind: str, subject: str, project: str, revision: int,
        item: Checked, author: Author, changed: int, identity: str,
    ) -> None:  # fmt: skip
        """A first rejection of this figure: a new open finding for its author's session."""
        assert author.session_id is not None  # noqa: S101 - an eligible author has a session
        anchors = self._anchors(db, kind, subject, revision, item)
        statement = _statement(item, anchors)
        finding = self.findings.raise_figure(
            db,
            project,
            author.session_id,
            statement=statement,
            anchors=anchors,
            dedupe=digest(dump([kind, subject, item.place, item.figure])),
        )
        db.execute(
            "INSERT INTO figure_finding_state VALUES(?,?,?,?,?,?,?,?,NULL)",
            (finding, kind, subject, item.place, item.figure, identity, changed, revision),
        )
        current = self.findings.load(db, project, author.session_id, finding)
        found = self.findings.transition(
            db, current, "open", ACTOR, statement,
            {"anchors": anchors, "action": "mechanical_rejection", "revision": revision,
             "errors": [e.model_dump() for e in item.result.errors]},
        )  # fmt: skip
        self._notice(db, project, author, finding, found["revision"])

    def _accept(
        self,
        db: sqlite3.Connection,
        current: Json,
        revision: int,
        identity: str,
        changed: int | None,
    ) -> None:
        """The figure as it now is was accepted: the finding is fixed (CR-38, CR-41)."""
        db.execute(
            "UPDATE figure_finding_state SET input_sha256=?,"
            "owner_revision=coalesce(?,owner_revision) WHERE finding_id=?",
            (identity, changed, current["finding_id"]),
        )
        if current["status"] not in ("fixed", "dismissed"):
            self.findings.transition(
                db, current, "fixed", ACTOR, "The figure check accepted the figure as it now is.",
                {"revision": revision, "action": "mechanical_accept"},
            )  # fmt: skip

    def _reflag(
        self, db: sqlite3.Connection, project: str, revision: int, current: Json,
        item: Checked, author: Author, anchors: list[Json], identity: str, changed: int,
        previous: int,
    ) -> None:  # fmt: skip
        """The figure still fails on new input: point the finding at it, and re-flag it
        when its block or statement was changed since it last failed (CR-38)."""
        assert author.session_id is not None  # noqa: S101 - an eligible author has a session
        statement = _statement(item, anchors)
        Findings.reassess(
            db, current["finding_id"], session=author.session_id, statement=statement,
            anchors=anchors, remedy=None, check=None,
        )  # fmt: skip
        edited = changed != previous
        # Two re-flags bring it to its bound: open, and not offered again (CR-30, CR-47).
        status = "open"
        bound = current["at_bound"] or current["reflags"] + int(edited) >= 2
        if not edited and (
            current["at_bound"] or _user_resolved(db, current["finding_id"], current["status"])
        ):
            status, bound = current["status"], current["at_bound"]
        previous_session, current["session"] = current["session"], author.session_id
        found = self.findings.transition(
            db, current, status, ACTOR, statement,
            {"anchors": anchors, "revision": revision,
             "action": "mechanical_reflag" if edited else "mechanical_dependency_refresh",
             "previous_session": previous_session, "previous_owner_revision": previous,
             "errors": [e.model_dump() for e in item.result.errors]},
            reflag=edited and current["reflags"] < 2,
            columns={"at_bound": True} if bound and not current["at_bound"] else None,
        )  # fmt: skip
        db.execute(
            "UPDATE figure_finding_state SET input_sha256=?,owner_revision=? WHERE finding_id=?",
            (identity, changed, current["finding_id"]),
        )
        if status == "open" and not bound:
            self._notice(db, project, author, current["finding_id"], found["revision"])

    def _removed(
        self,
        db: sqlite3.Connection,
        kind: str,
        subject: str,
        project: str,
        revision: int,
        live: set[tuple[str, str]],
    ) -> None:
        """Each unresolved finding whose figure the revision, read whole, no longer holds
        is fixed, and its history says the figure was removed (CR-38)."""
        for finding, place, figure in db.execute(
            "SELECT s.finding_id,s.place,s.figure FROM figure_finding_state s "
            "JOIN review_findings f USING(finding_id) WHERE s.subject_type=? "
            "AND s.subject_id=? AND f.status NOT IN ('fixed','dismissed')",
            (kind, subject),
        ).fetchall():
            if (place, figure) in live:
                continue
            self.findings.transition(
                db, self.findings.load_in(db, project, finding), "fixed", ACTOR,
                "The figure was removed from the current saved revision.",
                {"revision": revision, "action": "mechanical_removal"},
            )  # fmt: skip
            db.execute(
                "UPDATE figure_finding_state SET checked_revision=?,excluded=NULL "
                "WHERE finding_id=?",
                (revision, finding),
            )

    @staticmethod
    def _notice(
        db: sqlite3.Connection, project: str, author: Author, finding: str, revision: int
    ) -> None:
        db.execute(
            "INSERT INTO figure_notices(finding_id,revision,project,session,authored_run) "
            "VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING",
            (finding, revision, project, author.session_id, author.run_id),
        )


_DELIVERABLE: Final = """FROM figure_notices n JOIN review_findings f USING(finding_id)
  JOIN figure_finding_state s USING(finding_id)
  JOIN figure_checks c ON c.subject_type=s.subject_type AND c.subject_id=s.subject_id
  AND c.place=s.place AND c.figure=s.figure
  WHERE n.project=? AND n.session=? AND n.session=f.session AND n.revision=f.revision
  AND f.status='open' AND f.at_bound=0 AND s.excluded IS NULL
  AND c.revision=s.checked_revision AND c.status='rejected'"""
"""The notices whose finding is open, not at its bound, still its author's, and whose
figure the latest check of its text rejected: one whose latest check was unavailable, or
whose text has moved on to a revision that accepted it, waits."""


class FigureNotices(FindingNotices):
    """Open figure findings, leased to the runs of their author's session (CR-37)."""

    table: NoticeTable = FIGURE

    def pending(
        self,
        project: str,
        session: str,
        run: str,
        seen: set[str],
        *,
        max_chars: int = 20000,
        raised_for: str | None = None,
    ) -> list[Json]:
        """Figure findings go to the run that answers them, whichever run's text they are
        in (CR-37), as math findings do: ``raised_for`` does not narrow them."""
        del raised_for
        if len(seen) >= MAX_PER_RUN:
            return []
        self.store.scope(project, session)

        def notice(row: tuple[Any, ...]) -> Json:
            finding, revision, statement = row
            return {
                "notice_id": f"{finding}-r{revision}",
                "finding": finding,
                "revision": revision,
                "severity": "warn",
                "origin": "figure",
                "statement": clipped(statement, 2048),
                "detail": (
                    "Read review_finding_read, then fix the figure with the ordinary edit "
                    "tool: document_patch for a document block, ledger_change for a ledger "
                    "statement. The figure check confirms an accepted or removed figure; "
                    "do not claim a fix."
                ),
            }

        return self.leases.offer(
            run,
            seen,
            batch=20,
            max_chars=max_chars,
            select=f"SELECT n.finding_id,n.revision,f.statement {_DELIVERABLE} "
            "AND {leased} ORDER BY n.rowid LIMIT ?",
            parameters=(project, session),
            project=notice,
        )

    def bound(self, project: str, session: str, run: str, notices: set[str]) -> None:
        """Stage the delivered notices whose finding is still open, without consuming
        them: a run whose record fails to save leaves them deliverable, and
        ``acknowledge`` decides on the evidence then current."""
        with self.store.documents.control.write() as tx:
            for finding, revision in self._eligible(tx.sql, project, session, run, notices):
                tx.sql.execute(
                    "INSERT INTO figure_ignored VALUES(?,?,?) ON CONFLICT(finding_id,revision) "
                    "DO UPDATE SET run=excluded.run",
                    (finding, revision, run),
                )

    def acknowledge(
        self, project: str, session: str, run: str, notices: list[str], *, finalize: bool = True
    ) -> None:
        """Once the run's record is saved: a staged notice whose finding is still open and
        rejected puts it at its re-flag bound (CR-30, CR-47); the notices are delivered."""
        findings = Findings(self.store)
        with self.store.documents.control.write() as tx:
            db = tx.sql
            staged = self._eligible(db, project, session, run, notices, staged=True)
            for finding, revision in staged if finalize else []:
                findings.transition(
                    db, findings.load(db, project, session, finding), "open", ACTOR,
                    "The saved closing response left this rejected figure unresolved.",
                    {"action": "ignored_figure_notice", "notice_revision": revision, "run": run},
                    reflag=False, notify=False, columns={"at_bound": True},
                )  # fmt: skip
            self.leases.acknowledge(db, project, session, run, notices)

    @staticmethod
    def _eligible(
        db: sqlite3.Connection,
        project: str,
        session: str,
        run: str,
        notices: list[str] | set[str],
        *,
        staged: bool = False,
    ) -> list[tuple[str, int]]:
        return db.execute(
            f"SELECT n.finding_id,n.revision {_DELIVERABLE} AND n.claimed_run=? "  # noqa: S608 - fixed SQL
            "AND n.delivered_run IS NULL "
            "AND (n.finding_id||'-r'||n.revision) IN (SELECT value FROM json_each(?)) "
            "AND (?=0 OR EXISTS(SELECT 1 FROM figure_ignored i WHERE i.finding_id=n.finding_id "
            "AND i.revision=n.revision AND i.run=?)) LIMIT 128",
            (project, session, run, dump(sorted(notices)), int(staged), run),
        ).fetchall()


class ChatFigures:
    """The figures of a run's own chat messages, checked at its closings (FG-22): each
    agent message (``assistant`` event) the run wrote since the last check, with the pins
    its write gave it. Nothing is recorded, and no finding made."""

    def __init__(
        self, checks: FigureChecks, answers: Callable[..., Sequence[RunEvent]], project: str
    ) -> None:
        """``answers`` reads the run's messages that may hold figures after an event's
        number (``after``), in order (``RunState.answers``)."""
        self.checks, self.answers, self.project = checks, answers, project
        self.after = 0
        """The run's last message already checked."""

    def _new(self) -> tuple[int, list[RunEvent]]:
        """The run's messages written after ``after`` that may hold figures, and the last
        one read."""
        last, found = self.after, list[RunEvent]()
        while True:
            page = self.answers(after=last)
            found.extend(e for e in page if isinstance(e.data.get("text"), str))
            if page:
                last = page[-1].seq
            if len(page) < PAGE:
                return last, found

    async def failed(self) -> list[Json]:
        """Check the figures of the run's messages written since the last call: each
        rejected figure, as the closing's notice names it, at most ``CHAT_SHOWN``."""
        last, found = await threaded(self._new)
        texts = [(str(event.data["text"]), list[Json](event.pins)) for event in found]
        checked = await self.checks.check_texts(self.project, texts) if texts else []
        self.after = last
        failures: list[Json] = []
        for event, figures in zip(found, checked, strict=True):
            for item in figures:
                if item.result.status != "rejected" or len(failures) >= CHAT_SHOWN:
                    continue
                failure: Json = {
                    "notice_id": f"m{event.seq}-{item.figure.replace(':', '-')}",
                    "message": event.seq,
                    "turn": event.data.get("turn"),
                    "figure": item.figure,
                }
                if item.path is not None:
                    failure["path"] = item.path[:200]
                failure["errors"] = [
                    {**e.model_dump(exclude_none=True), "message": e.message[:MESSAGE_CHARS]}
                    for e in item.result.errors[:ERRORS_SHOWN]
                ]
                failures.append(failure)
        return failures
