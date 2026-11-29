# SPDX-License-Identifier: MIT
"""The job tools' side of restarts: the opt-in, the wake and the notices of a lost attempt."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from sandbox_science.contracts import (
    AttemptFile,
    ErrorInfo,
    ErrorKind,
    Execution,
    ExecutionState,
    JobAttempt,
    JobStatus,
    Result,
)
from sandbox_science.contracts.restarts import RESTART_POLICY
from sandbox_science.contracts.worker import MAX_JOB_RESTARTS
from sandbox_science.orchestrator.consistency.executions import execution_projection
from sandbox_science.orchestrator.jobs import (
    LOST_WAKE,
    RESTART,
    JobTools,
    lost_notice,
    start_job_spec,
    summary,
)
from sandbox_science.orchestrator.worker_client import WorkerAPIError
from sandbox_science.testing import FakeClock, eventually

from .test_jobs import CONTEXT, POLL, FakeWorker, execution, tools


def lost_attempt(job: str = "exe-1", number: int = 1) -> JobAttempt:
    return JobAttempt(
        attempt=number,
        attempt_id=f"att-{number}",
        started_at=datetime.now(UTC) - timedelta(seconds=9),
        lost_at=datetime.now(UTC) - timedelta(seconds=1),
        reason="the sandbox executor incarnation stopped during this attempt",
        stdout_path=f".jobs/{job}/stdout.log",
        stderr_path=f".jobs/{job}/stderr.log",
    )


def restarted(job: str = "exe-1", *, survived: tuple[AttemptFile, ...] | None = None) -> Execution:
    """``job`` with its first attempt lost and its second queued, as the worker has it."""
    base = execution(job, ExecutionState.QUEUED)
    assert base.job is not None
    attempt = lost_attempt(job).model_copy(update={"survived": survived})
    details = base.job.model_copy(
        update={
            "restart": True,
            "attempt": 2,
            "attempts": (attempt,),
            "stdout_path": f".jobs/{job}/attempt-2/stdout.log",
            "stderr_path": f".jobs/{job}/attempt-2/stderr.log",
        }
    )
    return base.model_copy(update={"attempt_id": "att-2", "started_at": None, "job": details})


def ended_lost(job: str = "exe-1", *, restart: bool = False) -> Execution:
    base = execution(job, ExecutionState.LOST)
    message = "the sandbox that was deleted, stopped or replaced stopped during this attempt"
    return base.model_copy(
        update={
            "ended_at": datetime.now(UTC),
            "result": Result(error=ErrorInfo(kind=ErrorKind.INTERNAL, message=message)),
            "job": base.job.model_copy(update={"restart": restart}) if base.job else None,
        }
    )


def test_start_job_offers_restart_with_what_opting_in_states() -> None:
    spec = start_job_spec(())
    described = spec.parameters["properties"]["restart"]
    assert described == {"type": "boolean", "description": RESTART}
    assert "safe to run again" in RESTART
    assert "checkpoints" in RESTART
    assert "starts again from the beginning" in RESTART
    assert f"at most {MAX_JOB_RESTARTS + 1} times in all" in RESTART
    assert "deleted" in RESTART
    assert "never run again" not in spec.description
    assert "unless it was started with restart" in spec.description


@pytest.mark.asyncio
async def test_start_job_passes_the_opt_in_to_the_worker(tmp_path: Path) -> None:
    worker = FakeWorker()
    jobs = tools(worker, tmp_path)
    await jobs.start(
        {"script": "python sweep.py", "purpose": "sweep", "expected_progress": "a cell a minute"}
        | {"restart": True},
        "op-1",
    )
    assert worker.requested[0].restart is True


def test_the_job_view_lists_a_restarted_jobs_attempts() -> None:
    value = summary(
        JobStatus(
            execution=restarted(survived=(AttemptFile(path="ckpt.json", size=2, sha256="a" * 64),))
        ),
        datetime.now(UTC),
    )
    assert value["restart"] is True
    assert value["attempt"] == 2
    [attempt] = cast(list[dict[str, object]], value["attempts"])
    assert attempt["state"] == "lost"
    assert attempt["survived"] == [{"path": "ckpt.json", "size": 2, "sha256": "a" * 64}]
    assert attempt["logs"] == {
        "stdout": ".jobs/exe-1/stdout.log",
        "stderr": ".jobs/exe-1/stderr.log",
    }
    assert value["logs"] == {
        "stdout": ".jobs/exe-1/attempt-2/stdout.log",
        "stderr": ".jobs/exe-1/attempt-2/stderr.log",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", ["restarted", "ended_lost"])
async def test_losing_an_attempt_wakes_a_wait_for_all_jobs(tmp_path: Path, loss: str) -> None:
    worker = FakeWorker()
    worker.records["exe-2"] = execution("exe-2")
    clock = FakeClock(datetime.now(UTC))
    jobs = tools(worker, tmp_path, clock)
    waiting = asyncio.create_task(jobs.wait({"job_ids": ["exe-1", "exe-2"]}, "op"))
    await eventually(lambda: clock.sleepers == 1)
    worker.records["exe-1"] = restarted() if loss == "restarted" else ended_lost()
    clock.advance(POLL)
    text, record = await asyncio.wait_for(waiting, 5)
    value = json.loads(text)
    assert value["reason"] == "job_lost"
    assert value["next"] == LOST_WAKE
    states = {job["job_id"]: job["state"] for job in value["jobs"]}
    assert states == {"exe-1": "queued" if loss == "restarted" else "lost", "exe-2": "running"}
    if loss == "ended_lost":
        assert [e["state"] for e in record["executions"]] == ["lost"]
    assert worker.cancelled == []


async def tell(jobs: JobTools, how: str, notice: str) -> None:
    """Tell the run of a loss by ``notice``: given to its model (attached or offered, as
    the run's notice hook says, ``JobTools.notice_given``), acknowledged by a saved run's
    record, or by the ``job_lost`` result of a wait of its own."""
    if how == "given":
        jobs.notice_given = lambda: {notice}
    elif how == "acknowledged":
        assert jobs.state is not None
        jobs.state.acknowledge(CONTEXT, "saved-run", [notice])
    else:
        text, _ = await asyncio.wait_for(jobs.wait({"job_ids": ["exe-1"]}, "op-first"), 5)
        assert json.loads(text)["reason"] == "job_lost"


@pytest.mark.asyncio
@pytest.mark.parametrize("told", ["given", "acknowledged", "reported"])
async def test_a_wait_begun_after_a_loss_the_run_was_told_of_is_not_woken_by_it(
    tmp_path: Path, told: str
) -> None:
    """The run was told of the attempt's loss before the wait began: by its notice, given
    to its model or acknowledged by a saved run, or by an earlier wait's ``job_lost``
    result. The loss does not wake the wait, which ends when the job does."""
    worker = FakeWorker()
    worker.records["exe-1"] = restarted()
    clock = FakeClock(datetime.now(UTC))
    jobs = tools(worker, tmp_path, clock)
    await tell(jobs, told, "exe-1.lost-1")
    waiting = asyncio.create_task(jobs.wait({"job_ids": ["exe-1"]}, "op"))
    await eventually(lambda: clock.sleepers == 1)
    clock.advance(POLL)
    await eventually(lambda: clock.sleepers == 1 and clock.elapsed == POLL)
    assert not waiting.done()
    finished = execution(state=ExecutionState.SUCCEEDED)
    assert finished.job is not None
    assert worker.records["exe-1"].job is not None
    worker.records["exe-1"] = finished.model_copy(update={"job": worker.records["exe-1"].job})
    clock.advance(POLL)
    text, _ = await asyncio.wait_for(waiting, 5)
    assert json.loads(text)["reason"] == "ended"


@pytest.mark.asyncio
@pytest.mark.parametrize("notice", ["unmade", "made"])
async def test_a_wait_begun_after_a_loss_the_run_was_not_told_of_ends_at_once(
    tmp_path: Path, notice: str
) -> None:
    """The attempt was lost before the wait began, and the run was not told of it: its
    notice is not made yet, or made and not given (as when the result it was for had no
    room for it). The wait ends at once with the loss, as one during it would, and the job
    as it stands. Told of it by that result, the run's next wait goes on."""
    worker = FakeWorker()
    worker.records["exe-1"] = restarted()
    clock = FakeClock(datetime.now(UTC))
    jobs = tools(worker, tmp_path, clock)
    if notice == "made":
        assert [n["notice_id"] for n in await jobs.notices()] == ["exe-1.lost-1"]
    text, _ = await asyncio.wait_for(jobs.wait({"job_ids": ["exe-1"]}, "op"), 5)
    value = json.loads(text)
    assert (value["reason"], value["next"]) == ("job_lost", LOST_WAKE)
    assert [job["state"] for job in value["jobs"]] == ["queued"]
    waiting = asyncio.create_task(jobs.wait({"job_ids": ["exe-1"]}, "op"))
    try:
        await eventually(lambda: clock.sleepers == 1)
        clock.advance(POLL)
        await eventually(lambda: clock.sleepers == 1 and clock.elapsed == POLL)
        assert not waiting.done()
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


class AwayWorker(FakeWorker):
    """The fake worker, which refuses to read a job while ``away``, as while it restarts."""

    def __init__(self) -> None:
        super().__init__()
        self.away = False
        self.refused = 0

    async def job_status(self, job: str, *, project_id: str) -> JobStatus:
        if self.away:
            self.refused += 1
            raise WorkerAPIError(ErrorKind.UNAVAILABLE, "the worker restarts")
        return await super().job_status(job, project_id=project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("told", [False, True])
async def test_a_wait_begun_while_the_worker_is_away_starts_from_its_first_answer(
    tmp_path: Path, told: bool
) -> None:
    """The worker does not answer as the wait begins, as while it restarts, and the
    attempt's loss is in its record when it answers: the wait starts from that answer as
    from the losses the run was told of. One the run was not told of ends the wait at
    once (``job_lost``); one it was told of, by the notice its model was given, does not
    wake it."""
    worker = AwayWorker()
    worker.records["exe-1"] = restarted()
    clock = FakeClock(datetime.now(UTC))
    jobs = tools(worker, tmp_path, clock)
    if told:
        await tell(jobs, "given", "exe-1.lost-1")
    worker.away = True
    waiting = asyncio.create_task(jobs.wait({"job_ids": ["exe-1"]}, "op"))
    try:
        # Away for the wait's start and its first read, which waits a poll to read again.
        await eventually(lambda: worker.refused == 2 and clock.sleepers == 1)
        worker.away = False
        clock.advance(POLL)
        if told:
            await eventually(lambda: clock.sleepers == 1 and clock.elapsed == POLL)
            assert not waiting.done()
        else:
            text, _ = await asyncio.wait_for(waiting, 5)
            value = json.loads(text)
            assert (value["reason"], value["next"]) == ("job_lost", LOST_WAKE)
            assert [job["state"] for job in value["jobs"]] == ["queued"]
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("told", [False, True])
async def test_a_wait_for_a_job_that_ended_lost_says_whether_the_run_was_told(
    tmp_path: Path, told: bool
) -> None:
    """A job that ended lost before the wait began ends the wait at once, as an ended
    job does: as its loss (``job_lost``) when the run was not told of it, as its end
    (``ended``) when its notice told it."""
    worker = FakeWorker()
    worker.records["exe-1"] = ended_lost()
    jobs = tools(worker, tmp_path)
    if told:
        await tell(jobs, "given", "exe-1")
    text, _ = await asyncio.wait_for(jobs.wait({"job_ids": ["exe-1"]}, "op"), 5)
    value = json.loads(text)
    assert value["reason"] == ("ended" if told else "job_lost")
    assert [job["state"] for job in value["jobs"]] == ["lost"]
    assert "next" not in value


@pytest.mark.asyncio
async def test_a_wait_on_another_live_runs_job_ends_for_a_loss_it_was_not_told_of(
    tmp_path: Path,
) -> None:
    """Run-2, live, started the job, whose first attempt was lost, and run-1, in the same
    environment, waits on it, as a child on its parent's job: the loss's notice is
    run-2's to give, never run-1's, so run-1's wait ends at once with the loss. Told of it
    by that result, run-1's next wait goes on, and is not woken by the loss again."""
    worker = FakeWorker()
    worker.records["exe-1"] = restarted()
    clock = FakeClock(datetime.now(UTC))
    jobs = tools(worker, tmp_path, clock)  # run-1's
    assert jobs.state is not None
    jobs.state.origin(CONTEXT, "exe-1", "run-2")
    jobs.state.heartbeat(CONTEXT, "run-2")
    assert jobs.state.pending(CONTEXT, "run-1", ["exe-1.lost-1"]) == []  # run-2's notice
    text, _ = await asyncio.wait_for(jobs.wait({"job_ids": ["exe-1"]}, "op"), 5)
    assert json.loads(text)["reason"] == "job_lost"
    waiting = asyncio.create_task(jobs.wait({"job_ids": ["exe-1"]}, "op-2"))
    try:
        await eventually(lambda: clock.sleepers == 1)
        clock.advance(POLL)
        await eventually(lambda: clock.sleepers == 1 and clock.elapsed == POLL)
        assert not waiting.done()
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_lost_attempt_is_noticed_once_with_its_restart(tmp_path: Path) -> None:
    worker = FakeWorker()
    worker.records["exe-1"] = restarted()
    jobs = tools(worker, tmp_path)
    [notice] = await jobs.notices()
    assert notice["notice_id"] == "exe-1.lost-1"
    assert notice["job_id"] == "exe-1"
    assert notice["state"] == "queued"
    assert str(notice["restart"]) == RESTART_POLICY.restarting(2, 0)
    lost = notice["lost_attempt"]
    assert isinstance(lost, dict)
    lost = cast(dict[str, object], lost)
    assert "incarnation" in str(lost["reason"])
    assert str(lost["survived"]).startswith("not known yet")
    assert await jobs.notices() == []
    # Unacknowledged, it comes again to the next run; acknowledged, never.
    again = tools(worker, tmp_path)
    assert [n["notice_id"] for n in await again.notices()] == ["exe-1.lost-1"]
    assert again.state is not None
    again.state.acknowledge(CONTEXT, "saved-run", ["exe-1.lost-1"])
    assert await tools(worker, tmp_path).notices() == []


@pytest.mark.asyncio
async def test_another_live_runs_lost_attempt_is_its_own(tmp_path: Path) -> None:
    worker = FakeWorker()
    worker.records["exe-1"] = restarted()
    owner = tools(worker, tmp_path)
    assert owner.state is not None
    owner.state.origin(CONTEXT, "exe-1", "run-owner")
    owner.state.heartbeat(CONTEXT, "run-owner")
    assert owner.state.pending(CONTEXT, "run-1", ["exe-1.lost-1"]) == []
    assert owner.state.pending(CONTEXT, "run-owner", ["exe-1.lost-1"]) == ["exe-1.lost-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_a_job_that_ended_lost_says_why_it_was_not_restarted(
    tmp_path: Path, restart: bool
) -> None:
    worker = FakeWorker()
    worker.records["exe-1"] = ended_lost(restart=restart)
    [notice] = await tools(worker, tmp_path).notices()
    assert notice["state"] == "lost"
    if restart:
        assert str(notice["restart"]).startswith("not restarted again after 0 restart(s)")
    else:
        assert "was not started with restart" in str(notice["restart"])
    assert str(notice["survived"]).startswith("not checked: files of the session workspace")


def test_the_review_sees_one_execution_with_its_lost_attempts() -> None:
    record = restarted().model_dump(mode="json")
    payload, _ = execution_projection(record)
    assert payload["execution_id"] == "exe-1"
    assert payload["attempt_id"] == "att-2"
    assert payload["attempt"] == 2
    [lost] = cast(list[dict[str, object]], payload["lost_attempts"])
    assert lost["attempt_id"] == "att-1"
    plain, _ = execution_projection(execution().model_dump(mode="json"))
    assert "lost_attempts" not in plain


def test_the_job_view_adds_the_lost_attempts_time() -> None:
    record = restarted()
    assert record.job is not None
    [lost] = record.job.attempts
    assert lost.started_at is not None
    ran = (lost.lost_at - lost.started_at).total_seconds()
    value = summary(JobStatus(execution=record), datetime.now(UTC))
    # The second attempt waits: only the first's running time counts, once.
    assert value["elapsed_total_seconds"] == pytest.approx(ran)
    now = datetime.now(UTC)
    waited = cast(float, value["waiting_seconds"])
    assert waited == pytest.approx((now - lost.started_at).total_seconds() - ran, abs=1.0)
    assert "The time limit applies to each attempt" in RESTART


def test_the_total_counts_each_attempts_own_running_time_once() -> None:
    now = datetime.now(UTC)
    submitted = now - timedelta(seconds=10)
    record = restarted()
    assert record.job is not None
    lost = record.job.attempts[0].model_copy(
        update={"started_at": submitted, "lost_at": submitted + timedelta(seconds=8)}
    )
    record = record.model_copy(
        update={
            "submitted_at": submitted,
            "job": record.job.model_copy(update={"attempts": (lost,)}),
        }
    )
    value = summary(JobStatus(execution=record), now)
    assert value["elapsed_total_seconds"] == pytest.approx(8)  # not 18
    assert value["waiting_seconds"] == pytest.approx(2)
    assert value["elapsed_seconds"] == pytest.approx(2)  # the waiting attempt's, from its queue


def test_the_notice_and_description_say_what_the_policy_does() -> None:
    assert RESTART_POLICY.description() == RESTART
    base = restarted()
    assert base.job is not None
    attempts = tuple(
        lost_attempt(number=n).model_copy(update={"sent": n % 2 == 1}) for n in range(1, 6)
    )
    record = base.model_copy(
        update={"job": base.job.model_copy(update={"attempt": 6, "attempts": attempts})}
    )
    notice = lost_notice(record, attempts[-1])
    assert notice["restart"] == RESTART_POLICY.restarting(6, 3)
    assert "attempt 6" in str(notice["restart"])
    assert f"3 of at most {RESTART_POLICY.max_runs} times" in str(notice["restart"])
    for row in RESTART_POLICY.losses:
        assert row.happened in RESTART
