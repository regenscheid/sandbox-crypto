# SPDX-License-Identifier: MIT
"""Explicit Resume drives linked leaf-first attempts through the real harness."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from sandbox_science.contracts import KernelObservation, new_id
from sandbox_science.orchestrator.agent_messages import AgentMessageStore
from sandbox_science.orchestrator.continuity.blueprints import Blueprint, Blueprints
from sandbox_science.orchestrator.continuity.holds import UNRESUMABLE
from sandbox_science.orchestrator.continuity.models import ModelIntents
from sandbox_science.orchestrator.continuity.plans import Plans
from sandbox_science.orchestrator.continuity.records import WorkRecords
from sandbox_science.orchestrator.continuity.recovery import Recovery
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.delegation.records import Delegation, DelegationRecords, Ending
from sandbox_science.orchestrator.harness import Harness, Role, RunRequest, Settings
from sandbox_science.orchestrator.model import ModelTurn
from sandbox_science.orchestrator.runstate import RunState
from sandbox_science.orchestrator.worker_client import WorkerClient
from sandbox_science.testing import eventually

from .scripted import ScriptedModel, SubmittingModel, submitting
from .test_run_harness import Sink, Worker, main, stores
from .test_tool_journal import RUN
from .test_work_ownership import CHILD, CONTINUATION, GRANDCHILD, record

STOPPED = "20261016T030003000000Z-stopped"
COMPLETED = "20261016T030004000000Z-completed"


class RecoveryWorker(Worker):
    def __init__(self):
        self.claims = []
        self.closed = []
        self.ready = False

    async def capabilities(self, environment_id):
        self.ready = True
        return await super().capabilities(environment_id)

    async def claim_environment(self, request):
        assert self.ready, "cannot retain a suspended environment"
        self.claims.append(request)
        return await super().claim_environment(request)

    async def observe_kernels(self, context):
        return KernelObservation(
            environment_id=context.environment_id,
            session_id=context.session_id,
            observed_at=datetime.now(UTC),
            kernels=(),
        )

    async def close_session(self, context, *, run=None):
        self.closed.append(run)


def prepare_tree(tmp_path: Path, *, alias: str | None = "scripted"):
    state, documents = stores(tmp_path)
    session = state.projects.open_session("p", "s", dedicated=False)
    from sandbox_science.contracts import ExecutionContext

    context = ExecutionContext(
        project_id="p",
        session_id="s",
        environment_id=session.environment_id,
        policy_revision=state.projects.get("p").policy,
    )
    works = WorkRecords(state.projects.control)
    blueprints = Blueprints(state.projects.control)
    delegations = DelegationRecords(state.projects.control)
    for run, parent in ((RUN, None), (CHILD, RUN), (GRANDCHILD, CHILD)):
        owner = works.admit("p", "s", run, parent=parent)
        delegation = None if parent is None else new_id("dlg")
        request = RunRequest(
            "p",
            "s",
            "Continue research",
            parent=parent,
            delegation=delegation,
            tokens=100000 if parent else None,
            alias=alias,
            memory_version=0,
            root=RUN if parent else None,
            may_delegate=run == CHILD,
        )
        from pydantic import TypeAdapter

        blueprints.save(
            owner,
            Blueprint(
                context=context,
                request=TypeAdapter(RunRequest).dump_python(
                    request, mode="json", exclude={"history", "stop_by"}
                ),
            ),
        )
        if parent:
            assert delegation is not None
            delegations.start(
                "p",
                "s",
                Delegation(
                    delegation_id=delegation,
                    parent=parent,
                    run=run,
                    kind="task",
                    brief={"task": "Continue research"},
                    started_at=datetime.now(UTC),
                ),
            )
            delegations.end("p", "s", delegation, Ending("interrupted", "interrupted"))
    works.admit("p", "s", STOPPED, parent=RUN)
    works.stop("p", "s", STOPPED)
    works.admit("p", "s", COMPLETED, parent=RUN)
    works.finish(record(COMPLETED))
    works.interrupt("p", "s", RUN)
    return state, documents, works


async def drive(recovery, sink, stop):
    running = asyncio.create_task(recovery.run(sink, stop))
    try:
        await eventually(lambda: recovery.started or running.done())
        while not running.done():
            ready = await recovery.next()
            if ready:
                await asyncio.gather(*(recovery.branch(work) for work in ready))
            else:
                await asyncio.sleep(0)
        return await running
    finally:
        if not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)


async def drive_concurrent(recovery, sink, stop):
    """Model the confined runtime's independent branch polling."""
    holder = asyncio.create_task(recovery.run(sink, stop))
    branches: set[asyncio.Task[bool]] = set()
    try:
        await eventually(lambda: recovery.started or holder.done())
        while not holder.done():
            branches = {branch for branch in branches if not branch.done()}
            for work in await recovery.next():
                if work not in recovery.active:
                    branches.add(asyncio.create_task(recovery.branch(work)))
            await asyncio.sleep(0)
        await asyncio.gather(*branches)
        return await holder
    finally:
        if not holder.done():
            holder.cancel()
            await asyncio.gather(holder, return_exceptions=True)
        for branch in branches:
            branch.cancel()
        await asyncio.gather(*branches, return_exceptions=True)


async def test_one_resume_recovers_three_levels_and_preserves_stopped_branch(tmp_path: Path):
    state, documents, works = prepare_tree(tmp_path)
    worker = RecoveryWorker()
    models = SubmittingModel({"status": "complete", "summary": "Recovered"})
    harness = Harness(
        cast(WorkerClient, worker),
        main("Recovered root"),
        delegated=Role(models, "scripted"),
        stores=state,
        settings=Settings(min_isolation_tier=None),
    )
    request = works.request("p", "s")
    assert request is not None
    assert request
    recovery = Recovery(harness, "p", "s", request)
    try:
        sink = Sink()
        failed = await drive(recovery, sink, asyncio.Event())
        states = [(w.work, w.state, w.reason) for w in works.page("p", "s", RUN)]
        assert not failed, (states, sink.errors)
        assert all(
            w.state == ("stopped" if w.work == STOPPED else "completed")
            for w in works.page("p", "s", RUN)
        ), states
        assert all(len(works.attempts("p", "s", run)) == 2 for run in (RUN, CHILD, GRANDCHILD))
        assert works.attempts("p", "s", STOPPED) == [STOPPED]
        assert works.attempts("p", "s", COMPLETED) == [COMPLETED]
        assert worker.claims
        assert worker.claims[0].context.authority.work == RUN
        assert works.request("p", "s") is None
    finally:
        documents.close()
        state.projects.close()


async def test_four_child_resume_keeps_parent_live_and_consumes_every_handback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic import TypeAdapter

    from sandbox_science.contracts import ExecutionContext

    state, documents = stores(tmp_path)
    session = state.projects.open_session("p", "s", dedicated=False)
    context = ExecutionContext(
        project_id="p",
        session_id="s",
        environment_id=session.environment_id,
        policy_revision=state.projects.get("p").policy,
    )
    works = WorkRecords(state.projects.control)
    blueprints = Blueprints(state.projects.control)
    records = DelegationRecords(state.projects.control)
    owner = works.admit("p", "s", RUN)
    blueprints.save(
        owner,
        Blueprint(
            context=context,
            request=TypeAdapter(RunRequest).dump_python(
                RunRequest("p", "s", "Coordinate four checks", alias="scripted"),
                mode="json",
                exclude={"history", "stop_by"},
            ),
        ),
    )
    children = tuple(f"20261019T04000{index}000000Z-child-{index}" for index in range(4))
    for index, child in enumerate(children):
        child_owner = works.admit("p", "s", child, parent=RUN)
        delegation = new_id("dlg")
        blueprints.save(
            child_owner,
            Blueprint(
                context=context,
                request=TypeAdapter(RunRequest).dump_python(
                    RunRequest(
                        "p",
                        "s",
                        f"Check branch {index}",
                        parent=RUN,
                        delegation=delegation,
                        tokens=100000,
                        alias="scripted",
                        root=RUN,
                    ),
                    mode="json",
                    exclude={"history", "stop_by"},
                ),
            ),
        )
        records.start(
            "p",
            "s",
            Delegation(
                delegation_id=delegation,
                parent=RUN,
                run=child,
                kind="task",
                brief={"task": f"Check branch {index}"},
                started_at=datetime.now(UTC),
            ),
        )
        records.end("p", "s", delegation, Ending("interrupted", "interrupted"))
    records.configure("p", depth=1)
    works.interrupt("p", "s", RUN)
    root_started = asyncio.Event()

    class RootModel(ScriptedModel):
        async def complete(self, messages, tools):
            root_started.set()
            return await super().complete(messages, tools)

    class ChildModel(ScriptedModel):
        def __init__(self):
            super().__init__([])
            self.started = 0

        async def complete(self, messages, tools):
            self.requests.append(list(messages))
            await root_started.wait()
            turn = submitting(messages, {"status": "complete", "summary": f"child {self.started}"})
            self.started += bool(turn.tool_calls)  # each child's run, counted at its submission
            return turn

    root_model = RootModel([ModelTurn("Too early"), ModelTurn("Integrated all handbacks")])
    child_model = ChildModel()
    harness = Harness(
        cast(WorkerClient, RecoveryWorker()),
        Role(root_model, "scripted"),
        delegated=Role(child_model, "scripted"),
        stores=state,
        settings=Settings(min_isolation_tier=None),
    )
    request = works.request("p", "s")
    assert request is not None
    recovery = Recovery(harness, "p", "s", request)
    from sandbox_science.orchestrator.continuity.child_settlement import ChildSettlement

    settling = asyncio.Event()
    release = asyncio.Event()
    original_settle = ChildSettlement.settle

    async def held_settle(self, project, session, run):
        settling.set()
        await release.wait()
        return await original_settle(self, project, session, run)

    monkeypatch.setattr(ChildSettlement, "settle", held_settle)
    running: asyncio.Task[bool] | None = None
    try:
        sink = Sink()
        running = asyncio.create_task(drive_concurrent(recovery, sink, asyncio.Event()))
        await settling.wait()
        assert any(works.get("p", "s", child).state == "completed" for child in children)
        assert len(root_model.requests) == 1
        assert not running.done()
        release.set()
        assert not await running, sink.errors
        assert child_model.started == 4
        assert len(root_model.requests) == 2
        final_input = json.dumps(root_model.requests[-1])
        for index in range(4):
            assert f"Check branch {index}" in final_input
        root = state.projects.run("p", "s", works.get("p", "s", RUN).current)
        assert root.final_text == "Integrated all handbacks"
        assert all(works.get("p", "s", child).state == "completed" for child in children)
        assert all(
            delegation.ended == "returned"
            for delegation in records.listed("p", "s")[0]
            if delegation.run in {works.get("p", "s", child).current for child in children}
        )
    finally:
        if running is not None and not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        documents.close()
        state.projects.close()


async def test_nested_resume_keeps_a_leaf_runnable_with_four_branch_cap(tmp_path: Path) -> None:
    from pydantic import TypeAdapter

    state, documents, works = prepare_tree(tmp_path)
    context = Blueprints(state.projects.control).get("p", "s", RUN).context
    records = DelegationRecords(state.projects.control)
    blueprints = Blueprints(state.projects.control)
    with state.projects.control.write() as tx:
        tx.sql.execute(
            "UPDATE research_work SET state='running',reason=NULL "
            "WHERE project='p' AND session='s' AND work=?",
            (RUN,),
        )
    added: list[str] = []
    for index in (2, 3):
        child = f"20261019T04100{index}000000Z-child-{index}"
        grandchild = f"20261019T04110{index}000000Z-grandchild-{index}"
        for work, parent, may_delegate in (
            (child, RUN, True),
            (grandchild, child, False),
        ):
            owner = works.admit("p", "s", work, parent=parent)
            delegation = new_id("dlg")
            blueprints.save(
                owner,
                Blueprint(
                    context=context,
                    request=TypeAdapter(RunRequest).dump_python(
                        RunRequest(
                            "p",
                            "s",
                            f"Continue {work}",
                            parent=parent,
                            delegation=delegation,
                            tokens=100000,
                            alias="scripted",
                            root=RUN,
                            may_delegate=may_delegate,
                        ),
                        mode="json",
                        exclude={"history", "stop_by"},
                    ),
                ),
            )
            records.start(
                "p",
                "s",
                Delegation(
                    delegation_id=delegation,
                    parent=parent,
                    run=work,
                    kind="task",
                    brief={"task": f"Continue {work}"},
                    started_at=datetime.now(UTC),
                ),
            )
            records.end("p", "s", delegation, Ending("interrupted", "interrupted"))
            added.append(work)
    records.configure("p", depth=2)
    works.interrupt("p", "s", RUN)
    model = SubmittingModel({"status": "complete", "summary": "Recovered"})
    harness = Harness(
        cast(WorkerClient, RecoveryWorker()),
        main("Integrated", "Integrated", "Integrated", "Integrated"),
        delegated=Role(model, "scripted"),
        stores=state,
        settings=Settings(min_isolation_tier=None),
    )
    request = works.request("p", "s")
    assert request is not None
    try:
        sink = Sink()
        assert not await drive_concurrent(
            Recovery(harness, "p", "s", request), sink, asyncio.Event()
        ), sink.errors
        for work in (RUN, CHILD, GRANDCHILD, *added):
            assert works.get("p", "s", work).state == "completed"
    finally:
        documents.close()
        state.projects.close()


async def test_child_message_wakes_recovered_parent_closing_wait(tmp_path: Path) -> None:
    from .scripted import ToolCall

    state, documents, works = prepare_tree(tmp_path)
    works.stop("p", "s", GRANDCHILD)
    records = DelegationRecords(state.projects.control)
    records.configure("p", depth=1)
    works.interrupt("p", "s", RUN)

    class RootModel:
        def __init__(self):
            self.requests = []
            self.sent = False

        async def complete(self, messages, tools):
            self.requests.append(list(messages))
            visible = json.dumps(messages)
            if "Need direction before finishing" in visible and not self.sent:
                child_run = works.get("p", "s", CHILD).current
                with state.projects.control.read() as tx:
                    (delegation,) = tx.sql.execute(
                        "SELECT delegation_id FROM delegations WHERE project_id='p' "
                        "AND session_id='s' AND run=? AND ended IS NULL",
                        (child_run,),
                    ).fetchone()
                self.sent = True
                return ModelTurn(
                    None,
                    (
                        ToolCall(
                            "reply-child",
                            "message_child",
                            json.dumps(
                                {
                                    "delegation_id": delegation,
                                    "text": "Use the durable checkpoint and finish.",
                                }
                            ),
                        ),
                    ),
                    model="scripted",
                )
            if "Child completed after correction" in visible:
                return ModelTurn("Integrated child result", model="scripted")
            return ModelTurn("Waiting for child", model="scripted")

    child_model = ScriptedModel.from_json(
        [
            {
                "tool_calls": [
                    {
                        "name": "message_parent",
                        "arguments": {"text": "Need direction before finishing"},
                    }
                ]
            },
            {"tool_calls": [{"name": "wait_agent_message", "arguments": {"timeout_seconds": 30}}]},
            {
                "tool_calls": [
                    {
                        "name": "submit_result",
                        "arguments": {
                            "status": "complete",
                            "summary": "Child completed after correction",
                        },
                    }
                ]
            },
            {"text": "Done."},
        ]
    )
    root_model = RootModel()
    harness = Harness(
        cast(WorkerClient, RecoveryWorker()),
        Role(root_model, "scripted"),
        delegated=Role(child_model, "scripted"),
        stores=state,
        settings=Settings(min_isolation_tier=None),
    )
    request = works.request("p", "s")
    assert request is not None
    try:
        sink = Sink()
        assert not await drive_concurrent(
            Recovery(harness, "p", "s", request), sink, asyncio.Event()
        ), sink.errors
        assert root_model.sent
        assert any(
            "Need direction before finishing" in json.dumps(turn) for turn in root_model.requests
        )
        assert "Use the durable checkpoint and finish" in json.dumps(child_model.requests)
        root = state.projects.run("p", "s", works.get("p", "s", RUN).current)
        assert root.final_text == "Integrated child result"
    finally:
        documents.close()
        state.projects.close()


async def test_child_resource_request_wakes_recovered_parent_closing_wait(
    tmp_path: Path,
) -> None:
    from sandbox_science.orchestrator.continuity.resources import ResourceRequests

    from .scripted import ToolCall

    state, documents, works = prepare_tree(tmp_path)
    works.stop("p", "s", GRANDCHILD)
    DelegationRecords(state.projects.control).configure("p", depth=1)
    works.interrupt("p", "s", RUN)
    requests = ResourceRequests(state.projects.control)

    class RootModel:
        def __init__(self):
            self.requests = []
            self.decided = False

        async def complete(self, messages, tools):
            self.requests.append(list(messages))
            root = works.get("p", "s", RUN)
            owner = works.owner("p", "s", root.current)
            assert owner is not None
            pending = requests.pending(owner, children_only=True)
            if pending and not self.decided:
                self.decided = True
                return ModelTurn(
                    None,
                    (
                        ToolCall(
                            "decide-resource",
                            "resource_decide",
                            json.dumps(
                                {
                                    "request_id": pending[0].request_id,
                                    "action": "continue",
                                    "reason": "The saved checkpoint shows useful progress.",
                                }
                            ),
                        ),
                    ),
                    model="scripted",
                )
            if "Child completed after resource decision" in json.dumps(messages):
                return ModelTurn("Integrated resource-limited child", model="scripted")
            return ModelTurn("Waiting for child resources", model="scripted")

    class ChildModel:
        def __init__(self):
            self.requests = []
            self.warning = None

        async def complete(self, messages, tools):
            self.requests.append(list(messages))
            child = works.get("p", "s", CHILD)
            owner = works.owner("p", "s", child.current)
            assert owner is not None
            if self.warning is None:
                self.warning = requests.observe(
                    owner,
                    "turns",
                    used=4,
                    total=5,
                    revision=0,
                )
                assert self.warning is not None
            while not requests.decisions(owner):
                await asyncio.sleep(0.01)
            return submitting(
                messages,
                {"status": "complete", "summary": "Child completed after resource decision"},
            )

    root_model = RootModel()
    child_model = ChildModel()
    harness = Harness(
        cast(WorkerClient, RecoveryWorker()),
        Role(root_model, "scripted"),
        delegated=Role(child_model, "scripted"),
        stores=state,
        settings=Settings(min_isolation_tier=None),
    )
    request = works.request("p", "s")
    assert request is not None
    try:
        sink = Sink()
        assert not await asyncio.wait_for(
            drive_concurrent(Recovery(harness, "p", "s", request), sink, asyncio.Event()),
            10,
        ), sink.errors
        assert root_model.decided
        assert child_model.warning is not None
        assert any(
            child_model.warning.request_id in json.dumps(turn) for turn in root_model.requests
        )
        assert requests.page("p", "s").requests[0].decision is not None
        root = state.projects.run("p", "s", works.get("p", "s", RUN).current)
        assert root.final_text == "Integrated resource-limited child"
    finally:
        documents.close()
        state.projects.close()


def test_leaf_first_resume_reserves_parent_mailbox_before_parent_runs(tmp_path: Path) -> None:
    state, documents, works = prepare_tree(tmp_path)
    harness = Harness(
        cast(WorkerClient, RecoveryWorker()),
        main("Recovered root"),
        stores=state,
        settings=Settings(min_isolation_tier=None),
    )
    request = works.request("p", "s")
    assert request is not None
    recovery = Recovery(harness, "p", "s", request)
    try:
        RunState(state.projects.control).acquire("p", "s", recovery.run_name, "fixture")
        _, epoch = works.claim("p", "s", request, lease_run=recovery.run_name)
        with recovery.plans.authority(epoch, recovery.run_name):
            recovery.plans.prepare(RUN, run=recovery.run_name, started=recovery.started_at)
            grandchild = works.get("p", "s", GRANDCHILD)
            grandchild_delegation = recovery._delegation_for(grandchild)
            assert grandchild_delegation is not None
            assert recovery._delegation_for(grandchild) == grandchild_delegation
            parent_run = recovery.plans.get(CHILD).run
            with state.projects.control.read() as tx:
                (parent_delegation,) = tx.sql.execute(
                    "SELECT delegation_id FROM delegations WHERE project_id='p' "
                    "AND session_id='s' AND run=?",
                    (parent_run,),
                ).fetchone()
            mailbox = AgentMessageStore(state.projects.control)
            message = mailbox.send_parent(
                "p",
                "s",
                recovery.plans.get(GRANDCHILD).run,
                grandchild_delegation,
                "Found a blocker",
                "resume-message",
            )
            assert message.recipient_delegation == parent_delegation
            assert [item.message_id for item in mailbox.pending("p", "s", parent_delegation)] == [
                message.message_id
            ]
    finally:
        documents.close()
        state.projects.close()


def test_resume_prioritizes_parent_after_reserving_bidirectional_mailboxes(
    tmp_path: Path,
) -> None:
    state, documents, works = prepare_tree(tmp_path)
    harness = Harness(
        cast(WorkerClient, RecoveryWorker()),
        main("Recovered root"),
        stores=state,
        settings=Settings(min_isolation_tier=None),
    )
    request = works.request("p", "s")
    assert request is not None
    recovery = Recovery(harness, "p", "s", request)
    lease = recovery.run_name
    try:
        RunState(state.projects.control).acquire("p", "s", lease, "fixture")
        _, epoch = works.claim("p", "s", request, lease_run=lease)
        with recovery.plans.authority(epoch, lease):
            recovery.plans.prepare(RUN, run=lease, started=recovery.started_at)
            recovery._reserve_delegations(RUN)
            assert recovery.plans.ready() == (RUN, CHILD, GRANDCHILD)
            with state.projects.control.read() as tx:
                reserved = tx.sql.execute(
                    "SELECT d.run,d.parent FROM delegations d "
                    "JOIN research_continuations p ON p.project=d.project_id "
                    "AND p.session=d.session_id AND p.run=d.run "
                    "WHERE p.request=? AND d.ended IS NULL ORDER BY d.run",
                    (request,),
                ).fetchall()
            assert reserved == sorted(
                [
                    (recovery.plans.get(CHILD).run, lease),
                    (recovery.plans.get(GRANDCHILD).run, recovery.plans.get(CHILD).run),
                ]
            )
    finally:
        documents.close()
        state.projects.close()


async def test_failed_environment_preparation_prevents_claim_and_model_dispatch(tmp_path: Path):
    from sandbox_science.contracts import ErrorKind
    from sandbox_science.orchestrator.worker_client import WorkerAPIError

    class MissingWorker(RecoveryWorker):
        async def capabilities(self, environment_id):
            raise WorkerAPIError(ErrorKind.NOT_FOUND, "original environment missing")

    state, documents, works = prepare_tree(tmp_path)
    worker = MissingWorker()
    model = ScriptedModel([ModelTurn("Must not run")])
    harness = Harness(
        cast(WorkerClient, worker),
        Role(model, "scripted"),
        stores=state,
        settings=Settings(min_isolation_tier=None),
    )
    request = works.request("p", "s")
    assert request is not None
    try:
        with pytest.raises(WorkerAPIError, match="original environment missing"):
            await drive(Recovery(harness, "p", "s", request), Sink(), asyncio.Event())
        assert not worker.claims
        assert not model.requests
        assert works.attempts("p", "s", RUN) == [RUN]
        with state.projects.control.read() as tx:
            status, reason = tx.sql.execute(
                "SELECT status, reason FROM research_resumes WHERE request=?", (request,)
            ).fetchone()
        assert status == "blocked"
        # The cause is kept for the user, after the interruption.
        assert reason == "interrupted: original environment missing"
    finally:
        documents.close()
        state.projects.close()


def test_late_cleanup_and_guard_cannot_mutate_new_resume(tmp_path: Path):
    state, documents, works = prepare_tree(tmp_path)
    try:
        first = works.request("p", "s")
        assert first is not None
        RunState(state.projects.control).acquire("p", "s", CONTINUATION, "fixture")
        _, epoch = works.claim("p", "s", first, lease_run=CONTINUATION)
        plans = Plans(state.projects.control, "p", "s", first)
        works.admit("p", "s", CONTINUATION, work=RUN, predecessor=RUN, epoch=epoch)
        works.admit("p", "s", "20261018T030000000000Z-next")
        before = works.get("p", "s", RUN)
        works.interrupt_run("p", "s", CONTINUATION)
        assert works.get("p", "s", RUN) == before
        with pytest.raises(ControlError, match="lost"), plans.authority(epoch, CONTINUATION):
            works.block("p", "s", RUN, "stale")
        assert works.get("p", "s", RUN) == before
    finally:
        documents.close()
        state.projects.close()


async def test_unknown_paid_child_without_old_pins_resumes_with_new_pins(tmp_path: Path):
    state, documents, works = prepare_tree(tmp_path)
    owner = works.owner("p", "s", GRANDCHILD)
    assert owner is not None
    # Simulate a paid dispatch whose provider response disappeared.
    with state.projects.control.write() as tx:
        tx.sql.execute("UPDATE research_work SET state='running' WHERE work=?", (GRANDCHILD,))
    identity = ModelIntents(state.projects.control).begin(owner, kind="delegated", alias="scripted")
    works.interrupt("p", "s", RUN)
    worker = RecoveryWorker()
    harness = Harness(
        cast(WorkerClient, worker),
        main("Root waits"),
        delegated=Role(SubmittingModel({"status": "complete", "summary": "Wait"}), "scripted"),
        stores=state,
        settings=Settings(min_isolation_tier=None),
    )
    request = works.request("p", "s")
    assert request is not None
    try:
        assert not await drive(Recovery(harness, "p", "s", request), Sink(), asyncio.Event())
        assert works.get("p", "s", GRANDCHILD).state == "completed"
        assert len(works.attempts("p", "s", GRANDCHILD)) == 2
        assert ModelIntents(state.projects.control).pending("p", "s", GRANDCHILD) == (identity,)
        with state.projects.control.read() as tx:
            assert (
                tx.sql.execute(
                    "SELECT status FROM research_resumes WHERE request=?", (request,)
                ).fetchone()[0]
                == "finished"
            )
    finally:
        documents.close()
        state.projects.close()


async def test_legacy_missing_alias_blocks_before_new_model_dispatch(tmp_path: Path):
    """A Resume refused for good, as one of work whose saved attempt names no model alias,
    marks the work so (``UNRESUMABLE``): what its runs were offered is no longer that
    Resume's to send, but the user's to send again, which stops the research (RS-12)."""
    state, documents, works = prepare_tree(tmp_path, alias=None)
    model = ScriptedModel([ModelTurn("Must not be called")])
    harness = Harness(
        cast(WorkerClient, RecoveryWorker()),
        Role(model, "changed-default"),
        delegated=Role(model, "changed-default"),
        stores=state,
        settings=Settings(min_isolation_tier=None),
    )
    chat = RunState(state.projects.control)
    chat.post("p", "s", "m-1", "The original question.", author="user")
    chat.acquire("p", "s", RUN, "original-holder")
    chat.offer("p", "s", ["m-1"], RUN)
    chat.release("p", "s", "original-holder")
    chat.hold("p", "s", ["m-1"], "interrupted")
    assert [m.release for m in chat.messages("p", "s")] == ["tree_resume"]
    request = works.request("p", "s")
    assert request is not None
    assert request
    try:
        assert await drive(Recovery(harness, "p", "s", request), Sink(), asyncio.Event())
        assert not model.requests
        reason = works.get("p", "s", RUN).reason or ""
        assert reason.startswith(f"{UNRESUMABLE}: ")
        assert "original model alias" in reason
        chat.reconcile_inputs("p", "s")
        assert [(m.state, m.release) for m in chat.messages("p", "s")] == [
            ("held", "stops_research")
        ]
    finally:
        documents.close()
        state.projects.close()


@pytest.mark.parametrize("kind", ["busy", "not_found"])
async def test_only_a_lost_blueprint_marks_a_refusal_for_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """L3 of the third round's review: a Resume that cannot read its tree's blueprint is
    rejected, but marks the tree refused for good (``UNRESUMABLE``) only when the blueprint
    is not there: a store that was busy or away leaves the next Resume to read it again."""
    state, documents, works = prepare_tree(tmp_path)
    model = ScriptedModel([ModelTurn("Must not run")])
    harness = Harness(
        cast(WorkerClient, RecoveryWorker()),
        Role(model, "scripted"),
        stores=state,
        settings=Settings(min_isolation_tier=None),
    )

    def unreadable(self: Blueprints, project: str, session: str, work: str) -> Blueprint:
        raise ControlError(kind, "the blueprint could not be read")

    monkeypatch.setattr(Blueprints, "get", unreadable)
    request = works.request("p", "s")
    assert request is not None
    try:
        assert await drive(Recovery(harness, "p", "s", request), Sink(), asyncio.Event())
        assert not model.requests
        reason = works.get("p", "s", RUN).reason or ""
        assert reason.startswith(f"{UNRESUMABLE}: ") == (kind == "not_found")
        with state.projects.control.read() as tx:
            (status,) = tx.sql.execute(
                "SELECT status FROM research_resumes WHERE request=?", (request,)
            ).fetchone()
        assert status == "blocked"
    finally:
        documents.close()
        state.projects.close()


async def test_resume_can_be_interrupted_again_before_parent_admission(tmp_path: Path):
    from sandbox_science.orchestrator.context.history.operations import ToolJournal
    from sandbox_science.orchestrator.questions import Answer, Questions

    from .scripted import ToolCall

    state, documents, works = prepare_tree(tmp_path)
    context = Blueprints(state.projects.control).get("p", "s", RUN).context
    ToolJournal(state.projects.control).start(
        context, RUN, "pending-question", ToolCall("original-question", "ask_user", "{}")
    )
    questions = Questions(state.projects.control)
    question = questions.ask(context, RUN, "original-question", "pending-question", "Which path?")
    model = ScriptedModel([ModelTurn("Recovered root")])
    harness = Harness(
        cast(WorkerClient, RecoveryWorker()),
        Role(model, "scripted"),
        delegated=Role(
            SubmittingModel({"status": "complete", "summary": "Recovered child evidence"}),
            "scripted",
        ),
        stores=state,
        settings=Settings(min_isolation_tier=None),
    )
    # This fixture injects a historical tool/question below the original loop.
    # Supply that original loop's known scripted prompt pins as well; real started
    # work without this evidence must not qualify as never-started recovery.
    from sandbox_science.orchestrator.loop import run_task
    from sandbox_science.orchestrator.run_inputs import RunInputs, StartingInputs

    async def original_pins(run):
        if (
            run.context.prompt_provenance is not None
            and run.context.prompt_provenance.role == "main"
        ):
            inputs = RunInputs(state.projects.control)
            try:
                inputs.get("p", "s", RUN)
            except ControlError:
                inputs.save(
                    StartingInputs(
                        run=RUN,
                        context=context,
                        request=Blueprints(state.projects.control).get("p", "s", RUN).request,
                        configuration={},
                        pins=run.context.prompt_provenance,
                    )
                )

    async def fixture_loop(model, toolbox, task, **options):
        return await run_task(model, toolbox, task, on_started=original_pins, **options)

    harness.loop_runner = fixture_loop
    request = works.request("p", "s")
    assert request is not None
    assert request
    first = Recovery(harness, "p", "s", request)
    running = asyncio.create_task(drive(first, Sink(), asyncio.Event()))
    try:
        await eventually(lambda: RUN in first.active)
        await eventually(
            lambda: (
                works.get("p", "s", CHILD).state == "completed"
                and works.get("p", "s", GRANDCHILD).state == "completed"
            )
        )
        assert works.attempts("p", "s", RUN) == [RUN]
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        questions.answer("p", "s", question.question_id, Answer(kind="free", text="Continue"))
        second = works.request("p", "s")
        assert second
        assert second != request
        assert not await drive(Recovery(harness, "p", "s", second), Sink(), asyncio.Event())
        assert len(works.attempts("p", "s", CHILD)) == 2
        assert len(works.attempts("p", "s", GRANDCHILD)) == 2
        assert works.get("p", "s", RUN).state == "completed"
        assert "Recovered child evidence" in json.dumps(model.requests)
        recovered = questions.by_operation("p", "s", "pending-question")
        assert recovered is not None
        assert recovered.question_id == question.question_id
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        documents.close()
        state.projects.close()


FORMERLY_BLOCKING = (
    "unknown_usage",
    "lost_kernel",
    "partial_kernel_restore",
    "unfinished_children",
    "persistence_error",
)


@pytest.mark.parametrize("condition", FORMERLY_BLOCKING)
async def test_automatic_resume_recovers_the_tree_past_a_condition_it_can_handle(
    tmp_path: Path, condition: str
):
    """D100: none of these blocks Resume; the whole tree resumes without a person."""
    from sandbox_science.contracts import KernelInfo
    from sandbox_science.orchestrator.continuity.auto_recovery import AutoRecovery, mark_transient
    from sandbox_science.orchestrator.continuity.kernels import KernelJournal

    state, documents, works = prepare_tree(tmp_path)
    control = state.projects.control
    root_owner = works.owner("p", "s", RUN)
    assert root_owner is not None
    identity = None
    if condition == "unknown_usage":
        owner = works.owner("p", "s", GRANDCHILD)
        assert owner is not None
        with control.write() as tx:
            tx.sql.execute("UPDATE research_work SET state='running' WHERE work=?", (GRANDCHILD,))
        identity = ModelIntents(control).begin(owner, kind="delegated", alias="scripted")
        works.interrupt("p", "s", RUN)
    elif condition in ("lost_kernel", "partial_kernel_restore"):
        with control.write() as tx:
            tx.sql.execute("UPDATE research_work SET state='running' WHERE work=?", (RUN,))
        journal = KernelJournal(control, root_owner, None)
        await journal.record(
            KernelObservation(
                environment_id="env",
                session_id="s",
                observed_at=datetime.now(UTC),
                kernels=(KernelInfo(kernel_id="lost", language="python", generation=1),),
            )
        )
        if condition == "partial_kernel_restore":
            journal._begin_restore(
                "e" * 64,
                [{"code": "x = 1", "language": "python", "kernel_id": "lost",
                  "generation": 1, "run": None}],
            )  # fmt: skip
        works.interrupt("p", "s", RUN)
    elif condition == "unfinished_children":
        with control.write() as tx:
            tx.sql.execute(
                "UPDATE research_work SET reason='unfinished_children' WHERE work=?", (RUN,)
            )
        works.block("p", "s", CHILD, "transient:gateway_timeout: ModelError: HTTP 524")
    else:
        with control.write() as tx:
            tx.sql.execute(
                "UPDATE research_work SET reason='persistence_error' WHERE work=?", (GRANDCHILD,)
            )
    if condition in ("unknown_usage", "lost_kernel", "partial_kernel_restore"):
        # The interruption came from a lost bridge, which the service records.
        mark_transient(control, "p", "s", RUN, "bridge_loss")
    request = AutoRecovery(control).queue("p", "s", RUN)
    assert request is not None
    assert works.resume_source("p", "s", request) == "automatic"
    worker = RecoveryWorker()
    harness = Harness(
        cast(WorkerClient, worker),
        main("Recovered root"),
        delegated=Role(SubmittingModel({"status": "complete", "summary": "Done"}), "scripted"),
        stores=state,
        settings=Settings(min_isolation_tier=None),
    )
    try:
        sink = Sink()
        failed = await drive(Recovery(harness, "p", "s", request), sink, asyncio.Event())
        found = {w.work: (w.state, w.reason) for w in works.page("p", "s", RUN)}
        assert not failed, (found, sink.errors)
        assert found[STOPPED] == ("stopped", "user_stop")  # explicit Stop stays stopped
        assert all(state == "completed" for work, (state, _) in found.items() if work != STOPPED)
        with control.read() as tx:
            status = tx.sql.execute(
                "SELECT status FROM research_resumes WHERE request=?", (request,)
            ).fetchone()[0]
            kinds = {
                kind: json.loads(detail)
                for kind, detail in tx.sql.execute(
                    "SELECT kind,detail FROM research_observations WHERE work=?", (RUN,)
                )
            }
        assert status == "finished"
        if condition == "unknown_usage":
            # Recorded as unknown and visible; never zero, never a block.
            assert ModelIntents(control).pending("p", "s", GRANDCHILD) == (identity,)
        if condition == "lost_kernel":
            assert kinds["kernel_loss_accepted"] == {
                "lost": [{"language": "python", "kernel_id": "lost", "generation": 1}],
                "accepted_by": "automatic",
            }
        if condition == "partial_kernel_restore":
            acknowledged = kinds["resolution:kernel_recompute"]
            assert acknowledged["automatic"] is True
            assert acknowledged["operator"] == "automatic"
            assert kinds["kernel_restore"] == {"state": "abandoned", "operator_recompute": True}
    finally:
        documents.close()
        state.projects.close()


async def test_an_automatic_resume_under_changed_pins_waits_for_the_users_resume(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """D100: after a platform update changed the prompts or tools, an automatic Resume
    does not fail a branch whose pins changed. It stops before any model call
    (``pins_changed``), its delegation ends interrupted, the Resume record names the
    reason, automatic recovery leaves it alone, and the user's Resume continues it."""
    from sandbox_science.orchestrator.continuity.auto_recovery import AutoRecovery, mark_transient
    from sandbox_science.orchestrator.loop import run_task
    from sandbox_science.orchestrator.run_inputs import PINS_CHANGED, RecordInputs, RunInputs

    from .test_tool_journal import toolbox

    state, documents, works = prepare_tree(tmp_path)
    control = state.projects.control
    blueprint = Blueprints(control).get("p", "s", CHILD)

    async def never(_):
        pytest.fail("unexpected tool dispatch")

    # The child's first attempt ran with the platform's earlier prompt.
    await run_task(
        ScriptedModel([ModelTurn("Earlier")]),
        toolbox(never),
        "Continue research",
        run_id="earlier",
        system="The earlier platform's prompt",
        role="delegated",
        hooks=(RecordInputs(RunInputs(control), blueprint.context, CHILD, blueprint.request, {}),),
    )
    mark_transient(control, "p", "s", RUN, "bridge_loss")  # the runtime was replaced
    request = AutoRecovery(control).queue("p", "s", RUN)
    assert request is not None
    assert works.resume_source("p", "s", request) == "automatic"
    child_model = SubmittingModel({"status": "complete", "summary": "Done"})
    harness = Harness(
        cast(WorkerClient, RecoveryWorker()),
        main("Recovered root"),
        delegated=Role(child_model, "scripted"),
        stores=state,
        settings=Settings(min_isolation_tier=None),
    )
    sink = Sink()
    try:
        assert await drive(Recovery(harness, "p", "s", request), sink, asyncio.Event())
        child = works.get("p", "s", CHILD)
        assert (child.state, child.reason) == ("paused", PINS_CHANGED)
        attempt = child.current
        assert attempt != CHILD
        saved = state.projects.run("p", "s", attempt)
        assert (saved.stopped, saved.failure) == (PINS_CHANGED, None)
        assert not any(m["role"] == "assistant" for m in saved.messages)  # no model call
        with pytest.raises(ControlError, match="no saved starting inputs"):
            RunInputs(control).get("p", "s", attempt)
        delegation = DelegationRecords(control).listed("p", "s")[0]
        continued = next(d for d in delegation if d.run == attempt)
        assert (continued.ended, continued.stopped) == ("interrupted", PINS_CHANGED)
        assert not continued.errors
        assert not [r for r in caplog.records if "failed during" in r.getMessage()]
        with control.read() as tx:
            status, reason = tx.sql.execute(
                "SELECT status,reason FROM research_resumes WHERE request=?", (request,)
            ).fetchone()
        assert status != "finished"
        assert PINS_CHANGED in reason
        assert AutoRecovery(control).queue("p", "s", RUN) is None  # it waits for the user
        # The user's Resume continues it with the new prompt, and says so.
        users = works.request("p", "s")
        assert users is not None
        assert works.resume_source("p", "s", users) == "operator"
        assert not await drive(Recovery(harness, "p", "s", users), sink, asyncio.Event())
        assert works.get("p", "s", CHILD).state == "completed"
        assert works.get("p", "s", RUN).state == "completed"
        assert any("the user's Resume accepted the change" in note for note in sink.notes)
    finally:
        documents.close()
        state.projects.close()
