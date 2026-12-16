# SPDX-License-Identifier: MIT
"""Transient failures recover without a person and without repeating effects (D100).

The run service runs a real harness against the in-process worker, whose shell calls
start real processes. A run makes one effectful shell call, then meets a transient
failure: a gateway 524, a stream that ends without its final answer, or a worker lost
mid-operation. The service's automatic recovery queues the tree Resume, which reconciles
the recorded operation by its identity and finishes the research; the shell effect
happens once. An explicit Stop stays stopped.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from sandbox_science.contracts import ErrorKind, Event, Execution
from sandbox_science.contracts.worker import ExecutionRequest
from sandbox_science.orchestrator import service as service_module
from sandbox_science.orchestrator.continuity.auto_recovery import interruption
from sandbox_science.orchestrator.continuity.records import WorkRecords
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.control.errors import BUSY
from sandbox_science.orchestrator.documents import DocumentStore, store_path
from sandbox_science.orchestrator.harness import Harness as Core
from sandbox_science.orchestrator.harness import Role, Settings, Stores
from sandbox_science.orchestrator.jobstate import JobState
from sandbox_science.orchestrator.model import (
    IncompleteStreamError,
    Message,
    ModelError,
    ModelTurn,
    ToolSpec,
)
from sandbox_science.orchestrator.projects import ProjectStore
from sandbox_science.orchestrator.runstate import DeadLease, RunState
from sandbox_science.orchestrator.service import RunService
from sandbox_science.orchestrator.worker_client import WorkerAPIError, WorkerClient
from sandbox_science.testing import FakeClock, eventually

from .loop_harness import PROJECT, SESSION, TOKEN, Harness
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker
from .scripted import ToolCall

pytestmark = pytest.mark.slow

EFFECT = "effects.txt"
SHELL = ToolCall("call-effect", "shell", json.dumps({"script": f"echo once >> {EFFECT}"}))


class FlakyModel:
    """Scripted turns; an exception in the script is raised instead of answering."""

    def __init__(self, script: Sequence[ModelTurn | BaseException | asyncio.Event]) -> None:
        self.script = list(script)
        self.calls = 0

    async def complete(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> ModelTurn:
        self.calls += 1
        step = self.script.pop(0) if self.script else ModelTurn("(the script has ended)")
        if isinstance(step, asyncio.Event):  # a call the lost bridge never answers
            await step.wait()
            raise AssertionError("the hanging call was answered")
        if isinstance(step, BaseException):
            raise step
        return step


class LosingWorker(WorkerClient):
    """The real worker; the first shell call's answer is lost after the worker ran it."""

    def __init__(self, url: str, token: str, *, lose: bool) -> None:
        super().__init__(url, token)
        self.lose = lose
        self.runs = 0

    async def run(
        self,
        request: ExecutionRequest,
        on_event: Callable[[Event], Awaitable[None]] | None = None,
        *,
        on_submitted: Callable[[Execution, bool], None] | None = None,
    ) -> Execution:
        self.runs += 1
        execution = await super().run(request, on_event, on_submitted=on_submitted)
        if self.lose:
            self.lose = False
            raise WorkerAPIError(
                ErrorKind.UNAVAILABLE, "synthetic: worker lost after submit", uncertain=True
            )
        return execution


@contextlib.asynccontextmanager
async def service_for(
    harness: Harness, model: FlakyModel, *, lose: bool = False, **options: Any
) -> AsyncIterator[tuple[RunService, LosingWorker]]:
    """The service, given ``options`` beyond its poll (``RunService``'s keywords)."""
    projects = ProjectStore(harness.state)
    documents = DocumentStore(store_path(harness.state), producer="harness")
    try:
        client = LosingWorker(harness.worker.url, TOKEN, lose=lose)
        async with client:
            stores = Stores(
                projects,
                documents,
                JobState(harness.state, control=documents.control),
                RunState(projects.control),
            )
            core = Core(
                client,
                Role(model, "main"),
                stores=stores,
                settings=Settings(min_isolation_tier=None),
            )
            yield RunService(core, poll=0.02, **options), client
    finally:
        documents.close()
        projects.close()


def effects(harness: Harness) -> list[str]:
    session = ProjectStore(harness.state).get(PROJECT).sessions[SESSION]
    found = list(harness.tmp.glob(f"worker/**/{session.environment_id}/**/{EFFECT}"))
    found = found or list(harness.tmp.glob(f"worker/**/{EFFECT}"))
    assert len(found) == 1, found
    return found[0].read_text().splitlines()


async def recover(service: RunService, *, started: bool = True) -> str:
    """Let the run fail, then let the service recover it; the root's final state.
    ``started`` false: an earlier service already ran it."""
    works = WorkRecords(service.stores.projects.control)
    if started:
        await service.tick()

    async def idle() -> bool:
        await service.maintenance_tick()  # forgets ended runs, as each look does
        return not service.active

    await eventually(idle, timeout=60)
    (root,) = _roots(service)
    assert root.state in ("paused", "blocked"), root
    # No person acts: the service's own automatic recovery queues the tree Resume, as
    # its periodic look does.
    await service.auto_recovery_tick()
    assert works.queued(), works.get(PROJECT, SESSION, root.work)

    async def resumed() -> bool:
        await service.tick()  # starts the Resume, then offers its ready branches
        return not service.active and not works.queued()

    await eventually(resumed, timeout=60)
    return works.get(PROJECT, SESSION, root.work).state


def _roots(service: RunService) -> list[Any]:
    control = service.stores.projects.control
    with control.read() as tx:
        rows = tx.sql.execute(
            "SELECT work FROM research_work WHERE project=? AND session=? AND parent IS NULL",
            (PROJECT, SESSION),
        ).fetchall()
    works = WorkRecords(control)
    return [works.get(PROJECT, SESSION, row[0]) for row in rows]


@pytest.mark.parametrize(
    "failure",
    [
        ModelError("the model gateway returned 524: <html>timeout</html>", status=524),
        IncompleteStreamError(
            "the model gateway's Responses stream ended without a final response"
        ),
    ],
    ids=["gateway-524", "stream-without-final"],
)
async def test_model_failure_recovers_without_a_person_or_a_repeated_effect(
    harness: Harness, failure: ModelError
) -> None:
    RunState(ProjectStore(harness.state).control).post(
        PROJECT, SESSION, "m-1", "Investigate.", author="user"
    )
    model = FlakyModel([ModelTurn(None, (SHELL,)), failure, ModelTurn("Recovered answer.")])
    async with service_for(harness, model) as (service, client):
        assert await recover(service) == "completed"
        assert client.runs == 1  # the shell call ran once and was not replayed
    assert effects(harness) == ["once"]
    assert model.calls == 3


async def test_worker_loss_reconciles_the_operation_by_identity(harness: Harness) -> None:
    RunState(ProjectStore(harness.state).control).post(
        PROJECT, SESSION, "m-1", "Investigate.", author="user"
    )
    model = FlakyModel([ModelTurn(None, (SHELL,)), ModelTurn("Recovered answer.")])
    async with service_for(harness, model, lose=True) as (service, client):
        assert await recover(service) == "completed"
        assert client.runs == 1  # recovered by lookup, never submitted again
    assert effects(harness) == ["once"]
    assert model.calls == 2


async def test_bridge_loss_recovers_in_the_next_service(harness: Harness) -> None:
    """The runtime's connection ends mid-call; the next service retries the tree."""
    RunState(ProjectStore(harness.state).control).post(
        PROJECT, SESSION, "m-1", "Investigate.", author="user"
    )
    model = FlakyModel([ModelTurn(None, (SHELL,)), asyncio.Event(), ModelTurn("Recovered.")])
    async with service_for(harness, model) as (service, client):
        await service.tick()
        await eventually(lambda: model.calls == 2, timeout=60)
        assert client.runs == 1
        service.lost = "bridge_loss"  # as the control server sets it, not draining
        await service.close()
    async with service_for(harness, model) as (service, client):
        assert await recover(service, started=False) == "completed"
        assert client.runs == 0
    assert effects(harness) == ["once"]
    assert model.calls == 3


class Locked:
    """The control store's lock, held by another connection, as each look of the service
    meets it while ``locked``: its read of the dead leases (``RunState.dead``, which
    nothing but a look reads) fails as SQLite fails past its wait."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.locked, self.failed = False, 0
        real = RunState.dead

        def dead(state: RunState) -> list[DeadLease]:
            if self.locked:
                self.failed += 1
                raise sqlite3.OperationalError("database is locked")
            return real(state)

        monkeypatch.setattr(RunState, "dead", dead)


async def test_a_store_out_past_the_bound_ends_the_service_for_the_next_to_retry(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Looks that meet the locked control store are tried again, each after a longer
    wait, while the run goes on. Once they have failed for the bound, the service ends,
    its run's interruption a transient loss (``persistence``), and the next service
    retries the tree without a person or a repeated effect (D100). The first failure
    never ends the service, whatever the machine's pace: it starts the bound's time."""
    RunState(ProjectStore(harness.state).control).post(
        PROJECT, SESSION, "m-1", "Investigate.", author="user"
    )
    model = FlakyModel([ModelTurn(None, (SHELL,)), asyncio.Event(), ModelTurn("Recovered.")])
    store = Locked(monkeypatch)
    async with service_for(
        harness, model, look_retry=0.01, look_retry_max=0.05, failing_max=0.3
    ) as (service, client):
        task = asyncio.create_task(service.serve())
        try:
            await eventually(lambda: model.calls == 2, timeout=60)  # the run waits for it
            store.locked = True
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                await asyncio.wait_for(task, 60)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        warned = [r.getMessage() for r in caplog.records if r.name == service_module.__name__]
        assert len(warned) >= 2, warned  # a failed look tried again, then the service's end
        *tried, last = warned
        assert all(m.startswith("a look of the run service failed") for m in tried), warned
        assert "1 in a row since" in tried[0]
        waits = [float(m.split("it looks again in ")[1].split(" s,")[0]) for m in tried]
        assert waits == pytest.approx([min(0.01 * 2**n, 0.05) for n in range(len(tried))])
        assert last.startswith("the run service's looks have failed for"), warned
        assert service.lost == "persistence"
        health = service.health()
        assert (health["looks"], health["error"], health["store"]) == (
            "failing",
            "OperationalError",
            True,
        )
        assert health["failures"] == store.failed >= 2
        assert client.runs == 1
    store.locked = False
    async with service_for(harness, model) as (service, client):
        assert await recover(service, started=False) == "completed"
        assert client.runs == 0  # the shell call is reconciled, not run again
    assert effects(harness) == ["once"]
    assert model.calls == 3


async def test_a_run_whose_lease_the_store_will_not_renew_is_retried(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RS-5: a run whose lease renewals the control store refuses for half the lease
    stops, its lease lapsed: a transient loss (``persistence``), which automatic recovery
    retries without a person or a repeated effect (D100). The service's clock, which the
    run's lease loop keeps, moves when the test says."""
    RunState(ProjectStore(harness.state).control).post(
        PROJECT, SESSION, "m-1", "Investigate.", author="user"
    )
    model = FlakyModel([ModelTurn(None, (SHELL,)), asyncio.Event(), ModelTurn("Recovered.")])
    clock = FakeClock(datetime.now(UTC))
    refused, real = [False], RunState.renew
    tried: list[None] = []

    def renew(self: RunState, *args: str) -> None:
        if refused[0]:
            tried.append(None)
            raise ControlError(BUSY, "another change held the control store")
        real(self, *args)

    monkeypatch.setattr(RunState, "renew", renew)
    async with service_for(harness, model, clock=clock) as (service, client):
        await service.tick()  # admits the run
        active = service.active[(PROJECT, SESSION)]
        assert active.task is not None
        await eventually(
            lambda: model.calls == 2 and clock.sleepers > 0,
            timeout=60,
            describe="the run waiting for its model, its lease loop for its next renewal",
        )
        refused[0] = True
        task = active.task
        while not task.done():
            seen = len(tried)
            clock.advance(service.runs.lease_seconds / 4)  # a renewal is due, and refused
            await eventually(
                lambda seen=seen: task.done() or (len(tried) > seen and clock.sleepers > 0),
                describe="the refused renewal",
            )
        refused[0] = False
        await task
        assert active.run is not None
        lost = interruption(service.stores.projects.control, PROJECT, SESSION, active.run)
        assert lost is not None, "no transient loss was recorded"
        assert lost["kind"] == "persistence", lost
        assert await recover(service, started=False) == "completed"
        assert client.runs == 1  # the shell call ran once, and was reconciled
    assert effects(harness) == ["once"]
    assert model.calls == 3


async def test_explicit_stop_after_a_transient_failure_stays_stopped(harness: Harness) -> None:
    RunState(ProjectStore(harness.state).control).post(
        PROJECT, SESSION, "m-1", "Investigate.", author="user"
    )
    failure = ModelError("the model gateway returned 524: <html>timeout</html>", status=524)
    model = FlakyModel([ModelTurn(None, (SHELL,)), failure, ModelTurn("Must not run.")])
    async with service_for(harness, model) as (service, _):
        await service.tick()

        async def idle() -> bool:
            await service.maintenance_tick()
            return not service.active

        await eventually(idle, timeout=60)
        (root,) = _roots(service)
        works = WorkRecords(service.stores.projects.control)
        works.stop(PROJECT, SESSION, root.work)  # the user's Stop of the paused tree
        await service.auto_recovery_tick()
        await service.tick()
        assert works.queued() == []
        assert not service.active
        assert works.get(PROJECT, SESSION, root.work).state == "stopped"
    assert model.calls == 2
    assert effects(harness) == ["once"]


OUTAGE = (
    'the model gateway returned 500: {"error":{"message":"litellm.InternalServerError: '
    "OpenAIException - Cannot connect to host codex-openai-adapter:8080 ssl:default "
    "[Connect call failed ('10.0.0.7', 8080)]\"}}"
)
"""The test cluster's outage of 2026-12-15: the gateway is up, its upstream is not."""


async def test_an_unreachable_model_service_waits_for_the_users_resume(
    harness: Harness,
) -> None:
    """The owner's decision of 2026-12-15: no automatic retry, neither automatic recovery
    nor the service's own backoff; the message is held once, with why; the run's stop says
    what failed; and the user's Resume sends it once the model is back."""
    state = RunState(ProjectStore(harness.state).control)
    state.post(PROJECT, SESSION, "m-1", "Investigate.", author="user")
    model = FlakyModel([ModelError(OUTAGE, status=500), ModelTurn("Answered once it is back.")])
    async with service_for(harness, model, retry=0.0) as (service, _):
        works = WorkRecords(service.stores.projects.control)
        await service.tick()

        async def idle() -> bool:
            await service.maintenance_tick()
            return not service.active

        await eventually(idle, timeout=60)
        for _ in range(3):  # its looks, and automatic recovery's, find nothing to retry
            await service.tick()
            await service.auto_recovery_tick()
        assert works.queued() == []
        assert not service.active
        assert model.calls == 1
        (root,) = _roots(service)
        assert root.state == "paused"
        assert root.reason == f"model_unavailable: {OUTAGE}"
        (message,) = state.messages(PROJECT, SESSION)
        assert (message.state, message.reason) == ("held", "model_unavailable")
        (stopped,) = [
            event.data
            for event in state.events(PROJECT, SESSION, root.work)
            if event.kind == "stopped"
        ]
        assert stopped["stopped"] == "error"
        assert (stopped["reason"], stopped["detail"]) == ("model_unavailable", OUTAGE)
        # The model is back, and the user resumes: the message is sent once more.
        assert works.request(PROJECT, SESSION) is not None

        async def resumed() -> bool:
            await service.tick()
            return not service.active and not works.queued()

        await eventually(resumed, timeout=60)
        assert works.get(PROJECT, SESSION, root.work).state == "completed"
        assert model.calls == 2
        (message,) = state.messages(PROJECT, SESSION)
        assert message.state == "delivered"
        continuation = works.get(PROJECT, SESSION, root.work).current
        users = [
            event.data
            for event in state.events(PROJECT, SESSION, continuation)
            if event.kind == "user"
        ]
        # The continuation's task restates the message, and names it, so the chat shows
        # the message once however many runs it was given to.
        assert users[0] == {"message_id": None, "text": "Investigate.", "message_ids": ["m-1"]}
        assert all(
            user.get("message_ids") == ["m-1"] or user["message_id"] == "m-1" for user in users
        )


async def test_stop_ends_a_queued_automatic_retry(harness: Harness) -> None:
    RunState(ProjectStore(harness.state).control).post(
        PROJECT, SESSION, "m-1", "Investigate.", author="user"
    )
    failure = ModelError("the model gateway returned 524: <html>timeout</html>", status=524)
    model = FlakyModel([failure, ModelTurn("Must not run.")])
    async with service_for(harness, model) as (service, _):
        works = WorkRecords(service.stores.projects.control)
        await service.tick()

        async def idle() -> bool:
            await service.maintenance_tick()
            return not service.active

        await eventually(idle, timeout=60)
        await service.tick()  # holds the input its work was offered, for the retry
        await service.auto_recovery_tick()
        assert works.queued(), "the brief failure was not retried"
        stopped = works.stop_session(PROJECT, SESSION)
        assert (stopped.resumes, stopped.stopped) == (1, 1)
        for _ in range(3):
            await service.tick()
            await service.auto_recovery_tick()
        assert not service.active
        assert works.queued() == []
        (root,) = _roots(service)
        assert (root.state, root.reason) == ("stopped", "user_stop")
    assert model.calls == 1
