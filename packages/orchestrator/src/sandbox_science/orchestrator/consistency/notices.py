# SPDX-License-Identifier: MIT
"""Leased finding notices, acknowledged only by a durably saved author run."""

from __future__ import annotations

import json
from typing import Any, Final, cast

from sandbox_science.orchestrator.control.notices import (
    MAX_PER_RUN,
    LeasedNotices,
    NoticeTable,
)

from .findings import ended_text
from .store import Json, ReviewStore, clipped

FINDINGS: Final = NoticeTable(
    "review_notices",
    "project",
    "session",
    "{0}finding_id||'-r'||{0}revision",
    ("finding_id", "revision"),
    ("finding", "revision"),
)
"""Where review findings are leased to the author's runs."""


class FindingNotices:
    table: NoticeTable = FINDINGS

    def __init__(self, store: ReviewStore) -> None:
        self.store = store
        self.leases = LeasedNotices(store.documents.control, self.table, store.clock)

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
        """The notices to lease to ``run``: open findings not at their re-flag bound.
        With ``raised_for``, a run's ID, only those the reviews of that run's work raised
        or decided: the others reach it as counts (the owner, 2026-10-16; CR-16, CR-21 as
        amended). A dismissed, stale or bounded finding is not injected (CR-43, CR-44).
        One exception: the notice that a finding's re-check tries ran out, at the revision
        they ended at, goes to whichever run of the session where it was re-checked asks
        next, once, an open or a stale finding's alike, since the run whose review made
        the last try may have ended (CR-42 as amended)."""
        if len(seen) >= MAX_PER_RUN:
            return []
        self.store.scope(project, session)

        def notice(row: tuple[Any, ...]) -> Json:
            finding, revision, severity, statement, review, status, ended = row
            found: Json = {
                "notice_id": f"{finding}-r{revision}",
                "finding": finding,
                "revision": revision,
                "severity": severity,
                "review": review,
                "status": status,
                "statement": clipped(statement, 2048),
                "detail": "Read review_finding_read for the full finding and evidence.",
            }
            if ended is not None:
                # Its re-check's tries ran out: no re-check of it follows (CR-42 as amended).
                tries = cast(Json, json.loads(ended))
                found["recheck_ended"] = {**tries, "said": ended_text(tries)}
            return found

        # The latest state is authoritative. A response made before delivery
        # makes the older open notice unnecessary, without hiding its history.
        # A run is offered only the open findings reviews of its own work raised or
        # decided, the rest reaching it as counts (the owner, 2026-10-16; CR-16, CR-21 as
        # amended); one the platform's bookkeeping carried to a later revision is still
        # the raising review's (CR-48).
        return self.leases.offer(
            run,
            seen,
            batch=20,
            max_chars=max_chars,
            select="""SELECT n.finding_id,n.revision,f.severity,f.statement,f.review_id,
                f.status,CASE WHEN json_valid(f.recheck) THEN
                json_extract(f.recheck,'$.ended') END
                FROM review_notices n JOIN review_findings f USING(finding_id)
                JOIN review_transitions t ON t.finding_id=n.finding_id
                AND t.revision=n.revision
                WHERE n.project=? AND n.session=?
                AND n.revision=f.revision AND f.at_bound=0
                AND f.category NOT IN ('math','figure','handle_citation')
                AND ((f.status IN ('open','stale') AND CASE WHEN json_valid(f.recheck)
                THEN json_extract(f.recheck,'$.ended.revision') END=n.revision)
                OR (f.status='open' AND (? IS NULL OR EXISTS(SELECT 1 FROM
                review_runs r WHERE (t.actor='review:'||r.review_id OR r.review_id=f.review_id)
                AND r.author_run=?))))
                AND {leased} ORDER BY n.rowid LIMIT ?""",
            parameters=(project, session, raised_for, raised_for),
            project=notice,
        )

    def renew(self, project: str, session: str, run: str) -> None:
        self.leases.renew(project, session, run)

    def release(self, project: str, session: str, run: str, keep: set[str] | None = None) -> None:
        self.leases.release(project, session, run, keep)

    def acknowledge(self, project: str, session: str, run: str, notices: list[str]) -> None:
        with self.store.documents.control.write() as tx:
            self.leases.acknowledge(tx.sql, project, session, run, notices)

    def counts(self, project: str, session: str) -> Json:
        """The session's open review findings by severity (CR-16, CR-21, CR-47), keyed
        ``severity:open``; math and figure findings and suggestions are counted elsewhere
        or not."""
        self.store.scope(project, session)
        if self.store.documents.control.missing:
            return {}
        with self.store.documents.control.read() as tx:
            db = tx.sql
            rows = db.execute(
                (
                    "SELECT severity,status,count(*) FROM review_findings WHERE "
                    "project=? AND session=? "
                    "AND category NOT IN ('math','figure','handle_citation') "
                    "AND status='open' GROUP BY severity,status"
                ),
                (project, session),
            ).fetchall()
        return {f"{severity}:{status}": count for severity, status, count in rows}
