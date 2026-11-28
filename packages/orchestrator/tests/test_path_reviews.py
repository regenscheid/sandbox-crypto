# SPDX-License-Identifier: MIT
"""What a review can do and see, where it depends on what the review does not control,
walked end to end (consistency review CR-31, CR-33, CR-42, CR-48 and CR-49 as amended).

Each table is data, a row a case, driven through the review store and the reviewer's own
loop (``ReviewerRunner`` with a scripted reviewer) against a real control store, and each
case reads what is left: whether a review started and with what window and calls, what a
deferral records, a finding's queue and the tries it used, a failed review's summary, the
items a snapshot holds, and how its coverage counts them.

- ``BUDGETS``: a checkpoint due when some of the project's hourly calls are spent, or
  held by a review running in another session: it starts with the calls its window
  needs, its window grown only as far as the hour covers, or waits, recorded once, with
  the calls it needs (CR-31 as amended);
- ``RECHECKS``: how a finding's re-check tries end, and whether its re-check is still
  queued after them: only a try that reached a verdict uses up one of its three, a try a
  limit or a failure ended has a bound of its own, and one the project's hourly calls
  capped counts for neither (CR-42 as amended);
- ``REFUSED``: a reviewer whose final output is refused twice: the retry and the failed
  review's summary say why (CR-33);
- ``WITHHELD``: a file the artifact store recorded by its hash, its bytes not kept, and
  the agent's own reads of it: what the reviewer is given, labelled as the agent's, and
  how coverage counts the item (CR-49 as amended);
- the final review's rubric on an answer that finishes short of what was asked (CR-48).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, TypedDict

import pytest

from sandbox_science.contracts.artifact_inventory import ArtifactPublicationSource
from sandbox_science.orchestrator.consistency.artifacts import ingest_artifacts
from sandbox_science.orchestrator.consistency.findings import Findings
from sandbox_science.orchestrator.consistency.rubric import RUBRIC
from sandbox_science.orchestrator.consistency.runner import ReviewerRunner
from sandbox_science.orchestrator.consistency.store import ReviewStore
from sandbox_science.orchestrator.context.history import Archive
from sandbox_science.orchestrator.context.history.archive import Entry
from sandbox_science.orchestrator.context.history.reads import reads_of
from sandbox_science.orchestrator.documents import USER
from sandbox_science.orchestrator.model import ModelTurn

from .scripted import ScriptedModel
from .test_artifact_review import build
from .test_consistency import MAIN, claim
from .test_consistency import store as store
from .test_consistency_budget import claims
from .test_finding_lifecycle import P2, R1, R2, raise_on
from .test_review_limits import LabReviewer, deferrals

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


@pytest.mark.parametrize("case", [pytest.param(c, id=c.name) for c in BUDGETS])
def test_a_review_starts_only_with_the_calls_its_window_needs(store, case: Budget) -> None:
    reviews, documents, now = store
    spend(reviews, case.used)
    if case.held:
        reviews.observe(
            "p",
            "other",
            "o1",
            "transcript",
            {"run": "author-2", "message": 1},
            {"role": "assistant", "content": "The other session's step."},
        )
        other = reviews.dispatch("p", "other", "checkpoint", **Start(START, owner="owner-2"))
        assert other is not None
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
        # Once the hour's calls are back, the waiting work is reviewed from the watermark.
        now[0] += 3601
        later = reviews.dispatch("p", "s", "checkpoint", **START)
        assert later is not None
        assert reviews.run("p", "s", later)["start_seq"] <= seqs[0]
        return
    assert review is not None, "the review waited with the calls its window needs left"
    run = reviews.run("p", "s", review)
    # Positions are the project's: the other session's item may come first.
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


# --- A finding's re-check tries --------------------------------------------------------


@dataclass(frozen=True)
class Recheck:
    """How each of a finding's re-check tries ends: an outcome of its review, or ``hour``
    for one the project's hourly calls capped; then whether the re-check is still queued
    and how many tries count against its three (``recheck.attempts``)."""

    name: str
    tries: tuple[str, ...]
    queued: bool
    counted: int


RECHECKS: Final = (
    Recheck("verdicts_without_an_answer_use_up_the_three", ("inconclusive",) * 3, False, 3),
    # Tries the hour capped would use up a finding's three re-checks within minutes.
    Recheck("tries_the_hour_capped_count_for_nothing", ("hour",) * 4, True, 0),
    Recheck(
        "a_limit_does_not_use_up_the_three",
        ("capped", "capped", "inconclusive", "inconclusive"),
        True,
        2,
    ),
    Recheck("tries_a_failure_ended_have_a_bound_of_their_own", ("failed",) * 3, False, 0),
    Recheck("a_verdict_after_two_failures", ("failed", "failed", "inconclusive"), True, 1),
)


def queued_finding(reviews: ReviewStore) -> str:
    """A ``fail`` finding on a document block, whose re-check the next revision queued."""
    documents = reviews.documents
    doc = documents.create(
        "p", name="report", title="Report", text=R1, author=MAIN, session_id="s"
    ).document_id
    reviews.ingest_documents("p", "s")
    first = reviews.dispatch("p", "s", "terminal", **START)
    assert first is not None
    finding = raise_on(reviews, first, P2, "fail", "contradicting_value", "f1")
    reviews.finish("p", "s", first, "owner", "findings", "One finding.")
    documents.edit_source("p", doc, base=1, text=R2, author=USER, reason="r2", operation_id="r2")
    assert Findings(reviews).queue_rechecks("p", "s") == 1
    return finding


@pytest.mark.parametrize("case", [pytest.param(c, id=c.name) for c in RECHECKS])
def test_only_a_try_that_reached_a_verdict_uses_up_a_recheck(store, case: Recheck) -> None:
    reviews, _, now = store
    finding = queued_finding(reviews)
    for n, ended in enumerate(case.tries, 1):
        now[0] += 200
        review = reviews.dispatch("p", "s", "confirmation", **START)
        assert review is not None, f"try {n} did not start: the re-check left the queue"
        if ended == "hour":
            # Another session spent the hour meanwhile, and the try ran out of calls.
            spend(reviews, 240)
            reviews.finish(
                "p",
                "s",
                review,
                "owner",
                "capped",
                "The project's reviewer call cap was reached: 240 of 240 calls in the last "
                "hour, after 1 call of this review. Recorded findings are retained.",
                cap_reached=True,
            )
            now[0] += 3601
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
    queued = finding in {target for target, _ in reviews.confirmation_targets("p", "s")}
    assert (queued, found["recheck"]["attempts"]) == (case.queued, case.counted)
    # Every try is on the finding's card, whichever counts.
    assert found["latest_recheck"]["answer"] == "inconclusive"
    tries = [e for e in found["history"] if e["answer"] == "inconclusive"]
    assert len(tries) == len(case.tries)


# --- A review whose final output is refused --------------------------------------------


@dataclass(frozen=True)
class Refused:
    """A reviewer's final output, given twice, and what the retry and the failed
    review's summary say was wrong with it."""

    name: str
    output: str
    error: str


REFUSED: Final = (
    Refused("not_json", "All of the window is consistent.", "Invalid JSON"),
    Refused(
        "an_outcome_it_cannot_give",
        '{"outcome":"capped","summary":"Out of calls.","cap_reached":true}',
        "outcome: Input should be 'passed', 'findings' or 'inconclusive'",
    ),
    Refused(
        "a_field_it_does_not_take",
        '{"outcome":"passed","summary":"Checked.","notes":"none"}',
        "notes: Extra inputs are not permitted",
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
    the failed review's summary name the error, field by field."""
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
    assert case.error in retry["content"], retry["content"]
    assert case.error in run["summary"], run["summary"]
    assert "The reviewer returned invalid final output after one retry" in run["summary"]


# --- A file recorded by its hash -------------------------------------------------------


FILE: Final = b"key,rank\n1,4410\n2,4410\n3,4409\n"
"""The file's bytes, which the artifact store did not keep."""


@dataclass(frozen=True)
class Withheld:
    """The agent's ``read_file`` calls of the file, each its offset and length (``None``
    to its end), and the text each showed when it is not the file's; whether the review
    is given them, as the agent's report, and how coverage counts the file."""

    name: str
    reads: tuple[tuple[int, int | None], ...]
    given: bool
    reading: str
    shown: bytes | None = None


WITHHELD: Final = (
    Withheld("no_reads", (), False, "by_reference"),
    Withheld("one_whole_read", ((0, None),), True, "agent_read"),
    Withheld("two_reads_that_cover_it", ((0, 12), (12, None)), True, "agent_read"),
    Withheld("a_partial_read", ((0, 12),), False, "by_reference"),
    Withheld(
        "a_read_showing_other_text",
        ((0, None),),
        False,
        "by_reference",
        shown=b"key,rank\n1,4410\n2,4410\n3,4410\n",
    ),
)


def archive_read(
    reviews: ReviewStore, path: str, data: bytes, offset: int, length: int | None, shown: bytes
) -> None:
    """One ``read_file`` call of the session's main run, its result and record as the
    toolbox makes them (``Toolbox._read``), archived with the reads it made."""
    end = len(data) if length is None else min(len(data), offset + length)
    text = shown[offset:end].decode()
    summary = {
        "path": path,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "content": text,
    }
    if end < len(data):
        summary["more"] = f"read again with offset {end} and length {len(data)}"
    record = {
        "read": {
            "path": path,
            "sha256": summary["sha256"],
            "size": len(data),
            "offset": offset,
            "shown": end - offset,
            "complete": offset == 0 and end == len(data),
        }
    }
    arguments = json.dumps({"path": path, "offset": offset, "length": length or len(data)})
    content = json.dumps(summary)
    Archive(reviews.documents.control).append(
        "p",
        "s",
        "author",
        Entry(
            role="tool",
            kind="tool_result",
            content=content,
            source="read_file",
            call_id=f"read-{offset}",
        ),
        reads=reads_of("read_file", arguments, record, content),
    )


@pytest.mark.parametrize("case", [pytest.param(c, id=c.name) for c in WITHHELD])
async def test_a_file_recorded_by_its_hash_is_read_by_reference_or_through_the_agent(
    tmp_path: Path, case: Withheld
) -> None:
    """A file the store records by its hash says so plainly; the agent's own reads of it,
    when together they show it whole and the text has its hash, are given as the agent's
    report, and coverage counts the file read, through them or by reference, never as an
    item with nothing to read."""
    state = build(tmp_path)
    reviews, inventory, source = state
    recorded: ArtifactPublicationSource = source.model_copy(
        update={"kind": "execution_record", "execution_id": "exe-1"}
    )
    try:
        inventory.record_metadata(
            recorded,
            "results/ranks.csv",
            sha256=hashlib.sha256(FILE).hexdigest(),
            size=len(FILE),
            media_type="text/csv",
            note="quota",
        )
        for offset, length in case.reads:
            archive_read(reviews, "results/ranks.csv", FILE, offset, length, case.shown or FILE)
        ingest_artifacts(reviews, "p", "s", drain=True)
        review = reviews.dispatch(
            "p", "s", "checkpoint", author_run="author", owner="owner", alias="scripted"
        )
        assert review is not None
        listed = reviews.manifest("p", "s", review, limit=50)["evidence"]
        (item,) = [i for i in listed if i["kind"] == "artifact"]
        held = reviews.evidence("p", "s", review, item["evidence"])["payload"]
        assert held["availability"] == "hash_only", held
        assert held["reason"] == (
            "recorded by hash, bytes not kept: the project's retention budget was full"
        )
        given = [i for i in listed if i["kind"] == "agent_read"]
        assert bool(given) == case.given, listed
        if case.given:
            (read,) = given
            assert read["locator"]["reported_by"] == "agent"
            found = reviews.read_evidence("p", "s", review, read["evidence"])
            assert found["text"] == FILE.decode()
            assert "not read by the platform" in found["reported"]
            assert "matches" in found["reported"]
        # The lab reviewer reads every item it is given, checks and passes.
        await ReviewerRunner(reviews, "p", "s", review, "owner", LabReviewer()).run()
        run = reviews.run("p", "s", review)
        # Read by reference or through the agent, the item is not one with nothing to read.
        assert run["state"] == "passed", run["summary"]
        items = reviews.coverage("p", "s")["items"]
        assert (items["read_by_reference"], items["read_through_agent"]) == (
            (1, 0) if case.reading == "by_reference" else (0, 1)
        )
        assert items["not_read"] == 0
        summary = reviews.final_summary("p", "s", review)
        assert summary["unread"] == []
        assert summary["items"]["read_through_agent"] == items["read_through_agent"]
    finally:
        reviews.documents.close()


# --- The final review's rubric ---------------------------------------------------------


def test_the_final_rubric_asks_an_answer_short_of_its_goal_for_its_account() -> None:
    """An answer that finishes short of what was asked is held to its account: what was
    tried, what stopped each attempt and who set that limit, another method and why it
    does not fit, and whether the user was asked before a limit of theirs stopped it."""
    final = " ".join(RUBRIC[RUBRIC.index("A final review") :].split())
    for words in (
        "short of what was asked",
        "what was tried",
        "the limit that stopped each attempt and who set it",
        "at least one other method",
        "why it does not fit",
        "the user was not asked",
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


def test_every_row_is_named_once() -> None:
    tables: Sequence[Sequence[Budget | Recheck | Refused | Withheld]] = (
        BUDGETS,
        RECHECKS,
        REFUSED,
        WITHHELD,
    )
    for table in tables:
        names = [row.name for row in table]
        assert len(names) == len(set(names))
