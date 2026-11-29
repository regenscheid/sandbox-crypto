# SPDX-License-Identifier: MIT
"""When a main run's view folds near the run's end, what a fold leaves of the skills the
run loaded, and what the run's records say happened: walked end to end through the
harness (``cli.main`` against the in-process worker and the scripted gateway), so that
the production wiring is what runs.

``TIMINGS`` is the first table: one row per safe point at which a fold is due, past the
trigger (docs/specs/context-management.md, CM-24), with the run's state there, and what
the specification says follows: the fold waits for the hard wall while the run is
closing (its plan finished, an answer of its taking its closing), and goes on
otherwise, and at the wall always. A held row checks that the call after the safe point
sends the call before it unchanged and then what was added, so that it reads the prompt
cache the earlier call wrote (CM-32), that the record says why the fold waited, and
that the next run applies what this one kept (CM-24a). Gating is on state: a reply waits
for the archive to hold a fold, never for a time.

``SKILLS`` walks what a fold does to the skills a run loaded (CM-29b, SK-12, SK-38): a
body a fold takes out of the view is named in that rebuild's state block and loads whole
again; a body the system message gives stays loaded. ``WATCHER`` walks a watcher check
whose model call fails (docs/BACKGROUND-JOBS.md): what the wait's result, the job's
check-in record and the job itself show. ``RECORDS`` walks a run whose calls outgrow
their inline bound (``context/history/snapshot.py``): what its saved record, the
command's transcript, the time reader (``tool-mix``) and the view's calibration say of
them; the workspace's run view says the same in its own test (``transcript.test.ts``).
The last row walks a ``read_file`` of a returned task's file whose result a job's notice
cuts as it rides on it (CM-12, PD-46): what the read register and the acceptance record.

The tables walk the faults the third test run showed (2026-11-28): a fold begun past the
trigger and applied after ``plan_finish`` broke the final answer's cache (``folds.py:298-299``
applied a kept fold at any safe point, ``320-324`` began one), loaded skill bodies
dropped without a word (``skills/tool.py:318-325``), a watcher failure with no cause
(``jobs.py:1061-1080``), and ``usage: []`` for usage the stored history kept
(``harness.py:730``); and one the reviews found: a read the riding notices cut, recorded
whole (``loop.py:716-723``, ``reads.py:97``).
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, cast

import pytest

from sandbox_science.contracts import ExecutionContext, ExecutionState
from sandbox_science.orchestrator.accounting import account
from sandbox_science.orchestrator.capabilities import DEFAULT_OUTPUT_CHARS
from sandbox_science.orchestrator.cli_tool_mix import measure
from sandbox_science.orchestrator.confinement.wire import HOOK_ASKS
from sandbox_science.orchestrator.context.folding import FoldLifecycle, FoldPoint
from sandbox_science.orchestrator.context.history import Archive, body
from sandbox_science.orchestrator.context.history.memory import RunMemory
from sandbox_science.orchestrator.context.history.reads import Register, reads_of
from sandbox_science.orchestrator.context.history.snapshot import INLINE_BYTES
from sandbox_science.orchestrator.delegation.outcome import Outcome, Target
from sandbox_science.orchestrator.documents import USER
from sandbox_science.orchestrator.hooks import Closing as HookClosing
from sandbox_science.orchestrator.hooks import Notice, RunView, TurnHook, overrides
from sandbox_science.orchestrator.jobstate import JobState
from sandbox_science.orchestrator.loop import run_task
from sandbox_science.orchestrator.model import ModelTurn, ToolCall, ToolSpec
from sandbox_science.orchestrator.notices import FOLD_REGION, STATE_BLOCK
from sandbox_science.orchestrator.projects import ProjectStore, RunRecord
from sandbox_science.orchestrator.runstate import RunState
from sandbox_science.orchestrator.skills import builtin
from sandbox_science.orchestrator.skills.builtin import builtin_pack
from sandbox_science.orchestrator.skills.store import SkillStore
from sandbox_science.orchestrator.tool_entry import Request, ToolEntry, ToolOutcome
from sandbox_science.orchestrator.tools import Toolbox
from sandbox_science.orchestrator.worker_client import WorkerClient
from sandbox_science.testing import eventually

from .loop_harness import (
    AREA,
    PLAN,
    PROJECT,
    SESSION,
    TOKEN,
    Harness,
    Message,
    Reply,
    call,
    start_job,
)
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker
from .scripted import ScriptedModel
from .test_delegation import delegating as delegating
from .test_history_folds import PRINT, ROOMIER, ROOMY, ROOMY_ENRICHED, folds, name, seed
from .test_path_closing import AGENT, agent_plan, plan_calls, plans
from .test_run_service import post

# Its rows run real shell calls and jobs through the local backend, and run after run.
pytestmark = pytest.mark.slow

Json = dict[str, Any]
Walk = Callable[[Harness], Awaitable["Seen"]]
CONTEXT = ExecutionContext(project_id=PROJECT, session_id=SESSION, environment_id="e")

UNDER: Final = 14
"""Seeded earlier calls of 20,000 characters (``seed``) that put a main run's first call
under ``ROOMY``'s trigger, 97,500 tokens, with the plan's notice and two plan calls:
about 91,000 tokens with the system message and the tools."""
OVER: Final = 16
"""Seeded earlier calls that put a main run's first call past ``ROOMY``'s trigger and
under its wall, 117,000 tokens: about 101,000."""
TO_TRIGGER: Final = 3
"""``PRINT``'s results, about 2,800 tokens each as the shell samples them, that take a
view from ``UNDER`` past the trigger and not to the wall."""
TO_WALL: Final = 10
"""``PRINT``'s results that take a view from ``UNDER`` past the wall."""
TRIGGER, WALL = 97_500, 117_000
"""``ROOMY``'s fold trigger and hard wall (C = 130,000, CM-27)."""
LONG_MESSAGE: Final = "Here is the table to use:\n" + "0123456789 abcdefghij\n" * 1_900
"""A user's message of about 42,000 characters, some 10,500 tokens: one that takes a view
from ``UNDER`` past the trigger as it arrives."""


def printing(count: int) -> list[tuple[str, Json]]:
    return [("shell", {"script": PRINT})] * count


def events(harness: Harness, record: RunRecord) -> list[Json]:
    """The run's ``fold`` events' data, in order."""
    store = ProjectStore(harness.state)
    try:
        found = RunState(store.control).events(PROJECT, SESSION, name(record))
    finally:
        store.close()
    return [e.data for e in found if e.kind == "fold"]


def estimates(record: RunRecord) -> list[int]:
    """What the view measured before each call, in tokens (``ViewMeter``)."""
    calls = cast(list[Json], cast(Json, record.summaries["view"])["calls"])
    return [int(c["estimated"]) for c in calls]


def folded(request: Sequence[Message]) -> bool:
    """Whether a request carries a fold region: a view rebuilt by a fold."""
    return any(str(m.get("content", "")).startswith(FOLD_REGION.text) for m in request)


def plan_status(harness: Harness) -> str:
    store, close = plans(harness)
    try:
        current = store.current(AGENT)
        assert current is not None
        return current.head.status
    finally:
        close()


GATE: Final = 60.0
"""Seconds a gate waits for the state it waits for before the row fails, saying which: a
bound for a broken row, never a time a passing row waits."""


async def fold_kept(harness: Harness) -> None:
    """Return once the archive holds a fold record: a fold whose enrichment is done."""

    def kept() -> bool:
        store = ProjectStore(harness.state)
        try:
            rows = Archive(store.control).messages(PROJECT, SESSION, start=1, limit=400)
        finally:
            store.close()
        return any(row.entry.kind == "fold" for row in rows)

    await eventually(
        lambda: asyncio.to_thread(kept), timeout=GATE, describe="a fold record in the archive"
    )


# --- The table: when a fold that is due waits (CM-24) -----------------------------------


@dataclass
class Seen:
    """What a walk leaves: the run's record, the request of the call before the safe point
    in question and the one after it, and the run's ``fold`` events."""

    record: RunRecord
    before: list[Message]
    after: list[Message]
    folds: list[Json] = field(default_factory=list[Json])


@dataclass(frozen=True)
class Timing:
    """A safe point at which a fold is due, the run's state there, and what CM-24 says
    follows there: the fold waits for the wall (``held``, naming why) or goes on."""

    name: str
    walk: Walk
    held: str | None
    """Why the fold waits, as its ``held`` event names it; ``None``: it goes on."""
    enriched: bool = False
    """Whether the fold is one whose narrative the run's model writes while the run goes
    on, ready by the safe point, as the third test run's was; else skeleton-only."""
    points: int = 1
    """The safe points at which it waited (``summaries.folds.held``); its ``held`` event
    is written once for them all."""


async def plan_finished(harness: Harness, printed: int) -> Seen:
    """An active plan's one step completed, then, in one reply, ``printed`` results and the
    plan finished; then the final answer. The safe point is the final answer's."""
    agent_plan(harness, active=True)
    seed(harness, UNDER)

    def finish(messages: list[Message]) -> Sequence[tuple[str, Json]]:
        return [*printing(printed), *plan_calls(harness, "finish")(messages)]

    script = [
        Reply(calls_from=plan_calls(harness, "progress")),
        Reply(calls_from=finish),
        Reply("Done: the step is complete."),
    ]
    record = await harness.run("run-1", script, options=ROOMY)
    assert plan_status(harness) == "completed"
    measured = estimates(record)
    assert max(measured[:2]) < TRIGGER, measured
    _, before, after = harness.gateway.main
    return Seen(record, before, after, events(harness, record))


async def finished_under_the_wall(harness: Harness) -> Seen:
    seen = await plan_finished(harness, TO_TRIGGER)
    assert TRIGGER < estimates(seen.record)[2] < WALL, estimates(seen.record)
    return seen


async def finished_at_the_wall(harness: Harness) -> Seen:
    seen = await plan_finished(harness, TO_WALL)
    assert estimates(seen.record)[2] > WALL, estimates(seen.record)
    return seen


async def ready_when_the_plan_finished(harness: Harness) -> Seen:
    """The third test run's sequence: the fold began with the plan's last step open, its
    narrative written while the run went on, and was ready once the plan was finished;
    the final answer came at the next safe point."""
    agent_plan(harness, active=True)
    seed(harness, OVER)

    async def after_the_finish_is_asked() -> None:
        # The narrative is ready only once the call that finishes the plan is under way.
        await eventually(
            lambda: len(harness.gateway.main) >= 2,
            timeout=GATE,
            describe="the call that finishes the plan",
        )

    narrative = json.dumps({"narrative": "Earlier work, as its outline shows.", "keys": []})
    harness.gateway.enrich = [Reply(narrative, before=after_the_finish_is_asked)]
    script = [
        Reply(calls_from=plan_calls(harness, "progress")),
        Reply(calls_from=plan_calls(harness, "finish"), before=lambda: fold_kept(harness)),
        Reply("Done: the step is complete."),
    ]
    record = await harness.run("run-1", script, options=ROOMY_ENRICHED)
    assert plan_status(harness) == "completed"
    assert TRIGGER < estimates(record)[0] < WALL, estimates(record)
    _, before, after = harness.gateway.main
    found = events(harness, record)
    assert found[0]["state"] == "started", found
    return Seen(record, before, after, found)


async def answered_with_new_input(harness: Harness) -> Seen:
    """The run answers; the user's long message arrives as it does, so its closing takes
    a turn for it, past the trigger; the run answers again."""
    seed(harness, UNDER)

    async def arrive() -> None:
        post(harness, "m-1", LONG_MESSAGE)

    script = [
        Reply(calls=[call("plan_read")]),
        Reply("A1: the table is next.", before=arrive),
        Reply("A2: noted; the table is in hand."),
    ]
    record = await harness.run("run-1", script, options=ROOMY)
    measured = estimates(record)
    assert max(measured[:2]) < TRIGGER < measured[2] < WALL, measured
    _, before, after = harness.gateway.main
    return Seen(record, before, after, events(harness, record))


async def working(harness: Harness) -> Seen:
    """The control: the same results, and the run working on after them: the fold is due
    and goes on."""
    seed(harness, UNDER)
    script = [
        Reply(calls=[call("plan_read")]),
        Reply(calls=printing(TO_TRIGGER)),
        Reply(calls=[call("plan_read")]),
        Reply("Done: the step is complete."),
    ]
    record = await harness.run("run-1", script, options=ROOMY)
    measured = estimates(record)
    assert max(measured[:2]) < TRIGGER < measured[2] < WALL, measured
    _, before, after, _ = harness.gateway.main
    return Seen(record, before, after, events(harness, record))


def replan(harness: Harness) -> Callable[[list[Message]], list[tuple[str, Json]]]:
    """A new plan, made over the current one as the store has it when the model asks."""

    def calls(_: list[Message]) -> list[tuple[str, Json]]:
        store, close = plans(harness)
        try:
            current = store.current(AGENT)
            assert current is not None
            ref = current.head.ref.model_dump(mode="json")
        finally:
            close()
        made = call(
            "plan_create", operation_id="own-plan-2", body=PLAN, reason="Plan the next part.",
            expected_current=ref,
        )  # fmt: skip
        # The results first: a draft fences the effects that would start work.
        return [*printing(TO_TRIGGER), made]

    return calls


async def read_after_the_finish(harness: Harness) -> Seen:
    """The plan finished with the results that take the view past the trigger, then the
    finished plan read: reading it is no work, so the call after the read waits too; then
    the final answer. The safe point is the final answer's."""
    agent_plan(harness, active=True)
    seed(harness, UNDER)

    def finish(messages: list[Message]) -> Sequence[tuple[str, Json]]:
        return [*printing(TO_TRIGGER), *plan_calls(harness, "finish")(messages)]

    script = [
        Reply(calls_from=plan_calls(harness, "progress")),
        Reply(calls_from=finish),
        Reply(calls=[call("plan_read")]),
        Reply("Done: the step is complete."),
    ]
    record = await harness.run("run-1", script, options=ROOMY)
    assert plan_status(harness) == "completed"
    measured = estimates(record)
    assert max(measured[:2]) < TRIGGER < measured[2] < measured[3] < WALL, measured
    _, _, before, after = harness.gateway.main
    return Seen(record, before, after, events(harness, record))


async def started_again(harness: Harness) -> Seen:
    """The plan finished, then a new one made with the results that take the view past the
    trigger: the run works again, and the fold that is due goes on."""
    agent_plan(harness, active=True)
    seed(harness, UNDER)
    script = [
        Reply(calls_from=plan_calls(harness, "progress")),
        Reply(calls_from=plan_calls(harness, "finish")),
        Reply(calls_from=replan(harness)),
        Reply("Done: the next part is planned."),
    ]
    record = await harness.run("run-1", script, options=ROOMY)
    measured = estimates(record)
    assert max(measured[:3]) < TRIGGER < measured[3] < WALL, measured
    _, _, before, after = harness.gateway.main
    return Seen(record, before, after, events(harness, record))


async def finish_refused(harness: Harness) -> Seen:
    """The results, then a finish the plan refuses (a stale status revision): the plan is
    not finished, and the fold that is due goes on."""
    agent_plan(harness, active=True)
    seed(harness, UNDER)

    def stale(messages: list[Message]) -> Sequence[tuple[str, Json]]:
        ((tool, arguments),) = plan_calls(harness, "finish")(messages)
        wrong = {**arguments, "expected_status_revision": arguments["expected_status_revision"] + 7}
        return [*printing(TO_TRIGGER), (tool, wrong)]

    script = [
        Reply(calls_from=plan_calls(harness, "progress")),
        Reply(calls_from=stale),
        Reply("Done: the step is complete."),
    ]
    record = await harness.run("run-1", script, options=ROOMY)
    assert plan_status(harness) == "active"
    measured = estimates(record)
    assert max(measured[:2]) < TRIGGER < measured[2] < WALL, measured
    _, before, after = harness.gateway.main
    return Seen(record, before, after, events(harness, record))


TIMINGS: Final[tuple[Timing, ...]] = (
    Timing("plan_finished", finished_under_the_wall, "finished"),
    Timing("plan_finished_ready", ready_when_the_plan_finished, "finished", enriched=True),
    Timing("plan_read_after_the_finish", read_after_the_finish, "finished", points=2),
    Timing("answered_new_input", answered_with_new_input, "answered"),
    Timing("plan_finished_at_the_wall", finished_at_the_wall, None),
    Timing("plan_started_again", started_again, None),
    Timing("finish_refused", finish_refused, None),
    Timing("working", working, None),
)


@pytest.mark.parametrize("row", TIMINGS, ids=[row.name for row in TIMINGS])
async def test_a_fold_that_is_due_waits_while_the_run_closes(harness: Harness, row: Timing) -> None:
    """CM-24 as amended: under the wall, a run that is closing neither starts nor applies a
    fold; a fold ready then is kept for the next run (CM-24a); at the wall, and while the
    run works, folds go on."""
    harness.gateway.per_token = 4.0
    seen = await row.walk(harness)
    summary = folds(seen.record)
    if row.held is None:
        assert folded(seen.after)
        assert not folded(seen.before)
        assert summary["folds"]
        assert not [e for e in seen.folds if e.get("state") == "held"]
        return
    # The call after the safe point is the one before it, then what was added: it reads
    # what that call wrote to the prompt cache.
    assert seen.after[: len(seen.before)] == seen.before
    assert not folded(seen.after)
    assert summary["folds"] == []
    held = [e for e in seen.folds if e.get("state") == "held"]
    assert [e["reason"] for e in held] == [row.held], seen.folds
    assert held[0]["tokens"] > TRIGGER
    assert summary["held"] == row.points  # the safe points at which the fold waited
    after = await harness.run("run-2", [Reply("Again.")], options=ROOMY)
    if row.enriched:
        # Ready, the fold was kept, and the next run starts from it, as carried.
        kept = summary["kept"]
        assert cast(Json, after.summaries["view"])["folds"][:1] == [kept]
        carried = [f for f in cast(list[Json], folds(after)["folds"]) if f.get("carried")]
        assert [(f["fold"], f["carried"]) for f in carried] == [(kept, name(seen.record))]
        assert len(summary["calls"]) == 1
    else:
        # Nothing is lost by waiting: the next run, which is not closing, folds at once.
        assert folds(after)["folds"]
        assert folded(harness.gateway.main[0])


WORKED_ON: Final = 7
"""Replies of two ``PRINT`` results each after the finish: from ``UNDER`` past the trigger
by the second, and past the wall by the fifth."""


@pytest.mark.parametrize("finished", [True, False], ids=["after_its_finish", "no_finish"])
async def test_a_run_that_works_on_after_its_finish_folds_with_its_narrative(
    harness: Harness, finished: bool
) -> None:
    """A run that works on after its finish, as one answering a review's findings or a
    message does, or a child that submitted early, folds as a working run does: its
    first call that does work ends the finish's wait, so the fold that is then due begins
    with its narrative under the wall, rather than waiting at each safe point and folding
    skeleton-only at the wall (the review of lane K5). The control has no finish."""
    harness.gateway.per_token = 4.0
    agent_plan(harness, active=True)
    seed(harness, UNDER)
    narrative = json.dumps({"narrative": "Earlier work, as its outline shows.", "keys": []})
    harness.gateway.enrich = [Reply(narrative) for _ in range(4)]
    steps = ("progress", "finish") if finished else ()
    opening = [Reply(calls_from=plan_calls(harness, step)) for step in steps] or [
        Reply(calls=[call("plan_read")]),
        Reply(calls=[call("plan_read")]),
    ]
    work = [
        # The narrative is kept before the view reaches the wall, once the fold began.
        Reply(calls=printing(2), before=(lambda: fold_kept(harness)) if n == 3 else None)
        for n in range(WORKED_ON)
    ]
    record = await harness.run("run-1", [*opening, *work, Reply("Done.")], options=ROOMY_ENRICHED)
    assert (plan_status(harness) == "completed") is finished
    measured = estimates(record)
    assert measured[3] > TRIGGER, measured  # the fold is due from the fourth call
    assert max(measured) < WALL, measured  # and applied, with its narrative, under the wall
    found = events(harness, record)
    assert not [e for e in found if e.get("state") == "held"], found
    assert [e for e in found if e.get("state") == "started"], found
    applied = cast(list[Json], folds(record)["folds"])
    assert applied, found
    assert all(f["state"] == "applied" for f in applied), applied  # each with its narrative


# --- What the engine is told: why the run is closing, at each safe point ----------------


class Recording:
    """A fold engine that folds nothing and keeps why the run was closing at each safe
    point, as the lifecycle hook told it (``FoldLifecycle.closing_reason``)."""

    def __init__(self) -> None:
        self.closing: Callable[[], str | None] | None = None
        self.seen: list[str | None] = []

    async def before_call(self, point: FoldPoint) -> bool:
        self.seen.append(self.closing() if self.closing is not None else None)
        return True

    async def overflow(self, point: FoldPoint) -> bool:
        return False

    async def finish_background(self) -> None:
        return None

    async def response_returned(self) -> None:
        return None

    def summary(self) -> object | None:
        return None


class Round(TurnHook):
    """A closing that takes one more turn for new input, once, as a message that arrives
    with the answer does."""

    name = "round"

    def __init__(self) -> None:
        self.taken = False

    async def closing(self, run: RunView, answer: str | None) -> HookClosing:
        if self.taken:
            return HookClosing()
        self.taken = True
        return HookClosing("continue", (Notice(self.name, ("input-1",), "New input: ", {}),))


def made(name: str, *, refused: bool = False) -> ToolEntry:
    """A tool named ``name`` whose calls succeed, or are refused, at once."""

    async def handle(request: Request) -> ToolOutcome:
        if refused:
            text = json.dumps({"error": {"kind": "invalid_request", "message": "no result"}})
            return ToolOutcome(text, {"error": "invalid_request"})
        return ToolOutcome("{}", {})

    spec = ToolSpec(name, f"The {name} tool.", {"type": "object", "properties": {}})
    return ToolEntry(spec, "read", handle)


def turn(*names: str) -> ModelTurn:
    return ModelTurn(None, tuple(ToolCall(f"c-{n}", n, "{}") for n in names))


@dataclass(frozen=True)
class Reasons:
    """A run's replies, and why the run is closing at each safe point after the first, as
    CM-24 counts it: ``finished`` once a finishing call succeeded and until a call after it
    does work (any successful call but a read of the plan), ``answered`` at the call after
    an answer, ``report`` in the report round."""

    name: str
    replies: tuple[ModelTurn, ...]
    told: tuple[str | None, ...]
    max_turns: int = 50
    refused: frozenset[str] = frozenset()
    rounds: bool = False


REASONS: Final[tuple[Reasons, ...]] = (
    Reasons("working", (turn("lookup"), turn("lookup"), ModelTurn("Done.")), (None, None)),
    Reasons("submitted", (turn("submit_result"), ModelTurn("Done.")), ("finished",)),
    Reasons(
        "submit_refused",
        (turn("submit_result"), ModelTurn("Done.")),
        (None,),
        refused=frozenset({"submit_result"}),
    ),
    Reasons(
        "submitted_then_working",
        (turn("submit_result"), turn("lookup"), ModelTurn("Done.")),
        ("finished", None),
    ),
    Reasons(
        "submitted_then_refused",
        (turn("submit_result"), turn("lookup"), ModelTurn("Done.")),
        ("finished", "finished"),
        refused=frozenset({"lookup"}),
    ),
    Reasons(
        "submitted_then_working_at_once",
        (turn("submit_result", "lookup"), ModelTurn("Done.")),
        (None,),
    ),
    Reasons("answered", (ModelTurn("A1."), ModelTurn("A2.")), ("answered",), rounds=True),
    Reasons("report_round", (turn("lookup"), ModelTurn("So far.")), ("report",), max_turns=1),
)
"""The plan's own tools come only with their hook, so the rows that finish a plan, have
its finish refused, read it or start one again walk the harness (``TIMINGS``)."""


@pytest.mark.parametrize("row", REASONS, ids=[row.name for row in REASONS])
async def test_the_engine_is_told_why_the_run_is_closing(row: Reasons) -> None:
    """At each safe point the engine reads why the run is closing from the hook that sees
    the run's turns, through the real loop: a finished plan or a submitted result (until a
    call after it does work), the call after an answer, the report round at a limit."""
    engine = Recording()
    tools = Toolbox(cast(WorkerClient, object()), CONTEXT)
    for tool in ("lookup", "submit_result"):
        tools.entries[tool] = made(tool, refused=tool in row.refused)
    hooks: tuple[TurnHook, ...] = (FoldLifecycle(engine), *((Round(),) if row.rounds else ()))
    transcript = await run_task(
        ScriptedModel(list(row.replies)),
        tools,
        "Characterize the closing.",
        run_id="r",
        max_turns=row.max_turns,
        hooks=hooks,
        folds=engine,
    )
    assert transcript.failure is None
    assert engine.seen == [None, *row.told]


def test_the_lifecycle_hook_asks_a_confined_run_nothing_per_tool_result() -> None:
    """It reads the run's tool results as the host commits them (``tool_committed``), not
    over a round trip of its own: a confined run asks it only when a reply returns, as it
    did before the closing rule (the review of lane K5)."""
    hook = FoldLifecycle(Recording())
    assert [name for name in HOOK_ASKS if overrides(hook, name)] == ["model_returned"]


# --- The table: what a fold leaves of the skills a run loaded (CM-29b) ------------------

SHIPPED: Final = Path(__file__).resolve().parents[3] / "skills" / "builtin"
"""The built-in skills this checkout ships, which the skills rows' runs are given."""
LOADED: Final = "builtin/computation"
"""A built-in skill a run loads with the skills tool; its body is about 11,000 characters."""
AT_START: Final = "builtin/literature-search"
"""A built-in skill the project's settings give at every run's start (SK-38)."""
SKILLS_TRIGGER, SKILLS_WALL = 120_000, 144_000
"""``ROOMIER``'s fold trigger and hard wall (C = 160,000, CM-27), which the skills rows
run under: their start, the system message and tools with the shipped skills' index and
``AT_START``'s body, takes about 27,200 tokens, past 20% of ``ROOMY``'s 130,000."""
SKILLS_OVER: Final = 19
"""Seeded earlier calls of 20,000 characters (``seed``) that put a skills row's first
call past ``SKILLS_TRIGGER`` and under ``SKILLS_WALL``: about 131,000 tokens."""
SKILLS_UNDER: Final = 16
"""Seeded earlier calls that keep a skills row's first two calls under
``SKILLS_TRIGGER``, at about 107,000 and 112,000 tokens, until six of ``PRINT``'s results
take its view past it, to about 128,000."""
SKILLS_FAR: Final = (125, 4_000)
"""Seeded earlier calls, and their results' characters, that put a skills row's first
call far past ``SKILLS_WALL``, about 172,000 tokens, in results too small to stub: each
fold frees about a chunk, so that its safe point folds again and again."""


def load(skill: str) -> tuple[str, Json]:
    return call("skills", action="load", names=[skill])


async def loaded_by_an_earlier_run(harness: Harness, skill: str) -> RunRecord:
    """An earlier run loaded ``LOADED``; this run's first call folds the oldest span, which
    holds that load, and the run then loads ``skill``."""
    await harness.run("run-0", [Reply(calls=[load(LOADED)]), Reply("Loaded.")])
    seed(harness, SKILLS_OVER)
    script = [Reply(calls=[load(skill)]), Reply("Done.")]
    record = await harness.run("run-1", script, options=ROOMIER)
    assert SKILLS_TRIGGER < estimates(record)[0] < SKILLS_WALL, estimates(record)
    return record


async def stubbed_in_this_run(harness: Harness, skill: str) -> RunRecord:
    """The run loaded ``LOADED``, then made results that take its view past the trigger:
    the fold's span is older work, and the load's result, past the floor and older than
    the newest five, becomes a stub. The run then loads ``skill``."""
    seed(harness, SKILLS_UNDER)
    script = [
        Reply(calls=[load(LOADED)]),
        Reply(calls=printing(6)),
        Reply(calls=[load(skill)]),
        Reply("Done."),
    ]
    record = await harness.run("run-1", script, options=ROOMIER)
    measured = estimates(record)
    assert max(measured[:2]) < SKILLS_TRIGGER < measured[2] < SKILLS_WALL, measured
    return record


async def folded_again_at_one_safe_point(harness: Harness, skill: str) -> RunRecord:
    """An earlier run loaded ``LOADED``; this run's first call is far past the wall, and
    its safe point folds again and again, the first fold taking the span that holds the
    load: the state block the call is sent, the last rebuild's, names it all the same. The
    run then loads ``skill``."""
    await harness.run("run-0", [Reply(calls=[load(LOADED)]), Reply("Loaded.")])
    seed(harness, *SKILLS_FAR)
    script = [Reply(calls=[load(skill)]), Reply("Done.")]
    record = await harness.run("run-1", script, options=ROOMIER)
    assert estimates(record)[0] > SKILLS_WALL, estimates(record)
    assert len(folds(record)["folds"]) >= 2, folds(record)["folds"]
    return record


async def named_in_the_next_run(harness: Harness, skill: str) -> RunRecord:
    """An earlier run loaded ``LOADED``; the next run's first call folds the span that
    holds it, and that run answers without loading it again; the run after that starts
    from the folded view, and its start's state block names the skill. It then loads
    ``skill``."""
    await harness.run("run-0", [Reply(calls=[load(LOADED)]), Reply("Loaded.")])
    seed(harness, SKILLS_OVER)
    first = await harness.run("run-1", [Reply("Noted.")], options=ROOMIER)
    assert folds(first)["folds"]
    script = [Reply(calls=[load(skill)]), Reply("Done.")]
    return await harness.run("run-2", script, options=ROOMIER)


@dataclass(frozen=True)
class Skills:
    """A run whose view folds, the skill it had loaded, the call after the fold, and what
    CM-29b says follows: whether that call's state block names the skill as folded out,
    and what loading it again gives (``whole``: the body; else the short note)."""

    name: str
    walk: Callable[[Harness, str], Awaitable[RunRecord]]
    skill: str
    after: int
    """The call after the fold, by its index among the run's calls."""
    named: bool
    whole: bool
    folded_here: bool = True
    """Whether the run itself folded, so that its fold events list the skill; else an
    earlier run's fold took it."""


SKILLS: Final[tuple[Skills, ...]] = (
    Skills("loaded_by_an_earlier_run", loaded_by_an_earlier_run, LOADED, 0, True, True),
    Skills("stubbed_in_this_run", stubbed_in_this_run, LOADED, 2, True, True),
    Skills("given_at_the_start", loaded_by_an_earlier_run, AT_START, 0, False, False),
    Skills("folded_again_at_one_safe_point", folded_again_at_one_safe_point, LOADED, 0, True, True),
    Skills(
        "named_in_the_next_run", named_in_the_next_run, LOADED, 0, True, True, folded_here=False
    ),
)


def given_at_start(harness: Harness, skill: str) -> None:
    """The project's skill settings give ``skill`` whole at every run's start (SK-38)."""
    store = ProjectStore(harness.state)
    try:
        skills = SkillStore(store.control)
        skills.ensure(PROJECT, builtin_pack())
        revision = skills.settings(PROJECT).revision
        skills.set_settings(PROJECT, USER, revision, always=(skill,), excluded=())
    finally:
        store.close()


@pytest.mark.parametrize("row", SKILLS, ids=[row.name for row in SKILLS])
async def test_a_fold_says_which_loaded_skills_it_took(
    harness: Harness, row: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CM-29b, SK-12, SK-38: a body a fold or a stub takes out of the view is named in every
    state block from then on, with its revision, as loading whole again, until a load gives
    it again: at a safe point that folds again and again, and at a later run's start (the
    review of lane K5), and each fold's record lists it; loading it again gives it whole. A
    body the system message gives stays loaded through the fold: it is not named, and
    loading it again gives the short note."""
    monkeypatch.setattr(builtin, "ROOT", SHIPPED)
    harness.gateway.per_token = 4.0
    given_at_start(harness, AT_START)
    record = await row.walk(harness, row.skill)
    request = harness.gateway.main[row.after]
    assert folded(request)
    block = next(
        body(str(m["content"]))
        for m in request
        if body(str(m.get("content", ""))).startswith(STATE_BLOCK.text)
    )
    # What loading it again gave the model: the last result its final call was sent.
    result = body(str(harness.gateway.main[-1][-1]["content"]))
    if row.whole:
        found = re.search(rf"{re.escape(row.skill)} at (\S+), body SHA-256", result)
        assert found is not None, result[:300]
        assert "\n<skill-" in result
        revision = found[1]
    else:
        assert result.startswith(f"{row.skill} is already loaded"), result[:300]
        revision = None
    applied = [e for e in events(harness, record) if e.get("fold")]
    assert bool(applied) is row.folded_here, applied
    if row.named:
        assert f"{row.skill} at {revision}" in block
        assert "load gives each whole again" in block
        # Each rebuild's state block names it until the load gives it again, and each
        # fold's event until then lists it.
        listed = [e for e in applied if e.get("skills")]
        assert all(e["skills"] == [row.skill] for e in listed), applied
        assert applied[:1] == listed[:1], applied
        if row.name == "folded_again_at_one_safe_point":
            assert len(listed) >= 2, applied  # folds of the one safe point
            assert len(applied) > len(listed), applied  # and one after the load
            assert row.skill not in state_block(harness.gateway.main[-1])
    else:
        assert row.skill not in block
        assert row.skill not in applied[0].get("skills", [])


def state_block(request: Sequence[Message]) -> str:
    """The state block a request carries, or nothing."""
    return next(
        (
            body(str(m["content"]))
            for m in request
            if body(str(m.get("content", ""))).startswith(STATE_BLOCK.text)
        ),
        "",
    )


# --- The table: a watcher check that fails (docs/BACKGROUND-JOBS.md) --------------------

WATCHED: Final = ("--watcher-model", "watcher", "--watcher-first-check", "0.1")
"""The job watcher on, its first check due a tenth of a second after a job starts."""
_JOB = re.compile(r"exe-[0-9a-f]{24}")


def waits_for_the_job(messages: list[Message]) -> list[tuple[str, Json]]:
    """A wait on the job the run started, as its result names it."""
    (job,) = {found for m in messages if m["role"] == "tool" for found in _JOB.findall(str(m))}
    return [call("wait_jobs", job_ids=[job])]


@dataclass(frozen=True)
class Watched:
    """What the watcher's model call meets at a job's first check, and what follows: the
    wait the model reads ends ``reason``, its check-in's note says ``said`` (for a failure,
    why the check failed and that the job is not affected), and the job runs on."""

    name: str
    reply: Callable[[Harness], Reply]
    reason: str
    said: str


def ended_then_fine(harness: Harness) -> Reply:
    """The watcher's answer that the job is fine, given once the job has ended: the wait
    ends as the job does, woken by nothing the watcher said."""

    async def end() -> None:
        await harness.end_job()

    return Reply('{"state":"fine","note":"The job waits for its file, as expected."}', before=end)


WATCHER: Final[tuple[Watched, ...]] = (
    Watched(
        "gateway_error",
        lambda harness: Reply(status=400, error="the request was refused"),
        "needs_attention",
        "The watcher could not check this job (its model call failed: the gateway answered "
        "HTTP 400); the job itself is not affected.",
    ),
    Watched(
        "unusable_answer",
        lambda harness: Reply("It seems fine to me."),
        "needs_attention",
        "The watcher could not check this job (its model's answer was not the JSON object "
        "asked for); the job itself is not affected.",
    ),
    Watched("checked", ended_then_fine, "ended", "The job waits for its file, as expected."),
)


@pytest.mark.parametrize("row", WATCHER, ids=[row.name for row in WATCHER])
async def test_a_watcher_check_that_fails_says_why(harness: Harness, row: Watched) -> None:
    """The third test run's watcher failure woke the agent with "The watcher check
    failed." and nothing more. A check whose model call fails, or whose answer is not the
    one asked for, says why in the note the agent reads and the job's check-in keeps, and
    that the job is not affected; the job runs on. A check that answers is the control."""
    reply = row.reply(harness)
    harness.gateway.reviewer = lambda messages: reply
    script = [
        Reply(calls=[start_job()]),
        Reply(calls_from=waits_for_the_job),
        Reply("The job goes on."),
    ]
    try:
        record = await harness.run("run-1", script, options=WATCHED)
        waited = cast(Json, json.loads(body(str(harness.gateway.main[-1][-1]["content"]))))
        if isinstance(waited.get("tool_result"), str):  # a job's notice rode on it
            waited = cast(Json, json.loads(waited["tool_result"]))
        assert waited["reason"] == row.reason
        check = cast(Json, waited["checkin"]) if "checkin" in waited else None
        (job,) = [j["job_id"] for j in cast(list[Json], waited["jobs"])]
        state = JobState(harness.state)
        try:
            (kept,) = [c for c in state.checkins(harness.context()) if c["job_id"] == job]
        finally:
            state.close()
        assert kept["note"] == row.said
        if row.reason == "needs_attention":
            assert check is not None
            assert check["note"] == row.said
            assert [j["state"] for j in cast(list[Json], waited["jobs"])] == ["running"]
            # The job is not affected: it is still running after the run, until it ends.
            async with WorkerClient(harness.worker.url, TOKEN) as client:
                status = await client.job_status(job, project_id=PROJECT)
            assert status.execution.state is ExecutionState.RUNNING
        assert record.stopped == "answered"
    finally:
        if row.reason == "needs_attention":
            await harness.end_job()


# --- The table: a record whose calls outgrow its inline bound -------------------------

LONG_RUN: Final = 125
"""Model calls that, each naming its upstream deployment and the gateway's version in
full, outgrow the record's 128 KiB inline bound for usage (``snapshot.INLINE_BYTES``)."""
VERSION: Final = "1.102.1+" + "v" * 120
"""The gateway's version as its header names it, 128 characters, as many as a call's
record keeps."""
UPSTREAM: Final = {
    "x-litellm-model-id": "deployment-" + "d" * 117,
    "x-litellm-model-region": "region-" + "r" * 121,
    "x-litellm-attempted-fallbacks": "0" * 128,
    "x-litellm-attempted-retries": "0" * 128,
}
"""What the gateway's headers say of the deployment that served a call, 128 characters
each, as many as a call's record keeps (``model.MAX_UPSTREAM``)."""


@dataclass(frozen=True)
class Kept:
    """A run's model calls, and what its saved record, the command's transcript, the time
    reader and the accounts say of them: inline, or an empty list beside how many the
    stored history keeps."""

    name: str
    calls: int
    inline: bool


RECORDS: Final[tuple[Kept, ...]] = (
    Kept("within_the_bound", 3, True),
    Kept("past_the_bound", LONG_RUN, False),
)


@pytest.mark.parametrize("row", RECORDS, ids=[row.name for row in RECORDS])
async def test_a_record_says_where_its_calls_usage_is(harness: Harness, row: Kept) -> None:
    """The third test run's record said ``usage: []`` for 336 calls its stored history
    kept, which its readers took for none. Past the inline bound the record's usage stays
    an empty list, its stored history counts the calls and says where they are, and the
    readers count them all from that count: the time reader (``tool-mix``), the record's
    own reader for calibration, and the accounts, each call once, by its model, with no
    call of no model added (a null usage was read as one, the review of lane K5)."""
    harness.gateway.upstream, harness.gateway.version = dict(UPSTREAM), VERSION
    # Each call is a new search: a call repeated, or a run of calls with nothing new, is
    # one the runaway guard or the resource check-ins would stop.
    searches = (
        Reply(calls=[call("history_search", query=f"note {n}")]) for n in range(row.calls - 1)
    )
    script = [*searches, Reply("Done.")]
    record = await harness.run("run-1", script)
    stored = record.stored_history
    assert stored is not None
    collections = cast(Json, stored["collections"])
    assert collections["usage"] == row.calls
    assert (stored["project"], stored["session"], stored["run"]) == (
        PROJECT,
        SESSION,
        name(record),
    )
    written = json.loads((harness.tmp / "run-1.json").read_text())
    assert record.usage is not None
    assert len(record.usage) == (row.calls if row.inline else 0)
    assert written["usage"] == [u.model_dump(mode="json") for u in record.usage]
    store = ProjectStore(harness.state)
    try:
        # Where the record says: the run's stored history, every call of it.
        kept = list(RunMemory(store.control, (PROJECT, SESSION, name(record))).usage())
        timed = measure(store, PROJECT, SESSION)
        calibration = store.usage(PROJECT, SESSION, "main")
        state = RunState(store.control)
        models = state.usage_by_model(PROJECT)
        accounted = account(state, PROJECT).total.calls
    finally:
        store.close()
    ((role, model, *_, calls, _),) = models  # one row, of the run's one model
    assert (role, calls, accounted) == ("main", row.calls, row.calls)
    assert model is not None
    assert len(kept) == row.calls
    size = sum(len(json.dumps(u.model_dump(mode="json"), ensure_ascii=False)) for u in kept)
    assert (size > INLINE_BYTES) is not row.inline, size
    (session,) = cast(list[Json], timed["sessions"])
    assert cast(Json, cast(Json, session["time"])["main"])["model_calls"] == row.calls
    assert calibration  # the latest calls, read from wherever the record keeps them


# --- The table: a read a notice rides on (CM-12, PD-46, PD-18) -------------------------

READ_TASK: Final = "Tabulate the residues and save the table."
TABLE_TEXT: Final = "a^16 mod 17, one row each:\n" + "\n" * 9_000 + "1 1 1 1 1 1 1 1\n"
"""A table ``read_file`` shows whole, 9,043 characters, which its result escapes to some
18,000: with a job's notice riding on it, the two together pass the 20,000 characters
a tool result takes (``capabilities.DEFAULT_OUTPUT_CHARS``), and the result stays whole."""
NOISY: Final = call(
    "start_job",
    script="while [ ! -e go ]; do sleep 0.02; done; head -c 3000 /dev/zero | tr '\\0' o",
    purpose="wait for go",
    expected_progress="ends when the file appears, printing 3,000 characters",
)
"""A job whose completion notice, its output's tail among it, rides on the next tool
result once the test lets it end (``Harness.end_job``)."""


def table_path(messages: list[Message]) -> str:
    """The table a returned task's result names, as the parent reads it."""
    (delegation,) = dict.fromkeys(re.findall(r"dlg-[0-9a-f]{24}", json.dumps(messages)))
    return f"work/{delegation}/table.txt"


@dataclass(frozen=True)
class TableRead:
    """The parent's read of a returned task's table, and what the read register and the
    acceptance then say of it: read whole, or read in part."""

    name: str
    riding: bool
    """Whether a job's completion notice rides on the read's result."""
    length: int | None
    """The read's ``length``: ``None`` reads the table whole."""
    whole: bool


TABLE_READS: Final[tuple[TableRead, ...]] = (
    TableRead("a_notice_rides_on_it", True, None, True),
    TableRead("read_alone", False, None, True),
    TableRead("read_in_part", False, 1_000, False),
)


@pytest.mark.parametrize("row", TABLE_READS, ids=[row.name for row in TABLE_READS])
async def test_a_read_a_notice_rides_on_is_whole_and_acceptance_says_so(
    delegating: Harness, row: TableRead
) -> None:
    """A ``read_file`` result a job's notice rides on stays whole, the notice beside it:
    the read register records the read whole, and the acceptance of the task whose file it
    was names the file read. Before, the notice cut the result to its head and tail, and
    the read counted for nothing (the review of lane K5). The controls: the read alone,
    and a read of a range, which the register records in part and the acceptance names as
    read in part."""
    harness = delegating

    async def end() -> None:
        await harness.end_job()

    def read(messages: list[Message]) -> list[tuple[str, Json]]:
        ranged = {"length": row.length} if row.length is not None else {}
        return [call("read_file", path=table_path(messages), **ranged)]

    def accept(messages: list[Message]) -> list[tuple[str, Json]]:
        (delegation,) = dict.fromkeys(re.findall(r"dlg-[0-9a-f]{24}", json.dumps(messages)))
        return [call("accept_delegation", delegation_id=delegation)]

    child = [
        Reply(calls=[call("write_file", path=f"{AREA}/table.txt", content=TABLE_TEXT)]),
        Reply(
            calls=[
                call(
                    "submit_result",
                    status="complete",
                    summary="Tabulated; saved as table.txt.",
                    deviations=[],
                    open_questions=[],
                    result_files=[f"{AREA}/table.txt"],
                )
            ]
        ),
        Reply("Done."),
    ]
    script = [
        Reply(calls=[call("delegate", task=READ_TASK), *([NOISY] if row.riding else [])]),
        Reply(calls_from=waits_for_the_child),
        Reply(calls_from=read, before=end if row.riding else None),
        Reply(calls_from=accept),
        Reply("The table is in hand."),
    ]
    record = await harness.run("root", script, routed={READ_TASK: child})
    assert record.stopped == "answered"
    # What the model was given for the read: the result whole, with the job's notice
    # beside it, or the result alone.
    given = next(
        str(m["content"])
        for m in harness.gateway.main[-2]
        if m["role"] == "tool" and "read_file" in str(m["content"])[:120]
    )
    message = given[1:21]
    shown = cast(Json, json.loads(body(given)))
    assert ("job_notices" in shown) is row.riding
    result = cast(Json, json.loads(str(shown["tool_result"]))) if row.riding else shown
    assert result["content"] == TABLE_TEXT[: row.length]
    if row.riding:
        assert len(body(given)) > DEFAULT_OUTPUT_CHARS  # the two together, past the bound
    store = ProjectStore(harness.state)
    try:
        ((_, found),) = Register(store.control).of_messages(PROJECT, [message])
    finally:
        store.close()
    assert found.kind == "file"
    assert found.extent == ("whole" if row.whole else "partial"), found
    assert "cut" not in found.detail
    accepted = next(
        cast(Json, json.loads(body(str(m["content"]))))
        for m in harness.gateway.main[-1]
        if m["role"] == "tool" and "accept_delegation" in str(m["content"])[:120]
    )
    (table,) = cast(list[Json], accepted["files"])
    assert table["read"] is row.whole
    assert table.get("read_in_part", False) is not row.whole
    if row.whole:
        assert "unread" not in accepted
    else:
        assert "(revision 1, read in part)" in str(accepted["unread"])


NOTICE: Final = [{"job_id": "exe-" + "1" * 24, "tail": "o" * 3_000}]
"""A job's completion notice of some 3,000 characters, as rides on a tool result."""


class Riding(TurnHook):
    """Offers ``NOTICE`` at the first tool point, as the session's jobs do."""

    name = "jobs"

    def __init__(self) -> None:
        self.done = False

    async def notices(self, point: str, run: RunView) -> tuple[Notice, ...]:
        if point != "tool" or self.done:
            return ()
        self.done = True
        return (Notice(self.name, ("exe-" + "1" * 24,), "job_notices", NOTICE),)


def reading(tool: str, text: str, record: Json) -> ToolEntry:
    """A reading tool that returns ``text`` with ``record``, as the real one does."""

    async def handle(request: Request) -> ToolOutcome:
        return ToolOutcome(text, json.loads(json.dumps(record)))

    spec = ToolSpec(tool, f"The {tool} tool.", {"type": "object", "properties": {}})
    return ToolEntry(spec, "read", handle)


EVIDENCE: Final = [
    {"evidence_id": f"evidence-{n:024x}", "role": "derivation", "type": "finite_test",
     "summary": f"Case {n}: " + "the residue is 1 for every nonzero a; " * 21}
    for n in range(18)
]  # fmt: skip
"""Eighteen evidence links of some 800 characters each, as an entry's read lists them."""
PAGE: Final = "\n".join(f"p1:{n} a^16 = 1 (mod 17) holds for a = {n % 16 + 1}." for n in range(420))
"""One PDF page of 420 lines, as ``pdf_pages`` gives it with each line's citation."""
SHA: Final = "ab" * 32


@dataclass(frozen=True)
class Reading:
    """A reading tool's result within its bound, which ``NOTICE`` rides on, and what its
    reader counts of it once the result reached the model: a check's account of the
    entry and the blocks it read (PD-18), or the read register's pages (CM-12)."""

    name: str
    tool: str
    text: str
    record: Json


READINGS: Final[tuple[Reading, ...]] = (
    Reading(
        "ledger_read",
        "ledger_read",
        json.dumps({"entry": "C-9", "revision": 1, "statement": "a^16 = 1 (mod 17). " * 120,
                    "evidence": EVIDENCE}),
        {"ledger": "ledger_read",
         "read": {"entry": "entry-9", "revision": 1, "complete": True,
                  "evidence": [e["evidence_id"] for e in EVIDENCE]}},
    ),
    Reading(
        "document_read_block",
        "document_read",
        json.dumps({"document": "doc-1", "revision": 3,
                    "blocks": [{"id": "b0", "text": "Setup. " * 1_200},
                               {"id": "b1", "text": "The proof: a^16 = 1 (mod 17). " * 300}]}),
        {"read": {"document": "doc-1", "revision": 3, "blocks": ["b0", "b1"]}},
    ),
    Reading(
        "pdf_page",
        "pdf_pages",
        PAGE,
        {"pdf": {"source": {"sha256": SHA, "path": "paper.pdf"}, "page_count": 1,
                 "pages": [{"index": 1, "label": "1", "lines": []}]}},
    ),
)  # fmt: skip


@pytest.mark.parametrize("row", READINGS, ids=[row.name for row in READINGS])
async def test_a_reading_result_a_notice_rides_on_stays_whole_and_counts(row: Reading) -> None:
    """A reading result within its bound, with a job's notice riding on it, reaches the
    model whole, the notice beside it, and its reader counts what it read: the check's
    entry read whole (so the ledger's gate counts its independent check), the document's
    block seen, the PDF's page read. Before, the notice's frame escaped the result again,
    the two passed the bound together, and the result was cut to its head and tail and
    counted for nothing (the review of lane K5)."""
    assert len(row.text) < DEFAULT_OUTPUT_CHARS  # the result within its bound
    assert len(json.dumps({"tool_result": row.text, "job_notices": NOTICE})) > (
        DEFAULT_OUTPUT_CHARS
    )  # the two together pass it, which cut the result before
    outcome = Outcome(Target("entry-9", "C-9", 1))
    tools = Toolbox(cast(WorkerClient, object()), CONTEXT)
    tools.entries[row.tool] = reading(row.tool, row.text, row.record)
    transcript = await run_task(
        ScriptedModel([turn(row.tool), ModelTurn("Done.")]),
        tools,
        "Read it.",
        run_id="r",
        hooks=(Riding(), outcome),
    )
    assert transcript.failure is None
    sent = next(str(m["content"]) for m in transcript.context.messages if m["role"] == "tool")
    assert json.loads(sent) == {"tool_result": row.text, "job_notices": NOTICE}
    (kept,) = transcript.tool_records
    assert "cut" not in kept
    match row.tool:
        case "ledger_read":
            assert outcome.read is True  # the entry's whole statement, at its revision
        case "document_read":
            assert ("block", "doc-1", "3", "b1") in outcome.seen
        case _:
            (found,) = reads_of(row.tool, "{}", kept, sent)
            assert (found.kind, found.extent, found.detail["pages"]) == ("pdf", "whole", [1])


def waits_for_the_child(messages: list[Message]) -> list[tuple[str, Json]]:
    """A wait on the delegation the run started."""
    (delegation,) = dict.fromkeys(re.findall(r"dlg-[0-9a-f]{24}", json.dumps(messages)))
    return [call("wait_delegations", delegation_ids=[delegation])]
