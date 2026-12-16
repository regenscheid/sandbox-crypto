# SPDX-License-Identifier: MIT
"""The run service (run-service spec RS-1 to RS-12 and its fixtures).

A ``RunService`` runs in the test's event loop on a harness built as ``serve`` builds
it, against the in-process worker and the scripted gateway of ``loop_harness``. The
test writes messages and cancels through ``RunState``, as the workspace does, and reads
back records, events and message states.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import signal
import sqlite3
import sys
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from sandbox_science.contracts import SYSTEM_CLOCK, Clock, wait_or_sleep
from sandbox_science.orchestrator import chat as chat_module
from sandbox_science.orchestrator import cli
from sandbox_science.orchestrator import service as service_module
from sandbox_science.orchestrator.artifact_publisher import ArtifactPublisher
from sandbox_science.orchestrator.context.history import Archive, Entry, Folder, body
from sandbox_science.orchestrator.context.history.usage import AnsweredUsage
from sandbox_science.orchestrator.continuity.auto_recovery import interruption
from sandbox_science.orchestrator.continuity.holds import UNRESUMABLE, USER_STOP
from sandbox_science.orchestrator.continuity.outage import UNAVAILABLE
from sandbox_science.orchestrator.continuity.records import WorkRecords
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.documents import DocumentStore, store_path
from sandbox_science.orchestrator.figurechecks import FigureChecks
from sandbox_science.orchestrator.harness import Harness as Core
from sandbox_science.orchestrator.harness import Role, Settings, Stores
from sandbox_science.orchestrator.harness import admit as harness_admit
from sandbox_science.orchestrator.jobstate import JobState
from sandbox_science.orchestrator.ledger import Ledger
from sandbox_science.orchestrator.loop import MAX_TURNS
from sandbox_science.orchestrator.model import OpenAICompatibleModel, ScriptedModel
from sandbox_science.orchestrator.notices import CONSOLIDATION, REDELIVERED
from sandbox_science.orchestrator.projects import ModelUsage, ProjectStore, RunRecord
from sandbox_science.orchestrator.runstate import (
    DISCARDED,
    RESEARCH_STATE,
    SENT_AGAIN,
    DeadLease,
    RunState,
)
from sandbox_science.orchestrator.service import RunService
from sandbox_science.orchestrator.worker_client import WorkerClient
from sandbox_science.testing import FakeClock, eventually

from .loop_harness import (
    API_KEY,
    PROJECT,
    SESSION,
    TOKEN,
    Harness,
    Reply,
    call,
    start_job,
    user_text,
)
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker

INTERRUPTIBLE = (
    sys.executable,
    "-c",
    "import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_DFL); "
    "os.execv(sys.argv[1], sys.argv[1:])",
)
"""Runs a command with SIGINT as a terminal's foreground process has it. A shell that
starts the tests as a background job, as a script's ``&`` or an agent's background
command does, starts them with SIGINT ignored. A child keeps an ignored signal, and
Python then never turns SIGINT into KeyboardInterrupt, so ``serve`` would not stop."""


@contextlib.asynccontextmanager
async def serving(
    harness: Harness,
    *script: Reply,
    lease_seconds: float = 60.0,
    retry: float = 0.2,
    clock: Clock = SYSTEM_CLOCK,
    run_share: float | None = None,
    max_turns: int = MAX_TURNS,
    serve: bool = True,
) -> AsyncIterator[RunService]:
    """The run service on the harness's state directory, worker and gateway, keeping the
    projects' cost limits during its runs as ``serve`` does."""
    harness.gateway.script = list(script)
    projects = ProjectStore(harness.state)
    documents = DocumentStore(store_path(harness.state), producer="harness")
    model = OpenAICompatibleModel(harness.gateway.url, "main", API_KEY)
    try:
        async with WorkerClient(harness.worker.url, TOKEN) as client:
            stores = Stores(
                projects,
                documents,
                JobState(harness.state, control=documents.control),
                RunState(projects.control, lease_seconds=lease_seconds, clock=clock),
            )
            core = Core(
                client,
                Role(model, "main"),
                stores=stores,
                settings=Settings(
                    min_isolation_tier=None,
                    cost_limits=True,
                    run_share=run_share,
                    max_turns=max_turns,
                ),
                clock=clock,
            )
            service = RunService(core, poll=0.02, retry=retry, clock=clock)
            # Without ``serve``, the test takes the service's looks itself, with ``tick``.
            task = asyncio.create_task(service.serve()) if serve else None
            try:
                yield service
            finally:
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
    finally:
        await model.close()
        documents.close()
        projects.close()


def runs(harness: Harness) -> RunState:
    return RunState(ProjectStore(harness.state).control)


def refusal(record: RunRecord) -> str:
    """The local cost refusal a ``gateway_budget`` stop's record keeps (D102)."""
    budget = record.summaries["budget"]
    assert isinstance(budget, dict)
    return str(budget["refusal"])


def records(harness: Harness) -> list[RunRecord]:
    store = ProjectStore(harness.state)
    return [store.run(PROJECT, SESSION, entry.name) for entry in store.runs(PROJECT, SESSION)]


def names(harness: Harness) -> list[str]:
    return [entry.name for entry in ProjectStore(harness.state).runs(PROJECT, SESSION)]


def states(harness: Harness) -> dict[str, str]:
    return {m.message_id: m.state for m in runs(harness).messages(PROJECT, SESSION)}


async def ended(harness: Harness, count: int = 1, *, timeout: float = 45) -> list[RunRecord]:
    """Wait until the session keeps ``count`` records and the last one's events end.

    The looks read one store, kept open, a twentieth of a second apart. A look runs on
    the service's event loop, and opening a store takes the control store's write lock to
    check its migrations: looks that opened two every 5 ms held up the run they waited
    for on a loaded machine."""
    store = ProjectStore(harness.state)
    state = RunState(store.control)

    def done() -> bool:
        found = [entry.name for entry in store.runs(PROJECT, SESSION)]
        return len(found) == count and state.ended(PROJECT, SESSION, found[-1])

    try:
        await eventually(
            done, timeout=timeout, interval=0.05, describe=f"{count} run records to end"
        )
    finally:
        store.close()
    return records(harness)


async def reconciled(harness: Harness, expected: dict[str, str], *, timeout: float = 30) -> None:
    """Wait until the session's messages are in the states ``expected`` gives them, read
    as ``ended`` reads: one store, kept open, a twentieth of a second apart.

    What a run that ended left unanswered for its unfinished work is held by the service's
    next look, whose reconciliation comes before it admits anything (RS-9), not by the
    run's end. A look lets go of the ended run before it reconciles, so a test that stops
    the service in between finds the message still queued, for the replacement's first
    look to hold: a test waits for the hold while the service runs."""
    store = ProjectStore(harness.state)
    state = RunState(store.control)

    def reached() -> bool:
        return {m.message_id: m.state for m in state.messages(PROJECT, SESSION)} == expected

    try:
        await eventually(
            reached, timeout=timeout, interval=0.05, describe=f"the messages to be {expected}"
        )
    finally:
        store.close()


def post(harness: Harness, message_id: str, text: str) -> None:
    runs(harness).post(PROJECT, SESSION, message_id, text, author="user")


async def test_a_first_message_starts_a_run(harness: Harness) -> None:
    post(harness, "m-1", "What is $2+2$?")
    async with serving(harness, Reply("It is $4$.")):
        (record,) = await ended(harness)
        assert runs(harness).service_running()
    assert (record.task, record.final_text) == ("What is $2+2$?", "It is $4$.")
    assert record.delivered["messages"] == ["m-1"]
    assert states(harness) == {"m-1": "delivered"}
    (first,) = harness.gateway.main
    assert user_text(first[-1]) == "What is $2+2$?"
    events = runs(harness).events(PROJECT, SESSION, names(harness)[0])
    assert [e.kind for e in events] == [
        "started",
        "user",
        "model",
        "model_profile",  # the pinned model profile is recorded before the response
        "assistant",
        "stopped",
    ]
    assert events[0].data["message_ids"] == ["m-1"]
    assert events[1].data == {"message_id": "m-1", "text": "What is $2+2$?"}


async def test_a_dedicated_session_runs_in_its_own_environment(harness: Harness) -> None:
    """A session opened with an environment of its own keeps it for its runs (lab 38):
    the service does not reopen it as one of the project's."""
    projects = ProjectStore(harness.state)
    opened = projects.open_session(PROJECT, "d", dedicated=True)
    default = projects.get(PROJECT).default_environment_id
    assert opened.environment_id != default
    runs(harness).post(PROJECT, "d", "m-d", "Hello.", author="user")
    async with serving(harness, Reply("Hello.")):

        def saved() -> bool:
            found = projects.runs(PROJECT, "d")
            return len(found) == 1 and runs(harness).ended(PROJECT, "d", found[0].name)

        await eventually(saved, timeout=20)
    (entry,) = projects.runs(PROJECT, "d")
    record = projects.run(PROJECT, "d", entry.name)
    assert record.context.environment_id == opened.environment_id
    assert record.final_text == "Hello."
    assert projects.get(PROJECT).sessions["d"].dedicated


async def test_a_later_message_starts_a_run_from_the_sessions_view(
    harness: Harness,
) -> None:
    """CM-F17, CM-29 (replacing run-service fixture 4): the second run's view holds the
    first run's messages as they were sent, its tool calls and results included."""
    post(harness, "m-1", "First question.")
    async with serving(
        harness, Reply(calls=[call("plan_read")]), Reply("First answer."), Reply("Second answer.")
    ):
        await ended(harness)
        post(harness, "m-2", "Second question.")
        second = (await ended(harness, 2))[-1]
    assert second.final_text == "Second answer."
    _, first_run, last = harness.gateway.main
    earlier = [m for m in first_run if m["role"] != "system"]
    conversation = [m for m in last if m["role"] != "system"]
    assert conversation[: len(earlier) + 1] == [
        *earlier,
        {"role": "assistant", "content": "First answer."},
    ]
    assert any(m["role"] == "tool" for m in conversation[: len(earlier)])
    assert user_text(conversation[-1]) == "Second question."
    # Lab 41: the review controller observes the second run's own messages, not the
    # earlier conversation it starts with, which the first run's window already holds.
    documents = DocumentStore(store_path(harness.state), producer="test")
    try:
        with documents.control.read() as tx:
            rows = tx.sql.execute(
                "SELECT locator, payload FROM review_feed WHERE kind='transcript' ORDER BY seq"
            ).fetchall()
    finally:
        documents.close()
    observed: dict[str, list[str]] = {}
    for locator, payload in rows:
        message = json.loads(json.loads(payload)["content"])
        content = message["content"]  # after its archive header (CM-4a)
        observed.setdefault(json.loads(locator)["run"], []).append(content and body(content))
    first_run, second_run = observed
    assert "First question." in observed[first_run]
    assert "Second question." in observed[second_run]
    assert "First question." not in observed[second_run]
    assert "First answer." not in observed[second_run]


async def test_a_session_another_run_holds_waits(harness: Harness) -> None:
    state = runs(harness)
    state.acquire(PROJECT, SESSION, "cli-run", "cli-holder")
    post(harness, "m-1", "Hello.")
    async with serving(harness, Reply("Hello to you.")):
        await asyncio.sleep(0.2)
        assert harness.gateway.main == []
        state.release(PROJECT, SESSION, "cli-holder")
        await ended(harness)
    assert states(harness) == {"m-1": "delivered"}


async def test_cancel_during_a_tool_call_saves_a_cancelled_record(harness: Harness) -> None:
    waiting = Reply()
    jobs: list[str] = []

    async def wait_on_it() -> None:
        async with WorkerClient(harness.worker.url, TOKEN) as client:
            listing = await client.jobs(harness.context())
        jobs.extend(j.execution_id for j in listing.jobs)
        waiting.calls = [call("wait_jobs", job_ids=jobs)]

    waiting.before = wait_on_it
    post(harness, "m-1", "Run the long job.")
    async with serving(harness, Reply(calls=[start_job()]), waiting):
        state = runs(harness)

        def in_wait() -> bool:
            lease = state.lease(PROJECT, SESSION)
            return lease is not None and any(
                e.kind == "waiting" and e.data["job_ids"]
                for e in state.events(PROJECT, SESSION, lease.run)
            )

        await eventually(in_wait, timeout=20)
        lease = state.lease(PROJECT, SESSION)
        assert lease is not None
        state.cancel(PROJECT, SESSION, lease.run)
        (record,) = await ended(harness)
    assert (record.stopped, record.failure, record.final_text) == ("cancelled", None, None)
    # The wait never ended: the Stop's result, which says so, stands for its own (RS-11).
    assert [(t["tool"], t.get("stopped")) for t in record.tools] == [
        ("start_job", None),
        ("wait_jobs", "abandoned"),
    ]
    stopped = runs(harness).events(PROJECT, SESSION, names(harness)[0])[-1]
    assert stopped.data["stopped"] == "cancelled"
    assert states(harness) == {"m-1": "delivered"}
    async with WorkerClient(harness.worker.url, TOKEN) as client:
        status = await client.job_status(jobs[0], project_id=PROJECT)
    assert status.execution.state == "running"  # jobs outlive their run
    await harness.end_job()


async def test_an_interrupted_run_ends_and_its_messages_wait_for_resume(
    harness: Harness,
) -> None:
    past = FakeClock(datetime.now(UTC) - timedelta(minutes=5))
    dead = RunState(ProjectStore(harness.state).control, clock=past)
    run = "20261014T000000000000Z-crashed"
    post(harness, "m-1", "Are you there?")
    dead.acquire(PROJECT, SESSION, run, "a-dead-process")
    dead.append(PROJECT, SESSION, run, "started", {"message_ids": ["m-1"]})
    dead.offer(PROJECT, SESSION, ["m-1"], run)
    async with serving(harness, Reply("Yes.")):
        await eventually(lambda: runs(harness).ended(PROJECT, SESSION, run), timeout=10)
        await eventually(lambda: states(harness) == {"m-1": "held"})
        await asyncio.sleep(0.2)
        assert harness.gateway.main == []  # held: no run starts by itself
        assert runs(harness).resume(PROJECT, SESSION) == 1
        (record,) = await ended(harness)
    assert record.delivered["messages"] == ["m-1"]
    stopped = runs(harness).events(PROJECT, SESSION, run)[-1]
    assert stopped.data == {
        "stopped": "interrupted",
        "failure": None,
        "final_text": None,
        "record": None,
    }


async def test_a_reached_cost_limit_refuses_the_first_paid_call(harness: Harness) -> None:
    """D102: the run starts; the model-call journal refuses its first call, as the
    gateway's budget would, and the message waits for the user's Resume."""
    await harness.run("run-1", [Reply("A priced answer.", cost="0.75")])
    runs(harness).set_cost_limit(PROJECT, 0.5)
    post(harness, "m-1", "Expensive question.")
    async with serving(harness, Reply("Never sent.")):
        await eventually(lambda: len(names(harness)) == 2)
        await eventually(lambda: states(harness) == {"m-1": "held"})
    assert len(harness.gateway.main) == 1  # the earlier run's call alone
    (record,) = [r for r in records(harness) if r.stopped == "gateway_budget"]
    assert refusal(record).startswith("model_budget:")


async def test_the_projects_cost_counts_what_the_gateway_priced(harness: Harness) -> None:
    state = runs(harness)
    assert state.model_cost(PROJECT) is None  # nothing priced yet
    await harness.run("run-1", [Reply("Answer.", cost="0.25")])
    run = "29991231T000000000000Z-interrupted"  # an interrupted run: events, no record
    state.append(PROJECT, SESSION, run, "assistant", {"usage": {"input_tokens": 1, "cost": 0.5}})
    state.append(PROJECT, SESSION, run, "assistant", {"usage": {"input_tokens": 9}})
    assert state.model_cost(PROJECT) == 0.75
    assert state.model_cost(PROJECT, datetime.now(UTC) - timedelta(hours=1)) == 0.75
    assert state.model_cost(PROJECT, datetime(3000, 1, 1, tzinfo=UTC)) is None


def test_the_service_needs_stores() -> None:
    with pytest.raises(ValueError, match="stores"):
        RunService(Core(cast(WorkerClient, object()), Role(ScriptedModel([]), "scripted")))


async def test_serve_runs_the_sessions_until_stopped(harness: Harness) -> None:
    """``sandbox-science-harness serve`` as a process: it answers a message, then stops
    on an interrupt."""
    token, key = harness.tmp / "worker.token", harness.tmp / "gateway.key"
    token.write_text(TOKEN)
    key.write_text(API_KEY)
    harness.gateway.script = [Reply("Served.")]
    post(harness, "m-1", "Are you serving?")
    process = await asyncio.create_subprocess_exec(
        *INTERRUPTIBLE, str(Path(sys.executable).parent / "sandbox-science-harness"),
        "serve", "--worker", harness.worker.url, "--token-file", str(token),
        "--state-dir", str(harness.state), "--allow-unisolated",
        "--model-url", harness.gateway.url, "--api-key-file", str(key), "--poll", "0.05",
        stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    try:
        (record,) = await ended(harness)
        assert record.final_text == "Served."
        assert runs(harness).service_running()
    finally:
        process.send_signal(signal.SIGINT)
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), 20)
        finally:
            if process.returncode is None:  # it did not stop: it must not outlive the test
                process.kill()
                await process.wait()
    assert b"serving the sessions of" in stderr
    assert b"stopped: runs in progress end interrupted" in stderr
    assert process.returncode == 0
    assert API_KEY.encode() not in stderr


class Gate:
    """A model call that waits until the test lets it answer."""

    def __init__(self) -> None:
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def __call__(self) -> None:
        self.entered.set()
        await self.release.wait()


async def test_the_service_never_ends_its_own_live_run(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RS-5, RS-12: a lease that looks expired while its holder lives (a suspend) is not
    the service's to end."""
    gate = Gate()
    post(harness, "m-1", "Think hard.")
    original = RunState.dead

    def dead(self: RunState) -> list[DeadLease]:
        found = original(self)
        lease = self.lease(PROJECT, SESSION)
        if lease is not None:  # the live run's lease, seen as expired
            found.append(DeadLease(project=PROJECT, session=SESSION, run=lease.run, holder="x"))
        return found

    monkeypatch.setattr(RunState, "dead", dead)
    async with serving(harness, Reply("Thought.", before=gate)):
        await asyncio.wait_for(gate.entered.wait(), 20)
        await asyncio.sleep(0.3)  # several passes see the "expired" lease
        assert states(harness) == {"m-1": "queued"}
        gate.release.set()
        (record,) = await ended(harness)
    stops = [
        e.data["stopped"]
        for e in runs(harness).events(PROJECT, SESSION, names(harness)[0])
        if e.kind == "stopped"
    ]
    assert record.final_text == "Thought."
    assert stops == ["answered"]
    assert states(harness) == {"m-1": "delivered"}


async def test_a_lease_that_expires_between_two_looks_is_ended_not_taken_over(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RS-12. A tick looks for dead leases, then for sessions to run. A lease that expires
    between the two looks used to be taken over by the session's next run, so the dead
    run never ended and its message went to the new run instead of being held."""
    past = FakeClock(datetime.now(UTC) - timedelta(minutes=5))
    dead_state = RunState(ProjectStore(harness.state).control, clock=past)
    run = "20261014T000000000000Z-crashed"
    post(harness, "m-1", "Are you there?")
    dead_state.acquire(PROJECT, SESSION, run, "a-dead-process")
    dead_state.offer(PROJECT, SESSION, ["m-1"], run)
    looks: list[None] = []
    dead = RunState.dead

    def later(self: RunState) -> list[DeadLease]:
        looks.append(None)
        return [] if len(looks) == 1 else dead(self)  # the first look, just before it expired

    monkeypatch.setattr(RunState, "dead", later)
    async with serving(harness, Reply("Not this run."), serve=False) as service:
        await service.tick()  # no dead lease yet; by the look for sessions, it has expired
        assert service.active == {}  # so no run takes the session over
        await service.tick()  # the next look ends the dead run first
        assert runs(harness).ended(PROJECT, SESSION, run)
        assert states(harness) == {"m-1": "held"}
    assert names(harness) == []
    assert harness.gateway.main == []
    stopped = runs(harness).events(PROJECT, SESSION, run)[-1]
    assert stopped.data["stopped"] == "interrupted"


def test_a_lease_renewed_since_it_was_seen_dead_is_not_reaped(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 10, 14, tzinfo=UTC))
    projects = ProjectStore(tmp_path)
    projects.create("p", "minimal", "sha256:" + "a" * 64)
    projects.open_session("p", "s", dedicated=False)
    state = RunState(projects.control, clock=clock)
    state.acquire("p", "s", "run-a", "holder-a")
    clock.advance(61)
    (dead,) = state.dead()
    state.renew("p", "s", "holder-a")  # it was alive after all
    assert not state.reap(dead)
    assert state.lease("p", "s") is not None
    clock.advance(61)
    assert state.reap(dead)
    assert state.lease("p", "s") is None
    projects.close()


async def test_a_run_starts_only_for_messages_still_queued_once_it_holds_the_session(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = harness_admit

    async def admit(*args: Any, **kwargs: Any) -> Any:
        admitted = await real(*args, **kwargs)
        # Another run answers the message while this one is admitted.
        runs(harness).deliver(PROJECT, SESSION, ["m-1"], "20261014T000000000000Z-other")
        return admitted

    monkeypatch.setattr(service_module, "admit", admit)
    post(harness, "m-1", "Only once, please.")
    async with serving(harness, Reply("A second answer to nothing.")):
        await asyncio.sleep(1.0)
        assert runs(harness).lease(PROJECT, SESSION) is None
    assert harness.gateway.main == []
    assert names(harness) == []


async def test_a_cancel_racing_the_end_leaves_the_saved_record_alone(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = RunState.deliver

    def deliver(
        self: RunState, project: str, session: str, ids: list[str], run: str, **kw: Any
    ) -> None:
        self.cancel(project, session, run)  # the user's cancel arrives as it acknowledges
        time.sleep(0.3)
        original(self, project, session, ids, run, **kw)

    monkeypatch.setattr(RunState, "deliver", deliver)
    post(harness, "m-1", "Quick one.")
    async with serving(harness, Reply("Quick answer.")):
        (record,) = await ended(harness)
        await asyncio.sleep(0.3)
    events = runs(harness).events(PROJECT, SESSION, names(harness)[0])
    assert record.stopped == "answered"
    assert events[-1].data["stopped"] == "answered"
    assert states(harness) == {"m-1": "delivered"}


async def test_a_cancel_during_a_model_call_holds_what_the_run_did_not_answer(
    harness: Harness,
) -> None:
    gate = Gate()
    post(harness, "m-1", "Take your time.")
    async with serving(harness, Reply("Never.", before=gate)):
        await asyncio.wait_for(gate.entered.wait(), 20)
        lease = runs(harness).lease(PROJECT, SESSION)
        assert lease is not None
        runs(harness).cancel(PROJECT, SESSION, lease.run)
        (record,) = await ended(harness)
        gate.release.set()
    assert (record.stopped, record.final_text) == ("cancelled", None)
    assert states(harness) == {"m-1": "held"}  # offered, never answered


async def test_a_cancel_during_a_foreground_tool_call(harness: Harness) -> None:
    post(harness, "m-1", "Sleep a while.")
    async with serving(
        harness, Reply(calls=[call("shell", script="sleep 3; echo late")]), Reply("Never.")
    ):
        state = runs(harness)

        def calling() -> bool:
            lease = state.lease(PROJECT, SESSION)
            return lease is not None and any(
                e.kind == "assistant" for e in state.events(PROJECT, SESSION, lease.run)
            )

        await eventually(calling, timeout=20)
        lease = state.lease(PROJECT, SESSION)
        assert lease is not None
        state.cancel(PROJECT, SESSION, lease.run)
        (record,) = await ended(harness)
    assert record.stopped == "cancelled"
    # The call never returned: the Stop's result, which says so, stands for its own (RS-11).
    assert [(t["tool"], t.get("stopped")) for t in record.tools] == [("shell", "abandoned")]
    assert len(harness.gateway.main) == 1
    assert states(harness) == {"m-1": "delivered"}  # the first call saw it


async def test_a_failing_session_holds_original_input_for_explicit_resume(
    harness: Harness,
) -> None:
    post(harness, "m-1", "Hello?")
    async with serving(harness, Reply(status=500), Reply("Never sent."), retry=0.05) as service:
        await eventually(lambda: states(harness) == {"m-1": "held"}, timeout=20)
        await ended(harness)
        assert await service.waiting_work() == ()
        works = WorkRecords(service.stores.projects.control)
        original = names(harness)[0]
        assert works.get(PROJECT, SESSION, original).state == "paused"
        assert works.request(PROJECT, SESSION, original) is not None
        assert works.get(PROJECT, SESSION, original).state == "paused"
        assert len(names(harness)) == 1
        assert len(harness.gateway.main) == 1
    (message,) = runs(harness).messages(PROJECT, SESSION)
    assert message.reason == "interrupted"


OUTAGE = json.dumps(
    {
        "error": {
            "message": "litellm.InternalServerError: OpenAIException - Cannot connect to host "
            "codex-openai-adapter:8080 ssl:default [Connect call failed ('10.0.0.7', 8080)]"
        }
    }
)
"""The gateway's answer while the model service behind it is down (D100, 2026-12-15)."""


async def ran(service: RunService) -> None:
    """A look that starts a run, and that run to its end."""
    await service.tick()
    task = service.active[PROJECT, SESSION].task
    assert task is not None
    await task


async def test_writing_again_sends_no_held_input_to_a_fresh_run(harness: Harness) -> None:
    """RS-9, RS-12: what a failed run was offered stays held, with its unfinished work,
    until the user's Resume. The user's later messages are fresh input, which a run answers
    alone: neither one written while the session waits nor one written while a fresh run
    works sends the held message to that run. Only the user's Resume sends it again, to its
    own work.

    The test takes the service's looks itself, so no look comes between a message and the
    fresh run's next model call to hold anything again: that call is offered what the
    message's write left queued."""
    post(harness, "m-1", "The original question.")
    gate = Gate()
    script = (
        Reply(status=500),  # the first run fails: its work pauses
        Reply(calls=[call("plan_read")], before=gate),  # the fresh run's first call
        Reply("Answered the fresh questions."),  # its second, after m-3 was written
        Reply("Answered the original question."),  # the Resume's continuation
    )
    async with serving(harness, *script, serve=False) as service:
        await ran(service)  # the first run, for m-1
        await service.tick()  # lets the failed run go, and holds what it was offered
        (held,) = runs(harness).messages(PROJECT, SESSION)
        assert (held.state, held.reason, held.release) == ("held", "interrupted", "tree_resume")
        service.waiting_until.clear()  # its failure backoff passes
        post(harness, "m-2", "A fresh question.")
        await service.tick()  # a fresh run, for m-2 alone
        await asyncio.wait_for(gate.entered.wait(), 20)
        post(harness, "m-3", "And one more.")  # while the fresh run works
        fresh = service.active[PROJECT, SESSION].task
        assert fresh is not None
        gate.release.set()
        await fresh  # no look between: its next call is offered what is queued
        assert states(harness) == {"m-1": "held", "m-2": "delivered", "m-3": "delivered"}
        _, called, again = harness.gateway.main
        said = [body(str(m["content"])) for m in again[len(called) :] if m["role"] == "user"]
        assert said == ["And one more."]  # not the held message, nor a notice to answer it
        # The user's Resume sends it again, to the work it was held for.
        works = WorkRecords(service.stores.projects.control)
        original = names(harness)[0]
        assert works.request(PROJECT, SESSION) is not None

        async def resumed() -> bool:
            await service.tick()  # starts the Resume, then offers its ready branches
            return not service.active and not works.queued()

        await eventually(resumed, timeout=60)
        root = works.get(PROJECT, SESSION, original)
        (message,) = [m for m in runs(harness).messages(PROJECT, SESSION) if m.message_id == "m-1"]
        assert (root.state, message.state, message.run) == ("completed", "delivered", root.current)
        await service.close()


def delivered_by(harness: Harness) -> dict[str, str | None]:
    return {m.message_id: m.run for m in runs(harness).messages(PROJECT, SESSION)}


async def test_messages_written_during_an_outage_wait_for_one_resume(harness: Harness) -> None:
    """D100 and the owner's decision of 2026-12-15: an outage's message is "sent when the
    model is back". While the research waits for the model service, a message the user
    writes starts no run, which would fail the same way and be held for a tree of its own;
    it waits, and the one Resume that continues the research answers it with the held one,
    oldest first, each once."""
    post(harness, "m-1", "The original question.")
    script = (
        Reply(status=500, error=OUTAGE),  # the model service cannot be reached
        Reply("Answered both."),  # the Resume's continuation, once it is back
    )
    async with serving(harness, *script, serve=False) as service:
        await ran(service)  # the first run, for m-1
        await service.tick()  # lets the failed run go
        service.waiting_until.clear()  # its failure backoff passes
        post(harness, "m-2", "Are you there?")
        for _ in range(3):
            await service.tick()
        assert not service.active  # no fresh run for m-2
        assert await service.waiting_work() == ()
        assert states(harness) == {"m-1": "held", "m-2": "queued"}
        assert len(harness.gateway.main) == 1
        works = WorkRecords(service.stores.projects.control)
        assert works.request(PROJECT, SESSION) is not None  # the user's one Resume

        async def resumed() -> bool:
            await service.tick()  # starts the Resume, then offers its ready branches
            return not service.active and not works.queued()

        await eventually(resumed, timeout=60)
        root = works.get(PROJECT, SESSION, names(harness)[0])
        assert root.state == "completed"
        assert delivered_by(harness) == {"m-1": root.current, "m-2": root.current}
        _, answered = harness.gateway.main  # the continuation's one call answered both
        said = [body(str(m["content"])) for m in answered if m["role"] == "user"]
        held = next(i for i, text in enumerate(said) if text.startswith(REDELIVERED.text))
        assert said.index("Are you there?") > held  # oldest first
        assert said.count("Are you there?") == 1
        await service.close()


async def test_an_outage_whose_resume_is_refused_for_good_leaves_its_input_to_the_user(
    harness: Harness,
) -> None:
    """L1 of the review: research that waited for the model service, whose Resume is
    refused before it claims the tree (its recovery blueprint is lost), is no longer waited
    for, and its held message no longer the Resume's to send: its Send again stops that
    research and sends it fresh, rather than meet the same refusal at each Resume."""
    post(harness, "m-1", "The original question.")
    script = (Reply(status=500, error=OUTAGE), Reply("Answered it."))
    async with serving(harness, *script, serve=False) as service:
        await ran(service)  # the first run, for m-1: the model service cannot be reached
        await service.tick()  # lets the failed run go
        service.waiting_until.clear()  # its failure backoff passes
        (held,) = runs(harness).messages(PROJECT, SESSION)
        assert (held.state, held.reason, held.release) == ("held", UNAVAILABLE, "tree_resume")
        assert runs(harness).waits_for_model(PROJECT, SESSION)
        original = names(harness)[0]
        with service.stores.projects.control.write() as tx:
            tx.sql.execute("DELETE FROM research_blueprints WHERE work=?", (original,))
        works = WorkRecords(service.stores.projects.control)
        assert works.request(PROJECT, SESSION) is not None  # the user's Resume

        async def refused() -> bool:
            await service.tick()
            return not service.active and not works.queued()

        await eventually(refused, timeout=60)
        (held,) = runs(harness).messages(PROJECT, SESSION)
        assert (held.state, held.release) == ("held", "stops_research")
        assert not runs(harness).waits_for_model(PROJECT, SESSION)
        assert len(harness.gateway.main) == 1  # the refused Resume called no model
        runs(harness).send_again(PROJECT, SESSION, "m-1")
        assert works.get(PROJECT, SESSION, original).state == "stopped"
        assert works.request(PROJECT, SESSION) is None  # nothing left to resume
        service.waiting_until.clear()  # the refused Resume's backoff passes
        await ran(service)
        assert states(harness) == {"m-1": "delivered"}
        assert len(harness.gateway.main) == 2
        await service.close()


@pytest.mark.parametrize("action", ["send_again", "discard"])
async def test_a_message_settled_from_research_resume_leaves_is_not_asked_again(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """H1 of the review, end to end: m-1's research is not what the session's Resume
    continues next, since a newer tree failed too, so m-1 offers Send again and Discard,
    either of which stops that research. Sent again, a fresh run answers it once; the
    newer tree's Resume answers m-2; and no research is left whose Resume would give m-1
    to the model again."""

    async def nothing(self: RunService) -> None:
        return None

    # The user's steps alone: automatic recovery would take the newest tree by itself.
    monkeypatch.setattr(RunService, "auto_recovery_tick", nothing)
    post(harness, "m-1", "The original question.")
    script = [Reply(status=500), Reply(status=500)]  # m-1's run fails, then m-2's
    if action == "send_again":
        script.append(Reply("Answered the original question."))
    script.append(Reply("Answered the second question."))  # the newer tree's Resume
    async with serving(harness, *script, serve=False) as service:
        for message_id, text in (("m-1", None), ("m-2", "A second question.")):
            if text is not None:
                post(harness, message_id, text)
            await ran(service)
            await service.tick()  # lets the failed run go, and holds what it was offered
            service.waiting_until.clear()  # its failure backoff passes
        older, newer = names(harness)
        releases = {m.message_id: m.release for m in runs(harness).messages(PROJECT, SESSION)}
        assert releases == {"m-1": "stops_research", "m-2": "tree_resume"}
        getattr(runs(harness), action)(PROJECT, SESSION, "m-1")
        works = WorkRecords(service.stores.projects.control)
        assert works.get(PROJECT, SESSION, older).state == "stopped"
        if action == "send_again":
            await ran(service)  # a fresh run, for m-1 alone
            assert states(harness) == {"m-1": "delivered", "m-2": "held"}
        assert works.request(PROJECT, SESSION) is not None  # the newer tree's Resume

        async def resumed() -> bool:
            await service.tick()
            return not service.active and not works.queued()

        await eventually(resumed, timeout=60)
        assert works.get(PROJECT, SESSION, newer).state == "completed"
        assert works.request(PROJECT, SESSION) is None  # nothing left to resume
        expected = {"send_again": "delivered", "discard": "refused"}[action]
        assert states(harness) == {"m-1": expected, "m-2": "delivered"}
        assert len(harness.gateway.main) == len(script)
        await service.close()


async def test_a_message_its_stopped_run_still_holds_waits_for_that_run_to_end(
    harness: Harness,
) -> None:
    """H1 of the third round's review, for messages: after Stop, the stopped run holds the
    session's lease until it ends, and may still answer what it was offered. Send again and
    Discard refuse the message until then (409 ``running``); then it is the user's."""
    post(harness, "m-1", "The original question.")
    gate = Gate()
    script = (Reply("Never sent.", before=gate), Reply("Answered it."))
    async with serving(harness, *script, serve=False) as service:
        await service.tick()
        await asyncio.wait_for(gate.entered.wait(), 20)
        first = service.active[PROJECT, SESSION].task
        assert first is not None
        WorkRecords(service.stores.projects.control).stop_session(PROJECT, SESSION)
        (held,) = runs(harness).messages(PROJECT, SESSION)
        assert (held.state, held.reason, held.release) == ("held", USER_STOP, "send_again")
        for settle in (runs(harness).send_again, runs(harness).discard):
            with pytest.raises(ControlError) as refused:
                settle(PROJECT, SESSION, "m-1")
            assert refused.value.details == {"reason": "running"}
        await service.tick()  # sees the Stop: the run is cancelled at once
        await first
        gate.release.set()
        await service.tick()  # lets the stopped run go
        assert runs(harness).send_again(PROJECT, SESSION, "m-1").state == "queued"
        await ran(service)
        assert states(harness) == {"m-1": "delivered"}
        await service.close()


async def test_after_stop_a_message_the_run_had_not_taken_is_answered_on_its_own(
    harness: Harness,
) -> None:
    """L2 of the third round's review, which the owner decided on 2026-12-15: a message the
    user writes while a run works, which that run has not taken (it waits in a model call),
    is not held by the user's Stop. It stays queued, and a run of its own answers it after
    the Stop; what the stopped run was offered stays held."""
    post(harness, "m-1", "Start the long computation.")
    gate = Gate()
    script = (Reply("Never sent.", before=gate), Reply("Answered m-2 after the Stop."))
    async with serving(harness, *script, serve=False) as service:
        await service.tick()
        await asyncio.wait_for(gate.entered.wait(), 20)
        first = service.active[PROJECT, SESSION].task
        assert first is not None
        post(harness, "m-2", "Also run it for n = 10^6.")
        stopped = WorkRecords(service.stores.projects.control).stop_session(PROJECT, SESSION)
        assert stopped.held == 1  # m-1 alone, which the run was offered
        assert states(harness) == {"m-1": "held", "m-2": "queued"}
        await service.tick()  # sees the Stop: the run is cancelled
        await first
        gate.release.set()
        await ran(service)  # lets the stopped run go, and starts one for m-2
        _, second = names(harness)
        assert delivered_by(harness) == {"m-1": None, "m-2": second}
        assert states(harness) == {"m-1": "held", "m-2": "delivered"}
        assert len(harness.gateway.main) == 2
        await service.close()


async def stopped_first_run(service: RunService, gate: Gate) -> None:
    """The first run waits in its model call, and the user's Stop ends it there."""
    await service.tick()
    await asyncio.wait_for(gate.entered.wait(), 20)
    first = service.active[PROJECT, SESSION].task
    assert first is not None
    stopped = WorkRecords(service.stores.projects.control).stop_session(PROJECT, SESSION)
    assert stopped.cancelled is not None
    await service.tick()  # sees the Stop: the run is cancelled at once
    await first
    gate.release.set()
    await service.tick()  # lets the stopped run go


async def test_after_stop_a_new_message_is_answered_alone_until_resume(
    harness: Harness,
) -> None:
    """RS-11 and the owner's decision of 2026-12-15: Stop really stops. What the stopped
    run was offered stays held for the user, as unfinished work's does: a message written
    after the Stop is answered on its own, and the stopped message is not sent with it as
    one to finish ("Answer it now"). The session's Resume, as no unfinished research waits
    for one, sends it again, once; the stopped tree stays stopped."""
    post(harness, "m-1", "The original question.")
    gate = Gate()
    script = (
        Reply("Never sent.", before=gate),  # the first run's call, which the Stop cuts off
        Reply("Answered the fresh question."),  # the run for m-2
        Reply("Answered the original question."),  # the run the Resume starts for m-1
    )
    async with serving(harness, *script, serve=False) as service:
        await stopped_first_run(service, gate)
        (held,) = runs(harness).messages(PROJECT, SESSION)
        assert (held.state, held.reason, held.release) == ("held", "user_stop", "send_again")
        post(harness, "m-2", "A fresh question.")
        await ran(service)  # a run for m-2 alone
        assert states(harness) == {"m-1": "held", "m-2": "delivered"}
        _, fresh = harness.gateway.main
        assert user_text(fresh[-1]) == "A fresh question."
        assert not any(REDELIVERED.text in str(m["content"]) for m in fresh)
        works = WorkRecords(service.stores.projects.control)
        assert works.request(PROJECT, SESSION) is None  # no tree to resume: it stays stopped
        assert runs(harness).resume(PROJECT, SESSION) == 1  # the workspace's Resume, then
        await ran(service)
        first, second, third = names(harness)
        assert delivered_by(harness) == {"m-1": third, "m-2": second}
        assert works.get(PROJECT, SESSION, first).state == "stopped"
        assert len(harness.gateway.main) == 3
        await service.close()


async def test_a_message_sent_again_reaches_a_run_as_the_users_own_once(
    harness: Harness,
) -> None:
    """A held message that no Resume would send now, as a Stop's, offers Send again: it is
    queued once more as fresh input, and a run receives it as the user's own words, not as
    one an earlier run left to finish ("Answer it now"). It is delivered once; asking again
    changes nothing."""
    post(harness, "m-1", "The original question.")
    gate = Gate()
    script = (Reply("Never sent.", before=gate), Reply("Answered it."))
    async with serving(harness, *script, serve=False) as service:
        await stopped_first_run(service, gate)
        state = runs(harness)
        resent = state.send_again(PROJECT, SESSION, "m-1")
        assert (resent.state, resent.reason, resent.offered) == ("queued", "sent_again", None)
        assert state.send_again(PROJECT, SESSION, "m-1") == resent  # a retried request
        await ran(service)
        _, again = harness.gateway.main
        assert user_text(again[-1]) == "The original question."
        assert not any(REDELIVERED.text in str(m["content"]) for m in again)
        assert delivered_by(harness) == {"m-1": names(harness)[-1]}
        assert len(harness.gateway.main) == 2
        await service.close()


async def test_sigterm_stops_serve_and_its_run_ends_interrupted(harness: Harness) -> None:
    token, key = harness.tmp / "worker.token", harness.tmp / "gateway.key"
    token.write_text(TOKEN)
    key.write_text(API_KEY)
    gate = Gate()
    harness.gateway.script = [Reply("never", before=gate)]
    post(harness, "m-1", "Take your time.")
    process = await asyncio.create_subprocess_exec(
        str(Path(sys.executable).parent / "sandbox-science-harness"),
        "serve", "--worker", harness.worker.url, "--token-file", str(token),
        "--state-dir", str(harness.state), "--allow-unisolated",
        "--model-url", harness.gateway.url, "--api-key-file", str(key), "--poll", "0.05",
        stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    try:
        await asyncio.wait_for(gate.entered.wait(), 30)
        lease = runs(harness).lease(PROJECT, SESSION)
        assert lease is not None
        process.send_signal(signal.SIGTERM)
        _, stderr = await asyncio.wait_for(process.communicate(), 20)
    finally:
        gate.release.set()
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 0, stderr.decode()[-500:]
    stopped = [
        e.data for e in runs(harness).events(PROJECT, SESSION, lease.run) if e.kind == "stopped"
    ]
    assert [data["stopped"] for data in stopped] == ["interrupted"]
    assert runs(harness).lease(PROJECT, SESSION) is None
    assert states(harness) == {"m-1": "held"}


async def test_a_killed_service_leaves_a_run_the_next_one_ends_interrupted(
    harness: Harness,
) -> None:
    """RS-12: the process dies without cleaning up; the next service finds its lease."""
    token, key = harness.tmp / "worker.token", harness.tmp / "gateway.key"
    token.write_text(TOKEN)
    key.write_text(API_KEY)
    gate = Gate()
    harness.gateway.script = [Reply("never", before=gate)]
    post(harness, "m-1", "Are you there?")
    process = await asyncio.create_subprocess_exec(
        str(Path(sys.executable).parent / "sandbox-science-harness"),
        "serve", "--worker", harness.worker.url, "--token-file", str(token),
        "--state-dir", str(harness.state), "--allow-unisolated",
        "--model-url", harness.gateway.url, "--api-key-file", str(key), "--poll", "0.05",
        stderr=asyncio.subprocess.DEVNULL,
    )  # fmt: skip
    try:
        await asyncio.wait_for(gate.entered.wait(), 30)
        lease = runs(harness).lease(PROJECT, SESSION)
        assert lease is not None
    finally:
        process.kill()
        await process.wait()
        gate.release.set()
    # Advance the replacement's wall clock past the dead lease. Fresh runs keep
    # the normal lease instead of depending on sub-second scheduling under load.
    clock = Suspended()
    clock.offset = 120.0
    async with serving(harness, Reply("Yes."), clock=clock):
        await eventually(lambda: runs(harness).ended(PROJECT, SESSION, lease.run), timeout=10)
        await eventually(lambda: states(harness) == {"m-1": "held"})
        runs(harness).post(PROJECT, SESSION, "m-2", "Hello again.", author="user")
        (record,) = await ended(harness)
    assert record.delivered["messages"] == ["m-2"]
    assert states(harness) == {"m-1": "held", "m-2": "delivered"}
    # Fresh input does not replay the old unresolved model intent.
    projects = ProjectStore(harness.state)
    try:
        old = WorkRecords(projects.control).get(PROJECT, SESSION, lease.run)
        assert old.state == "paused"
    finally:
        projects.close()


async def test_a_service_run_holds_the_session_against_the_command_line(
    harness: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fixture 5 against a real active run."""
    gate = Gate()
    post(harness, "m-1", "Busy?")
    async with serving(harness, Reply("Not any more.", before=gate)):
        await asyncio.wait_for(gate.entered.wait(), 20)
        token, key = harness.tmp / "worker.token", harness.tmp / "gateway.key"
        token.write_text(TOKEN)
        key.write_text(API_KEY)
        argv = [
            "run", "--worker", harness.worker.url, "--token-file", str(token),
            "--project", PROJECT, "--session", SESSION, "--state-dir", str(harness.state),
            "--allow-unisolated", "--model-url", harness.gateway.url, "--api-key-file",
            str(key), "--model", "main", "--run-id", "cli-run", "From the command line.",
        ]  # fmt: skip
        assert await asyncio.to_thread(cli.main, argv) == 1
        assert "has a run in progress" in capsys.readouterr().err
        gate.release.set()
        (record,) = await ended(harness)
    assert record.final_text == "Not any more."
    assert len(harness.gateway.main) == 1


async def test_a_crash_after_the_save_is_acknowledged_from_the_record(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_deliver, original_append = RunState.deliver, RunState.append

    def crash(*args: Any, **kwargs: Any) -> None:
        raise SystemError("the process dies after the record is saved")

    def no_stopped(self: RunState, *args: Any, **kwargs: Any) -> int:
        if args[3] == "stopped":
            raise SystemError("the process died")
        return original_append(self, *args, **kwargs)

    monkeypatch.setattr(RunState, "deliver", crash)
    monkeypatch.setattr(RunState, "append", no_stopped)

    async def write() -> None:
        post(harness, "m-1", "Mid-run question.")

    await harness.run(
        "run-1", [Reply(calls=[call("plan_read")], before=write), Reply("Answered.")], status=1
    )
    monkeypatch.setattr(RunState, "deliver", original_deliver)
    monkeypatch.setattr(RunState, "append", original_append)
    (name,) = names(harness)
    past = RunState(
        ProjectStore(harness.state).control,
        clock=FakeClock(datetime.now(UTC) - timedelta(minutes=5)),
    )
    past.acquire(PROJECT, SESSION, name, "dead-holder")
    async with serving(harness, Reply("A second answer.")):
        await eventually(lambda: runs(harness).ended(PROJECT, SESSION, name), timeout=10)
        await asyncio.sleep(0.3)
    stopped = [e.data for e in runs(harness).events(PROJECT, SESSION, name) if e.kind == "stopped"]
    assert stopped[-1]["record"] == name
    assert stopped[-1]["stopped"] == "answered"
    assert states(harness)["m-1"] == "delivered"
    assert len(names(harness)) == 1  # nothing was left to answer


PAUSED, STOPPED = "20261215T000000000000Z-paused", "20261215T000001000000Z-stopped"
"""Two roots of research: one whose process died, so its work waits for Resume, and one
the user stopped."""


class Holds:
    """A session's store, whose root runs of research work were offered its messages."""

    def __init__(self, tmp_path: Path) -> None:
        self.projects = ProjectStore(tmp_path)
        self.projects.create("p", "minimal", "sha256:" + "a" * 64)
        self.projects.open_session("p", "s", dedicated=False)
        self.state = RunState(self.projects.control)
        self.works = WorkRecords(self.projects.control)

    def post(self, *message_ids: str) -> None:
        for message_id in message_ids:
            self.state.post("p", "s", message_id, f"Text of {message_id}.", author="user")

    def offered(self, run: str, *message_ids: str) -> None:
        """``run`` starts a root of research work, and is offered ``message_ids``."""
        self.works.admit("p", "s", run)
        self.state.acquire("p", "s", run, f"holder-{run}")
        self.state.offer("p", "s", list(message_ids), run)
        self.state.release("p", "s", f"holder-{run}")

    def paused(self, run: str, *message_ids: str, reason: str | None = None) -> None:
        """``run``'s research is offered ``message_ids``, then its process dies: its work
        waits for Resume, with what it was offered held."""
        self.post(*message_ids)
        self.offered(run, *message_ids)
        self.works.interrupt_run("p", "s", run)
        self.state.hold("p", "s", list(message_ids), reason)

    def roots(self) -> None:
        """``m-paused`` offered to ``PAUSED``'s unfinished work, ``m-stopped`` to
        ``STOPPED``'s stopped work, both held as their ends hold them."""
        self.paused(PAUSED, "m-paused")
        self.post("m-stopped")
        self.offered(STOPPED, "m-stopped")
        self.works.stop_session("p", "s")  # the user's Stop: the newer tree stops

    def claim(self, request: str, run: str = "20261215T000009000000Z-resumed") -> None:
        """The session's Resume claims ``request`` under a lease of its own."""
        self.state.acquire("p", "s", run, "holder-resumed")
        self.works.claim("p", "s", request, lease_run=run)
        self.state.release("p", "s", "holder-resumed")

    def held(self) -> dict[str, tuple[str, str | None, str | None]]:
        return {m.message_id: (m.state, m.reason, m.release) for m in self.state.messages("p", "s")}

    def states(self) -> dict[str, str]:
        return {m.message_id: m.state for m in self.state.messages("p", "s")}


def test_a_new_message_sends_no_held_input(tmp_path: Path) -> None:
    """RS-11, RS-12 and the owner's decisions of 2026-12-15: a new message sends no held
    input, whatever holds it: unfinished or stopped research, a research-state hold, a hold
    no research work was offered, or a message a response consumed, which reconciliation
    delivers. The claim of its tree's Resume queues unfinished work's; the session's Resume,
    where no tree waits for one, the rest."""
    holds = Holds(tmp_path)
    holds.roots()
    holds.post("m-legacy", "m-research", "m-consumed")
    holds.state.hold("p", "s", ["m-legacy", "m-consumed"])
    holds.state.hold("p", "s", ["m-research"], RESEARCH_STATE)
    Archive(holds.projects.control).append(
        "p",
        "s",
        "20261215T000002000000Z-consumed",
        Entry("assistant", "assistant", "Answered m-consumed."),
        model_usage=AnsweredUsage(
            ordinal=1, observed_at=datetime.now(UTC), usage=ModelUsage(cost=0)
        ),
        consumed={"messages": {"m-consumed"}},
    )
    assert holds.held() == {
        "m-paused": ("held", None, "tree_resume"),
        "m-stopped": ("held", USER_STOP, "send_again"),
        "m-legacy": ("held", None, "send_again"),
        "m-research": ("held", RESEARCH_STATE, "send_again"),
        "m-consumed": ("held", None, None),
    }
    holds.post("m-fresh")
    assert holds.states() == {
        "m-paused": "held",
        "m-stopped": "held",
        "m-legacy": "held",
        "m-research": "held",
        "m-consumed": "held",
        "m-fresh": "queued",
    }
    holds.state.reconcile_inputs("p", "s")
    assert holds.states()["m-consumed"] == "delivered"
    # The session's Resume where no tree waits to be claimed: all but unfinished work's.
    assert holds.state.resume("p", "s") == 3
    assert {holds.states()[m] for m in ("m-stopped", "m-legacy", "m-research")} == {"queued"}
    request = holds.works.request("p", "s")
    assert request is not None
    holds.claim(request)
    assert holds.states()["m-paused"] == "queued"  # its tree's Resume claimed it
    holds.projects.close()


def test_say_and_post_if_send_no_held_input_either(tmp_path: Path) -> None:
    """``say``, the chat's own write, and ``post_if``, the platform's, queue a message as
    ``post`` does, and send no held input with it."""
    holds = Holds(tmp_path)
    holds.roots()
    holds.post("m-legacy")
    holds.state.hold("p", "s", ["m-legacy"])
    holds.state.say("p", "s", "m-said", "Hello.", author="user", answers=None)
    assert holds.state.post_if(
        "p", "s", "m-platform", "Go on.", author="research-supervisor", eligible=lambda _: True
    )
    assert holds.states() == {
        "m-paused": "held",
        "m-stopped": "held",
        "m-legacy": "held",
        "m-said": "queued",
        "m-platform": "queued",
    }
    holds.projects.close()


def test_send_again_and_discard_settle_a_hold_no_resume_would_send(tmp_path: Path) -> None:
    """A held message the session's Resume would not send now can be sent again, as fresh
    input no longer attached to its work, or discarded; one the Resume sends cannot, nor a
    message that is not held, nor one a response consumed, which is delivered instead.
    Asked again, each answers as it is."""
    holds = Holds(tmp_path)
    holds.roots()
    holds.post("m-legacy", "m-queued", "m-consumed")
    holds.state.hold("p", "s", ["m-legacy", "m-consumed"])
    Archive(holds.projects.control).append(
        "p",
        "s",
        "20261215T000002000000Z-consumed",
        Entry("assistant", "assistant", "Answered m-consumed."),
        model_usage=AnsweredUsage(
            ordinal=1, observed_at=datetime.now(UTC), usage=ModelUsage(cost=0)
        ),
        consumed={"messages": {"m-consumed"}},
    )
    for settle in (holds.state.send_again, holds.state.discard):
        with pytest.raises(ControlError) as refused:
            settle("p", "s", "m-paused")
        assert (refused.value.kind, refused.value.details) == (
            "conflict",
            {"reason": "tree_resume"},
        )
        with pytest.raises(ControlError) as queued:
            settle("p", "s", "m-queued")
        assert queued.value.details == {"reason": "queued"}
        with pytest.raises(ControlError) as consumed:
            settle("p", "s", "m-consumed")
        assert consumed.value.details == {"reason": "delivered"}
        with pytest.raises(ControlError) as missing:
            settle("p", "s", "m-none")
        assert missing.value.kind == "not_found"
    resent = holds.state.send_again("p", "s", "m-stopped")
    assert (resent.state, resent.reason, resent.offered, resent.release) == (
        "queued",
        SENT_AGAIN,
        None,
        None,
    )
    assert holds.state.send_again("p", "s", "m-stopped") == resent
    holds.state.reconcile_inputs("p", "s")
    assert holds.states()["m-stopped"] == "queued"  # fresh input, held by nothing
    dropped = holds.state.discard("p", "s", "m-legacy")
    assert (dropped.state, dropped.reason) == ("refused", DISCARDED)
    assert holds.state.discard("p", "s", "m-legacy") == dropped
    holds.projects.close()


@pytest.mark.parametrize("action", ["send_again", "discard"])
def test_a_message_a_response_consumed_is_never_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """L4 of the review: a held message a response consumed has no release, and Send again
    and Discard refuse it, even where its receipt came after the reconciliation they run
    first: it is delivered, never queued again."""
    holds = Holds(tmp_path)
    holds.roots()
    Archive(holds.projects.control).append(
        "p",
        "s",
        "20261215T000002000000Z-consumed",
        Entry("assistant", "assistant", "Answered m-stopped."),
        model_usage=AnsweredUsage(
            ordinal=1, observed_at=datetime.now(UTC), usage=ModelUsage(cost=0)
        ),
        consumed={"messages": {"m-stopped"}},
    )
    monkeypatch.setattr(holds.state, "reconcile_inputs", lambda project, session: None)
    with pytest.raises(ControlError) as refused:
        getattr(holds.state, action)("p", "s", "m-stopped")
    assert refused.value.details == {"reason": "delivered"}
    assert holds.held()["m-stopped"] == ("held", USER_STOP, None)
    holds.projects.close()


@pytest.mark.parametrize("action", ["send_again", "discard"])
def test_settling_a_message_whose_research_resume_would_not_continue_stops_it(
    tmp_path: Path, action: str
) -> None:
    """H1 of the review: a held message whose unfinished research the session's Resume
    would not continue now (a newer tree comes first) is the user's to send again or
    discard, which stops that research in the same write: no later Resume asks it again."""
    holds = Holds(tmp_path)
    older, newer = PAUSED, "20261215T000003000000Z-newer"
    holds.paused(older, "m-older")
    holds.paused(newer, "m-newer")
    assert holds.held()["m-older"][2] == "stops_research"
    settled = getattr(holds.state, action)("p", "s", "m-older")
    assert settled.state == ("queued" if action == "send_again" else "refused")
    assert holds.works.get("p", "s", older).state == "stopped"
    assert holds.works.get("p", "s", newer).state == "paused"
    with pytest.raises(ControlError):
        holds.works.request("p", "s", older)  # a stopped root is never resumed
    request = holds.works.request("p", "s")
    assert request is not None
    assert holds.works.queued() == [("p", "s", request, newer)]
    holds.projects.close()


def test_a_hold_names_resume_where_the_sessions_resume_would_send_it(tmp_path: Path) -> None:
    """``tree_resume`` holds what the session's Resume would send now: the input of the
    root it continues next, unless a Resume of that tree was refused for good. A Resume a
    process loss interrupted, or the model service's outage, leaves it: the next Resume
    claims the tree again. An older tree's input, which a newer tree's Resume leaves, is
    the user's to send again, which stops that research."""
    holds = Holds(tmp_path)
    older, newer = PAUSED, "20261215T000003000000Z-newer"
    holds.paused(older, "m-older")
    holds.paused(newer, "m-newer")
    releases = {m.message_id: m.release for m in holds.state.messages("p", "s")}
    assert releases == {"m-older": "stops_research", "m-newer": "tree_resume"}
    request = holds.works.request("p", "s")
    assert request is not None
    lease = "20261215T000009000000Z-lost"
    holds.state.acquire("p", "s", lease, "holder-lost")
    holds.works.claim("p", "s", request, lease_run=lease)
    holds.works.interrupt_run("p", "s", lease)  # the Resume's process is lost
    holds.state.release("p", "s", "holder-lost")
    holds.state.reconcile_inputs("p", "s")
    assert holds.held()["m-newer"] == ("held", "interrupted", "tree_resume")
    holds.works.block("p", "s", newer, f"{UNAVAILABLE}: the gateway is down")
    assert holds.held()["m-newer"][2] == "tree_resume"
    assert holds.state.waits_for_model("p", "s")
    holds.works.block("p", "s", newer, f"{UNRESUMABLE}: work has no durable recovery blueprint")
    assert holds.held()["m-newer"][2] == "stops_research"
    holds.projects.close()


def test_stop_ends_every_wait_for_the_model_and_holds_what_waited(tmp_path: Path) -> None:
    """M1 and L1 of the review: the user's Stop ends every wait for the model service in
    the session, stopping each tree that waits, and holds what the user wrote meanwhile,
    which no run was offered: Stop releases nothing by itself. Before it, such a message
    can be discarded (L3)."""
    holds = Holds(tmp_path)
    older, newer = PAUSED, "20261215T000003000000Z-newer"
    for run, message_id in ((older, "m-older"), (newer, "m-newer")):
        holds.paused(run, message_id, reason=UNAVAILABLE)
        holds.works.block("p", "s", run, f"{UNAVAILABLE}: the gateway cannot connect")
    holds.post("m-written", "m-dropped")
    assert holds.state.waits_for_model("p", "s")
    dropped = holds.state.discard("p", "s", "m-dropped")
    assert (dropped.state, dropped.reason) == ("refused", DISCARDED)
    stopped = holds.works.stop_session("p", "s")
    assert (stopped.stopped, stopped.held) == (2, 1)
    assert not holds.state.waits_for_model("p", "s")
    assert holds.held() == {
        "m-older": ("held", UNAVAILABLE, "send_again"),
        "m-newer": ("held", UNAVAILABLE, "send_again"),
        "m-written": ("held", USER_STOP, "send_again"),
        "m-dropped": ("refused", DISCARDED, None),
    }
    holds.post("m-late")
    with pytest.raises(ControlError) as late:  # no wait now: a queued message is sent
        holds.state.discard("p", "s", "m-late")
    assert late.value.details == {"reason": "queued"}
    holds.projects.close()


def test_a_childs_refusal_for_good_leaves_its_roots_input_to_the_resume(tmp_path: Path) -> None:
    """M1 of the third round's review: a Resume refused for good for a delegated child
    (say, a lost worker operation) does not take the root's input from the session's
    Resume, which still claims the tree, continues its root and sends that input."""
    holds = Holds(tmp_path)
    root, child = PAUSED, "20261215T000000500000Z-child"
    holds.post("m-1")
    holds.works.admit("p", "s", root)
    holds.works.admit("p", "s", child, parent=root)
    holds.state.acquire("p", "s", root, "holder-root")
    holds.state.offer("p", "s", ["m-1"], root)
    holds.state.release("p", "s", "holder-root")
    holds.works.block("p", "s", child, f"{UNRESUMABLE}: lost_operation: worker cannot tell")
    holds.works.interrupt_run("p", "s", root)
    holds.state.hold("p", "s", ["m-1"], "interrupted")
    assert holds.held()["m-1"] == ("held", "interrupted", "tree_resume")
    request = holds.works.request("p", "s")
    assert request is not None
    holds.claim(request)
    assert holds.states() == {"m-1": "queued"}
    holds.projects.close()


def test_the_sessions_stop_leaves_older_research_a_resume_could_continue(
    tmp_path: Path,
) -> None:
    """M1 of the fourth round's review: older research whose latest Resume ended blocked
    for a cause a Resume can get past, as an automatic Resume a new user message made void,
    is not stopped by the user's Stop of the run that works now: the user's own Resume
    still continues it. Only research no Resume continues (its root refused for good) is
    stopped with the session's research."""
    holds = Holds(tmp_path)
    older, newer = PAUSED, "20261215T000003000000Z-newer"
    holds.paused(older, "m-older")
    request = holds.works.request("p", "s", older)  # automatic recovery's Resume
    assert request is not None
    holds.works.reject_queued(
        "p", "s", request, "automatic Resume invalidated by a new user message"
    )
    holds.post("m-new")
    holds.works.admit("p", "s", newer)  # the run the new message starts
    holds.state.acquire("p", "s", newer, "holder-newer")
    holds.state.offer("p", "s", ["m-new"], newer)
    stopped = holds.works.stop_session("p", "s")  # the user stops the run that works now
    assert stopped.cancelled == newer
    assert holds.works.get("p", "s", newer).state == "stopped"
    assert holds.works.get("p", "s", older).state == "paused"
    holds.state.release("p", "s", "holder-newer")
    assert holds.works.request("p", "s", older) is not None  # the user's Resume continues it
    holds.projects.close()


def test_the_sessions_stop_stops_research_no_resume_continues(tmp_path: Path) -> None:
    """M1 of the fourth round's review: research whose root a Resume was refused for good
    has no other way out, and the session's Stop stops it with the rest; its input is then
    the user's to send again."""
    holds = Holds(tmp_path)
    older, newer = PAUSED, "20261215T000003000000Z-newer"
    holds.paused(older, "m-older")
    holds.works.block("p", "s", older, f"{UNRESUMABLE}: work has no durable recovery blueprint")
    holds.paused(newer, "m-newer")
    assert holds.works.stop_session("p", "s").stopped == 2
    assert holds.works.get("p", "s", older).state == "stopped"
    assert holds.held()["m-older"] == ("held", None, "send_again")
    holds.projects.close()


def test_stopping_one_research_stops_it_alone(tmp_path: Path) -> None:
    """M1 of the fourth round's review: the recovery card's Stop this research stops the
    research it shows alone, once its latest Resume failed: its works, a queued Resume of
    it, and the queued input its runs were offered, held as Stop holds it. No run is
    cancelled, and other research is left as it is; while a run of it holds the session's
    lease, it is refused (``running``), and the refusal says where to stop that run."""
    holds = Holds(tmp_path)
    older, newer = PAUSED, "20261215T000003000000Z-newer"
    holds.paused(older, "m-older")
    holds.paused(newer, "m-newer")
    request = holds.works.request("p", "s", older)  # the user resumes the older research
    assert request is not None
    holds.works.reject_queued("p", "s", request, "ValidationError: the saved inputs changed")
    holds.post("m-queued")
    holds.state.acquire("p", "s", older, "holder-again")
    holds.state.offer("p", "s", ["m-queued"], older)  # input its run was offered, queued
    holds.state.release("p", "s", "holder-again")
    with pytest.raises(ControlError) as missing:
        holds.works.stop_research("p", "s", "20261215T000009000000Z-none", lease_seconds=60)
    assert missing.value.kind == "not_found"
    stopped = holds.works.stop_research("p", "s", older, lease_seconds=60)
    assert (stopped.cancelled, stopped.stopped, stopped.held) == (None, 1, 1)
    assert holds.works.get("p", "s", older).state == "stopped"
    assert holds.works.get("p", "s", newer).state == "paused"
    assert holds.held()["m-queued"] == ("held", USER_STOP, "send_again")
    # A research a run of which holds the session's lease is stopped where that run runs.
    live = "20261215T000005000000Z-live"
    holds.works.admit("p", "s", live)
    holds.state.acquire("p", "s", live, "holder-live")
    with pytest.raises(ControlError) as refused:
        holds.works.stop_research("p", "s", live, lease_seconds=60)
    assert refused.value.details == {"reason": "running"}
    assert "Ctrl-C" in refused.value.message  # where to stop that run
    assert holds.works.get("p", "s", live).state == "running"
    holds.projects.close()


def test_a_readers_clock_does_not_decide_whether_research_runs(tmp_path: Path) -> None:
    """L1 of the fourth round's review: whether a run of research holds the session's lease
    compares the lease's renewal with the run service's heartbeat, as the service compares
    them when it reaps a dead lease. A reader's clock decides only past ``stale_after``
    (ten minutes), far beyond any skew: a reader five minutes ahead, or any time behind,
    still sees the live tree as live; a heartbeat a lease after the last renewal makes it
    dead, whatever the reader's clock."""
    holds = Holds(tmp_path)
    older, live = PAUSED, "20261215T000003000000Z-live"
    holds.paused(older, "m-older")
    holds.post("m-live")
    holds.works.admit("p", "s", live)
    holds.state.acquire("p", "s", live, "holder-live")
    holds.state.offer("p", "s", ["m-live"], live)
    holds.state.hold("p", "s", ["m-live"])  # as a stopping run's hook holds it
    now = datetime.now(UTC)
    for skew in (timedelta(minutes=5), -timedelta(hours=6)):
        reader = RunState(holds.projects.control, clock=FakeClock(now + skew))
        with pytest.raises(ControlError) as refused:
            reader.discard("p", "s", "m-live")
        assert refused.value.details == {"reason": "running"}
    service = RunState(holds.projects.control, clock=FakeClock(now + timedelta(seconds=61)))
    service.beat("the-service")  # the service has seen the lease go a lease unrenewed
    behind = RunState(holds.projects.control, clock=FakeClock(now - timedelta(hours=6)))
    assert behind.discard("p", "s", "m-live").state == "refused"
    holds.projects.close()


def test_a_lease_a_dead_run_left_while_no_service_runs_ends(tmp_path: Path) -> None:
    """L1 of the fifth round's review: while no run service beats, no heartbeat ends a
    lease a run left when it died with the service. Until ``stale_after`` (ten minutes)
    has passed since its last renewal, Send again is refused, saying that the service is
    not running and when the lease is over; after that, by the reader's own clock, the
    lease is over, and the message is the user's."""
    holds = Holds(tmp_path)
    run = PAUSED
    holds.post("m-1")
    holds.works.admit("p", "s", run)
    holds.state.acquire("p", "s", run, "holder-dead")
    holds.state.offer("p", "s", ["m-1"], run)
    holds.works.stop_session("p", "s")  # the user's Stop holds m-1; the run dies with it
    now = datetime.now(UTC)
    soon = RunState(holds.projects.control, clock=FakeClock(now + timedelta(minutes=5)))
    with pytest.raises(ControlError) as refused:
        soon.send_again("p", "s", "m-1")
    assert refused.value.details == {"reason": "running"}
    assert "run service is not running" in refused.value.message
    assert "10 minutes" in refused.value.message
    # A run that renews its lease while a service runs: the other words.
    soon.renew("p", "s", "holder-dead")
    soon.beat("a-service")
    with pytest.raises(ControlError) as working:
        soon.send_again("p", "s", "m-1")
    assert "is still working" in working.value.message
    with holds.projects.control.write() as tx:
        tx.sql.execute("DELETE FROM service_heartbeat")  # the service dies with the run
    later = RunState(holds.projects.control, clock=FakeClock(now + timedelta(minutes=16)))
    assert later.send_again("p", "s", "m-1").state == "queued"
    holds.projects.close()


def test_stopping_research_that_holds_input_needs_no_failed_resume(tmp_path: Path) -> None:
    """L3 of the fifth round's review: paused research that holds what the user wrote, for
    its own Resume (``tree_resume``), can be stopped alone without a paid Resume first; its
    input is then the user's to send again or discard."""
    holds = Holds(tmp_path)
    holds.paused(PAUSED, "m-1")
    assert holds.held()["m-1"] == ("held", None, "tree_resume")
    stopped = holds.works.stop_research("p", "s", PAUSED, lease_seconds=60)
    assert stopped.stopped == 1
    assert holds.works.get("p", "s", PAUSED).state == "stopped"
    assert holds.held()["m-1"] == ("held", None, "send_again")
    holds.projects.close()


def test_a_changed_prerequisite_lifts_only_research_state_holds_no_work_was_offered(
    tmp_path: Path,
) -> None:
    """CM-45: when the session's decisions change, input held for the research state that
    no research work was offered is queued again; what durable work was offered stays held
    for the user, with the reason its work gives it: ``user_stop`` for a stopped tree's."""
    holds = Holds(tmp_path)
    holds.roots()
    holds.post("m-unseen")
    holds.state.hold("p", "s", ["m-unseen"])
    with holds.projects.control.write() as tx:
        tx.sql.execute("UPDATE session_messages SET reason=? WHERE state='held'", (RESEARCH_STATE,))
    assert holds.state.lift("p", "s", RESEARCH_STATE) == 1
    assert holds.held() == {
        "m-paused": ("held", "interrupted", "tree_resume"),
        "m-stopped": ("held", USER_STOP, "send_again"),
        "m-unseen": ("queued", None, None),
    }
    holds.projects.close()


async def test_a_service_that_loses_the_session_logs_one_line(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    real = harness_admit

    async def admit(*args: Any, **kwargs: Any) -> Any:
        admitted = await real(*args, **kwargs)
        # Another service takes the session first.
        runs(harness).acquire(PROJECT, SESSION, "other-run", "other-holder")
        return admitted

    def busy_lines() -> list[logging.LogRecord]:
        return [record for record in caplog.records if "is busy" in record.getMessage()]

    monkeypatch.setattr(service_module, "admit", admit)
    post(harness, "m-1", "Who answers?")
    # The test takes the service's looks itself and waits for the line, not for a time:
    # half a second used to pass before a loaded runner's admission did (lane K, -n 4).
    with caplog.at_level(logging.INFO):
        async with serving(harness, Reply("Not this one."), retry=60, serve=False) as service:
            await service.tick()  # starts the run, which finds the session taken
            await eventually(busy_lines, timeout=60, describe="the busy line")
            await eventually(lambda: all(a.task and a.task.done() for a in service.active.values()))
            for _ in range(3):  # later looks wait out the retry: no second run, no line
                await service.tick()
            assert service.active == {}
    busy = busy_lines()
    assert len(busy) == 1
    assert busy[0].exc_info is None
    assert harness.gateway.main == []
    assert not isinstance(busy[0].msg, ControlError)


class Suspended:
    """The system clock with wall time moved on: a suspend, as a lease sees it."""

    def __init__(self) -> None:
        self.offset = 0.0

    def monotonic(self) -> float:
        return time.monotonic()

    def now(self) -> datetime:
        return datetime.now(UTC) + timedelta(seconds=self.offset)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class Looks:
    """The waits of a run's lease loop between its looks at the lease (``session_lease``),
    held until the test lets them pass: which of the run's checks sees a takeover first,
    its lease loop's or its next call's, is then the test's choice, not the machine's."""

    def __init__(self) -> None:
        self.allowed = asyncio.Event()

    async def wait(self, clock: Clock, stopping: asyncio.Event, seconds: float) -> bool:
        if not self.allowed.is_set():
            waits = [asyncio.ensure_future(event.wait()) for event in (self.allowed, stopping)]
            try:
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiting in waits:
                    waiting.cancel()
                await asyncio.gather(*waits, return_exceptions=True)
        return await wait_or_sleep(clock, stopping, seconds)


@pytest.mark.parametrize("first", ["lease", "call"])
async def test_a_run_that_lost_its_session_after_a_suspend_makes_no_effect(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """RS-5, RS-12: after a suspend, another holder may take the session. Whichever of the
    old run's checks sees that first, its lease loop's next look or its next call's, the
    run makes no effect, asks its model nothing more, and stops as a run that lost its
    lease does: ``interrupted``, the cause its work keeps for recovery to read."""
    wall, gate, looks = Suspended(), Gate(), Looks()
    monkeypatch.setattr(chat_module, "wait_or_sleep", looks.wait)
    marker = harness.tmp / "after-the-takeover"
    post(harness, "m-1", "Run a command.")
    async with serving(
        harness,
        Reply(calls=[call("shell", script=f"touch {marker}")], before=gate),
        Reply("Done."),
        lease_seconds=4.0,
        clock=wall,
    ):
        await asyncio.wait_for(gate.entered.wait(), 20)
        other = RunState(ProjectStore(harness.state).control, lease_seconds=4.0, clock=wall)
        lease = other.lease(PROJECT, SESSION)
        assert lease is not None
        wall.offset = 30.0  # the machine slept: by wall time the lease expired
        other.acquire(PROJECT, SESSION, "second-run", "second-holder")
        if first == "lease":
            looks.allowed.set()  # its lease loop looks while its model call still waits
            await eventually(lambda: other.ended(PROJECT, SESSION, lease.run), timeout=30)
        gate.release.set()  # the old run's model call returns, asking for a shell command
        await eventually(lambda: other.ended(PROJECT, SESSION, lease.run), timeout=30)
        stopped = [e.data for e in other.events(PROJECT, SESSION, lease.run) if e.kind == "stopped"]
        work = WorkRecords(ProjectStore(harness.state).control).for_run(PROJECT, SESSION, lease.run)
        other.release(PROJECT, SESSION, "second-holder")
    assert not marker.exists()
    assert len(harness.gateway.main) == 1  # and asked its model nothing more
    assert [(data["stopped"], data["failure"]) for data in stopped] == [("interrupted", None)]
    assert work is not None
    assert work.reason == "interrupted"
    projects = ProjectStore(harness.state)
    try:  # a session another run took is no transient loss: it waits for the user's Resume
        assert interruption(projects.control, PROJECT, SESSION, lease.run) is None
    finally:
        projects.close()


async def test_a_cancel_as_the_run_closes_leaves_its_answer_and_record(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = ArtifactPublisher.aclose

    async def slow_close(self: ArtifactPublisher) -> None:
        state = runs(harness)
        lease = state.lease(PROJECT, SESSION)
        if lease is not None:
            state.cancel(PROJECT, SESSION, lease.run)  # the user cancels as the run closes
        await asyncio.sleep(0.3)
        await original(self)

    monkeypatch.setattr(ArtifactPublisher, "aclose", slow_close)
    post(harness, "m-1", "Quick one.")
    async with serving(harness, Reply("Quick answer.")):
        (record,) = await ended(harness)
    assert (record.stopped, record.final_text) == ("answered", "Quick answer.")
    events = runs(harness).events(PROJECT, SESSION, names(harness)[0])
    assert events[-1].data["stopped"] == "answered"
    assert states(harness) == {"m-1": "delivered"}


async def test_a_run_that_stops_for_its_lost_lease_ends_and_backs_off(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = Gate()
    original = RunState.renew
    stalled = {"on": False}

    def renew(self: RunState, project: str, session: str, holder: str) -> None:
        if stalled["on"]:
            raise ControlError("busy", "the store is held")
        original(self, project, session, holder)

    monkeypatch.setattr(RunState, "renew", renew)
    post(harness, "m-1", "Think.")
    # The run gives up its lease after half its time with no renewal: seconds, so that only
    # the stalled renewals lapse it, not a loaded machine that delays one.
    async with serving(
        harness, Reply("Thought.", before=gate), lease_seconds=4.0, retry=60
    ) as service:
        await asyncio.wait_for(gate.entered.wait(), 20)
        lease = runs(harness).lease(PROJECT, SESSION)
        assert lease is not None
        stalled["on"] = True
        await eventually(lambda: runs(harness).ended(PROJECT, SESSION, lease.run), timeout=20)
        stalled["on"] = False
        gate.release.set()
        # The stopped event is written before the failure is counted.
        await eventually(lambda: service.failures == {(PROJECT, SESSION): 1})
        assert (PROJECT, SESSION) in service.waiting_until
        # The run left its message queued; a look holds it for its interrupted work.
        await reconciled(harness, {"m-1": "held"})
    stopped = [
        e.data for e in runs(harness).events(PROJECT, SESSION, lease.run) if e.kind == "stopped"
    ]
    assert [data["stopped"] for data in stopped] == ["interrupted"]
    assert states(harness) == {"m-1": "held"}
    assert names(harness) == []


LOCKED = "database is locked"
"""SQLite's answer to a connection while another holds the store's lock past its wait."""


@contextlib.asynccontextmanager
async def looking(service: RunService) -> AsyncIterator[asyncio.Task[None]]:
    """``service.serve()`` as a task the test reads: whether it ended, and how."""
    task = asyncio.create_task(service.serve())
    try:
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class FailingLook:
    """Once ``armed``, the service's next look fails with ``error``'s exception: its read
    of the dead leases (``RunState.dead``, which nothing but a look reads) raises it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, error: Callable[[], Exception]) -> None:
        self.armed = False
        self.failed = 0
        """Looks that failed."""
        self.since = 0
        """Looks that read the dead leases since the last that failed."""
        real = RunState.dead

        def dead(state: RunState) -> list[DeadLease]:
            if self.armed:
                self.armed = False
                self.failed, self.since = self.failed + 1, 0
                raise error()
            self.since += 1
            return real(state)

        monkeypatch.setattr(RunState, "dead", dead)


def look_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("a look of the run service")]


async def test_a_look_the_locked_store_fails_is_tried_again_as_the_run_goes_on(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A look that meets the control store locked by another connection fails; the
    service logs it by its class and looks again after a wait, leaving the run in
    progress alone, which ends as it would have."""
    gate = Gate()
    look = FailingLook(monkeypatch, lambda: sqlite3.OperationalError(LOCKED))
    post(harness, "m-1", "Think hard.")
    async with (
        serving(harness, Reply("Thought.", before=gate), serve=False) as service,
        looking(service) as task,
    ):
        await asyncio.wait_for(gate.entered.wait(), 20)
        look.armed = True  # the run waits for its model; the next look meets the lock
        await eventually(
            lambda: task.done() or (look.failed == 1 and look.since >= 2),
            describe="a look after the one that failed",
        )
        assert not task.done(), task  # the failed look did not end the service
        assert service.health() == {"looks": "ok"}
        gate.release.set()
        (record,) = await ended(harness)
        assert not task.done(), task
    stops = [
        e.data["stopped"]
        for e in runs(harness).events(PROJECT, SESSION, names(harness)[0])
        if e.kind == "stopped"
    ]
    assert (record.final_text, stops) == ("Thought.", ["answered"])
    assert states(harness) == {"m-1": "delivered"}
    warned = look_warnings(caplog)
    assert warned, caplog.records
    assert f"(OperationalError: {LOCKED}), 1 in a row since" in warned[0].getMessage()
    assert all(r.exc_info is None for r in warned)  # the store's trouble: no traceback


async def test_a_look_that_fails_otherwise_is_logged_and_tried_again(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A look that fails for another reason than the store's, as a bug would make it, is
    logged with its class and traceback and tried again: the service goes on, and answers
    the next message."""
    look = FailingLook(monkeypatch, lambda: RuntimeError("synthetic: a look's own failure"))
    look.armed = True  # the first look fails
    async with (
        serving(harness, Reply("Still here."), serve=False) as service,
        looking(service) as task,
    ):
        await eventually(
            lambda: task.done() or (look.failed == 1 and look.since >= 2),
            describe="a look after the one that failed",
        )
        assert not task.done(), task  # the failed look did not end the service
        assert service.health() == {"looks": "ok"}
        post(harness, "m-1", "Are you still there?")
        (record,) = await ended(harness)
        assert not task.done(), task
    assert record.final_text == "Still here."
    (warned,) = [r for r in look_warnings(caplog) if "RuntimeError" in r.getMessage()]
    assert "(RuntimeError: synthetic: a look's own failure), 1 in a row" in warned.getMessage()
    assert warned.exc_info is not None  # not the store's trouble: its traceback is logged


async def test_a_store_locked_as_the_service_starts_holds_it_up_without_ending_it(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service's start records the figures to check in texts saved before figure
    checks were built, a change of the control store. One that meets the store locked is
    tried again as a failed look is: the service goes on, and answers a message."""
    real, failed = FigureChecks.backfill, []

    def backfill(self: FigureChecks) -> int:
        if not failed:
            failed.append(LOCKED)
            raise sqlite3.OperationalError(LOCKED)
        return real(self)

    monkeypatch.setattr(FigureChecks, "backfill", backfill)
    look = FailingLook(monkeypatch, lambda: AssertionError("never armed"))
    async with (
        serving(harness, Reply("Started."), serve=False) as service,
        looking(service) as task,
    ):
        await eventually(lambda: task.done() or look.since >= 1, describe="a look")
        assert not task.done(), task  # the failed start did not end the service
        assert failed == [LOCKED]
        post(harness, "m-1", "Did you start?")
        (record,) = await ended(harness)
        assert not task.done(), task
    assert record.final_text == "Started."


@pytest.mark.parametrize("failed", [False, True], ids=["between-looks", "after-a-failed-look"])
async def test_a_cancel_shuts_the_service_down_whatever_its_looks(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failed: bool,
) -> None:
    """A cancel is a shutdown, between two looks as after one that failed: the service
    ends, and its run ends ``interrupted`` with what it was offered held, for the user's
    Resume, not as a transient loss that automatic recovery retries (D100)."""
    gate = Gate()
    look = FailingLook(monkeypatch, lambda: sqlite3.OperationalError(LOCKED))
    post(harness, "m-1", "Take your time.")
    async with (
        serving(harness, Reply("never", before=gate), serve=False) as service,
        looking(service) as task,
    ):
        try:
            await asyncio.wait_for(gate.entered.wait(), 20)
            lease = runs(harness).lease(PROJECT, SESSION)
            assert lease is not None
            if failed:
                look.armed = True  # the next look meets the lock
                await eventually(
                    lambda: task.done() or look_warnings(caplog), describe="the failed look"
                )
                assert not task.done(), task  # the failed look did not end the service
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert task.cancelled(), task
        finally:
            gate.release.set()
        assert service.lost is None
    stopped = [
        e.data for e in runs(harness).events(PROJECT, SESSION, lease.run) if e.kind == "stopped"
    ]
    assert [data["stopped"] for data in stopped] == ["interrupted"]
    assert runs(harness).lease(PROJECT, SESSION) is None
    assert states(harness) == {"m-1": "held"}
    projects = ProjectStore(harness.state)
    try:
        assert interruption(projects.control, PROJECT, SESSION, lease.run) is None
    finally:
        projects.close()


async def test_a_research_state_stop_holds_the_messages_until_the_decisions_change(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CM-45: a run that stops because the session's current decisions do not fit its
    view holds what it was offered with the reason ``research_state``. A message written
    then starts a consolidation run, told to propose how to consolidate them, and the
    held one still waits (the coordinator's decision of 2026-10-16). A change of the
    ledger that leaves the session's decisions as they were queues nothing; a change of
    them clears the consolidation prerequisite but never restarts durable work.
    Only explicit research-tree Resume can continue the original attempt."""

    async def research_state(self: Folder, transcript: Any) -> bool:
        self.geometry = self.start
        if self.consolidating:
            return True
        return self._stop("research_state", "the decisions do not fit")

    monkeypatch.setattr(Folder, "before_call", research_state)
    mark, decided = [(1, 1)], [(("D-1", 1, "rejected"),)]
    monkeypatch.setattr(Ledger, "mark", lambda self, project: mark[0])
    monkeypatch.setattr(RunService, "_decided", lambda self, project, session: decided[0])
    post(harness, "m-1", "Go on.")
    async with serving(harness, Reply("Shall I merge D-1 to D-4 into one decision?")) as service:
        await eventually(lambda: states(harness) == {"m-1": "held"}, timeout=20)
        (record,) = await ended(harness)
        assert record.stopped == "context_limit"
        events = runs(harness).events(PROJECT, SESSION, names(harness)[0])
        (stopped,) = [event.data for event in events if event.kind == "stopped"]
        assert (stopped["reason"], stopped["stopped"]) == ("research_state", "context_limit")
        post(harness, "m-2", "What now?")  # a consolidation run, for this message alone
        await eventually(lambda: states(harness) == {"m-1": "held", "m-2": "delivered"}, timeout=20)
        (sent,) = harness.gateway.main
        assert any(CONSOLIDATION.text in str(message["content"]) for message in sent)
        _, consolidation = await ended(harness, 2)
        assert consolidation.task == "What now?"  # the held one is not its task
        reasons = {m.message_id: m.reason for m in runs(harness).messages(PROJECT, SESSION)}
        assert reasons["m-1"] == "research_state"
        mark[0] = (2, 9)  # another session's change: these decisions are as they were
        await asyncio.sleep(0.3)
        assert (len(names(harness)), states(harness)["m-1"]) == (2, "held")
        mark[0], decided[0] = (3, 10), (("D-1", 2, "reversed"),)  # the user consolidated
        await eventually(
            lambda: runs(harness).messages(PROJECT, SESSION)[0].reason == "interrupted",
            timeout=20,
        )
        assert await service.waiting_work() == ()
        assert len(names(harness)) == 2
        works = WorkRecords(service.stores.projects.control)
        original = names(harness)[0]
        assert works.request(PROJECT, SESSION, original) is not None
        await ended(harness, 3)
        await eventually(
            lambda: not runs(harness).leased(PROJECT, SESSION),
            timeout=20,
            describe="the completed run to release its session lease",
        )
        assert states(harness)["m-1"] == "held"
        assert works.get(PROJECT, SESSION, original).current != original
        assert runs(harness).messages(PROJECT, SESSION)[0].reason == "research_state"

    # A replacement service first observes this held prerequisite without erasing
    # it. Fresh input still receives consolidation guidance after another pause.
    async with serving(harness, Reply("Consolidate the resumed state."), serve=False) as service:
        await service.maintenance_tick()
        assert states(harness)["m-1"] == "held"
        assert runs(harness).messages(PROJECT, SESSION)[0].reason == "research_state"
        assert await service.waiting_work() == ()
        post(harness, "m-3", "Help consolidate again.")
        await service.tick()
        # Admission may finish after the tick returns; only a later tick removes it.
        await eventually(
            lambda: (PROJECT, SESSION) in service.active,
            timeout=20,
            describe="the consolidation run to be admitted",
        )
        active = service.active[(PROJECT, SESSION)]
        assert active.task is not None
        await asyncio.wait_for(asyncio.shield(active.task), timeout=20)
        await ended(harness, 4)
        assert any(CONSOLIDATION.text in str(m["content"]) for m in harness.gateway.main[-1])
        assert states(harness) == {"m-1": "held", "m-2": "delivered", "m-3": "delivered"}
        await service.close()


async def test_a_new_message_leaves_unseen_research_state_input_held(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CM-45, RS-12: a message held for the research state that no run saw waits for the
    session's decisions to change, or for the user: written while a consolidation run
    works, a new message reaches that run's next call alone, not with the held one."""

    async def research_state(self: Folder, transcript: Any) -> bool:
        self.geometry = self.start
        if self.consolidating:
            return True
        return self._stop("research_state", "the decisions do not fit")

    monkeypatch.setattr(Folder, "before_call", research_state)
    monkeypatch.setattr(Ledger, "mark", lambda self, project: (1, 1))
    monkeypatch.setattr(
        RunService, "_decided", lambda self, project, session: (("D-1", 1, "rejected"),)
    )
    gate = Gate()
    post(harness, "m-1", "Go on.")
    script = (
        Reply(calls=[call("plan_read")], before=gate),  # the consolidation run's first call
        Reply("Consolidation advice."),  # its second, after m-3 was written
    )
    async with serving(harness, *script, serve=False) as service:
        await ran(service)  # m-1's run stops for its research state before any call
        await service.tick()
        post(harness, "m-unseen", "Written as the run stopped.")
        runs(harness).hold(PROJECT, SESSION, ["m-unseen"], RESEARCH_STATE)
        post(harness, "m-2", "What now?")  # a consolidation run, for m-2 alone
        await service.tick()
        await asyncio.wait_for(gate.entered.wait(), 20)
        assert service.active[PROJECT, SESSION].consolidate
        post(harness, "m-3", "And this.")  # while the consolidation run works
        consolidation = service.active[PROJECT, SESSION].task
        assert consolidation is not None
        gate.release.set()
        await consolidation
        assert states(harness) == {
            "m-1": "held",
            "m-unseen": "held",
            "m-2": "delivered",
            "m-3": "delivered",
        }
        _, again = harness.gateway.main
        assert user_text(again[-1]) == "And this."
        assert not any("Written as the run stopped." in str(m["content"]) for m in again)
        await service.close()


async def test_research_state_hold_covers_more_than_one_input_page(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def research_state(self: Folder, transcript: Any) -> bool:
        self.geometry = self.start
        return self._stop("research_state", "the decisions do not fit")

    monkeypatch.setattr(Folder, "before_call", research_state)
    for number in range(205):
        post(harness, f"m-{number}", "Review the current decisions.")
    async with serving(harness, Reply("Never sent.")):
        await ended(harness, timeout=120)  # a run given 205 inputs takes over 30 s loaded
    first = runs(harness).messages(PROJECT, SESSION)
    second = runs(harness).messages(PROJECT, SESSION, after=first[-1].number)
    assert len(first) + len(second) == 205
    assert all((m.state, m.reason) == ("held", "research_state") for m in [*first, *second])
    assert harness.gateway.main == []


async def test_confined_queue_selection_does_not_start_roots_until_selected(
    harness: Harness,
) -> None:
    async with serving(harness, Reply("Selected."), serve=False) as service:
        service.runs.post(PROJECT, SESSION, "msg-selected", "Do this", author="user")
        await service.maintenance_tick()
        assert await service.waiting_work() == ((PROJECT, SESSION),)
        assert not service.active
        assert not await service.start_selected(PROJECT, "not-queued")
        assert await service.start_selected(PROJECT, SESSION)
        assert not await service.start_selected(PROJECT, SESSION)
        task = service.active[PROJECT, SESSION].task
        assert task is not None
        await task
