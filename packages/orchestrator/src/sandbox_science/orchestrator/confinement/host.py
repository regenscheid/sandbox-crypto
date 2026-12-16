# SPDX-License-Identifier: MIT
"""Trusted per-attempt capability handlers; no agent loop runs in this service."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import secrets
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import replace
from typing import Any, Final, cast

from pydantic import JsonValue

from sandbox_science.orchestrator.aio import owned, stopping, threaded
from sandbox_science.orchestrator.connectors import ConnectorError
from sandbox_science.orchestrator.context.agent import AgentContext
from sandbox_science.orchestrator.context.folding import FoldPoint, Folds
from sandbox_science.orchestrator.context.history.collections import Collection
from sandbox_science.orchestrator.context.history.log import RunArchive
from sandbox_science.orchestrator.context.history.retention import fits
from sandbox_science.orchestrator.continuity.models import ModelIntents
from sandbox_science.orchestrator.continuity.records import (
    CURRENT,
    Ownership,
    authority,
    check_owner,
)
from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.hooks import (
    Appended,
    Closing,
    Effect,
    MessageLog,
    Notice,
    Refusal,
    TurnHook,
    checked_ids,
    committed,
    contribute,
    guarded,
    offered,
    overrides,
    wraps_calls,
)
from sandbox_science.orchestrator.images import IMAGE
from sandbox_science.orchestrator.kernel_check import KernelCheck
from sandbox_science.orchestrator.loop import (
    CONTINUATIONS,
    CONTINUE_SOURCE,
    LOOP_NOTICES,
    REPORT_SOURCE,
    Transcript,
    attach_notices,
    not_run,
    notice_message,
    record_groups,
    user_cancelled,
)
from sandbox_science.orchestrator.mcp_direct import HeldCall, RequestCheck, parameters_digest
from sandbox_science.orchestrator.model import AssistantMessage, ChatModel, Message, ToolCall
from sandbox_science.orchestrator.model_profiles import PROFILES, ModelProfile, ModelRole, profiles
from sandbox_science.orchestrator.notices import DELEGATIONS, JOBS
from sandbox_science.orchestrator.plan_tools import Plans
from sandbox_science.orchestrator.purpose import without
from sandbox_science.orchestrator.tools import Toolbox, ToolOutcome, operation_id
from sandbox_science.orchestrator.wraps import STREAK

from .binaries import CallBinaries
from .connector_calls import failure
from .connector_hub import RELAY_SECONDS, UNSENT, ConnectorHub
from .listings import WorkerListings, report
from .models import CallbackModel
from .requests import confirm
from .transport import PATIENCE_SECONDS, Capability, Channel, TransportError
from .wire import (
    HOOK_ASKS,
    AppendReply,
    Attempt,
    CancelRequest,
    Consumed,
    FoldReply,
    FoldRequest,
    HookGiven,
    HookRequest,
    ListingReportRequest,
    LogAppend,
    LogTool,
    LoopState,
    McpAnswer,
    McpRequest,
    ModelIntent,
    ModelObserved,
    ModelTicket,
    RequestConfirmation,
    RequestConfirmed,
    RunGiven,
    RunReply,
    ToolboxGiven,
    ToolReply,
    ToolRequest,
    WireMessage,
    adapter,
    json_value,
    payload,
    typed,
)

_log = logging.getLogger(__name__)
CONNECTOR_CALLBACKS: Final = frozenset(
    {Capability.CONFIRM_REQUEST, Capability.PUBLISH_MCP_BINARY, Capability.REPORT_MCP_LISTING}
)
"""The callbacks of an MCP request's client: the runtime's on the direct path, a
connector's on connector sandboxes (docs/specs/connector-sandboxes.md, CS-12)."""
RUNTIME_SUMMARIES: Final = frozenset(
    {"length", "empty_answers", "runaway", "model_fallback", "failure", "refusal", "budget",
     "memory"}
)  # fmt: skip
"""The run summaries a confined runtime's loop writes that its host does not: the answers
the output limit cut off and the empty ones asked for again, the runaway guard, the model
fallback, the loop's failure, a model's refusal, the gateway's budget refusal and the
working memory's limit. Every other summary of a confined run is the host's."""
MAX_RUNTIME_SUMMARIES: Final = 1024 * 1024
"""The most the runtime's summaries may take, as compact JSON: a run's record keeps them,
and a record past what a run's preparation reads (``projects.RUN_READ_BYTES``) would
stop every later run of its session."""


REPORT_LIMITS: Final = frozenset({"turn_limit", "runaway", "context_limit"})
"""The limits the loop itself takes its report round at; a hook's ``last_call`` gives the
others, which the host hears as it answers."""
MAX_REPORT_DETAIL: Final = 1000
"""The longest detail of a report round's limit: the loop's own are a sentence."""
MAX_OUTPUT_TOKENS: Final = 10_000_000
"""The most output tokens a cut-off answer's request to continue may name."""
MAX_STREAK_TEXT: Final = 256
"""The longest tool name or error kind an error-streak nudge may name."""
PASSIVE: Final = frozenset({"wait_agent_message", "wait_jobs", "ask_user"})
"""The calls that only wait, for a message, a job or the user's answer, and own no effect
that must finish: the run's Stop or its runtime's loss ends them, as it ends a call still
waiting at the job notices' gate, and the job notices' own points and closing, which wait
for their notices (``Prepared.interrupt``)."""
ABANDONED: Final = frozenset(
    {
        Capability.TOOL,
        Capability.FOLD_BEFORE,
        Capability.FOLD_OVERFLOW,
        Capability.NOTICES,
        Capability.GATE,
        Capability.HALT,
        Capability.CLOSING,
        Capability.FINISHING,
    }
)
"""The requests the run's Stop abandons at the host, as a local loop abandons what it
awaits (RS-11): a tool call, whatever it does, a fold's work before a model call or after
a context error, such as its wait at the wall for a fold still running, whose lifecycle's
lease exit then settles it, and a hook's work at a safe point, a gate, a halt, a closing or
its finishing, such as a wait for children (``Prepared.abandon``). The host's bookkeeping
of what the loop committed (its archive, leases and intents) always finishes."""
REPLY_SECONDS: Final = 60.0
"""How long the host waits for a stopped attempt's terminal reply once the runtime said its
loop had ended: the reply follows at once."""
ENDED_ON_CONTROL: Final = "ended_on_control"
"""The summary of a stopped run that ended as the host keeps it, which says why: its
runtime gave no terminal state the host could take (``Prepared.stopped``)."""


def loop_notice_refusal(
    source: str, payload: object, *, limits: AbstractSet[str], continuation: int
) -> str | None:
    """Why a confined loop's own notice from ``source`` cannot carry ``payload``, or
    ``None`` when it may: the shape the loop gives it (``loop._report``, ``_run_task``).
    A report round names a limit the loop takes one at (``REPORT_LIMITS``) or one of the
    attempt's hooks gave (``limits``), and bounded detail; a request to continue a cut-off
    answer, a bounded output-token count, ``CONTINUATIONS`` and the attempt's next
    continuation as the host counts them (``continuation``), at most ``CONTINUATIONS``;
    an error-streak nudge, a tool, an error kind and the streak's ``STREAK`` failed
    calls."""
    if not isinstance(payload, dict):
        return "its payload is no object"
    found = cast(dict[str, object], payload)
    if source == REPORT_SOURCE:
        if set(found) != {"limit", "detail"}:
            return "a report names its limit and its detail, and nothing else"
        limit, detail = found["limit"], found["detail"]
        if not isinstance(limit, str) or limit not in REPORT_LIMITS | limits:
            return "its limit is none the loop or the attempt's hooks give"
        if not isinstance(detail, str) or not 0 < len(detail) <= MAX_REPORT_DETAIL:
            return f"its detail is no text of 1 to {MAX_REPORT_DETAIL:,} characters"
        return None
    if source == CONTINUE_SOURCE:
        if set(found) != {"output_tokens", "continuation", "at_most"}:
            return "a continuation names its output tokens, its number and the most, alone"
        tokens = found["output_tokens"]
        if tokens is not None and not (type(tokens) is int and 0 <= tokens <= MAX_OUTPUT_TOKENS):
            return f"its output tokens are no count of at most {MAX_OUTPUT_TOKENS:,}"
        if found["at_most"] != CONTINUATIONS or type(found["at_most"]) is not int:
            return f"a run continues its answers at most {CONTINUATIONS} times"
        if continuation > CONTINUATIONS:
            return f"the attempt has continued its answers {CONTINUATIONS} times already"
        if found["continuation"] != continuation or type(found["continuation"]) is not int:
            return f"it is the attempt's continuation {continuation}"
        return None
    if set(found) != {"tool", "error", "failed_calls"}:
        return "an error streak names its tool, its error kind and its failed calls, alone"
    for key in ("tool", "error"):
        value = found[key]
        if not isinstance(value, str) or not 0 < len(value) <= MAX_STREAK_TEXT:
            return f"its {key} is no text of 1 to {MAX_STREAK_TEXT} characters"
    if found["failed_calls"] != STREAK or type(found["failed_calls"]) is not int:
        return f"a streak is {STREAK} failed calls"
    return None


def runtime_summaries(summaries: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """What a confined run's record takes of its runtime's summaries: the keys of
    ``RUNTIME_SUMMARIES`` alone, refused past ``MAX_RUNTIME_SUMMARIES``, before the record
    is saved."""
    kept = {key: value for key, value in summaries.items() if key in RUNTIME_SUMMARIES}
    size = len(json.dumps(kept, ensure_ascii=False, separators=(",", ":")).encode())
    if size > MAX_RUNTIME_SUMMARIES:
        raise TransportError(
            "invalid_request",
            f"the runtime's run summaries take {size:,} bytes, past the "
            f"{MAX_RUNTIME_SUMMARIES:,} a run's record keeps of them",
        )
    return kept


def remote_outcome(outcome: ToolOutcome) -> ToolOutcome:
    """Send bounded control-flow metadata while full evidence stays with its host owner."""
    record = (
        outcome.record
        if fits(outcome.record, 65536)
        else {
            "transport_preview": True,
            **({"error": str(outcome.record["error"])[:256]} if "error" in outcome.record else {}),
        }
    )
    return ToolOutcome(outcome.text, record, whole=outcome.whole, image=outcome.image)


class Prepared:
    """Connection-owned authority; request payloads cannot replace its context/grants."""

    def __init__(
        self,
        given: RunGiven,
        owner: Ownership,
        toolbox: Toolbox,
        hooks: Sequence[TurnHook],
        log: MessageLog,
        folds: Folds | None,
        on_tool: Callable[[str, str, ToolOutcome], Awaitable[None]] | None,
        *,
        relayed: bool = False,
    ) -> None:
        self.given, self.toolbox, self.hooks = given, toolbox, tuple(hooks)
        self.owner = owner
        self.relayed = relayed
        """Whether its connector calls go out through control's hub, which says when the
        frame of each of their requests is written (``sending``): such a call has begun only
        from then (docs/specs/connector-sandboxes.md, CS-34)."""
        self.model_profiles = dict(PROFILES.get() or {})
        self.log, self.folds, self.on_tool = log, folds, on_tool
        self.leases: dict[int, AbstractAsyncContextManager[None]] = {}
        self.shadow: Transcript | None = None
        self.rebuilt_sent: list[Message] | None = None
        """The view a fold rebuilt that the host last sent the runtime, which keeps it."""
        self.max_turns = given.max_turns
        """The attempt's turn limit: the admitted one, until a hook's ``turn_limit`` sets
        it; the runtime's loop state must carry it."""
        self.answers = 0
        """The model answers this attempt committed: what its model calls are counted by,
        and its tool calls' turns, whatever turns the runtime's loop state says, which the
        host keeps for display."""
        self.reported = False
        """Whether it committed an answer at its turn limit, its report round's: after it,
        no main or delegated model call is admitted (``spent``)."""
        self.task_pending = given.task is not None
        self.tool: ToolOutcome | None = None
        self.tool_call: ToolRequest | None = None
        self.tool_notices: list[Notice] = []
        self.notices: list[Notice] = []
        self.offers: dict[int, tuple[Notice, ...]] = {}
        """Each hook's offer to carry the run past its last answer (``goes_on``), until
        the runtime asks it to commit (``went_on``)."""
        self.images: list[tuple[Notice, str]] = []
        self.observed_tool: tuple[ToolCall, ToolOutcome] | None = None
        self.pending_calls: dict[str, ToolCall] = {}
        self.intent: LogTool | None = None
        self.binaries = CallBinaries()
        self.relaying: ToolCall | None = None
        """The connector call whose request the host is relaying to the runtime (D98)."""
        self.confirmed: dict[int, HeldCall] = {}
        """The permission requests the host confirmed for this attempt (``confirm_request``),
        each with the call it was confirmed for: its server, method, tool and the digest of
        its parameters."""
        self.observation: dict[str, Any] | None = None
        self.observed_slots: set[int] = set()
        self.retooled = False
        """Whether the notices of the append in progress loaded a tool group."""
        self.continuations = 0
        """The loop's requests to continue a cut-off answer this attempt committed."""
        self.limits: set[str] = set()
        """The limits the attempt's hooks gave for its last call (``last_call``), which its
        report round may name."""
        self._memory_close: Callable[[], None] | None = None
        self._lock = asyncio.Lock()
        self._closing = False
        self._child_wait = False
        self._passive_wait: asyncio.Task[Any] | None = None
        self._abandonable: asyncio.Task[Any] | None = None
        """The request the runtime's loop waits on here, of a kind its Stop abandons
        (``ABANDONED``)."""
        self._abandoned = False
        """Whether the run's Stop came (``abandon``): a request of a kind it abandons that
        crosses it, sent before the runtime heard of it, ends at once as it comes, as does
        a main or delegated model call's intent (``HostLoops.capability``), unanswered,
        until the Stop's cancel ends the runtime's loop."""
        self.gating: asyncio.Task[Any] | None = None
        """The tool call waiting at the job notices' gate, which has had no effect yet."""
        self.unsent: asyncio.Task[Any] | None = None
        """The connector call relayed through control's hub that has nothing at its project's
        connector now: its request waits for the connector or a slot of it, or the call,
        held for the user's answer, waits between its tries. It owns no effect, so its
        runtime's loss ends it (``interrupt``), as it ends a call at the job notices' gate."""
        self._unbegun: str | None = None
        """The operation of the connector call in progress through the hub that no frame of
        its has carried yet: it has not begun (``sending``)."""
        self._close_task: asyncio.Task[None] | None = None

    @property
    def spent(self) -> bool:
        """Whether the attempt has taken its turns and its report round, as the host counts
        its committed answers."""
        return self.reported and self.answers >= self.max_turns

    @property
    def abandoned(self) -> bool:
        """Whether the run's Stop came (``abandon``): no call of its loop starts after it,
        a tool's or a model's."""
        return self._abandoned

    @property
    def closing(self) -> bool:
        """Whether the attempt closes (``close``): its loop ended, its Stop came or its
        runtime went, and no new request of its goes out to a connector."""
        return self._closing

    def sending(self) -> None:
        """Control's hub writes the frame of one of the attempt's ``tools/call`` requests
        now (``RelayTarget.sending``): from here on the connector call in progress may have
        begun (``loop.close_stopped``), and has something at its connector (``unsent``).
        Nothing awaits between this and the write."""
        if self._unbegun is not None and self.shadow is not None:
            self.shadow.dispatched.add(self._unbegun)
        self._unbegun = None
        self.unsent = None

    def _through_hub(self, call: ToolCall) -> bool:
        """Whether ``call`` is a connector call this attempt relays through control's hub."""
        connectors = self.toolbox.connectors
        return self.relayed and connectors is not None and call.name in connectors.tools

    def _notified(self, notices: Sequence[Notice]) -> None:
        """The toolbox loads the tool groups the notices entering the conversation make
        relevant; the reply to the append that carried them gives the runtime the
        toolbox (``retooled``)."""
        revision = self.toolbox.revision
        self.toolbox.notified(notices)
        self.retooled = self.retooled or self.toolbox.revision != revision

    def sync(self, state: LoopState) -> Transcript:
        """Apply loop metadata while retaining historical payloads at the host store."""
        given = self.given
        if (state.max_turns, state.max_input_chars) != (self.max_turns, given.max_input_chars):
            raise TransportError("denied", "runtime changed the admitted attempt limits")
        if self.shadow is None:
            from sandbox_science.orchestrator.context.history.memory import RunMemory

            if not isinstance(self.log, RunArchive):
                raise TransportError(
                    "internal", "confined attempts require canonical archive storage"
                )
            if state.system is None:
                raise TransportError(
                    "invalid_request", "the attempt's first loop state carries its system message"
                )
            memory = RunMemory.archived(self.log)
            self.shadow = Transcript(
                context=AgentContext(
                    memory=memory,
                    messages=memory.messages(
                        [state.system.message(), *(m.message() for m in given.history)]
                    ),
                    usage=memory.usage(),
                ),
                tool_records=memory.tools(),
                # The notices attached here load their tool groups in this toolbox.
                notified=self._notified,
            )
        run = self.shadow
        if (
            len(run.context.messages) != state.message_count
            or len(run.tool_records) != state.tool_count
        ):
            raise TransportError("conflict", "runtime state does not match committed events")
        if state.usage_count == len(run.context.usage) + 1 and state.last_usage is not None:
            run.context.usage.append(state.last_usage)
        if len(run.context.usage) != state.usage_count:
            raise TransportError("conflict", "runtime usage is not contiguous")
        omitted = {
            "system",
            "message_count",
            "tool_count",
            "usage_count",
            "last_usage",
            "max_input_chars",
            "tools_chars",
            "base",
            "since",
        }
        for name, value in state.model_dump(exclude=omitted).items():
            if name not in {"delivered", "offered", "prompt_provenance"}:
                setattr(run, name, value)
        # Never fewer turns than the answers committed here, which bound its model calls
        # (``spent``); the runtime's count, a call ahead while one is made, is for display.
        run.turns = max(run.turns, self.answers)
        if state.delivered or state.offered:
            raise TransportError("invalid_request", "historical receipts do not cross loop state")
        run.context.max_input_chars = state.max_input_chars
        run.context.tools_chars = state.tools_chars
        run.context.restore(run.context.rebuilt, base=state.base, since=state.since)
        run.context.prompt_provenance = state.prompt_provenance
        return run

    async def call(self, kind: Capability, value: JsonValue) -> JsonValue:
        """Restore captured epoch authority; a caller supplies neither scope nor epoch."""
        with authority(self.owner), profiles(self.model_profiles):
            if not isinstance(self.log, RunArchive):
                raise TransportError("internal", "missing canonical attempt archive")
            with self.log.archive.control.read() as tx:
                check_owner(tx.sql, self.owner)
            return await self._call(kind, value)

    async def _call(self, kind: Capability, value: JsonValue) -> JsonValue:
        if kind is Capability.HOOK_EXIT:
            # The runtime's loop leaves its hooks' leases only once it has left its calls:
            # one still holding the attempt's lock is one its cancelled loop no longer
            # waits for, as at the user's Stop (``interrupt``).
            self.interrupt()
        async with self._active(kind, value):
            if kind is Capability.LOG_INIT:
                self.sync(typed(FoldRequest, value).state)
                return None
            if kind is Capability.LOG_APPEND:
                return await self.append(typed(LogAppend, value))
            if kind is Capability.LOG_TOOL:
                request = typed(LogTool, value)
                if self.shadow is None or self.pending_calls.get(request.call.id) != request.call:
                    raise TransportError("conflict", "tool intent has no committed model call")
                # The call's turn is the answer that asked for it, the last one committed
                # here: never loop state, which only some hooks' requests carry.
                expected = operation_id(f"{self.given.run_id}-t{self.answers - 1}", request.call)
                if request.operation != expected or self.intent is not None:
                    raise TransportError("conflict", "tool intent identity differs or is pending")
                await self.log.start_tool(request.call, request.operation)
                self.intent = request
                return None
            if kind is Capability.TOOL:
                request = typed(ToolRequest, value)
                if (
                    self.tool is not None
                    or self.intent is None
                    or (self.intent.call, self.intent.operation)
                    != (request.call, request.operation)
                ):
                    raise TransportError(
                        "conflict", "tool dispatch has no matching unexecuted intent"
                    )
                self.tool_notices = []
                if self.shadow is not None and self._through_hub(request.call):
                    # It has begun once the hub writes its request's frame (``sending``):
                    # till then nothing of it is at its connector.
                    self._unbegun = request.operation
                elif self.shadow is not None:
                    # From here on the call may have begun: what its stopped result says
                    # (``loop.close_stopped``); nothing awaits between this and the call.
                    self.shadow.dispatched.add(request.operation)
                try:
                    # Original authority, offered tools and trusted gates come from
                    # preparation.
                    outcome = await self.toolbox.call(
                        request.call, request.operation, model=request.model, gates=self._gates()
                    )
                finally:
                    self._unbegun = self.unsent = None
                self.tool, self.tool_call = outcome, request
                return payload(
                    ToolReply(outcome=remote_outcome(outcome), toolbox=toolbox_given(self.toolbox))
                )
            if kind in (Capability.FOLD_BEFORE, Capability.FOLD_OVERFLOW):
                request = typed(FoldRequest, value)
                run = self.sync(request.state)
                if self.folds is None:
                    raise TransportError("denied", "this attempt has no folding capability")
                proceed = await (
                    self.folds.before_call(FoldPoint(run.context, run.turns))
                    if kind is Capability.FOLD_BEFORE
                    else self.folds.overflow(FoldPoint(run.context, run.turns))
                )
                rebuilt = run.context.rebuilt
                # The runtime keeps the view the host sent it last: a fold that rebuilds
                # the view sends it again, never a turn that leaves it as it is.
                kept = rebuilt is not None and rebuilt is self.rebuilt_sent
                self.rebuilt_sent = rebuilt
                return payload(
                    FoldReply(
                        proceed=proceed,
                        rebuilt=tuple(WireMessage.of(m) for m in rebuilt)
                        if rebuilt is not None and not kept
                        else None,
                        base=run.context.base,
                        since=run.context.since,
                        kept=kept,
                    )
                )
            if kind is Capability.TOOL_DONE:
                typed(Attempt, value)
                if self.observed_tool is None:
                    raise TransportError("conflict", "no completed tool observation")
                call, outcome = self.observed_tool
                if self.on_tool is not None:
                    await self.on_tool(call.name, without(call.arguments), outcome)
                self.observed_tool, self.observation = None, None
                return None
            request = typed(HookRequest, value)
            if request.slot >= len(self.hooks):
                raise TransportError("denied", "no such attempt hook capability")
            hook = self.hooks[request.slot]
            if kind is Capability.HOOK_ENTER:
                if request.slot in self.leases:
                    raise TransportError("conflict", "hook lease already entered")
                lease = hook.lease()
                await lease.__aenter__()
                self.leases[request.slot] = lease
                return None
            if kind is Capability.HOOK_EXIT:
                lease = self.leases.pop(request.slot, None)
                if lease is None:
                    raise TransportError("conflict", "hook lease not entered")
                await lease.__aexit__(None, None, None)
                return None
            if kind is Capability.HOLDS_ANSWERS:
                return hook.holds_answers
            if kind is Capability.GATE:
                if request.effect is None:
                    raise TransportError("invalid_request", "gate requires an effect")
                refusal = await hook.gate(request.effect)
                return json_value(adapter(type(refusal)).dump_python(refusal, mode="json"))
            if kind is Capability.CONSUMPTION:
                ids = checked_ids(hook.name, tuple(await hook.consumption()))
                if self.shadow is not None:
                    self.shadow.identities(hook.name).update(ids)
                return payload(Consumed(ids=ids))
            if request.state is None:
                raise TransportError("invalid_request", "hook requires committed loop state")
            run = self.sync(request.state)
            if kind is Capability.NOTICES:
                if request.point is None:
                    raise TransportError("invalid_request", "notices require a safe point")
                try:
                    # One the worker could not answer is the notice that says so.
                    result = await offered(hook, request.point, run)
                except Exception:
                    _log.error(
                        "notice hook failed: slot=%d type=%s point=%s",
                        request.slot,
                        type(hook).__name__,
                        request.point,
                    )
                    raise
                if request.point == "tool":
                    self.tool_notices.extend(result)
                else:
                    self.notices.extend(result)
                return json_value(
                    adapter(tuple[Notice, ...]).dump_python(tuple(result), mode="json")
                )
            if kind is Capability.TURN_LIMIT:
                ceiling = await guarded(hook, "turn_limit", run, hook.turn_limit(run), None)
                if ceiling is not None:
                    self.max_turns = ceiling
                return ceiling
            if kind is Capability.HALT:
                return await guarded(hook, "halt", run, hook.halt(run), None)
            if kind is Capability.LAST_CALL:
                limit = await guarded(hook, "last_call", run, hook.last_call(run), None)
                if limit is not None:
                    self.limits.add(limit)
                return limit
            if kind is Capability.REPORT_NOTICES:
                if request.stopped is None:
                    raise TransportError("invalid_request", "report notices require the limit")
                found = tuple(
                    await guarded(
                        hook, "report", run, hook.report_notices(run, request.stopped), ()
                    )
                )
                self.notices.extend(found)  # admitted as the hook's, when the runtime adds them
                return json_value(adapter(tuple[Notice, ...]).dump_python(found, mode="json"))
            if kind is Capability.MODEL_RETURNED:
                await guarded(hook, "model_returned", run, hook.model_returned(run), None)
            elif kind is Capability.OBSERVE_TOOL:
                if (
                    self.observation is None
                    or self.observed_tool is None
                    or request.slot in self.observed_slots
                ):
                    raise TransportError("conflict", "no unobserved committed tool result")
                tool_record = (
                    self.observation
                    if isinstance(hook, KernelCheck)
                    else self.observed_tool[1].record
                )
                await guarded(hook, "observe_tool", run, hook.observe_tool(run, tool_record), None)
                self.observed_slots.add(request.slot)
            elif kind in (Capability.GOES_ON, Capability.WENT_ON):
                last = run.context.messages[-1] if run.context.messages else {}
                if last.get("role") != "assistant" or last.get("tool_calls"):
                    raise TransportError(
                        "conflict", "only an answer with no tool call can carry the run on"
                    )
                if kind is Capability.WENT_ON:
                    offer = self.offers.pop(request.slot, ())
                    if not offer or not await hook.went_on(run, offer):
                        return False
                    self.notices.extend(offer)  # admitted as the hook's, now it committed
                    return True
                if request.answer is None:
                    raise TransportError("invalid_request", "goes_on requires the answer")
                found = tuple(
                    await guarded(hook, "goes_on", run, hook.goes_on(run, request.answer), ())
                )
                self.offers[request.slot] = found
                return json_value(adapter(tuple[Notice, ...]).dump_python(found, mode="json"))
            elif kind is Capability.CLOSING:
                # A closing whose hook could not be read still closes: its answer stands.
                closing = await guarded(
                    hook, "closing", run, hook.closing(run, request.answer), Closing()
                )
                self.notices.extend(closing.notices)
                return json_value(adapter(Closing).dump_python(closing, mode="json"))
            elif kind is Capability.ACCEPT:
                await guarded(hook, "accept", run, hook.accept(run), None)
            elif kind is Capability.FINISHING:
                if request.stopped is None:
                    raise TransportError("invalid_request", "finishing requires stop reason")
                return await guarded(
                    hook, "finishing", run, hook.finishing(run, request.stopped), None
                )
            else:
                raise TransportError("denied", "capability is not available on an attempt")
            return None

    async def publish(self, value: JsonValue, *, source: str = "runtime") -> JsonValue:
        """``publish_mcp_binary``: one binary item of the connector call the host is relaying
        to the runtime (D98), or to its project's connector (``source`` ``connector``).
        Outside the attempt's lock, which that call's ``tool`` holds while the runtime
        answers it; the host's index names its tool's server."""
        with authority(self.owner):
            if not isinstance(self.log, RunArchive):
                raise TransportError("internal", "missing canonical attempt archive")
            with self.log.archive.control.read() as tx:
                check_owner(tx.sql, self.owner)
            if self._closing:
                raise TransportError("denied", "attempt capability is closing")
            return await self.binaries.publish(
                value, self.relaying, self.toolbox.connectors, source=source
            )

    async def append(self, request: LogAppend) -> JsonValue:
        if self.shadow is None:
            raise TransportError("conflict", "loop state has not been initialized")
        call, outcome, operation = request.call, request.outcome, request.operation_id
        source = request.message.message()
        continued = False
        if request.kind == "assistant":
            if request.reply is None:
                raise TransportError("invalid_request", "assistant append requires its model turn")
            source = AssistantMessage.of(request.reply.turn())
        if request.kind == "task":
            if not self.task_pending or self.given.task is None:
                raise TransportError("conflict", "this attempt has no uncommitted task")
            source = {"role": "user", "content": self.given.task}
        if request.kind == "notice":
            notice = request.notice
            if notice is None:
                raise TransportError("invalid_request", "notice body is absent")
            if notice in self.notices:
                self.notices.remove(notice)
            elif LOOP_NOTICES.get(notice.source) != notice.framing or notice.ids or notice.user:
                # Only the loop's own notices, each with its fixed framing, come from the
                # runtime itself: its report round, its request to continue an answer the
                # output limit cut off, and its error-streak nudge.
                raise TransportError("denied", "notice was not returned by trusted capabilities")
            elif problem := loop_notice_refusal(
                notice.source,
                notice.payload,
                limits=self.limits,
                continuation=self.continuations + 1,
            ):
                # Each in the shape the loop gives it, the host counting continuations.
                raise TransportError("denied", f"the loop's {notice.source} notice: {problem}")
            elif notice.source == CONTINUE_SOURCE:
                continued = True
            source = notice_message(notice)
            for known, token in tuple(self.images):
                if known == notice:
                    source = {**source, IMAGE: token}
                    self.images.remove((known, token))
                    break
            self.shadow.identities(notice.source).update(notice.ids)
            # The tool groups it makes relevant, as the loop's own offer loads them.
            self._notified((notice,))
        if request.kind == "tool_result":
            if self.tool_call is None or self.tool is None:
                # A report round may decline a model's tool call without dispatch.
                reason = outcome.record.get("not_run") if outcome is not None else None
                if (
                    self.pending_calls.get(call.id if call is not None else "") != call
                    or operation is not None
                    or call is None
                    or not isinstance(reason, str)
                    or len(reason) > 128
                ):
                    raise TransportError("conflict", "tool result has no trusted execution")
                outcome = not_run(reason)
            else:
                if call != self.tool_call.call or operation != self.tool_call.operation:
                    raise TransportError(
                        "conflict", "tool result differs from its trusted dispatch"
                    )
                call, outcome, operation = (
                    self.tool_call.call,
                    copy.deepcopy(self.tool),
                    self.tool_call.operation,
                )
                attach_notices(self.shadow, outcome, self.toolbox.output_chars, self.tool_notices)
            if kept := self.binaries.recorded(call.id):
                # The items the runtime kept over publish_mcp_binary, with the call.
                merged = {**outcome.record, "mcp_binaries": kept, "binary_results": len(kept)}
                outcome = replace(outcome, record=merged)
            source = {"role": "tool", "tool_call_id": call.id, "content": outcome.text}
        consumed = (
            {key: set(ids) for key, ids in request.consumed.items()}
            if request.consumed is not None
            else None
        )
        if consumed is not None:
            for key, ids in consumed.items():
                offered = self.shadow.offered.get(key, set())
                if any(identity not in offered for identity in ids):
                    raise TransportError(
                        "denied", "receipt was not offered by trusted capabilities"
                    )
        appended = Appended(
            request.kind,
            notice=request.notice,
            reply=request.reply.turn() if request.reply is not None else None,
            call=call,
            outcome=outcome,
            operation_id=operation,
            consumed=consumed,
            usage=request.usage,
            usage_index=request.usage_index,
        )
        message = await self.log.append(source, appended)
        if IMAGE in source:
            message = {**message, IMAGE: source[IMAGE]}
        if (
            not isinstance(self.shadow.context.messages, Collection)
            or not isinstance(self.log, RunArchive)
            or self.log.last_message is None
        ):
            raise TransportError("internal", "confined history has no canonical archive entry")
        self.shadow.context.messages.append_encoded(
            {
                "archive_message": self.log.last_message,
                **({IMAGE: source[IMAGE]} if IMAGE in source else {}),
            }
        )
        if request.kind == "task":
            self.task_pending = False
        if continued:
            self.continuations += 1
        if consumed is not None:
            for key, ids in consumed.items():
                self.shadow.identities(key, delivered=True).update(ids)
        if request.kind == "assistant":
            self.reported = self.reported or self.answers >= self.max_turns
            self.answers += 1
        if request.kind == "assistant" and request.reply is not None:
            self.pending_calls = {call.id: call for call in request.reply.tool_calls}
        if request.usage is not None and request.usage_index == len(self.shadow.context.usage) + 1:
            self.shadow.context.usage.append(request.usage)
        retained = None
        if request.kind == "tool_result" and call is not None and outcome is not None:
            record = {"tool": call.name, "arguments": without(call.arguments), **outcome.record}
            retained = self.log.retained_tool(record)
            self.shadow.tool_records.append(retained)
            self.observation, self.observed_slots = record, set()
            self.observed_tool = call, outcome
            # The hooks' bookkeeping of it, here as it commits: no round trip asks for it.
            committed(self.hooks, self.shadow, record)
            if outcome.image is not None:
                self.notices.append(outcome.image[0])
                self.images.append(outcome.image)
            self.pending_calls.pop(call.id, None)
            self.tool = self.tool_call = self.intent = None
            self.tool_notices = []
        # A notice that loaded a tool group: the runtime's next model call carries it, as
        # a tool call's reply carries the tools it loaded.
        toolbox = toolbox_given(self.toolbox) if self.retooled else None
        self.retooled = False
        # The runtime keeps an answer as its later requests send it, which leaves out what
        # the gateway's answer repeats of the request (``replay``); the archive keeps it.
        kept = message.replay() if isinstance(message, AssistantMessage) else message
        return payload(
            AppendReply(message=WireMessage.of(kept), retained=retained, toolbox=toolbox)
        )

    def _notices(self, value: JsonValue) -> bool:
        """Whether a hook request is the job notices' (``JOBS``)."""
        slot = typed(HookRequest, value).slot
        return slot < len(self.hooks) and self.hooks[slot].name == JOBS.id

    def _gates(self) -> tuple[TurnHook, ...]:
        """The attempt's hooks as a tool call's gates, the job notices' marking the call as
        one the run's Stop ends while it waits there (``interrupt``)."""
        return tuple(_Gating(hook, self) if hook.name == JOBS.id else hook for hook in self.hooks)

    @asynccontextmanager
    async def _active(self, kind: Capability, value: JsonValue) -> AsyncGenerator[None]:
        async with self._lock:
            if self._closing:
                raise TransportError("denied", "attempt capability is closing")
            if kind in ABANDONED:
                if self._abandoned:
                    raise asyncio.CancelledError  # the Stop came first: nothing new starts
                self._abandonable = asyncio.current_task()
            if kind is Capability.TOOL:
                name = typed(ToolRequest, value).call.name
                self._child_wait = name == "wait_delegations"
                if name in PASSIVE:
                    self._passive_wait = asyncio.current_task()
            elif kind in (Capability.CLOSING, Capability.FINISHING):
                slot = typed(HookRequest, value).slot
                self._child_wait = (
                    slot < len(self.hooks) and self.hooks[slot].name == DELEGATIONS.id
                )
            if kind in (Capability.NOTICES, Capability.CLOSING) and self._notices(value):
                # The job notices' wait for notices being made, or for the worker's
                # listing, owns no effect: a recording is the artifact publisher's own.
                self._passive_wait = asyncio.current_task()
            if self._child_wait:
                # A wait for children owns none of them: the delegation lease does, whose
                # exit stops them, and which the runtime's loop leaves through this lock.
                self._passive_wait = asyncio.current_task()
            try:
                yield
            finally:
                self._child_wait = False
                self._passive_wait = self._abandonable = None

    async def close(self) -> None:
        """Drain admitted effects before the harness releases per-attempt resources."""
        self._closing = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        await owned(self._close_task)

    def interrupt(self) -> None:
        """End a call that only waits (``PASSIVE``), one still waiting at the job notices'
        gate, which has had no effect yet, the job notices' own wait for their notices at
        a point or a closing, a wait for children (``wait_delegations``, or the
        delegations' closing or finishing), or a connector call that has nothing at its
        connector (``unsent``): one whose request waits for the connector or a slot of it,
        which was not sent, or one held for the user's answer between its tries, whose
        request the policy middleware held unmade. As the run stops or its runtime goes,
        nothing waits for its result. None owns an effect that must finish: what a job wait
        records is the artifact publisher's own work, which goes on, a watcher's call keeps
        its reservation, and the children are their delegation lease's, whose exit stops
        them. Otherwise such a call holds the attempt's lock, and the run's end, for as long
        as its wait lasts: a held call's, up to ``MAX_APPROVAL_WAIT``."""
        for waiting in {self._passive_wait, self.gating, self.unsent}:  # each task once
            if waiting is not None:
                waiting.cancel()

    def abandon(self) -> None:
        """The run's Stop (RS-11): the request its loop waits on here is abandoned, as a
        local loop abandons what it awaits, whatever it does (``ABANDONED``): a command, a
        cell, a wait for children or for the user. What a call started goes on (a job, a
        command the worker runs to its end), and its intent is left without a result, for
        the run's end to close (``loop.close_stopped``). A request of such a kind that
        comes after it, crossing the Stop on its way, ends at once (``_abandoned``), before
        it reaches the toolbox, so that its call did not run, and so does a model call's
        intent that crosses it."""
        self._abandoned = True
        self.interrupt()
        if self._abandonable is not None:
            self._abandonable.cancel()

    def stopped(self, why: str) -> Transcript | None:
        """The attempt as the host keeps it, every message it committed, ended by the run's
        Stop as a local loop ends a stopped run: for a Stop whose runtime gave no terminal
        state the host can take, ``why``, which the record keeps (``ENDED_ON_CONTROL``).
        ``None`` when its loop had not begun (no first state came)."""
        run = self.shadow
        if run is None:
            return None
        run.stopped, run.final_text = "cancelled", None
        # Only an answer the run went on past, which the user has seen, stays.
        run.answer = run.carried
        contribute(run.summaries, ENDED_ON_CONTROL, {"why": why[:512]})
        return run

    async def _close(self) -> None:
        self.interrupt()
        try:
            if self._child_wait:
                # A child wait holds _lock, but its delegation lease owns the child
                # tasks that must settle to release that lock. An active admission
                # cannot take this path: it must finish before the lease snapshots it.
                for slot in reversed(tuple(self.leases)):
                    if self.hooks[slot].name == DELEGATIONS.id:
                        await self.leases.pop(slot).__aexit__(None, None, None)
        finally:
            # One failing lease must not leave the other async generators to
            # GC finalization after their stores/resources have been closed.
            async with self._lock, AsyncExitStack() as exits:
                for slot in tuple(self.leases):
                    exits.push_async_exit(self.leases.pop(slot))


class _Gating(TurnHook):
    """A hook's gate as a confined tool call passes it, during which the run's Stop may end
    the call (``Prepared.interrupt``): one that waits there for notices has had no effect
    yet."""

    def __init__(self, hook: TurnHook, attempt: Prepared) -> None:
        self.hook, self.attempt = hook, attempt
        self.name = hook.name

    async def gate_call(self, tool: str, effect: Effect) -> Refusal | None:
        self.attempt.gating = asyncio.current_task()
        try:
            return await self.hook.gate_call(tool, effect)
        finally:
            self.attempt.gating = None


def _relayed(
    project: str, server: str, method: str, params: Mapping[str, object]
) -> HeldCall | None:
    """The held call a relayed request is, as the middleware keys it; None for parameters
    that cannot be digested."""
    tool = params.get("name") if method == "tools/call" else None
    try:
        digest = parameters_digest(params)
    except (TypeError, ValueError, RecursionError):
        return None
    return HeldCall(project, server, method, tool if isinstance(tool, str) else "", digest)


def toolbox_given(toolbox: Toolbox) -> ToolboxGiven:
    return ToolboxGiven(
        specs=toolbox.specs,
        revision=toolbox.revision,
        output_chars=toolbox.output_chars,
        planning=toolbox.plans is not None,
        skills=toolbox.skills.given if toolbox.skills is not None else None,
        image_offer=toolbox.image_offer,
    )


class HostLoops:
    """The harness runner seam: prepare capabilities, dispatch to VM, finalize its receipts."""

    def __init__(
        self,
        channel: Channel,
        projects: frozenset[str],
        *,
        control: ControlStore | None = None,
        model_roles: Mapping[str, frozenset[str]] | None = None,
        run_share: float | None = None,
        requests: RequestCheck | None = None,
        listings: WorkerListings | None = None,
        mcp_servers: Sequence[str] = (),
        hub: ConnectorHub | None = None,
        reply_seconds: float = REPLY_SECONDS,
    ) -> None:
        """``run_share`` is the part of a configured project cost limit one run may use;
        ``requests`` checks a refusal that names an MCP permission request for an attempt
        (``confirm_request``, D98), for the attempt's project only; ``mcp_servers`` are
        the direct path's servers, whose listings an attempt being prepared may report;
        ``reply_seconds``, by the channel's clock, bounds the wait for a stopped attempt's
        terminal reply once the runtime said its loop had ended. With ``hub``, the
        attempts' MCP requests go to their projects' connector sandboxes instead of the
        runtime, whose channel then carries no connector callback
        (docs/specs/connector-sandboxes.md, CS-12)."""
        self.channel, self.projects = channel, projects
        self.reply_seconds = reply_seconds
        self.requests = requests
        self.listings = listings
        """Forwards the listings an attempt's direct client reports to the worker (D98)."""
        self.mcp_servers = tuple(mcp_servers)
        self.hub = hub
        self.control, self.model_roles = control, model_roles or {}
        self.run_share = run_share
        self.attempts: dict[str, Prepared] = {}
        self.owners: dict[str, Ownership] = {}
        self.profiles: dict[str, dict[ModelRole, ModelProfile]] = {}
        self.tokens: dict[tuple[str, str, str], str] = {}

    @asynccontextmanager
    async def model_scope(self) -> AsyncGenerator[None]:
        owner = CURRENT.get()
        if owner is None or owner.project not in self.projects:
            raise TransportError("denied", "no durable attempt ownership in this scope")
        key = owner.project, owner.session, owner.run
        if key in self.tokens or len(self.tokens) >= 128:
            raise TransportError("conflict", "attempt model capability is already bound or full")
        identity = "cap-" + secrets.token_hex(24)
        self.tokens[key], self.owners[identity] = identity, owner
        self.profiles[identity] = dict(PROFILES.get() or {})
        try:
            yield
        finally:
            self.tokens.pop(key, None)
            self.owners.pop(identity, None)
            self.profiles.pop(identity, None)
            if self.hub is not None:
                # Its relays end with it: no connector's callback names them again.
                self.hub.release(identity)

    def model_capability(self) -> str:
        owner = CURRENT.get()
        key = (owner.project, owner.session, owner.run) if owner is not None else None
        if key is None or key not in self.tokens:
            raise TransportError("denied", "attempt model capability is absent or revoked")
        return self.tokens[key]

    async def capability(self, kind: Capability, value: JsonValue) -> JsonValue:
        if self.hub is not None and kind in CONNECTOR_CALLBACKS:
            # The runtime makes no MCP request on connector sandboxes: these are a
            # connector's, on its own channel, whatever they name (CS-12).
            raise TransportError("denied", "connector callbacks come from connectors")
        # Only the connection's random opaque IDs select an existing authority object.
        identity = typed(
            Attempt, {"attempt": value.get("attempt") if isinstance(value, dict) else None}
        )
        prepared = self.attempts.get(identity.attempt)
        if kind in (Capability.MODEL_INTENT, Capability.MODEL_OBSERVED):
            owner = self.owners.get(identity.attempt)
            if owner is None or self.control is None:
                raise TransportError("denied", "model capability is absent or revoked")
            with authority(owner):
                intents = ModelIntents(self.control, run_share=self.run_share)
                if kind is Capability.MODEL_INTENT:
                    request = typed(ModelIntent, value)
                    pinned = self.profiles.get(identity.attempt, {})
                    roles: dict[str, tuple[ModelRole, ...]] = {
                        "main": ("main",),
                        "delegated": ("delegated",),
                        "reviewer": ("reviewer",),
                        "watcher": ("watcher",),
                        "fold": ("fold", "overview"),
                        "skills": ("skills_metadata",),
                    }
                    if request.role is not None and request.role not in roles.get(request.kind, ()):
                        raise TransportError("denied", "model role differs from its paid kind")
                    if request.kind == "embedding":
                        if request.profile is not None:
                            raise TransportError("denied", "embeddings have no reasoning profile")
                    elif pinned and (
                        request.profile is None
                        or request.profile
                        not in (
                            pinned[role]
                            for role in (
                                (request.role,)
                                if request.role is not None
                                else roles.get(request.kind, ())
                            )
                            if role in pinned
                        )
                    ):
                        raise TransportError("denied", "model profile is outside the admitted role")
                    if request.kind in ("main", "delegated"):
                        if prepared is not None and prepared.abandoned:
                            # The run's Stop came first: the loop's model call that crossed
                            # it on its way starts no paid call, as a tool call crossing it
                            # starts nothing (``Prepared._active``).
                            raise asyncio.CancelledError
                        expected = (
                            "delegated"
                            if prepared is not None and prepared.toolbox.delegated
                            else "main"
                        )
                        if (
                            prepared is None
                            or request.kind != expected
                            or request.alias != prepared.given.model
                            or request.profile != prepared.given.profile
                        ):
                            raise TransportError(
                                "denied", "model dispatch is outside the admitted role"
                            )
                        if prepared.spent:
                            # Counted from the answers committed here, not the runtime's
                            # turns: its limit and its report round.
                            raise TransportError(
                                "denied",
                                f"the attempt has made its {prepared.max_turns:,} model "
                                "calls and its report round",
                            )
                    elif request.alias not in self.model_roles.get(
                        request.kind, frozenset()
                    ) and not (
                        request.kind == "fold"
                        and prepared is not None
                        and request.alias == prepared.given.model
                        and request.role in ("fold", "overview")
                        and request.profile == pinned.get(request.role)
                    ):
                        raise TransportError(
                            "denied", "auxiliary model role is outside configuration"
                        )
                    try:
                        ticket = await threaded(
                            intents.begin,
                            owner,
                            kind=request.kind,
                            alias=request.alias,
                            profile=request.profile,
                            role=request.role,
                            captured=request.captured,
                        )
                    except ControlError as exc:
                        if exc.message.startswith("model_budget:"):
                            raise TransportError("denied", exc.message) from None
                        raise
                    return payload(ModelTicket(identity=ticket))
                observed = typed(ModelObserved, value)
                with self.control.read() as tx:
                    row = tx.sql.execute(
                        "SELECT kind FROM research_model_calls WHERE project=? AND session=? "
                        "AND run=? AND identity=?",
                        (owner.project, owner.session, owner.run, observed.identity),
                    ).fetchone()
                if row is None or row[0] in ("main", "delegated"):
                    raise TransportError(
                        "denied", "main model receipts require the assistant archive transaction"
                    )
                await threaded(intents.observe, owner, observed.identity, observed.usage)
                return None
        if prepared is None and kind is Capability.REPORT_MCP_LISTING:
            owner = self.owners.get(identity.attempt)
            if owner is not None:
                # An attempt being prepared lists its connectors through the runtime before
                # it runs (D98): its project, session and run, and the direct path's servers.
                return payload(
                    await report(
                        self.listings,
                        typed(ListingReportRequest, value),
                        project=owner.project,
                        servers=self.mcp_servers,
                        reporter="runtime",
                        session=owner.session,
                        run=owner.run,
                    )
                )
        if prepared is None:
            raise TransportError("denied", "attempt capability is absent or revoked")
        if kind is Capability.CONFIRM_REQUEST:
            # The attempt's project, never one the runtime names: a yes or a no about one
            # request, read from the middleware's records through the worker.
            reply = await confirm(self.requests, prepared.owner.project, value)
            if typed(RequestConfirmed, reply).confirmed:
                asked = typed(RequestConfirmation, value)
                prepared.confirmed[asked.request] = HeldCall(
                    prepared.owner.project, asked.server, asked.method, asked.tool, asked.arguments
                )
            return reply
        if kind is Capability.PUBLISH_MCP_BINARY:
            return await prepared.publish(value)
        if kind is Capability.REPORT_MCP_LISTING:
            # The attempt's project, session and run, never the runtime's word, and one of
            # the attempt's connector servers only.
            connectors = prepared.toolbox.connectors
            owner = prepared.owner
            return payload(
                await report(
                    self.listings,
                    typed(ListingReportRequest, value),
                    project=owner.project,
                    servers=connectors.servers if connectors is not None else (),
                    reporter="runtime",
                    session=owner.session,
                    run=owner.run,
                )
            )
        return await prepared.call(kind, value)

    async def relay_mcp(
        self,
        server: str,
        method: str,
        params: Mapping[str, object],
        *,
        session: str,
        run: str | None,
    ) -> dict[str, Any]:
        """One MCP request of the current attempt's connectors, made by the runtime's direct
        client (``mcp_request``, D98): its listings while the attempt is prepared, and the
        calls its toolbox admitted. A ``tools/call`` names the model's call while it is
        relayed, so that the runtime can publish its binary results; a held call's failure
        is taken only for a request the host confirmed for this attempt."""
        identity = self.model_capability()

        async def send(call: str | None) -> McpAnswer:
            try:
                asked = McpRequest(
                    attempt=identity,
                    call=call,
                    server=server,
                    method=cast(Any, method),
                    params=cast(dict[str, JsonValue], dict(params)),
                    session=session,
                    run=run,
                )
            except ValueError:
                raise ConnectorError("unavailable", "the MCP request cannot be relayed") from None
            try:
                return typed(
                    McpAnswer,
                    await self.channel.request(
                        Capability.MCP_REQUEST, payload(asked), timeout=RELAY_SECONDS
                    ),
                )
            except TransportError as error:
                # A call may have left before the runtime's answer was lost: its effect is
                # unknown. A listing changes nothing.
                if method == "tools/call" and error.kind not in ("denied", "invalid_request"):
                    raise ConnectorError(
                        "no_usable_answer", "the agent runtime's answer was lost"
                    ) from None
                raise ConnectorError(
                    "unavailable", f"the agent runtime did not make the request ({error.kind})"
                ) from None

        return await self._relayed(identity, server, method, params, send)

    async def relay_connector(
        self,
        project: str,
        server: str,
        method: str,
        params: Mapping[str, object],
        *,
        session: str,
        run: str | None,
    ) -> dict[str, Any]:
        """One MCP request of the current attempt's connectors, made by the connector
        sandbox of ``project`` (docs/specs/connector-sandboxes.md, CS-13), the project the
        run's client was made for. It goes out only for an attempt whose durable owner is of
        that project, and only to that project's connector; nothing is sent otherwise, nor
        for an attempt that closes, whose runtime went, say. A call's request has nothing at
        the connector until the hub writes its frame (``Prepared.unsent``)."""
        hub = self.hub
        try:
            identity = self.model_capability()
        except TransportError:
            raise ConnectorError(
                "denied", "no attempt holds this request; nothing was sent"
            ) from None
        owner = self.owners.get(identity)
        if hub is None or owner is None or owner.project != project:
            raise ConnectorError(
                "denied", "the attempt is not of this connector's project; nothing was sent"
            )

        async def send(call: str | None) -> McpAnswer:
            prepared = self.attempts.get(identity)
            if prepared is not None and prepared.closing:
                raise ConnectorError(
                    "connector_unavailable",
                    "the attempt is closing, its runtime gone; nothing was sent",
                    UNSENT,
                )
            waiting = asyncio.current_task() if prepared is not None and call is not None else None
            if prepared is not None and waiting is not None:
                prepared.unsent = waiting
            try:
                return await hub.request(
                    project,
                    identity,
                    owner,
                    lambda: self.attempts.get(identity),
                    server=server,
                    method=method,
                    params=params,
                    session=session,
                    run=run,
                    call=call,
                )
            finally:
                if prepared is not None and waiting is not None and prepared.unsent is waiting:
                    prepared.unsent = None

        return await self._relayed(identity, server, method, params, send)

    async def _relayed(
        self,
        identity: str,
        server: str,
        method: str,
        params: Mapping[str, object],
        send: Callable[[str | None], Awaitable[McpAnswer]],
    ) -> dict[str, Any]:
        """The result of one relayed request, ``send`` making it under the model's call ID
        while the attempt relays it, a held call's failure taken only for a request the host
        confirmed for this very call."""
        prepared = self.attempts.get(identity)
        call: ToolCall | None = None
        if prepared is not None and method == "tools/call":
            intent = prepared.intent
            call = intent.call if intent is not None and prepared.tool is None else None
        if prepared is not None:
            prepared.relaying = call
        try:
            answer = await send(call.id if call is not None else None)
        finally:
            if prepared is not None:
                prepared.relaying = None
        if answer.failure is not None:
            # A hold is this call's only if the host confirmed its request for this very
            # call: the server, method, tool and parameters the host relayed, not the ones
            # the runtime named when it asked.
            held = (
                prepared.confirmed.get(answer.failure.request)
                if prepared is not None and answer.failure.request is not None
                else None
            )
            confirmed = held is not None and held == _relayed(held.project, server, method, params)
            if (
                self.hub is not None
                and prepared is not None
                and call is not None
                and confirmed
                and answer.failure.kind == "approval_required"
            ):
                # Held for the user's answer, its request unmade: nothing of the call is at
                # its connector until it is tried again (``Prepared.unsent``).
                prepared.unsent = asyncio.current_task()
            raise failure(answer.failure, confirmed)
        return cast(dict[str, Any], answer.result)

    async def run(
        self, model: ChatModel, toolbox: Toolbox, task: str | None, **options: Any
    ) -> Transcript:
        """Match Harness.loop_runner; options are its internal run_task keyword arguments.

        The runtime's terminal reply ends the attempt, however it ends: the request
        outlives a cancel of this task, which asks the runtime to end its loop. A cancel
        while the run's ``stop`` is set is its Stop, taken back as a local loop takes it
        (``user_cancelled``): what the runtime's loop waits on here is abandoned
        (``Prepared.abandon``), the runtime stops the loop, and its reply, the loop's state
        as it stopped, is the run's, as for any end. Another cancel asks the runtime to
        cancel the loop and propagates. A Stop the runtime cannot reply to (its connection
        closed, or silent past the cancel's patience) ends the run as the host keeps it,
        every message it committed (``Prepared.stopped``); one whose loop had not begun
        has no transcript. With no Stop, a connection that closes under the attempt
        interrupts it (``CancelledError``), as a runtime that answers it interrupted does,
        whatever cancel comes as it closes, once what the host holds of it drained: a
        delegated run's parent then records it ``interrupted``, for a Resume. A Stop that
        comes as it drains abandons what drains, and ends the run as the host keeps it."""
        if toolbox.context.project_id not in self.projects:
            raise TransportError("denied", "project is outside this control capability")
        hooks = tuple(cast(Sequence[TurnHook], options.get("hooks") or toolbox.turn_hooks()))
        if any(wraps_calls(hook) for hook in hooks):
            # The runtime's proxies of these hooks carry no wrap: it would be skipped.
            raise TransportError(
                "denied", "a hook that wraps model or tool calls cannot be confined"
            )
        if not isinstance(model, CallbackModel):
            raise TransportError("denied", "host model execution is forbidden in confined mode")
        log = cast(MessageLog | None, options.get("log"))
        if not isinstance(log, RunArchive):
            raise TransportError("denied", "confined attempts require durable archive logging")
        identity = self.model_capability()
        if self.control is None:
            self.control = log.archive.control
        given = RunGiven(
            attempt=identity,
            run_id=options["run_id"],
            task=task,
            history=tuple(WireMessage.of(message) for message in options.get("history", ())),
            max_turns=options["max_turns"],
            max_input_chars=min(options["max_input_chars"], 8 * 1024 * 1024),
            system=options["system"],
            research_template=options.get("research_template"),
            notes=tuple(options.get("notes", ())),
            role=options["role"],
            memory=options.get("memory"),
            toolbox=toolbox_given(toolbox),
            hooks=tuple(
                HookGiven(
                    name=hook.name,
                    veto=hook.veto,
                    planning=isinstance(hook, Plans),
                    turn_limit=type(hook).turn_limit is not TurnHook.turn_limit,
                    holds=type(hook).holds_answers is not TurnHook.holds_answers,
                    asks=tuple(name for name in HOOK_ASKS if overrides(hook, name)),
                )
                for hook in hooks
            ),
            logged=True,
            folding=options.get("folds") is not None,
            model=model.model,
            profile=model.requested_profile,
            cache_key=model.cache_identity,
            max_output=model.max_output,
        )
        owner = CURRENT.get()
        if owner is None:
            raise TransportError("denied", "confined attempt has no durable ownership")
        stop = cast(asyncio.Event | None, options.get("stop"))
        prepared = Prepared(
            given,
            owner,
            toolbox,
            hooks,
            log,
            options.get("folds"),
            options.get("on_tool"),
            relayed=self.hub is not None,
        )
        self.attempts[identity] = prepared
        ending = asyncio.ensure_future(
            self.channel.request(Capability.RUN, payload(given), timeout=None)
        )
        stopped = ended = False
        try:
            try:
                await asyncio.wait((ending,))
            except asyncio.CancelledError as error:
                if not user_cancelled(error, stop):
                    await owned(self._cancel(identity, explicit=False))
                    raise
                stopped = True
            result: RunReply | None
            why: str | None = None
            if stopped:
                # The run's Stop: what its loop waits on here is abandoned, and the runtime
                # stops the loop, whose reply ends the run; one that ended first stands.
                prepared.abandon()
                result, why = await stopping(self._stopped(identity, ending), stop)
            else:
                try:
                    result = typed(RunReply, ending.result())
                except TransportError:
                    if not self.channel.closed:
                        raise
                    # Its runtime's connection closed under it: the attempt is interrupted,
                    # as one its runtime answers interrupted is, whatever cancel comes next,
                    # once what the host holds of it drained; unless the run's Stop came by
                    # then, which ends it as the host keeps it, as when no reply comes.
                    if not await self._unwound(prepared, stop):
                        raise asyncio.CancelledError from None
                    stopped, result = True, None
                    why = "the runtime's connection closed under the attempt"
                else:
                    if result.interrupted:
                        raise asyncio.CancelledError
                    if result.state is None:
                        raise TransportError("conflict", "runtime returned no terminal receipt")
            if result is not None and result.attempt != identity:
                raise TransportError("conflict", "runtime returned another attempt's receipt")
            found: Transcript | None = None
            if result is not None and result.state is not None:
                try:
                    found = prepared.sync(result.state)
                    # Only what the runtime's loop alone knows; the host's values stand for
                    # the rest.
                    found.summaries.update(runtime_summaries(result.summaries))
                except TransportError as error:
                    if not stopped:
                        raise
                    # The Stop came as the host committed what the loop never heard of,
                    # as an append whose reply it cut off: the host's copy is the run's.
                    found, why = None, f"the runtime's state was refused ({error.kind}: {error})"
            if found is None:
                # The hooks' leases the runtime's loop did not leave close here first.
                await stopping(prepared.close(), stop)
                found = prepared.stopped(why or "the runtime's reply held no state")
                if found is None:
                    raise asyncio.CancelledError  # its loop had not begun: nothing to end
            run = found
            if toolbox.tool_mix is not None:
                # The calls ran here, through this toolbox: its counts are the run's.
                contribute(run.summaries, "tool_mix", toolbox.tool_mix.summary())
            if toolbox.image_offer is not None:
                contribute(run.summaries, "view_image", toolbox.image_offer)
            if toolbox.connectors is not None:
                # Its connector calls went through this toolbox, which counted them.
                contribute(run.summaries, "connectors", toolbox.connectors.summary())
            # And it loaded the run's tool groups.
            record_groups(toolbox, run)
            for hook in hooks:
                if (summary := hook.summary()) is not None:
                    contribute(run.summaries, hook.name, summary)
            ended = True
        finally:
            if not ending.done():
                ending.cancel()
            elif not ending.cancelled():
                ending.exception()  # a reply that failed after the run's end is not its end
            try:
                if stopped or ended:
                    # Its end, its Stop's or its own, is in hand: a cancel meanwhile is the
                    # Stop's, and is taken back.
                    await stopping(prepared.close(), stop)
                else:
                    # It fails or is interrupted: a cancel meanwhile, as a parent's cleanup
                    # that interrupts it, goes on.
                    await owned(prepared.close())
            finally:
                self.attempts.pop(identity, None)
        # Its archive's log, as a local loop's transcript keeps it, for what the run's end
        # adds to its conversation.
        run.context.log = log
        return run

    @staticmethod
    async def _unwound(prepared: Prepared, stop: asyncio.Event | None) -> bool:
        """An attempt whose runtime's connection closed under it: what the host holds of it
        drains (``Prepared.close``), an effect such as a command to its end, through any
        cancel; whether the run's Stop came by then. The Stop abandons what drains, as it
        abandons what a loop waits on here (``Prepared.abandon``), and is taken back, for
        the run to end as the host keeps it."""
        if stop is not None and stop.is_set():
            prepared.abandon()
        await stopping(prepared.close(), stop, stopped=prepared.abandon)
        return stop is not None and stop.is_set()

    async def _cancel(self, identity: str, *, explicit: bool) -> None:
        """Ask the runtime to end the attempt's loop: ``explicit`` for the run's Stop, which
        the loop ends ``cancelled``."""
        await self.channel.request(
            Capability.CANCEL,
            payload(CancelRequest(attempt=identity, explicit=explicit)),
            # The runtime's cancelled loop exits its hooks' leases, as a parent's waits for
            # its children to save their outcomes.
            timeout=None,
            patience=PATIENCE_SECONDS,
        )

    async def _stopped(
        self, identity: str, ending: asyncio.Future[JsonValue]
    ) -> tuple[RunReply | None, str | None]:
        """The runtime's terminal reply to a stopped attempt, once it ended the loop, or why
        none came: its cancel failed, or the reply did not follow in ``reply_seconds``."""
        try:
            await self._cancel(identity, explicit=True)
        except TransportError as error:
            return None, f"the runtime did not end the loop ({error.kind}: {error})"
        expiry = asyncio.ensure_future(self.channel.clock.sleep(self.reply_seconds))
        try:
            await asyncio.wait((ending, expiry), return_when=asyncio.FIRST_COMPLETED)
        finally:
            expiry.cancel()
        if not ending.done():
            return None, f"the runtime gave no terminal reply in {self.reply_seconds:g} s"
        try:
            return typed(RunReply, ending.result()), None
        except TransportError as error:
            return None, f"the runtime's terminal reply failed ({error.kind}: {error})"
        except ValueError:
            return None, "the runtime's terminal reply was malformed"
