# SPDX-License-Identifier: MIT
"""What a review can do and see, where it depends on what the review does not control,
walked end to end (consistency review CR-31, CR-33, CR-42, CR-48 and CR-49 as amended).

Each table is data, a row a case, driven through the review store, the reviewer's own
loop (``ReviewerRunner`` with a scripted reviewer) and, for the agent's reads, the
toolbox's ``read_file`` and the run's archive, against a real control store; each case
reads what is left: whether a review started and with what window and calls, what a
deferral records, a finding's queue and the tries it used, a failed review's summary, the
items a snapshot holds, and how its coverage and the final summary count them.

- ``BUDGETS``: a checkpoint due when some of the project's hourly calls are spent, or
  held by a review running in another session: it starts with the calls its window
  needs, its window grown only as far as the hour covers, or waits, recorded once, with
  the calls it needs as they stand; a short hour never makes a checkpoint skip; a
  re-check starts only when the hour covers every call it may make, when it is planned
  and again when it is committed; the session's author work does not wait behind it,
  but takes its place once at most: after that, only a review that leaves the re-check
  its calls starts, and the re-check's wait is recorded and shown, and so is the work's,
  which goes through by itself after half an hour of it; a re-check's wait is its
  findings', which ends when they leave the queue or are tried, a re-check that cannot
  fit a snapshot among them, which holds no call back (CR-31, CR-42 as amended);
- ``RECHECKS``: how a finding's re-check tries end, and whether its re-check is still
  queued after them: only a try that reached a verdict uses up one of its three; a try a
  limit, a failure or a restart ended, the hourly calls among them, has a bound of its
  own; the record names the limit that ended it, the one the reviewer was told when it
  was told its last call had come; tries that run out say so, and why, on the finding,
  in the end summary and to the run (CR-42 as amended);
- ``ENDED``: which run is told that a finding's tries ran out: the next to ask in the
  session where it was re-checked, once, whatever ended the last try, a final review's
  warn finding among them (CR-42 as amended);
- ``REFUSED``: a reviewer whose final output is refused twice: the retry and the failed
  review's summary say why, in the platform's words only (CR-33);
- ``WITHHELD``: a file the artifact store recorded by its hash, its bytes not kept, and
  the agent's own reads of it: what the reviewer is given, labelled as the agent's, how
  coverage counts the item, and what the final summary says of it; and, for a run's
  result kept so, what the reviewer is told: the revision exists, and the agent's read is
  its report, never a mechanical check (CR-49 as amended);
- the final review on an answer that finishes short of what was asked: its rubric, the
  plan's remaining work it is given, each account whole with every part a finish gave,
  the steps an abandon carried and no plan took on, pending, and then given up without an
  account, within the plan item's bound, and whether the run could ask the user, which a
  main run's harness sets, a root that delegated included (CR-48).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final, TypedDict, cast

import pytest

from sandbox_science.contracts import ExecutionContext
from sandbox_science.contracts.artifact_inventory import ArtifactPublicationSource
from sandbox_science.contracts.worker import FileContent, ReadFileRequest
from sandbox_science.orchestrator.consistency import actions
from sandbox_science.orchestrator.consistency.actions import PLAN_FIELDS_ABOUT, plan_item
from sandbox_science.orchestrator.consistency.artifacts import TEXT_BYTES, ingest_artifacts
from sandbox_science.orchestrator.consistency.controller import ReviewController
from sandbox_science.orchestrator.consistency.findings import Findings
from sandbox_science.orchestrator.consistency.models import ReviewConfig, ReviewType
from sandbox_science.orchestrator.consistency.notices import FindingNotices
from sandbox_science.orchestrator.consistency.rubric import RUBRIC
from sandbox_science.orchestrator.consistency.runner import ReviewerRunner
from sandbox_science.orchestrator.consistency.snapshot import (
    MAX_ITEM_BYTES,
    EvidenceItem,
    FindingGroup,
    SnapshotPlan,
)
from sandbox_science.orchestrator.consistency.snapshot_reads import AGENT_READ_BYTES
from sandbox_science.orchestrator.consistency.store import RESERVE_HOLD_SECONDS, ReviewStore
from sandbox_science.orchestrator.consistency.values import digest, dump
from sandbox_science.orchestrator.context import agent
from sandbox_science.orchestrator.context.history import Archive
from sandbox_science.orchestrator.context.history.log import RunArchive
from sandbox_science.orchestrator.documents import USER
from sandbox_science.orchestrator.hooks import Appended, Notice
from sandbox_science.orchestrator.loop import Transcript, attach_notices
from sandbox_science.orchestrator.model import ModelTurn
from sandbox_science.orchestrator.plan_tools import MAX_TEXT
from sandbox_science.orchestrator.session_plans import (
    CARRIED,
    GoalOutcome,
    PlanAuthority,
    PlanScope,
    SessionPlans,
    carried_steps,
)
from sandbox_science.orchestrator.tools import Toolbox
from sandbox_science.orchestrator.worker_client import WorkerClient

from .loop_harness import PROJECT, SESSION, Harness, Reply, call
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker
from .scripted import ScriptedModel, ToolCall
from .test_artifact_review import build
from .test_consistency import MAIN, claim, context_for
from .test_consistency import store as store
from .test_consistency_budget import claims
from .test_delegation import CHECK, children, submitted, wait
from .test_delegation import delegating as delegating
from .test_finding_lifecycle import P2, P6, R1, R2, R3, raise_on
from .test_path_plan_tools import (
    CELLS,
    FINAL,
    asked,
    finishing,
    kept_outcome,
    planned_both_left,
)
from .test_review_limits import deferrals
from .test_session_plans import body, step

Json = dict[str, Any]


class Start(TypedDict):
    """Who dispatches a review: the author's run, the review's owner and the alias."""

    author_run: str
    owner: str
    alias: str


START: Final[Start] = {"author_run": "author-1", "owner": "owner", "alias": "reviewer"}
"""How each case's reviews are dispatched."""


def spend(reviews: ReviewStore, calls: int) -> None:
    """``calls`` reviewer calls of the project made now, within its hour."""
    with reviews.documents.control.write() as tx:
        tx.sql.executemany(
            "INSERT INTO review_calls(project,review_id,created,estimated_tokens) "
            "VALUES('p','rev-spent',?,1)",
            [(reviews.clock(),)] * calls,
        )


# --- The calls left in the project's hour ----------------------------------------------


@dataclass(frozen=True)
class Budget:
    """A checkpoint due with ``backlog`` new items after the watermark, ``used`` of the
    project's 240 hourly calls spent, and with ``held``, a review of the other session
    running, which holds the 24 calls it may still make. ``window`` and ``turns`` are the
    items and calls of the review that starts; ``needed`` the calls a deferral waits for,
    when none starts. ``requested``: the user asked for the review first."""

    name: str
    used: int
    backlog: int
    window: int | None = None
    turns: int | None = None
    needed: int | None = None
    held: bool = False
    requested: bool = False


BUDGETS: Final = (
    # A review started with a few calls left ends capped or inconclusive, its calls spent.
    Budget("hour_nearly_spent", used=236, backlog=4, needed=12),
    Budget("a_full_window_waits_for_its_calls", used=225, backlog=16, needed=24),
    Budget("a_small_window_starts_on_its_share", used=225, backlog=4, window=4, turns=24),
    # A grown window takes calls the hour may not have.
    Budget("a_grown_window_shrunk_to_the_budget", used=210, backlog=40, window=20, turns=30),
    Budget("a_running_review_holds_its_calls", used=200, backlog=16, needed=24, held=True),
    Budget(
        "a_grown_window_shrunk_by_what_a_running_review_holds",
        used=186,
        backlog=40,
        window=20,
        turns=30,
        held=True,
    ),
    Budget(
        "a_requested_review_that_waits_is_recorded", used=240, backlog=4, needed=12, requested=True
    ),
    Budget("plenty_left", used=0, backlog=40, window=32, turns=48),
)


def other_review(reviews: ReviewStore) -> None:
    """A review of the other session, running: it holds the 24 calls it may still make."""
    reviews.observe(
        "p",
        "other",
        "o1",
        "transcript",
        {"run": "author-2", "message": 1},
        {"role": "assistant", "content": "The other session's step."},
    )
    assert reviews.dispatch("p", "other", "checkpoint", **Start(START, owner="owner-2"))


@pytest.mark.parametrize("case", [pytest.param(c, id=c.name) for c in BUDGETS])
def test_a_review_starts_only_with_the_calls_its_window_needs(store, case: Budget) -> None:
    reviews, documents, now = store
    spend(reviews, case.used)
    if case.held:
        other_review(reviews)
    seqs = claims(reviews, case.backlog)
    if case.requested:
        reviews.request("p", "s")
    review = reviews.dispatch("p", "s", "checkpoint", **START)
    waiting = reviews.listing("p", "s")["waiting"]
    if case.window is None:
        assert review is None, "the review started with too few calls left in the hour"
        (deferral,) = deferrals(documents)
        assert deferral.payload["reason"] == "calls_per_hour"
        assert (deferral.payload["calls"], deferral.payload["needed"]) == (case.used, case.needed)
        assert waiting is not None
        assert waiting["needed"] == case.needed
        # Asked again, it still waits, recorded once, and the list says how it stands now.
        spend(reviews, 1)
        assert reviews.dispatch("p", "s", "checkpoint", **START) is None
        assert len(deferrals(documents)) == 1
        now_waiting = reviews.listing("p", "s")["waiting"]
        assert now_waiting is not None
        assert now_waiting["calls"] == case.used + 1
        # Once the hour's calls are back, the waiting work is reviewed from the watermark.
        now[0] += 3601
        later = reviews.dispatch("p", "s", "checkpoint", **START)
        assert later is not None
        # Positions are the project's: the other session's item may come first.
        assert reviews.run("p", "s", later)["start_seq"] <= seqs[0]
        return
    assert review is not None, "the review waited with the calls its window needs left"
    run = reviews.run("p", "s", review)
    assert run["start_seq"] <= seqs[0]
    assert run["end_seq"] == seqs[case.window - 1]
    assert run["config"]["max_turns"] == case.turns
    assert waiting is None


def test_the_final_review_is_not_held_by_the_hour(store) -> None:
    """A run's final review has a budget of its own (CR-48): it starts whatever the hour
    has left."""
    reviews, _, _ = store
    spend(reviews, 239)
    claims(reviews, 4)
    assert reviews.dispatch("p", "s", "terminal", final=True, answer="Done.", **START)


@pytest.mark.parametrize(
    ("backlog", "used", "skipped"),
    [
        pytest.param(150, 216, 0, id="a_short_hour_defers_never_skips"),
        pytest.param(300, 0, 268, id="past_eight_grown_windows_the_newest_is_reviewed"),
    ],
)
def test_a_checkpoint_skips_only_for_its_backlog_never_for_the_hour(
    store, backlog: int, used: int, skipped: int
) -> None:
    """A checkpoint skips to the newest grown window only past eight grown windows of
    backlog (CR-49); an hour that shrinks the window moves the skip point nowhere."""
    reviews, _, _ = store
    spend(reviews, used)
    seqs = claims(reviews, backlog)
    review = reviews.dispatch("p", "s", "checkpoint", **START)
    assert review is not None
    run = reviews.run("p", "s", review)
    assert run["start_seq"] == seqs[skipped]
    ranges = [
        (r["start"], r["end"])
        for r in reviews.listing("p", "s")["unreviewed"]
        if r.get("reason") == "backlog"
    ]
    assert ranges == ([(seqs[0], seqs[skipped - 1])] if skipped else [])


def queued_finding(reviews: ReviewStore, *, severity: str = "fail", final: bool = False) -> str:
    """A finding on a document block, ``fail`` unless ``severity`` says otherwise, raised
    by a run's final review with ``final``, whose re-check the next revision queued."""
    documents = reviews.documents
    doc = documents.create(
        "p", name="report", title="Report", text=R1, author=MAIN, session_id="s"
    ).document_id
    reviews.ingest_documents("p", "s")
    ending: Json = {"final": True, "answer": "Done."} if final else {}
    first = reviews.dispatch("p", "s", "terminal", **ending, **START)
    assert first is not None
    finding = raise_on(reviews, first, P2, severity, "contradicting_value", "f1")
    reviews.finish("p", "s", first, "owner", "findings", "One finding.")
    documents.edit_source("p", doc, base=1, text=R2, author=USER, reason="r2", operation_id="r2")
    assert Findings(reviews).queue_rechecks("p", "s") == 1
    return finding


def queued(reviews: ReviewStore, finding: str, session: str = "s") -> bool:
    return finding in {target for target, _ in reviews.confirmation_targets("p", session)}


def finished(reviews: ReviewStore, review: str | None) -> str:
    """The kind of review ``review`` started as, which then passes."""
    assert review is not None
    kind = str(reviews.run("p", "s", review)["kind"])
    reviews.finish("p", "s", review, "owner", "passed", "Checked.")
    return kind


def works(documents: Any) -> list[Any]:
    """The waits recorded for the session's own work, newest first."""
    return [d for d in deferrals(documents) if d.payload.get("type") != "confirmation"]


def rechecks(documents: Any) -> list[Any]:
    """The waits recorded for the session's re-checks, newest first."""
    return [d for d in deferrals(documents) if d.payload.get("type") == "confirmation"]


def test_a_recheck_waits_for_every_call_it_may_make_and_author_work_goes_on(store) -> None:
    """A re-check may use every call it is given, 24 by default: it starts only when the
    hour covers them all, so that the hour never caps it; meanwhile the session's work
    is reviewed by checkpoints that fit (CR-42 as amended)."""
    reviews, _, now = store
    finding = queued_finding(reviews)
    now[0] += 200
    spend(reviews, 236)
    # Nothing fits: no review starts, and the re-check stays queued, untried, its wait
    # recorded with the calls it may make.
    assert reviews.dispatch("p", "s", "confirmation", **START) is None
    (deferral,) = deferrals(reviews.documents)
    assert (deferral.payload["type"], deferral.payload["needed"]) == ("confirmation", 24)
    # With calls for author work but not for the re-check, and no author work waiting,
    # still none starts: no empty checkpoint is made in the re-check's place.
    now[0] += 3601
    spend(reviews, 225)
    assert reviews.dispatch("p", "s", "confirmation", **START) is None
    seqs = claims(reviews, 4)
    review = reviews.dispatch("p", "s", "confirmation", **START)
    assert review is not None
    run = reviews.run("p", "s", review)
    assert run["kind"] == "checkpoint", "the session's work waited behind the re-check"
    assert run["end_seq"] == seqs[-1]
    reviews.finish("p", "s", review, "owner", "passed", "Checked.")
    assert queued(reviews, finding)
    assert not [e for e in Findings(reviews).get("p", "s", finding)["history"] if e["answer"]]
    # With the hour's calls back, the re-check runs.
    now[0] += 3601
    recheck = reviews.dispatch("p", "s", "confirmation", **START)
    assert recheck is not None
    assert reviews.run("p", "s", recheck)["kind"] == "confirmation"


def test_a_recheck_a_checkpoint_took_the_place_of_keeps_its_calls(store) -> None:
    """The probe: twelve dispatches a minute apart, each with 20 of the hour's calls left
    and three new items. A checkpoint takes the waiting re-check's place once, and the
    re-check's wait is recorded then; after that no review starts that would leave it
    fewer than the 24 calls it may make, the session's work is recorded waiting behind
    it, each wait once, and the review list shows them; once the hour has the re-check's
    calls it runs (CR-42 as amended)."""
    reviews, documents, now = store
    finding = queued_finding(reviews)
    now[0] += 3601
    spend(reviews, 240 - 20)
    kinds: list[str] = []
    for n in range(12):
        now[0] += 60
        claims(reviews, 3, f"round-{n}")
        review = reviews.dispatch("p", "s", "confirmation", **START)
        if review is not None:
            kinds.append(finished(reviews, review))
            # The re-check stays asked for: the next safe point tries it again, new work
            # or none.
            now[0] += ReviewConfig().min_interval_seconds
            assert reviews.due("p", "s"), "the checkpoint in its place left the re-check unasked"
        waiting = reviews.listing("p", "s")["waiting"]
        assert waiting is not None, f"dispatch {n + 1}: the re-check's wait is not shown"
        assert (waiting["type"], waiting["needed"]) == ("confirmation", 24)
    assert kinds == ["checkpoint"], "checkpoints kept taking the waiting re-check's place"
    assert len(rechecks(documents)) == 1
    assert queued(reviews, finding)
    # The session's work is recorded waiting too, with the calls it leaves the re-check.
    (work,) = works(documents)
    assert (work.payload["needed"], work.payload["reserved"]) == (12 + 24, 24)
    shown = reviews.listing("p", "s")["waiting"]
    assert (shown.get("work") or {}).get("reserved") == 24, shown
    # With the hour's calls back, the re-check runs, and its wait is over.
    now[0] += 3601
    recheck = reviews.dispatch("p", "s", "confirmation", **START)
    assert recheck is not None
    assert reviews.run("p", "s", recheck)["kind"] == "confirmation"
    assert (reviews.listing("p", "s")["waiting"] or {}).get("type") != "confirmation"


def test_a_checkpoint_asked_for_by_itself_leaves_a_waiting_recheck_its_calls(store) -> None:
    """A checkpoint asked for by itself, as at a run's end, once one took a waiting
    re-check's place: it starts only when it leaves the re-check its 24 calls, its own
    full window of 16 new items needing 24 more (CR-42 as amended)."""
    reviews, documents, now = store
    finding = queued_finding(reviews)
    now[0] += 3601
    spend(reviews, 225)
    claims(reviews, 3, "first")
    assert finished(reviews, reviews.dispatch("p", "s", "confirmation", **START)) == "checkpoint"
    now[0] += 3601
    spend(reviews, 240 - 48)
    claims(reviews, 16, "asked")
    assert finished(reviews, reviews.dispatch("p", "s", "checkpoint", **START)) == "checkpoint"
    spend(reviews, 1)
    claims(reviews, 16, "again")
    assert reviews.dispatch("p", "s", "checkpoint", **START) is None
    (work, *_) = works(documents)
    assert (work.payload["needed"], work.payload["reserved"]) == (24 + 24, 24)
    assert queued(reviews, finding)


def test_the_work_a_waiting_recheck_holds_back_goes_through_after_half_an_hour(store) -> None:
    """Other sessions, or final reviews, which ignore the hourly calls, can keep the hour
    short of a waiting re-check's calls for as long as they like: the session's work its
    reservation holds back is recorded waiting, and once it has waited
    ``RESERVE_HOLD_SECONDS`` one review of it goes through on its own calls; the next is
    held again, its wait recorded anew (CR-42 as amended)."""
    reviews, documents, now = store
    queued_finding(reviews)
    now[0] += 3601
    spend(reviews, 240 - 20)
    claims(reviews, 3, "first")
    assert finished(reviews, reviews.dispatch("p", "s", "confirmation", **START)) == "checkpoint"
    now[0] += 60
    claims(reviews, 3, "held")
    assert reviews.dispatch("p", "s", "confirmation", **START) is None
    (held,) = works(documents)
    assert held.payload["reserved"] == 24
    now[0] += RESERVE_HOLD_SECONDS - 60
    claims(reviews, 3, "still")
    assert reviews.dispatch("p", "s", "confirmation", **START) is None
    now[0] += 60
    through = reviews.dispatch("p", "s", "confirmation", **START)
    assert through is not None, "the session's work waited behind the re-check for ever"
    assert finished(reviews, through) == "checkpoint"
    now[0] += 60
    claims(reviews, 3, "again")
    assert reviews.dispatch("p", "s", "confirmation", **START) is None
    assert len(works(documents)) == 2


def test_a_final_review_takes_no_place_of_a_waiting_recheck(store) -> None:
    """A run's final review has a budget of its own (CR-48): dispatched while a re-check
    waits for the hour, it takes none of the calls the re-check waits for, and the
    session's next checkpoint may still take its place once (CR-42 as amended)."""
    reviews, _, now = store
    queued_finding(reviews)
    now[0] += 3601
    spend(reviews, 225)
    assert reviews.dispatch("p", "s", "confirmation", **START) is None
    claims(reviews, 2, "answered")
    final = reviews.dispatch("p", "s", "terminal", final=True, answer="Done.", **START)
    assert final is not None
    reviews.finish("p", "s", final, "owner", "passed", "Checked.")
    claims(reviews, 3, "after")
    review = reviews.dispatch("p", "s", "confirmation", **START)
    assert review is not None, "the final review was taken for one in the re-check's place"
    assert reviews.run("p", "s", review)["kind"] == "checkpoint"


class Oversized(ReviewStore):
    """A review store whose findings' groups never fit a snapshot: each holds an item past
    the bound one item may have, as the places a fix names may add up to."""

    def _finding_group(
        self, project: str, session: str, row: tuple[Any, ...], granted: frozenset[str]
    ) -> FindingGroup:
        group = super()._finding_group(project, session, row, granted)
        text = "x" * (MAX_ITEM_BYTES + 1)
        big = EvidenceItem("transcript", dump({"oversized": group.finding}), text, digest(text), 1)
        return replace(group, items=(*group.items, big))


def test_a_recheck_that_never_fits_a_snapshot_holds_no_calls_back(store) -> None:
    """F1, the probe: a re-check whose group never fits a snapshot, which a checkpoint took
    the place of in a short hour; then five dispatches a minute apart, with 30 calls left
    and three new items each. Each serves the session's work in the re-check's place on
    its own calls, and records a try the snapshot's bounds ended, so that after three the
    re-check's tries run out and say so; then the session's work needs only its own calls,
    under 24 left too (CR-42 as amended)."""
    _, documents, now = store
    reviews = Oversized(documents, clock=store[0].clock)
    finding = queued_finding(reviews)
    now[0] += 3601
    spend(reviews, 225)
    claims(reviews, 3, "short")
    assert finished(reviews, reviews.dispatch("p", "s", "confirmation", **START)) == "checkpoint"
    now[0] += 3601
    spend(reviews, 240 - 30)
    kinds: list[str] = []
    for n in range(5):
        now[0] += 60
        claims(reviews, 3, f"unfit-{n}")
        kind: ReviewType = "confirmation" if queued(reviews, finding) else "checkpoint"
        review = reviews.dispatch("p", "s", kind, **START)
        held = f"dispatch {n + 1} held the work back for a re-check that cannot fit"
        assert review is not None, held
        kinds.append(finished(reviews, review))
    assert "confirmation" not in kinds
    found = Findings(reviews).get("p", "s", finding)
    assert found["latest_recheck"]["limit"] == "snapshot"
    assert [t["ended"] for t in found["recheck_ended"]["tries"]] == ["did_not_fit"] * 3
    assert not queued(reviews, finding)
    now[0] += 3601
    spend(reviews, 225)
    claims(reviews, 3, "after")
    assert finished(reviews, reviews.dispatch("p", "s", "checkpoint", **START)) == "checkpoint"


def two_findings(reviews: ReviewStore) -> tuple[str, str, str]:
    """Two ``fail`` findings of one review, on paragraphs 2 and 6 of a report, the next
    revision changing paragraph 2 only, which queues the first one's re-check: the
    document and the two findings."""
    documents = reviews.documents
    doc = documents.create(
        "p", name="report", title="Report", text=R1, author=MAIN, session_id="s"
    ).document_id
    reviews.ingest_documents("p", "s")
    first = reviews.dispatch("p", "s", "terminal", **START)
    assert first is not None
    a = raise_on(reviews, first, P2, "fail", "contradicting_value", "fa")
    b = raise_on(reviews, first, P6, "fail", "contradicting_value", "fb")
    reviews.finish("p", "s", first, "owner", "findings", "Two findings.")
    documents.edit_source("p", doc, base=1, text=R2, author=USER, reason="r2", operation_id="r2")
    assert Findings(reviews).queue_rechecks("p", "s") == 1
    return doc, a, b


def test_a_recheck_waits_on_its_own_not_on_one_that_left_the_queue(store) -> None:
    """F2: re-check A waits and a checkpoint takes its place, then A leaves the queue, set
    fixed by the user; re-check B, queued later, waits on its own: its wait is recorded
    with its own time, names its finding, and a checkpoint may take its place once
    (CR-42 as amended)."""
    reviews, documents, now = store
    doc, a, b = two_findings(reviews)
    now[0] += 3601
    spend(reviews, 225)
    claims(reviews, 3, "a")
    assert finished(reviews, reviews.dispatch("p", "s", "confirmation", **START)) == "checkpoint"
    fixed = Findings(reviews).get("p", "s", a)
    Findings(reviews).respond(
        "p",
        "s",
        {
            "finding": a,
            "expected": fixed["revision"],
            "action": "set",
            "status": "fixed",
            "explanation": "Checked by hand.",
            "operation_id": "fix-a",
        },
        USER,
    )
    documents.edit_source("p", doc, base=2, text=R3, author=USER, reason="r3", operation_id="r3")
    assert Findings(reviews).queue_rechecks("p", "s") == 1
    assert queued(reviews, b)
    assert not queued(reviews, a)
    now[0] += 60
    claims(reviews, 3, "b")
    review = reviews.dispatch("p", "s", "confirmation", **START)
    assert review is not None, "B's re-check took A's wait, passed over already"
    assert finished(reviews, review) == "checkpoint"
    latest, first = rechecks(documents)
    assert [t[0] for t in latest.payload["targets"]] == [b]
    assert [t[0] for t in first.payload["targets"]] == [a]
    waiting = reviews.listing("p", "s")["waiting"]
    assert waiting is not None
    assert waiting["since"] == latest.time.timestamp(), "B's wait is shown with A's time"


class Raced(ReviewStore):
    """A review store whose project's other sessions spend ``spent`` of the hour while a
    review's snapshot is planned, after its dispatch found the calls it needs."""

    spent = 0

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
        only: Any = None,
        grown: int | None = None,
    ) -> SnapshotPlan:
        plan = super()._plan(
            project,
            session,
            kind,
            targets,
            coverage_complete,
            author_run,
            viewed,
            config,
            only=only,
            grown=grown,
        )
        spend(self, self.spent)
        return plan


def test_a_recheck_is_committed_only_with_every_call_it_may_make(store) -> None:
    """The hour is read again as a review is committed: a re-check then still needs every
    call it may make, 24, not an author-work review's least, 12 (CR-42 as amended)."""
    reviews, documents, now = store
    finding = queued_finding(reviews)
    now[0] += 3601
    raced = Raced(documents, clock=reviews.clock)
    raced.spent = 226
    assert raced.dispatch("p", "s", "confirmation", **START) is None, "it started 10 short"
    (deferral,) = deferrals(documents)
    assert (deferral.payload["type"], deferral.payload["needed"]) == ("confirmation", 24)
    assert queued(reviews, finding)


# --- A finding's re-check tries --------------------------------------------------------


@dataclass(frozen=True)
class Recheck:
    """How each of a finding's re-check tries ends: an outcome its review is ended with,
    or, through the reviewer's own loop, ``hour`` for a try the project's hourly calls
    ended, ``time`` for one its own time ended while other sessions filled the hour, and
    ``rolled`` for one told its last call by the hourly calls, during which the hour rolls
    over; then whether the re-check is still queued, how many tries count against its three
    (``recheck.attempts``), the limit the last try's record names, and, once the tries have
    run out, how each that ran them out ended, as the finding, the end summary and the
    run's notice say: ``undecided`` (a verdict without an answer), ``hour``, ``limit``,
    ``failure`` or ``restart``."""

    name: str
    tries: tuple[str, ...]
    queued: bool
    counted: int
    limit: str | None = None
    ended: tuple[str, ...] = ()


RECHECKS: Final = (
    Recheck(
        "verdicts_without_an_answer_use_up_the_three",
        ("inconclusive",) * 3,
        False,
        3,
        ended=("undecided",) * 3,
    ),
    Recheck(
        "a_limit_does_not_use_up_the_three",
        ("capped", "capped", "inconclusive", "inconclusive"),
        True,
        2,
    ),
    Recheck(
        "tries_a_failure_ended_have_a_bound_of_their_own",
        ("failed",) * 3,
        False,
        0,
        ended=("failure",) * 3,
    ),
    Recheck("a_verdict_after_two_failures", ("failed", "failed", "inconclusive"), True, 1),
    # A re-check the hour capped must not be retried for ever, the checkpoints behind it.
    Recheck(
        "tries_the_hour_capped_have_that_bound_too",
        ("hour",) * 3,
        False,
        0,
        "calls_per_hour",
        ("hour",) * 3,
    ),
    # The limit that ended a try is the one the reviewer's loop met, not a full hour's.
    Recheck(
        "a_time_limit_while_the_hour_fills_is_a_limit",
        ("time",) * 3,
        False,
        0,
        "time",
        ("limit",) * 3,
    ),
    # And the one it was told, though the hour rolled over during its last call.
    Recheck(
        "the_limit_a_review_was_told_is_the_one_recorded", ("rolled",), True, 0, "calls_per_hour"
    ),
    Recheck(
        "each_ending_that_ran_the_tries_out_is_named",
        ("hour", "failed", "dropped"),
        False,
        0,
        ended=("hour", "failure", "restart"),
    ),
)


class HourSpender:
    """A reviewer that reads the manifest while the other sessions spend the hour: its
    next call is refused."""

    def __init__(self, reviews: ReviewStore) -> None:
        self.reviews, self.calls = reviews, 0

    async def complete(self, messages: Sequence[Any], tools: Sequence[Any]) -> ModelTurn:
        self.calls += 1
        if self.calls > 1:
            raise AssertionError("a call past the hour's was made")
        spend(self.reviews, 240)
        return ModelTurn(None, (ToolCall("c1", "review_manifest", "{}"),))


class Stalled:
    """A reviewer that never answers, while the other sessions fill the hour: the
    review's own time ends it."""

    def __init__(self, reviews: ReviewStore) -> None:
        self.reviews = reviews

    async def complete(self, messages: Sequence[Any], tools: Sequence[Any]) -> ModelTurn:
        spend(self.reviews, 240)
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class Rolled:
    """A reviewer whose one call is the last the project's hourly calls leave it, as it is
    told; the hour rolls over while it thinks, its lease renewed as the runner's heartbeat
    renews it, and the call gives no verdict."""

    def __init__(self, reviews: ReviewStore, review: str, now: list[float]) -> None:
        self.reviews, self.review, self.now = reviews, review, now

    async def complete(self, messages: Sequence[Any], tools: Sequence[Any]) -> ModelTurn:
        told = [m for m in messages if m["role"] == "user" and "calls_left" in str(m["content"])]
        assert told, "the reviewer was not told its last call had come"
        for _ in range(61):
            self.now[0] += 60
            self.reviews.renew("p", "s", self.review, "owner")
        return ModelTurn(None, (ToolCall("c1", "review_manifest", "{}"),))


def delivered(reviews: ReviewStore, session: str = "s", run: str = "author-1") -> list[Json]:
    """What the finding notices offer the session's run ``run`` now, the reviewed run's
    by default, which it then acknowledges."""
    notices = FindingNotices(reviews)
    found = notices.pending("p", session, run, set(), raised_for=run)
    notices.acknowledge("p", session, run, [n["notice_id"] for n in found])
    return found


@pytest.mark.parametrize("case", [pytest.param(c, id=c.name) for c in RECHECKS])
async def test_only_a_try_that_reached_a_verdict_uses_up_a_recheck(store, case: Recheck) -> None:
    reviews, _, now = store
    if "time" in case.tries:
        reviews.defaults = ReviewConfig(time_seconds=0.05)
    finding = queued_finding(reviews)
    assert [n["finding"] for n in delivered(reviews)] == [finding]
    for n, ended in enumerate(case.tries, 1):
        now[0] += 3601  # each try starts with the hour's calls back
        review = reviews.dispatch("p", "s", "confirmation", **START)
        assert review is not None, f"try {n} did not start: the re-check left the queue"
        assert reviews.run("p", "s", review)["kind"] == "confirmation"
        if ended in ("hour", "time", "rolled"):
            if ended == "rolled":
                spend(reviews, 239)
            model = (
                HourSpender(reviews)
                if ended == "hour"
                else Stalled(reviews)
                if ended == "time"
                else Rolled(reviews, review, now)
            )
            await ReviewerRunner(reviews, "p", "s", review, "owner", model).run()
            assert reviews.run("p", "s", review)["state"] == "capped"
        else:
            reviews.finish(
                "p",
                "s",
                review,
                "owner",
                ended,
                f"The re-check ended {ended}.",
                cap_reached=ended == "capped",
            )
    found = Findings(reviews).get("p", "s", finding)
    assert (queued(reviews, finding), found["recheck"]["attempts"]) == (case.queued, case.counted)
    # Every try is on the finding's card, whichever counts, with the limit that ended it.
    assert found["latest_recheck"]["answer"] == "inconclusive"
    assert found["latest_recheck"].get("limit") == case.limit
    tries = [e for e in found["history"] if e["answer"] == "inconclusive"]
    assert len(tries) == len(case.tries)
    # Tries that ran out say so, and why: on the finding, in the end summary, and to the
    # run whose reviews tried it; while it is still queued, none says it ended.
    ended_by = tuple(t["ended"] for t in (found["recheck_ended"] or {}).get("tries", []))
    assert ended_by == case.ended
    summary = reviews.final_summary("p", "s", None)
    told = [e["ended"] for e in summary["rechecks_ended"]]
    assert told == ([list(case.ended)] if case.ended else [])
    assert summary["fixes_claimed"] == int(case.queued)
    notices = [n for n in delivered(reviews) if n.get("recheck_ended")]
    assert len(notices) == int(not case.queued)


@dataclass(frozen=True)
class Ended:
    """A finding whose re-check's three tries fail, the last ending as ``last`` says:
    ``failed``; ``dropped``, by the next run's recovery once its run's lease lapsed; or
    ``deadline``, ended at its run's end; of ``severity``, raised by a run's final review
    with ``final``; with ``later``, a stale finding of the session re-checked in another
    one. The run told that its tries ran out is the next run of the session where it was
    re-checked to ask, and only that one."""

    name: str
    last: str = "failed"
    severity: str = "fail"
    final: bool = False
    later: bool = False


ENDED: Final = (
    Ended("the_run_that_asks_next_is_told"),
    Ended("after_a_try_the_next_runs_recovery_dropped", last="dropped"),
    Ended("after_a_try_its_runs_end_ended", last="deadline"),
    Ended("a_final_reviews_warn_finding_that_reached_the_agent", severity="warn", final=True),
    Ended("a_stale_finding_rechecked_in_a_later_session", later=True),
)


@pytest.mark.parametrize("case", [pytest.param(c, id=c.name) for c in ENDED])
def test_the_next_run_is_told_once_that_a_findings_tries_ran_out(store, case: Ended) -> None:
    """F3 and the warn findings: the notice that a finding's re-check tries ran out goes
    to the session where it was re-checked, to whichever of its runs asks next, once:
    not only to the run whose review made the last try, which a restart or the run's end
    may have ended, and to a warn finding that reached the agent as much as to a fail one
    (CR-42 as amended)."""
    reviews, _, now = store
    finding = queued_finding(reviews, severity=case.severity, final=case.final)
    assert [n["finding"] for n in delivered(reviews)] == [finding]
    session = "s"
    if case.later:
        assert Findings(reviews).stale("p", "s") == 1
        assert Findings(reviews).queue_rechecks("p", "other") == 1
        session = "other"
    for n in range(3):
        now[0] += 3601
        start = Start(author_run=f"{session}-tries", owner="owner", alias="reviewer")
        review = reviews.dispatch("p", session, "confirmation", **start)
        assert review is not None
        ending = case.last if n == 2 else "failed"
        if ending == "dropped":
            now[0] += 121
            assert reviews.recover("p", session) == 1
        else:
            outcome = "capped" if ending == "deadline" else "failed"
            reviews.finish(
                "p",
                session,
                review,
                "owner",
                outcome,
                f"The re-check ended {ending}.",
                cap_reached=ending == "deadline",
                deadline=ending == "deadline",
            )
    assert not queued(reviews, finding, session)
    told = [n for n in delivered(reviews, session, "next") if n.get("recheck_ended")]
    assert [n["finding"] for n in told] == [finding], "the run that asked next was not told"
    assert told[0]["recheck_ended"]["session"] == session
    assert "no longer tried" in told[0]["recheck_ended"]["said"]
    assert not [n for n in delivered(reviews, session, "after") if n.get("recheck_ended")]


def test_a_call_the_hour_refused_is_named_by_the_hour_once_it_rolls_over(store) -> None:
    """A call the project's hourly calls refused is named by them, however late the
    refusal is read: the hour is the one limit that lapses, and no other is guessed."""
    reviews, _, now = store
    claim(reviews)
    review = reviews.dispatch("p", "s", "checkpoint", **START)
    assert review is not None
    spend(reviews, 240)
    assert reviews.reserve_call("p", "s", review, 100, owner="owner") is None
    now[0] += 3601
    limit, why = reviews.refusal("p", "s", review, 100)
    assert limit == "calls_per_hour", why
    assert "240 calls" in why, why


# --- A review whose final output is refused --------------------------------------------


@dataclass(frozen=True)
class Refused:
    """A reviewer's final output, given twice, and what the retry and the failed
    review's summary say was wrong with it."""

    name: str
    output: str
    error: str
    secret: str | None = None
    """The output's own text that neither may hold."""


REFUSED: Final = (
    Refused("not_json", "All of the window is consistent.", "Invalid JSON"),
    Refused(
        "an_outcome_it_cannot_give",
        '{"outcome":"capped","summary":"Out of calls.","cap_reached":true}',
        "outcome: Input should be 'passed', 'findings' or 'inconclusive'",
    ),
    # A field the output names is the reviewer's own text: it is never quoted.
    Refused(
        "a_field_it_does_not_take",
        '{"outcome":"passed","summary":"Checked.","notes":"none"}',
        "another field: Extra inputs are not permitted",
        "otes",
    ),
    Refused(
        "a_field_named_with_hidden_text",
        '{"outcome":"passed","summary":"Checked.","n\\u202eotes":"none"}',
        "another field: Extra inputs are not permitted",
        "otes",
    ),
    Refused(
        "a_summary_with_hidden_text",
        '{"outcome":"passed","summary":"Checked \\u202eevil."}',
        "the summary",
    ),
)


@pytest.mark.parametrize("case", [pytest.param(c, id=c.name) for c in REFUSED])
async def test_a_review_whose_final_output_is_refused_says_why(store, case: Refused) -> None:
    """A reviewer whose final output fails ``ReviewerFinish`` twice fails: the retry and
    the failed review's summary name the error, field by field, in the platform's words:
    nothing of the output, a field's name included, and no character a reader may not
    see."""
    reviews, _, _ = store
    claim(reviews)
    review = reviews.dispatch("p", "s", "checkpoint", **START)
    assert review is not None
    model = ScriptedModel([ModelTurn(case.output), ModelTurn(case.output)])
    await ReviewerRunner(reviews, "p", "s", review, "owner", model).run()
    run = reviews.run("p", "s", review)
    assert run["state"] == "failed"
    retry = model.requests[1][-1]
    assert retry["role"] == "user"
    for text in (retry["content"], run["summary"]):
        assert case.error in text, text
        assert all(" " <= c <= "~" for c in text), text
        if case.secret is not None:
            assert case.secret not in text, text
    assert "The reviewer returned invalid final output after one retry" in run["summary"]


# --- A file recorded by its hash -------------------------------------------------------


FILE: Final = b"key,rank\n1,4410\n2,4410\n3,4409\n"
"""The file's bytes, which the artifact store did not keep."""
PATH: Final = "results/ranks.csv"
OUTPUT: Final = 400_000
"""The toolbox's output bound in these cases: a read of 64 KiB is shown whole."""


@dataclass(frozen=True)
class Withheld:
    """The agent's ``read_file`` calls of the file, each its offset and length (``None``
    to its end), and the bytes the worker showed when they are not the file's; the
    session that read it, whether a notice rode on each result, and whether the review is
    the run's final one; then whether the review is given the reads, as the agent's
    report, and how coverage counts the file."""

    name: str
    reads: tuple[tuple[int, int | None], ...]
    given: bool
    data: bytes = FILE
    shown: bytes | None = None
    session: str = "s"
    notices: bool = False
    final: bool = False


KIB64: Final = b"0123456789abcde\n" * (TEXT_BYTES // 16)
"""A file of exactly ``TEXT_BYTES``."""

WITHHELD: Final = (
    Withheld("no_reads", (), False),
    Withheld("one_whole_read", ((0, None),), True),
    Withheld("two_reads_that_cover_it", ((0, 12), (12, None)), True),
    Withheld("a_partial_read", ((0, 12),), False),
    Withheld(
        "a_read_showing_other_text",
        ((0, None),),
        False,
        shown=b"key,rank\n1,4410\n2,4410\n3,4410\n",
    ),
    Withheld("a_read_a_notice_rode_on", ((0, None),), True, notices=True),
    Withheld("a_file_with_a_control_character", ((0, None),), False, data=b"rank\x07 4410\n"),
    Withheld("a_read_in_another_session", ((0, None),), False, session="other"),
    Withheld("a_file_of_64_kib", ((0, None),), True, data=KIB64),
    Withheld("a_file_past_64_kib", ((0, None),), False, data=KIB64 + b"!"),
    Withheld("in_the_final_review", ((0, None),), True, final=True),
)


class Disk:
    """The worker's ``read_file`` of one file: the range asked for, of ``shown``, with
    the hash and size of ``data``, the file as the worker reports it."""

    def __init__(self, data: bytes, shown: bytes) -> None:
        self.data, self.shown = data, shown

    async def read_file(self, request: ReadFileRequest) -> FileContent:
        chunk = self.shown[request.offset : request.offset + request.length]
        return FileContent(
            path=request.path,
            sha256=hashlib.sha256(self.data).hexdigest(),
            size=len(self.data),
            offset=request.offset,
            content_b64=base64.b64encode(chunk).decode(),
            eof=request.offset + len(chunk) >= len(self.data),
        )


async def agent_read(
    reviews: ReviewStore,
    context: ExecutionContext,
    data: bytes,
    reads: Sequence[tuple[int, int | None]],
    *,
    path: str = PATH,
    shown: bytes | None = None,
    notices: bool = False,
) -> None:
    """The run's ``read_file`` calls of ``path``, made by the toolbox against the worker
    and archived as the run's message log archives a tool result, with the reads the
    read register keeps; with ``notices``, a job notice rides on each result."""
    toolbox = Toolbox(cast(WorkerClient, Disk(data, shown or data)), context, output_chars=OUTPUT)
    log = RunArchive(Archive(reviews.documents.control), context, run="author", parent=None)
    for n, (offset, length) in enumerate(reads):
        call = ToolCall(
            f"read-{path}-{n}",
            "read_file",
            json.dumps({"path": path, "offset": offset, "length": length or len(data)}),
        )
        operation = f"op-{path}-{n}"
        await log.start_tool(call, operation)
        outcome = await toolbox.call(call, operation)
        if notices:
            notice = Notice("jobs", ("exe-1",), "job_notices", {"exe-1": "succeeded"})
            attach_notices(
                Transcript(context=agent.AgentContext(messages=[])), outcome, OUTPUT, [notice]
            )
            assert json.loads(outcome.text)["job_notices"]
        message = {"role": "tool", "tool_call_id": call.id, "content": outcome.text}
        await log.append(
            message, Appended("tool_result", call=call, outcome=outcome, operation_id=operation)
        )


class Slicing:
    """A reviewer that reads the manifest, then each item it lists once, in slices its
    output bound allows, records a check and passes."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, messages: Sequence[Any], tools: Sequence[Any]) -> ModelTurn:
        self.calls += 1
        results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        listed = [
            item["evidence"]
            for result in results
            if isinstance(result.get("evidence"), list)
            for item in result["evidence"]
        ]
        if not listed:
            return self.turn([("review_manifest", {})])
        read = {r["evidence"] for r in results if isinstance(r.get("evidence"), str)}
        unread = [e for e in listed if e not in read]
        if unread:
            return self.turn([("review_read", {"evidence": e, "count": 4000}) for e in unread])
        if not any("checked" in r for r in results):
            return self.turn([("review_checked", {"statement": "Consistent.", "evidence": listed})])
        return ModelTurn(json.dumps({"outcome": "passed", "summary": "Checked."}))

    def turn(self, calls: list[tuple[str, Any]]) -> ModelTurn:
        return ModelTurn(
            None,
            tuple(
                ToolCall(f"c{self.calls}-{n}", name, json.dumps(args))
                for n, (name, args) in enumerate(calls)
            ),
        )


def recorded(source: ArtifactPublicationSource) -> ArtifactPublicationSource:
    return source.model_copy(update={"kind": "execution_record", "execution_id": "exe-1"})


@pytest.mark.parametrize("case", [pytest.param(c, id=c.name) for c in WITHHELD])
async def test_a_file_recorded_by_its_hash_is_read_by_reference_or_through_the_agent(
    tmp_path: Path, case: Withheld
) -> None:
    """A file the store records by its hash says so plainly; the agent's own reads of it,
    when together they show every byte, the bytes have its hash and hold no control
    character, are given as the agent's report, within 64 KiB a file; coverage counts the
    file through them or by reference, never as an item with nothing to read, and the
    final summary names it."""
    reviews, inventory, source = build(tmp_path)
    try:
        inventory.record_metadata(
            recorded(source),
            PATH,
            sha256=hashlib.sha256(case.data).hexdigest(),
            size=len(case.data),
            media_type="text/csv",
            note="quota",
        )
        context = source.context.model_copy(update={"session_id": case.session})
        await agent_read(
            reviews, context, case.data, case.reads, shown=case.shown, notices=case.notices
        )
        ingest_artifacts(reviews, "p", "s", drain=True)
        start = Start(author_run="author", owner="owner", alias="scripted")
        if case.final:
            review = reviews.dispatch("p", "s", "terminal", final=True, answer="Done.", **start)
        else:
            review = reviews.dispatch("p", "s", "checkpoint", **start)
        assert review is not None
        listed = reviews.manifest("p", "s", review, limit=50)["evidence"]
        (item,) = [i for i in listed if i["kind"] == "artifact"]
        held = reviews.evidence("p", "s", review, item["evidence"])["payload"]
        assert held["availability"] == "hash_only", held
        why = "recorded by hash, bytes not kept: the project's artifact retention quota was full"
        assert held["reason"] == why
        given = [i for i in listed if i["kind"] == "agent_read"]
        assert bool(given) == case.given, listed
        if case.given:
            (read,) = given
            assert read["locator"]["reported_by"] == "agent"
            found = reviews.read_evidence("p", "s", review, read["evidence"], count=16000)
            assert found["text"] == case.data.decode()[:16000]
            assert "not read by the platform" in found["reported"]
            assert "matches" in found["reported"]
        await ReviewerRunner(reviews, "p", "s", review, "owner", Slicing()).run()
        run = reviews.run("p", "s", review)
        # Read by reference or through the agent, the item is not one with nothing to read.
        assert run["state"] == "passed", run["summary"]
        items = reviews.coverage("p", "s")["items"]
        assert (items["read_by_reference"], items["agent_reads_given"]) == (
            (0, 1) if case.given else (1, 0)
        )
        assert items["not_read"] == 0
        summary = reviews.final_summary("p", "s", review)
        assert summary["unread"] == []
        assert summary["by_hash"] == [
            {"path": f"sessions/s/{PATH}", "why": why, "agent_reads_given": case.given}
        ]
    finally:
        reviews.documents.close()


async def test_a_snapshot_is_given_at_most_a_mebibyte_of_the_agents_reads(tmp_path: Path) -> None:
    """Seventeen files of 64 KiB, each read whole: the first sixteen fill the snapshot's
    ``AGENT_READ_BYTES``, and the last is read by reference."""
    reviews, inventory, source = build(tmp_path)
    count = AGENT_READ_BYTES // TEXT_BYTES + 1
    try:
        for n in range(count):
            data = KIB64[:-6] + f"{n:05d}\n".encode()
            inventory.record_metadata(
                recorded(source),
                f"results/{n}.txt",
                sha256=hashlib.sha256(data).hexdigest(),
                size=len(data),
                media_type="text/plain",
                note="quota",
            )
            await agent_read(reviews, source.context, data, ((0, None),), path=f"results/{n}.txt")
        ingest_artifacts(reviews, "p", "s", drain=True)
        review = reviews.dispatch(
            "p", "s", "checkpoint", author_run="author", owner="owner", alias="scripted"
        )
        assert review is not None
        listed = reviews.manifest("p", "s", review, limit=50)["evidence"]
        assert sum(1 for i in listed if i["kind"] == "artifact") == count
        assert sum(1 for i in listed if i["kind"] == "agent_read") == count - 1
    finally:
        reviews.documents.close()


class Judging:
    """A final reviewer that keeps what it is told and given of a file kept by its hash:
    its rubric, and its reads of the file's item and of the agent's report of it; it
    records the file's value as checked, from the agent's report, saying so, and passes."""

    def __init__(self) -> None:
        self.system = ""
        self.read: dict[str, Json] = {}
        self.calls = 0

    async def complete(self, messages: Sequence[Any], tools: Sequence[Any]) -> ModelTurn:
        self.calls += 1
        self.system = str(messages[0]["content"])
        results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        listed = next((r["evidence"] for r in results if isinstance(r.get("evidence"), list)), [])
        if not listed:
            return self.turn([("review_manifest", {})])
        wanted = {
            i["kind"]: i["evidence"] for i in listed if i["kind"] in ("artifact", "agent_read")
        }
        read = {r["evidence"]: r for r in results if isinstance(r.get("evidence"), str)}
        if unread := [e for e in wanted.values() if e not in read]:
            return self.turn([("review_read", {"evidence": e}) for e in unread])
        self.read = {kind: read[evidence] for kind, evidence in wanted.items()}
        if not any("checked" in r for r in results):
            said = "Key 3 ranks 4409 in the result file, as the agent's report of its read shows."
            return self.turn(
                [("review_checked", {"statement": said, "evidence": [wanted["agent_read"]]})]
            )
        return ModelTurn(json.dumps({"outcome": "passed", "summary": "Checked, by the report."}))

    def turn(self, calls: list[tuple[str, Any]]) -> ModelTurn:
        return ModelTurn(
            None,
            tuple(
                ToolCall(f"j{self.calls}-{n}", name, json.dumps(args))
                for n, (name, args) in enumerate(calls)
            ),
        )


async def test_a_result_kept_by_its_hash_and_read_by_the_agent_is_neither_missing_nor_verified(
    tmp_path: Path,
) -> None:
    """Lane K1's case (CR-49 as amended): the run's result file was kept by its hash only,
    and the agent read all of it. The reviewer is told that the revision exists, that its
    missing bytes are no sign it was faked or never written, so no finding, and that the
    agent's read is the agent's report, never a mechanical check, which its read says too;
    without a read the file is not verifiable from the record, a note at most. The review
    counts the file read through that report: neither missing, nor read by reference, nor
    read whole by the platform."""
    reviews, inventory, source = build(tmp_path)
    try:
        inventory.record_metadata(
            recorded(source),
            PATH,
            sha256=hashlib.sha256(FILE).hexdigest(),
            size=len(FILE),
            media_type="text/csv",
            note="quota",
        )
        await agent_read(reviews, source.context, FILE, ((0, None),))
        ingest_artifacts(reviews, "p", "s", drain=True)
        start = Start(author_run="author", owner="owner", alias="scripted")
        answer = f"Done: {PATH} ranks every key; key 3 ranks 4409."
        review = reviews.dispatch("p", "s", "terminal", final=True, answer=answer, **start)
        assert review is not None
        reviewer = Judging()
        await ReviewerRunner(reviews, "p", "s", review, "owner", reviewer).run()
        told = " ".join(reviewer.system.split())
        for words in (
            "The revision exists",
            "no sign that the file was faked or never written",
            "raise no finding that it is missing",
            "it is not a mechanical check of a computation",
            "not thereby verified",
            "not verifiable from the record",
            "never a warn or a fail",
        ):
            assert words in told, words
        held = reviewer.read["artifact"]
        assert held["availability"] == "hash_only"
        assert "recorded by hash, bytes not kept" in held["text"]
        report = reviewer.read["agent_read"]
        assert report["text"] == FILE.decode()
        assert "Reported by the agent" in report["reported"]
        assert "not a mechanical check of a computation" in report["reported"]
        run = reviews.run("p", "s", review)
        assert run["state"] == "passed", run["summary"]
        items = reviews.coverage("p", "s")["items"]
        assert (items["agent_reads_given"], items["read_by_reference"], items["not_read"]) == (
            1,
            0,
            0,
        )
        (named,) = reviews.final_summary("p", "s", review)["by_hash"]
        assert named["agent_reads_given"] is True
    finally:
        reviews.documents.close()


# --- The final review on an answer short of its goal -----------------------------------


def test_the_final_rubric_asks_an_answer_short_of_its_goal_for_its_account() -> None:
    """An answer that finishes short of what was asked is held to its account wherever
    the run gave it, as ``plan_finish`` asks for it: what was tried, what stopped each
    attempt and who set that limit, another method or that it was not attempted; a limit
    of the user's needs the user's say only when the user could lift it, nothing the user
    said settles it and the run could ask. An account's ``settled_by`` (lane K4) names
    the user's message that settles it: such a statement once the reviewer finds the
    message in the request item, and the user's, and it does settle the limit."""
    final = " ".join(RUBRIC[RUBRIC.index("A final review") :].split())
    for words in (
        "short of what was asked",
        "remaining work",
        "what was tried",
        "the limit that stopped each attempt and who set it",
        "at least one other method",
        "not attempted",
        "agrees with what the run did",
        "could lift",
        "a stop, a pause or a fallback",
        "settled_by names the user's message",
        "which you find in the request item, is the user's and does settle it",
        "one that does not settles nothing",
        "ask_user",
    ):
        assert words in final, words


def test_the_rubric_says_how_to_read_a_file_recorded_by_its_hash() -> None:
    rubric = " ".join(RUBRIC.split())
    for words in (
        "hash_only",
        "agent_read",
        "reported by the agent",
        "not a mechanical check",
    ):
        assert words in rubric, words


class Opening:
    """A final reviewer that keeps the first message it is given, and passes."""

    def __init__(self) -> None:
        self.opening: Json | None = None

    async def complete(self, messages: Sequence[Any], tools: Sequence[Any]) -> ModelTurn:
        if self.opening is None:
            self.opening = json.loads(messages[1]["content"])
        return ModelTurn(json.dumps({"outcome": "inconclusive", "summary": "Not checked."}))


@pytest.mark.parametrize("asks", [True, False])
async def test_the_final_review_is_given_the_plans_remaining_work_and_whether_the_run_could_ask(
    store, asks: bool
) -> None:
    """The plan item holds the goal's remaining work, where ``plan_finish`` keeps each
    item's account, and the first message says whether the run was offered ``ask_user``."""
    reviews, documents, _ = store
    plans = SessionPlans(documents)
    author = PlanAuthority(
        scope=PlanScope(project_id="p", session_id="s"), role="main", run_id="author-1"
    )
    made = plans.publish(author, "publish", body(step("one")), "Initial plan")
    plans.progress(author, "progress", made.ref, "one", 0, "skipped", "Blocked by memory.")
    current = plans.current(author)
    assert current is not None
    account = "The degree-6 rank. Tried: dense rank, stopped by memory (set by the user)."
    plans.set_status(
        author,
        "finish",
        made.ref,
        current.head.status_revision,
        current.head.progress_cursor,
        "completed",
        "Finished short.",
        outcome=GoalOutcome(
            status="partially_achieved", summary="Part.", evidence=(), remaining_work=(account,)
        ),
    )
    claim(reviews, "The task is complete; the degree-6 rank was not measured.")
    reviewer = Opening()
    reviews.defaults = ReviewConfig(final_review="after")
    controller = ReviewController(
        reviews, context_for(reviews), run_id="author-1", model=reviewer, alias="reviewer"
    )
    controller.asks = asks
    summary = await controller.terminal(
        [], "The task is complete; the degree-6 rank was not measured."
    )
    review = summary["final_review"]["review"]
    listed = reviews.manifest("p", "s", review, limit=50)["evidence"]
    (plan,) = [i for i in listed if i["kind"] == "plan"]
    held = reviews.evidence("p", "s", review, plan["evidence"])["payload"]
    assert held["remaining_work"] == [account]
    assert reviewer.opening is not None
    assert reviewer.opening["final"]["ask_user"] == ("offered" if asks else "not offered")


class Openings:
    """A reviewer, through the scripted gateway, that keeps the first message each review
    gives it, reads the manifest and ends inconclusive."""

    def __init__(self) -> None:
        self.openings: list[Json] = []

    def __call__(self, messages: list[Any]) -> Reply:
        if len(messages) == 2:
            self.openings.append(json.loads(str(messages[1]["content"])))
            return Reply(calls=[call("review_manifest")])
        return Reply(
            json.dumps({"outcome": "inconclusive", "summary": "Read.", "cap_reached": False})
        )

    @property
    def final(self) -> Json:
        """What the run's one final review was told of the run's end."""
        (found,) = [cast(Json, opening["final"]) for opening in self.openings if "final" in opening]
        return found


async def test_a_main_runs_final_review_is_told_the_run_could_ask(harness: Harness) -> None:
    """Through the harness: a main run is offered ``ask_user``, and its final review is
    told so (CR-48 as amended)."""
    harness.configure_reviews(ReviewConfig())
    reviewer = Openings()
    harness.gateway.reviewer = reviewer
    await harness.run("run-1", [Reply("Done: the check gave 16.")], reviewer=True)
    assert reviewer.final["ask_user"] == "offered"


async def test_a_root_that_delegated_has_its_final_review_told_it_could_ask(
    delegating: Harness,
) -> None:
    """A root run that delegated is still the main run, offered ``ask_user``: its final
    review is told so, as its child, which asks its parent, has no reviews of its own."""
    delegating.configure_reviews(ReviewConfig())
    reviewer = Openings()
    delegating.gateway.reviewer = reviewer
    root = await delegating.run(
        "root",
        [Reply(calls=[CHECK]), wait(), Reply("Done: C-1 holds.")],
        delegated=[Reply(calls=[call("python", code="print(2**16 % 17)")]), *submitted()],
        reviewer=True,
    )
    assert children(delegating, root)
    assert reviewer.final["ask_user"] == "offered"


# --- What the plan item gives of the work a plan gives up --------------------------------


def _part(name: str, length: int) -> str:
    """A part of an account about ``length`` characters long, opening with ``name`` and
    closing with ``(end of <name>)``, so that a cut anywhere in it shows."""
    close = f"(end of {name})"
    filler = " ".join(f"{name}-word-{n}" for n in range(length))
    return f"{name} {filler[: length - len(name) - len(close) - 2].rstrip()} {close}"


_TASK: Final = re.compile(r"\[(msg-[0-9a-f]{16}) · task\]")
"""The archive ID of a run's task, as its message's header names it."""


def _reviewed_plan(harness: Harness) -> Json:
    """The plan item of the session's latest final review, as its reviewer is given it."""
    documents = harness.documents()
    try:
        reviews = ReviewStore(documents)
        (review, *_) = [
            run["review_id"]
            for run in reviews.listing(PROJECT, SESSION)["reviews"]
            if run["kind"] == "terminal"
        ]
        listed = reviews.manifest(PROJECT, SESSION, review, limit=50)["evidence"]
        (plan,) = [item for item in listed if item["kind"] == "plan"]
        return reviews.evidence(PROJECT, SESSION, review, plan["evidence"])["payload"]
    finally:
        documents.close()


async def test_a_finishs_account_reaches_the_plan_item_whole_with_every_part(
    harness: Harness,
) -> None:
    """A finish short of achieved whose one entry gives every part an account has: the item,
    the steps by ``step_id`` and ``step_ids``, attempts whose limits the user set, the user
    asked about one (``asked``) and a message of theirs settling the other
    (``settled_by``), an attempt the platform's limit stopped, and other methods, each
    with why not. Kept as text as long as the plan keeps one, the account reaches the
    final review's plan item whole, each part's words in it, its last among them
    (CR-48 as amended; PD-10)."""
    harness.configure_reviews(ReviewConfig())
    harness.gateway.reviewer = Openings()
    question = asked(harness)
    parts = {
        name: _part(name, length)
        for name, length in (
            ("item", 520), ("m1", 560), ("l1", 230), ("m2", 560), ("l2", 230), ("m3", 300),
            ("l3", 200), ("o1", 330), ("w1", 480), ("o2", 180), ("w2", 220),
        )
    }  # fmt: skip
    settled: list[str] = []

    def finish(messages: list[Any]) -> Sequence[tuple[str, Json]]:
        task = next(
            found[1]
            for message in messages
            if message["role"] == "user" and (found := _TASK.search(str(message.get("content"))))
        )
        settled.append(task)
        entry = {
            "item": parts["item"],
            "step_id": CELLS,
            "step_ids": ["writeup"],
            "tried": [
                {"method": parts["m1"], "limit": parts["l1"], "set_by": "user", "asked": question},
                {"method": parts["m2"], "limit": parts["l2"], "set_by": "user", "settled_by": task},
                {"method": parts["m3"], "limit": parts["l3"], "set_by": "platform"},
            ],
            "other_methods": [
                {"method": parts["o1"], "why_not": parts["w1"]},
                {"method": parts["o2"], "why_not": parts["w2"]},
            ],
        }
        made = finishing("finish", [entry]).calls_from
        assert made is not None
        return made(messages)

    record = await harness.run(
        "root", [*planned_both_left(), Reply(calls_from=finish), Reply(FINAL)], reviewer=True
    )
    assert record.stopped == "answered", record.stopped
    outcome = kept_outcome(harness)
    assert outcome is not None, "the finish was not kept"
    (text,) = outcome["remaining_work"]
    assert MAX_TEXT - 100 < len(text) <= MAX_TEXT, len(text)
    held = _reviewed_plan(harness)
    assert held["remaining_work"] == [text]
    (given,) = held["remaining_work"]
    (task,) = settled
    for words in (
        *parts.values(),
        "(steps cells, writeup)",
        f"(set by the user; the user was asked in {question})",
        f"(set by the user; settled by the user's message {task})",
        "(set by the platform)",
    ):
        assert words in given, words
    assert "left_out" not in held, held["left_out"]


def _abandoned_carrying(plans: SessionPlans, author: PlanAuthority) -> Any:
    """The session's plan, its first step begun, abandoned carrying that step into the
    plan that replaces it, as ``plan_finish`` keeps such an abandon; its receipt."""
    made = plans.publish(author, "publish", body(step("one"), step("two")), "Initial plan")
    plans.progress(author, "progress", made.ref, "one", 0, "in_progress", "Begun.")
    current = plans.compact_current(author)
    assert current is not None
    plans.set_status(
        author,
        "abandon",
        made.ref,
        current.head.status_revision,
        current.head.progress_cursor,
        "abandoned",
        "Replaced by a plan that measures it otherwise.",
        outcome=GoalOutcome(
            status="not_achieved",
            summary="Replaced.",
            evidence=(),
            remaining_work=(f"Step one's work (step one). {CARRIED}",),
        ),
        carried=carried_steps(current.version.body, {0: ("one",)}),
    )
    return made


def test_a_carried_step_reaches_the_plan_item_pending_then_given_up(store) -> None:
    """An abandon that carries a begun step into the plan that replaces it, which no plan
    takes on: the review's plan item gives the step under ``carried``, by its ID and title,
    pending, and says what that means; once it is given up, as a run that answers with no
    plan made to replace it gives it up, the step is under ``unaccounted`` instead, which
    the review judges as work given up without an account (CR-48 as amended; PD-10)."""
    reviews, documents, _ = store
    plans = SessionPlans(documents)
    author = PlanAuthority(
        scope=PlanScope(project_id="p", session_id="s"), role="main", run_id="author-1"
    )
    made = _abandoned_carrying(plans, author)

    def item(review: str) -> Json:
        listed = reviews.manifest("p", "s", review, limit=50)["evidence"]
        (plan,) = [i for i in listed if i["kind"] == "plan"]
        return reviews.evidence("p", "s", review, plan["evidence"])["payload"]

    claim(reviews, "The plan is replaced; step one goes to the next plan.")
    first = reviews.dispatch("p", "s", "terminal", **START)
    assert first is not None
    held = item(first)
    assert held["status"] == "abandoned"
    assert held["carried"] == [{"step": "one", "title": "One", "status": "pending"}]
    assert "unaccounted" not in held, held
    assert PLAN_FIELDS_ABOUT in held["about"]
    reviews.finish("p", "s", first, "owner", "inconclusive", "Read.")
    assert plans.give_up_carried(author, "give-up", made.ref) is not None
    claim(reviews, "Done without a new plan.", "m2")
    second = reviews.dispatch("p", "s", "terminal", **START)
    assert second is not None
    held = item(second)
    assert "carried" not in held, held
    (gap,) = held["unaccounted"]
    assert gap.startswith(
        "step one (One) was carried into the plan that replaces this one, but no plan was "
        "made to replace it"
    ), gap
    assert PLAN_FIELDS_ABOUT in held["about"]
    (text,) = held["remaining_work"]
    assert CARRIED not in text, text


def test_the_plan_items_lists_are_cut_to_its_bound_each_cut_counted(
    store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plan item over half an item's bound halves its steps first, then the other lists,
    the remaining work last, until it fits, and counts what each cut left out, the steps
    by their ``total``: an account of remaining work is never clipped (CR-48 as
    amended)."""
    _, documents, _ = store
    plans = SessionPlans(documents)
    author = PlanAuthority(
        scope=PlanScope(project_id="p", session_id="s"), role="main", run_id="author-1"
    )
    _abandoned_carrying(plans, author)
    with documents.control.read() as tx:
        found = plan_item(plans, tx.sql, "p", "s", "author-1")
    assert found is not None
    whole = found[1]
    assert (len(whole["steps"]), len(whole["carried"]), len(whole["remaining_work"])) == (2, 1, 1)
    # Just over: one halving of the steps brings it within half the bound.
    fitted = {**whole, "steps": whole["steps"][:1]}
    monkeypatch.setattr(actions, "MAX_ITEM_BYTES", 2 * len(dump(fitted).encode()))
    with documents.control.read() as tx:
        cut = plan_item(plans, tx.sql, "p", "s", "author-1")
    assert cut is not None
    assert cut[1] == fitted
    # Past every step: the carried steps go next, counted, and the account stays whole.
    fitted = {**whole, "steps": [], "carried": [], "left_out": {"carried": 1}}
    monkeypatch.setattr(actions, "MAX_ITEM_BYTES", 2 * len(dump(fitted).encode()))
    with documents.control.read() as tx:
        cut = plan_item(plans, tx.sql, "p", "s", "author-1")
    assert cut is not None
    assert cut[1] == fitted
    assert cut[1]["total"] == 2


def test_every_row_is_named_once() -> None:
    tables: Sequence[Sequence[Budget | Recheck | Ended | Refused | Withheld]] = (
        BUDGETS,
        RECHECKS,
        ENDED,
        REFUSED,
        WITHHELD,
    )
    for table in tables:
        names = [row.name for row in table]
        assert len(names) == len(set(names))
