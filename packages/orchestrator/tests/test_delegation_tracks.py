# SPDX-License-Identifier: MIT
"""A task on a track of the session's plan, and on an issue (plans-and-delegation spec,
PD-9, PD-12; ledger spec, LG-6, LG-7, LG-F8): its progress on its own track's steps,
under the plan version it started with, one task per track, and its outcome, what it
dismissed and the obstructions it claims, recorded on its issue as work."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, cast

from sandbox_science.orchestrator.context.history import body
from sandbox_science.orchestrator.delegation.records import DelegationRecords
from sandbox_science.orchestrator.documents import USER
from sandbox_science.orchestrator.ledger import Ledger
from sandbox_science.orchestrator.ledger.models import WorkRecord
from sandbox_science.orchestrator.projects import ProjectStore
from sandbox_science.orchestrator.session_plans import PlanBody, PlanRef, SessionPlans

from .loop_harness import PLAN, PROJECT, USER_PLANS, Harness, Reply, call, own
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker
from .test_delegation import children, delegation, released, results, started, submitted, wait
from .test_delegation import delegating as delegating
from .test_delegation_tasks import DONE

TRACKED: dict[str, Any] = {
    **PLAN,
    "tracks": ({"track_id": "tables", "title": "Tables"},),
    "phases": (
        {
            "phase_id": "analysis",
            "title": "Analysis",
            "steps": (
                {
                    "step_id": "table",
                    "title": "Tabulate",
                    "description": "Tabulate a^16 mod 17",
                    "evidence_standard": "The table as a file",
                    "track_id": "tables",
                },
                {
                    "step_id": "write",
                    "title": "Write up",
                    "description": "Write it up",
                    "evidence_standard": "A document",
                },
            ),
        },
    ),
}


def active_plan(harness: Harness) -> PlanRef:
    """The user's plan with a track, made active; its reference."""
    documents = harness.documents()
    try:
        plans = SessionPlans(documents)
        made = plans.publish(USER_PLANS, "p1", PlanBody.model_validate(TRACKED), "Plan.")
        current = plans.current(USER_PLANS)
        assert current is not None
        plans.set_status(
            USER_PLANS, "p2", made.ref, current.head.status_revision,
            current.head.progress_cursor, "active", "Go.",
        )  # fmt: skip
        return made.ref
    finally:
        documents.close()


READ: Reply = Reply(calls=[call("plan_read")])
"""The root reads the plan the user made before its effects (the plan tools' rule)."""


def on_track(**more: Any) -> tuple[str, dict[str, Any]]:
    return call("delegate", task="Tabulate a^16 mod 17.", track="tables", **more)


def answer(record: Any, n: int) -> dict[str, Any]:
    found = json.loads(results(record)[n])
    return json.loads(found["tool_result"]) if "tool_result" in found else found


async def test_a_task_records_progress_on_its_own_tracks_steps(delegating: Harness) -> None:
    ref = active_plan(delegating)
    root = await delegating.run(
        "root",
        # The child's progress is another's plan event: the root reads the plan again.
        [READ, Reply(calls=[on_track()]), wait(), READ, Reply("Done.")],
        delegated=[
            Reply(
                calls=[
                    call("track_read"),
                    call("track_progress", step_id="table", status="completed", note="Done."),
                    call("track_progress", step_id="write", status="completed", note="Done."),
                ]
            ),
            *submitted(DONE, "Done."),
        ],
    )
    began = answer(root, 1)
    assert began["track"] == "tables"
    first = delegating.gateway.children[0]
    assert "Your track: tables, of the session's plan." in str(first[1]["content"])
    offered = {t["function"]["name"] for t in delegating.gateway.tools["delegated"][0]}
    assert {"track_read", "track_progress"} <= offered
    assert not {"plan_read", "plan_progress"} & offered
    (child,) = children(delegating, root)
    read, progressed, refused, _ = (json.loads(r) for r in results(child))
    assert read["plan"] == ref.model_dump(mode="json")
    assert [(s["step_id"], s["status"]) for s in read["steps"]] == [("table", "pending")]
    assert (progressed["receipt"]["action"], progressed["receipt"]["ref"]) == (
        "progress",
        ref.model_dump(mode="json"),
    )
    assert refused["error"]["kind"] == "not_found"
    documents = delegating.documents()
    try:
        current = SessionPlans(documents).compact_current(USER_PLANS)
    finally:
        documents.close()
    assert current is not None
    latest = {s.step_id: s.latest for s in current.steps}
    table = latest["table"]
    assert table is not None
    assert (table.status, table.author.role, table.author.track_id) == (
        "completed",
        "delegated",
        "tables",
    )
    assert latest["write"] is None
    (delegation_id,) = started(root)
    assert delegation(delegating, delegation_id).brief["track"] == {
        "track_id": "tables",
        "plan": ref.model_dump(mode="json"),
    }


async def test_a_track_has_one_running_task(delegating: Harness) -> None:
    """PD-12: a second task on the track is refused while the first runs."""
    active_plan(delegating)
    free, release = released()

    async def held() -> None:
        await free.wait()

    root = await delegating.run(
        "root",
        [
            READ,
            Reply(calls=[on_track(), on_track()]),
            Reply(calls_from=wait().calls_from, before=release.before),
            Reply("Done."),
        ],
        delegated=[*submitted(DONE, "Done.", before=held)],
    )
    refused = answer(root, 2)["error"]
    assert refused["kind"] == "conflict"
    assert refused["message"].startswith("track_busy")
    assert len(started(root)) == 1


async def test_a_revision_while_the_task_runs_keeps_its_track(delegating: Harness) -> None:
    """PD-9: the user revises the plan while the task works, leaving its track's step; the
    task's progress is recorded at the new version, its grant is written back, and its
    next model call is told that its track was granted again."""
    from sandbox_science.orchestrator.delegation.records import DelegationRecords
    from sandbox_science.orchestrator.notices import TRACK
    from sandbox_science.orchestrator.projects import ProjectStore

    ref = active_plan(delegating)
    root = await delegating.run(
        "root",
        [READ, Reply(calls=[on_track()]), wait(), READ, Reply("Done.")],
        delegated=[
            Reply(
                calls=[call("track_progress", step_id="table", status="completed", note="x")],
                before=_revising(delegating, ref, TRACKED),
            ),
            *submitted(DONE, "Done."),
        ],
    )
    (child,) = children(delegating, root)
    progressed, _ = results(child)
    revised = {**ref.model_dump(mode="json"), "version": 2}
    assert json.loads(progressed)["receipt"]["ref"] == revised
    (delegation_id,) = started(root)
    assert delegation(delegating, delegation_id).refused is None
    store = ProjectStore(delegating.state)
    try:
        found = DelegationRecords(store.control).track_grant(PROJECT, "s", delegation_id)
    finally:
        store.close()
    assert found == (ref.plan_id, 2, "tables")
    (notice,) = [
        json.loads(text[len(TRACK.text) :])
        for m in delegating.gateway.children[1]
        if m["role"] == "user" and (text := body(str(m["content"]))).startswith(TRACK.text)
    ]
    assert (notice["track"], notice["granted_again_at_version"]) == ("tables", 2)
    assert notice["steps"] == ["table: Tabulate"]


async def test_a_revision_that_takes_the_tracks_steps_refuses_the_tasks_progress(
    delegating: Harness,
) -> None:
    """A revision that takes the track's only step off it: the task's progress is refused
    with why, the outcome reports the refusal, and the task is told its track takes no
    progress."""
    ref = active_plan(delegating)
    untracked = json.loads(json.dumps(TRACKED))
    del untracked["phases"][0]["steps"][0]["track_id"]
    root = await delegating.run(
        "root",
        [READ, Reply(calls=[on_track()]), wait(), READ, Reply("Done.")],
        delegated=[
            Reply(
                calls=[call("track_progress", step_id="table", status="completed", note="x")],
                before=_revising(delegating, ref, untracked),
            ),
            *submitted({**DONE, "status": "blocked", "obstacle": "The plan changed."}, "Done."),
        ],
    )
    (child,) = children(delegating, root)
    refused, _ = results(child)
    gone = "version 2 of the session's plan has none of your track's steps any more"
    assert json.loads(refused)["error"]["message"].startswith(f"plan_changed: {gone}")
    (delegation_id,) = started(root)
    outcome = delegation(delegating, delegation_id)
    assert outcome.refused is not None
    assert gone in outcome.refused
    assert "takes no progress any more" in json.dumps(delegating.gateway.children[1])


async def test_a_track_must_be_of_the_active_plan(delegating: Harness) -> None:
    root = await delegating.run("root", [Reply(calls=[on_track()]), Reply("No.")])
    assert answer(root, 0)["error"]["message"].startswith("a track is of the session's active")
    active_plan(delegating)
    other = call("delegate", task="Go.", track="nope")
    root = await delegating.run("again", [READ, Reply(calls=[other]), Reply("No.")])
    assert answer(root, 1)["error"]["kind"] == "not_found"


# --- Its outcome on its issue (LG-F8) -----------------------------------------------------


def an_issue(harness: Harness) -> str:
    """Issue I-1, open; its handle."""
    documents = harness.documents()
    try:
        made = Ledger(documents).change(
            PROJECT,
            {
                "operation_id": "issue",
                "reason": "Asked.",
                "changes": [
                    {"type": "issue", "title": "Fermat for 17", "statement": "Does it hold?"}
                ],
            },
            USER,
        )
        return made.entries[0].handle
    finally:
        documents.close()


def worked(harness: Harness, handle: str) -> list[WorkRecord]:
    documents = harness.documents()
    try:
        return list(reversed(Ledger(documents).work(PROJECT, handle).records))
    finally:
        documents.close()


async def test_a_blocked_tasks_dismissals_and_obstructions_are_work_on_its_issue(
    delegating: Harness,
) -> None:
    """LG-F8: the outcome is a record on the issue, ending limit; one dismissal for lack
    of time and one claimed obstruction are records part of it; the issue stays open."""
    issue = an_issue(delegating)
    blocked = {
        **DONE,
        "status": "blocked",
        "obstacle": "No time left for the general case.",
        "dismissals": [{"what": "The general case for every prime", "limit": "time"}],
        "obstructions": [
            {"claim": "No proof exists for p = 2 here", "evidence": "a^1 = 1 mod 2 is trivial."}
        ],
    }
    task = call("delegate", task="Settle the issue.", issue=issue)
    root = await delegating.run(
        "root",
        [Reply(calls=[task]), wait(), Reply("Done.")],
        delegated=[*submitted(blocked, "Done.")],
    )
    (delegation_id,) = started(root)
    first = delegating.gateway.children[0]
    assert f"Your issue: {issue}." in str(first[1]["content"])
    outcome, dismissal, obstruction = worked(delegating, issue)
    assert (outcome.ending, outcome.limit) == ("limit", "tools")
    assert outcome.tried == "A delegated task: Settle the issue."
    assert outcome.references[0]["delegation"] == delegation_id
    assert (dismissal.ending, dismissal.limit, dismissal.part_of) == (
        "limit",
        "time",
        outcome.record_id,
    )
    assert dismissal.tried == "The general case for every prime"
    assert (obstruction.ending, obstruction.part_of) == ("obstruction_claimed", outcome.record_id)
    assert obstruction.references == [
        {"delegation": delegation_id, "note": "a^1 = 1 mod 2 is trivial."}
    ]
    documents = delegating.documents()
    try:
        assert Ledger(documents).entry(PROJECT, issue).status == "open"
    finally:
        documents.close()


async def test_a_task_that_found_nothing_ran_out_of_ideas(delegating: Harness) -> None:
    issue = an_issue(delegating)
    task = call("delegate", task="Look for a counterexample.", issue=issue)
    await delegating.run(
        "root", [Reply(calls=[task]), wait(), Reply("Done.")], delegated=[*submitted(DONE, "Done.")]
    )
    (outcome,) = worked(delegating, issue)
    assert (outcome.ending, outcome.limit) == ("limit", "ideas")


async def test_a_task_that_made_entries_produced_them(delegating: Harness) -> None:
    issue = an_issue(delegating)
    made = {
        "type": "task",
        "title": "Recheck",
        "statement": "Recheck for p = 2.",
        "anchors": [{"entry": issue}],
    }
    task = call("delegate", task="Break it down.", issue=issue)
    await delegating.run(
        "root",
        [Reply(calls=[task]), wait(), Reply("Done.")],
        delegated=[
            Reply(calls=[call("ledger_change", reason="A subtask.", changes=[made])]),
            *submitted(DONE, "Done."),
        ],
    )
    (outcome,) = worked(delegating, issue)
    assert outcome.ending == "produced"
    assert outcome.produced == ["T-1"]


async def test_a_tasks_issue_is_an_issue(delegating: Harness) -> None:
    task = call("delegate", task="Go.", issue="C-1")
    root = await delegating.run("root", [Reply(calls=[task]), Reply("No.")])
    refused = answer(root, 0)["error"]
    assert (refused["kind"], refused["message"]) == (
        "invalid_request",
        "C-1 is a claim, not an issue",
    )


def _revising(harness: Harness, ref: PlanRef, value: dict[str, Any]) -> Any:
    """The user's revision of the plan to ``value``, while the model thinks."""

    async def revise() -> None:
        documents = harness.documents()
        try:
            SessionPlans(documents).revise(
                USER_PLANS, "p3", ref, PlanBody.model_validate_json(json.dumps(value)), "Edited."
            )
        finally:
            documents.close()

    return revise


def _reopening(harness: Harness, revise: Any) -> list[Reply]:
    """The root's replies: a task on the track, which returns; the user revises the plan
    while the root reads it; the root reopens the returned task and waits for it again."""
    first = Reply(
        calls_from=lambda messages: [
            call("message_child", delegation_id=_first(messages), text="Record the table.")
        ]
    )
    return [
        READ,
        Reply(calls=[on_track()]),
        wait(),
        Reply(calls=[call("plan_read")], before=revise),
        first,
        wait(),
        READ,
        Reply("Done."),
    ]


def _first(messages: list[dict[str, Any]]) -> str:
    import re

    return next(
        found
        for message in messages
        if message["role"] == "tool"
        for found in re.findall(r"dlg-[0-9a-f]{24}", str(message["content"]))
    )


def _reopened_run(harness: Harness, root: Any) -> Any:
    runs = children(harness, root)
    assert len(runs) == 2
    return max(runs, key=lambda r: r.started_at)


async def test_a_reopened_task_keeps_its_track_after_a_revision(delegating: Harness) -> None:
    """R8: the plan is revised between the task's return and its reopening; the reopened
    run is granted its track again at the current version, so its progress is kept."""
    ref = active_plan(delegating)
    root = await delegating.run(
        "root",
        _reopening(delegating, _revising(delegating, ref, TRACKED)),
        delegated=[
            *submitted(DONE, "Done."),
            Reply(
                calls=[
                    call("track_read"),
                    call("track_progress", step_id="table", status="completed", note="Done."),
                ]
            ),
            *submitted(DONE, "Done."),
        ],
    )
    reopened = _reopened_run(delegating, root)
    read, progressed, *_ = (json.loads(r) for r in results(reopened))
    revised = {**ref.model_dump(mode="json"), "version": 2}
    assert read["plan"] == revised
    assert progressed["receipt"]["ref"] == revised
    seen = json.dumps(own(reopened))
    assert "your track tables is granted again at version 2" in seen


async def test_a_reopened_task_is_told_its_track_is_gone(delegating: Harness) -> None:
    """A revision that takes the track's step off it: the reopened run is told so, and
    its progress is refused with the same reason."""
    ref = active_plan(delegating)
    untracked = json.loads(json.dumps(TRACKED))
    del untracked["phases"][0]["steps"][0]["track_id"]
    root = await delegating.run(
        "root",
        _reopening(delegating, _revising(delegating, ref, untracked)),
        delegated=[
            *submitted(DONE, "Done."),
            Reply(calls=[call("track_progress", step_id="table", status="completed", note="x")]),
            *submitted(DONE, "Done."),
        ],
    )
    reopened = _reopened_run(delegating, root)
    refused = json.loads(results(reopened)[0])["error"]["message"]
    gone = "version 2 of the session's plan has none of your track's steps any more"
    assert refused.startswith(f"plan_changed: {gone}")
    seen = json.dumps(own(reopened))
    assert f"Your track tables takes no progress any more: {gone}." in seen


async def test_a_reopened_tasks_new_grant_is_written_back_and_names_its_steps(
    delegating: Harness,
) -> None:
    """The review of R8's fix: a revision that moves a step onto the track; the reopened
    run is told the track's steps as they now are, the moved one marked new, and the
    grant is written back, so a later run of the task, resumed or reopened, keeps it."""
    from sandbox_science.orchestrator.delegation.records import DelegationRecords
    from sandbox_science.orchestrator.projects import ProjectStore

    ref = active_plan(delegating)
    moved = json.loads(json.dumps(TRACKED))
    moved["phases"][0]["steps"][1]["track_id"] = "tables"
    root = await delegating.run(
        "root",
        _reopening(delegating, _revising(delegating, ref, moved)),
        delegated=[
            *submitted(DONE, "Done."),
            Reply(calls=[call("track_read")]),
            *submitted(DONE, "Done."),
        ],
    )
    reopened = _reopened_run(delegating, root)
    seen = json.dumps(own(reopened))
    assert "Its steps now: table: Tabulate; write: Write up (new to your track)." in seen
    (read,) = (json.loads(r) for r in results(reopened)[:1])
    assert [s["step_id"] for s in read["steps"]] == ["table", "write"]
    (delegation_id,) = started(root)
    store = ProjectStore(delegating.state)
    try:
        found = DelegationRecords(store.control).track_grant(PROJECT, "s", delegation_id)
    finally:
        store.close()
    assert found == (ref.plan_id, 2, "tables")


async def test_a_resumed_task_is_told_of_a_grant_its_predecessor_was_not_shown(
    delegating: Harness,
) -> None:
    """A task's plan is revised while it runs, its track granted again at the new version
    and written back; its run is interrupted before its fence's notice reaches its model.
    The Resume's continuation starts from the request its blueprint kept, the grant its
    brief gave: it is counted as shown that grant only, so it is told of the new one at
    its first model call (the re-check of K4)."""
    from types import SimpleNamespace

    from sandbox_science.contracts import ExecutionContext
    from sandbox_science.orchestrator.delegation.fence import ChildFence
    from sandbox_science.orchestrator.delegation.records import Delegation
    from sandbox_science.orchestrator.harness import _running_grant

    ref = active_plan(delegating)
    delegation_id = "dlg-" + "4" * 24
    documents = delegating.documents()
    store = ProjectStore(delegating.state)
    try:
        plans = SessionPlans(documents)
        records = DelegationRecords(store.control)
        records.start(
            PROJECT,
            "s",
            Delegation(
                delegation_id=delegation_id,
                parent="20261128T100000000000Z-root",
                run="20261128T100001000000Z-task",
                kind="task",
                brief={
                    "task": "Tabulate a^16 mod 17.",
                    "track": {"plan": ref.model_dump(mode="json"), "track_id": "tables"},
                },
                started_at=datetime(2026, 11, 28, 10, tzinfo=UTC),
            ),
        )
        body = json.loads(json.dumps(TRACKED))
        body["phases"][0]["steps"][0]["description"] = "Tabulate a^16 mod 17 in hexadecimal"
        revised = plans.revise(
            USER_PLANS, "revise", ref, PlanBody.model_validate_json(json.dumps(body)), "Hex."
        )
        records.grant_track(
            PROJECT, "s", delegation_id, (revised.ref.plan_id, revised.ref.version), "tables"
        )
        snapshot = store.session_snapshot(PROJECT, "s")
        context = ExecutionContext(
            project_id=PROJECT, session_id="s", environment_id=snapshot.context.environment_id
        )
        admitted = SimpleNamespace(
            request=SimpleNamespace(track=(ref, "tables"), delegation=delegation_id),
            context=context,
        )
        stores = SimpleNamespace(projects=store, documents=documents)
        grant = _running_grant(cast(Any, stores), cast(Any, admitted))
        assert grant is not None
        fence = ChildFence(
            plans, store, context, run_id="20261128T110000000000Z-resumed", grant=grant
        )
        told = fence._track_notice()
        assert told is not None, "the resumed task was not told of its track's new grant"
        assert told.get("granted_again_at_version") == revised.ref.version, told
        lines = cast(list[str], told.get("steps"))
        assert any(line.startswith("table:") and "changed since" in line for line in lines), told
    finally:
        store.close()
        documents.close()


async def test_a_revision_that_changes_a_refused_track_step_asks_about_it_again(
    delegating: Harness,
) -> None:
    """The task's blocked step is refused once for what it gave up; the user revises the
    step's text, keeping its ID; the task, shown the change, records the step the same way
    and is refused once more, for the step as it now is, and its next record is taken as
    given (the second re-check of K4)."""
    ref = active_plan(delegating)
    changed = json.loads(json.dumps(TRACKED))
    changed["phases"][0]["steps"][0]["description"] = "Tabulate a^16 mod 17 for a = 1..16"
    blocked = call(
        "track_progress",
        step_id="table",
        status="blocked",
        note="The table was not made.",
        tried=[
            {
                "method": "tabulating a = 1..16 in the kernel",
                "limit": "the kernel's memory",
                "set_by": "agent",
            }
        ],
    )
    root = await delegating.run(
        "root",
        [READ, Reply(calls=[on_track()]), wait(), READ, Reply("Done.")],
        delegated=[
            Reply(calls=[blocked]),
            Reply(calls=[call("track_read")], before=_revising(delegating, ref, changed)),
            Reply(calls=[blocked]),
            Reply(calls=[blocked]),
            *submitted(DONE, "Done."),
        ],
    )
    (child,) = children(delegating, root)
    first, again, last = answer(child, 0), answer(child, 2), answer(child, 3)
    assert first["error"]["message"].startswith("left_undone:"), first
    assert again.get("error", {}).get("message", "").startswith("left_undone:"), again
    assert "error" not in last, last
