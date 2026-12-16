# SPDX-License-Identifier: MIT
"""Every way a main run ends, walked end to end (the run-service spec RS-6 to RS-16 and
the ``stopped`` event of its RS-14).

``ENDINGS`` is the table: one row per stop reason a main run's code can assign, with
what the specification says is observable once the run has ended. Each row is driven
through the run service against the in-process worker and the scripted gateway of
``loop_harness``, once with the loop in the service's own process (``direct``) and once
with it in the confined runtime, whose hooks reach the host over the in-memory channel
(``confined``). The test then reads what is left: the saved record, the ``stopped``
event, the research work's state, the message queue, whether a report round was taken,
what the service starts next without the user, and what the session's next run is given
first. ``UNWRITTEN`` names the stop reasons no row drives yet, and why.

A row's ``known`` names the checks the code fails today, each with the audit's
identifier (the path audit of 2026-11-27: V-nn are its violations, I-n its invariants;
"decision:" an open owner decision, asserted as the auditor recommends). Such a case is
``xfail(strict=True, raises=KnownViolationError)``: it raises that only when exactly
those checks fail, so any other failure is a plain failure, and it fails loudly the day
the behaviour is fixed. The cross cases after the table walk the transitions the audit's violations
name, in the same way.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import sys
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, cast

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from pydantic import JsonValue

from sandbox_science.contracts import ErrorKind, new_id
from sandbox_science.contracts.environment_claims import EnvironmentClaim, EnvironmentClaimResult
from sandbox_science.contracts.restarts import RESTART_POLICY
from sandbox_science.contracts.worker import TERMINAL_STATES
from sandbox_science.orchestrator import environment_claim
from sandbox_science.orchestrator.agent_messages import WAIT_MAX
from sandbox_science.orchestrator.chat import salvage_of, session_lease
from sandbox_science.orchestrator.confinement import paid
from sandbox_science.orchestrator.confinement.host import REPLY_SECONDS, HostLoops, Prepared
from sandbox_science.orchestrator.confinement.models import (
    CallbackGateway,
    CallbackModel,
    RuntimeModels,
)
from sandbox_science.orchestrator.confinement.runtime_loop import RemoteLog, RuntimeLoops
from sandbox_science.orchestrator.confinement.transport import Capability, Channel, TransportError
from sandbox_science.orchestrator.consistency.models import ReviewConfig
from sandbox_science.orchestrator.context import agent
from sandbox_science.orchestrator.context.history import Archive, Entry, RunArchive, body
from sandbox_science.orchestrator.context.history.delegated import delegated_compaction
from sandbox_science.orchestrator.context.history.geometry import DEFAULT_SHARES
from sandbox_science.orchestrator.context.history.operations import ToolJournal
from sandbox_science.orchestrator.continuity import auto_recovery
from sandbox_science.orchestrator.continuity.auto_recovery import interruption
from sandbox_science.orchestrator.continuity.records import Work, WorkRecords
from sandbox_science.orchestrator.continuity.resources import ResourceRequests
from sandbox_science.orchestrator.continuity.transient import RetryPolicy
from sandbox_science.orchestrator.delegation.environments import WALL_TIME
from sandbox_science.orchestrator.delegation.hook import Child, ChildEnd
from sandbox_science.orchestrator.delegation.records import Delegation, DelegationRecords
from sandbox_science.orchestrator.finalization import PLACEHOLDER, record_and_acknowledge
from sandbox_science.orchestrator.harness import Admitted, Role, RunRequest, admit
from sandbox_science.orchestrator.hooks import REFUSED, SALVAGED, Notice, contribute
from sandbox_science.orchestrator.jobstate import lost_notice_id, notice_job
from sandbox_science.orchestrator.loop import MAX_TURNS, RUNAWAY, Transcript
from sandbox_science.orchestrator.model import ChatModel, ModelGateway
from sandbox_science.orchestrator.notices import (
    FRAMINGS,
    NOTICES_MAY_REPEAT,
    REPORT,
    SUPERVISOR,
)
from sandbox_science.orchestrator.plan_tools import went_on
from sandbox_science.orchestrator.projects import ProjectError, ProjectStore, RunRecord, run_name
from sandbox_science.orchestrator.questions import Questions
from sandbox_science.orchestrator.repeated_notices import NoticesMayRepeat, repeated_after
from sandbox_science.orchestrator.runstate import RunEvent
from sandbox_science.orchestrator.service import LogSink, RunService
from sandbox_science.orchestrator.session_plans import SessionPlans
from sandbox_science.orchestrator.tools import Toolbox
from sandbox_science.orchestrator.worker_client import WorkerAPIError, WorkerClient
from sandbox_science.testing import eventually
from sandbox_science.worker import sandbox_processes
from sandbox_science.worker.app import create_app
from sandbox_science.worker.artifacts import Blobs
from sandbox_science.worker.backends import LocalBackend
from sandbox_science.worker.lifecycle import EnvironmentLifecycle
from sandbox_science.worker.manager import ExecutionManager
from sandbox_science.worker.settings import LocalBackendSettings
from sandbox_science.worker.store import Store
from sandbox_science.worker.timeouts import MANAGER_TIMEOUTS

from .loop_harness import (
    API_KEY,
    POLICY,
    PROJECT,
    SESSION,
    TOKEN,
    USER_HEADER,
    USER_PLANS,
    Gateway,
    Harness,
    Lineage,
    Reply,
    Worker,
    call,
    start_job,
)
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker
from .test_delegation import delegating as delegating
from .test_delegation import submitted, wait
from .test_delegation_tasks import DONE
from .test_run_service import Gate, runs, serving

Json = dict[str, Any]
Way = Literal["direct", "confined"]
WAYS: Final[tuple[Way, ...]] = ("direct", "confined")
Next = Literal["nothing", "recovery", "continuation", "chat"]
Relay = Callable[[Capability, JsonValue], Awaitable[JsonValue]]
Forge = Callable[[Capability, JsonValue, Relay], Awaitable[JsonValue]]
TASK: Final = "Go on"
"""The user's message that starts each case's run."""
NEXT: Final = "Next."
"""The user's next message, after the run ended."""
NEW_ATTEMPT: Final = "new-attempt"
"""How ``given`` names the notice that opens a Resume's attempt (``continuity.hook``)."""


class KnownViolationError(Exception):
    """The checks a case fails today, as the audit found them."""


def verdict(found: Mapping[str, str | None], known: Mapping[str, str]) -> None:
    """Fail plainly on a check that fails and is not known; raise ``KnownViolationError`` when the
    known checks, and only those, fail; pass when every check holds, which a strict
    ``xfail`` turns into a failure: the behaviour was fixed, and ``known`` is stale."""
    unexpected = [failure for name, failure in found.items() if failure and name not in known]
    assert not unexpected, unexpected
    fixed = [name for name in known if not found.get(name)]
    assert not fixed or len(fixed) == len(known), f"now holds, no longer known: {fixed}"
    failing = [f"{known[name]} ({found[name]})" for name in known if found.get(name)]
    if failing:
        raise KnownViolationError("; ".join(failing))


def expected_to_fail(known: Mapping[str, str]) -> list[pytest.MarkDecorator]:
    if not known:
        return []
    reason = "; ".join(dict.fromkeys(known.values()))
    return [pytest.mark.xfail(strict=True, raises=KnownViolationError, reason=reason)]


# --- What a case drives ------------------------------------------------------------------


@dataclass
class Case:
    """One case's run, as it is driven: the session's service and the gate a scripted
    reply may wait at."""

    harness: Harness
    service: RunService
    monkeypatch: pytest.MonkeyPatch
    gate: Gate = field(default_factory=Gate)
    claims: Claims | None = None

    def work(self) -> Work:
        """The research work of the run that holds the session."""
        lease = self.service.runs.lease(PROJECT, SESSION)
        assert lease is not None
        works = WorkRecords(self.service.stores.projects.control)
        found = works.for_run(PROJECT, SESSION, lease.run)
        assert found is not None
        return found


Step = Callable[[Case], Coroutine[Any, Any, None]]

BUDGET_REFUSAL: Final = json.dumps(
    {"error": {"type": "budget_exceeded", "message": "Budget has been exceeded: 1.0 > 1.0"}}
)
"""LiteLLM's refusal of a call for its key's budget."""
CONTEXT_REFUSAL: Final = json.dumps(
    {"error": {"code": "context_length_exceeded", "message": "The input is too long."}}
)
"""An OpenAI-compatible refusal of a call for the model's context."""


async def priced_earlier(case: Case) -> None:
    """A project whose earlier run spent past its configured daily cost limit (RS-6a)."""
    await case.harness.run("run-priced", [Reply("A priced answer.", cost="0.75")])
    case.service.runs.set_cost_limit(PROJECT, 0.5)


def activate_plan(harness: Harness) -> None:
    """The user's plan for the session, active, with its one step still to work."""
    harness.user_plan()
    documents = harness.documents()
    try:
        plans = SessionPlans(documents)
        current = plans.current(USER_PLANS)
        assert current is not None
        head = current.head
        plans.set_status(
            USER_PLANS,
            "user-activates",
            head.ref,
            head.status_revision,
            head.progress_cursor,
            "active",
            "USER steering",
        )
    finally:
        documents.close()


async def planned(case: Case) -> None:
    activate_plan(case.harness)


async def cancel_at_gate(case: Case) -> None:
    """The user cancels while the run's model call waits at the gate (RS-11)."""
    await asyncio.wait_for(case.gate.entered.wait(), 20)
    lease = case.service.runs.lease(PROJECT, SESSION)
    assert lease is not None
    case.service.runs.cancel(PROJECT, SESSION, lease.run)
    await case.service.maintenance_tick()  # the service reads the user's cancel
    case.gate.release.set()


async def shut_down_at_gate(case: Case) -> None:
    """The service shuts down while the run's model call waits (RS-12)."""
    await asyncio.wait_for(case.gate.entered.wait(), 20)
    await case.service.close()
    case.gate.release.set()


async def bridge_lost_at_gate(case: Case) -> None:
    """The runtime's connection is lost while the run's model call waits: the service
    ends as for a shutdown, with the loss marked transient (D100)."""
    case.service.lost = "bridge_loss"
    await shut_down_at_gate(case)


async def block_work(case: Case) -> None:
    """An operator blocks the run's work while its model call is out (tree recovery)."""
    work = case.work()
    WorkRecords(case.service.stores.projects.control).block(
        PROJECT, SESSION, work.work, "operator_block"
    )


async def stop_work(case: Case) -> None:
    """The user stops the run's work from the research tree while its model call is out."""
    work = case.work()
    WorkRecords(case.service.stores.projects.control).stop(PROJECT, SESSION, work.work)


async def lower_memory_ceiling(case: Case) -> None:
    """The run's working state passes its ceiling at its next model call. The ceiling,
    64 MiB, has no setting, so the one injection that patches a constant lowers it while
    the model call is out (the fixture of ``test_confinement_loop`` patches the property
    that checks it instead)."""
    case.monkeypatch.setattr(agent, "VIEW_BYTES", 1)


@dataclass
class Claims:
    """The worker's environment claims, as a managed environment answers them, through
    the harness's worker client: the in-process worker's environments are unmanaged. While
    ``away``, the worker does not answer, as while its Pod restarts."""

    away: bool = False
    replaced: bool = False
    """Whether the environment has another sandbox now, which ends the claim."""
    replace_at: int | None = None
    """The call from which the environment has another sandbox."""
    calls: int = 0
    failed: int = 0

    async def claim(self, request: EnvironmentClaim) -> EnvironmentClaimResult:
        self.calls += 1
        if self.away:
            self.failed += 1
            raise WorkerAPIError(ErrorKind.UNAVAILABLE, "cannot reach the worker: synthetic")
        if not request.seconds:
            return EnvironmentClaimResult(
                environment_id=request.context.environment_id, state="released"
            )
        return EnvironmentClaimResult(
            environment_id=request.context.environment_id,
            state="held",
            sandbox_id="ss-other"
            if self.replaced or (self.replace_at is not None and self.calls >= self.replace_at)
            else "ss-synthetic",
            expires_at=datetime.now(UTC) + timedelta(seconds=request.seconds),
        )


WINDOW: Final = 3.0
"""The outage window a case gives the run, in place of minutes (``OUTAGE_SECONDS``): long
beside any stall of a loaded test machine's event loop, which the claim would otherwise
take for a lapse (renewals stop for longer than the window and its renewal interval)."""


async def managed_claims(case: Case) -> None:
    """The session's environment is managed: its root holds a claim, renewed often, with
    a short outage window (the claim's own module constants, the run's pace)."""
    claims = Claims()
    case.monkeypatch.setattr(environment_claim, "RENEW_SECONDS", WINDOW / 15)
    case.monkeypatch.setattr(environment_claim, "OUTAGE_SECONDS", WINDOW)
    case.monkeypatch.setattr(case.service.harness.client, "claim_environment", claims.claim)
    case.claims = claims


async def worker_away(case: Case) -> None:
    """The worker stops answering while the run's model call is out, for longer than the
    outage window: the claim gives up, and the run is interrupted, marked transient. The
    worker answers again once the run has ended."""
    assert case.claims is not None
    case.claims.away = True
    control = case.service.stores.projects.control
    run = case.work().current
    await eventually(lambda: interruption(control, PROJECT, SESSION, run) is not None, timeout=20)


async def claim_replaced(case: Case) -> None:
    """The environment's sandbox is replaced while the run's model call is out: the worker
    ends the claim, which interrupts the run, and nothing marks it transient."""
    assert case.claims is not None
    case.claims.replaced = True
    control = case.service.stores.projects.control
    run = case.work().current
    await eventually(lambda: interruption(control, PROJECT, SESSION, run) is not None, timeout=20)


async def stop_while_worker_away(case: Case) -> None:
    """The worker stops answering while the run's model call waits, and the user stops the
    run inside the outage window: the user's stop wins. The worker answers again once the
    run has ended."""
    assert case.claims is not None
    await asyncio.wait_for(case.gate.entered.wait(), 20)
    case.claims.away = True
    await eventually(lambda: case.claims is not None and case.claims.failed >= 2, timeout=20)
    await cancel_at_gate(case)
    await worker_back(case)


async def worker_back(case: Case) -> None:
    task = case.service.active[PROJECT, SESSION].task
    assert task is not None
    await eventually(task.done, timeout=20)
    assert case.claims is not None
    case.claims.away = False


async def interrupted_reply(kind: Capability, value: JsonValue, runtime: Relay) -> JsonValue:
    """A runtime that answers its attempt ``interrupted`` (V-18), after running it."""
    reply = await runtime(kind, value)
    if kind is Capability.RUN and isinstance(reply, dict):
        return {**reply, "interrupted": True, "state": None}
    return reply


# --- The table -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Ending:
    """One way a main run ends, and what the specification says is left of it."""

    name: str
    stopped: str
    """The run's ``stopped``, in its record and its ``stopped`` event."""
    script: Callable[[Case], Sequence[Reply]]
    saved: bool = True
    """Whether a run record is saved (RS-11: a cancelled run's is; RS-16: an interrupted
    run has none)."""
    answer: str | None = None
    final_text: str | None = None
    failure: str | None = None
    reason: str | None = None
    """The ``stopped`` event's ``reason``, for the endings that give one."""
    owed: frozenset[str] = frozenset()
    """The work the run leaves owed, which its ``stopped`` event names (I2): ``jobs``,
    ``children``, ``messages``, ``questions``, ``plan``, ``findings``."""
    report: bool = False
    """Whether the run took a report round: every limit does (the owner's rule)."""
    work: tuple[str, str | None] = ("completed", "answered")
    """The research work's state and reason once the run ended."""
    messages: str = "delivered"
    """The state the run's message is left in."""
    next: Next = "nothing"
    """What the service starts next without the user."""
    given: tuple[str, ...] = (TASK, NEXT)
    """What the session's next run is given first (``Left.given``)."""
    setup: Step | None = None
    during: Step | None = None
    max_turns: int = MAX_TURNS
    runtime: Forge | None = None
    """How the confined runtime answers the host, where a case forges its answers."""
    known: Mapping[str, str] = field(default_factory=dict[str, str])
    """Checks the code fails today, each with the audit's identifier, for both ways."""
    confined_known: Mapping[str, str] = field(default_factory=dict[str, str])
    """Further checks the confined arrangement fails today."""
    ways: tuple[Way, ...] = WAYS

    def known_in(self, way: Way) -> dict[str, str]:
        return {**self.known, **(self.confined_known if way == "confined" else {})}


LIMIT_REPORTS: Final = "V-04: this limit ends the run without a report round"
HELD_UNSAID: Final = "I2, V-06: the stopped event does not name the message it leaves held"
PLAN_UNSAID: Final = "I2: the stopped event does not name the active plan's workable steps"
UNEXPLAINED: Final = "I2: the stopped event says neither why nothing starts next nor what to do"
RESENT: Final = "V-08: a Resume sends the saved task again as a new user message"


ENDINGS: Final[tuple[Ending, ...]] = (
    Ending(
        "answered",
        "answered",
        lambda case: [Reply("Done.")],
        answer="Done.",
        final_text="Done.",
    ),
    Ending(
        "answered_with_plan_open",
        "answered",
        lambda case: [Reply("First."), Reply("Second.")],
        setup=planned,
        answer="Second.",
        final_text="Second.",
        owed=frozenset({"plan"}),
        given=("digest", "plans", TASK, "plans-went-on", "plans", NEXT),
        known={"owed": PLAN_UNSAID},
    ),
    Ending(
        "turn_limit",
        "turn_limit",
        lambda case: [Reply(calls=[call("plan_read")])],
        max_turns=1,
        reason="check_in",
        report=True,
        work=("paused", "turn_limit"),
        known={"report": LIMIT_REPORTS},
    ),
    Ending(
        "runaway",
        "runaway",
        lambda case: [
            *(Reply(calls=[call("no_such_tool")]) for _ in range(RUNAWAY)),
            Reply("The report."),
        ],
        answer="The report.",
        final_text="The report.",
        reason="same_error",
        report=True,
        work=("paused", "runaway"),
        given=(TASK, "error-streak", "report", NEXT),
    ),
    Ending(
        "context_limit_overflow",
        "context_limit",
        lambda case: [Reply(status=400, error=CONTEXT_REFUSAL)],
        reason="overflow",
        report=True,
        work=("paused", "context_limit"),
        messages="held",
        known={"report": LIMIT_REPORTS},
    ),
    Ending(
        "gateway_budget",
        "gateway_budget",
        lambda case: [Reply(status=400, error=BUDGET_REFUSAL)],
        report=True,
        work=("paused", "gateway_budget"),
        messages="held",
        known={"report": LIMIT_REPORTS, "explained": UNEXPLAINED},
    ),
    Ending(
        "gateway_budget_local",
        "gateway_budget",
        lambda case: [],  # the journal refuses the call before it is sent
        setup=priced_earlier,
        report=True,
        work=("paused", "gateway_budget"),
        messages="held",
        given=(),  # the limit is still reached: the next run's call is refused too
        known={"report": LIMIT_REPORTS, "explained": UNEXPLAINED},
    ),
    Ending(
        "gateway_budget_after_going_on",
        "gateway_budget",
        lambda case: [Reply("First."), Reply(status=400, error=BUDGET_REFUSAL)],
        setup=planned,
        answer="First.",
        report=True,
        work=("paused", "gateway_budget"),
        owed=frozenset({"plan"}),
        given=("digest", "plans", TASK, "plans-went-on", "plans", NEXT),
        known={
            "record": "V-07: a halt after a go-on closes on the mid-plan status as the final text",
            "event": "V-07: a halt after a go-on closes on the mid-plan status as the final text",
            "report": LIMIT_REPORTS,
            "owed": PLAN_UNSAID,
            "explained": UNEXPLAINED,
        },
    ),
    Ending(
        "memory_limit",
        "memory_limit",
        lambda case: [
            Reply(calls=[call("plan_read")], before=lambda: lower_memory_ceiling(case)),
        ],
        report=True,
        work=("paused", "memory_limit"),
        given=(),  # the ceiling stays lowered: the next run cannot call either
        known={"report": LIMIT_REPORTS, "explained": UNEXPLAINED},
    ),
    Ending(
        "error",
        "error",
        lambda case: [Reply(status=400, error="a malformed request")],
        failure="model",
        work=("paused", "error"),
        messages="held",
    ),
    Ending(
        "error_transient",
        "error",
        lambda case: [Reply(status=500)],
        failure="model",
        work=("paused", "error"),
        messages="held",
        next="recovery",
        given=(TASK, NEW_ATTEMPT, "redelivered"),
        known={"given": RESENT},
    ),
    Ending(
        "cancelled",
        "cancelled",
        lambda case: [Reply("Never.", before=case.gate)],
        during=cancel_at_gate,
        work=("stopped", "cancelled"),
        messages="held",
        owed=frozenset({"messages"}),
        # Stop really stops: the next message is answered alone (the owner, 2026-12-15).
        known={"owed": HELD_UNSAID},
    ),
    Ending(
        "work_stopped",
        "cancelled",
        lambda case: [Reply(calls=[call("plan_read")], before=lambda: stop_work(case))],
        work=("stopped", "user_stop"),
    ),
    Ending(
        "recovery_blocked",
        "recovery_blocked",
        lambda case: [Reply(calls=[call("plan_read")], before=lambda: block_work(case))],
        work=("blocked", "operator_block"),
        known={
            "work": "new: the attempt's finish turns the operator's block into a pause, "
            "its reason lost (continuity/records.py:405-409)",
            "explained": UNEXPLAINED,
        },
    ),
    Ending(
        "interrupted",
        "interrupted",
        lambda case: [Reply("Never.", before=case.gate)],
        during=shut_down_at_gate,
        saved=False,
        work=("blocked", "interrupted"),
        messages="held",
        owed=frozenset({"messages"}),
        known={"owed": HELD_UNSAID, "explained": UNEXPLAINED},
    ),
    Ending(
        "interrupted_bridge_loss",
        "interrupted",
        lambda case: [Reply("Never.", before=case.gate)],
        during=bridge_lost_at_gate,
        saved=False,
        work=("blocked", "interrupted"),
        messages="held",
        owed=frozenset({"messages"}),
        next="recovery",
        given=(TASK, NEW_ATTEMPT, "redelivered"),
        known={"owed": HELD_UNSAID, "given": RESENT},
    ),
    Ending(
        "interrupted_worker_away",
        "interrupted",
        lambda case: [Reply("Never.", before=lambda: worker_away(case))],
        setup=managed_claims,
        during=worker_back,
        saved=False,
        reason="worker_unreachable",
        work=("blocked", "interrupted"),
        messages="held",
        owed=frozenset({"messages"}),
        next="recovery",
        given=(TASK, NEW_ATTEMPT, "redelivered"),
        known={"owed": HELD_UNSAID, "given": RESENT},
    ),
    Ending(
        "interrupted_claim_ended",
        "interrupted",
        lambda case: [Reply("Never.", before=lambda: claim_replaced(case))],
        setup=managed_claims,
        during=worker_back,
        saved=False,
        reason="environment_claim_ended",
        work=("blocked", "interrupted"),
        messages="held",
        owed=frozenset({"messages"}),
        known={"owed": HELD_UNSAID},
    ),
    Ending(
        "cancelled_while_worker_away",
        "cancelled",
        lambda case: [Reply("Never.", before=case.gate)],
        setup=managed_claims,
        during=stop_while_worker_away,
        work=("stopped", "cancelled"),
        messages="held",
        owed=frozenset({"messages"}),
        # Stop really stops: the next message is answered alone (the owner, 2026-12-15).
        known={"owed": HELD_UNSAID},
    ),
    Ending(
        "interrupted_by_its_runtime",
        "interrupted",
        lambda case: [Reply("Done.")],
        runtime=interrupted_reply,
        saved=False,
        work=("blocked", "interrupted"),
        ways=("confined",),
        known={"explained": UNEXPLAINED},
    ),
)

UNWRITTEN: Final[Mapping[str, str]] = {
    "answered_after_hold": "needs the reviewer and the hold mode of test_hold_round through "
    "the run service; not built here",
    "plan_unread": "the Plans retry stops the run only with no room in a folding run's view "
    "(loop.py:624-626); no fixture brings a service run to its view's limit at a closing",
    "context_limit_non_folding": "a main run with durable records always folds "
    "(harness.py:1152); only a run without stores ends this way",
    "context_limit_breaker_irreducible_start": "the fold engine's breaker and geometry stops "
    "need a gateway whose limits make folds free too little; test_history_folds drives them "
    "below the service",
    "context_limit_research_state": "needs current ledger decisions too large for the view "
    "(test_run_service's research-state test patches the folder)",
    "resource_pause": "a root's no-progress pause needs the resource policy's soft caps and "
    "progress samples (test_check_ins); not driven through the service here",
    "resource_report": "a parent's checkpoint report applies to delegated runs only",
    "resource_storage, resource_retention": "need worker storage figures past the policy's "
    "caps; the in-process worker reports none",
    "model_refused": "the scripted gateway answers no Messages-API refusal (stop_reason "
    "refusal); test_model_refusals' fake is not wired to the run service",
    "pins_changed": "needs an automatic Resume whose pinned inputs changed "
    "(test_run_inputs); not driven through the service here",
    "unfinished_children, child_outcome_unavailable": "need a delegation tree through the "
    "run service whose child stops at a limit or loses its outcome; not built here",
    "user_message": "never produced (V-03): the final review's message queue is not wired",
    "budget, run_budget, resource_time, cost_limit": "never produced (V-09); see "
    "test_the_listed_endings_are_the_ones_a_run_can_reach",
    "wall_time": "a delegated run's ending (harness.py:1834)",
}
"""The stop reasons no row drives, and why: what the fixtures lack."""


# --- The arrangements ------------------------------------------------------------------------


@asynccontextmanager
async def arrangement(
    harness: Harness,
    tmp_path: Path,
    way: Way,
    *,
    max_turns: int = MAX_TURNS,
    runtime_forge: Forge | None = None,
    lease_seconds: float = 60.0,
    received: list[tuple[Capability, JsonValue]] | None = None,
    reply_seconds: float = REPLY_SECONDS,
    connection: list[Channel] | None = None,
) -> AsyncIterator[RunService]:
    """The run service on the harness, its loop in its own process (``direct``) or in a
    confined runtime whose hooks and tools reach the host over the in-memory channel, as
    ``test_confinement_loop.confined`` wires them; ``runtime_forge`` answers the host in
    the runtime's place, ``received`` collects each request the host is given,
    ``reply_seconds`` bounds the host's wait for a stopped attempt's terminal reply, and
    ``connection`` is given the channel's two ends, host's first, for a case to close."""
    async with serving(
        harness, serve=False, max_turns=max_turns, lease_seconds=lease_seconds
    ) as service:
        if way == "direct":
            yield service
            return
        async with runtime_of(
            service,
            harness,
            tmp_path / "scratch",
            runtime_forge=runtime_forge,
            received=received,
            reply_seconds=reply_seconds,
        ) as ends:
            if connection is not None:
                connection.extend(ends)
            yield service


@asynccontextmanager
async def runtime_of(
    service: RunService,
    harness: Harness,
    scratch: Path,
    *,
    runtime_forge: Forge | None = None,
    received: list[tuple[Capability, JsonValue]] | None = None,
    reply_seconds: float = REPLY_SECONDS,
) -> AsyncIterator[tuple[Channel, Channel]]:
    """A confined runtime for ``service``, whose loops' hooks and tools reach the host over
    the in-memory channel, as ``test_confinement_loop.confined`` wires them, its scratch in
    ``scratch``: the channel's two ends, host's first. ``runtime_forge``, ``received`` and
    ``reply_seconds`` are ``arrangement``'s."""
    models = ModelGateway(harness.gateway.url, API_KEY)

    async def host_side(kind: Capability, value: JsonValue) -> JsonValue:
        if received is not None:
            received.append((kind, value))
        return await host.capability(kind, value)

    async def runtime_side(kind: Capability, value: JsonValue) -> JsonValue:
        if kind is Capability.RUN:
            return await runtime.run(value)
        if kind is Capability.CANCEL:
            return await runtime.cancel(value)
        if kind is Capability.MODEL:
            return await vm_models.complete(value)
        if kind is Capability.MODEL_INFO:
            return await vm_models.info(value)
        raise TransportError("denied", "fixture refused capability")

    async def runtime_handle(kind: Capability, value: JsonValue) -> JsonValue:
        if runtime_forge is None:
            return await runtime_side(kind, value)
        return await runtime_forge(kind, value, runtime_side)

    host_channel = Channel(lambda text: vm_channel.receive(text), host_side)
    vm_channel = Channel(lambda text: host_channel.receive(text), runtime_handle)
    vm_models = RuntimeModels(models, frozenset({"main"}), vm_channel)
    host = HostLoops(host_channel, frozenset({PROJECT}), reply_seconds=reply_seconds)
    runtime = RuntimeLoops(vm_channel, models, scratch)
    runtime.scratch.mkdir()
    service.harness.main = Role(CallbackModel(host_channel, "main", role="main"), "main")
    # A delegated run's loop runs in the runtime too, as the control service's does.
    service.harness.delegated = Role(CallbackModel(host_channel, "main", role="delegated"), "main")
    service.harness.gateway = CallbackGateway(host_channel)

    async def runner(
        model: ChatModel, toolbox: Toolbox, task: str | None, **options: Any
    ) -> Transcript:
        return await host.run(model, toolbox, task, **options)

    service.harness.loop_runner = runner
    service.harness.prepare_attempt = lambda admitted: host.model_scope()
    try:
        yield host_channel, vm_channel
    finally:
        await runtime.close()
        await host_channel.close()
        await vm_channel.close()
        await models.close()


# --- What is left of a run -------------------------------------------------------------------


@dataclass
class Left:
    """What is observable once a run has ended."""

    run: str
    record: RunRecord | None
    events: list[RunEvent]
    work: Work | None
    messages: dict[str, str]
    reported: bool
    next: Next
    given: tuple[str, ...] = ()
    """What the session's next run is given first: each user-role message of its first
    model call, the user's own as their text, a notice as its framing's ID."""

    @property
    def stopped(self) -> dict[str, JsonValue] | None:
        found = [e.data for e in self.events if e.kind == "stopped"]
        assert len(found) <= 1, found
        return found[0] if found else None


def all_events(harness: Harness, run: str, session: str = SESSION) -> list[RunEvent]:
    found: list[RunEvent] = []
    while page := runs(harness).events(PROJECT, session, run, after=found[-1].seq if found else 0):
        found.extend(page)
    return found


def saved(harness: Harness, run: str, session: str = SESSION) -> RunRecord | None:
    store = ProjectStore(harness.state)
    try:
        return store.run(PROJECT, session, run)
    except ProjectError:
        return None
    finally:
        store.close()


async def what_starts_next(service: RunService) -> Next:
    """What the service would start next without the user: a queued Resume (automatic
    recovery), the research supervisor's message (automatic continuation), or a chat
    message that waits."""
    # As the service's own looks do: an ended run's bookkeeping is let go and queued
    # input reconciled, which holds what unfinished work was offered; automatic recovery
    # and continuation are then asked.
    await service.maintenance_tick()
    chat = await service.waiting_work()
    await service.auto_recovery_tick()
    await service.auto_continuation_tick()
    if WorkRecords(service.stores.projects.control).queued():
        return "recovery"
    queued = service.runs.messages(PROJECT, SESSION, state="queued")
    if any(m.author == SUPERVISOR for m in queued):
        return "continuation"
    return "chat" if chat else "nothing"


FRAMED: Final = {
    **{framing.text: framing.id for framing in FRAMINGS},
    "This is a new attempt continuing the same durable research work.": NEW_ATTEMPT,
}


def shown(message: Json) -> str:
    """A user-role message as ``given`` names it."""
    content = str(message.get("content"))
    text = body(content)
    if USER_HEADER.match(content):
        return text
    return next((name for prefix, name in FRAMED.items() if text.startswith(prefix)), text[:40])


async def run_next(
    case: Case, starts: Next, text: str = NEXT, script: Sequence[Reply] | None = None
) -> tuple[str, ...]:
    """The session's next run, as the user or the service starts it: the queued Resume
    for automatic recovery, the supervisor's message for continuation, else the user's
    next message; what its first model call is given."""
    harness, service = case.harness, case.service
    await service.maintenance_tick()  # the ended run's bookkeeping is let go
    harness.gateway.requests.clear()
    harness.gateway.script = list(script) if script is not None else [Reply("Next answer.")]
    service.waiting_until.clear()  # the time a failed or budget-stopped session waits passes
    branches: list[asyncio.Task[bool]] = []
    request: str | None = None
    if starts == "recovery":
        ((_, _, request, _),) = WorkRecords(service.stores.projects.control).queued()
        assert await service.start_selected(PROJECT, SESSION, request=request)
    else:
        if starts != "continuation":
            service.runs.post(PROJECT, SESSION, "m-next", text, author="user")
        assert await service.start_selected(PROJECT, SESSION)
    task = service.active[PROJECT, SESSION].task
    assert task is not None

    async def ended() -> None:
        # As the service's looks drive a Resume: each ready branch of its tree runs.
        while not task.done() or any(not branch.done() for branch in branches):
            if request is not None:
                for work in await service.resume_next(PROJECT, SESSION, request):
                    branches.append(
                        asyncio.create_task(service.resume_branch(PROJECT, SESSION, request, work))
                    )
            await asyncio.sleep(0.02)

    await asyncio.wait_for(ended(), 60)
    if not harness.gateway.main:
        return ()
    return tuple(shown(m) for m in harness.gateway.main[0] if m.get("role") == "user")


def reported(harness: Harness) -> bool:
    """Whether any main model call was the report round's (RS-6f)."""
    return any(
        message.get("role") == "user" and REPORT.text in str(message.get("content"))
        for request in harness.gateway.main
        for message in request
    )


async def run_one(case: Case, script: Sequence[Reply], during: Step | None = None) -> str:
    """One run of the session for the user's ``TASK``, ``during`` beside it; its name."""
    harness, service = case.harness, case.service
    harness.gateway.script = list(script)
    harness.gateway.requests.clear()
    service.runs.post(PROJECT, SESSION, "m-1", TASK, author="user")
    assert await service.start_selected(PROJECT, SESSION)
    active = service.active[PROJECT, SESSION]
    assert active.task is not None
    beside = asyncio.create_task(during(case)) if during is not None else None
    with contextlib.suppress(asyncio.CancelledError):  # the service's shutdown ended it
        await asyncio.wait_for(asyncio.shield(active.task), 60)
    if beside is not None:
        await asyncio.wait_for(beside, 20)
    assert active.run is not None
    assert not harness.gateway.script, "the run ended before its script did"
    return active.run


async def left_of(case: Case, run: str, *, then: bool = True) -> Left:
    """What is left of ``run``; with ``then``, the session's next run is run too."""
    harness, service = case.harness, case.service
    starts = await what_starts_next(service)
    works = WorkRecords(service.stores.projects.control)
    left = Left(
        run=run,
        record=saved(harness, run),
        events=all_events(harness, run),
        work=works.for_run(PROJECT, SESSION, run),
        messages={m.message_id: m.state for m in service.runs.messages(PROJECT, SESSION)},
        reported=reported(harness),
        next=starts,
    )
    if then:
        left.given = await run_next(case, starts)
    return left


# --- The checks ------------------------------------------------------------------------------


def owed_in(stopped: Mapping[str, JsonValue]) -> set[str]:
    found = stopped.get("owed")
    if isinstance(found, dict):
        return {key for key, value in found.items() if value}
    if isinstance(found, list):
        return {str(item) for item in found}
    return set()


def checks(row: Ending, left: Left) -> dict[str, str | None]:
    """Each check's failure, or ``None`` where it holds."""
    found: dict[str, str | None] = {}
    record = left.record

    def expect(name: str, seen: object, wanted: object) -> None:
        found[name] = None if seen == wanted else f"{name}: {seen!r} where {wanted!r}"

    if row.saved:
        expect(
            "record",
            None if record is None else (record.stopped, record.answer, record.final_text),
            (row.stopped, row.answer, row.final_text),
        )
        if record is not None:
            expect("failure", record.failure, row.failure)
    else:
        expect("record", record, None)
    stopped = left.stopped
    if stopped is None:
        found["event"] = "event: no stopped event"
    else:
        expect(
            "event",
            (stopped.get("stopped"), stopped.get("reason"), stopped.get("final_text")),
            (row.stopped, row.reason, row.final_text),
        )
        expect("owed", owed_in(stopped), set(row.owed))
        if row.next == "nothing" and row.stopped not in ("answered", "cancelled"):
            said = stopped.get("reason") or stopped.get("detail") or stopped.get("failure")
            found["explained"] = None if said else "explained: the stopped event says nothing"
    expect("report", left.reported, row.report)
    expect("work", None if left.work is None else (left.work.state, left.work.reason), row.work)
    expect("messages", left.messages.get("m-1"), row.messages)
    expect("next", left.next, row.next)
    expect("given", left.given, row.given)
    return found


def cases() -> list[Any]:
    return [
        pytest.param(row, way, id=f"{row.name}-{way}", marks=expected_to_fail(row.known_in(way)))
        for row in ENDINGS
        for way in row.ways
    ]


@pytest.mark.parametrize(("row", "way"), cases())
async def test_a_main_run_ends(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, row: Ending, way: Way
) -> None:
    """Each row of ``ENDINGS``, driven to its end, leaves what the specification says."""
    async with arrangement(
        harness, tmp_path, way, max_turns=row.max_turns, runtime_forge=row.runtime
    ) as service:
        case = Case(harness, service, monkeypatch)
        if row.setup is not None:
            await row.setup(case)
        run = await run_one(case, row.script(case), row.during)
        left = await left_of(case, run)
    verdict(checks(row, left), row.known_in(way))


def test_the_table_names_each_ending_once() -> None:
    """A way to end is either driven by a row or named in ``UNWRITTEN``, never both."""
    names = [row.name for row in ENDINGS]
    assert len(set(names)) == len(names)
    assert not set(names) & set(UNWRITTEN)


SPEC: Final = Path(__file__).parents[3] / "docs" / "specs" / "run-service.md"
LISTED: Final = re.compile(r"\| `stopped` \| `stopped` \(([^)]*)\)")


@pytest.mark.xfail(
    strict=True,
    raises=KnownViolationError,
    reason="V-09: the spec's list of endings names dead reasons and lacks reachable ones",
)
def test_the_listed_endings_are_the_ones_a_run_can_reach() -> None:
    """The ``stopped`` event's reasons, as RS-14 lists them, are the reasons a main run
    can end with: those the table drives and those it names as not driven yet, less the
    ones never produced."""
    found = LISTED.search(SPEC.read_text())
    assert found is not None
    listed = set(re.findall(r"`([a-z_]+)`", found[1]))
    reachable = {row.stopped for row in ENDINGS} | {
        "context_limit",
        "plan_unread",
        "resource_pause",
        "resource_storage",
        "resource_retention",
        "model_refused",
        "pins_changed",
        "unfinished_children",
        "child_outcome_unavailable",
    }
    if listed != reachable:
        raise KnownViolationError(f"listed only: {sorted(listed - reachable)}; reached only: "
                    f"{sorted(reachable - listed)}")  # fmt: skip


# --- The cross cases the audit's violations name ----------------------------------------------


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.xfail(
    strict=True,
    raises=KnownViolationError,
    reason="V-01: an interrupted run's question stays open after a new root replaces it",
)
async def test_a_message_after_an_interrupted_question_settles_it(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: Way
) -> None:
    """A run interrupted while it waits in ``ask_user`` leaves its question open, which
    the user can answer into a Resume. A message the user writes instead starts a new
    root (RS-12: fresh input is eligible independently); the replaced tree's question is
    then settled, not left open for a run that no longer exists (I1, I7)."""
    async with arrangement(harness, tmp_path, way) as service:
        case = Case(harness, service, monkeypatch)
        questions = Questions(service.stores.documents)

        async def asked_then_shut_down(case: Case) -> None:
            for _ in range(1000):
                if questions.open(PROJECT, SESSION):
                    break
                await asyncio.sleep(0.02)
            await case.service.close()

        script = [Reply(calls=[call("ask_user", question="Which variant?")])]
        await run_one(case, script, asked_then_shut_down)
        assert [q.state for q in questions.open(PROJECT, SESSION)] == ["open"]
        assert NEXT in await run_next(case, "nothing")
        still = [q.question_id for q in questions.open(PROJECT, SESSION)]
    verdict({"question": f"still open: {still}" if still else None}, {"question": "V-01"})


@pytest.mark.parametrize(
    "held",
    [False, pytest.param(True, marks=expected_to_fail({"next": "V-02"}))],
    ids=["nothing-held", "a-message-held"],
)
async def test_a_held_message_and_the_automatic_continuation(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """An answered root whose session plan has workable steps it has not continued from
    is continued by the research supervisor (auto-continuation). A message an earlier,
    interrupted run left held belongs to that run's tree, which a later root replaced; it
    does not block the continuation of every later root (V-02)."""
    async with arrangement(harness, tmp_path, "direct") as service:
        case = Case(harness, service, monkeypatch)
        if held:
            await run_one(case, [Reply("Never.", before=case.gate)], shut_down_at_gate)
            assert {m.state for m in service.runs.messages(PROJECT, SESSION)} == {"held"}
        else:
            await run_one(case, [Reply("Done.")])
        assert await run_next(case, "nothing") != ()
        activate_plan(harness)  # after the answer: a plan state no run went on from
        starts = await what_starts_next(service)
    found = None if starts == "continuation" else f"next: {starts!r}"
    verdict({"next": found}, {"next": "V-02"} if held else {})


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.xfail(
    strict=True,
    raises=KnownViolationError,
    reason="V-12: a message after a turn-limit pause leaves its check-in pending",
)
async def test_a_message_after_a_turn_limit_pause_settles_its_check_in(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: Way
) -> None:
    """A root paused at its turn limit asks the user to continue or stop (D102). A chat
    message instead starts a new root; the paused tree's check-in is then settled, not
    left asking about work the session replaced (I1, I5)."""
    async with arrangement(harness, tmp_path, way, max_turns=1) as service:
        case = Case(harness, service, monkeypatch)
        await run_one(case, [Reply(calls=[call("plan_read")])])
        control = service.stores.projects.control
        (asked,) = ResourceRequests(control).page(PROJECT, SESSION).requests
        assert asked.decision is None
        assert not asked.superseded
        await run_next(case, "nothing")
        (after,) = [
            r for r in ResourceRequests(control).page(PROJECT, SESSION).requests
            if r.request_id == asked.request_id
        ]  # fmt: skip
    pending = after.decision is None and not after.superseded
    verdict({"check_in": "still pending" if pending else None}, {"check_in": "V-12"})


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.xfail(
    strict=True,
    raises=KnownViolationError,
    reason="V-14: an answer the output limit cut a third time ends silently truncated",
)
async def test_an_answer_cut_past_its_continuations_says_so(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: Way
) -> None:
    """A run continues an answer the output limit cut at most twice (RS-6f); past that,
    the text so far is the answer. The user is then told that it is incomplete: the
    ``stopped`` event says the answer was cut (I8)."""
    script = [Reply(part, finish="length") for part in ("Part one, ", "part two, ", "part")]
    async with arrangement(harness, tmp_path, way) as service:
        case = Case(harness, service, monkeypatch)
        run = await run_one(case, script)
        left = await left_of(case, run, then=False)
    assert left.record is not None
    assert left.record.final_text == "Part one, part two, part"
    length = cast(dict[str, Any], left.record.summaries["length"])
    assert (length["stops"], length["continued"]) == (3, 2)
    stopped = left.stopped or {}
    said = "output_limit" in json.dumps(stopped)
    verdict({"cut": None if said else f"cut: {stopped}"}, {"cut": "V-14"})


@pytest.mark.slow
@pytest.mark.parametrize("way", WAYS)
@pytest.mark.xfail(
    strict=True,
    raises=KnownViolationError,
    reason="V-05: a run answers with its job running, says nothing of it, and nothing "
    "starts when the job ends",
)
async def test_a_run_that_answers_with_a_job_running(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: Way
) -> None:
    """A run may answer while its background job runs (jobs outlive their run, D83). Its
    ``stopped`` event names the job it leaves running (I2); and when the job ends, the
    session is woken to read its result (the run-service spec's wake on a detached job's
    end, approved and not built)."""
    script = [Reply(calls=[start_job()]), Reply("A job is running.")]
    async with arrangement(harness, tmp_path, way) as service:
        case = Case(harness, service, monkeypatch)
        run = await run_one(case, script)
        left = await left_of(case, run, then=False)
        await harness.end_job()
        starts = await what_starts_next(service)
    assert left.record is not None
    assert (left.record.stopped, left.record.final_text) == ("answered", "A job is running.")
    stopped = left.stopped or {}
    verdict(
        {
            "owed": None if "jobs" in owed_in(stopped) else f"owed: {owed_in(stopped)}",
            "wake": None if starts != "nothing" else "wake: nothing starts once the job ended",
        },
        {"owed": "I2, V-05", "wake": "V-05"},
    )


# --- A run that hears of a job's restart --------------------------------------------------


@dataclass
class RestartSite:
    """The worker of a restart case: the local backend's sandbox daemon, whose environment
    can be held stopped, so that a lost job's next attempt waits for the case to let it."""

    root: Path
    manager: ExecutionManager
    stopped: bool = True
    environment: str | None = None
    """The session's environment, whose executor the case's end releases."""
    away: int = 0
    """The reads of a job (``GET /v1/jobs/{id}``) the worker refuses as unavailable, as
    while it restarts, before it answers them again."""

    def kill_daemon(self) -> None:
        """Lose the environment's daemon, this case's own child found by its command line
        under the case's directory, and the job's attempt with it."""
        for pid in sandbox_processes.process_table():
            try:
                line = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            if any(b"daemon" in part for part in line) and str(self.root).encode() in b" ".join(
                line
            ):
                os.kill(pid, signal.SIGKILL)


@pytest_asyncio.fixture
async def restart_site(tmp_path: Path) -> AsyncIterator[tuple[RestartSite, Worker]]:
    root = tmp_path / "worker"
    root.mkdir()
    store = Store(root / "worker.sqlite3")
    site: RestartSite | None = None
    manager = ExecutionManager(
        store,
        LocalBackend(LocalBackendSettings(python=sys.executable, daemon=True), root),
        Blobs(root / "artifacts"),
        pool_id="test-pool",
        max_artifact_size=1 << 20,
        state_dir=root,
        timeouts=replace(MANAGER_TIMEOUTS, restart_retry=0.05, restart_retry_max=0.2),
        job_restarts_unisolated=True,  # the case's job leaves no process behind
        lifecycle=EnvironmentLifecycle(
            daemon_identity=lambda _environment: ("synthetic-sandbox", "synthetic-id"),
            environment_stopped=lambda _environment: site is not None and site.stopped,
        ),
    )
    site = RestartSite(root, manager, stopped=False)

    @web.middleware
    async def restarting(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        if site.away and request.method == "GET" and request.path.startswith("/v1/jobs/"):
            site.away -= 1
            return web.json_response(
                {"error": {"kind": "unavailable", "message": "the worker restarts"}}, status=503
            )
        return await handler(request)

    app = create_app(manager, TOKEN)
    app.middlewares.append(restarting)  # inside the worker's own token guard
    await manager.start()
    try:
        async with TestServer(app) as server:
            yield site, Worker(str(server.make_url("/")).rstrip("/"), Lineage())
    finally:
        site.stopped = False
        if site.environment is not None:
            await manager.release(site.environment)
        await manager.close()
        store.close()


@pytest_asyncio.fixture
async def restart_harness(
    tmp_path: Path, restart_site: tuple[RestartSite, Worker], gateway: Gateway
) -> Harness:
    projects = ProjectStore(tmp_path / "state")
    projects.create(PROJECT, "minimal", POLICY)
    projects.open_session(PROJECT, SESSION, dedicated=False)
    projects.close()
    found = Harness(tmp_path, restart_site[1], gateway)
    found.configure_reviews(ReviewConfig(enabled=False))
    restart_site[0].environment = found.context().environment_id
    return found


RESUMABLE: Final = "touch started-$SANDBOX_JOB_ATTEMPT; sleep 60"
"""A job whose first attempt runs until the case loses it."""


def _job_of(messages: list[Json]) -> str:
    for message in reversed(messages):
        found = re.search(r'"job_id":\s*"(exe-[0-9a-f]+)"', str(message.get("content")))
        if found:
            return found[1]
    raise AssertionError("no job was started")


LOSSES: Final = ("as_the_wait_begins", "before_the_wait", "while_the_worker_is_away")
"""When the worker records the attempt's loss: while the model asks for the wait, so the
wait may begin before or after it; before the wait begins, so its start holds it; or
before a wait that begins while the worker does not answer, as while it restarts, so the
worker's first answer holds it."""


@pytest.mark.parametrize("loss", LOSSES)
@pytest.mark.parametrize("way", WAYS)
async def test_a_run_woken_by_a_restart_notice_keeps_its_record(
    restart_harness: Harness,
    restart_site: tuple[RestartSite, Worker],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    way: Way,
    loss: str,
) -> None:
    """A run waits for its restartable job; the job's attempt is lost and the worker
    starts it again (job restarts). The wait wakes with the loss, whose notice rides on its
    result, at once when the worker recorded the loss before the wait began; the run
    answers and ends. Its whole record is kept, naming the notice as delivered (RS-13),
    which is then acknowledged, and its ``stopped`` event is the record's: a hook's notice
    never costs the run its record (D-G1)."""
    harness, (site, _) = restart_harness, restart_site
    workspace = site.root / "environments" / harness.context().environment_id
    started = workspace / "project" / "sessions" / SESSION / "started-1"

    async def lose() -> None:
        await eventually(started.exists, timeout=20)
        site.stopped = True  # the next attempt waits: nothing starts the environment
        site.kill_daemon()
        if loss != "as_the_wait_begins":
            job = _job_of(harness.gateway.main[-1])
            async with WorkerClient(harness.worker.url, TOKEN) as client:

                async def recorded() -> bool:
                    try:
                        status = await client.job_status(job, project_id=PROJECT)
                    except WorkerAPIError:
                        return False  # it may answer an error while it takes up the loss
                    return status.execution.job is not None and bool(status.execution.job.attempts)

                await eventually(
                    recorded, timeout=20, interval=0.02, describe="the worker records the loss"
                )
        if loss == "while_the_worker_is_away":
            # The wait's start and its first read find the worker away.
            site.away = 2

    script = [
        Reply(
            calls=[
                call(
                    "start_job",
                    script=RESUMABLE,
                    purpose="a resumable sweep",
                    expected_progress="a checkpoint a cell",
                    restart=True,
                )
            ]
        ),
        Reply(calls_from=lambda seen: [call("wait_jobs", job_ids=[_job_of(seen)])], before=lose),
        Reply("The sweep's attempt was lost; it starts again when the environment runs."),
    ]
    async with arrangement(harness, tmp_path, way) as service:
        case = Case(harness, service, monkeypatch)
        run = await run_one(case, script)
        left = await left_of(case, run, then=False)
        job = _job_of(harness.gateway.main[-1])
        with service.stores.projects.control.read() as tx:
            rows = tx.sql.execute("SELECT job FROM job_acknowledged WHERE project=?", (PROJECT,))
            acknowledged = {str(row[0]) for row in rows}
        site.stopped = False
        async with WorkerClient(harness.worker.url, TOKEN) as client:
            await client.cancel(job, project_id=PROJECT)
    record = left.record
    delivered = record.delivered.get("jobs", []) if record is not None else []
    lost = [notice for notice in delivered if notice != job]
    stopped = left.stopped or {}
    verdict(
        {
            "record": None
            if record is not None and record.stopped == "answered"
            else f"record: {None if record is None else record.stopped}",
            "delivered": None if len(lost) == 1 else f"delivered: {delivered}",
            "acknowledged": None
            if lost and set(lost) <= acknowledged
            else f"acknowledged: {acknowledged}",
            "event": None if stopped.get("stopped") == "answered" else f"event: {stopped}",
            "work": None
            if left.work is not None and left.work.state == "completed"
            else f"work: {left.work}",
            # The worker was away for the wait's start and its first read.
            "away": None if site.away == 0 else f"away: {site.away} refusals left",
        },
        {},
    )


# --- A run stopped wherever it waits --------------------------------------------------------

STOP_WITHIN: Final = 15.0
"""How long a run the user stops while it waits may take to end."""
STOPPED_WAITS: Final = (
    "gate",
    "closing",
    "model",
    "wait_jobs",
    "shell",
    "wait_delegations",
    "wait_agent_message",
    "child_call",
    "closing_children",
    "ask_user",
    "race",
    "runtime_gone",
    "runtime_behind",
    "reply_lost",
)
"""Where the run waits when the user stops it: a call at its gate, or the run's closing,
behind job notices whose listing the worker holds; a model call; a call in a wait for a
job, in a shell command, in a wait for a child or for a message while its child runs, or
in a wait for a child whose own call runs; its closing, which holds its answer while its
child runs; a wait for the user's answer; the run's own end, which the Stop races; or,
confined, a wait for a job when the runtime cannot answer the Stop, answers it with a
state that misses what the host committed as the Stop came, or ends the loop but never
sends its run's reply."""
STOPPED_IN: Final[Mapping[str, str]] = {
    "gate": "job_status",
    "wait_jobs": "wait_jobs",
    "shell": "shell",
    "wait_delegations": "wait_delegations",
    "wait_agent_message": "wait_agent_message",
    "child_call": "wait_delegations",
    "ask_user": "ask_user",
    "runtime_gone": "wait_jobs",
    "runtime_behind": "wait_jobs",
    "reply_lost": "wait_jobs",
}
"""The call each form's Stop finds the run in; the other forms stop it between calls."""
DELEGATES: Final = frozenset(
    {"wait_delegations", "wait_agent_message", "child_call", "closing_children"}
)
"""The forms whose run has a child when it is stopped."""
CONFINED_ONLY: Final = frozenset({"runtime_gone", "runtime_behind", "reply_lost"})
STOP_REPLY: Final = 1.0
"""The host's wait for a stopped attempt's terminal reply in the form whose reply never
comes (``reply_lost``), in place of ``REPLY_SECONDS``."""
CHILD_TASK: Final = "Tabulate the cases."
DELEGATION_ID: Final = re.compile(r"dlg-[0-9a-f]{24}")


def intents(harness: Harness, tool: str) -> int:
    """The calls of ``tool`` whose intent the session's runs recorded."""
    store = ProjectStore(harness.state)
    try:
        with store.control.read() as tx:
            row = tx.sql.execute(
                "SELECT count(*) FROM tool_intents WHERE project=? AND tool=?", (PROJECT, tool)
            ).fetchone()
            return int(row[0])
    finally:
        store.close()


def given_to_host(received: Sequence[tuple[Capability, JsonValue]], tool: str) -> int:
    """The calls of ``tool`` a confined runtime gave its host to run, each holding the
    attempt there until it ends."""
    return sum(
        1
        for kind, value in received
        if kind is Capability.TOOL
        and isinstance(value, dict)
        and isinstance(found := value.get("call"), dict)
        and cast(Json, found).get("name") == tool
    )


def runs_until(name: str) -> str:
    """A shell script that says it began (``<name>.began``), then runs until the test lets
    it end (``<name>.go``), both where it runs: the session's workspace, or a delegated
    run's write area in it (DA-19)."""
    return f"touch {name}.began; while [ ! -e {name}.go ]; do sleep 0.02; done; echo {name}-done"


def workspace(harness: Harness) -> Path:
    """The session's workspace in the in-process worker's environment, where its commands
    run."""
    environment = harness.context().environment_id
    return harness.tmp / "worker" / "environments" / environment / "project" / "sessions" / SESSION


def began(harness: Harness, name: str) -> Path | None:
    """The marker ``runs_until``'s command ``name`` wrote, in the workspace or in a write
    area of it, once it began."""
    root = workspace(harness)
    return next(iter([*root.glob(f"{name}.began"), *root.glob(f"work/*/{name}.began")]), None)


WAITED: Final = frozenset({"wait_jobs", "wait_delegations", "wait_agent_message", "ask_user"})
"""The calls that only wait, whose stopped result says the call waited, not that it ran."""


def last_calls(messages: Sequence[Json]) -> list[tuple[str, Json | None]]:
    """The calls of a conversation's last answer when it ends in them, each with its result
    as the model reads it, or ``None`` for a call the conversation leaves without one."""
    answers = [i for i, message in enumerate(messages) if message.get("role") == "assistant"]
    if not answers or not messages[answers[-1]].get("tool_calls"):
        return []
    last = answers[-1]
    results = {m.get("tool_call_id"): m for m in messages[last + 1 :] if m.get("role") == "tool"}
    found: list[tuple[str, Json | None]] = []
    for each in cast(list[Json], messages[last].get("tool_calls")):
        result = results.get(each["id"])
        parsed: object = None
        if result is not None:
            with contextlib.suppress(ValueError):
                parsed = json.loads(body(str(result.get("content"))))
        found.append((str(each["function"]["name"]), cast(Json, parsed) if result else None))
    return found


def stopped_in(record: RunRecord | None, tool: str | None, *, ran: bool = True) -> str | None:
    """Why ``record`` does not keep the call its run was stopped in, ``tool``, with a
    result that says the run was stopped during it, or, for a call that never reached the
    toolbox (``ran`` false), before it ran; for a run stopped between calls (``tool``
    ``None``), why its conversation leaves a call without a result. ``None`` when it
    holds."""
    if record is None:
        return "no record"
    found = last_calls(record.messages)
    if unanswered := [name for name, result in found if result is None]:
        return f"calls without a result: {unanswered}"
    if tool is None:
        return None
    if not found or found[-1][0] != tool:
        return f"the conversation does not end in {tool}: {[name for name, _ in found]}"
    error = cast(Json, found[-1][1]).get("error")
    if not isinstance(error, dict) or cast(Json, error).get("kind") != "cancelled":
        return f"{tool}'s result does not say the run was stopped: {found[-1][1]}"
    said = str(cast(Json, error).get("message"))
    if not said.startswith("stopped:"):
        return f"{tool}'s result does not say the run was stopped: {error}"
    while_it = (
        "before this call ran; it did not run"
        if not ran
        else "while this call waited"
        if tool in WAITED
        else "while this call ran"
    )
    if while_it not in said:
        return f"{tool}'s result does not say the run was stopped {while_it}: {said}"
    return None


async def running_jobs(harness: Harness) -> list[str]:
    """The session's jobs that have not ended, whatever started them."""
    async with WorkerClient(harness.worker.url, TOKEN) as client:
        listing = await client.jobs(harness.context())
    return [job.execution_id for job in listing.jobs if job.state not in TERMINAL_STATES]


def delegation_of(harness: Harness, seen: object) -> Delegation | None:
    """The delegation a root started, by the ID its ``delegate`` result gives in ``seen``:
    its record's messages, or what its model calls were sent."""
    found = DELEGATION_ID.search(json.dumps(seen, default=str))
    if found is None:
        return None
    store = ProjectStore(harness.state)
    try:
        return DelegationRecords(store.control).get(PROJECT, SESSION, found[0])
    finally:
        store.close()


@pytest.mark.parametrize(
    ("waits", "way"),
    [
        pytest.param(waits, way, id=f"{waits}-{way}")
        for waits in STOPPED_WAITS
        for way in WAYS
        if way == "confined" or waits not in CONFINED_ONLY
    ],
)
async def test_a_run_stopped_wherever_it_waits_keeps_its_record(
    delegating: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: str, way: Way
) -> None:
    """The user stops a run while it waits, on either path (RS-11, fixture 6). It ends
    within ``STOP_WITHIN``, ``cancelled``, its work stopped, its record saved and named by
    its ``stopped`` event: the record holds the partial conversation, with the call the run
    was stopped in and a result that says so. What the call waited for goes on (a listing
    the worker holds until after the run's end, a job, a command), and an open question
    closes ``cancelled``. A child the run delegated ends ``cancelled`` with its own record,
    its own call kept as its parent's is. A message a model call saw stays delivered; one
    only the stopped call was offered is held. A Stop that comes as the run ends leaves the
    run's own end, recorded (``race``). A confined Stop the runtime cannot answer, or
    answers with a state that misses what control committed, or never sends its run's reply,
    ends the run as control keeps it, and its record says so (``runtime_gone``,
    ``runtime_behind``, ``reply_lost``)."""
    harness = delegating
    listing = harness.worker.listing
    free = asyncio.Event()
    """Lets go what the run waits for: a child's model call, the race's end."""
    thinking = Gate()
    ended = asyncio.Event()
    """Set as the race's run has ended on its own, its end held until ``free``."""
    child_waits = asyncio.Event()
    """Set once a child's model call is held, until ``free``."""
    received: list[tuple[Capability, JsonValue]] = []

    def given(tool: str) -> int:
        """The run's calls of ``tool`` under way: on the confined path, those its host was
        given to run; on the direct path, those whose intent was saved."""
        return intents(harness, tool) if way == "direct" else given_to_host(received, tool)

    async def end_and_hold() -> None:
        await harness.end_job("go")
        listing.until = asyncio.Event()

    def asked(seen: list[Json]) -> list[tuple[str, Json]]:
        return [call("job_status", job_id=_job_of(seen))]

    async def blocked() -> None:
        child_waits.set()
        await free.wait()

    async def ended_then_held() -> None:
        await harness.end_job("go")  # its notice rides on the next result, made at once
        listing.until = asyncio.Event()  # the closing's own listing is held

    async def another_message() -> None:
        runs(harness).post(PROJECT, SESSION, "m-2", "And the other case.", author="user")

    async def forged(kind: Capability, value: JsonValue, runtime: Relay) -> JsonValue:
        """The race's runtime: its run's terminal reply waits, as on its way to control,
        until the Stop is read; and a runtime that cannot answer the Stop, as one gone."""
        if waits == "runtime_gone" and kind is Capability.CANCEL:
            raise TransportError("unavailable", "the agent runtime is gone")
        reply = await runtime(kind, value)
        if waits == "runtime_behind" and kind is Capability.RUN and isinstance(reply, dict):
            # Its loop missed the last message the host committed as the Stop came.
            state = cast(Json, reply["state"])
            reply = {**reply, "state": {**state, "message_count": state["message_count"] - 1}}
        if waits == "race" and kind is Capability.RUN:
            ended.set()
            await free.wait()
        if waits == "reply_lost" and kind is Capability.RUN:
            await free.wait()  # until the test's end: the host's own bound ends its wait
        return reply

    @asynccontextmanager
    async def end_held(admitted: Admitted) -> AsyncIterator[None]:
        """The race's attempt, which closes once the Stop is read, its loop ended."""
        del admitted
        yield
        ended.set()
        await free.wait()

    script: list[Reply]
    match waits:
        case "gate":
            script = [
                Reply(calls=[start_job("go")]),
                Reply(calls_from=asked, before=end_and_hold),
                Reply(calls_from=asked),
            ]
            waiting = lambda: given("job_status") >= 2  # noqa: E731
        case "closing":
            script = [
                Reply(calls=[start_job("go")]),
                Reply(calls_from=asked),
                Reply("The job ended.", before=ended_then_held),
            ]
            waiting = lambda: listing.held >= 1  # noqa: E731
        case "model":
            script = [
                Reply(calls=[start_job("go")], before=another_message),
                Reply("Never.", before=thinking),
            ]
            waiting = thinking.entered.is_set
        case "wait_jobs" | "runtime_gone" | "runtime_behind" | "reply_lost":
            script = [
                Reply(calls=[start_job("go")]),
                Reply(calls_from=lambda seen: [call("wait_jobs", job_ids=[_job_of(seen)])]),
            ]
            waiting = lambda: given("wait_jobs") >= 1  # noqa: E731
        case "shell":
            script = [Reply(calls=[call("shell", script=runs_until("shell"))])]
            waiting = lambda: began(harness, "shell") is not None  # noqa: E731
        case "wait_delegations":
            harness.gateway.routed = {CHILD_TASK: submitted(DONE, "Done.", before=blocked)}
            script = [Reply(calls=[call("delegate", task=CHILD_TASK)]), wait()]
            waiting = lambda: given("wait_delegations") >= 1  # noqa: E731
        case "wait_agent_message":
            harness.gateway.routed = {CHILD_TASK: submitted(DONE, "Done.", before=blocked)}
            script = [
                Reply(calls=[call("delegate", task=CHILD_TASK)]),
                Reply(calls=[call("wait_agent_message", timeout_seconds=WAIT_MAX)]),
            ]
            waiting = lambda: given("wait_agent_message") >= 1  # noqa: E731
        case "child_call":
            child = call("shell", script=runs_until("child"))
            harness.gateway.routed = {CHILD_TASK: [Reply(calls=[child])]}
            script = [Reply(calls=[call("delegate", task=CHILD_TASK)]), wait()]
            waiting = lambda: (  # noqa: E731
                began(harness, "child") is not None and given("wait_delegations") >= 1
            )
        case "closing_children":
            harness.gateway.routed = {CHILD_TASK: submitted(DONE, "Done.", before=blocked)}
            script = [Reply(calls=[call("delegate", task=CHILD_TASK)]), Reply("It works on.")]

            def waiting() -> bool:
                # The answer is in, and its closing holds it while the child runs (RC-5).
                lease = runs(harness).lease(PROJECT, SESSION)
                return (
                    child_waits.is_set()
                    and lease is not None
                    and any(
                        event.kind == "assistant" and event.data.get("text") == "It works on."
                        for event in all_events(harness, lease.run)
                    )
                )
        case "ask_user":
            question = call(
                "ask_user", question="Which curve?", options=[{"label": "A"}, {"label": "B"}]
            )
            script = [Reply(calls=[question])]
            waiting = lambda: given("ask_user") >= 1  # noqa: E731
        case _:
            script = [Reply("Done.")]
            waiting = ended.is_set
    took: list[float] = []
    asked_ids: list[str] = []

    async def stop(case: Case) -> None:
        await eventually(waiting, timeout=30, describe=f"the run waiting ({waits})")
        if waits == "ask_user":
            await eventually(lambda: bool(questions().open(PROJECT, SESSION)), timeout=30)
            asked_ids.extend(q.question_id for q in questions().open(PROJECT, SESSION))
        lease = case.service.runs.lease(PROJECT, SESSION)
        assert lease is not None
        active = case.service.active[PROJECT, SESSION]
        stopped_at = asyncio.get_running_loop().time()
        case.service.runs.cancel(PROJECT, SESSION, lease.run)
        await case.service.maintenance_tick()  # the service reads the user's cancel
        if waits == "race":
            free.set()  # the run's own end goes on, behind the Stop
        try:
            await eventually(
                lambda: active.task is not None and active.task.done(),
                timeout=4 * STOP_WITHIN,
                describe="the stopped run's end",
            )
        finally:
            took.append(asyncio.get_running_loop().time() - stopped_at)
            if active.task is None or not active.task.done():
                await release()  # the Stop did not end it: what it waits for comes

    def questions() -> Questions:
        return Questions(service.stores.projects.control)

    async def release() -> None:
        """What the run waited for comes, so that a run the Stop did not end ends too, and
        nothing it started outlives the test."""
        free.set()
        thinking.release.set()
        if listing.until is not None:
            listing.until.set()
        for name in ("shell", "child"):
            if (marker := began(harness, name)) is not None:
                marker.with_suffix(".go").touch()
        if await running_jobs(harness):
            await harness.end_job("go")
        for question in questions().open(PROJECT, SESSION):
            service.runs.say(
                PROJECT, SESSION, "m-answer", "A.", author="user", answers=question.question_id
            )

    found: dict[str, str | None] = {}
    async with arrangement(
        harness,
        tmp_path,
        way,
        runtime_forge=forged,
        received=received,
        reply_seconds=STOP_REPLY if waits == "reply_lost" else REPLY_SECONDS,
    ) as service:
        if waits == "race" and way == "direct":
            service.harness.prepare_attempt = end_held
        case = Case(harness, service, monkeypatch)
        try:
            run = await run_one(case, script, during=stop)
            left = await left_of(case, run, then=False)
            if waits in ("model", "wait_jobs"):
                jobs = await running_jobs(harness)
                found["job"] = None if jobs else "job: the run's job ended with its Stop"
            if waits == "ask_user":
                states = [questions().get(PROJECT, SESSION, q).state for q in asked_ids]
                found["question"] = None if states == ["cancelled"] else f"question: {states}"
        finally:
            await release()
    record = left.record
    stopped = left.stopped or {}
    ends = "answered" if waits == "race" else "cancelled"
    found["bound"] = None if took[0] < STOP_WITHIN else f"bound: {took[0]:.1f} s"
    found["record"] = None if record is not None and record.stopped == ends else f"record: {record}"
    found["event"] = (
        None
        if (stopped.get("stopped"), stopped.get("record")) == (ends, run)
        else f"event: {stopped}"
    )
    found["conversation"] = stopped_in(record, STOPPED_IN.get(waits))
    found["work"] = (
        None
        if left.work is not None
        and (left.work.state, left.work.reason)
        == (("completed", "answered") if waits == "race" else ("stopped", "cancelled"))
        else f"work: {left.work}"
    )
    offered = {"m-1": "delivered", **({"m-2": "held"} if waits == "model" else {})}
    found["messages"] = (
        None
        if {key: left.messages.get(key) for key in offered} == offered
        else f"messages: {left.messages}"
    )
    if waits in DELEGATES:
        delegation = delegation_of(harness, record.messages if record is not None else None)
        child = saved(harness, delegation.run) if delegation is not None else None
        found["child"] = (
            None
            if delegation is not None
            and delegation.ended == "cancelled"
            and child is not None
            and child.stopped == "cancelled"
            else f"child: {delegation}, {child.stopped if child is not None else None}"
        )
        found["child_conversation"] = stopped_in(child, "shell" if waits == "child_call" else None)
    if waits in CONFINED_ONLY:
        said = record.summaries.get("ended_on_control") if record is not None else None
        found["said"] = None if said else "said: the record does not say it ended on control"
    verdict(found, {})


async def test_a_stop_crossing_the_runtimes_next_command_ends_within_the_bound(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model answers with a command just as the user's Stop is read: the Stop finds
    nothing to abandon at the host, and the runtime's request for the command crosses the
    Stop on its way. The command does not start after the Stop: the run ends within
    ``STOP_WITHIN``, ``cancelled``, its record keeping the call with a result that says it
    did not run."""
    thinking = Gate()
    received: list[tuple[Capability, JsonValue]] = []

    async def forged(kind: Capability, value: JsonValue, runtime: Relay) -> JsonValue:
        """The runtime hears of the Stop only once its next command's request crossed it,
        and that command had its chance to start."""
        if kind is Capability.CANCEL:
            thinking.release.set()
            await eventually(lambda: given_to_host(received, "shell") >= 1, timeout=30)
            with contextlib.suppress(AssertionError):
                await eventually(lambda: began(harness, "shell") is not None, timeout=2)
        return await runtime(kind, value)

    script = [Reply(calls=[call("shell", script=runs_until("shell"))], before=thinking)]
    took: list[float] = []

    async def stop(case: Case) -> None:
        await eventually(thinking.entered.is_set, timeout=30)
        lease = case.service.runs.lease(PROJECT, SESSION)
        assert lease is not None
        active = case.service.active[PROJECT, SESSION]
        stopped_at = asyncio.get_running_loop().time()
        case.service.runs.cancel(PROJECT, SESSION, lease.run)
        await case.service.maintenance_tick()  # the service reads the user's cancel
        try:
            await eventually(
                lambda: active.task is not None and active.task.done(),
                timeout=2 * STOP_WITHIN,
                describe="the stopped run's end",
            )
        except AssertionError:
            pass  # the bound below says how long it took
        finally:
            took.append(asyncio.get_running_loop().time() - stopped_at)
            if (marker := began(harness, "shell")) is not None:
                marker.with_suffix(".go").touch()

    async with arrangement(
        harness, tmp_path, "confined", runtime_forge=forged, received=received
    ) as service:
        run = await run_one(Case(harness, service, monkeypatch), script, during=stop)
        record = saved(harness, run)
    assert took[0] < STOP_WITHIN, f"the Stop took {took[0]:.1f} s"
    assert began(harness, "shell") is None, "the command started after the Stop"
    assert record is not None
    assert record.stopped == "cancelled", record.stopped
    said = stopped_in(record, "shell", ran=False)
    assert said is None, said


async def test_a_call_the_latch_refused_is_recorded_as_not_run(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runtime's request for a command crosses the user's Stop, and the host refuses it
    before the command starts: its intent was saved, but the call never reached the
    toolbox, so its record says it did not run, never that it ran and may still be
    running."""
    thinking = Gate()
    received: list[tuple[Capability, JsonValue]] = []

    async def forged(kind: Capability, value: JsonValue, runtime: Relay) -> JsonValue:
        if kind is Capability.CANCEL:
            thinking.release.set()
            await eventually(lambda: given_to_host(received, "shell") >= 1, timeout=30)
            with contextlib.suppress(AssertionError):
                await eventually(lambda: began(harness, "shell") is not None, timeout=2)
        return await runtime(kind, value)

    script = [Reply(calls=[call("shell", script=runs_until("shell"))], before=thinking)]

    async def stop(case: Case) -> None:
        await eventually(thinking.entered.is_set, timeout=30)
        lease = case.service.runs.lease(PROJECT, SESSION)
        assert lease is not None
        active = case.service.active[PROJECT, SESSION]
        case.service.runs.cancel(PROJECT, SESSION, lease.run)
        await case.service.maintenance_tick()
        try:
            await eventually(lambda: active.task is not None and active.task.done(), timeout=30)
        finally:
            if (marker := began(harness, "shell")) is not None:
                marker.with_suffix(".go").touch()

    async with arrangement(
        harness, tmp_path, "confined", runtime_forge=forged, received=received
    ) as service:
        run = await run_one(Case(harness, service, monkeypatch), script, during=stop)
        record = saved(harness, run)
    assert began(harness, "shell") is None, "the command started after the Stop"
    assert record is not None
    ((tool, result),) = last_calls(record.messages)
    assert result is not None
    said = str(cast(Json, result["error"])["message"])
    kept = [entry for entry in record.tools if entry["tool"] == "shell"][-1]
    assert (tool, kept.get("stopped")) == ("shell", "not_run"), (kept, said)
    assert "did not run" in said, said
    assert "while this call ran" not in said, said
    assert "may still be running" not in said, said


@pytest.mark.parametrize("way", WAYS)
async def test_a_call_the_stop_met_before_it_reached_the_toolbox_did_not_run(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: Way
) -> None:
    """The user's Stop comes once a call's intent is saved and before the call reaches the
    toolbox: on the direct path, between the loop's saving of the intent and its dispatch;
    confined, once the runtime's intent is saved at the host and before its request to run
    the call is sent. The call never started, and its result says it did not run."""
    saved_intent, never = asyncio.Event(), asyncio.Event()
    logs: type[RunArchive] | type[RemoteLog] = RunArchive if way == "direct" else RemoteLog
    original = logs.start_tool

    async def held(self: Any, tool_call: Any, operation_id: str) -> None:
        await original(self, tool_call, operation_id)
        if tool_call.name == "shell":
            saved_intent.set()
            await never.wait()  # the Stop comes here, before the dispatch

    monkeypatch.setattr(logs, "start_tool", held)
    script = [Reply(calls=[call("shell", script=runs_until("unsent"))])]

    async def stop(case: Case) -> None:
        await eventually(saved_intent.is_set, timeout=30, describe="the call's intent saved")
        lease = case.service.runs.lease(PROJECT, SESSION)
        assert lease is not None
        active = case.service.active[PROJECT, SESSION]
        case.service.runs.cancel(PROJECT, SESSION, lease.run)
        await case.service.maintenance_tick()
        await eventually(lambda: active.task is not None and active.task.done(), timeout=30)

    async with arrangement(harness, tmp_path, way) as service:
        run = await run_one(Case(harness, service, monkeypatch), script, during=stop)
        record = saved(harness, run)
    assert intents(harness, "shell") == 1
    assert began(harness, "unsent") is None, "the command started"
    assert record is not None
    assert record.stopped == "cancelled", record.stopped
    said = stopped_in(record, "shell", ran=False)
    assert said is None, said
    store = ProjectStore(harness.state)
    try:
        # Its intent is settled by that result: nothing is left for a Resume to reconcile.
        assert ToolJournal(store.control).unanswered(PROJECT, SESSION, run) == {}
    finally:
        store.close()


@pytest.mark.parametrize("way", WAYS)
async def test_a_run_its_wall_time_ends_keeps_the_call_it_cut_off(
    harness: Harness, tmp_path: Path, way: Way
) -> None:
    """A run ended as ``run_child`` ends a delegated run whose environment's wall time
    passes as a call of its runs: its stop set, its task cancelled, and the stop's end its
    wall time (CE-9). The call it was in is kept with a result that says the run's wall
    time ended it, as a Stop's is."""
    stop = asyncio.Event()
    async with arrangement(harness, tmp_path, way) as service:
        harness.gateway.script = [Reply(calls=[call("shell", script=runs_until("wall"))])]
        admitted = await admit(
            service.harness.client,
            service.stores.projects,
            RunRequest(PROJECT, SESSION, TASK),
            LogSink(),
            min_isolation_tier=None,
        )
        name = run_name(admitted.started_at, admitted.run_id)
        async with session_lease(service.runs, admitted.context, name):
            running = asyncio.ensure_future(
                service.harness.start(admitted, LogSink(), stop=stop, stopped_as=lambda: WALL_TIME)
            )
            try:
                await eventually(lambda: began(harness, "wall") is not None, timeout=30)
                stop.set()  # as the wall-time watch ends it (``harness._expire``)
                running.cancel()
                finished = await asyncio.wait_for(asyncio.shield(running), 4 * STOP_WITHIN)
            finally:
                if (marker := began(harness, "wall")) is not None:
                    marker.with_suffix(".go").touch()
            found = last_calls(list(finished.transcript.context.messages))
    assert finished.transcript.stopped == WALL_TIME
    assert [tool for tool, _ in found] == ["shell"], found
    result = found[0][1]
    assert result is not None, "the call the wall time cut off kept no result"
    said = str(cast(Json, result["error"])["message"])
    assert said.startswith("stopped: the run's wall time ended it while this call ran"), said


@pytest.mark.parametrize("way", WAYS)
async def test_a_drain_behind_a_stop_leaves_no_call_without_its_result(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: Way
) -> None:
    """A second cancel, as a drain right behind the user's Stop, comes as the run's end
    writes the results of the calls the Stop cut off: it waits for them, and each call of
    the answer keeps a result, the one under way and the one after it."""
    entered, release = threading.Event(), threading.Event()
    original = Archive.append

    def held(self: Archive, project: str, session: str, run: str, entry: Entry, **kwargs: Any):
        if (
            not entered.is_set()
            and entry.kind == "tool_result"
            and "stopped: the run was stopped" in (entry.content or "")
        ):
            entered.set()
            release.wait(30)
        return original(self, project, session, run, entry, **kwargs)

    monkeypatch.setattr(Archive, "append", held)
    shells = [call("shell", script=runs_until("one")), call("shell", script=runs_until("two"))]
    script = [Reply(calls=shells)]

    async def stop(case: Case) -> None:
        await eventually(lambda: began(harness, "one") is not None, timeout=30)
        lease = case.service.runs.lease(PROJECT, SESSION)
        assert lease is not None
        active = case.service.active[PROJECT, SESSION]
        case.service.runs.cancel(PROJECT, SESSION, lease.run)
        await case.service.maintenance_tick()  # the service reads the user's cancel
        try:
            await eventually(entered.is_set, timeout=30, describe="the Stop's results written")
            assert active.task is not None
            active.task.cancel()  # the drain's, right behind the Stop
        finally:
            release.set()
            if (marker := began(harness, "one")) is not None:
                marker.with_suffix(".go").touch()

    async with arrangement(harness, tmp_path, way) as service:
        run = await run_one(Case(harness, service, monkeypatch), script, during=stop)
        record = saved(harness, run)
    assert record is not None
    assert record.stopped == "cancelled", record.stopped
    found = last_calls(record.messages)
    assert [tool for tool, _ in found] == ["shell", "shell"], found
    said = [str(cast(Json, result["error"])["message"]) if result else None for _, result in found]
    assert said[0] is not None, said
    assert "while this call ran" in said[0], said
    assert said[1] is not None, said
    assert "before this call ran" in said[1], said


# --- A run interrupted while it waits ----------------------------------------------------------

INTERRUPTIONS: Final = ("drain", "bridge_loss", "lease_lost", "child")
"""How a root waiting for a job is interrupted: the service ends, as control's drain ends
it; it ends for its runtime's lost connection, a transient loss (D100); another holder
takes the session's lease; or, waiting for its child while the child runs a command, the
service ends."""


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("ends", INTERRUPTIONS)
async def test_a_run_interrupted_while_it_waits_is_left_for_its_resume(
    delegating: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ends: str, way: Way
) -> None:
    """A root interrupted while it waits ends ``interrupted`` within ``STOP_WITHIN``, with no
    record, nothing it saw acknowledged (RS-16, fixture 7): its work is blocked for the
    user's Resume, and the call it was in is left open, with no result, for the Resume to
    reconcile by its original identity (RS-12); what the call waited for goes on. A child
    its parent's cleanup ends is ``interrupted`` too, its own record saved with its call
    left open as its parent's is (PD-39)."""
    harness = delegating
    script: list[Reply] = [
        Reply(calls=[start_job("go")]),
        Reply(calls_from=lambda seen: [call("wait_jobs", job_ids=[_job_of(seen)])]),
    ]
    received: list[tuple[Capability, JsonValue]] = []

    def given(tool: str) -> int:
        """The run's calls of ``tool`` under way: on the confined path, those its host was
        given to run; on the direct path, those whose intent was saved."""
        return intents(harness, tool) if way == "direct" else given_to_host(received, tool)

    waiting = lambda: given("wait_jobs") >= 1  # noqa: E731
    if ends == "child":
        child = call("shell", script=runs_until("child"))
        harness.gateway.routed = {CHILD_TASK: [Reply(calls=[child])]}
        script = [Reply(calls=[call("delegate", task=CHILD_TASK)]), wait()]
        waiting = lambda: (  # noqa: E731
            began(harness, "child") is not None and given("wait_delegations") >= 1
        )
    took: list[float] = []

    async def interrupt(case: Case) -> None:
        await eventually(waiting, timeout=30, describe=f"the run waiting ({ends})")
        active = case.service.active[PROJECT, SESSION]
        began_at = asyncio.get_running_loop().time()
        if ends == "lease_lost":
            # Another holder took the session: the run's next renewal finds it lost (RS-5).
            with case.service.stores.projects.control.write() as tx:
                tx.sql.execute(
                    "UPDATE run_leases SET holder='another-holder' WHERE project_id=? "
                    "AND session_id=?",
                    (PROJECT, SESSION),
                )
        else:
            if ends == "bridge_loss":
                case.service.lost = "bridge_loss"
            await case.service.close()
        try:
            await eventually(
                lambda: active.task is not None and active.task.done(),
                timeout=4 * STOP_WITHIN,
                describe="the interrupted run's end",
            )
        finally:
            took.append(asyncio.get_running_loop().time() - began_at)
            if active.task is None or not active.task.done():
                await release()

    async def release() -> None:
        if (marker := began(harness, "child")) is not None:
            marker.with_suffix(".go").touch()
        if await running_jobs(harness):
            await harness.end_job("go")

    found: dict[str, str | None] = {}
    async with arrangement(
        harness,
        tmp_path,
        way,
        lease_seconds=4.0 if ends == "lease_lost" else 60.0,
        received=received,
    ) as service:
        case = Case(harness, service, monkeypatch)
        try:
            run = await run_one(case, script, during=interrupt)
            left = await left_of(case, run, then=False)
            with service.stores.projects.control.read() as tx:
                rows = tx.sql.execute(
                    "SELECT tool FROM tool_intents i WHERE run=? AND NOT EXISTS (SELECT 1 FROM "
                    "archive_tool_records r WHERE r.project=i.project AND r.session=i.session "
                    "AND r.run=i.run AND r.operation_id=i.operation_id)",
                    (run,),
                ).fetchall()
            open_calls = [str(row[0]) for row in rows]
            if ends != "child":
                jobs = await running_jobs(harness)
                found["job"] = None if jobs else "job: the run's job ended with its interruption"
        finally:
            await release()
    stopped = left.stopped or {}
    calls = ["wait_delegations" if ends == "child" else "wait_jobs"]
    found["bound"] = None if took[0] < STOP_WITHIN else f"bound: {took[0]:.1f} s"
    found["record"] = None if left.record is None else f"record: {left.record.stopped}"
    found["event"] = (
        None
        if (stopped.get("stopped"), stopped.get("record")) == ("interrupted", None)
        else f"event: {stopped}"
    )
    found["open"] = None if open_calls == calls else f"open: {open_calls}"
    found["work"] = (
        None
        if left.work is not None
        and (left.work.state, left.work.reason) == ("blocked", "interrupted")
        else f"work: {left.work}"
    )
    found["messages"] = (
        None if left.messages.get("m-1") == "delivered" else f"messages: {left.messages}"
    )
    if ends == "child":
        delegation = delegation_of(harness, harness.gateway.main)
        child_record = saved(harness, delegation.run) if delegation is not None else None
        found["child"] = (
            None
            if delegation is not None
            and delegation.ended == "interrupted"
            and child_record is not None
            and child_record.stopped == "interrupted"
            else f"child: {delegation}, "
            f"{child_record.stopped if child_record is not None else None}"
        )
        kept = last_calls(child_record.messages) if child_record is not None else []
        found["child_open"] = None if kept == [("shell", None)] else f"child_open: {kept}"
    verdict(found, {})


async def test_a_child_whose_runtime_connection_is_lost_ends_interrupted(
    delegating: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confined root waits for its child, whose model call is out, when the runtime's
    connection closes, both ends of it, and the service ends as for a lost runtime. The
    root's close stops the child through its delegation lease as the child's own attempt
    closes: the delegation ends ``interrupted``, its work left for a Resume, never
    ``failed``, which its parent would read as the child's failure."""
    harness = delegating
    received: list[tuple[Capability, JsonValue]] = []
    connection: list[Channel] = []
    child_waits, free = asyncio.Event(), asyncio.Event()

    async def blocked() -> None:
        child_waits.set()
        await free.wait()

    harness.gateway.routed = {CHILD_TASK: submitted(DONE, "Done.", before=blocked)}
    script = [Reply(calls=[call("delegate", task=CHILD_TASK)]), wait()]

    async def lost(case: Case) -> None:
        await eventually(
            lambda: child_waits.is_set() and given_to_host(received, "wait_delegations") >= 1,
            timeout=30,
            describe="the root waiting for its child",
        )
        host_end, runtime_end = connection
        closing = asyncio.create_task(runtime_end.close())
        await host_end.close()
        case.service.lost = "bridge_loss"
        await case.service.close()
        free.set()
        await closing

    async with arrangement(
        harness, tmp_path, "confined", received=received, connection=connection
    ) as service:
        await run_one(Case(harness, service, monkeypatch), script, during=lost)
        delegation = delegation_of(harness, harness.gateway.main)
    assert delegation is not None
    ended = (delegation.ended, delegation.stopped, delegation.errors)
    assert ended[:2] == ("interrupted", "interrupted"), ended


class Gates:
    """Model calls that wait until the test lets them answer, counting those waiting."""

    def __init__(self) -> None:
        self.entered = 0
        self.release = asyncio.Event()

    async def __call__(self) -> None:
        self.entered += 1
        await self.release.wait()


def sessions(harness: Harness, count: int) -> list[str]:
    """``count`` sessions of the project: ``SESSION``, then others opened as it is."""
    names = [SESSION, *(f"{SESSION}-{number}" for number in range(2, count + 1))]
    projects = ProjectStore(harness.state)
    try:
        for name in names[1:]:
            projects.open_session(PROJECT, name, dedicated=False)
    finally:
        projects.close()
    return names


async def lose(
    host_end: Channel, runtime_end: Channel, service: RunService, *, poll: bool
) -> asyncio.Task[None]:
    """The runtime's connection lost: both its ends close; with ``poll``, the look of a
    poll the runtime made as it went, handled as the connection closed, is taken once the
    runs' own tasks have ended; then the service ends for its lost runtime, as the control
    service ends it. The runtime end's drain, which waits for the runtime's loops."""
    closing = asyncio.create_task(runtime_end.close())
    await host_end.close()
    if poll:
        tasks = [active.task for active in service.active.values() if active.task is not None]
        await eventually(
            lambda: all(task.done() for task in tasks), timeout=30, describe="the runs' ends"
        )
        await service.maintenance_tick()  # the poll's look, which lets their tasks go
    service.lost = "bridge_loss"
    await service.close()
    return closing


@pytest.mark.parametrize("poll", [False, True], ids=["closed", "poll_in_flight"])
@pytest.mark.parametrize("count", [1, 2], ids=["one_root", "two_roots"])
async def test_roots_whose_runtime_connection_closes_end_interrupted(
    harness: Harness, tmp_path: Path, count: int, poll: bool
) -> None:
    """Confined roots, each in a session of its own, are in their model calls when their
    runtime's connection closes, as a runtime's replacement closes it for them all: each
    ends ``interrupted`` once, with one ``stopped`` event and no record, its work blocked
    for a Resume, the message it was offered held and its session's lease let go, and
    automatic recovery queues its Resume for the bridge loss (D100). A root's own task
    ends it, so it ends so when the runtime's last poll, handled as the connection closed,
    let go of its task before the service ended (``poll_in_flight``)."""
    names = sessions(harness, count)
    gates = Gates()
    report: dict[str, dict[str, object]] = {}
    async with (
        serving(harness, serve=False) as service,
        runtime_of(service, harness, tmp_path / "scratch") as (host_end, runtime_end),
    ):
        harness.gateway.script = [Reply("Never.", before=gates) for _ in names]
        for number, session in enumerate(names):
            service.runs.post(PROJECT, session, f"m-{number + 1}", TASK, author="user")
            assert await service.start_selected(PROJECT, session)
        await eventually(lambda: gates.entered >= len(names), timeout=30)
        started = {session: service.active[PROJECT, session].run for session in names}
        closing = await lose(host_end, runtime_end, service, poll=poll)
        gates.release.set()
        with contextlib.suppress(Exception):
            await closing
        await service.maintenance_tick()
        await service.auto_recovery_tick()
        works = WorkRecords(service.stores.projects.control)
        queued = {session for _, session, _, _ in works.queued()}
        for number, session in enumerate(names):
            run = started[session]
            assert run is not None
            events = [e.data for e in all_events(harness, run, session) if e.kind == "stopped"]
            work = works.for_run(PROJECT, session, run)
            messages = {m.message_id: m.state for m in service.runs.messages(PROJECT, session)}
            report[session] = {
                "stopped": [event.get("stopped") for event in events],
                "record": saved(harness, run, session) is not None,
                "work": None if work is None else (work.state, work.reason),
                "message": messages.get(f"m-{number + 1}"),
                "leased": service.runs.lease(PROJECT, session) is not None,
                "resume_queued": session in queued,
            }
    expected: dict[str, object] = {
        "stopped": ["interrupted"],
        "record": False,
        "work": ("blocked", "interrupted"),
        "message": "held",
        "leased": False,
        "resume_queued": True,
    }
    assert not {session: report[session] for session in names if report[session] != expected}, (
        report
    )


async def queued_after_a_lost_root(
    service: RunService, harness: Harness, scratch: Path, works: WorkRecords
) -> tuple[str, str]:
    """A root, started by the user's message, in its model call as its runtime's
    connection is lost; the Resume automatic recovery queues for it, and its work."""
    gates = Gates()
    async with runtime_of(service, harness, scratch) as (host_end, runtime_end):
        harness.gateway.script = [Reply("Never.", before=gates)]
        service.runs.post(PROJECT, SESSION, "m-1", TASK, author="user")
        assert await service.start_selected(PROJECT, SESSION)
        await eventually(lambda: gates.entered >= 1, timeout=30)
        closing = await lose(host_end, runtime_end, service, poll=False)
        gates.release.set()
        with contextlib.suppress(Exception):
            await closing
    await service.maintenance_tick()
    await service.auto_recovery_tick()
    ((_, _, request, root),) = works.queued()
    service.lost = None
    return request, root


async def branches_of(
    service: RunService, request: str, until: Callable[[], bool]
) -> list[asyncio.Task[bool]]:
    """The Resume's branches, as the runtime's polls start them, until ``until``."""
    branches: list[asyncio.Task[bool]] = []

    async def dispatch() -> None:
        while not until():
            for work in await service.resume_next(PROJECT, SESSION, request):
                branches.append(
                    asyncio.create_task(service.resume_branch(PROJECT, SESSION, request, work))
                )
            await asyncio.sleep(0.02)

    await asyncio.wait_for(dispatch(), 30)
    return branches


@pytest.mark.parametrize("poll", [False, True], ids=["closed", "poll_in_flight"])
async def test_a_resumed_root_lost_with_a_poll_in_flight_is_resumed_again(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, poll: bool
) -> None:
    """Automatic recovery's Resume of a root whose runtime was lost loses its next runtime
    the same way, its branch in its model call: the Resume ends with its branch
    interrupted, and automatic recovery queues another for the loss (D100), so it does
    when a poll of the runtime, handled as the connection closed, let go of the Resume's
    finished task before the service ended (``poll_in_flight``)."""
    monkeypatch.setattr(auto_recovery, "RETRY_SECONDS", 0)
    async with serving(harness, serve=False) as service:
        service.auto_recovery.policy = RetryPolicy(base_seconds=0, max_no_progress=5)
        works = WorkRecords(service.stores.projects.control)
        request, _ = await queued_after_a_lost_root(service, harness, tmp_path / "scratch-0", works)
        gates = Gates()
        async with runtime_of(service, harness, tmp_path / "scratch-1") as (host_end, runtime_end):
            harness.gateway.script = [Reply("Never.", before=gates)]
            assert await service.start_selected(PROJECT, SESSION, request=request)
            branches = await branches_of(service, request, lambda: gates.entered >= 1)
            closing = await lose(host_end, runtime_end, service, poll=poll)
            gates.release.set()
            with contextlib.suppress(Exception):
                await closing
            await asyncio.gather(*branches, return_exceptions=True)
        await service.maintenance_tick()  # as the next service's first poll looks
        await service.waiting_work()  # and reconciles the inputs
        await service.auto_recovery_tick()
        again = [queued for _, _, queued, _ in works.queued() if queued != request]
    assert again, "no Resume was queued for the second loss"


@pytest.mark.parametrize("poll", [False, True], ids=["closed", "poll_in_flight"])
async def test_a_resume_that_failed_of_itself_is_not_retried_for_a_later_loss(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, poll: bool
) -> None:
    """Automatic recovery's Resume of a lost root fails of itself, its branch's model call
    refused for good, and the runtime's connection is lost only then: the service records
    the loss of its run, but automatic recovery reads the branch's own cause, a failure no
    retry mends, and queues no Resume for the loss (D100)."""
    monkeypatch.setattr(auto_recovery, "RETRY_SECONDS", 0)
    async with serving(harness, serve=False) as service:
        service.auto_recovery.policy = RetryPolicy(base_seconds=0, max_no_progress=5)
        works = WorkRecords(service.stores.projects.control)
        request, root = await queued_after_a_lost_root(
            service, harness, tmp_path / "scratch-0", works
        )
        async with runtime_of(service, harness, tmp_path / "scratch-1") as (host_end, runtime_end):
            harness.gateway.script = [Reply(status=400, error="a malformed request")]
            assert await service.start_selected(PROJECT, SESSION, request=request)
            active = service.active[PROJECT, SESSION]
            branches = await branches_of(
                service, request, lambda: active.task is not None and active.task.done()
            )
            await asyncio.gather(*branches, return_exceptions=True)
            closing = await lose(host_end, runtime_end, service, poll=poll)
            with contextlib.suppress(Exception):
                await closing
        await service.maintenance_tick()
        await service.waiting_work()
        await service.auto_recovery_tick()
        again = [queued for _, _, queued, _ in works.queued() if queued != request]
        with service.stores.projects.control.read() as tx:
            left = tx.sql.execute(
                "SELECT state,reason FROM research_work WHERE project=? AND session=? AND work=?",
                (PROJECT, SESSION, root),
            ).fetchone()
        assert active.run is not None
        lost = interruption(service.stores.projects.control, PROJECT, SESSION, active.run)
    assert lost is not None, "the loss of the Resume's run was not recorded"
    assert lost.get("kind") == "bridge_loss", lost
    assert not again, "a Resume that failed of itself was retried for the loss"
    assert tuple(left) == ("paused", "error"), left


@dataclass
class Ready:
    """A child environment as its placement finds it ready, its wall time ``expires_at``."""

    expires_at: datetime
    phase: str = "ready"
    message: str | None = None
    inputs: tuple[Any, ...] = ()


async def test_a_child_whose_attempt_closes_as_its_wall_time_passes_is_interrupted(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delegated run in an environment of its own, whose loop began, its archive keeping
    its brief, is interrupted, as its runtime's lost connection interrupts it, and its
    environment's wall time passes as its attempt closes: its parent's hook is given the
    interruption, for a Resume, never the end of a run whose wall time passed before it
    began, which would stop its work (CE-9)."""
    async with arrangement(harness, tmp_path, "direct") as service:
        runner = service.harness
        parent = await admit(
            runner.client,
            service.stores.projects,
            RunRequest(PROJECT, SESSION, TASK),
            LogSink(),
            min_isolation_tier=None,
        )
        ready = Ready(expires_at=datetime.now(UTC) + timedelta(seconds=0.5))

        class Placement:
            async def ready(self, environment: str) -> Ready:
                return ready

            async def stage(self, found: Ready) -> Ready:
                return found

        async def no_refusal(environment: str) -> None:
            return None

        async def start(admitted: Admitted, sink: object, **options: object) -> object:
            name = run_name(admitted.started_at, admitted.run_id)
            Archive(service.stores.projects.control).append(
                PROJECT, SESSION, name, Entry("user", "task", CHILD_TASK),
                parent=admitted.request.parent,
            )  # fmt: skip
            try:
                raise asyncio.CancelledError  # its runtime's connection closed under it
            finally:
                await asyncio.Event().wait()  # its attempt closes; the wall time passes

        monkeypatch.setattr(runner, "placement", lambda admitted: Placement())
        monkeypatch.setattr(runner, "child_tier_refusal", no_refusal)
        monkeypatch.setattr(runner, "start", start)
        child = Child(
            delegation_id=new_id("dlg"),
            run_id=new_id("run"),
            started_at=datetime.now(UTC),
            task=CHILD_TASK,
            max_turns=3,
            tokens=10_000,
            target=None,
            environment_id="env-own",
        )
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(runner.run_child(parent, None, child, asyncio.Event()), 30)
    assert child.deadline.interrupted, "the parent would take the child as never begun"


async def test_began_reads_false_for_a_state_block_archived_before_the_loop(
    harness: Harness,
) -> None:
    """A delegated run's view, built as its attempt is prepared, archives its state block
    under the run's name before its loop begins, as the provider-compaction mode builds it
    from the start: the run has not begun for that (``Archive.began``), only once its loop
    keeps a message of its own, as its task."""
    projects = ProjectStore(harness.state)
    try:
        archive = Archive(projects.control)
        parent = run_name(datetime.now(UTC), new_id("run"))
        run = run_name(datetime.now(UTC), new_id("run"))
        await delegated_compaction(
            archive,
            harness.context(),
            run=run,
            parent=parent,
            brief=CHILD_TASK,
            constraints=None,
            ceiling=400_000,
            chunk=None,
            shares=DEFAULT_SHARES,
            trigger=300_000,
        )
        with projects.control.read() as tx:
            kinds = [
                str(row[0])
                for row in tx.sql.execute(
                    "SELECT kind FROM archive_messages WHERE project=? AND session=? AND run=?",
                    (PROJECT, SESSION, run),
                ).fetchall()
            ]
        assert kinds == ["state_block"], kinds
        assert not archive.began(PROJECT, SESSION, run), "its view's block read as its loop"
        archive.append(PROJECT, SESSION, run, Entry("user", "task", CHILD_TASK), parent=parent)
        assert archive.began(PROJECT, SESSION, run)
    finally:
        projects.close()


async def test_a_child_whose_wall_time_passes_before_its_loop_ends_as_its_limit(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delegated run in an environment of its own whose view keeps earlier work, as a
    reopened task's does: its preparation archives the view's state block, and its wall
    time passes before its loop begins. It ends at its limit (CE-9), never ``interrupted``
    for a Resume that no wall time would bound."""
    async with arrangement(harness, tmp_path, "direct") as service:
        runner = service.harness
        parent = await admit(
            runner.client,
            service.stores.projects,
            RunRequest(PROJECT, SESSION, TASK),
            LogSink(),
            min_isolation_tier=None,
        )
        ready = Ready(expires_at=datetime.now(UTC) + timedelta(seconds=0.5))

        class Placement:
            async def ready(self, environment: str) -> Ready:
                return ready

            async def stage(self, found: Ready) -> Ready:
                return found

        async def no_refusal(environment: str) -> None:
            return None

        async def start(admitted: Admitted, sink: object, **options: object) -> object:
            name = run_name(admitted.started_at, admitted.run_id)
            Archive(service.stores.projects.control).append(
                PROJECT, SESSION, name,
                Entry("user", "state_block", "Delegated work brief (unchanged):\n" + CHILD_TASK),
                parent=admitted.request.parent,
            )  # as its view settles it, before the loop begins  # fmt: skip
            await asyncio.Event().wait()  # its preparation goes on; the wall time passes
            raise AssertionError("never reached")

        monkeypatch.setattr(runner, "placement", lambda admitted: Placement())
        monkeypatch.setattr(runner, "child_tier_refusal", no_refusal)
        monkeypatch.setattr(runner, "start", start)
        child = Child(
            delegation_id=new_id("dlg"),
            run_id=new_id("run"),
            started_at=datetime.now(UTC),
            task=CHILD_TASK,
            max_turns=3,
            tokens=10_000,
            target=None,
            environment_id="env-own",
        )
        end: ChildEnd | None
        try:
            end = await asyncio.wait_for(runner.run_child(parent, None, child, asyncio.Event()), 30)
        except asyncio.CancelledError:
            end = None
    assert not child.deadline.interrupted, "ended interrupted, for a Resume, at its wall time"
    assert end is not None, "ended interrupted, for a Resume, at its wall time"
    assert end.stopped == WALL_TIME, end


async def test_a_stop_as_a_lost_runtimes_attempt_drains_keeps_its_record(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runtime's connection closes while the run's command runs at the host, which
    drains it, and the user's Stop comes then, as a poll in flight reads it: the Stop ends
    the drain within ``STOP_WITHIN``, and the run ends ``cancelled`` with its record, as
    the host keeps it, the command kept with a result that says the run was stopped while
    it ran (RS-11)."""
    connection: list[Channel] = []
    draining = asyncio.Event()
    original = Prepared.close

    async def close(self: Prepared) -> None:
        draining.set()
        await original(self)

    monkeypatch.setattr(Prepared, "close", close)
    script = [Reply(calls=[call("shell", script=runs_until("drained"))])]
    took: list[float] = []
    closings: list[asyncio.Task[None]] = []

    async def lost_then_stopped(case: Case) -> None:
        await eventually(lambda: began(harness, "drained") is not None, timeout=30)
        lease = case.service.runs.lease(PROJECT, SESSION)
        assert lease is not None
        active = case.service.active[PROJECT, SESSION]
        host_end, runtime_end = connection
        closings.append(asyncio.create_task(runtime_end.close()))
        closings.append(asyncio.create_task(host_end.close()))
        await eventually(draining.is_set, timeout=30, describe="the lost attempt's drain")
        stopped_at = asyncio.get_running_loop().time()
        case.service.runs.cancel(PROJECT, SESSION, lease.run)
        await case.service.maintenance_tick()  # the poll in flight reads the user's cancel
        try:
            await eventually(
                lambda: active.task is not None and active.task.done(),
                timeout=2 * STOP_WITHIN,
                describe="the stopped run's end",
            )
        except AssertionError:
            pass  # the bound below says how long it took
        finally:
            took.append(asyncio.get_running_loop().time() - stopped_at)
            if (marker := began(harness, "drained")) is not None:
                marker.with_suffix(".go").touch()

    async with arrangement(harness, tmp_path, "confined", connection=connection) as service:
        try:
            run = await run_one(
                Case(harness, service, monkeypatch), script, during=lost_then_stopped
            )
            record = saved(harness, run)
        finally:
            for closing in closings:
                with contextlib.suppress(Exception):
                    await closing
    assert took[0] < STOP_WITHIN, f"the Stop took {took[0]:.1f} s"
    assert record is not None, "the stopped run kept no record"
    assert record.stopped == "cancelled", record.stopped
    assert record.summaries.get("ended_on_control"), record.summaries
    said = stopped_in(record, "shell")
    assert said is None, said


async def test_a_stop_crossing_the_runtimes_next_model_call_starts_none(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runtime's next model call crosses the user's Stop: its intent reaches the host
    after the Stop abandoned the attempt there, before the runtime heard of it. The host
    begins no paid call for it, so the gateway is never asked, and the run ends
    ``cancelled``."""
    before_intent, crossed = asyncio.Event(), asyncio.Event()
    original = paid.begin
    asked: list[str] = []

    async def held(channel: Channel, attempt: str, alias: str, kind: str, *args: Any) -> str:
        if kind == "main":
            asked.append(alias)
            if len(asked) == 2:
                before_intent.set()
                await crossed.wait()  # until the Stop abandoned the attempt at the host
        return await original(channel, attempt, alias, cast(Any, kind), *args)

    monkeypatch.setattr(paid, "begin", held)
    received: list[tuple[Capability, JsonValue]] = []

    def given_intents() -> int:
        return sum(1 for kind, _ in received if kind is Capability.MODEL_INTENT)

    async def forged(kind: Capability, value: JsonValue, runtime: Relay) -> JsonValue:
        """The runtime hears of the Stop once its next model call's intent crossed it, and
        that call had its chance to reach the gateway."""
        if kind is Capability.CANCEL:
            before = given_intents()
            crossed.set()
            await eventually(lambda: given_intents() > before, timeout=30)
            with contextlib.suppress(AssertionError):
                await eventually(lambda: len(harness.gateway.main) >= 2, timeout=2)
        return await runtime(kind, value)

    script = [Reply(calls=[call("shell", script="echo quick")])]

    async def stop(case: Case) -> None:
        await eventually(before_intent.is_set, timeout=30, describe="the next model call")
        lease = case.service.runs.lease(PROJECT, SESSION)
        assert lease is not None
        active = case.service.active[PROJECT, SESSION]
        case.service.runs.cancel(PROJECT, SESSION, lease.run)
        await case.service.maintenance_tick()  # the service reads the user's cancel
        await eventually(
            lambda: active.task is not None and active.task.done(),
            timeout=2 * STOP_WITHIN,
            describe="the stopped run's end",
        )

    async with arrangement(
        harness, tmp_path, "confined", runtime_forge=forged, received=received
    ) as service:
        run = await run_one(Case(harness, service, monkeypatch), script, during=stop)
        record = saved(harness, run)
    assert len(harness.gateway.main) == 1, "a model call started after the Stop"
    assert record is not None
    assert record.stopped == "cancelled", record.stopped


def test_every_notice_id_a_hook_can_produce_is_an_identifier() -> None:
    """A run's record keeps each notice ID it delivered as an ``Identifier``
    (``RunRecord.delivered``). A notice is checked as it is made, so no hook can hand out
    one the record cannot keep; and each way a hook makes its IDs, walked over its range,
    makes only identifiers (D-G1)."""
    with pytest.raises(ValueError, match="not an identifier"):
        Notice("jobs", ("exe-0123456789abcdef01234567#1",), "f", None)
    with pytest.raises(ValueError, match="not an identifier"):
        Notice("job notices", (), "f", None)
    made: list[tuple[str, str]] = []
    for _ in range(64):
        job = new_id("exe")
        made.append(("jobs", job))
        made += [
            ("jobs", lost_notice_id(job, attempt))
            for attempt in range(1, RESTART_POLICY.max_attempts + 1)
        ]
        request = new_id("req")
        made += [("resources", f"decision-{request}"), ("resources", f"progress-{request}")]
        made.append(("math", f"{new_id('fnd')}-r{1 << 30}"))
    made += [("plans", went_on((new_id("pln"), 1, 2, 3, 2**31)))]
    for source, notice in made:
        assert Notice(source, (notice,), "f", None).ids == (notice,)
        if source == "jobs":
            assert notice_job(notice) == notice.partition(".")[0]
    RunRecord.model_validate(
        {
            "run_id": "run-1",
            "context": {"project_id": PROJECT, "session_id": SESSION, "environment_id": "e"},
            "task": TASK,
            "started_at": "2026-11-27T12:00:00+00:00",
            "ended_at": "2026-11-27T12:00:01+00:00",
            "stopped": "answered",
            "messages": [],
            "tools": [],
            "delivered": {source: [notice] for source, notice in made},
        }
    )


USAGE: Final[Json] = {
    "model": "scripted",
    "input_tokens": 1,
    "output_tokens": 1,
    "characters": 1,
}


@dataclass(frozen=True)
class Salvage:
    """A record that does not validate whole, and what its save keeps of it."""

    name: str
    fields: Json
    kept: Json
    """Fields of the saved record, as their values."""
    left_out: frozenset[str]
    minimal: bool = False
    repeat: bool = False
    """Whether the next run is told its notices may come again."""


SALVAGES: Final = (
    Salvage(
        "two_bad_ids",
        {"delivered": {"jobs": ["a", "b#1", "c", "d#2", "e"], "bad source": ["x"]}},
        {"delivered": {"jobs": ["a", "c", "e"]}},
        frozenset({"delivered.jobs.1", "delivered.jobs.3", "delivered.bad source"}),
        repeat=True,
    ),
    Salvage(
        "one_bad_usage",
        {"usage": [USAGE, {**USAGE, "bogus": 1}, USAGE]},
        {"usage": 2},
        frozenset({"usage.1"}),
    ),
    Salvage(
        "one_bad_summary_element",
        {"summaries": {"kept": 1, "mixed": {"items": [1, {"x": object()}, 3]}}},
        {"kept": 1, "mixed": {"items": [1, 3]}},
        frozenset({"summaries.mixed.items.1"}),
    ),
    Salvage(
        "bad_messages",
        {"messages": "not a list", "delivered": {"chat": ["m-1", "m#2"]}, "usage": [USAGE]},
        {"messages": [], "delivered": {"chat": ["m-1"]}, "usage": 1},
        frozenset({"messages", "delivered.chat.1"}),
        minimal=True,
        repeat=True,
    ),
    Salvage(
        "bad_messages_and_deliveries",
        {"messages": "not a list", "delivered": "not a mapping"},
        {"messages": [], "delivered": {}},
        frozenset({"messages", "delivered"}),
        minimal=True,
        repeat=True,
    ),
    Salvage(
        "a_key_named_like_a_union_tag",
        {"summaries": {"reviews": {"dict": 5, "x": [object()]}}},
        {"reviews": {"dict": 5, "x": []}},
        frozenset({"summaries.reviews.x.0"}),
    ),
    Salvage(
        "a_bad_tool_call_in_a_message",
        {
            "messages": [
                {"role": "assistant", "tool_calls": [{"id": "c1", "when": object()}]},
                {"role": "tool", "tool_call_id": "c1", "content": "result"},
            ],
            "tools": [{"tool": "a"}, {"tool": "b", "bad": object()}, {"tool": "c"}],
        },
        {
            "messages": [
                {"role": "assistant", "tool_calls": [{"id": "c1", "when": PLACEHOLDER}]},
                {"role": "tool", "tool_call_id": "c1", "content": "result"},
            ],
            "tools": [{"tool": "a"}, {"tool": "b", "bad": PLACEHOLDER}, {"tool": "c"}],
        },
        frozenset({"messages.0.tool_calls.0.when (replaced)", "tools.1.bad (replaced)"}),
    ),
)


@pytest.mark.parametrize("case", [pytest.param(c, id=c.name) for c in SALVAGES])
async def test_a_record_that_does_not_validate_is_kept_without_what_failed(
    tmp_path: Path, case: Salvage
) -> None:
    """A save that still meets a record it cannot keep whole keeps it without exactly what
    failed, each element by its own place, never its neighbours; where a field the record
    cannot do without fails, the minimal record. It names what it left out, and the run
    ends as it ended (D-G1): never no record and ``interrupted``."""
    projects = ProjectStore(tmp_path / "state")
    try:
        projects.create(PROJECT, "minimal", POLICY)
        projects.open_session(PROJECT, SESSION, dedicated=False)
        environment = projects.get(PROJECT).sessions[SESSION].environment_id
        fields: dict[str, object] = {
            "run_id": "run-salvaged",
            "context": {
                "project_id": PROJECT,
                "session_id": SESSION,
                "environment_id": environment,
            },
            "task": TASK,
            "started_at": "2026-11-27T12:00:00+00:00",
            "ended_at": "2026-11-27T12:00:01+00:00",
            "stopped": "answered",
            "answer": "Done.",
            "final_text": "Done.",
            "messages": [],
            "tools": [],
            **case.fields,
        }
        errors: list[str] = []
        completion = await record_and_acknowledge(
            fields, 0, (), projects=projects, error=errors.append
        )
        assert completion.recorded, errors
        assert completion.status == 0, errors
        (entry,) = projects.runs(PROJECT, SESSION)
        record = projects.run(PROJECT, SESSION, entry.name)
    finally:
        projects.close()
    assert (record.stopped, record.answer, record.final_text) == ("answered", "Done.", "Done.")
    for name, value in case.kept.items():
        if name == "usage":
            assert record.usage is not None
            assert len(record.usage) == value, record.usage
        elif name in ("delivered", "messages", "tools"):
            assert getattr(record, name) == value
        else:
            assert record.summaries[name] == value
    salvaged = cast(dict[str, Any], record.summaries[SALVAGED])
    assert set(salvaged["left_out"]) == case.left_out, salvaged
    assert salvaged.get("minimal", False) is case.minimal
    assert salvaged.get("notices_may_repeat", False) is case.repeat
    # Every reader sees it: the completion, the stopped event's fields, and the next run.
    assert completion.salvaged == salvaged
    assert salvage_of(record) == {SALVAGED: salvaged}
    assert errors
    assert "kept without" in errors[0]
    store = ProjectStore(tmp_path / "state")
    try:
        previous = repeated_after(store.control, PROJECT, SESSION)
    finally:
        store.close()
    assert previous == (entry.name if case.repeat else None)
    if previous is not None:
        hook = NoticesMayRepeat(previous)
        run = Transcript(context=agent.AgentContext(messages=[]))
        (told,) = await hook.notices("start", run)
        assert told.framing == NOTICES_MAY_REPEAT.text
        assert await hook.notices("start", run) == ()


def _fields(environment: str, run_id: str, started: str, **extra: object) -> dict[str, object]:
    """A run's record as ``record_and_acknowledge`` takes it: answered, with an answer, no
    messages and no tools, ended a second after ``started``; ``extra`` its other fields."""
    ended = (datetime.fromisoformat(started) + timedelta(seconds=1)).isoformat()
    return {
        "run_id": run_id,
        "context": {"project_id": PROJECT, "session_id": SESSION, "environment_id": environment},
        "task": TASK,
        "started_at": started,
        "ended_at": ended,
        "stopped": "answered",
        "answer": "Done.",
        "final_text": "Done.",
        "messages": [],
        "tools": [],
        **extra,
    }


async def test_a_salvaged_root_with_a_child_still_warns_the_next_run(tmp_path: Path) -> None:
    """A root that delegated keeps its record after its child's, whose name sorts after
    the root's since the child started later: the session's latest root record, not its
    latest record, says whether the next root run is told its notices may repeat (the
    last review's C1)."""
    projects = ProjectStore(tmp_path / "state")
    try:
        projects.create(PROJECT, "minimal", POLICY)
        projects.open_session(PROJECT, SESSION, dedicated=False)
        env = projects.get(PROJECT).sessions[SESSION].environment_id
        root_start = "2026-11-27T12:00:00+00:00"
        root = run_name(datetime.fromisoformat(root_start), "run-root")
        errors: list[str] = []
        with projects.control.write() as tx:  # the root is running: its started event
            tx.sql.execute(
                "INSERT INTO run_events VALUES (?,?,?,1,?,'started','{}')",
                (PROJECT, SESSION, root, root_start),
            )
        child = _fields(
            env, "run-child", "2026-11-27T12:10:00+00:00",
            role="delegated", parent=root, delegation="dlg-1",
        )  # fmt: skip
        assert (
            await record_and_acknowledge(child, 0, (), projects=projects, error=errors.append)
        ).recorded, errors
        r = await record_and_acknowledge(
            _fields(env, "run-root", root_start, delivered={"jobs": ["exe-1", "exe-1#1"]}),
            0,
            (),
            projects=projects,
            error=errors.append,
        )
        assert r.recorded
        assert r.salvaged
        assert r.salvaged.get("notices_may_repeat")
        found = repeated_after(projects.control, PROJECT, SESSION)
        assert found == root, f"the next root run is not told: latest record is {found}"
    finally:
        projects.close()


def test_a_summary_that_is_not_json_is_kept_without_what_is_not() -> None:
    """A hook's summary is checked where it is contributed: what of it is not JSON is left
    out element by element and named; a summary under a name that is not an identifier is
    refused whole."""
    summaries: dict[str, Any] = {}
    contribute(summaries, "jobs", {"ok": [1, "two"]})
    contribute(summaries, "mixed", {"items": [1, object(), 3], "when": object(), "fine": "x"})
    contribute(summaries, "bad name", 1)
    assert summaries["jobs"] == {"ok": [1, "two"]}
    assert summaries["mixed"] == {"items": [1, 3], "fine": "x"}
    assert set(summaries[REFUSED]["mixed"]) == {"items.1", "when"}
    assert "bad name" in summaries[REFUSED]
    assert "bad name" not in summaries


@pytest.mark.parametrize("way", WAYS)
async def test_a_resumed_tree_whose_sandbox_is_replaced_is_not_retried(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: Way
) -> None:
    """A root interrupted by a worker away past the window is resumed by automatic
    recovery; the Resume's own claim then finds the environment's sandbox replaced. That
    ends the Resume with its reason recorded, and is not a transient loss, so nothing
    retries the tree: the user's Resume decides."""
    async with arrangement(harness, tmp_path, way) as service:
        case = Case(harness, service, monkeypatch)
        await managed_claims(case)
        run = await run_one(case, [Reply("Never.", before=lambda: worker_away(case))])
        claims = case.claims
        assert claims is not None
        claims.away = False
        assert await what_starts_next(service) == "recovery"
        control = service.stores.projects.control

        def ended() -> list[dict[str, str]]:
            with control.read() as tx:
                rows = tx.sql.execute(
                    "SELECT detail FROM research_observations WHERE project=? AND session=? "
                    "AND kind='interruption'",
                    (PROJECT, SESSION),
                ).fetchall()
            return [cast(dict[str, str], json.loads(row[0])) for row in rows]

        async def replaced() -> None:
            await eventually(ended, timeout=20)

        claims.replace_at = claims.calls + 2  # its first renewal finds another sandbox
        with contextlib.suppress(Exception):
            await run_next(case, "recovery", script=[Reply("Never.", before=replaced)])
        ((found,),) = [ended()]
        transient = interruption(control, PROJECT, SESSION, found["run"])
        starts = await what_starts_next(service)
    assert found["reason"] == "environment_claim_ended", found
    assert transient is not None
    assert "kind" not in transient, transient
    assert run != found["run"]
    assert starts != "recovery"


async def test_a_finish_refused_once_is_taken_as_given_after_a_resume(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finish short of achieved that lacks its account of the work it gives up is
    refused once for the plan and the run's research work (PD-10): the run is then
    interrupted, the worker away past the window, and automatic recovery resumes it. The
    Resume's attempt, the same work, finishes the same way and is taken as given, its
    plan keeping what it lacked: a refusal is never given twice for one work, so a Resume
    cannot hold a finish for good."""
    from .test_path_plan_tools import finishing, planned

    async with arrangement(harness, tmp_path, "direct") as service:
        case = Case(harness, service, monkeypatch)
        await managed_claims(case)
        await run_one(
            case,
            [
                *planned(),
                finishing("finish", ["The other cell."]),
                Reply("Never.", before=lambda: worker_away(case)),
            ],
        )
        claims = case.claims
        assert claims is not None
        claims.away = False
        assert await what_starts_next(service) == "recovery"
        await run_next(
            case,
            "recovery",
            script=[finishing("finish-again", ["The other cell."]), Reply("Finished.")],
        )
        documents = harness.documents()
        try:
            current = SessionPlans(documents).current(USER_PLANS)
        finally:
            documents.close()
    assert current is not None
    assert current.head.status == "completed", current.head
    assert any("step cells" in gap for gap in current.head.unaccounted), current.head
