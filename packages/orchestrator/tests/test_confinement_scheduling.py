# SPDX-License-Identifier: MIT
"""The VM selects recovery branches; the host only admits their scoped effects."""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from pydantic import JsonValue

from sandbox_science.contracts import SYSTEM_CLOCK
from sandbox_science.orchestrator.confinement.scheduling import POLL_SECONDS, Scheduling
from sandbox_science.orchestrator.confinement.transport import Capability, Channel, TransportError
from sandbox_science.orchestrator.confinement.wire import (
    Queue,
    ResumeBranch,
    ResumeReady,
    Waiting,
    payload,
    typed,
)
from sandbox_science.orchestrator.looks import LOOK_FAILING_MAX, LOOK_RETRY, LOOK_RETRY_MAX, Looks
from sandbox_science.orchestrator.projects import run_name
from sandbox_science.testing import FakeClock, eventually


async def test_vm_schedules_each_offered_branch_once_while_root_queue_remains_live() -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    child = run_name(datetime.now(UTC), "child")
    parent = run_name(datetime.now(UTC), "parent")
    completed: list[str] = []
    admitted: list[Waiting] = []
    dispatched: list[str] = []
    resume = Waiting(project="p", session="s", request="resume-test")

    async def host_handler(kind: Capability, value: JsonValue) -> JsonValue:
        if kind is Capability.QUEUE:
            return payload(Queue(entries=(resume, Waiting(project="p", session="ordinary"))))
        if kind is Capability.ADMIT:
            admitted.append(typed(Waiting, value))
            return True
        if kind is Capability.RESUME_NEXT:
            return payload(ResumeReady(work=(parent if child in completed else child,)))
        if kind is Capability.RESUME_BRANCH:
            branch = typed(ResumeBranch, value)
            dispatched.append(branch.work)
            if branch.work == child:
                entered.set()
                await release.wait()
            completed.append(branch.work)
            return True
        raise TransportError("denied", "fixture does not offer this capability")

    async def vm_handler(kind: Capability, value: JsonValue) -> JsonValue:
        raise TransportError("denied", "fixture has no agent loops")

    host = Channel(lambda frame: vm.receive(frame), host_handler)
    vm = Channel(lambda frame: host.receive(frame), vm_handler)
    scheduler = Scheduling(vm, frozenset({"p"}), lambda: True)
    try:
        await scheduler.poll()
        await entered.wait()
        await scheduler.poll()
        assert dispatched == [child]
        assert any(entry.session == "ordinary" for entry in admitted)
        release.set()
        await asyncio.gather(*scheduler.active.values())
        await scheduler.poll()
        await asyncio.gather(*scheduler.active.values())
        assert dispatched == [child, parent]
    finally:
        release.set()
        await scheduler.close()
        await vm.close()
        await host.close()


class Control:
    """Control's side of the channel: each poll of its queue is answered by the next of
    ``script``, an error kind (``crash``: a failure of control's own, which the channel
    answers ``internal``; ``hang``: no answer until the test ends), or else with an empty
    queue."""

    def __init__(self, *script: str) -> None:
        self.script, self.polls = list(script), 0
        self.always: str | None = None
        """The answer once the script has ended, ``None`` for an empty queue."""
        self.released = asyncio.Event()
        """Set as the test ends: a hung answer ends then, so the channel can close."""

    async def handle(self, kind: Capability, value: JsonValue) -> JsonValue:
        assert kind is Capability.QUEUE
        self.polls += 1
        answer = self.script.pop(0) if self.script else self.always
        if answer == "hang":
            await self.released.wait()
            answer = "unavailable"
        if answer == "crash":
            raise RuntimeError("synthetic: control's own failure")
        if answer is not None:
            raise TransportError(answer, "synthetic: " + answer)
        return payload(Queue(entries=()))


@contextlib.asynccontextmanager
async def polling(
    control: Control, *, timed: bool = False
) -> AsyncIterator[tuple[asyncio.Task[None], FakeClock, Looks]]:
    """The runtime's polls of ``control``, on a clock the test moves (``timed``: their
    requests' timeouts too); the connection ends when the test does."""

    async def vm_handler(kind: Capability, value: JsonValue) -> JsonValue:
        raise TransportError("denied", "fixture has no agent loops")

    clock, ended = FakeClock(datetime.now(UTC)), asyncio.Event()
    host = Channel(lambda frame: vm.receive(frame), control.handle)
    vm = Channel(
        lambda frame: host.receive(frame), vm_handler, clock=clock if timed else SYSTEM_CLOCK
    )
    scheduler, looks = Scheduling(vm, frozenset({"p"}), lambda: True), Looks(clock)
    task = asyncio.create_task(scheduler.serve(ended, clock, looks))
    try:
        yield task, clock, looks
    finally:
        control.released.set()
        ended.set()
        await asyncio.gather(task, return_exceptions=True)
        await scheduler.close()
        await vm.close()
        await host.close()


async def test_the_runtime_polls_again_after_a_failed_poll_waiting_longer_each_time() -> None:
    """RS-3b: a poll that control answers ``unavailable`` (its store's trouble) or
    ``internal`` (its own failure) is made again after 1 s, then 2 s, as the run service's
    failed looks are (RS-3a). A poll that goes through ends the count, the polls go on
    every 2 s, and they end once the connection has, without waiting out a wait."""
    control = Control("unavailable", "crash")
    async with polling(control) as (task, clock, looks):
        await eventually(lambda: task.done() or (control.polls, clock.sleepers) == (1, 1))
        assert not task.done(), task  # the failed poll did not end the runtime
        assert looks.failing is not None
        assert (looks.failing.failures, looks.failing.error) == (1, "TransportError(unavailable)")
        clock.advance(LOOK_RETRY / 2)
        assert control.polls == 1  # its wait has not passed
        clock.advance(LOOK_RETRY / 2)
        await eventually(lambda: task.done() or (control.polls, clock.sleepers) == (2, 1))
        assert not task.done(), task
        assert (looks.failing.failures, looks.failing.error) == (2, "TransportError(internal)")
        clock.advance(LOOK_RETRY)
        assert control.polls == 2  # the second wait is twice the first
        clock.advance(LOOK_RETRY)
        await eventually(lambda: task.done() or (control.polls, clock.sleepers) == (3, 1))
        assert looks.failing is None  # the third poll went through
        clock.advance(POLL_SECONDS)
        await eventually(lambda: task.done() or (control.polls, clock.sleepers) == (4, 1))
        assert not task.done(), task
    assert task.done()
    assert task.exception() is None  # it ended with the connection


async def test_the_runtime_ends_once_its_polls_have_failed_for_the_bound() -> None:
    """RS-3b: polls that control keeps answering ``unavailable`` end the runtime once they
    have failed for 600 s in a row, with the last error, as the first failure ended it
    before; control then closes the service as a transient loss."""
    control = Control()
    control.always = "unavailable"
    async with polling(control) as (task, clock, _):
        await eventually(lambda: task.done() or clock.sleepers == 1)  # the first failed
        while not task.done():
            seen = control.polls
            clock.advance(LOOK_RETRY_MAX)  # past the wait before the next poll, which fails
            await eventually(
                lambda seen=seen: task.done() or (control.polls > seen and clock.sleepers == 1)
            )
        with pytest.raises(TransportError) as ended:
            await task
    assert ended.value.kind == "unavailable"
    assert control.polls == 1 + int(LOOK_FAILING_MAX // LOOK_RETRY_MAX)  # at 0 s, 60 s ... 600 s


async def test_polls_that_control_does_not_answer_end_the_runtime_after_the_bound() -> None:
    """RS-3b: behind a hung handler control answers a poll only once its turn's wait has
    run out, or not at all: each poll's request times out after the runtime's 30 s and
    counts as failed, and once polls have failed for 600 s the runtime ends, as before."""
    control = Control()
    control.always = "hang"
    async with polling(control, timed=True) as (task, clock, looks):
        while not task.done():  # each wait in turn: a request's timeout, then the backoff
            await eventually(lambda: task.done() or clock.sleepers == 1)
            if not task.done():
                clock.advance(LOOK_RETRY_MAX)
        with pytest.raises(TransportError, match="outcome is unknown") as ended:
            await task
        assert looks.failing is not None
        assert clock.monotonic() - looks.failing.began >= LOOK_FAILING_MAX
    assert ended.value.kind == "unavailable"
    assert control.polls == looks.failing.failures  # each poll hung, and timed out


@pytest.mark.parametrize("answer", ["denied", "conflict", "invalid_request"])
async def test_the_runtime_ends_at_once_on_another_answer(answer: str) -> None:
    """RS-3b: an answer other than ``unavailable`` or ``internal`` ends the runtime at
    once, as every failed poll did before."""
    control = Control(answer)
    async with polling(control) as (task, clock, _):
        with pytest.raises(TransportError) as ended:
            await asyncio.wait_for(task, 10)
        assert (ended.value.kind, control.polls, clock.sleepers) == (answer, 1, 0)


async def test_vm_refuses_cross_project_queue_entries_before_admission() -> None:
    async def handler(kind: Capability, value: JsonValue) -> JsonValue:
        assert kind is Capability.QUEUE
        return payload(Queue(entries=(Waiting(project="other", session="s"),)))

    host = Channel(lambda frame: vm.receive(frame), handler)
    vm = Channel(lambda frame: host.receive(frame), handler)
    scheduler = Scheduling(vm, frozenset({"p"}), lambda: True)
    try:
        with pytest.raises(TransportError, match="outside its scope"):
            await scheduler.poll()
        assert not scheduler.active
    finally:
        await scheduler.close()
        await vm.close()
        await host.close()
