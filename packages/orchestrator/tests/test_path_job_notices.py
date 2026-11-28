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
(``jobs.NOTICE_WAIT_SECONDS``); notices that take longer to make go on being made and
come at the next safe point once they are made, never dropped. Each row asserts at its
far end: that the run reached the row's release point while the listing was still held
(so the first tool result did not wait for it), the model call that first saw the job's
notice, that no call saw it twice, and whether the run delivered it, which its
acknowledgement covers; a notice the run never gave waits for the next run.

A held listing is let go at the latest after ``SAFETY`` seconds, so that a tool result
that waits for it shows as a failed row rather than a hung one.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, cast

import pytest

from sandbox_science.contracts import ErrorKind, ExecutionContext, ExecutionState, JobListing
from sandbox_science.orchestrator.hooks import RunView, TurnHook
from sandbox_science.orchestrator.jobs import JobTools
from sandbox_science.orchestrator.loop import run_task
from sandbox_science.orchestrator.model import Message, ModelTurn, ToolSpec
from sandbox_science.orchestrator.notices import JOBS, JOBS_ATTACHED
from sandbox_science.orchestrator.tools import Toolbox
from sandbox_science.orchestrator.worker_client import WorkerAPIError, WorkerClient
from sandbox_science.testing import eventually

from .scripted import ScriptedModel, ToolCall
from .test_jobs import CONTEXT, FakeWorker, execution, tools

WAIT: Final = 1.0
"""The rows' ``notice_wait``: long beside an unheld listing, short beside ``SAFETY``."""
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
    fail."""

    def __init__(self, fails: bool) -> None:
        super().__init__()
        self.fails = fails
        self.armed = False
        self.released = asyncio.Event()
        self.timed_out = False
        self.failed = False

    async def jobs(
        self, context: ExecutionContext, *, limit: int = 100, after: str | None = None
    ) -> JobListing:
        if self.armed:
            self.armed = False
            try:
                await asyncio.wait_for(self.released.wait(), SAFETY)
            except TimeoutError:
                self.timed_out = True
            if self.fails:
                self.failed = True
                raise WorkerAPIError(ErrorKind.INTERNAL, "synthetic listing failure")
        return await super().jobs(context, limit=limit, after=after)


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
    """How many of ``messages`` carry ``job``'s notice: on a tool result or as a notice."""
    found = 0
    for message in messages:
        content = str(message.get("content") or "")
        notices: list[object] = []
        if message.get("role") == "tool" and content.startswith("{"):
            parsed = cast(dict[str, Any], json.loads(content))
            notices = cast(list[object], parsed.get(JOBS_ATTACHED.text) or [])
        elif message.get("role") == "user" and content.startswith(JOBS.text):
            notices = cast(list[object], json.loads(content[len(JOBS.text) :]))
        found += sum(cast(dict[str, Any], n).get("job_id") == job for n in notices)
    return found


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
async def test_a_tool_results_job_notices(case: Case, tmp_path: Path) -> None:
    worker = HeldWorker(case.fails)
    jobs: JobTools = tools(worker, tmp_path, notice_wait=WAIT)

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

    status = json.dumps({"job_id": "exe-1"})
    model = Model(
        [
            *(
                ModelTurn(None, (ToolCall(f"call-{n}", "job_status", status),))
                for n in range(case.calls)
            ),
            ModelTurn("Done."),
        ]
    )
    toolbox = Toolbox(cast(WorkerClient, worker), CONTEXT, features=("jobs",), jobs=jobs)
    hooks: list[TurnHook] = list(toolbox.turn_hooks())
    if case.release == "turn":
        hooks.append(Releasing(worker))
    transcript = await asyncio.wait_for(
        run_task(model, toolbox, "watch", run_id="run-1", hooks=hooks, max_turns=case.calls + 1),
        2 * SAFETY,
    )
    assert transcript.stopped == "answered", transcript.stopped
    # The row let the listing go: the run got there while it was held.
    assert not worker.timed_out
    counts = [noticed(request, "exe-1") for request in model.requests]
    assert next((n + 1 for n, count in enumerate(counts) if count), None) == case.seen_at, counts
    assert max(counts) <= 1, counts  # never given twice
    assert ("exe-1" in transcript.delivered_ids("jobs")) is (case.seen_at is not None)
    if case.seen_at is None:
        # Nothing acknowledged it, so the next run's notices give it.
        later = await tools(worker, tmp_path).notices()
        assert [notice["job_id"] for notice in later] == ["exe-1"]
