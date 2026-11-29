# SPDX-License-Identifier: MIT
"""Where the plan tools check what an agent gives before they keep it (plans-and-
delegation spec, PD-9, PD-10): a finish short of achieved and its account of each item it
gives up, a delegated run's blocked track step, and evidence given by a workspace path.

Each row of a table is one path, walked end to end through ``cli.main`` against the
in-process worker and the scripted gateway (``loop_harness``; ``test_delegation``'s
``delegating`` fixture for a delegated run), and what is observable at its far end is
checked: what the call returned, and what the plan's records keep. A finish or a blocked
step that lacks its account is refused once, naming what is missing for which item, and
the next is taken as it is given, so that the check never holds the work for good. A path
is pinned to the revision recorded of its file as the workspace holds it at the call,
never to an older one.

The tables are data, so that a later change can make them the single definition the
code's lists are generated from.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, cast

import pytest

from sandbox_science.contracts import WriteFileRequest
from sandbox_science.contracts.artifact_inventory import ArtifactPublicationSource
from sandbox_science.orchestrator.artifacts import ArtifactInventory
from sandbox_science.orchestrator.context.history import body
from sandbox_science.orchestrator.projects import ProjectStore, RunRecord
from sandbox_science.orchestrator.questions import Answer, Questions
from sandbox_science.orchestrator.session_plans import SessionPlans
from sandbox_science.orchestrator.worker_client import WorkerClient

from .loop_harness import (
    PROJECT,
    SESSION,
    TOKEN,
    USER_PLANS,
    Harness,
    Reply,
    call,
    own,
)
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker
from .test_delegation import children, started, wait
from .test_delegation import delegating as delegating
from .test_delegation_tasks import DONE
from .test_delegation_tracks import READ, active_plan

pytestmark = pytest.mark.slow

Json = dict[str, Any]
Message = dict[str, Any]


@dataclass(frozen=True)
class Row:
    """One path, named for what the specification says happens on it."""

    name: str


GIVING_UP: Final[list[Row]] = [
    Row("a-partial-finish-without-entries-is-refused-naming-them"),
    Row("a-partial-finish-with-entries-is-accepted"),
    Row("a-second-finish-is-taken-as-given"),
    Row("a-user-set-limit-with-no-question-asked-is-refused-with-the-instruction-to-ask"),
    Row("a-user-set-limit-the-user-was-asked-about-is-accepted"),
    Row("a-delegated-runs-blocked-step-is-refused-once-and-told-to-report-to-its-parent"),
    Row("an-entry-may-name-several-steps"),
    Row("an-abandon-without-an-account-is-refused-once-naming-what-it-leaves"),
    Row("an-abandon-gives-an-outcome-short-of-achieved"),
    Row("a-delegated-run-names-its-report-to-its-parent-for-a-users-limit"),
    Row("a-delegated-runs-refusal-holds-for-its-reopened-run"),
    Row("a-draft-plan-abandoned-before-any-step-started-is-abandoned-at-once"),
    Row("an-abandon-with-a-step-begun-accounts-for-every-step-not-completed"),
    Row("a-finish-is-refused-again-only-for-a-step-it-had-not-been-refused-for"),
    Row("a-user-set-limit-a-users-message-settles-is-accepted"),
    Row("a-delegated-runs-brief-settles-a-users-limit"),
    Row("an-active-plan-whose-hard-step-never-began-is-not-abandoned-without-an-account"),
    Row("an-active-plan-abandoned-before-any-step-began-is-abandoned-at-once"),
    Row("an-abandon-that-carries-a-step-then-a-plan-with-it-passes"),
    Row("a-finish-that-completes-its-plan-carries-nothing"),
    Row("a-revision-that-changes-a-refused-steps-text-is-asked-about-again"),
    Row("each-gap-no-step-names-is-refused-once-on-its-own"),
    Row("an-abandon-that-carries-a-step-then-answers-is-held-once-and-gives-it-up"),
    Row("an-abandon-that-carries-a-step-then-a-plan-without-it-is-refused-once"),
    Row("an-abandon-that-carries-a-step-then-answers-on-its-last-turn-leaves-it-carried"),
    Row("a-held-run-whose-second-answer-comes-on-its-last-turn-gives-the-steps-up"),
    Row("an-abandon-that-carries-a-step-then-a-plan-with-its-text-under-another-id-passes"),
    Row("a-compact-plan-read-shows-carried-steps-and-unaccounted-gaps"),
    Row("the-plans-notice-shows-carried-steps-and-unaccounted-gaps"),
]
"""The review of K4 added the rows from ``a-delegated-runs-blocked-step`` on, with the
plan's record of what a finish taken as given left unaccounted; its re-check those from
``a-draft-plan-abandoned`` to ``a-delegated-runs-brief-settles``; its second re-check the
last four, and narrowed the abandon's rule: once a step of the plan has begun, an abandon
gives up each step not completed, a hard step never begun among them, while a plan none
of whose steps has begun is abandoned at once; to replace a plan, an abandon's entry may
say its steps are carried into the plan that replaces it. Its final re-check the last two,
and the carried row's plan that holds the cells: a plan that does not take them on is
refused once, and an answer with no plan made is held once, either then recording them as
given up."""
PINS: Final[list[Row]] = [
    Row("a-path-pins-the-revision-of-its-file-as-it-is"),
    Row("a-path-whose-file-changed-is-recorded-again-and-pinned"),
    Row("a-path-whose-file-cannot-be-recorded-again-is-refused-with-why"),
    Row("a-path-is-recorded-again-under-its-own-call-when-call-ids-repeat"),
    Row("a-path-is-recorded-again-under-its-own-call-when-an-operation-is-given-again"),
    Row("a-call-the-plan-refuses-records-no-revision-of-its-paths"),
    Row("a-path-whose-latest-revision-keeps-only-its-hash-is-pinned-as-the-workspace-holds-it"),
]

FINAL: Final = "One of the two cells is measured; the other is not."
CELLS: Final = "cells"
PLAN_BODY: Final[Json] = {
    "goal": "Measure the rank of both cells",
    "feasibility": "The dense rank fits at degree five; degree six may not fit in memory",
    "outputs": [
        {"title": "Ranks", "description": "Both ranks", "evidence_standard": "A rank file"}
    ],
    "tracks": [],
    "phases": [
        {
            "phase_id": "work",
            "title": "Work",
            "steps": [
                {
                    "step_id": CELLS,
                    "title": "Measure both cells",
                    "description": "Measure the rank of both high-degree cells",
                    "evidence_standard": "Each rank with its file",
                },
                {
                    "step_id": "writeup",
                    "title": "Write up",
                    "description": "Write the report",
                    "evidence_standard": "The report",
                },
            ],
        }
    ],
}
TRIED: Final[Json] = {
    "method": "dense rank of the degree-six matrix in a kernel",
    "limit": "a 1,200 s cap on the kernel cell",
    "set_by": "agent",
}
OTHER: Final[Json] = {
    "method": "block Wiedemann over GF(16) as a job",
    "why_not": "not attempted: no implementation was at hand",
}
ENTRY: Final[Json] = {
    "item": "The degree-six cell's rank",
    "step_id": CELLS,
    "tried": [TRIED],
    "other_methods": [OTHER],
}
USER_LIMIT: Final[Json] = {
    **TRIED,
    "limit": "the 16 GiB memory ceiling the user fixed",
    "set_by": "user",
}


def tool_results(record: RunRecord) -> list[Json]:
    """A record's tool results as JSON, in order, a notice-carrying result unwrapped."""
    found: list[Json] = []
    for message in own(record):
        if message["role"] != "tool":
            continue
        value = json.loads(body(str(message["content"])))
        if isinstance(value, dict) and "tool_result" in value:
            value = json.loads(cast(Json, value)["tool_result"])
        found.append(cast(Json, value))
    return found


def standing(messages: Sequence[Message]) -> Json:
    """The plan as the run's latest plan change that took left it (its result's
    ``plan``)."""
    for message in reversed(messages):
        if message["role"] != "tool":
            continue
        value = json.loads(body(str(message["content"])))
        if isinstance(value, dict) and "tool_result" in value:
            value = json.loads(cast(Json, value)["tool_result"])
        if isinstance(value, dict) and isinstance(cast(Json, value).get("plan"), dict):
            return cast(Json, cast(Json, value)["plan"])
    raise AssertionError("no plan change took")


def cursor(plan: Json, step: str) -> int:
    """A step's cursor, as the open steps of a plan change's result give it."""
    return next(int(s["step_cursor"]) for s in plan["open_steps"] if s["step_id"] == step)


def planned(evidence: Sequence[Json] = ()) -> list[Reply]:
    """The run makes its plan and activates it, then records the cells blocked and the
    write-up completed, with ``evidence`` for the write-up."""
    return [
        Reply(calls=[call("plan_create", operation_id="create", body=PLAN_BODY, reason="Plan.")]),
        Reply(
            calls_from=lambda m: [
                call(
                    "plan_activate",
                    operation_id="activate",
                    base=standing(m)["ref"],
                    expected_status_revision=standing(m)["status_revision"],
                    expected_progress_cursor=standing(m)["progress_cursor"],
                    reason="Go.",
                )
            ]
        ),
        Reply(
            calls_from=lambda m: [
                call(
                    "plan_progress",
                    operation_id="progress",
                    base=standing(m)["ref"],
                    expected_status_revision=standing(m)["status_revision"],
                    steps=[
                        {
                            "step_id": CELLS,
                            "expected_step_cursor": cursor(standing(m), CELLS),
                            "status": "blocked",
                            "note": "The degree-six rank was not measured.",
                        },
                        {
                            "step_id": "writeup",
                            "expected_step_cursor": cursor(standing(m), "writeup"),
                            "status": "completed",
                            "note": "Written.",
                            **({"evidence": list(evidence)} if evidence else {}),
                        },
                    ],
                )
            ]
        ),
    ]


def finishing(operation: str, remaining: Sequence[Json | str]) -> Reply:
    """A finish, partially achieved, with ``remaining`` as its remaining work."""
    return Reply(
        calls_from=lambda m: [
            call(
                "plan_finish",
                operation_id=operation,
                base=standing(m)["ref"],
                expected_status_revision=standing(m)["status_revision"],
                expected_progress_cursor=standing(m)["progress_cursor"],
                reason="Done.",
                outcome={
                    "status": "partially_achieved",
                    "summary": "One cell is measured.",
                    "evidence": [],
                    "remaining_work": list(remaining),
                },
            )
        ]
    )


def planned_both_left() -> list[Reply]:
    """The run makes its plan and activates it, then records the cells blocked and the
    write-up skipped, both given up for one reason."""
    made_plan = planned()[:2]
    return [
        *made_plan,
        Reply(
            calls_from=lambda m: [
                call(
                    "plan_progress",
                    operation_id="progress",
                    base=standing(m)["ref"],
                    expected_status_revision=standing(m)["status_revision"],
                    steps=[
                        {
                            "step_id": CELLS,
                            "expected_step_cursor": cursor(standing(m), CELLS),
                            "status": "blocked",
                            "note": "The degree-six rank was not measured.",
                        },
                        {
                            "step_id": "writeup",
                            "expected_step_cursor": cursor(standing(m), "writeup"),
                            "status": "skipped",
                            "note": "Nothing to write up without the rank.",
                        },
                    ],
                )
            ]
        ),
    ]


def recording(operation: str, step: str, status: str, note: str) -> Reply:
    """One step of the active plan recorded ``status``, with ``note``."""
    return Reply(
        calls_from=lambda m: [
            call(
                "plan_progress",
                operation_id=operation,
                base=standing(m)["ref"],
                expected_status_revision=standing(m)["status_revision"],
                step_id=step,
                expected_step_cursor=cursor(standing(m), step),
                status=status,
                note=note,
            )
        ]
    )


def abandoning(operation: str, outcome: Json | None = None) -> Reply:
    """The plan abandoned, with ``outcome`` or none."""
    return Reply(
        calls_from=lambda m: [
            call(
                "plan_finish",
                operation_id=operation,
                base=standing(m)["ref"],
                expected_status_revision=standing(m)["status_revision"],
                expected_progress_cursor=standing(m)["progress_cursor"],
                status="abandoned",
                reason="Stopped.",
                **({"outcome": outcome} if outcome is not None else {}),
            )
        ]
    )


CARRIED_CELLS: Final[Json] = {
    "status": "not_achieved",
    "summary": "Replaced by a plan that measures the cells by block Wiedemann.",
    "evidence": [],
    "remaining_work": [{"item": "Both cells' ranks", "step_ids": [CELLS], "carried": True}],
}
"""An abandon's outcome that carries the cells into the plan that replaces it."""
WITHOUT_CELLS: Final[Json] = {
    **PLAN_BODY,
    "phases": [
        {
            "phase_id": "work",
            "title": "Work",
            "steps": [
                {
                    "step_id": "writeup",
                    "title": "Write up",
                    "description": "Write the report",
                    "evidence_standard": "The report",
                }
            ],
        }
    ],
}
"""A plan that replaces the abandoned one without the cells."""


MIXED: Final[Json] = {
    **CARRIED_CELLS,
    "remaining_work": [*CARRIED_CELLS["remaining_work"], "The other cell."],
}
"""An abandon's outcome that carries the cells and gives an entry as text, a gap its second
abandon is taken without."""
PENDING: Final = (
    "cells: Measure both cells, carried into the plan that replaces this one, not yet taken on"
)
"""How a plans notice and a compact read show the cells while no plan has taken them on."""


def creating(operation: str, body: Json) -> Reply:
    """A plan that replaces the current one, finished or abandoned."""
    return Reply(
        calls_from=lambda m: [
            call(
                "plan_create",
                operation_id=operation,
                body=body,
                reason="Replaced.",
                expected_current=standing(m)["ref"],
            )
        ]
    )


def head_of(harness: Harness, record: RunRecord) -> Json:
    """The head of the plan the run created first, as the store keeps it."""
    plan_id = cast(Json, tool_results(record)[0]["receipt"])["ref"]["plan_id"]
    store = ProjectStore(harness.state)
    try:
        with store.control.read() as tx:
            (found,) = tx.sql.execute(
                "SELECT record FROM session_plan_projections WHERE project=? AND session=? "
                "AND kind='head' AND id=?",
                (PROJECT, SESSION, plan_id),
            ).fetchone()
    finally:
        store.close()
    return cast(Json, json.loads(found))


def plan_status(harness: Harness) -> str:
    """The session's current plan's status."""
    documents = harness.documents()
    try:
        current = SessionPlans(documents).current(USER_PLANS)
    finally:
        documents.close()
    assert current is not None
    return current.head.status


def kept_unaccounted(harness: Harness) -> tuple[str, ...]:
    """What the session's current plan's finish was taken without, as its record keeps it."""
    documents = harness.documents()
    try:
        current = SessionPlans(documents).current(USER_PLANS)
    finally:
        documents.close()
    assert current is not None
    return current.head.unaccounted


def kept_outcome(harness: Harness) -> Json | None:
    """The session's current plan's outcome, as its records keep it."""
    documents = harness.documents()
    try:
        current = SessionPlans(documents).current(USER_PLANS)
    finally:
        documents.close()
    assert current is not None
    head = current.head
    return head.outcome.model_dump(mode="json") if head.outcome is not None else None


def asked(harness: Harness) -> str:
    """A question to the user about the memory ceiling, asked by an earlier run and
    answered; its ID."""
    store = ProjectStore(harness.state)
    try:
        questions = Questions(store.control)
        question = questions.ask(
            harness.context(),
            "20261128T050000000000Z-run-earlier",
            "call-ask",
            "ask-ceiling",
            "May the degree-six rank use more than the 16 GiB memory ceiling?",
        )
        questions.answer(
            PROJECT, SESSION, question.question_id, Answer(kind="free", text="No, keep it.")
        )
        return question.question_id
    finally:
        store.close()


async def walk_giving_up(row: Row, harness: Harness) -> None:
    match row.name:
        case "a-partial-finish-without-entries-is-refused-naming-them":
            record = await harness.run(
                "root",
                [*planned(), finishing("finish", ["The other cell."]), Reply(FINAL)],
            )
            refused = tool_results(record)[-1]
            error = cast(Json, refused.get("error") or {})
            message = str(error.get("message"))
            assert error.get("kind") == "invalid_request", refused
            assert message.startswith("remaining_work_incomplete:"), message
            # The blocked step with no entry, and the entry given as text, each named.
            assert "step cells (blocked: Measure both cells) has no remaining_work entry" in (
                message
            ), message
            assert "remaining_work[0] is text" in message, message
            assert kept_outcome(harness) is None, "the finish was kept"
        case "a-partial-finish-with-entries-is-accepted":
            record = await harness.run(
                "root", [*planned(), finishing("finish", [ENTRY]), Reply(FINAL)]
            )
            finished = tool_results(record)[-1]
            assert "error" not in finished, finished
            assert "remaining_work_incomplete" not in finished, finished
            outcome = kept_outcome(harness)
            assert outcome is not None
            (text,) = outcome["remaining_work"]
            assert text.startswith("The degree-six cell's rank (step cells)."), text
            assert "Tried: dense rank of the degree-six matrix in a kernel, stopped by a " in text
            assert "(set by the agent itself)" in text, text
            assert "Other methods: block Wiedemann over GF(16) as a job: not attempted" in text
        case "a-second-finish-is-taken-as-given":
            record = await harness.run(
                "root",
                [
                    *planned(),
                    finishing("finish", ["The other cell."]),
                    finishing("finish-again", ["The other cell."]),
                    Reply(FINAL),
                ],
            )
            refused, taken = tool_results(record)[-2:]
            assert "error" in refused, refused
            assert "error" not in taken, taken
            gaps = cast(Json, taken.get("remaining_work_incomplete") or {})
            assert any("step cells" in str(g) for g in gaps.get("missing") or []), taken
            outcome = kept_outcome(harness)
            assert outcome is not None
            assert outcome["remaining_work"] == ["The other cell."], outcome
            # The plan's record keeps what it was taken without (the review of K4).
            kept_gaps = kept_unaccounted(harness)
            assert any("step cells" in gap for gap in kept_gaps), kept_gaps
        case "an-entry-may-name-several-steps":
            # Both steps given up for one reason: one entry names them both.
            entry = {
                **{k: v for k, v in ENTRY.items() if k != "step_id"},
                "step_ids": [CELLS, "writeup"],
            }
            record = await harness.run(
                "root", [*planned_both_left(), finishing("finish", [entry]), Reply(FINAL)]
            )
            finished = tool_results(record)[-1]
            assert "error" not in finished, finished
            assert "remaining_work_incomplete" not in finished, finished
            outcome = kept_outcome(harness)
            assert outcome is not None
            (text,) = outcome["remaining_work"]
            assert "(steps cells, writeup)" in text, text
        case "an-abandon-without-an-account-is-refused-once-naming-what-it-leaves":
            record = await harness.run(
                "root",
                [*planned(), abandoning("abandon"), abandoning("abandon-again"), Reply(FINAL)],
            )
            refused, taken = tool_results(record)[-2:]
            message = str(cast(Json, refused.get("error") or {}).get("message"))
            assert message.startswith("remaining_work_incomplete:"), refused
            assert "an abandoned plan gives up the work it leaves" in message, message
            assert "step cells (blocked: Measure both cells)" in message, message
            assert "error" not in taken, taken
            assert cast(Json, taken.get("receipt") or {}).get("action") == "status", taken
            assert plan_status(harness) == "abandoned"
            assert any("an abandoned plan gives up" in gap for gap in kept_unaccounted(harness))
        case "an-abandon-gives-an-outcome-short-of-achieved":
            achieved = {
                "status": "achieved",
                "summary": "Done.",
                "evidence": [],
                "remaining_work": [],
            }
            short = {
                "status": "partially_achieved",
                "summary": "One cell is measured.",
                "evidence": [],
                "remaining_work": [ENTRY],
            }
            record = await harness.run(
                "root",
                [
                    *planned(),
                    abandoning("abandon", achieved),
                    abandoning("abandon-again", short),
                    Reply(FINAL),
                ],
            )
            refused, taken = tool_results(record)[-2:]
            message = str(cast(Json, refused.get("error") or {}).get("message"))
            assert "an abandoned plan's outcome is short of achieved" in message, refused
            assert "error" not in taken, taken
            assert plan_status(harness) == "abandoned"
            outcome = kept_outcome(harness)
            assert outcome is not None
            assert outcome["status"] == "partially_achieved", outcome
            (text,) = outcome["remaining_work"]
            assert text.startswith("The degree-six cell's rank (step cells)."), text
        case "a-draft-plan-abandoned-before-any-step-started-is-abandoned-at-once":
            # A plan replaced before any of its steps began: nothing is given up.
            record = await harness.run(
                "root",
                [
                    Reply(
                        calls=[
                            call(
                                "plan_create", operation_id="create", body=PLAN_BODY, reason="Plan."
                            )
                        ]
                    ),
                    abandoning("abandon"),
                    Reply(FINAL),
                ],
            )
            taken = tool_results(record)[-1]
            assert "error" not in taken, taken
            assert "remaining_work_incomplete" not in taken, taken
            assert plan_status(harness) == "abandoned"
            assert kept_unaccounted(harness) == (), kept_unaccounted(harness)
        case "an-abandon-with-a-step-begun-accounts-for-every-step-not-completed":
            # The cells were begun, the write-up never: with work under way, both are
            # given up (the second re-check of K4).
            begun = recording("begun", CELLS, "in_progress", "Started on the degree-six cell.")
            record = await harness.run(
                "root", [*planned()[:2], begun, abandoning("abandon"), Reply(FINAL)]
            )
            refused = tool_results(record)[-1]
            message = str(cast(Json, refused.get("error") or {}).get("message"))
            assert message.startswith("remaining_work_incomplete:"), refused
            assert "step cells (in_progress: Measure both cells)" in message, message
            assert "step writeup (pending: Write up)" in message, message
            assert plan_status(harness) == "active"
        case "an-active-plan-whose-hard-step-never-began-is-not-abandoned-without-an-account":
            # The write-up is done and the hard cells never began: the abandon gives the
            # cells up, so it is refused for them (the second re-check of K4, reproduced).
            written = recording("written", "writeup", "completed", "Written.")
            record = await harness.run(
                "root", [*planned()[:2], written, abandoning("abandon"), Reply(FINAL)]
            )
            refused = tool_results(record)[-1]
            message = str(cast(Json, refused.get("error") or {}).get("message"))
            assert message.startswith("remaining_work_incomplete:"), refused
            assert "step cells (pending: Measure both cells) needs a remaining_work entry" in (
                message
            ), message
            # The cheap way to replace the plan is named beside the account.
            assert "carried: true" in message, message
            assert "writeup" not in message, message
            assert plan_status(harness) == "active"
        case "an-active-plan-abandoned-before-any-step-began-is-abandoned-at-once":
            record = await harness.run(
                "root", [*planned()[:2], abandoning("abandon"), Reply(FINAL)]
            )
            taken = tool_results(record)[-1]
            assert "error" not in taken, taken
            assert "remaining_work_incomplete" not in taken, taken
            assert plan_status(harness) == "abandoned"
            assert kept_unaccounted(harness) == (), kept_unaccounted(harness)
        case "an-abandon-that-carries-a-step-then-a-plan-with-it-passes":
            # Replaced with work under way: the cells, begun, go to the plan that replaces
            # this one, an entry that needs no other account, and that plan holds them,
            # changed but by their ID; the write-up is done.
            again = json.loads(json.dumps(PLAN_BODY))
            again["phases"][0]["steps"][0]["description"] = "Measure both ranks by Wiedemann"
            record = await harness.run(
                "root",
                [
                    *planned()[:2],
                    recording("begun", CELLS, "in_progress", "Started on the degree-six cell."),
                    recording("written", "writeup", "completed", "Written."),
                    abandoning("abandon", CARRIED_CELLS),
                    creating("replace", again),
                    Reply(FINAL),
                ],
            )
            abandoned, created = tool_results(record)[-2:]
            assert "error" not in abandoned, abandoned
            assert "remaining_work_incomplete" not in abandoned, abandoned
            assert "error" not in created, created
            assert record.stopped == "answered", record.stopped
            # Taken on, the cells hold no answer: the scripted one is the run's.
            assert "answer_held" not in json.dumps(own(record))
            assert record.final_text == FINAL, record.final_text
            head = head_of(harness, record)
            assert head["status"] == "abandoned"
            assert head["unaccounted"] == [], head
            assert [c["step_id"] for c in head["carried"]] == [CELLS], head
            assert head["outcome"]["remaining_work"] == [
                "Both cells' ranks (step cells). Carried into the plan that replaces this one."
            ], head
            assert plan_status(harness) == "draft"
        case "an-abandon-that-carries-a-step-then-answers-is-held-once-and-gives-it-up":
            # The hard step blocked, the plan abandoned carrying it, and the run answers
            # with no plan made: the answer is held once, then taken, and the cells are
            # recorded as given up, the record no longer saying they were carried (the
            # final re-check of K4, reproduced).
            record = await harness.run(
                "root",
                [*planned(), abandoning("abandon", CARRIED_CELLS), Reply(FINAL), Reply(FINAL)],
            )
            assert record.stopped == "answered", record.stopped
            seen = json.dumps(own(record))
            assert "carried_steps" in seen, seen[-2000:]
            assert "Your answer was held once" in seen, seen[-2000:]
            head = head_of(harness, record)
            assert head["status"] == "abandoned", head
            assert head["carried"] == [], head
            assert any(
                "step cells (Measure both cells) was carried into the plan that replaces this "
                "one, but no plan was made to replace it: it is given up" in gap
                for gap in head["unaccounted"]
            ), head
            (text,) = head["outcome"]["remaining_work"]
            assert "Carried into" not in text, text
            assert "Given up without an account" in text, text
        case "an-abandon-that-carries-a-step-then-a-plan-without-it-is-refused-once":
            # The plan that replaces the abandoned one lacks the cells it carried: refused
            # once, naming them; the same plan again is taken, and the cells are recorded
            # as given up on the abandoned plan (the final re-check of K4).
            record = await harness.run(
                "root",
                [
                    *planned(),
                    abandoning("abandon", CARRIED_CELLS),
                    creating("replace", WITHOUT_CELLS),
                    creating("replace-again", WITHOUT_CELLS),
                    Reply(FINAL),
                ],
            )
            refused, taken = tool_results(record)[-2:]
            message = str(cast(Json, refused.get("error") or {}).get("message"))
            assert message.startswith("carried_not_taken_on:"), refused
            assert "step cells (Measure both cells)" in message, message
            assert "error" not in taken, taken
            assert record.stopped == "answered", record.stopped
            head = head_of(harness, record)
            assert head["carried"] == [], head
            assert any(
                "step cells (Measure both cells) was carried into the plan that replaces this "
                "one, which did not take it on" in gap
                for gap in head["unaccounted"]
            ), head
            (text,) = head["outcome"]["remaining_work"]
            assert "Carried into" not in text, text
            assert "Given up without an account" in text, text
            assert plan_status(harness) == "draft"
        case "an-abandon-that-carries-a-step-then-answers-on-its-last-turn-leaves-it-carried":
            # The plan abandoned carrying the cells, and the run answers on its last turn:
            # with no turn to hold the answer for, it stands and the cells stay carried, as
            # after a crash; the next main run's answer is held once for them, and its
            # second answer gives them up (the final re-check of K4).
            first = await harness.run(
                "root",
                [*planned(), abandoning("abandon", CARRIED_CELLS), Reply(FINAL)],
                max_turns=5,
            )
            assert first.stopped == "answered", first.stopped
            assert "answer_held" not in json.dumps(own(first))
            head = head_of(harness, first)
            assert [c["step_id"] for c in head["carried"]] == [CELLS], head
            assert head["unaccounted"] == [], head
            later = await harness.run("later", [Reply(FINAL), Reply(FINAL)])
            assert later.stopped == "answered", later.stopped
            assert "carried_steps" in json.dumps(own(later))
            head = head_of(harness, first)
            assert head["carried"] == [], head
            assert any(
                "but no plan was made to replace it" in gap for gap in head["unaccounted"]
            ), head
        case "a-held-run-whose-second-answer-comes-on-its-last-turn-gives-the-steps-up":
            # Held once for the cells, the run answers again on its last turn: told, it
            # gave them up, so they are recorded as given up (the final re-check of K4).
            record = await harness.run(
                "root",
                [*planned(), abandoning("abandon", CARRIED_CELLS), Reply(FINAL), Reply(FINAL)],
                max_turns=6,
            )
            assert record.stopped == "answered", record.stopped
            assert record.final_text == FINAL, record.final_text
            assert "carried_steps" in json.dumps(own(record))
            head = head_of(harness, record)
            assert head["carried"] == [], head
            assert any(
                "but no plan was made to replace it" in gap for gap in head["unaccounted"]
            ), head
        case "an-abandon-that-carries-a-step-then-a-plan-with-its-text-under-another-id-passes":
            # The plan that replaces the abandoned one holds the cells under another ID,
            # their text as it was: taken on, nothing is refused or held.
            renamed = json.loads(json.dumps(PLAN_BODY))
            renamed["phases"][0]["steps"][0]["step_id"] = "cells-again"
            record = await harness.run(
                "root",
                [
                    *planned(),
                    abandoning("abandon", CARRIED_CELLS),
                    creating("replace", renamed),
                    Reply(FINAL),
                ],
            )
            created = tool_results(record)[-1]
            assert "error" not in created, created
            assert "answer_held" not in json.dumps(own(record))
            assert record.final_text == FINAL, record.final_text
            head = head_of(harness, record)
            assert head["unaccounted"] == [], head
            assert head["outcome"]["remaining_work"] == [
                "Both cells' ranks (step cells). Carried into the plan that replaces this one."
            ], head
        case "a-compact-plan-read-shows-carried-steps-and-unaccounted-gaps":
            # The abandon, refused once for its text entry, is taken the second time: the
            # compact read shows the cells pending and the gap it was taken without.
            record = await harness.run(
                "root",
                [
                    *planned(),
                    abandoning("abandon", MIXED),
                    abandoning("abandon-again", MIXED),
                    Reply(calls=[call("plan_read")]),
                    Reply(FINAL),
                    Reply(FINAL),
                ],
            )
            read = tool_results(record)[-1]
            assert read.get("carried") == [PENDING], read
            gaps = cast(list[str], read.get("unaccounted") or [])
            assert any("remaining_work[1] is text" in gap for gap in gaps), read
        case "the-plans-notice-shows-carried-steps-and-unaccounted-gaps":
            # The earlier run abandons on its last turn, leaving the cells carried: the
            # plans notice before the next run's first turn shows them pending and the gap
            # the abandon was taken without.
            await harness.run(
                "root",
                [
                    *planned(),
                    abandoning("abandon", MIXED),
                    abandoning("abandon-again", MIXED),
                    Reply(FINAL),
                ],
                max_turns=6,
            )
            later = await harness.run("later", [Reply(FINAL), Reply(FINAL)])
            notices = [
                str(m.get("content"))
                for m in own(later)
                if "because someone other than this run changed it" in str(m.get("content"))
            ]
            assert notices, json.dumps(own(later))[:2000]
            assert "not yet taken on" in notices[0], notices[0]
            assert "remaining_work[1] is text" in notices[0], notices[0]
        case "a-finish-that-completes-its-plan-carries-nothing":
            entry = {"item": "The degree-six cell's rank", "step_id": CELLS, "carried": True}
            record = await harness.run(
                "root", [*planned(), finishing("finish", [entry]), Reply(FINAL)]
            )
            refused = tool_results(record)[-1]
            message = str(cast(Json, refused.get("error") or {}).get("message"))
            assert message.startswith("remaining_work_incomplete:"), refused
            assert "remaining_work[0] (cells) is carried, which only an abandon" in message, message
            assert kept_outcome(harness) is None, "the finish was kept"
        case "a-revision-that-changes-a-refused-steps-text-is-asked-about-again":
            # Refused for the cells; a revision changes the cells' text, keeping its ID,
            # and the step is recorded blocked again: the next finish is refused once more
            # for it, not for the text entry it was refused for before, and the one after
            # is taken as given (the second re-check of K4).
            revised = json.loads(json.dumps(PLAN_BODY))
            revised["phases"][0]["steps"][0]["description"] = (
                "Measure the rank of both high-degree cells by block Wiedemann"
            )
            revise = Reply(
                calls_from=lambda m: [
                    call(
                        "plan_revise",
                        operation_id="revise",
                        base=standing(m)["ref"],
                        body=revised,
                        reason="By block Wiedemann.",
                    )
                ]
            )
            again = recording(
                "blocked-again", CELLS, "blocked", "Block Wiedemann did not finish either."
            )
            record = await harness.run(
                "root",
                [
                    *planned(),
                    finishing("finish", ["The other cell."]),
                    revise,
                    again,
                    finishing("finish-again", ["The other cell."]),
                    finishing("finish-last", ["The other cell."]),
                    Reply(FINAL),
                ],
            )
            answers = tool_results(record)
            first, refused, last = answers[-5], answers[-2], answers[-1]
            assert "step cells" in str(cast(Json, first.get("error") or {}).get("message"))
            message = str(cast(Json, refused.get("error") or {}).get("message"))
            assert message.startswith("remaining_work_incomplete:"), refused
            assert "step cells (blocked: Measure both cells) has no remaining_work entry" in (
                message
            ), message
            assert "is text" not in message, message
            assert "error" not in last, last
        case "each-gap-no-step-names-is-refused-once-on-its-own":
            # Refused for an entry given as text; the next finish names a step the plan
            # does not have, another gap no step names: it is refused once more for that
            # gap alone, and the one after is taken as given (the second re-check of K4).
            ghost = {**ENTRY, "item": "The ghost cell's rank", "step_id": "ghost"}
            record = await harness.run(
                "root",
                [
                    *planned(),
                    finishing("finish", ["The other cell.", ENTRY]),
                    finishing("finish-again", [ENTRY, ghost]),
                    finishing("finish-last", [ENTRY, ghost]),
                    Reply(FINAL),
                ],
            )
            first, refused, last = tool_results(record)[-3:]
            said = str(cast(Json, first.get("error") or {}).get("message"))
            assert "remaining_work[0] is text" in said, first
            message = str(cast(Json, refused.get("error") or {}).get("message"))
            assert message.startswith("remaining_work_incomplete:"), refused
            assert "remaining_work[1] names step ghost, which the plan does not have" in (
                message
            ), message
            assert "is text" not in message, message
            assert "error" not in last, last
            assert any("ghost" in gap for gap in kept_unaccounted(harness))
        case "a-finish-is-refused-again-only-for-a-step-it-had-not-been-refused-for":
            # Refused at the first version for the cells; a revision adds a step, recorded
            # blocked: the next finish is refused once more, for that step alone, and the
            # one after is taken as given, keeping both gaps (the re-check of K4).
            extra = {
                "step_id": "extra",
                "title": "Measure the third cell",
                "description": "Measure the rank of the third cell",
                "evidence_standard": "Its rank with its file",
            }
            revised = json.loads(json.dumps(PLAN_BODY))
            revised["phases"][0]["steps"].append(extra)
            revise = Reply(
                calls_from=lambda m: [
                    call(
                        "plan_revise",
                        operation_id="revise",
                        base=standing(m)["ref"],
                        body=revised,
                        reason="A third cell.",
                    )
                ]
            )
            blocked = Reply(
                calls_from=lambda m: [
                    call(
                        "plan_progress",
                        operation_id="extra-blocked",
                        base=standing(m)["ref"],
                        expected_status_revision=standing(m)["status_revision"],
                        step_id="extra",
                        expected_step_cursor=cursor(standing(m), "extra"),
                        status="blocked",
                        note="The third cell's rank was not measured.",
                    )
                ]
            )
            record = await harness.run(
                "root",
                [
                    *planned(),
                    finishing("finish", ["The other cell."]),
                    revise,
                    blocked,
                    finishing("finish-again", ["The other cell."]),
                    finishing("finish-last", ["The other cell."]),
                    Reply(FINAL),
                ],
            )
            answers = tool_results(record)
            first, again, last = answers[-5], answers[-2], answers[-1]
            said = str(cast(Json, first.get("error") or {}).get("message"))
            assert "step cells" in said, first
            message = str(cast(Json, again.get("error") or {}).get("message"))
            assert message.startswith("remaining_work_incomplete:"), again
            assert "step extra (blocked: Measure the third cell)" in message, message
            assert "step cells" not in message, message
            assert "is text" not in message, message
            assert "error" not in last, last
            gaps = kept_unaccounted(harness)
            assert any("step cells" in gap for gap in gaps), gaps
            assert any("step extra" in gap for gap in gaps), gaps
        case "a-user-set-limit-with-no-question-asked-is-refused-with-the-instruction-to-ask":
            entry = {**ENTRY, "tried": [USER_LIMIT]}
            record = await harness.run(
                "root", [*planned(), finishing("finish", [entry]), Reply(FINAL)]
            )
            error = cast(Json, tool_results(record)[-1].get("error") or {})
            message = str(error.get("message"))
            assert "tried[0]'s limit was set by the user" in message, message
            assert "ask the user first, with ask_user, whether they will lift it" in message
            assert "tried[0].asked" in message, message
            # Or the user's own message that already settles it (K3's rubric).
            assert "tried[0].settled_by" in message, message
            assert kept_outcome(harness) is None, "the finish was kept"
        case "a-user-set-limit-a-users-message-settles-is-accepted":
            # The user's task settles the limit (stop at the 16 GiB ceiling): its message,
            # by the archive ID its header names, stands in for a question.

            def settled(messages: list[Message]) -> Sequence[tuple[str, Json]]:
                found = next(
                    match[1]
                    for message in messages
                    if message["role"] == "user"
                    and (match := _ARCHIVED.search(str(message.get("content"))))
                )
                entry = {**ENTRY, "tried": [{**USER_LIMIT, "settled_by": found}]}
                finish = finishing("finish", [entry]).calls_from
                assert finish is not None
                return finish(messages)

            record = await harness.run(
                "root", [*planned(), Reply(calls_from=settled), Reply(FINAL)]
            )
            finished = tool_results(record)[-1]
            assert "error" not in finished, finished
            outcome = kept_outcome(harness)
            assert outcome is not None
            (text,) = outcome["remaining_work"]
            assert "settled by the user's message msg-" in text, text
        case "a-user-set-limit-the-user-was-asked-about-is-accepted":
            question = asked(harness)
            entry = {**ENTRY, "tried": [{**USER_LIMIT, "asked": question}]}
            record = await harness.run(
                "root", [*planned(), finishing("finish", [entry]), Reply(FINAL)]
            )
            finished = tool_results(record)[-1]
            assert "error" not in finished, finished
            outcome = kept_outcome(harness)
            assert outcome is not None
            (text,) = outcome["remaining_work"]
            assert f"(set by the user; the user was asked in {question})" in text, text
        case _:
            raise AssertionError(row.name)


async def walk_delegated(harness: Harness) -> None:
    """A task on a track records its step blocked with a limit the user set and no other
    method: refused once, told to report the limit to its parent and to name another
    method; the same record again is taken, and its note keeps the account."""
    active_plan(harness)
    blocked = call(
        "track_progress",
        step_id="table",
        status="blocked",
        note="The table for a = 9..16 was not made.",
        tried=[
            {
                "method": "tabulating a = 9..16 in the kernel",
                "limit": "the hour the user allowed",
                "set_by": "user",
            }
        ],
    )
    root = await harness.run(
        "root",
        [
            READ,
            Reply(calls=[call("delegate", task="Tabulate a^16 mod 17.", track="tables")]),
            wait(),
            READ,
            Reply(FINAL),
        ],
        delegated=[
            Reply(calls=[blocked]),
            Reply(calls=[blocked]),
            Reply(calls=[call("submit_result", **DONE)]),
            Reply("Done."),
        ],
    )
    assert len(started(root)) == 1
    (child,) = children(harness, root)
    refused, taken = tool_results(child)[:2]
    message = str(cast(Json, refused.get("error") or {}).get("message"))
    assert message.startswith("left_undone:"), refused
    assert "report it to your parent with message_parent" in message, message
    # Or its brief, which settles it (K3's rubric).
    assert "settled_by: brief" in message, message
    assert "other_methods names none" in message, message
    assert "error" not in taken, taken
    documents = harness.documents()
    try:
        current = SessionPlans(documents).current(USER_PLANS)
    finally:
        documents.close()
    assert current is not None
    latest = {s.step_id: s.latest for s in current.steps}["table"]
    assert latest is not None
    assert latest.status == "blocked"
    assert "Tried: tabulating a = 9..16 in the kernel, stopped by the hour the user " in (
        latest.note
    ), latest.note
    # The record keeps what it was taken without (the review of K4).
    assert "Taken as given without: " in latest.note, latest.note
    assert "other_methods names none" in latest.note, latest.note


TRACK_TRIED: Final[Json] = {
    "method": "tabulating a = 9..16 in the kernel",
    "limit": "the hour the user allowed",
    "set_by": "user",
}
TRACK_OTHER: Final[Json] = {
    "method": "tabulating a = 9..16 as a job",
    "why_not": "not attempted: the same hour bounds it",
}
_MESSAGE = re.compile(r"agm-[0-9a-f]{24}")
_ARCHIVED = re.compile(r"\[(msg-[0-9a-f]{16}) · (?:task|user message)\]")


def reported_progress(messages: Sequence[Message]) -> list[tuple[str, Json]]:
    """The track step recorded blocked by the user's limit, naming the message to its
    parent that reported it, the latest message the run sent."""
    sent = [m for message in messages if message["role"] == "tool"
            for m in _MESSAGE.findall(str(message["content"]))]  # fmt: skip
    return [
        call(
            "track_progress",
            step_id="table",
            status="blocked",
            note="The table for a = 9..16 was not made.",
            tried=[{**TRACK_TRIED, "reported": sent[-1]}],
            other_methods=[TRACK_OTHER],
        )
    ]


async def walk_settled_by_brief(harness: Harness) -> None:
    """A task on a track stopped by a limit the user set, which its brief settles (the
    parent's brief says what to do at that limit), names the brief in place of a report
    to its parent: taken the first time (K3's rubric, the review of K4)."""
    active_plan(harness)
    root = await harness.run(
        "root",
        [
            READ,
            Reply(calls=[call("delegate", task="Tabulate a^16 mod 17.", track="tables")]),
            wait(),
            READ,
            Reply(FINAL),
        ],
        delegated=[
            Reply(
                calls=[
                    call(
                        "track_progress",
                        step_id="table",
                        status="blocked",
                        note="The table for a = 9..16 was not made.",
                        tried=[{**TRACK_TRIED, "settled_by": "brief"}],
                        other_methods=[TRACK_OTHER],
                    )
                ]
            ),
            Reply(calls=[call("submit_result", **DONE)]),
            Reply("Done."),
        ],
    )
    (child,) = children(harness, root)
    recorded = tool_results(child)[0]
    assert "error" not in recorded, recorded
    assert "receipt" in recorded, recorded


async def walk_reported(harness: Harness) -> None:
    """A task on a track stopped by a limit the user set reports it to its parent with
    message_parent, then records the step blocked naming that message in place of the
    question a main run would have asked: taken the first time (the review of K4)."""
    active_plan(harness)
    root = await harness.run(
        "root",
        [
            READ,
            Reply(calls=[call("delegate", task="Tabulate a^16 mod 17.", track="tables")]),
            wait(),
            READ,
            Reply(FINAL),
        ],
        delegated=[
            Reply(
                calls=[
                    call(
                        "message_parent",
                        text="The hour you allowed stops a = 9..16; may I go past it?",
                    )
                ]
            ),
            Reply(calls_from=reported_progress),
            Reply(calls=[call("submit_result", **DONE)]),
            Reply("Done."),
        ],
    )
    (child,) = children(harness, root)
    recorded = tool_results(child)[1]
    assert "error" not in recorded, recorded
    assert "receipt" in recorded, recorded


async def walk_reopened(harness: Harness) -> None:
    """A task's blocked step is refused once for what it gave up; reopened, its next run,
    an attempt of the same research work, records it the same way and is taken as given:
    the refusal is kept with the plan and the work, not with one run (the review of K4)."""
    active_plan(harness)
    blocked = call(
        "track_progress",
        step_id="table",
        status="blocked",
        note="The table for a = 9..16 was not made.",
        tried=[{**TRACK_TRIED, "set_by": "agent"}],
    )
    root = await harness.run(
        "root",
        [
            READ,
            Reply(calls=[call("delegate", task="Tabulate a^16 mod 17.", track="tables")]),
            wait(),
            Reply(
                calls_from=lambda m: [
                    call(
                        "message_child",
                        delegation_id=_DELEGATION.findall(str(m))[0],
                        text="Please record the table step again.",
                    )
                ]
            ),
            Reply(
                calls_from=lambda m: [
                    call("wait_delegations", delegation_ids=_DELEGATION.findall(str(m))[:1])
                ]
            ),
            READ,
            Reply(FINAL),
        ],
        delegated=[
            Reply(calls=[blocked]),
            Reply(calls=[call("submit_result", **DONE)]),
            Reply("Done."),
            Reply(calls=[blocked]),
            Reply(calls=[call("submit_result", **DONE)]),
            Reply("Done again."),
        ],
    )
    runs = sorted(children(harness, root), key=lambda r: r.started_at)
    assert len(runs) == 2, runs
    refused = tool_results(runs[0])[0]
    assert str(cast(Json, refused.get("error") or {}).get("message")).startswith("left_undone:")
    taken = tool_results(runs[1])[0]
    assert "error" not in taken, taken


_DELEGATION = re.compile(r"dlg-[0-9a-f]{24}")


@pytest.mark.parametrize("row", [pytest.param(r, id=r.name) for r in GIVING_UP])
async def test_giving_up_is_checked(row: Row, harness: Harness, delegating: Harness) -> None:
    if row.name.startswith("a-delegated-runs-blocked"):
        await walk_delegated(delegating)
    elif row.name.startswith("a-delegated-run-names-its-report"):
        await walk_reported(delegating)
    elif row.name.startswith("a-delegated-runs-brief-settles"):
        await walk_settled_by_brief(delegating)
    elif row.name.startswith("a-delegated-runs-refusal-holds"):
        await walk_reopened(delegating)
    else:
        await walk_giving_up(row, harness)


# --- Evidence given by a workspace path ---------------------------------------------------

TABLE: Final = "results/table.csv"
FIRST: Final = b"a,rank\n1,28\n"
CHANGED: Final = b"a,rank\n1,28\n2,504\n"
TOO_LARGE: Final = b"x" * (2 << 20)
"""Larger than the in-process worker publishes (``loop_harness.worker``: 1 MiB)."""


def evidence_call(note: str) -> Reply:
    """The write-up recorded completed with the table as evidence by its path."""
    return Reply(
        calls_from=lambda m: [
            call(
                "plan_progress",
                operation_id="evidence",
                base=standing(m)["ref"],
                expected_status_revision=standing(m)["status_revision"],
                step_id="writeup",
                expected_step_cursor=cursor(standing(m), "writeup"),
                status="completed",
                note=note,
                evidence=[{"path": TABLE}],
            )
        ]
    )


def made() -> list[Reply]:
    """The run writes the table, then makes its plan and activates it."""
    return [
        Reply(calls=[call("write_file", path=TABLE, content=FIRST.decode())]),
        Reply(calls=[call("plan_create", operation_id="create", body=PLAN_BODY, reason="Plan.")]),
        Reply(
            calls_from=lambda m: [
                call(
                    "plan_activate",
                    operation_id="activate",
                    base=standing(m)["ref"],
                    expected_status_revision=standing(m)["status_revision"],
                    expected_progress_cursor=standing(m)["progress_cursor"],
                    reason="Go.",
                )
            ]
        ),
    ]


def behind(harness: Harness, content: bytes) -> Reply:
    """The table changed in the workspace by a writer the platform does not record, as
    a call's write may be when its recording is refused, while the model thinks."""

    async def write() -> None:
        async with WorkerClient(harness.worker.url, TOKEN) as client:
            await client.write_file(
                WriteFileRequest(
                    context=harness.context(),
                    path=TABLE,
                    content_b64=base64.b64encode(content).decode(),
                )
            )

    reply = evidence_call("The report cites the table.")
    reply.before = write
    return reply


async def walk_pin(row: Row, harness: Harness) -> None:
    match row.name:
        case "a-path-pins-the-revision-of-its-file-as-it-is":
            record = await harness.run(
                "root", [*made(), evidence_call("The report cites the table."), Reply(FINAL)]
            )
            pinned = tool_results(record)[-1]
            (resolved,) = pinned["evidence_resolved"]
            assert resolved["sha256"] == hashlib.sha256(FIRST).hexdigest(), resolved
            assert resolved["revision"] == 1, resolved
            assert "recorded_again" not in resolved, resolved
        case "a-path-whose-file-changed-is-recorded-again-and-pinned":
            record = await harness.run("root", [*made(), behind(harness, CHANGED), Reply(FINAL)])
            pinned = tool_results(record)[-1]
            assert "error" not in pinned, pinned
            (resolved,) = pinned["evidence_resolved"]
            # The file as the workspace holds it, never the stale revision 1.
            assert resolved["sha256"] == hashlib.sha256(CHANGED).hexdigest(), resolved
            assert resolved["revision"] == 2, resolved
            assert resolved.get("recorded_again") is True, resolved
        case "a-path-whose-file-cannot-be-recorded-again-is-refused-with-why":
            record = await harness.run("root", [*made(), behind(harness, TOO_LARGE), Reply(FINAL)])
            refused = tool_results(record)[-1]
            message = str(cast(Json, refused.get("error") or {}).get("message"))
            assert "is not its latest recorded revision (revision 1 has SHA-256" in message
            assert "recording it again was refused" in message, message
            assert "Nothing is pinned" in message, message
            # The recording's own reason says whether retrying helps; the refusal adds no
            # advice of its own to give the path again (K1's slots, the review of K4).
            assert "give the path again" not in message, message
            assert "artifact's kind, reference_id, revision and sha256" in message, message
        case "a-path-is-recorded-again-under-its-own-call-when-call-ids-repeat":
            # A provider may number its calls again: each pin is recorded under the
            # loop's own operation, never under the provider's call ID alone.
            first, second = behind(harness, CHANGED), behind(harness, TOO_LARGE[:64])
            for reply, write in ((first, first.before), (second, second.before)):

                async def renumbered(write: Any = write) -> None:
                    harness.gateway.numbered = 100
                    assert write is not None
                    await write()

                reply.before = renumbered
            second.calls_from = _second_step(second.calls_from)
            record = await harness.run("root", [*made(), first, second, Reply(FINAL)])
            pinned_a, pinned_b = (tool_results(record)[-2], tool_results(record)[-1])
            (a,) = pinned_a["evidence_resolved"]
            (b,) = cast(list[Json], pinned_b.get("evidence_resolved") or [{}])
            assert a["sha256"] == hashlib.sha256(CHANGED).hexdigest(), a
            assert b.get("sha256") == hashlib.sha256(TOO_LARGE[:64]).hexdigest(), pinned_b
            assert b.get("revision") == 3, b
        case "a-path-is-recorded-again-under-its-own-call-when-an-operation-is-given-again":
            # A call refused for one of its paths, then its operation given again: each
            # call's recording is its own, never the refused call's.
            first = behind(harness, CHANGED)
            write_table = first.before
            assert write_table is not None

            async def both() -> None:
                await write_table()
                async with WorkerClient(harness.worker.url, TOKEN) as client:
                    await client.write_file(
                        WriteFileRequest(
                            context=harness.context(),
                            path=BIG,
                            content_b64=base64.b64encode(TOO_LARGE).decode(),
                        )
                    )

            first.before = both
            first.calls_from = _with_paths(TABLE, BIG)
            second = behind(harness, TOO_LARGE[:64])
            record = await harness.run("root", [*made(), first, second, Reply(FINAL)])
            refused, pinned = tool_results(record)[-2], tool_results(record)[-1]
            assert "error" in refused, refused
            (resolved,) = cast(list[Json], pinned.get("evidence_resolved") or [{}])
            assert resolved.get("sha256") == hashlib.sha256(TOO_LARGE[:64]).hexdigest(), pinned
            assert resolved.get("revision") == 3, resolved
        case "a-call-the-plan-refuses-records-no-revision-of-its-paths":
            # Refused for its stale status revision: what it gave of the workspace is not
            # recorded, so the next call records the changed file itself.
            stale = behind(harness, CHANGED)
            stale.calls_from = _stale(stale.calls_from)
            record = await harness.run(
                "root", [*made(), stale, evidence_call("The report cites it."), Reply(FINAL)]
            )
            refused, pinned = tool_results(record)[-2], tool_results(record)[-1]
            message = str(cast(Json, refused.get("error") or {}).get("message"))
            assert message.startswith("plan status changed"), refused
            (resolved,) = pinned["evidence_resolved"]
            assert resolved["sha256"] == hashlib.sha256(CHANGED).hexdigest(), resolved
            assert resolved["revision"] == 2, resolved
            assert resolved.get("recorded_again") is True, resolved
        case "a-path-whose-latest-revision-keeps-only-its-hash-is-pinned-as-the-workspace-holds-it":
            # The file is too large to keep, so recording kept its hash and size only; the
            # workspace holds it as recorded, so that revision is pinned as it is, saying
            # its bytes were not kept, and nothing is recorded again (K1, RA-31).
            hashed_only = behind(harness, TOO_LARGE)
            write_big = hashed_only.before
            assert write_big is not None

            async def recorded_by_hash() -> None:
                await write_big()
                documents = harness.documents()
                try:
                    ArtifactInventory(documents).record_metadata(
                        ArtifactPublicationSource(
                            context=harness.context(),
                            run_id="root",
                            tool_call="call-write-big",
                            worker_endpoint_sha256="0" * 64,
                        ),
                        TABLE,
                        sha256=hashlib.sha256(TOO_LARGE).hexdigest(),
                        size=len(TOO_LARGE),
                        media_type="text/csv",
                        note="too_large",
                    )
                finally:
                    documents.close()

            hashed_only.before = recorded_by_hash
            record = await harness.run("root", [*made(), hashed_only, Reply(FINAL)])
            pinned = tool_results(record)[-1]
            (resolved,) = cast(list[Json], pinned.get("evidence_resolved") or [{}])
            assert resolved.get("sha256") == hashlib.sha256(TOO_LARGE).hexdigest(), pinned
            assert resolved.get("revision") == 2, resolved
            assert resolved.get("bytes_kept") is False, resolved
            assert "not kept" in str(resolved.get("note")), resolved
            assert "recorded_again" not in resolved, resolved
        case _:
            raise AssertionError(row.name)


BIG: Final = "results/big.bin"


def _with_paths(*paths: str) -> Any:
    """The write-up recorded completed with each of ``paths`` as evidence."""

    def calls(messages: Sequence[Message]) -> Sequence[tuple[str, Json]]:
        return [
            call(
                "plan_progress",
                operation_id="evidence",
                base=standing(messages)["ref"],
                expected_status_revision=standing(messages)["status_revision"],
                step_id="writeup",
                expected_step_cursor=cursor(standing(messages), "writeup"),
                status="completed",
                note="The report cites the files.",
                evidence=[{"path": path} for path in paths],
            )
        ]

    return calls


def _stale(made: Any) -> Any:
    """``made``'s calls with a status revision the plan is past."""

    def calls(messages: Sequence[Message]) -> Sequence[tuple[str, Json]]:
        return [
            (
                name,
                {
                    **arguments,
                    "expected_status_revision": arguments["expected_status_revision"] + 1,
                },
            )
            for name, arguments in made(messages)
        ]

    return calls


def _second_step(_: Any) -> Any:
    """The cells step recorded completed with the table as evidence by its path, as
    ``evidence_call`` records the write-up."""

    def calls(messages: Sequence[Message]) -> Sequence[tuple[str, Json]]:
        return [
            call(
                "plan_progress",
                operation_id="evidence-2",
                base=standing(messages)["ref"],
                expected_status_revision=standing(messages)["status_revision"],
                step_id=CELLS,
                expected_step_cursor=cursor(standing(messages), CELLS),
                status="completed",
                note="The cells cite the table.",
                evidence=[{"path": TABLE}],
            )
        ]

    return calls


@pytest.mark.parametrize("row", [pytest.param(r, id=r.name) for r in PINS])
async def test_a_path_is_pinned_as_its_file_is(row: Row, harness: Harness) -> None:
    await walk_pin(row, harness)
