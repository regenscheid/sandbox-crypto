# SPDX-License-Identifier: MIT
"""The loop's delivery rules for turn hooks, with hooks of the tests' own."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from typing import Any, Literal, cast

import pytest
from pydantic import ValidationError

from sandbox_science.contracts import ExecutionContext
from sandbox_science.orchestrator.context.agent import AgentContext
from sandbox_science.orchestrator.harness import save
from sandbox_science.orchestrator.hooks import (
    Closing,
    Effect,
    Notice,
    Point,
    Refusal,
    RunView,
    TurnHook,
    prune,
)
from sandbox_science.orchestrator.loop import Transcript, attach_notices, run_task
from sandbox_science.orchestrator.model import ModelTurn
from sandbox_science.orchestrator.projects import ProjectStore, RunRecord
from sandbox_science.orchestrator.tool_entry import ToolOutcome
from sandbox_science.orchestrator.tools import Toolbox, bound
from sandbox_science.orchestrator.worker_client import WorkerClient

from .scripted import ScriptedModel, ToolCall

CONTEXT = ExecutionContext(project_id="p", session_id="s", environment_id="env")


def toolbox() -> Toolbox:
    return Toolbox(cast(WorkerClient, object()), CONTEXT)


def call() -> ModelTurn:
    """A call of a tool that does not exist: its result is an error, made locally."""
    return ModelTurn(None, (ToolCall("c1", "no_such_tool", "{}"),))


def tool_result(transcript: Transcript) -> str:
    return next(str(m["content"]) for m in transcript.context.messages if m["role"] == "tool")


class AtTool(TurnHook):
    """Offers one notice at the first tool point."""

    def __init__(self, source: str, key: str, payload: object) -> None:
        self.name, self.key, self.payload = source, key, payload
        self.done = False

    async def notices(self, point: Point, run: RunView) -> tuple[Notice, ...]:
        if point != "tool" or self.done:
            return ()
        self.done = True
        return (Notice(self.name, (f"{self.name}-1",), self.key, self.payload),)


async def test_notices_at_a_tool_point_keep_their_payloads_and_the_result() -> None:
    first, second = AtTool("a", "notices", ["a"]), AtTool("b", "notices", ["b"])
    hijack = AtTool("c", "tool_result", "replaced")
    model = ScriptedModel([call(), ModelTurn("done")])
    transcript = await run_task(model, toolbox(), "go", run_id="r", hooks=[first, second, hijack])
    seen = json.loads(tool_result(transcript))
    # A key already taken is refused, so no payload is lost under it.
    assert seen["notices"] == ["a"]
    assert "error" in json.loads(seen["tool_result"])
    assert transcript.delivered_ids("a") == {"a-1"}
    assert transcript.delivered_ids("b") == transcript.delivered_ids("c") == frozenset()


@pytest.mark.parametrize("key", ["tool", "arguments"])
async def test_a_notice_cannot_take_a_key_of_the_tool_record(key: str) -> None:
    hook = AtTool("a", key, "replaced")
    model = ScriptedModel([call(), ModelTurn("done")])
    transcript = await run_task(model, toolbox(), "go", run_id="r", hooks=[hook])
    (record,) = transcript.tool_records
    assert (record["tool"], record["arguments"]) == ("no_such_tool", "{}")
    assert transcript.delivered_ids("a") == frozenset()


async def test_a_notice_too_long_for_a_tool_result_is_not_attached() -> None:
    box = toolbox()
    big = AtTool("a", "big", "x" * box.output_chars)
    transcript = await run_task(
        ScriptedModel([call(), ModelTurn("done")]), box, "go", run_id="r", hooks=[big]
    )
    assert "error" in json.loads(tool_result(transcript))
    assert transcript.delivered_ids("a") == frozenset()


@pytest.mark.parametrize("toolbox_cut", [False, True], ids=["whole", "cut_by_the_toolbox"])
def test_the_notices_ride_beside_a_result_and_never_cut_it(toolbox_cut: bool) -> None:
    """The notices riding on a result go beside it, within half the output limit, and
    never cut it, however long the two are together: the model gets what the tool returned
    as the toolbox bounded it, and the record keeps the toolbox's own cut, if it made one,
    as it was, so the read register counts what the result read (CM-12). A notice past
    that half is not attached (above)."""
    returned = "".join(chr(ord("a") + n % 26) for n in range(40_000))
    text, record = returned[:30_000], {}
    if toolbox_cut:
        text = bound(returned, 10_000)
        record = {"cut": {"length": 40_000, "shown": [[0, 5_000], [35_000, 40_000]]}}
    kept = json.loads(json.dumps(record))
    outcome = ToolOutcome(text, cast(dict[str, Any], record))
    notice = Notice("a", ("a-1",), "notices", ["x" * 1_000])
    transcript = Transcript(context=AgentContext(messages=[]))
    attach_notices(transcript, outcome, 8_000, [notice])
    sent = json.loads(outcome.text)
    assert sent == {"tool_result": text, "notices": ["x" * 1_000]}
    assert len(outcome.text) > 8_000  # past the limit the two together, and whole
    assert outcome.record == {**kept, "notices": ["x" * 1_000]}
    assert transcript.delivered_ids("a") == frozenset()  # offered; a model call delivers it
    assert transcript.identities("a") == {"a-1"}


class Failing(TurnHook):
    name = "failing"

    async def notices(self, point: Point, run: RunView) -> tuple[Notice, ...]:
        if point == "tool":
            raise RuntimeError("the source is down")
        return ()


async def test_a_hook_failing_at_a_tool_point_costs_only_its_notices() -> None:
    model = ScriptedModel([call(), ModelTurn("done")])
    transcript = await run_task(
        model, toolbox(), "go", run_id="r", hooks=[Failing(), AtTool("a", "a", [1])]
    )
    assert (transcript.failure, transcript.final_text) == (None, "done")
    assert json.loads(tool_result(transcript))["a"] == [1]
    assert transcript.delivered_ids("a") == {"a-1"}


class Continues(TurnHook):
    def __init__(self, name: str, *, notices: bool) -> None:
        self.name, self.with_notices = name, notices
        self.asked = 0

    async def closing(self, run: RunView, answer: str | None) -> Closing:
        self.asked += 1
        if self.asked > 1 or run.turns_left <= 0:
            return Closing()
        found = (Notice(self.name, (f"{self.name}-1",), "New: ", [1]),) if self.with_notices else ()
        return Closing("continue", found)


async def test_a_continue_without_notices_accepts_and_later_hooks_are_asked() -> None:
    empty, later = Continues("empty", notices=False), Continues("later", notices=True)
    model = ScriptedModel([ModelTurn("first"), ModelTurn("second")])
    transcript = await run_task(model, toolbox(), "go", run_id="r", hooks=[empty, later])
    assert later.asked == 2
    assert transcript.final_text == "second"
    assert transcript.delivered_ids("later") == {"later-1"}


class Recording(TurnHook):
    def __init__(self, name: str, *, fails: bool = False) -> None:
        self.name, self.fails = name, fails
        self.acknowledged: list[list[str]] = []

    async def notices(self, point: Point, run: RunView) -> tuple[Notice, ...]:
        return (Notice(self.name, (f"{self.name}-1",), "Note: ", [1]),) if point == "start" else ()

    async def acknowledge(self, record: RunRecord) -> None:
        if self.fails:
            raise RuntimeError("unexpected")
        self.acknowledged.append(record.delivered[self.name])


async def test_save_acknowledges_every_source_from_the_record(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    projects = ProjectStore(tmp_path)
    projects.create("p", "minimal", "sha256:" + "a" * 64)
    projects.open_session("p", "s", dedicated=False)
    failing, other = Recording("failing", fails=True), Recording("other")
    transcript = await run_task(
        ScriptedModel([ModelTurn("x")]), toolbox(), "go", run_id="r", hooks=[failing, other]
    )
    now = datetime.now(UTC)
    fields = RunRecord(
        run_id="r",
        context=CONTEXT,
        task="go",
        started_at=now,
        ended_at=now,
        stopped=transcript.stopped,
        final_text=transcript.final_text,
        messages=list(transcript.context.messages),
        tools=[],
        delivered={source: sorted(ids) for source, ids in transcript.delivered.items()},
    ).model_dump(mode="json")
    args = argparse.Namespace(transcript=None, state_dir=tmp_path)
    errors: list[str] = []
    assert (
        await save(
            fields,
            0,
            [failing, other],
            projects=ProjectStore(args.state_dir),
            error=errors.append,
            transcript=args.transcript,
        )
        == 1
    )
    assert "the run's failing could not be acknowledged" in errors[0]
    (saved,) = projects.runs("p", "s")
    assert projects.run("p", "s", saved.name).delivered == {
        "failing": ["failing-1"],
        "other": ["other-1"],
    }
    assert other.acknowledged == [["other-1"]]


def test_a_legacy_record_reads_into_delivered_and_summaries() -> None:
    now = datetime.now(UTC).isoformat()
    legacy = {
        "run_id": "r",
        "context": CONTEXT.model_dump(mode="json"),
        "task": "go",
        "started_at": now,
        "ended_at": now,
        "stopped": "answered",
        "final_text": "x",
        "messages": [],
        "tools": [],
        "job_notice_ids": ["job-1"],
        "work_request_ids": [],
        "review_notice_ids": ["finding-1-r1"],
        "math_notice_ids": [],
        "review_summary": {"outcome": "findings"},
        "math_summary": {},
    }
    record = RunRecord.model_validate(legacy)
    assert record.delivered == {"jobs": ["job-1"], "reviews": ["finding-1-r1"]}
    assert record.summaries == {"reviews": {"outcome": "findings"}}
    dumped = record.model_dump(mode="json")
    # The workspace reads the review and math summaries by their own names.
    assert (dumped["review_summary"], dumped["math_summary"]) == ({"outcome": "findings"}, {})
    assert RunRecord.model_validate(dumped) == record


class Responds(TurnHook):
    """Asks for a response round at every closing answer, and counts its accepts."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.closings = self.accepted = 0

    async def closing(self, run: RunView, answer: str | None) -> Closing:
        self.closings += 1
        notice = Notice(self.name, (f"{self.name}-{self.closings}",), "Finding: ", [1])
        return Closing("respond", (notice,))

    async def accept(self, run: RunView) -> None:
        self.accepted += 1

    def summary(self) -> object | None:
        return {"closings": self.closings}


async def test_hooks_share_response_rounds_and_the_last_answer_stands() -> None:
    first, second = Responds("first"), Responds("second")
    model = ScriptedModel([ModelTurn("a"), ModelTurn("b"), ModelTurn("c")])
    transcript = await run_task(model, toolbox(), "go", run_id="r", hooks=[first, second])
    # Two rounds, each answering both hooks' findings; then the answer stands.
    assert (transcript.stopped, transcript.final_text) == ("answered", "c")
    # The answer to the user is the first, which the rounds' findings followed (B4).
    assert transcript.answer == "a"
    assert (transcript.response_rounds, first.accepted, second.accepted) == (2, 1, 1)
    assert transcript.delivered_ids("first") == {"first-1", "first-2"}
    hooks = {name: found for name, found in transcript.summaries.items() if name != "tool_mix"}
    assert hooks == {"first": {"closings": 3}, "second": {"closings": 3}}


class Vetoes(TurnHook):
    """Refuses every closing answer once, then stops the run."""

    name = "veto"
    veto = True

    def __init__(self) -> None:
        self.closings = 0

    async def closing(self, run: RunView, answer: str | None) -> Closing:
        self.closings += 1
        return Closing("retry" if self.closings == 1 else "stop", stopped="user_message")


async def test_a_veto_is_asked_first_and_can_stop_the_run_without_an_answer() -> None:
    veto, later = Vetoes(), Continues("later", notices=True)
    model = ScriptedModel([ModelTurn("a"), ModelTurn("b")])
    transcript = await run_task(model, toolbox(), "go", run_id="r", hooks=[later, veto])
    assert (transcript.stopped, transcript.final_text) == ("user_message", None)
    assert (veto.closings, later.asked) == (2, 0)
    assert transcript.answer is None  # neither answer was let stand


class Asks(TurnHook):
    """Continues or asks for a response round at every closing, leaving the loop alone
    to decide whether the run has room for it."""

    def __init__(self, name: str, action: Literal["continue", "respond"]) -> None:
        self.name = name
        self.action: Literal["continue", "respond"] = action
        self.closings = 0

    async def closing(self, run: RunView, answer: str | None) -> Closing:
        self.closings += 1
        notice = Notice(self.name, (f"{self.name}-{self.closings}",), "New: ", [1])
        return Closing(self.action, (notice,))


@pytest.mark.parametrize("action", ["continue", "respond"])
async def test_a_closing_the_run_has_no_room_for_adds_nothing_after_the_answer(
    action: Literal["continue", "respond"],
) -> None:
    model = ScriptedModel([ModelTurn("answer")])
    hook = Asks("a", action)
    transcript = await run_task(model, toolbox(), "go", run_id="r", max_turns=1, hooks=[hook])
    assert transcript.final_text == "answer"
    assert transcript.context.messages[-1] == {"role": "assistant", "content": "answer"}
    assert transcript.delivered_ids("a") == frozenset()


async def test_findings_that_go_out_with_a_later_continue_count_as_a_response_round() -> None:
    responds, continues = Asks("r", "respond"), Asks("c", "continue")
    model = ScriptedModel([ModelTurn(str(i)) for i in range(5)])
    transcript = await run_task(
        model, toolbox(), "go", run_id="r", max_turns=5, hooks=[responds, continues]
    )
    assert transcript.response_rounds == 2
    assert transcript.delivered_ids("r") == {"r-1", "r-2"}
    assert transcript.final_text == "4"
    assert transcript.answer == "0"


class HoldsOnce(TurnHook):
    """Holds back the first closing answer, as the plan's veto does, then accepts."""

    name = "holds"
    veto = True

    def __init__(self) -> None:
        self.closings = 0

    async def closing(self, run: RunView, answer: str | None) -> Closing:
        self.closings += 1
        return Closing("retry" if self.closings == 1 else "accept")


async def test_the_answer_is_the_first_text_a_closing_lets_stand() -> None:
    """Lab 42, B4: a run's last text replaced its answer in later runs' history. The
    answer is the text of the turn that answered: not one a veto held back, and not the
    texts of the closing rounds after it."""
    held = await run_task(
        ScriptedModel([ModelTurn("stale"), ModelTurn("the answer")]),
        toolbox(),
        "go",
        run_id="r",
        hooks=[HoldsOnce()],
    )
    assert (held.answer, held.final_text) == ("the answer", "the answer")
    new_input = await run_task(
        ScriptedModel([ModelTurn("the answer"), ModelTurn("and to the new input")]),
        toolbox(),
        "go",
        run_id="r",
        max_turns=2,
        hooks=[Asks("c", "continue")],
    )
    assert (new_input.answer, new_input.final_text) == ("the answer", "and to the new input")
    plain = await run_task(ScriptedModel([ModelTurn("only")]), toolbox(), "go", run_id="r")
    assert (plain.answer, plain.final_text) == ("only", "only")


class HoldsForOneRound(TurnHook):
    """Asks for one response round with the answer held, as a final review in ``hold``
    does (consistency review, CR-48), then accepts."""

    name = "held"

    def __init__(self) -> None:
        self.closings = 0

    async def closing(self, run: RunView, answer: str | None) -> Closing:
        self.closings += 1
        if self.closings > 1:
            return Closing()
        notice = Notice(self.name, ("held-1",), "Finding: ", [1])
        return Closing("respond", (notice,), hold_answer=True)


async def test_a_round_that_holds_the_answer_makes_the_reply_after_it_the_answer() -> None:
    model = ScriptedModel([ModelTurn("held"), ModelTurn("after the round")])
    transcript = await run_task(model, toolbox(), "go", run_id="r", hooks=[HoldsForOneRound()])
    assert (transcript.answer, transcript.final_text) == ("after the round", "after the round")
    assert transcript.response_rounds == 1
    released = await run_task(
        ScriptedModel([ModelTurn("given"), ModelTurn("after the round")]),
        toolbox(),
        "go",
        run_id="r",
        hooks=[Asks("r", "respond")],
        max_turns=2,
    )
    assert (released.answer, released.final_text) == ("given", "after the round")


async def test_an_answer_a_response_round_followed_stands_at_the_turn_limit() -> None:
    model = ScriptedModel([ModelTurn("the answer"), call(), ModelTurn("the report")])
    transcript = await run_task(
        model, toolbox(), "go", run_id="r", max_turns=2, hooks=[Asks("r", "respond")]
    )
    # The report round at the limit answers last; the answer to the user stays the first.
    assert (transcript.stopped, transcript.final_text) == ("turn_limit", "the report")
    assert transcript.answer == "the answer"
    assert transcript.turns == 3


class Fence(TurnHook):
    name = "fence"

    def __init__(self) -> None:
        self.effects: list[str] = []

    async def gate(self, effect: Effect) -> Refusal | None:
        self.effects.append(effect)
        return Refusal("conflict", "fenced") if effect == "effect" else None


async def test_a_gate_refuses_tool_calls_by_their_effect_class() -> None:
    fence = Fence()
    calls = (ToolCall("c1", "shell", '{"script": "true"}'), ToolCall("c2", "list_files", "{}"))
    model = ScriptedModel([ModelTurn(None, calls), ModelTurn("done")])
    transcript = await run_task(model, toolbox(), "go", run_id="r", hooks=[fence])
    shell, listing = (
        json.loads(str(m["content"])) for m in transcript.context.messages if m["role"] == "tool"
    )
    assert shell["error"] == {"kind": "conflict", "message": "fenced"}
    assert listing["error"]["kind"] == "internal"  # it ran, against no worker
    assert fence.effects == ["effect", "read"]


@pytest.mark.parametrize("kind", ["recursion_depth_exceeded", "recursion_loop"])
def test_a_value_nested_too_deep_is_left_out_whole(kind: str) -> None:
    """The error has a new name since pydantic 2.14.3; a value that contains itself keeps the
    old one. By a name ``prune`` did not know, it took only the innermost level each time,
    so the value stayed too deep and nothing of its summary was kept."""
    error = ValidationError.from_exception_data(
        "summary", [{"type": kind, "loc": ("found", 0, 0, 0), "input": "bottom"}]
    )
    value = {"found": [[["bottom"]], "beside"]}
    assert prune(value, error) == ({"found": ["beside"]}, ["found.0"])
