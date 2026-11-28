# SPDX-License-Identifier: MIT
"""VM-owned model/tool loops backed by scoped trusted control capabilities."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, cast

from pydantic import JsonValue

from sandbox_science.contracts.model import Counter
from sandbox_science.orchestrator.aio import owned
from sandbox_science.orchestrator.context.folding import FoldPoint, Folds
from sandbox_science.orchestrator.context.history.memory import RunMemory
from sandbox_science.orchestrator.hooks import (
    HALT_TIMEOUT_SECONDS,
    Appended,
    Closing,
    Effect,
    MessageLog,
    Notice,
    Point,
    Refusal,
    RunView,
    TurnHook,
)
from sandbox_science.orchestrator.loop import Transcript, run_task
from sandbox_science.orchestrator.model import Message, ModelGateway, ToolCall, ToolSpec
from sandbox_science.orchestrator.plan_tools import Plans, PlanTools
from sandbox_science.orchestrator.skills.tool import SkillTool
from sandbox_science.orchestrator.tools import Toolbox, ToolEntry, ToolOutcome

from .paid import PaidModel
from .transport import PATIENCE_SECONDS as PATIENCE
from .transport import Capability, Channel, TransportError
from .wire import (
    MAX_MODEL_RESPONSE_BYTES,
    AppendReply,
    Attempt,
    CancelRequest,
    Consumed,
    FoldReply,
    FoldRequest,
    HookGiven,
    HookRequest,
    LogAppend,
    LogTool,
    LoopState,
    RunGiven,
    RunReply,
    ToolboxGiven,
    ToolReply,
    ToolRequest,
    WireMessage,
    WireTurn,
    adapter,
    json_value,
    payload,
    typed,
)


def state(run: Transcript, *, system: bool = False) -> LoopState:
    """The loop's state as the host is told it; with ``system``, as only the attempt's
    first (``log_init``) and its last (the run's reply) are, its system message, which the
    host keeps from the first it gets."""
    return LoopState(
        system=WireMessage.of(run.context.messages[0]) if system else None,
        turns=run.turns,
        max_turns=run.max_turns,
        max_input_chars=run.context.max_input_chars,
        tools_chars=run.context.tools_chars,
        usage_count=len(run.context.usage),
        last_usage=run.context.usage[-1] if run.context.usage else None,
        message_count=len(run.context.messages),
        tool_count=len(run.tool_records),
        delivered={},
        offered={},
        final_text=run.final_text,
        answer=run.answer,
        held_answer=run.held_answer,
        withheld=run.withheld,
        holding=run.holding,
        pending=run.pending,
        carried=run.carried,
        room=run.room,
        response_rounds=run.response_rounds,
        held=run.held,
        stopped=run.stopped,
        halted=run.halted,
        failure=run.failure,
        phase=run.phase,
        base=run.context.base,
        since=run.context.since,
        overflowed=run.overflowed,
        prompt_provenance=run.context.prompt_provenance,
    )


class RemoteHook(TurnHook):
    def __init__(self, channel: Channel, attempt: str, slot: int, given: HookGiven) -> None:
        self.channel, self.attempt, self.slot = channel, attempt, slot
        self.name, self.veto = given.name, given.veto
        self.limits_turns = given.turn_limit
        self.holds = given.holds
        self.asks = frozenset(given.asks)
        """The methods the host's hook has of its own: the others do nothing, and the
        runtime does not ask for them."""
        self._holding = False
        """The host's hook's ``holds_answers``, as last asked: when its lease is entered,
        after each closing, and before a turn while an answer held for its round is kept,
        since ``hold``'s limit can pass in it."""

    @property
    def holds_answers(self) -> bool:
        return self._holding

    async def _refresh(self) -> None:
        if self.holds:
            self._holding = adapter(bool).validate_python(await self.ask(Capability.HOLDS_ANSWERS))

    async def ask(
        self,
        kind: Capability,
        run: RunView | None = None,
        *,
        timeout: float | None = None,
        **fields: Any,
    ) -> JsonValue:
        """Ask the host's hook. Without ``timeout`` the call waits for as long as the host
        is working on it (``PATIENCE_SECONDS``): a hook may wait on work of any length, as
        a parent's ``finishing`` waits for its children."""
        request = HookRequest(
            attempt=self.attempt,
            slot=self.slot,
            state=state(cast(Transcript, run)) if run is not None else None,
            **fields,
        )
        if timeout is not None:
            return await self.channel.request(kind, payload(request), timeout=timeout)
        return await self.channel.request(kind, payload(request), timeout=None, patience=PATIENCE)

    @asynccontextmanager
    async def lease(self) -> AsyncGenerator[None]:
        await self.ask(Capability.HOOK_ENTER)
        try:
            await self._refresh()
            yield
        finally:
            await owned(self.ask(Capability.HOOK_EXIT))

    async def notices(self, point: Point, run: RunView) -> Sequence[Notice]:
        found: tuple[Notice, ...] = ()
        if "notices" in self.asks:
            found = adapter(tuple[Notice, ...]).validate_python(
                await self.ask(Capability.NOTICES, run, point=point)
            )
        if point == "turn" and run.holding:
            await self._refresh()  # a hold's limit can pass between closings (CR-48)
        return found

    async def turn_limit(self, run: RunView) -> int | None:
        if not self.limits_turns:
            return None
        return adapter(Counter | None).validate_python(await self.ask(Capability.TURN_LIMIT, run))

    async def halt(self, run: RunView) -> str | None:
        if "halt" not in self.asks:
            return None
        # A check-in waits here for its parent's decision, and the automatic one after
        # ``DECISION_WAIT_SECONDS``: this waits longer, so that decision answers first.
        return adapter(str | None).validate_python(
            await self.ask(Capability.HALT, run, timeout=HALT_TIMEOUT_SECONDS)
        )

    async def last_call(self, run: RunView) -> str | None:
        if "last_call" not in self.asks:
            return None
        return adapter(str | None).validate_python(await self.ask(Capability.LAST_CALL, run))

    async def report_notices(self, run: RunView, limit: str) -> Sequence[Notice]:
        if "report_notices" not in self.asks:
            return ()
        return adapter(tuple[Notice, ...]).validate_python(
            await self.ask(Capability.REPORT_NOTICES, run, stopped=limit)
        )

    async def consumption(self) -> Sequence[str]:
        if "consumption" not in self.asks:
            return ()
        return typed(Consumed, await self.ask(Capability.CONSUMPTION)).ids

    async def model_returned(self, run: RunView) -> None:
        if "model_returned" not in self.asks:
            return
        await self.ask(Capability.MODEL_RETURNED, run)

    async def gate(self, effect: Effect) -> Refusal | None:
        return adapter(Refusal | None).validate_python(
            await self.ask(Capability.GATE, effect=effect)
        )

    async def observe_tool(self, run: RunView, record: dict[str, Any]) -> None:
        if "observe_tool" not in self.asks:
            return
        await self.ask(Capability.OBSERVE_TOOL, run, record=record)

    async def goes_on(self, run: RunView, answer: str) -> Sequence[Notice]:
        if "goes_on" not in self.asks:
            return ()
        return adapter(tuple[Notice, ...]).validate_python(
            await self.ask(Capability.GOES_ON, run, answer=answer)
        )

    async def went_on(self, run: RunView, notices: Sequence[Notice]) -> bool:
        # The host commits the offer it keeps, never notices the runtime sends back.
        if "went_on" not in self.asks:
            return False
        return adapter(bool).validate_python(await self.ask(Capability.WENT_ON, run))

    async def closing(self, run: RunView, answer: str | None) -> Closing:
        closing = (
            adapter(Closing).validate_python(await self.ask(Capability.CLOSING, run, answer=answer))
            if "closing" in self.asks
            else Closing()
        )
        await self._refresh()
        return closing

    async def accept(self, run: RunView) -> None:
        if "accept" not in self.asks:
            return
        await self.ask(Capability.ACCEPT, run)

    async def finishing(self, run: RunView, stopped: str) -> str | None:
        if "finishing" not in self.asks:
            return None
        return adapter(str | None).validate_python(
            await self.ask(Capability.FINISHING, run, stopped=stopped)
        )

    def summary(self) -> object | None:
        return None  # the host's hook keeps the run's record of it


class RemotePlans(RemoteHook, Plans):
    """The loop's planning marker; all authoritative gates remain on the host."""


class RemoteSkills:
    def __init__(self, given: ToolboxGiven) -> None:
        self.given = given.skills

    def summary(self, first: str | None) -> None:
        return None  # authoritative skill receipts are collected by host finalization


class RemoteToolbox(Toolbox):
    def __init__(self, channel: Channel, given: RunGiven) -> None:
        # Do not construct local worker clients, grants, repositories or tool handlers.
        self.channel, self.attempt = channel, given.attempt
        self._given = given.toolbox
        self.revision = given.toolbox.revision
        self.output_chars = given.toolbox.output_chars
        self.plans = cast(PlanTools, object()) if given.toolbox.planning else None
        self.skills = cast(SkillTool, RemoteSkills(given.toolbox)) if given.toolbox.skills else None
        self.connectors = None
        self.image_offer = given.toolbox.image_offer
        self.tool_mix = None  # the host's toolbox runs the calls and counts them
        # The host's toolbox loads the tool groups, and its replies give what it offers.
        self.groups: dict[str, tuple[ToolEntry, ...]] = {}
        self.loaded: dict[str, dict[str, str]] = {}

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        return self._given.specs

    def retool(self, given: ToolboxGiven) -> None:
        """The host's toolbox as its reply gives it: the tools it offers now."""
        self._given, self.revision = given, given.revision

    async def call(
        self,
        call: ToolCall,
        operation: str,
        *,
        model: str | None = None,
        gates: Sequence[TurnHook] = (),
    ) -> ToolOutcome:
        result = typed(
            ToolReply,
            await self.channel.request(
                Capability.TOOL,
                payload(
                    ToolRequest(attempt=self.attempt, call=call, operation=operation, model=model)
                ),
                # A tool may wait for hours: a long cell, a wait on children or jobs, a
                # call held for the user's approval.
                timeout=None,
                patience=PATIENCE,
            ),
        )
        self.retool(result.toolbox)
        return result.outcome


class RemoteLog(MessageLog):
    def __init__(self, channel: Channel, attempt: str) -> None:
        self.channel, self.attempt = channel, attempt
        self._retained: dict[str, Any] | None = None
        self.toolbox: RemoteToolbox | None = None
        """Given the host's toolbox when an appended notice loaded a tool group."""

    async def started(self, run: Transcript) -> None:
        self.run = run
        await self.channel.request(
            Capability.LOG_INIT,
            payload(FoldRequest(attempt=self.attempt, state=state(run, system=True))),
        )

    async def start_tool(self, call: ToolCall, operation_id: str) -> None:
        await self.channel.request(
            Capability.LOG_TOOL,
            payload(LogTool(attempt=self.attempt, call=call, operation=operation_id)),
        )

    async def append(self, message: Message, appended: Appended) -> Message:
        reply = typed(
            AppendReply,
            await self.channel.request(
                Capability.LOG_APPEND,
                payload(
                    LogAppend(
                        attempt=self.attempt,
                        message=WireMessage.of({} if appended.reply is not None else message),
                        kind=appended.kind,
                        notice=appended.notice,
                        reply=WireTurn.of(appended.reply) if appended.reply else None,
                        outcome=appended.outcome,
                        call=appended.call,
                        operation_id=appended.operation_id,
                        consumed={
                            key: tuple(
                                value for value in ids if value not in self.run.delivered_ids(key)
                            )
                            for key, ids in appended.consumed.items()
                        }
                        if appended.consumed is not None
                        else None,
                        usage=appended.usage,
                        usage_index=appended.usage_index,
                    )
                ),
            ),
        )
        self._retained = reply.retained
        if reply.toolbox is not None and self.toolbox is not None:
            self.toolbox.retool(reply.toolbox)
        return reply.message.message()

    async def observed_tool(self, name: str, arguments: str, outcome: ToolOutcome) -> None:
        await self.channel.request(Capability.TOOL_DONE, payload(Attempt(attempt=self.attempt)))

    def retained_tool(self, record: dict[str, Any]) -> dict[str, Any]:
        if self._retained is None:
            raise TransportError("conflict", "tool result has no committed archive receipt")
        result, self._retained = self._retained, None
        return result


class RemoteFolds(Folds):
    def __init__(
        self, channel: Channel, attempt: str, current_state: Callable[[], LoopState]
    ) -> None:
        self.channel, self.attempt, self.current_state = channel, attempt, current_state

    async def apply(self, kind: Capability, point: FoldPoint) -> bool:
        result = typed(
            FoldReply,
            await self.channel.request(
                kind,
                payload(FoldRequest(attempt=self.attempt, state=self.current_state())),
                timeout=None,
                patience=PATIENCE,
            ),
        )
        if result.kept:
            # The host's view is the one it sent last: what was made of it stays.
            if point.context.rebuilt is None:
                raise TransportError("conflict", "the host keeps a view the runtime never had")
            view = point.context.rebuilt
        elif result.rebuilt is not None:
            view = [message.message() for message in result.rebuilt]
        else:
            view = None
        point.context.restore(view, base=result.base, since=result.since)
        return result.proceed

    async def before_call(self, point: FoldPoint) -> bool:
        return await self.apply(Capability.FOLD_BEFORE, point)

    async def overflow(self, point: FoldPoint) -> bool:
        return await self.apply(Capability.FOLD_OVERFLOW, point)


class RuntimeLoops:
    """VM-local registry owns every actual root/child model loop's task and cancellation."""

    def __init__(
        self,
        channel: Channel,
        gateway: ModelGateway,
        scratch: Path,
        *,
        released: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.channel, self.gateway, self.scratch = channel, gateway, scratch
        self.active: dict[str, tuple[asyncio.Task[Transcript], asyncio.Event]] = {}
        self.released = released
        """Told each ended attempt, so its per-attempt resources go (its MCP client)."""

    async def run(self, value: JsonValue) -> JsonValue:
        given = typed(RunGiven, value)
        if given.attempt in self.active:
            raise TransportError("conflict", "attempt already scheduled in this runtime")
        if len(self.active) >= 64:
            raise TransportError("unavailable", "runtime active-tree limit reached")
        stop = asyncio.Event()
        scratch = self.scratch / (given.attempt + ".sqlite3")
        memory = RunMemory.scratch(scratch, ("runtime", "attempt", given.attempt))
        log = RemoteLog(self.channel, given.attempt)
        toolbox = log.toolbox = RemoteToolbox(self.channel, given)
        hooks = tuple(
            (RemotePlans if hook.planning else RemoteHook)(self.channel, given.attempt, slot, hook)
            for slot, hook in enumerate(given.hooks)
        )
        model = (
            self.gateway.model(given.model)
            .for_role("delegated" if given.role == "delegated" else "main", given.profile)
            .limited(max_output=given.max_output, max_response_bytes=MAX_MODEL_RESPONSE_BYTES)
        )
        if given.cache_key is not None:
            model = model.cached_as(given.cache_key)
        task = asyncio.create_task(
            run_task(
                PaidModel(
                    self.channel,
                    model,
                    given.attempt,
                    given.model,
                    "delegated" if given.role == "delegated" else "main",
                ),
                toolbox,
                given.task,
                run_id=given.run_id,
                history=[message.message() for message in given.history],
                stop=stop,
                max_turns=given.max_turns,
                max_input_chars=given.max_input_chars,
                system=given.system,
                research_template=given.research_template,
                notes=given.notes,
                hooks=hooks,
                memory=given.memory,
                role=given.role,
                log=log,
                folds=RemoteFolds(self.channel, given.attempt, lambda: state(log.run))
                if given.folding
                else None,
                memory_store=memory,
                on_started=log.started,
                on_tool=log.observed_tool,
            )
        )
        self.active[given.attempt] = task, stop
        try:
            try:
                run = await asyncio.shield(task)
            except asyncio.CancelledError:
                return payload(RunReply(attempt=given.attempt, interrupted=True))
            return payload(
                RunReply(
                    attempt=given.attempt,
                    # With the system message: an attempt whose first request failed before
                    # the host kept it still ends with its transcript.
                    state=state(run, system=True),
                    summaries=cast(dict[str, JsonValue], json_value(run.summaries)),
                )
            )
        finally:
            # A cancelled transport handler must join its shielded model loop before
            # closing scratch storage or dropping the only remaining task owner.
            if not task.done():
                task.cancel()
            try:
                with suppress(asyncio.CancelledError):
                    await owned(task)
            finally:
                self.active.pop(given.attempt, None)
                memory.control.close()
                for suffix in ("", "-wal", "-shm"):
                    scratch.with_name(scratch.name + suffix).unlink(missing_ok=True)
                if self.released is not None:
                    await owned(self.released(given.attempt))

    async def cancel(self, value: JsonValue) -> JsonValue:
        request = typed(CancelRequest, value)
        active = self.active.get(request.attempt)
        if active is None:
            return None
        task, stop = active
        if request.explicit:
            stop.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await asyncio.shield(task)
        return None

    async def close(self) -> None:
        for task, _ in self.active.values():
            task.cancel()
        await asyncio.gather(*(task for task, _ in self.active.values()), return_exceptions=True)
