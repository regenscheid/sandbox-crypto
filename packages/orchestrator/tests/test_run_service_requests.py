# SPDX-License-Identifier: MIT
"""Work requests and the run service: a comment the user addresses to a session's main
agent reaches it as a chat message does (LD-22). It starts a run for an idle session
(RS-6) and ends a job wait (RS-7). A request has no held or refused state of its own: what
a run of research work was offered and did not answer is held for the user as a message
is (RS-6b, RS-12), until the user's Resume, Send again or Discard; elsewhere where a
message would be held (RS-9, RS-11) the service keeps it from starting a run by itself,
and a spent budget (RS-6a) makes it wait.

Lab 38 found the gap: a comment addressed to the agent waited until a chat message came.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

import pytest

from sandbox_science.contracts import ExecutionContext
from sandbox_science.orchestrator.context.history import Archive, Entry, body
from sandbox_science.orchestrator.context.history.usage import AnsweredUsage
from sandbox_science.orchestrator.continuity.holds import USER_STOP
from sandbox_science.orchestrator.continuity.outage import UNAVAILABLE
from sandbox_science.orchestrator.continuity.records import WorkRecords
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.documents import Author, DocumentStore, store_path
from sandbox_science.orchestrator.documents.annotation_tools import SPECS
from sandbox_science.orchestrator.documents.annotations import Annotations
from sandbox_science.orchestrator.documents.tool import REQUESTS_TASK, DocumentTool
from sandbox_science.orchestrator.projects import ModelUsage, ProjectStore, RunRecord
from sandbox_science.orchestrator.runstate import RunState
from sandbox_science.orchestrator.worker_client import WorkerClient
from sandbox_science.testing import FakeClock, eventually

from .loop_harness import (
    PROJECT,
    SESSION,
    SYSTEM,
    TOKEN,
    Harness,
    Reply,
    call,
    notice,
    shape,
    start_job,
)
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker
from .test_run_service import Gate, ended, names, post, ran, runs, serving, states


async def test_consumed_chat_and_annotation_survive_without_final_record(harness: Harness) -> None:
    request = harness.work_request()
    past = datetime.now(UTC) - timedelta(minutes=5)
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    run = "20261014T000000000000Z-receipt-crash"
    try:
        dead = RunState(projects.control, clock=FakeClock(past))
        dead.acquire(PROJECT, SESSION, run, "a-dead-process")
        dead.post(PROJECT, SESSION, "already-read", "Consumed question", author="user")
        dead.offer(PROJECT, SESSION, ["already-read"], run)
        Annotations(documents, clock=past.timestamp).pending(
            PROJECT, SESSION, "receipt-crash", seen=set()
        )
        Archive(projects.control).append(
            PROJECT,
            SESSION,
            run,
            Entry("assistant", "assistant", "Both incorporated"),
            model_usage=AnsweredUsage(
                ordinal=1, observed_at=datetime.now(UTC), usage=ModelUsage(cost=0)
            ),
            consumed={"messages": {"already-read"}, "requests": {request}},
        )
    finally:
        documents.close()
        projects.close()
    async with serving(harness, Reply("Must not repeat"), serve=False) as service:
        await service.maintenance_tick()
        assert states(harness)["already-read"] == "delivered"
        assert harness.request_states()[request] == "delivered"
        assert not service.held.get((PROJECT, SESSION))
        assert harness.gateway.main == []


async def test_a_comment_to_an_idle_session_starts_a_run(harness: Harness) -> None:
    request = harness.work_request()
    async with serving(harness, Reply("Explained.")):
        (record,) = await ended(harness)
    assert (record.task, record.final_text) == (REQUESTS_TASK, "Explained.")
    assert record.delivered["requests"] == [request]
    assert harness.request_states() == {request: "delivered"}
    # The run begins with the request, as its hook offers it: there is no task message.
    (first,) = harness.gateway.main
    assert shape(first) == [SYSTEM, notice("requests", request)]
    events = runs(harness).events(PROJECT, SESSION, names(harness)[0])
    assert events[0].data["message_ids"] == []
    assert "user" not in [e.kind for e in events]
    assert {"source": "requests", "ids": [request]} in [e.data for e in events]
    # The archive keeps it as the comment it is, naming its request (CM-3).
    projects = ProjectStore(harness.state)
    try:
        kept = Archive(projects.control).messages(PROJECT, SESSION)
    finally:
        projects.close()
    (comment,) = [row for row in kept if row.entry.kind == "comment"]
    assert comment.entry.refs == (request,)


async def test_a_comment_that_rode_along_is_in_the_next_runs_view(
    harness: Harness,
) -> None:
    """A comment the run delivered with a message is in the next run's view, as it was
    sent, before the message it was written before (CM-29)."""
    harness.work_request(body="Also check the bound in section 2.")
    post(harness, "m-1", "And a question.")
    async with serving(harness, Reply("Both answered."), Reply("Done.")):
        await ended(harness)
        post(harness, "m-2", "One more.")
        await ended(harness, 2)
    first, last = harness.gateway.main
    earlier = [m for m in first if m["role"] != "system"]
    conversation = [m for m in last if m["role"] != "system"]
    assert conversation[: len(earlier)] == earlier
    said = [body(str(m["content"])) for m in earlier]
    comment = next(i for i, text in enumerate(said) if "Also check the bound" in text)
    assert said.index("And a question.") > comment


async def test_queued_messages_start_the_run_and_it_is_offered_the_requests(
    harness: Harness,
) -> None:
    request = harness.work_request()
    post(harness, "m-1", "And a question.")
    async with serving(harness, Reply("Both answered.")):
        (record,) = await ended(harness)
    assert record.task == "And a question."
    assert (record.delivered["messages"], record.delivered["requests"]) == (["m-1"], [request])


async def test_a_comment_ends_a_job_wait(harness: Harness) -> None:
    waiting = Reply()
    jobs: list[str] = []

    async def wait_on_it() -> None:
        async with WorkerClient(harness.worker.url, TOKEN) as client:
            listing = await client.jobs(harness.context())
        jobs.extend(j.execution_id for j in listing.jobs)
        waiting.calls = [call("wait_jobs", job_ids=jobs)]

    waiting.before = wait_on_it
    post(harness, "m-1", "Run the long job.")
    async with serving(harness, Reply(calls=[start_job()]), waiting, Reply("Answered it.")):
        state = runs(harness)

        def in_wait() -> bool:
            lease = state.lease(PROJECT, SESSION)
            return lease is not None and any(
                e.kind == "waiting" and e.data["job_ids"]
                for e in state.events(PROJECT, SESSION, lease.run)
            )

        await eventually(in_wait, timeout=20)
        request = harness.work_request()
        (record,) = await ended(harness)
    assert record.final_text == "Answered it."
    assert record.delivered["requests"] == [request]
    *_, last = harness.gateway.main
    result, offered = last[-2:]
    assert json.loads(body(str(result["content"])))["reason"] == "user_message"
    assert shape([offered]) == [notice("requests", request)]
    await harness.end_job()


async def test_a_stopped_runs_requests_wait_for_the_user(harness: Harness) -> None:
    """RS-6b, RS-12 and the owner's decision of 2026-12-15: a work request a stopped run
    was offered waits for the user, as that run's chat messages do. The run a new message
    starts answers that message alone; the user's Send again sends the request to a run
    of its own. The test takes the service's looks itself: what starts a run, starts it at
    a look."""
    gate = Gate()
    request = harness.work_request()
    replies = (Reply("Never.", before=gate), Reply("Answered m-1."), Reply("Explained."))
    async with serving(harness, *replies, serve=False) as service:
        await service.tick()  # a run starts for the request
        await asyncio.wait_for(gate.entered.wait(), 20)
        first = service.active[PROJECT, SESSION].task
        assert first is not None
        lease = runs(harness).lease(PROJECT, SESSION)
        assert lease is not None
        runs(harness).cancel(PROJECT, SESSION, lease.run)
        await service.tick()  # sees the cancel: the run stops at once
        await first
        gate.release.set()
        for _ in range(2):
            await service.tick()  # lets the cancelled run go, then looks again
        assert not service.active  # the cancel stands: no run starts by itself
        assert harness.request_states() == {request: "queued"}
        post(harness, "m-1", "Go on.")
        await ran(service)  # a run for m-1 alone
        await service.tick()
        assert not service.active  # the request starts no run by itself
        documents = harness.documents()
        try:
            annotations = Annotations(documents)
            (held,) = annotations.held(PROJECT, SESSION)
            assert (held.request_id, held.reason, held.release) == (
                request,
                USER_STOP,
                "send_again",
            )
            assert annotations.settle(PROJECT, SESSION, request, "resend").action == "resend"
            assert annotations.held(PROJECT, SESSION) == []
        finally:
            documents.close()
        await ran(service)  # its own run
        cancelled, answered, resent = (record(harness, name) for name in names(harness))
        await service.close()
    assert cancelled.stopped == "cancelled"
    assert answered.delivered.get("requests", []) == []
    assert states(harness) == {"m-1": "delivered"}
    assert resent.delivered["requests"] == [request]
    assert harness.request_states() == {request: "delivered"}


Action = Literal["resend", "discard"]
ACTIONS: Final[tuple[Action, ...]] = ("resend", "discard")
"""The user's two ways to settle a held work request."""


def record(harness: Harness, name: str) -> RunRecord:
    projects = ProjectStore(harness.state)
    try:
        return projects.run(PROJECT, SESSION, name)
    finally:
        projects.close()


@pytest.mark.parametrize("action", ACTIONS)
async def test_a_request_a_live_run_answers_is_neither_held_nor_settled(
    harness: Harness, action: Action
) -> None:
    """H1 of the third round's review: a work request the run it started is answering is
    not held, so the chat offers nothing for it; Send again and Discard refuse it while
    that run holds the session (409 ``running``) and leave its research alone. The run
    answers it, its research completes, and the request is delivered once."""
    request = harness.work_request()
    gate = Gate()
    async with serving(harness, Reply("Explained.", before=gate), serve=False) as service:
        await service.tick()  # a run starts for the request
        await asyncio.wait_for(gate.entered.wait(), 20)  # offered it, in its model call
        active = service.active[PROJECT, SESSION]
        run = active.run
        assert run is not None
        assert active.task is not None
        documents = harness.documents()
        try:
            annotations = Annotations(documents)
            assert annotations.held(PROJECT, SESSION) == []
            with pytest.raises(ControlError) as refused:
                annotations.settle(PROJECT, SESSION, request, action)
            assert (refused.value.kind, refused.value.details) == (
                "conflict",
                {"reason": "running"},
            )
        finally:
            documents.close()
        works = WorkRecords(service.stores.projects.control)
        assert works.get(PROJECT, SESSION, run).state == "running"
        gate.release.set()
        await active.task
        await service.tick()
        assert works.get(PROJECT, SESSION, run).state == "completed"
        await service.close()
    assert harness.request_states() == {request: "delivered"}
    assert len(harness.gateway.main) == 1


STOPPED, OLDER, NEWER = (
    "20261215T000000000000Z-stopped",
    "20261215T000001000000Z-older",
    "20261215T000002000000Z-newer",
)
"""Roots of research work: one the user stopped, and two whose process died."""


def offered(harness: Harness, run: str, operation: str, *, stopped: bool = False) -> str:
    """A new work request, offered to ``run``, a root of research work that its process's
    loss pauses, or the user's Stop stops; the request's ID."""
    request = harness.work_request(operation, f"Request {operation}.")
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    try:
        works = WorkRecords(projects.control)
        works.admit(PROJECT, SESSION, run)
        state = RunState(projects.control)
        state.acquire(PROJECT, SESSION, run, f"holder-{run}")
        annotations = Annotations(documents)
        leased = annotations.pending(PROJECT, SESSION, run.partition("-")[2], seen=set())
        assert [found["request_id"] for found in leased] == [request]
        annotations.release(PROJECT, SESSION, run.partition("-")[2])
        works.interrupt_run(PROJECT, SESSION, run, stopped=stopped)
        state.release(PROJECT, SESSION, f"holder-{run}")
    finally:
        documents.close()
        projects.close()
    return request


def held(annotations: Annotations) -> list[tuple[str, str, str | None]]:
    return [(h.request_id, h.reason, h.release) for h in annotations.held(PROJECT, SESSION)]


async def test_held_requests_settle_as_held_messages_do(harness: Harness) -> None:
    """RS-6b, RS-12: a work request held for research is listed with what sends it again,
    as a held message is: the Resume of its tree, or the user's Send again or Discard, which
    stop unfinished research the session's Resume would not continue now. Sent again, it
    waits for a run as a new request does; discarded, nothing offers it again; the session's
    Resume sends again those no unfinished research was offered."""
    stopped = offered(harness, STOPPED, "op-stopped", stopped=True)
    older = offered(harness, OLDER, "op-older")
    newer = offered(harness, NEWER, "op-newer")
    fresh = harness.work_request("op-fresh", "A request no run was offered.")
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    try:
        annotations = Annotations(documents)
        works = WorkRecords(projects.control)
        assert held(annotations) == [
            (stopped, USER_STOP, "send_again"),
            (older, "interrupted", "stops_research"),
            (newer, "interrupted", "tree_resume"),
        ]
        assert annotations.waiting((PROJECT, SESSION)) == [(PROJECT, SESSION, fresh)]
        for action in ("resend", "discard"):
            with pytest.raises(ControlError) as refused:
                annotations.settle(PROJECT, SESSION, newer, action)
            assert refused.value.details == {"reason": "tree_resume"}
            with pytest.raises(ControlError) as waiting:
                annotations.settle(PROJECT, SESSION, fresh, action)
            assert waiting.value.details == {"reason": "queued"}
            with pytest.raises(ControlError) as missing:
                annotations.settle(PROJECT, SESSION, "req-none", action)
            assert missing.value.kind == "not_found"
        # Its Discard stops the older research, which no later Resume asks it again.
        assert annotations.settle(PROJECT, SESSION, older, "discard").action == "discard"
        assert works.get(PROJECT, SESSION, OLDER).state == "stopped"
        assert works.get(PROJECT, SESSION, NEWER).state == "paused"
        assert annotations.settle(PROJECT, SESSION, older, "discard").action == "discard"
        # The session's Resume sends the stopped tree's again, not the newer tree's.
        assert annotations.resume(PROJECT, SESSION) == 1
        assert [h.request_id for h in annotations.held(PROJECT, SESSION)] == [newer]
        assert annotations.waiting((PROJECT, SESSION)) == [
            (PROJECT, SESSION, stopped),
            (PROJECT, SESSION, fresh),
        ]
        assert {stopped} <= annotations.released()
        run = "20261215T000003000000Z-fresh"
        works.admit(PROJECT, SESSION, run)
        state = RunState(projects.control)
        state.acquire(PROJECT, SESSION, run, "fresh-holder")
        leased = annotations.pending(PROJECT, SESSION, run.partition("-")[2], seen=set())
        assert [found["request_id"] for found in leased] == [stopped, fresh]
        annotations.release(PROJECT, SESSION, run.partition("-")[2])
        state.release(PROJECT, SESSION, "fresh-holder")
    finally:
        documents.close()
        projects.close()


async def test_a_stop_holds_the_requests_that_waited_for_the_model(harness: Harness) -> None:
    """M1 of the review, for work requests: one the user made while the research waited
    for the model service, which no run was offered, waits for that research, and the
    user's Stop holds it with it, as it holds such a message: Stop sends nothing by itself.
    It is the user's to send again."""
    waited = offered(harness, OLDER, "op-waited")
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    try:
        works = WorkRecords(projects.control)
        works.block(PROJECT, SESSION, OLDER, f"{UNAVAILABLE}: the gateway cannot connect")
        late = harness.work_request("op-late", "Are you there?")
        annotations = Annotations(documents)
        assert RunState(projects.control).waits_for_model(PROJECT, SESSION)
        assert annotations.waiting((PROJECT, SESSION)) == [(PROJECT, SESSION, late)]
        works.stop_session(PROJECT, SESSION)
        assert held(annotations) == [
            (waited, USER_STOP, "send_again"),
            (late, USER_STOP, "send_again"),
        ]
        assert annotations.waiting((PROJECT, SESSION)) == []
        annotations.settle(PROJECT, SESSION, late, "resend")
        assert annotations.waiting((PROJECT, SESSION)) == [(PROJECT, SESSION, late)]
    finally:
        documents.close()
        projects.close()


def refused_running(annotations: Annotations, request: str) -> None:
    """Send again and Discard both refuse ``request`` while its research runs."""
    for action in ACTIONS:
        with pytest.raises(ControlError) as refused:
            annotations.settle(PROJECT, SESSION, request, action)
        assert refused.value.details == {"reason": "running"}
        assert "Ctrl-C" in refused.value.message  # and where to stop that run


async def test_a_request_research_that_runs_was_offered_is_not_held(harness: Harness) -> None:
    """H1 of the third round's review, in each window a run of the research may still
    answer a request: a fresh run it was offered to, a Resume's continuation of that
    research, and a run that waits for its delegated child. The request is held only once
    that attempt has ended, and never settled while the research holds the session's
    lease, which stays unstopped."""
    request = harness.work_request("op-live")
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    try:
        works, state = WorkRecords(projects.control), RunState(projects.control)
        annotations = Annotations(documents)
        # A fresh run, offered the request.
        run = "20261215T000001000000Z-fresh"
        works.admit(PROJECT, SESSION, run)
        state.acquire(PROJECT, SESSION, run, "holder-fresh")
        leased = annotations.pending(PROJECT, SESSION, run.partition("-")[2], seen=set())
        assert [found["request_id"] for found in leased] == [request]
        assert annotations.held(PROJECT, SESSION) == []
        refused_running(annotations, request)
        assert works.get(PROJECT, SESSION, run).state == "running"
        # Its process dies: the request is held for the Resume of its research.
        annotations.release(PROJECT, SESSION, run.partition("-")[2])
        works.interrupt_run(PROJECT, SESSION, run)
        state.release(PROJECT, SESSION, "holder-fresh")
        assert held(annotations) == [(request, "interrupted", "tree_resume")]
        # That Resume's continuation, offered it again.
        resume = works.request(PROJECT, SESSION)
        assert resume is not None
        continuation = "20261215T000002000000Z-continuation"
        state.acquire(PROJECT, SESSION, continuation, "holder-continuation")
        _, epoch = works.claim(PROJECT, SESSION, resume, lease_run=continuation)
        works.admit(PROJECT, SESSION, continuation, work=run, predecessor=run, epoch=epoch)
        assert annotations.held(PROJECT, SESSION) == []  # its research runs
        leased = annotations.pending(PROJECT, SESSION, continuation.partition("-")[2], seen=set())
        assert [found["request_id"] for found in leased] == [request]
        assert annotations.held(PROJECT, SESSION) == []
        refused_running(annotations, request)
        annotations.release(PROJECT, SESSION, continuation.partition("-")[2])
        works.interrupt_run(PROJECT, SESSION, continuation)
        state.release(PROJECT, SESSION, "holder-continuation")
        assert held(annotations) == [(request, "interrupted", "tree_resume")]
        # A newer research's run, waiting for the child it delegated, offered another.
        other = harness.work_request("op-parent")
        parent, child = "20261215T000003000000Z-parent", "20261215T000003500000Z-child"
        works.admit(PROJECT, SESSION, parent)
        state.acquire(PROJECT, SESSION, parent, "holder-parent")
        leased = annotations.pending(PROJECT, SESSION, parent.partition("-")[2], seen=set())
        assert [found["request_id"] for found in leased] == [other]
        works.admit(PROJECT, SESSION, child, parent=parent)
        with projects.control.write() as tx:  # the parent waits for its child
            tx.sql.execute("UPDATE research_work SET state='waiting' WHERE work=?", (parent,))
        assert held(annotations) == [(request, "interrupted", "stops_research")]
        refused_running(annotations, other)
        assert works.get(PROJECT, SESSION, parent).state == "waiting"
        assert works.get(PROJECT, SESSION, child).state == "running"
        # The older research's request is the user's: its Send again stops that research
        # alone, not the one that runs.
        annotations.settle(PROJECT, SESSION, request, "resend")
        assert works.get(PROJECT, SESSION, run).state == "stopped"
        assert works.get(PROJECT, SESSION, parent).state == "waiting"
        state.release(PROJECT, SESSION, "holder-parent")
    finally:
        documents.close()
        projects.close()


async def test_a_second_stop_holds_a_request_sent_again(harness: Harness) -> None:
    """L1 of the third round's review: a request the user sent again after one Stop, and
    that waited for the model service again, is held by the next Stop as well."""
    older, newer = "20261215T000001000000Z-older", "20261215T000002000000Z-newer"
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    try:
        works, state = WorkRecords(projects.control), RunState(projects.control)
        annotations = Annotations(documents)
        works.admit(PROJECT, SESSION, older)
        works.block(PROJECT, SESSION, older, f"{UNAVAILABLE}: the gateway cannot connect")
        late = harness.work_request("op-late", "Are you there?")
        works.stop_session(PROJECT, SESSION)  # the first Stop holds it
        assert held(annotations) == [(late, USER_STOP, "send_again")]
        annotations.settle(PROJECT, SESSION, late, "resend")
        works.admit(PROJECT, SESSION, newer)  # research waits for the model service again
        works.block(PROJECT, SESSION, newer, f"{UNAVAILABLE}: the gateway cannot connect")
        assert state.waits_for_model(PROJECT, SESSION)
        assert annotations.waiting((PROJECT, SESSION)) == [(PROJECT, SESSION, late)]
        works.stop_session(PROJECT, SESSION)  # the second Stop holds it again
        assert held(annotations) == [(late, USER_STOP, "send_again")]
        assert annotations.waiting((PROJECT, SESSION)) == []
    finally:
        documents.close()
        projects.close()


AGENT = Author(kind="agent", session_id=SESSION, run_id="run-answer", role="main", model="m")


def answer(annotations: Annotations, thread: str, request: str, operation: str) -> None:
    """The session's main agent answers ``request`` in its thread."""
    head = annotations.read_thread(PROJECT, "notes", thread)["revision"]
    annotations.change(
        PROJECT,
        "notes",
        {
            "action": "reply",
            "thread": thread,
            "expected": head,
            "body": "Answered.",
            "request_id": request,
            "operation_id": operation,
        },
        AGENT,
    )


async def test_no_run_answers_a_request_the_user_holds_or_discarded(harness: Harness) -> None:
    """L4 of the third round's review: a held work request is marked so in its thread, and
    no run answers it there; nor a discarded one, which its thread marks discarded. Sent
    again, it is the agent's to answer once more."""
    resent = offered(harness, STOPPED, "op-resent", stopped=True)
    dropped = harness.work_request("op-dropped", "Drop this one.")
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    try:
        works = WorkRecords(projects.control)
        state = RunState(projects.control)
        annotations = Annotations(documents)
        # The dropped request is offered to a second run the user stops too.
        run = "20261215T000005000000Z-second"
        works.admit(PROJECT, SESSION, run)
        state.acquire(PROJECT, SESSION, run, "holder-second")
        annotations.pending(PROJECT, SESSION, run.partition("-")[2], seen=set())
        annotations.release(PROJECT, SESSION, run.partition("-")[2])
        works.interrupt_run(PROJECT, SESSION, run, stopped=True)
        state.release(PROJECT, SESSION, "holder-second")
        threads = {h.request_id: h.thread_id for h in annotations.held(PROJECT, SESSION)}
        assert set(threads) == {resent, dropped}
        annotations.settle(PROJECT, SESSION, dropped, "discard")

        def hold(request: str) -> object:
            found = annotations.read_thread(PROJECT, "notes", threads[request])["requests"]
            return next(item["hold"] for item in found if item["request_id"] == request)

        assert (hold(resent), hold(dropped)) == ("held", "discarded")
        for request, said in ((resent, "waits for the user"), (dropped, "discarded")):
            with pytest.raises(ControlError, match=said) as refused:
                answer(annotations, threads[request], request, f"answer-{request}")
            assert refused.value.kind == "policy_denied"
        annotations.settle(PROJECT, SESSION, resent, "resend")
        assert hold(resent) is None
        answer(annotations, threads[resent], resent, "answer-again")
        assert harness.request_states()[resent] == "responded"
    finally:
        documents.close()
        projects.close()


async def test_a_held_request_a_response_consumed_is_answered_not_settled(
    harness: Harness,
) -> None:
    """L5 of the third round's review: a held request a model response consumed has no
    release, so the chat offers nothing for it, and Send again and Discard refuse it: it
    is delivered."""
    request = offered(harness, STOPPED, "op-consumed", stopped=True)
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    try:
        Archive(projects.control).append(
            PROJECT,
            SESSION,
            STOPPED,
            Entry("assistant", "assistant", "Explained."),
            model_usage=AnsweredUsage(
                ordinal=1, observed_at=datetime.now(UTC), usage=ModelUsage(cost=0)
            ),
            consumed={"requests": {request}},
        )
        annotations = Annotations(documents)
        assert held(annotations) == [(request, USER_STOP, None)]
        for action in ACTIONS:
            with pytest.raises(ControlError) as refused:
                annotations.settle(PROJECT, SESSION, request, action)
            assert refused.value.details == {"reason": "delivered"}
        assert harness.request_states() == {request: "delivered"}
    finally:
        documents.close()
        projects.close()


async def test_a_request_whose_run_died_unseen_is_held(harness: Harness) -> None:
    """L3 of the fourth round's review: a run that died without a reaper seeing it leaves
    its work ``running``. Once no run of its research holds the session's lease, as when a
    run from the command line took the expired lease over, or the run service has seen the
    lease go a lease unrenewed, the request it was offered has ended: it is held, and Send
    again stops that research, which no live run carries on."""
    request = harness.work_request("op-stranded")
    now = datetime.now(UTC)
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    try:
        works = WorkRecords(projects.control)
        dead = RunState(projects.control, clock=FakeClock(now - timedelta(minutes=5)))
        annotations = Annotations(documents)
        run = "20261215T000001000000Z-died"
        works.admit(PROJECT, SESSION, run)
        dead.acquire(PROJECT, SESSION, run, "a-dead-process")
        annotations.pending(PROJECT, SESSION, run.partition("-")[2], seen=set())
        assert annotations.held(PROJECT, SESSION) == []  # its lease is there, unreaped
        RunState(projects.control).beat("the-service")  # the service sees it a lease late
        assert held(annotations) == [(request, "interrupted", "stops_research")]
        # A run from the command line takes the expired lease over: the same.
        cli = "20261215T000002000000Z-cli"
        RunState(projects.control).acquire(PROJECT, SESSION, cli, "a-command-line")
        with projects.control.write() as tx:
            tx.sql.execute("DELETE FROM service_heartbeat")
        assert held(annotations) == [(request, "interrupted", "stops_research")]
        assert works.get(PROJECT, SESSION, run).state == "running"
        annotations.settle(PROJECT, SESSION, request, "resend")
        assert works.get(PROJECT, SESSION, run).state == "stopped"
    finally:
        documents.close()
        projects.close()


async def test_the_comment_tool_marks_what_waits_for_the_user(harness: Harness) -> None:
    """L5 of the fourth round's review: the agent's ``document_comments`` still shows a
    held or discarded request's comment, as data, and marks both, on the request and on its
    comment, with what to do: nothing. Its description says so too."""
    held_request = offered(harness, STOPPED, "op-held", stopped=True)
    dropped = offered(harness, OLDER, "op-dropped", stopped=True)
    documents = harness.documents()
    try:
        Annotations(documents).settle(PROJECT, SESSION, dropped, "discard")
        tool = DocumentTool(
            documents,
            ExecutionContext(project_id=PROJECT, session_id=SESSION, environment_id="env"),
            run_id="main",
        )
        text, _ = await tool.call("document_comments", {"document": "notes"}, operation="read")
    finally:
        documents.close()
    found = json.loads(text)
    requests = {
        request["request_id"]: request
        for thread in found["threads"]
        for request in thread["requests"]
    }
    assert (requests[held_request]["hold"], requests[dropped]["hold"]) == ("held", "discarded")
    assert requests[held_request]["note"].startswith("waiting for the user")
    assert requests[dropped]["note"].startswith("discarded by the user")
    entries = {
        entry["entry_id"]: entry for thread in found["threads"] for entry in thread["entries"]
    }
    for request in (held_request, dropped):
        entry = entries[requests[request]["entry_id"]]
        assert entry["request_hold"] == requests[request]["hold"]
    (spec,) = [spec for spec in SPECS if spec.name == "document_comments"]
    assert "do not act on either" in spec.description


async def test_the_service_delivers_held_input_a_response_consumed(harness: Harness) -> None:
    """L4 of the fourth round's review: the chat reads held input a model response consumed
    as answered and writes nothing; the run service's looks deliver it, a message and a
    work request alike, in a session that has nothing queued."""
    request = offered(harness, STOPPED, "op-consumed", stopped=True)
    projects = ProjectStore(harness.state)
    try:
        state = RunState(projects.control)
        state.post(PROJECT, SESSION, "m-1", "The original question.", author="user")
        state.acquire(PROJECT, SESSION, STOPPED, "holder-again")
        state.offer(PROJECT, SESSION, ["m-1"], STOPPED)
        state.release(PROJECT, SESSION, "holder-again")
        state.hold(PROJECT, SESSION, ["m-1"])
        Archive(projects.control).append(
            PROJECT,
            SESSION,
            STOPPED,
            Entry("assistant", "assistant", "Answered both."),
            model_usage=AnsweredUsage(
                ordinal=1, observed_at=datetime.now(UTC), usage=ModelUsage(cost=0)
            ),
            consumed={"messages": {"m-1"}, "requests": {request}},
        )
        assert state.consumed_held() == [(PROJECT, SESSION)]
    finally:
        projects.close()
    async with serving(harness, serve=False) as service:
        await service.consumed_tick()
        assert states(harness) == {"m-1": "delivered"}
        assert harness.request_states() == {request: "delivered"}
        assert service.runs.consumed_held() == []
        assert service.annotations.consumed() == []
        await service.close()


async def test_stopping_research_that_waits_for_the_model_holds_what_waited(
    harness: Harness,
) -> None:
    """M1 of the fifth round's review: during an outage the user's Resume, tried while the
    model service is still down, ends blocked, and the recovery card offers Stop this
    research. That Stop holds what waited for the research, as the session's Stop holds it:
    the message written during the wait and the work request no run was offered. Nothing
    waits for the model any more, and nothing starts a run by itself."""
    root = OLDER
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    try:
        works, state = WorkRecords(projects.control), RunState(projects.control)
        annotations = Annotations(documents)
        state.post(PROJECT, SESSION, "m-1", "The original question.", author="user")
        works.admit(PROJECT, SESSION, root)
        state.acquire(PROJECT, SESSION, root, "holder")
        state.offer(PROJECT, SESSION, ["m-1"], root)
        state.release(PROJECT, SESSION, "holder")
        works.block(PROJECT, SESSION, root, f"{UNAVAILABLE}: the gateway cannot connect")
        state.hold(PROJECT, SESSION, ["m-1"], UNAVAILABLE)
        state.post(PROJECT, SESSION, "m-2", "Are you there?", author="user")
        late = harness.work_request("op-late", "And check the bound.")
        assert state.waits_for_model(PROJECT, SESSION)
        resume = works.request(PROJECT, SESSION)  # tried while the service is still down
        assert resume is not None
        works.reject_queued(PROJECT, SESSION, resume, f"{UNAVAILABLE}: the gateway is down")
        stopped = works.stop_research(PROJECT, SESSION, root, lease_seconds=60)
        assert (stopped.stopped, stopped.held) == (1, 1)
        by = {m.message_id: (m.state, m.reason) for m in state.messages(PROJECT, SESSION)}
        assert by == {"m-1": ("held", UNAVAILABLE), "m-2": ("held", USER_STOP)}
        assert not state.waits_for_model(PROJECT, SESSION)
        assert state.waiting() == []
        assert held(annotations) == [(late, USER_STOP, "send_again")]
        assert annotations.waiting((PROJECT, SESSION)) == []
    finally:
        documents.close()
        projects.close()


async def test_after_stop_a_request_the_run_had_not_taken_is_answered_on_its_own(
    harness: Harness,
) -> None:
    """L4 of the fifth round's review, the coordinator's extension of the owner's decision
    of 2026-12-15 on messages, which the owner can reverse: a work request the user makes
    while a run works, which that run has not taken (it waits in a model call), is not
    held by the user's Stop. A run of its own answers it after the Stop."""
    post(harness, "m-1", "Start the long computation.")
    gate = Gate()
    script = (Reply("Never sent.", before=gate), Reply("Explained after the Stop."))
    async with serving(harness, *script, serve=False) as service:
        await service.tick()
        await asyncio.wait_for(gate.entered.wait(), 20)
        first = service.active[PROJECT, SESSION].task
        assert first is not None
        request = harness.work_request("op-meanwhile", "Explain the bound meanwhile.")
        WorkRecords(service.stores.projects.control).stop_session(PROJECT, SESSION)
        await service.tick()  # sees the Stop: the run is cancelled
        await first
        gate.release.set()
        await ran(service)  # lets the stopped run go, and starts one for the request
        _, second = names(harness)
        assert record(harness, second).delivered["requests"] == [request]
        assert states(harness) == {"m-1": "held"}
        assert harness.request_states() == {request: "delivered"}
        await service.close()


async def test_requests_an_interrupted_run_held_start_no_run(harness: Harness) -> None:
    """RS-12: what a run that died was offered waits for the user, here after a long
    outage, with its lease on the request expired."""
    request = harness.work_request()
    past = datetime.now(UTC) - timedelta(minutes=5)
    dead = RunState(ProjectStore(harness.state).control, clock=FakeClock(past))
    run = "20261014T000000000000Z-crashed"
    dead.acquire(PROJECT, SESSION, run, "a-dead-process")
    documents = DocumentStore(store_path(harness.state))
    try:
        leased = Annotations(documents, clock=past.timestamp).pending(
            PROJECT, SESSION, "crashed", seen=set()
        )
    finally:
        documents.close()
    assert [found["request_id"] for found in leased] == [request]
    async with serving(harness, Reply("Answered both.")) as service:
        await eventually(lambda: runs(harness).ended(PROJECT, SESSION, run), timeout=10)
        await asyncio.sleep(0.3)
        assert harness.gateway.main == []
        assert service.held == {(PROJECT, SESSION): {request}}
        post(harness, "m-1", "Are you there?")
        (record,) = await ended(harness)
    assert record.delivered["requests"] == [request]


async def test_a_reached_cost_limit_makes_a_request_wait(harness: Harness) -> None:
    await harness.run("run-1", [Reply("A priced answer.", cost="0.75")])
    runs(harness).set_cost_limit(PROJECT, 0.5)
    harness.gateway.main.clear()
    request = harness.work_request()
    async with serving(harness, Reply("Never sent.")) as service:
        await eventually(lambda: (PROJECT, SESSION) in service.waiting_until, timeout=10)
        await asyncio.sleep(0.3)
    assert harness.gateway.main == []  # its first paid call was refused locally (D102)
    assert len(names(harness)) == 2  # the earlier run and the refused one
    assert harness.request_states() == {request: "queued"}


async def test_a_failing_session_stops_starting_runs_for_its_requests(harness: Harness) -> None:
    request = harness.work_request()
    async with serving(harness, *[Reply(status=500) for _ in range(20)], retry=0.05) as service:
        await eventually(lambda: len(names(harness)) == 1, timeout=20)
        await asyncio.sleep(0.5)
        # An unanswered paid intent belongs to the original unfinished work;
        # retrying it as fresh work could silently repeat a charged request.
        assert await service.waiting_work() == ()
        assert len(names(harness)) == 1
        from sandbox_science.orchestrator.continuity.records import WorkRecords

        works = WorkRecords(service.stores.projects.control)
        original = names(harness)[0]
        assert works.get(PROJECT, SESSION, original).state == "paused"
        assert works.request(PROJECT, SESSION, original) is not None
        assert works.get(PROJECT, SESSION, original).state == "paused"
        assert len(names(harness)) == 1
    assert harness.request_states() == {request: "queued"}


async def test_a_comment_does_not_reopen_a_closed_session(harness: Harness) -> None:
    request = harness.work_request()
    ProjectStore(harness.state).close_session(PROJECT, SESSION)
    async with serving(harness, Reply("Reopened.")) as service:
        await eventually(lambda: service.held.get((PROJECT, SESSION)) == {request}, timeout=10)
        await asyncio.sleep(0.3)
        assert names(harness) == []
        post(harness, "m-1", "Back to work.")  # a message reopens it, and its run answers both
        (record,) = await ended(harness)
    assert (record.delivered["messages"], record.delivered["requests"]) == (["m-1"], [request])


@pytest.mark.parametrize("incorporated", [False, True])
async def test_confined_disconnect_consumes_receipts_before_replacement_queue(
    harness: Harness,
    incorporated: bool,
) -> None:
    from typing import Any

    from sandbox_science.orchestrator.context.history.log import RunArchive
    from sandbox_science.orchestrator.loop import Transcript

    request = harness.work_request()
    entered = asyncio.Event()
    original: list[str] = []
    async with serving(harness, serve=False) as service:
        service.runs.post(PROJECT, SESSION, "runtime-input", "One original input", author="user")

        async def lost_runtime(*args: Any, **options: Any) -> Transcript:
            log = options["log"]
            assert isinstance(log, RunArchive)
            original.append(log.run)
            service.runs.offer(PROJECT, SESSION, ["runtime-input"], log.run)
            # A lease is transient. The receipt survives even if its lease was
            # already released when the replacement runtime connects.
            annotations = Annotations(service.stores.documents)
            annotations.pending(PROJECT, SESSION, log.run.partition("-")[2], seen=set())
            if incorporated:
                Archive(service.stores.projects.control).append(
                    PROJECT,
                    SESSION,
                    log.run,
                    Entry("assistant", "assistant", "Original input incorporated"),
                    model_usage=AnsweredUsage(
                        ordinal=1, observed_at=datetime.now(UTC), usage=ModelUsage(cost=0)
                    ),
                    consumed={"messages": {"runtime-input"}, "requests": {request}},
                )
            annotations.release(PROJECT, SESSION, log.run.partition("-")[2])
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError("runtime must have disconnected")

        service.harness.loop_runner = lost_runtime
        assert await service.start_selected(PROJECT, SESSION)
        await entered.wait()
        await service.close()
        assert states(harness)["runtime-input"] == ("delivered" if incorporated else "held")
        assert harness.request_states()[request] == ("delivered" if incorporated else "queued")
        assert not service.active
    async with serving(harness, Reply("Must never repeat"), serve=False) as replacement:
        await replacement.maintenance_tick()
        assert await replacement.waiting_work() == ()
        assert not await replacement.start_selected(PROJECT, SESSION)
        assert harness.gateway.main == []
        if incorporated:
            assert runs(harness).messages(PROJECT, SESSION)[0].run == original[0]
        else:
            replacement.runs.post(
                PROJECT, SESSION, "fresh-request", "New explicit work", author="user"
            )
            assert await replacement.waiting_work() == ((PROJECT, SESSION),)
            assert states(harness)["runtime-input"] == "held"
            from sandbox_science.orchestrator.continuity.records import WorkRecords

            resume = WorkRecords(replacement.stores.projects.control).request(
                PROJECT, SESSION, original[0]
            )
            assert resume is not None
            # A requeue of the session's held input leaves its unfinished work's alone:
            # only that tree's Resume, as it claims the session, queues it.
            assert replacement.runs.resume(PROJECT, SESSION) == 0
            await replacement.waiting_work()
            assert states(harness)["runtime-input"] == "held"
            assert await replacement.start_selected(PROJECT, SESSION, request=resume)

            async def ready() -> tuple[str, ...]:
                return await replacement.resume_next(PROJECT, SESSION, resume)

            selected = await eventually(ready, timeout=10)
            assert selected == (original[0],)
            await replacement.waiting_work()
            assert states(harness)["runtime-input"] == "queued"
            assert await replacement.resume_branch(PROJECT, SESSION, resume, original[0])
            active = replacement.active[PROJECT, SESSION].task
            assert active is not None
            await active
            assert states(harness)["runtime-input"] == "delivered"
            await replacement.close()


async def test_queue_reconciles_consumed_input_when_original_lease_already_disappeared(
    harness: Harness,
) -> None:
    request = harness.work_request()
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    original = "20261017T000000000000Z-run-receipt-before-disconnect"
    try:
        state = RunState(projects.control)
        state.acquire(PROJECT, SESSION, original, "vanished-holder")
        state.post(PROJECT, SESSION, "orphaned-input", "Consumed once", author="user")
        state.offer(PROJECT, SESSION, ["orphaned-input"], original)
        annotations = Annotations(documents)
        annotations.pending(PROJECT, SESSION, original.partition("-")[2], seen=set())
        Archive(projects.control).append(
            PROJECT,
            SESSION,
            original,
            Entry("assistant", "assistant", "Committed before losing its lease"),
            model_usage=AnsweredUsage(
                ordinal=1, observed_at=datetime.now(UTC), usage=ModelUsage(cost=0)
            ),
            consumed={"messages": {"orphaned-input"}, "requests": {request}},
        )
        annotations.release(PROJECT, SESSION, original.partition("-")[2])
        state.release(PROJECT, SESSION, "vanished-holder")
    finally:
        documents.close()
        projects.close()
    async with serving(harness, Reply("Must not dispatch"), serve=False) as replacement:
        assert await replacement.waiting_work() == ()
        assert not await replacement.start_selected(PROJECT, SESSION)
        assert states(harness)["orphaned-input"] == "delivered"
        assert harness.request_states()[request] == "delivered"
        assert harness.gateway.main == []


async def test_annotation_only_receipt_survives_a_released_lease(harness: Harness) -> None:
    from sandbox_science.orchestrator.continuity.records import WorkRecords

    request = harness.work_request()
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    original = "20261017T000000000000Z-run-annotation-receipt"
    try:
        works = WorkRecords(projects.control)
        works.admit(PROJECT, SESSION, original)
        state = RunState(projects.control)
        state.acquire(PROJECT, SESSION, original, "annotation-holder")
        annotations = Annotations(documents)
        assert annotations.pending(PROJECT, SESSION, original.partition("-")[2], seen=set())
        Archive(projects.control).append(
            PROJECT,
            SESSION,
            original,
            Entry("assistant", "assistant", "Annotation incorporated"),
            model_usage=AnsweredUsage(
                ordinal=1, observed_at=datetime.now(UTC), usage=ModelUsage(cost=0)
            ),
            consumed={"requests": {request}},
        )
        annotations.release(PROJECT, SESSION, original.partition("-")[2])
        works.interrupt_run(PROJECT, SESSION, original)
        state.release(PROJECT, SESSION, "annotation-holder")
        # Ordinary queue reads may exclude unfinished offered work. The same-work
        # notice path used by Resume must still reconcile its committed receipt.
        assert annotations.waiting() == []
        assert annotations.pending(PROJECT, SESSION, original.partition("-")[2], seen=set()) == []
        assert harness.request_states()[request] == "delivered"
    finally:
        documents.close()
        projects.close()


async def test_annotation_offer_uses_exact_attempt_when_short_run_id_is_reused(
    harness: Harness,
) -> None:
    from sandbox_science.orchestrator.context.history.collections import Members
    from sandbox_science.orchestrator.continuity.records import WorkRecords

    request = harness.work_request()
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    first = "20261016T000000000000Z-run-reused"
    second = "20261017T000000000000Z-run-reused"
    try:
        works = WorkRecords(projects.control)
        works.admit(PROJECT, SESSION, first)
        works.interrupt_run(PROJECT, SESSION, first)
        works.admit(PROJECT, SESSION, second)
        state = RunState(projects.control)
        state.acquire(PROJECT, SESSION, second, "exact-attempt-holder")
        annotations = Annotations(documents)
        assert annotations.pending(PROJECT, SESSION, "run-reused", seen=set())
        assert request not in Members(
            projects.control, (PROJECT, SESSION, first), "offered:requests"
        )
        assert request in Members(projects.control, (PROJECT, SESSION, second), "offered:requests")
        annotations.release(PROJECT, SESSION, "run-reused")
        state.release(PROJECT, SESSION, "exact-attempt-holder")
    finally:
        documents.close()
        projects.close()


async def test_stopped_annotation_is_not_restarted_by_replacement_service(harness: Harness) -> None:
    from sandbox_science.orchestrator.continuity.records import WorkRecords

    original_request = harness.work_request()
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    original = "20261017T000000000000Z-run-stopped-annotation"
    try:
        works = WorkRecords(projects.control)
        works.admit(PROJECT, SESSION, original)
        state = RunState(projects.control)
        state.acquire(PROJECT, SESSION, original, "stopped-holder")
        annotations = Annotations(documents)
        assert annotations.pending(PROJECT, SESSION, original.partition("-")[2], seen=set())
        annotations.release(PROJECT, SESSION, original.partition("-")[2])
        works.interrupt_run(PROJECT, SESSION, original, stopped=True)
        state.release(PROJECT, SESSION, "stopped-holder")
    finally:
        documents.close()
        projects.close()
    async with serving(harness, Reply("Must not restart stopped work"), serve=False) as replacement:
        assert await replacement.waiting_work() == ()
        assert not await replacement.start_selected(PROJECT, SESSION)
        assert harness.gateway.main == []
        fresh = harness.work_request("fresh-after-stop", "A new independent request")
        waiting = replacement.annotations.waiting()
        assert (PROJECT, SESSION, fresh) in waiting
        assert (PROJECT, SESSION, original_request) not in waiting


async def test_annotation_offer_membership_failure_rolls_back_its_claim(harness: Harness) -> None:
    import sqlite3

    from sandbox_science.orchestrator.context.history.collections import Members
    from sandbox_science.orchestrator.continuity.records import WorkRecords

    request = harness.work_request()
    projects = ProjectStore(harness.state)
    documents = harness.documents()
    run = "20261017T000000000000Z-run-atomic-offer"
    try:
        WorkRecords(projects.control).admit(PROJECT, SESSION, run)
        state = RunState(projects.control)
        state.acquire(PROJECT, SESSION, run, "atomic-offer-holder")
        with projects.control.write() as tx:
            tx.sql.execute(
                "CREATE TRIGGER fail_original_offer BEFORE INSERT ON run_members "
                "WHEN NEW.collection='offered:requests' BEGIN "
                "SELECT RAISE(ABORT,'membership persistence failed'); END"
            )
        annotations = Annotations(documents)
        with pytest.raises(sqlite3.IntegrityError, match="membership persistence failed"):
            annotations.pending(PROJECT, SESSION, "run-atomic-offer", seen=set())
        assert annotations.claimed(PROJECT, SESSION, "run-atomic-offer") == []
        assert request not in Members(projects.control, (PROJECT, SESSION, run), "offered:requests")
        with projects.control.write() as tx:
            tx.sql.execute("DROP TRIGGER fail_original_offer")
        assert annotations.pending(PROJECT, SESSION, "run-atomic-offer", seen=set())
        assert annotations.claimed(PROJECT, SESSION, "run-atomic-offer") == [request]
        assert request in Members(projects.control, (PROJECT, SESSION, run), "offered:requests")
        annotations.release(PROJECT, SESSION, "run-atomic-offer")
        state.release(PROJECT, SESSION, "atomic-offer-holder")
    finally:
        documents.close()
        projects.close()
