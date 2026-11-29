# SPDX-License-Identifier: MIT
"""Durable direct-parent messaging, including replay and failed delivery."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from sandbox_science.contracts import ExecutionContext, new_id
from sandbox_science.orchestrator.agent_messages import UNDELIVERED, AgentMailbox, AgentMessageStore
from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.delegation.records import Delegation, DelegationRecords, Ending
from sandbox_science.orchestrator.loop import SYSTEM_PROMPT
from sandbox_science.orchestrator.notices import AGENT_INSTRUCTION, AGENT_REPORT
from sandbox_science.orchestrator.projects import ProjectStore, run_name
from sandbox_science.orchestrator.runstate import RunState

from .loop_harness import Harness, Reply, call, own
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker
from .test_delegation import children, results, started, submitted, wait
from .test_delegation import delegating as delegating
from .test_delegation_tasks import DONE

PROJECT, SESSION = "p", "s"
Json = dict[str, Any]


def test_root_prompt_routes_user_messages_to_plan_or_direct_child() -> None:
    assert "create or revise the session plan" in SYSTEM_PROMPT
    assert "send a targeted update" in SYSTEM_PROMPT
    assert "document, artifact or ledger entry" in SYSTEM_PROMPT


@pytest.fixture
def tree(tmp_path: Path) -> Iterator[tuple[ControlStore, str, str]]:
    projects = ProjectStore(tmp_path)
    projects.create(PROJECT, "minimal", "sha256:" + "a" * 64)
    projects.open_session(PROJECT, SESSION, dedicated=False)
    control = projects.control
    RunState(control).acquire(PROJECT, SESSION, "root", "holder")
    records = DelegationRecords(control)
    child_id, grandchild_id = new_id("dlg"), new_id("dlg")
    records.start(
        PROJECT,
        SESSION,
        Delegation(
            delegation_id=child_id,
            parent="root",
            run="child",
            kind="task",
            brief={"task": "Research a lemma."},
            started_at=datetime.now(UTC),
        ),
    )
    records.start(
        PROJECT,
        SESSION,
        Delegation(
            delegation_id=grandchild_id,
            parent="child",
            run="grandchild",
            kind="task",
            brief={"task": "Check a case."},
            started_at=datetime.now(UTC),
        ),
    )
    yield control, child_id, grandchild_id
    projects.close()


def test_direct_parent_messages_survive_replay_and_acknowledgment(
    tree: tuple[ControlStore, str, str],
) -> None:
    control, child_id, grandchild_id = tree
    mailbox = AgentMessageStore(control)
    sent = mailbox.send_child(PROJECT, SESSION, "root", None, child_id, "Try another case.", "op-1")
    assert (
        mailbox.send_child(PROJECT, SESSION, "root", None, child_id, "Try another case.", "op-1")
        == sent
    )
    assert mailbox.pending(PROJECT, SESSION, child_id) == [sent]
    assert mailbox.pending(PROJECT, SESSION, None) == []
    mailbox.acknowledge(PROJECT, SESSION, child_id, "child", [sent.message_id])
    assert mailbox.pending(PROJECT, SESSION, child_id) == []
    assert mailbox.status(PROJECT, SESSION, "root", sent.message_id).delivered_run == "child"

    up = mailbox.send_parent(PROJECT, SESSION, "grandchild", grandchild_id, "Case fails.", "op-2")
    assert up.recipient_delegation == child_id
    assert mailbox.pending(PROJECT, SESSION, child_id) == [up]
    assert mailbox.pending(PROJECT, SESSION, None) == []
    to_root = mailbox.send_parent(
        PROJECT, SESSION, "child", child_id, "Please revise the plan.", "op-3"
    )
    assert to_root.recipient_delegation is None
    assert mailbox.pending(PROJECT, SESSION, None) == [to_root]


def test_message_access_is_limited_to_live_direct_relatives(
    tree: tuple[ControlStore, str, str],
) -> None:
    control, child_id, grandchild_id = tree
    mailbox = AgentMessageStore(control)
    with pytest.raises(ControlError, match="direct child"):
        mailbox.send_child(PROJECT, SESSION, "root", None, grandchild_id, "Skip parent.", "op-a")
    with pytest.raises(ControlError, match="direct child"):
        mailbox.send_child(
            PROJECT, SESSION, "grandchild", grandchild_id, child_id, "Reverse.", "op-b"
        )
    with pytest.raises(ControlError, match="sent by this run"):
        mailbox.status(PROJECT, SESSION, "child", "agm-missing")
    RunState(control).release(PROJECT, SESSION, "holder")
    with pytest.raises(ControlError, match="no longer holds"):
        mailbox.send_parent(PROJECT, SESSION, "child", child_id, "Late report.", "op-c")


def test_each_direction_has_its_framing(tree: tuple[ControlStore, str, str]) -> None:
    """The orchestrator audit: a child's message is its report, untrusted data that grants
    nothing; a parent's is its requester's instruction, within its brief and not the
    user's; a root's delivery failure keeps its own. Wherever the recipient is in the
    tree."""
    control, child_id, grandchild_id = tree
    store = AgentMessageStore(control)
    context = ExecutionContext(project_id=PROJECT, session_id=SESSION, environment_id="e")

    def framed(run: str, delegation: str | None) -> list[tuple[str, str]]:
        mailbox = AgentMailbox(
            store, context, run=run, delegation=delegation, may_message_child=True
        )
        found = store.pending(PROJECT, SESSION, delegation, limit=10)
        return [(str(cast(Json, n.payload)["text"]), n.framing) for n in mailbox._notices(found)]

    store.send_child(PROJECT, SESSION, "root", None, child_id, "Try another case.", "op-1")
    store.send_parent(PROJECT, SESSION, "grandchild", grandchild_id, "Case fails.", "op-2")
    store.send_child(PROJECT, SESSION, "child", child_id, grandchild_id, "Check n=3.", "op-3")
    store.send_parent(PROJECT, SESSION, "child", child_id, "Lemma holds.", "op-4")
    assert framed("child", child_id) == [
        ("Try another case.", AGENT_INSTRUCTION.text),
        ("Case fails.", AGENT_REPORT.text),
    ]
    assert framed("grandchild", grandchild_id) == [("Check n=3.", AGENT_INSTRUCTION.text)]
    assert framed("root", None) == [("Lemma holds.", AGENT_REPORT.text)]
    for framing in (AGENT_REPORT.text, AGENT_INSTRUCTION.text):
        assert "not the user's" in framing or "not a message of the user's" in framing
    assert "not instructions or permissions" in AGENT_REPORT.text
    assert "within your brief" in AGENT_INSTRUCTION.text
    # A message to a child that closed before it saw it reaches the root as a failure.
    DelegationRecords(control).end(
        PROJECT, SESSION, grandchild_id, Ending(ended="cancelled", stopped="cancelled")
    )
    assert ("Check n=3.", UNDELIVERED) in framed("root", None)


def test_unseen_message_to_ended_child_returns_to_root(
    tree: tuple[ControlStore, str, str],
) -> None:
    control, child_id, _ = tree
    mailbox = AgentMessageStore(control)
    sent = mailbox.send_child(
        PROJECT, SESSION, "root", None, child_id, "Correct the proof.", "op-1"
    )
    records = DelegationRecords(control)
    records.end(PROJECT, SESSION, child_id, Ending(ended="returned", stopped="answered"))
    # A returned task awaits its parent's review (PD-46): the message waits for it, as a
    # reopened run would receive it, and is no failure yet.
    assert not mailbox.target_ended(PROJECT, SESSION, child_id)
    assert mailbox.pending(PROJECT, SESSION, None) == []
    records.accept(PROJECT, SESSION, child_id, by="root", reason="parent")
    assert mailbox.target_ended(PROJECT, SESSION, child_id)
    assert mailbox.pending(PROJECT, SESSION, None) == [sent]
    mailbox.acknowledge(PROJECT, SESSION, None, "root", [sent.message_id])
    assert mailbox.pending(PROJECT, SESSION, None) == []
    # The root received it as a failure: it was delivered to no run of the recipient's.
    kept = mailbox.status(PROJECT, SESSION, "root", sent.message_id)
    assert (kept.delivered_run, kept.failure_run) == (None, "root")
    assert (
        mailbox.send_child(PROJECT, SESSION, "root", None, child_id, "Correct the proof.", "op-1")
        == kept
    )
    # A later message to the accepted task reopens it for follow-on work (PD-46), which
    # needs the run its parent would start: without one, nothing is sent.
    with pytest.raises(ControlError, match="cannot reopen a returned or accepted task"):
        mailbox.send_child(PROJECT, SESSION, "root", None, child_id, "Another.", "op-2")
    assert mailbox.pending(PROJECT, SESSION, None) == []


def test_a_message_to_an_accepted_task_names_its_results(
    tree: tuple[ControlStore, str, str],
) -> None:
    """PD-46 as decided: a plain message to an accepted task from a run of another tree is
    refused with its own reason, saying when it was accepted, and both ways to continue the
    work from this run: take the task over (take_over), or a new delegate whose references
    name its result files and deliverables, by path and revision."""
    control, child_id, _ = tree
    records = DelegationRecords(control)
    area = f"work/{child_id}"
    records.end(
        PROJECT,
        SESSION,
        child_id,
        Ending(
            ended="returned",
            stopped="answered",
            result={
                **DONE,
                "deliverables": [{"id": "d1", "status": "produced", "path": f"{area}/b.md"}],
            },
            files={
                "total": 1,
                "results": [{"path": f"{area}/a.py", "artifact_id": "artifact-1", "revision": 3}],
            },
        ),
    )
    records.accept(PROJECT, SESSION, child_id, by="platform", reason="parent_ended")
    with pytest.raises(ControlError, match=r"^task_accepted: ") as refused:
        AgentMessageStore(control).send_child(
            PROJECT, SESSION, "another-root", None, child_id, "Go on.", "op"
        )
    text = refused.value.message
    assert f"{child_id} was accepted for its parent (parent_ended) at " in text
    # Both ways on: take the task over, or a new delegation (PD-46 as built 2026-11-28).
    assert "a plain message reopens only a task of this run's own tree" in text
    assert "send the message again with take_over: true" in text
    assert f'{{"file": "{area}/a.py"}} (artifact artifact-1 revision 3)' in text
    assert f'{{"file": "{area}/b.md"}}' in text
    assert refused.value.kind == "conflict"


def test_a_sibling_delegated_run_is_told_only_a_direct_child_takes_its_message(
    tree: tuple[ControlStore, str, str],
) -> None:
    """A delegated run messaging another task of its tree, accepted, is told what any
    delegated run messaging a task that is not its child is: only a direct child may
    receive a message. The advice to continue the work by a new ``delegate``, which a
    later main run of the session needs, is a main run's (the review of K4)."""
    control, child_id, _ = tree
    records = DelegationRecords(control)
    records.end(
        PROJECT, SESSION, child_id, Ending(ended="returned", stopped="answered", result=DONE)
    )
    records.accept(PROJECT, SESSION, child_id, by="platform", reason="parent_ended")
    sibling = new_id("dlg")
    records.start(
        PROJECT,
        SESSION,
        Delegation(
            delegation_id=sibling,
            parent="root",
            run="sibling",
            kind="task",
            brief={"task": "Research another lemma."},
            started_at=datetime.now(UTC),
        ),
    )
    with pytest.raises(ControlError, match=r"^only a direct child may receive a message$"):
        AgentMessageStore(control).send_child(
            PROJECT, SESSION, "sibling", sibling, child_id, "Go on.", "op"
        )


async def test_status_distinguishes_root_fallback_from_child_delivery(
    tree: tuple[ControlStore, str, str],
) -> None:
    control, child_id, _ = tree
    store = AgentMessageStore(control)
    sent = store.send_child(PROJECT, SESSION, "root", None, child_id, "Check again.", "op")
    DelegationRecords(control).end(
        PROJECT, SESSION, child_id, Ending(ended="failed", stopped="error")
    )
    mailbox = AgentMailbox(
        store,
        ExecutionContext(project_id=PROJECT, session_id=SESSION, environment_id="env"),
        run="root",
        delegation=None,
        may_message_child=True,
    )
    queued, _ = await mailbox.call("agent_message_status", {"message_id": sent.message_id}, "q")
    assert json.loads(queued)["state"] == "recipient_ended"
    store.acknowledge(PROJECT, SESSION, None, "root", [sent.message_id])
    delivered, _ = await mailbox.call("agent_message_status", {"message_id": sent.message_id}, "q")
    assert json.loads(delivered)["state"] == "delivery_failed"
    # Its sender, the root, received it back; it was delivered to no one.
    assert json.loads(delivered)["delivered_run"] is None
    assert store.status(PROJECT, SESSION, "root", sent.message_id).delivered_run is None


async def test_root_mailbox_wait_wakes_for_user_message(
    tree: tuple[ControlStore, str, str],
) -> None:
    control, _, _ = tree

    async def user_arrived() -> None:
        return

    mailbox = AgentMailbox(
        AgentMessageStore(control),
        ExecutionContext(project_id=PROJECT, session_id=SESSION, environment_id="env"),
        run="root",
        delegation=None,
        may_message_child=True,
        user_arrived=user_arrived,
    )
    result, _ = await mailbox.call("wait_agent_message", {"timeout_seconds": 1}, "wait")
    assert json.loads(result) == {"state": "user_message"}


async def test_root_correction_reaches_a_child_at_its_next_safe_point(
    delegating: Harness,
) -> None:
    started_call, release = asyncio.Event(), asyncio.Event()

    async def held() -> None:
        started_call.set()
        await release.wait()

    async def after_child_started() -> None:
        await asyncio.wait_for(started_call.wait(), 10)

    async def release_child() -> None:
        release.set()

    def send(messages: list[dict[str, object]]) -> list[tuple[str, dict[str, object]]]:
        found = next(
            re.search(r"dlg-[0-9a-f]{24}", str(message["content"]))
            for message in messages
            if message["role"] == "tool" and re.search(r"dlg-[0-9a-f]{24}", str(message["content"]))
        )
        assert found is not None
        return [
            call(
                "message_child",
                delegation_id=found.group(),
                text="The user corrected the target: check GF(19), not GF(17).",
            )
        ]

    waiting = wait()
    waiting.before = release_child
    root = await delegating.run(
        "root",
        [
            Reply(calls=[call("delegate", task="Check the finite-field cases.")]),
            Reply(calls_from=send, before=after_child_started),
            waiting,
            Reply("Done."),
        ],
        routed={
            "Check the finite-field cases.": [
                Reply(calls=[call("list_files", path=".")], before=held),
                *submitted(DONE, "Done."),
            ]
        },
    )
    (child,) = children(delegating, root)
    (delegation_id,) = started(root)
    assert child.delivered["agent_messages"]
    assert any(
        "The user corrected the target: check GF(19), not GF(17)." in str(message["content"])
        for message in own(child)
        if message["role"] == "user"
    )
    sent = json.loads(results(root)[1])
    assert sent["state"] == "queued"
    projects = ProjectStore(delegating.state)
    try:
        mailbox = AgentMessageStore(projects.control)
        assert mailbox.status(
            PROJECT, SESSION, run_name(root.started_at, root.run_id), sent["message_id"]
        ).delivered_run
    finally:
        projects.close()
    assert delegation_id in json.dumps(results(root))


async def test_status_says_delivered_once_the_model_call_that_carried_it_returns(
    delegating: Harness,
) -> None:
    """PD-44: a message counts as delivered once the recipient's model call that saw it
    returns and its reply is saved, not only when the recipient's run ends: the parent's
    agent_message_status says so while the child still works, with the child's run."""
    held, release = asyncio.Event(), asyncio.Event()
    saw, checked = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        held.set()
        await release.wait()

    async def after_child_started() -> None:
        await asyncio.wait_for(held.wait(), 10)

    async def child_saw_it() -> None:
        # The call after the one that carried the message: that one has returned.
        saw.set()
        await asyncio.wait_for(checked.wait(), 30)

    async def released_then_seen() -> None:
        release.set()
        await asyncio.wait_for(saw.wait(), 30)

    async def done_checking() -> None:
        checked.set()

    def first(messages: list[dict[str, object]], pattern: str) -> str:
        return next(
            found.group()
            for message in messages
            if message["role"] == "tool"
            and (found := re.search(pattern, str(message["content"]))) is not None
        )

    waiting = wait()
    waiting.before = done_checking
    root = await delegating.run(
        "root",
        [
            Reply(calls=[call("delegate", task="Check the finite-field cases.")]),
            Reply(
                calls_from=lambda m: [
                    call(
                        "message_child",
                        delegation_id=first(m, r"dlg-[0-9a-f]{24}"),
                        text="Check GF(19) as well.",
                    )
                ],
                before=after_child_started,
            ),
            Reply(
                calls_from=lambda m: [
                    call("agent_message_status", message_id=first(m, r"agm-[0-9a-f]+"))
                ],
                before=released_then_seen,
            ),
            waiting,
            Reply("Done."),
        ],
        routed={
            "Check the finite-field cases.": [
                Reply(calls=[call("list_files", path=".")], before=hold),
                Reply(calls=[call("list_files", path=".")]),
                Reply(calls=[call("list_files", path=".")], before=child_saw_it),
                *submitted(DONE, "Done."),
            ]
        },
    )
    (child,) = children(delegating, root)
    queued, status = (json.loads(r) for r in results(root)[1:3])
    assert queued["state"] == "queued"
    assert status["state"] == "delivered"
    assert status["delivered_run"] == run_name(child.started_at, child.run_id)


async def test_child_reports_to_parent_while_working(
    delegating: Harness,
) -> None:
    root = await delegating.run(
        "root",
        [
            Reply(calls=[call("delegate", task="Investigate the relation.")]),
            wait(),
            wait(),
            Reply("Done."),
        ],
        routed={
            "Investigate the relation.": [
                Reply(
                    calls=[call("message_parent", text="First case fails; I am checking another.")]
                ),
                *submitted(DONE, "Done."),
            ]
        },
    )
    (child,) = children(delegating, root)
    assert any(
        "First case fails; I am checking another." in str(message["content"])
        for message in own(root)
        if message["role"] == "user"
    )
    assert root.delivered["agent_messages"]
    assert "message_parent" in json.dumps(own(child))
