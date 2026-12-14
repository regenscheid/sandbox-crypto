# SPDX-License-Identifier: MIT
"""The job notices a tool result may carry, walked end to end through the loop.

Each row of ``CASES`` is one way the making of a tool result's job notices goes. The
loop is the real one (``run_task``), with the real job tools, their notice hook and their
durable job state; the fault is injected at the worker client: the job listing the first
tool result asks for is held, as a worker that does not answer, until the row lets it go
at a later point of the run, and may then fail. A job runs as the run starts, so the
start carries no notice of it, and ends while the model makes its first call; the model
calls ``job_status``, then answers.

A tool result waits for its job notices at most the job tools' ``notice_wait``
(``jobs.NOTICE_WAIT_SECONDS``) of their clock; notices that take longer to make go on
being made while the model answers, and are never dropped. The run's next tool call runs
once they are made (``JobNotices.gate``), and they ride on its result; a closing waits
for them, and makes them again if their making failed; a run that ends first leaves them
for the next run. Each row asserts at its far end: that the run reached the row's release
point while the listing was still held (so the first tool result did not wait for it),
the model call that first saw the job's notice, that no call saw it twice, and whether
the run delivered it, which its acknowledgement covers.

Beside the table, a test each for: a closing after a making that failed; a job wait that
notices made meanwhile end; the next tool call's gate, which waits for the ended job's
files to be recorded; a job notice a tool result had no room for; a run stopped while its
notices are made; and the confined host path, where the runtime's loop reaches the host's
notice hook over the channel.

The local rows run on the system clock with a short ``notice_wait``; the confined one runs
the run service's own job tools, with ``NOTICE_WAIT_SECONDS``. A held listing or
recording is let go at the latest after ``SAFETY`` seconds, so that a call that waits for
it shows as a failed row rather than a hung one.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal, cast

import pytest

from sandbox_science.contracts import (
    SYSTEM_CLOCK,
    ErrorKind,
    ExecutionContext,
    ExecutionState,
    JobListing,
)
from sandbox_science.orchestrator.context.history import body
from sandbox_science.orchestrator.hooks import Effect, Notice, Point, Refusal, RunView, TurnHook
from sandbox_science.orchestrator.jobs import JOB_NOTICE, NOTICE_CHARS, JobNotices, JobTools
from sandbox_science.orchestrator.loop import run_task
from sandbox_science.orchestrator.model import Message, ModelTurn, ToolSpec
from sandbox_science.orchestrator.notices import JOBS, JOBS_ATTACHED
from sandbox_science.orchestrator.recording import FileRecorder, Written
from sandbox_science.orchestrator.tools import Toolbox
from sandbox_science.orchestrator.worker_client import WorkerAPIError, dump
from sandbox_science.testing import FakeClock, eventually

from .loop_harness import Harness, Json, Reply, call, start_job
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker
from .scripted import ScriptedModel, ToolCall
from .test_confinement_loop import confined
from .test_job_restarts import restarted as restarted_job
from .test_jobs import CONTEXT, FakeWorker, execution, tools

WAIT: Final = 1.0
"""The local rows' ``notice_wait``: long beside an unheld listing, short beside ``SAFETY``."""
SAFETY: Final = 15.0

Release = Literal["none", "second_call", "turn"]


@dataclass(frozen=True)
class Case:
    id: str
    release: Release
    """When the first tool result's listing is let go: not held (``none``); as the model
    makes its second call; or between the first tool result and the next turn (at a
    hook's ``halt``)."""
    fails: bool
    """Whether the held listing then fails, as the worker's own error would."""
    calls: int
    """The model's ``job_status`` calls before it answers, on its last turn."""
    seen_at: int | None
    """Expected: the model call (from 1) that first saw the job's notice; ``None`` when no
    call of the run did."""


CASES: Final = (
    # The listing answers at once: the first tool result carries the notice.
    Case("listed_at_once", "none", False, 3, 2),
    # The listing takes longer than the tool result waits: the result goes back without
    # it, and the next tool result, the listing done, carries it.
    Case("listed_late", "second_call", False, 3, 3),
    # The listing fails after the tool result stopped waiting, before the next turn: the
    # turn offers nothing and goes on, and the next tool result makes the notices again.
    Case("listed_late_and_failed", "turn", True, 3, 3),
    # The listing ends after the run's last tool result, and its answer is on its last
    # turn: no call sees the notice, the run does not deliver it, the next run does.
    Case("listed_after_the_last_result", "second_call", False, 1, None),
)


class HeldWorker(FakeWorker):
    """The fake worker, whose job listing, once ``armed``, does not answer until it is
    let go (``released``), at the latest after ``SAFETY`` (``timed_out``), and may then
    fail with an error of the kind ``fails`` names."""

    def __init__(self, fails: ErrorKind | None = None) -> None:
        super().__init__()
        self.fails = fails
        self.armed = False
        self.released = asyncio.Event()
        self.timed_out = False
        self.failed = False
        self.stopped = False
        """Whether a held listing was cancelled before it was let go."""

    async def jobs(
        self, context: ExecutionContext, *, limit: int = 100, after: str | None = None
    ) -> JobListing:
        if self.armed:
            self.armed = False
            try:
                await asyncio.wait_for(self.released.wait(), SAFETY)
            except TimeoutError:
                self.timed_out = True
            except asyncio.CancelledError:
                self.stopped = True
                raise
            if self.fails is not None:
                self.failed = True
                raise WorkerAPIError(self.fails, "synthetic listing failure")
        return await super().jobs(context, limit=limit, after=after)


class Report:
    """A recording's report, as ``recording.Recorded.summary`` makes it."""

    def summary(self) -> dict[str, Any]:
        return {"recorded": 1, "deleted": 0, "without_content": 0}


class HeldRecorder:
    """Records an ended job's files once let go (``released``), at the latest after
    ``SAFETY`` (``timed_out``): a recording that outlasts a tool result's wait."""

    def __init__(self) -> None:
        self.released = asyncio.Event()
        self.started = False
        self.done = False
        self.timed_out = False

    async def record(self, written: Written, *, tool_call: str, model: str | None) -> Report:
        self.started = True
        try:
            await asyncio.wait_for(self.released.wait(), SAFETY)
        except TimeoutError:
            self.timed_out = True
        self.done = True
        return Report()


class Releasing(TurnHook):
    """Lets the held listing go at the ``halt`` after the first tool result, and waits
    there until the listing has failed: between that result and the next turn."""

    name = "releasing"

    def __init__(self, worker: HeldWorker) -> None:
        self.worker = worker

    async def halt(self, run: RunView) -> str | None:
        if run.turns == 1 and not self.worker.released.is_set():
            self.worker.released.set()
            await eventually(lambda: self.worker.failed)
        return None


def noticed(messages: Sequence[Message], job: str) -> int:
    """How many of ``messages`` carry ``job``'s notice: on a tool result or as a notice,
    after the archive header a message may begin with."""
    found = 0
    for message in messages:
        content = body(str(message.get("content") or ""))
        notices: list[object] = []
        if message.get("role") == "tool" and content.startswith("{"):
            parsed = cast(dict[str, Any], json.loads(content))
            notices = cast(list[object], parsed.get(JOBS_ATTACHED.text) or [])
        elif message.get("role") == "user" and content.startswith(JOBS.text):
            notices = cast(list[object], json.loads(content[len(JOBS.text) :]))
        found += sum(cast(dict[str, Any], n).get("job_id") == job for n in notices)
    return found


def result_of(messages: Sequence[Message], call_id: str) -> dict[str, Any]:
    """The result of the tool call ``call_id`` in ``messages``, without the notices beside
    it."""
    (message,) = [m for m in messages if m.get("tool_call_id") == call_id]
    parsed = cast(dict[str, Any], json.loads(str(message["content"])))
    return (
        cast(dict[str, Any], json.loads(parsed["tool_result"]))
        if "tool_result" in parsed
        else parsed
    )


def status(job: str, number: int) -> ModelTurn:
    return ModelTurn(None, (ToolCall(f"call-{number}", "job_status", json.dumps({"job_id": job})),))


def box(jobs: JobTools) -> tuple[Toolbox, JobNotices]:
    """A run's toolbox with ``jobs``, and their notice hook."""
    toolbox = Toolbox(jobs.client, CONTEXT, features=("jobs",), jobs=jobs)
    (notices,) = toolbox.turn_hooks()
    assert isinstance(notices, JobNotices)
    return toolbox, notices


async def run(
    model: ScriptedModel, toolbox: Toolbox, hooks: Sequence[TurnHook], **options: Any
) -> Any:
    """The run of ``model`` with ``toolbox`` and ``hooks``, in at most ``2 * SAFETY``."""
    return await asyncio.wait_for(
        run_task(model, toolbox, "watch", run_id="run-1", hooks=list(hooks), **options),
        2 * SAFETY,
    )


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
async def test_a_tool_results_job_notices(case: Case, tmp_path: Path) -> None:
    worker = HeldWorker(ErrorKind.INTERNAL if case.fails else None)
    jobs: JobTools = tools(worker, tmp_path, SYSTEM_CLOCK, notice_wait=WAIT)

    class Model(ScriptedModel):
        async def complete(
            self, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> ModelTurn:
            number = len(self.requests) + 1
            if number == 1:
                # The job ends while the model makes its first call, and the listing
                # its tool result asks for is held.
                worker.records["exe-1"] = execution(state=ExecutionState.SUCCEEDED)
                worker.armed = case.release != "none"
            if number == 2 and case.release == "second_call":
                worker.released.set()
                await eventually(lambda: "exe-1" in jobs.seen)  # the notices are made
            return await super().complete(messages, tools)

    model = Model([*(status("exe-1", n) for n in range(case.calls)), ModelTurn("Done.")])
    toolbox, notices = box(jobs)
    hooks = [notices, *([Releasing(worker)] if case.release == "turn" else [])]
    transcript = await run(model, toolbox, hooks, max_turns=case.calls + 1)
    assert transcript.stopped == "answered", transcript.stopped
    # The row let the listing go: the run got there while it was held.
    assert not worker.timed_out
    counts = [noticed(request, "exe-1") for request in model.requests]
    assert next((n + 1 for n, count in enumerate(counts) if count), None) == case.seen_at, counts
    assert max(counts) <= 1, counts  # never given twice
    assert ("exe-1" in transcript.delivered_ids("jobs")) is (case.seen_at is not None)
    if case.seen_at is None:
        # Nothing acknowledged it, so the next run's notices give it.
        later = await tools(worker, tmp_path, SYSTEM_CLOCK).notices()
        assert [notice["job_id"] for notice in later] == ["exe-1"]


@pytest.mark.parametrize("kind", [ErrorKind.INTERNAL, ErrorKind.UNAVAILABLE], ids=str)
async def test_a_closing_makes_again_the_notices_whose_making_failed(
    kind: ErrorKind, tmp_path: Path
) -> None:
    """The listing a tool result went on without fails during the model's next call, as
    a worker error (``internal``) or a restarting worker (``unavailable``) would, and the
    model answers: the closing logs the failure and makes the notices again, and the run
    goes on with them, then answers."""
    worker = HeldWorker(kind)
    jobs = tools(worker, tmp_path, SYSTEM_CLOCK, notice_wait=WAIT)
    toolbox, notices = box(jobs)

    class Model(ScriptedModel):
        async def complete(
            self, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> ModelTurn:
            number = len(self.requests) + 1
            if number == 1:
                worker.records["exe-1"] = execution(state=ExecutionState.SUCCEEDED)
                worker.armed = True
            if number == 2:
                worker.released.set()
                await eventually(lambda: notices.making is not None and notices.making.done())
            return await super().complete(messages, tools)

    model = Model([status("exe-1", 0), ModelTurn("Done."), ModelTurn("Done.")])
    transcript = await run(model, toolbox, [notices], max_turns=4)
    assert worker.failed
    assert not worker.timed_out
    assert (transcript.stopped, transcript.failure) == ("answered", None)
    assert [noticed(request, "exe-1") for request in model.requests] == [0, 0, 1]
    assert "exe-1" in transcript.delivered_ids("jobs")


async def test_a_job_wait_ends_for_the_notices_a_result_went_on_without(tmp_path: Path) -> None:
    """Job exe-1 ends while the model makes its first call, and the recording of its files
    outlasts that call's result, which goes on without its notice; the model then waits
    for exe-2, which ends long after. The wait ends at once for the notice, made by then
    (``job_notice``), with exe-2 still running: the model hears of exe-1 then, not when
    exe-2 ends."""
    worker = FakeWorker()
    worker.records["exe-2"] = execution("exe-2")
    jobs = tools(worker, tmp_path, SYSTEM_CLOCK, notice_wait=WAIT)
    recorder = HeldRecorder()
    jobs.recorder = cast(FileRecorder, recorder)
    ended = asyncio.Event()
    ending: list[asyncio.Task[None]] = []

    async def end_later() -> None:
        # The wait's fallback, long after the notice: a wait the notice did not end
        # ends here.
        await asyncio.sleep(6 * WAIT)
        worker.records["exe-2"] = execution("exe-2", ExecutionState.SUCCEEDED)
        ended.set()

    saw: list[tuple[int, bool]] = []
    """For each model call: exe-1's notices it saw, and whether exe-2 had ended."""

    class Model(ScriptedModel):
        async def complete(
            self, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> ModelTurn:
            number = len(self.requests) + 1
            saw.append((noticed(messages, "exe-1"), ended.is_set()))
            if number == 1:
                worker.records["exe-1"] = execution(state=ExecutionState.SUCCEEDED)
            if number == 2:
                # The result went on without the recording.
                assert recorder.started
                assert not recorder.done
                ending.append(asyncio.create_task(end_later()))
                recorder.released.set()
            return await super().complete(messages, tools)

    wait = ModelTurn(None, (ToolCall("call-1", "wait_jobs", json.dumps({"job_ids": ["exe-2"]})),))
    model = Model([status("exe-2", 0), wait, ModelTurn("Done.")])
    toolbox, notices = box(jobs)
    try:
        transcript = await run(model, toolbox, [notices], max_turns=4)
    finally:
        recorder.released.set()
        for task in ending:
            task.cancel()
        await asyncio.gather(*ending, return_exceptions=True)
    assert transcript.stopped == "answered", transcript.stopped
    assert not recorder.timed_out
    assert saw == [(0, False), (0, False), (1, False)]
    woken = result_of(model.requests[2], "call-1")
    assert (woken["reason"], [job["state"] for job in woken["jobs"]]) == (JOB_NOTICE, ["running"])


async def test_the_next_tool_call_runs_once_the_ended_jobs_files_are_recorded(
    tmp_path: Path,
) -> None:
    """The recording of an ended job's files outlasts the tool result that made its
    notice: the result goes on without it, and the run's next tool call, which may read
    or publish those files, runs once they are recorded (``JobNotices.gate``), with the
    notice on its result. ``Gates``, a gate after the job notices', sees the recording
    done only then; ``Letting``, one before them, lets the recording go as that call is
    gated, so that a gate that did not wait for it would see it still under way."""
    worker = FakeWorker()
    jobs = tools(worker, tmp_path, SYSTEM_CLOCK, notice_wait=WAIT)
    recorder = HeldRecorder()
    jobs.recorder = cast(FileRecorder, recorder)

    class Letting(TurnHook):
        name = "letting"

        async def gate(self, effect: Effect) -> Refusal | None:
            if notices.making is not None:
                recorder.released.set()
            return None

    class Gates(TurnHook):
        name = "gates"

        def __init__(self) -> None:
            self.seen: list[bool] = []

        async def gate(self, effect: Effect) -> Refusal | None:
            self.seen.append(recorder.done)
            return None

    class Model(ScriptedModel):
        async def complete(
            self, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> ModelTurn:
            if not self.requests:
                worker.records["exe-1"] = execution(state=ExecutionState.SUCCEEDED)
            return await super().complete(messages, tools)

    model = Model([status("exe-1", 0), status("exe-1", 1), ModelTurn("Done.")])
    toolbox, notices = box(jobs)
    gates = Gates()
    try:
        transcript = await asyncio.wait_for(
            run_task(
                model,
                toolbox,
                "watch",
                run_id="run-1",
                hooks=[Letting(), notices, gates],
                max_turns=4,
            ),
            2 * SAFETY,
        )
    finally:
        recorder.released.set()
    assert transcript.stopped == "answered", transcript.stopped
    assert gates.seen == [False, True]
    assert [noticed(request, "exe-1") for request in model.requests] == [0, 0, 1]


def job_notices(messages: Sequence[Message]) -> list[dict[str, Any]]:
    """The job notices ``messages`` carry, on tool results or as notices, in order."""
    found: list[dict[str, Any]] = []
    for message in messages:
        content = body(str(message.get("content") or ""))
        if message.get("role") == "tool" and content.startswith("{"):
            parsed = cast(dict[str, Any], json.loads(content))
            found += cast(list[dict[str, Any]], parsed.get(JOBS_ATTACHED.text) or [])
        elif message.get("role") == "user" and content.startswith(JOBS.text):
            found += cast(list[dict[str, Any]], json.loads(content[len(JOBS.text) :]))
    return found


async def test_a_lost_attempts_notice_a_later_result_superseded_is_not_given(
    tmp_path: Path,
) -> None:
    """A restarted job's lost attempt makes a notice, which says the job runs on; its
    making outlasts the tool result that began it, and the job ends just after the
    listing it was made from. The next tool call's result shows the job ended, so that
    notice, older, is not given beside it; the job's own notice, on the result after,
    says how it ended, with the lost attempt."""
    restarted = restarted_job()
    assert restarted.job is not None
    finished = execution(state=ExecutionState.SUCCEEDED).model_copy(update={"job": restarted.job})

    class EndingWorker(HeldWorker):
        async def jobs(
            self, context: ExecutionContext, *, limit: int = 100, after: str | None = None
        ) -> JobListing:
            held = self.armed
            listing = await super().jobs(context, limit=limit, after=after)
            if held:
                self.records["exe-1"] = finished  # just after the listing
            return listing

    worker = EndingWorker()
    jobs = tools(worker, tmp_path, SYSTEM_CLOCK, notice_wait=WAIT)

    class Letting(TurnHook):
        """Lets the held listing go as the next tool call is gated, before the job
        notices' own gate waits for its notices."""

        name = "letting"

        async def gate(self, effect: Effect) -> Refusal | None:
            if notices.making is not None:
                worker.released.set()
            return None

    class Model(ScriptedModel):
        async def complete(
            self, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> ModelTurn:
            if not self.requests:
                worker.records["exe-1"] = restarted
                worker.armed = True
            return await super().complete(messages, tools)

    model = Model([status("exe-1", n) for n in range(3)] + [ModelTurn("Done.")])
    toolbox, notices = box(jobs)
    try:
        transcript = await asyncio.wait_for(
            run_task(
                model, toolbox, "watch", run_id="run-1", hooks=[Letting(), notices], max_turns=5
            ),
            2 * SAFETY,
        )
    finally:
        worker.released.set()
    assert transcript.stopped == "answered", transcript.stopped
    assert result_of(model.requests[2], "call-1")["state"] == "succeeded"
    # Each notice as (its job, whether it is a lost attempt's).
    given = [[(n["job_id"], "lost_attempt" in n) for n in job_notices(r)] for r in model.requests]
    assert given == [[], [], [], [("exe-1", False)]], given
    assert set(transcript.delivered_ids("jobs")) == {"exe-1"}
    (ended,) = job_notices(model.requests[3])
    assert (ended["state"], [a["state"] for a in ended["attempts"]]) == ("succeeded", ["lost"])


class Outcome(TurnHook):
    """A child's first outcome at the run's first tool point, ``chars`` long, as one may be
    past its own 5,000-character bound (``delegation.hook``): it takes most of the room the
    point's notices have together (half the output limit), and comes first."""

    name = "outcomes"

    def __init__(self, chars: int) -> None:
        self.chars = chars
        self.given = False

    async def notices(self, point: Point, run: RunView) -> Sequence[Notice]:
        if point != "tool" or self.given:
            return ()
        self.given = True
        return (
            Notice(self.name, ("dlg-1",), "delegation_outcomes", {"summary": "x" * self.chars}),
        )


@pytest.mark.parametrize("then", ["tool", "closing"])
async def test_a_job_notice_its_point_had_no_room_for_comes_at_the_next_point(
    then: str, tmp_path: Path
) -> None:
    """A tool result's notices together take at most half the output limit, and a child's
    outcome before the job's takes nearly all of it: the job notice is not attached. It
    counts as given only once it is, so it comes at the run's next point with room, the
    next tool result or the closing, in this run, not only in the next run."""
    worker = FakeWorker()
    jobs = tools(worker, tmp_path, SYSTEM_CLOCK, notice_wait=WAIT)

    class Model(ScriptedModel):
        async def complete(
            self, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> ModelTurn:
            if not self.requests:
                worker.records["exe-1"] = execution(state=ExecutionState.SUCCEEDED)
            return await super().complete(messages, tools)

    later = [status("exe-1", 1)] if then == "tool" else []
    model = Model([status("exe-1", 0), *later, ModelTurn("Done."), ModelTurn("Done.")])
    toolbox, notices = box(jobs)
    room = toolbox.output_chars // 2
    transcript = await run(model, toolbox, [Outcome(room - 100), notices], max_turns=5)
    assert transcript.stopped == "answered", transcript.stopped
    # The first result carries the outcome, not the job notice; the next point, the job's.
    first = model.requests[1][-1]
    assert "delegation_outcomes" in str(first["content"])
    counts = [noticed(request, "exe-1") for request in model.requests]
    assert counts == [0, 0, 1], counts
    assert "exe-1" in transcript.delivered_ids("jobs")


async def test_a_tool_call_waits_at_its_gate_at_most_as_long_as_a_result_does(
    tmp_path: Path,
) -> None:
    """The recording of an ended job's files outlasts the result that made its notice and
    the next call's gate as well: that call runs once it has waited ``notice_wait`` there
    (``JobNotices.gate``), the call after it waits no more, and the notice rides on the
    first result after the recording ends. ``Gates``, after the job notices' gate, sees
    the recording still under way at the first two calls."""
    worker = FakeWorker()
    jobs = tools(worker, tmp_path, SYSTEM_CLOCK, notice_wait=WAIT)
    recorder = HeldRecorder()
    jobs.recorder = cast(FileRecorder, recorder)

    class Gates(TurnHook):
        name = "gates"

        def __init__(self) -> None:
            self.seen: list[bool] = []

        async def gate(self, effect: Effect) -> Refusal | None:
            self.seen.append(recorder.done)
            return None

    class Model(ScriptedModel):
        async def complete(
            self, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> ModelTurn:
            number = len(self.requests) + 1
            if number == 1:
                worker.records["exe-1"] = execution(state=ExecutionState.SUCCEEDED)
            if number == 4:
                recorder.released.set()  # the recording ends as the model makes its call
                await eventually(lambda: recorder.done)
            return await super().complete(messages, tools)

    model = Model([*(status("exe-1", n) for n in range(4)), ModelTurn("Done.")])
    toolbox, notices = box(jobs)
    gates = Gates()
    try:
        transcript = await run(model, toolbox, [notices, gates], max_turns=6)
    finally:
        recorder.released.set()
    assert transcript.stopped == "answered", transcript.stopped
    assert not recorder.timed_out  # no call waited for the recording
    assert gates.seen[:3] == [False, False, False], gates.seen
    assert [noticed(request, "exe-1") for request in model.requests] == [0, 0, 0, 0, 1]


async def test_a_wait_after_a_lost_attempts_notice_the_run_was_not_given_ends_at_once(
    tmp_path: Path,
) -> None:
    """A restarted job's lost attempt makes its notice at the first tool result, which a
    child's outcome leaves no room for: made but not given, it tells the run nothing, so
    the model's wait for the job ends at once with the loss (``job_lost``), and the notice
    rides on that result."""
    worker = FakeWorker()
    jobs = tools(worker, tmp_path, SYSTEM_CLOCK, notice_wait=WAIT)
    ending: list[asyncio.Task[None]] = []

    async def end_later() -> None:
        # The wait's fallback: a wait the loss did not end ends when the job does.
        await asyncio.sleep(6 * WAIT)
        worker.records["exe-1"] = execution(state=ExecutionState.SUCCEEDED).model_copy(
            update={"job": worker.records["exe-1"].job}
        )

    class Model(ScriptedModel):
        async def complete(
            self, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> ModelTurn:
            if not self.requests:
                worker.records["exe-1"] = restarted_job()  # lost as the model makes its call
            if len(self.requests) == 1:
                ending.append(asyncio.create_task(end_later()))
            return await super().complete(messages, tools)

    wait = ModelTurn(None, (ToolCall("call-1", "wait_jobs", json.dumps({"job_ids": ["exe-1"]})),))
    model = Model([status("exe-1", 0), wait, ModelTurn("Done.")])
    toolbox, notices = box(jobs)
    room = toolbox.output_chars // 2
    try:
        transcript = await run(model, toolbox, [Outcome(room - 100), notices], max_turns=4)
    finally:
        for task in ending:
            task.cancel()
        await asyncio.gather(*ending, return_exceptions=True)
    assert transcript.stopped == "answered", transcript.stopped
    given = [[("lost_attempt" in n) for n in job_notices(r)] for r in model.requests]
    assert given == [[], [], [True]], given  # first left out, then on the wait's result
    assert result_of(model.requests[2], "call-1")["reason"] == "job_lost"


async def test_a_wait_after_a_lost_attempts_notice_the_run_was_given_goes_on(
    tmp_path: Path,
) -> None:
    """The lost attempt's notice rides on the first tool result: the run was told of the
    loss, so the model's wait for the job is not woken by it, and ends when the job does."""
    worker = FakeWorker()
    jobs = tools(worker, tmp_path, SYSTEM_CLOCK, notice_wait=WAIT)

    class Model(ScriptedModel):
        async def complete(
            self, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> ModelTurn:
            if not self.requests:
                worker.records["exe-1"] = restarted_job()  # lost as the model makes its call
            return await super().complete(messages, tools)

    async def end_once_waiting() -> None:
        assert jobs.state is not None
        await eventually(lambda: jobs.state is not None and jobs.state.waits(CONTEXT))
        worker.records["exe-1"] = execution(state=ExecutionState.SUCCEEDED).model_copy(
            update={"job": worker.records["exe-1"].job}
        )

    wait = ModelTurn(None, (ToolCall("call-1", "wait_jobs", json.dumps({"job_ids": ["exe-1"]})),))
    model = Model([status("exe-1", 0), wait, ModelTurn("Done.")])
    toolbox, notices = box(jobs)
    ending = asyncio.create_task(end_once_waiting())
    try:
        transcript = await run(model, toolbox, [notices], max_turns=4)
    finally:
        ending.cancel()
        await asyncio.gather(ending, return_exceptions=True)
    assert transcript.stopped == "answered", transcript.stopped
    assert [("lost_attempt" in n) for n in job_notices(model.requests[1])] == [True]
    assert result_of(model.requests[2], "call-1")["reason"] == "ended"


async def test_a_run_stopped_while_its_notices_are_made_leaves_them_for_the_next(
    tmp_path: Path,
) -> None:
    """The user stops the run while the notices a tool result went on without are still
    being made (the listing is held): the run ends ``cancelled`` and stops their making
    with it, nothing marks them given, and the next run's notices give them."""
    worker = HeldWorker()
    jobs = tools(worker, tmp_path, SYSTEM_CLOCK, notice_wait=WAIT)
    calling = asyncio.Event()

    class Model(ScriptedModel):
        async def complete(
            self, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> ModelTurn:
            if not self.requests:
                worker.records["exe-1"] = execution(state=ExecutionState.SUCCEEDED)
                worker.armed = True
                return await super().complete(messages, tools)
            calling.set()
            await asyncio.Event().wait()  # the user stops the run during this call
            raise AssertionError("the run was not stopped")

    model = Model([status("exe-1", 0)])
    stop = asyncio.Event()
    toolbox, notices = box(jobs)
    stopped = asyncio.create_task(run(model, toolbox, [notices], stop=stop, max_turns=4))
    await asyncio.wait_for(calling.wait(), 2 * SAFETY)
    making = notices.making
    assert making is not None
    assert not making.done()  # the listing is still held
    stop.set()
    stopped.cancel()
    transcript = await stopped
    assert transcript.stopped == "cancelled"
    assert making.cancelled()
    assert worker.stopped
    assert notices.making is None
    assert "exe-1" not in transcript.delivered_ids("jobs")
    later = await tools(worker, tmp_path, SYSTEM_CLOCK).notices()
    assert [notice["job_id"] for notice in later] == ["exe-1"]


async def test_a_tool_results_wait_for_its_notices_is_the_job_tools_clocks(
    tmp_path: Path,
) -> None:
    """The bound of a tool result's wait for its notices is time of the job tools' clock
    (``notice_wait``): the result goes on without them once that clock has moved that
    far, while their making goes on (the listing still held), and their making then
    ends with them."""
    worker = HeldWorker()
    worker.records["exe-1"] = execution(state=ExecutionState.SUCCEEDED)
    worker.armed = True
    clock = FakeClock(datetime.now(UTC))
    jobs = tools(worker, tmp_path, clock, notice_wait=WAIT)
    hook = JobNotices(jobs, max_chars=5_000)
    attached = asyncio.create_task(hook._attached())
    try:
        await eventually(lambda: clock.sleepers == 1, describe="the result's wait")
        assert not attached.done()
        clock.advance(WAIT)
        assert await asyncio.wait_for(attached, SAFETY) == []
        making = hook.making
        assert making is not None
        assert not making.done()  # the listing is still held
        worker.released.set()
        assert [n["job_id"] for n in await making] == ["exe-1"]
    finally:
        worker.released.set()
        attached.cancel()
        await asyncio.gather(attached, return_exceptions=True)


async def test_a_closing_gives_at_most_one_points_notices(tmp_path: Path) -> None:
    """Notices a tool result went on without and those made at the closing are, together,
    at most the 10,000 characters one point gives (``NOTICE_CHARS``); the rest come at
    later points, each once."""
    worker = FakeWorker()
    worker.output = "x" * 5_000
    worker.records = {
        f"exe-{n:02d}": execution(f"exe-{n:02d}", ExecutionState.SUCCEEDED) for n in range(40)
    }
    jobs = tools(worker, tmp_path, SYSTEM_CLOCK)
    hook = JobNotices(jobs, max_chars=5_000)
    # As a tool result that went on without them leaves them, made by the closing.
    hook.making = asyncio.create_task(jobs.notices(max_chars=5_000))
    made = len(await hook.making)
    points: list[list[dict[str, object]]] = []
    while found := await hook._all():
        points.append(found)
    assert len(points[0]) > made  # the closing made more than the result had
    assert all(len(dump(found)) <= NOTICE_CHARS for found in points), [
        len(dump(found)) for found in points
    ]
    given = [str(n["job_id"]) for found in points for n in found]
    assert sorted(given) == sorted(worker.records)  # each once


_JOB: Final = re.compile(r'"job_id":\s*"(exe-[0-9a-f]+)"')


def started(messages: Sequence[Message]) -> str:
    """The job the run started first, as its ``start_job`` result names it."""
    for message in messages:
        if message.get("role") == "tool" and (found := _JOB.search(str(message.get("content")))):
            return found[1]
    raise AssertionError("no job was started")


@pytest.mark.slow  # the worker runs the job as a process of its own
async def test_a_confined_runs_tool_result_goes_on_without_the_notices_it_waits_for(
    harness: Harness, tmp_path: Path
) -> None:
    """The confined path: the runtime's loop asks the host's job notice hook for a tool
    result's notices over the channel, and the run service's job tools make them, with
    ``NOTICE_WAIT_SECONDS``. A job ends while the model makes its second call, and the
    worker's job listing is held (``Held``): that call's result goes on without the
    notice. The listing goes on as the model makes its third call, whose tool call runs
    once the notice is made, and whose result carries it; the run answers, having
    delivered it once."""
    listing = harness.worker.listing

    async def end_and_hold() -> None:
        await harness.end_job("go")
        listing.until = asyncio.Event()

    async def release() -> None:
        assert listing.until is not None
        assert listing.held, "the listing was not held"
        listing.until.set()

    def asked(messages: list[Message]) -> list[tuple[str, Json]]:
        return [call("job_status", job_id=started(messages))]

    try:
        (record,) = await confined(
            harness,
            tmp_path,
            Reply(calls=[start_job("go")]),
            Reply(calls_from=asked, before=end_and_hold),
            Reply(calls_from=asked, before=release),
            Reply("The job ended."),
        )
    finally:
        if listing.until is not None:
            listing.until.set()
    job = started(harness.gateway.main[1])
    assert (record.stopped, record.failure) == ("answered", None)
    assert [noticed(request, job) for request in harness.gateway.main] == [0, 0, 0, 1]
    assert list(record.delivered.get("jobs", [])) == [job]
