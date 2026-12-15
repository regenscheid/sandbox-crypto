# SPDX-License-Identifier: MIT
"""A run's part in its session's chat: the user's messages and the run's events.

docs/specs/run-service.md says what these do. ``RunChat`` is one run's view of its
session's records (``runstate.py``), which its two hooks and its job waits share:

- ``UserMessages`` offers each queued message before the next model call, as the
  user's own message (RS-7), or, when the platform wrote it (``PLATFORM_AUTHORS``), as
  the platform's notice (CM-49); at a closing answer, a message that waits makes the run
  continue (RS-8). After the run's record is saved, the messages a model call saw are
  marked delivered (RS-9). A message, or a work request addressed to the session's
  main agent, also ends a job wait (``RunChat.arrived``).
- No hook here keeps a budget: a configured project cost limit is checked by the
  model-call journal alone (``continuity/models.py``, D102), and the gateway's budget
  stops a run as before (RS-6d).
- ``SessionHeld`` refuses a delegated run's calls that may change something once its
  root run no longer holds the session; ``UserMessages`` does the same for the root.
- ``EventLog`` writes what the run does as events, as it happens (RS-13, RS-14), from
  the conversation and the run's records. It comes last among the hooks, so that the
  notices of a safe point are in the conversation when it writes them. Its last
  events, and ``stopped``, are written when the record is saved.

``session_lease`` holds the session's run lease (RS-5) around a run and the saving of
its record.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Final, cast

from pydantic import JsonValue

from sandbox_science.contracts import SYSTEM_CLOCK, Clock, ExecutionContext, wait_or_sleep

from .aio import owned, threaded
from .context.history.archive import body
from .continuity.outage import UNAVAILABLE, unavailable_of
from .control import ControlError
from .control.errors import CONFLICT, LAPSED, store_trouble
from .hooks import SALVAGED, Closing, Effect, Notice, Point, Refusal, RunView, TurnHook
from .notices import PLANS, PLATFORM_INPUT, REDELIVERED, REVIEW_COUNTS, Framing
from .plan_tools import Plans
from .projects import ModelUsage, RunRecord
from .purpose import purpose_of, without
from .run_timing import TIMING_KEYS
from .runstate import (
    MAX_EVENT_BYTES,
    PAGE,
    SENT_AGAIN,
    ChatMessage,
    EventKind,
    RunState,
)
from .tool_status import scalar as _scalar
from .tool_status import tool_gloss
from .tool_status import tool_outcome as tool_outcome
from .tools import bound

_log = logging.getLogger(__name__)

SOURCE: Final = "messages"
"""The user's messages, as ``RunRecord.delivered`` names them."""
POLL_SECONDS: Final = 1.0
"""How often a job wait looks for a user message."""
ANSWER_TOKENS: Final = 4096
"""The answer a call is allowed for when its cost is estimated before it is made."""
TEXT_CHARS: Final = 16_000
"""The longest text an event keeps whole: longer text keeps its head and tail."""
_LOSE: ContextVar[Callable[[], None] | None] = ContextVar("lose_lease", default=None)
"""Stops the run that holds the session lease it is in as its lease loop would on a
lost lease (RS-5): a check that finds the session taken first stops it the same way."""


class RunChat:
    """One run's messages and events. A failed event write is logged and the run goes
    on: events are for display, and the record is what counts (RS-13)."""

    def __init__(
        self,
        state: RunState,
        context: ExecutionContext,
        *,
        run: str,
        run_id: str,
        task: str | None,
        message_ids: Sequence[str] = (),
        restates: Sequence[str] = (),
        prefix: int = 2,
        parent: str | None = None,
        delegation: str | None = None,
        holder: str | None = None,
        poll: float = POLL_SECONDS,
        clock: Clock = SYSTEM_CLOCK,
    ) -> None:
        """``run`` is the name the run's record will be kept under; ``task`` the task
        the run starts with, or ``None`` when its task is the queued ``message_ids``
        (RS-6). ``restates`` are the messages a continuation's ``task`` restates, those its
        work began with, which its event names so that the conversation shows each message
        once. ``prefix`` counts the messages the conversation starts with: the system
        message, the earlier conversation and the task. ``holder`` is the run that holds
        the session's lease for it: a delegated run's root (PD-32), or the run itself."""
        self.state, self.context, self.run, self.run_id = state, context, run, run_id
        self.holder = holder or run
        self.task, self.message_ids, self.prefix = task, tuple(message_ids), prefix
        self.restates = tuple(restates)
        self.requests: Callable[[], bool] | None = None
        """Whether a work request waits that the run may be offered: the run's document
        tool says, once it has one."""
        self.context_stop: Callable[[], str | None] | None = None
        """The folder's exact stop reason, independent of compact record previews."""
        self.unavailable: Mapping[str, str] = {}
        """The MCP servers whose listing failed at the run's start, with why: the
        ``started`` event says so (lab 41, B4)."""
        self.connectors: Mapping[str, object] | None = None
        """Why the run was offered no connectors although the deployment has them
        (``harness.WITHHELD``): the ``started`` event says so."""
        self.parent, self.delegation = parent, delegation
        self.poll, self.clock = poll, clock
        self.offered: set[str] = set()
        self.texts: dict[str, str] = {}
        self.shown: Mapping[str, str] = {}
        """The user's messages whose text the run's view holds already, by ID: each
        one's archive ID (docs/specs/context-management.md, CM-29a)."""
        self.said = ""
        """The text of the run's latest assistant step: a waiting call's own words."""

    async def pending(self) -> list[ChatMessage]:
        """Queued messages this run has not offered yet, oldest first, every page."""
        context = self.context
        fresh: list[ChatMessage] = []
        after = 0
        while True:
            page = await threaded(
                self.state.messages,
                context.project_id,
                context.session_id,
                after=after,
                state="queued",
            )
            fresh.extend(message for message in page if message.message_id not in self.offered)
            if len(page) < PAGE:
                break
            after = page[-1].number
        self.texts.update((message.message_id, message.text) for message in fresh)
        return fresh

    async def offer(self, found: Sequence[ChatMessage]) -> None:
        """Mark messages offered to this run, which must still hold the session."""
        context = self.context
        ids = [message.message_id for message in found]
        await threaded(self.state.offer, context.project_id, context.session_id, ids, self.run)
        self.offered.update(ids)

    async def arrived(self) -> None:
        """Return once a message, or a work request it may be offered, waits for this
        run."""
        requests = self.requests
        while not await self.pending() and not (requests is not None and await threaded(requests)):
            await self.clock.sleep(self.poll)

    async def write(self, kind: EventKind, data: dict[str, Any]) -> None:
        context = self.context
        if kind == "assistant":
            self.said = str(data.get("text") or "")
        try:
            await threaded(
                self.state.append,
                context.project_id,
                context.session_id,
                self.run,
                kind,
                _bounded(data),
                holding=True,
                holder=self.holder,
            )
        except Exception:
            _log.exception("the %s event of run %s could not be written", kind, self.run)

    async def approval(self, wait: dict[str, object] | None) -> None:
        """A connector call began waiting for the user's answer to its permission request
        (its number, server and tool), or the wait ended (``None``)."""
        if wait is None:
            await self.write("waiting", {"permission_request": None})
        else:
            await self.write(
                "waiting",
                {
                    "permission_request": wait["permission_request"],
                    "server": wait["server"],
                    "tool": wait["tool"],
                },
            )

    async def worker_away(self, since: datetime | None, until: datetime | None) -> None:
        """The worker stopped answering at ``since``, and the run waits for it until
        ``until``; or it answers again (``None``)."""
        if since is None:
            await self.write("waiting", {"worker": None})
        else:
            await self.write(
                "waiting",
                {
                    "worker": "unreachable",
                    "since": since.isoformat(),
                    "until": until.isoformat() if until is not None else None,
                },
            )

    async def waiting(self, wait: dict[str, object] | None) -> None:
        """A job wait began, or ended (``None``)."""
        if wait is None:
            await self.write("waiting", {"job_ids": None, "mode": None})
        else:
            await self.write("waiting", {"job_ids": wait["job_ids"], "mode": wait["mode"]})


def outage_of(record: RunRecord) -> dict[str, JsonValue]:
    """What a ``stopped`` event says of a run that failed because the model service could
    not be reached (D100, 2026-12-15): ``reason`` ``model_unavailable`` and, as ``detail``,
    what failed, in the client's or the gateway's words."""
    said = unavailable_of(record.summaries)
    if record.stopped != "error" or said is None:
        return {}
    return {"reason": UNAVAILABLE, "detail": said}


def salvage_of(record: RunRecord) -> dict[str, JsonValue]:
    """What a ``stopped`` event says of a record kept without what did not validate."""
    found = record.summaries.get(SALVAGED)
    return {SALVAGED: found} if isinstance(found, dict) else {}


async def _held(chat: RunChat) -> bool:
    """Whether the run's session is still held for it."""
    context = chat.context
    held = await threaded(chat.state.lease, context.project_id, context.session_id)
    return held is not None and held.run == chat.holder


class SessionHeld(TurnHook):
    """A delegated run's calls that may change something, while its root holds the
    session. The root that lost it stops, and cancels its children (PD-39)."""

    name = "session"

    def __init__(self, chat: RunChat) -> None:
        self.chat = chat

    async def gate(self, effect: Effect) -> Refusal | None:
        if effect in ("read", "cancel") or await _held(self.chat):
            return None
        return Refusal(CONFLICT, f"run {self.chat.holder} no longer holds its session")


class UserMessages(TurnHook):
    """The user's queued messages, offered before each model call (RS-7, RS-8, RS-9),
    with the platform's chat input among them as its notice."""

    name = SOURCE

    def __init__(
        self,
        chat: RunChat,
        discover: Callable[[Sequence[str], Sequence[str]], Awaitable[Notice | None]] | None = None,
    ) -> None:
        """``discover`` gives the skills notice for the messages taken, by their texts and
        IDs, which goes just before them (docs/specs/skills.md, SK-35)."""
        self.chat, self.discover = chat, discover
        self.lost = False
        """Whether a call found the session held by another run."""

    async def _take(self) -> tuple[Notice, ...]:
        found = await self.chat.pending()
        if found:
            await self.chat.offer(found)
        shown = self.chat.shown
        messages = tuple(_notice(message, shown) for message in found)
        fresh = [m for m in found if m.message_id not in shown and not m.platform]
        if fresh and self.discover is not None:
            skills = await self.discover(
                [message.text for message in fresh], [message.message_id for message in fresh]
            )
            if skills is not None:
                return (skills, *messages)
        return messages

    async def notices(self, point: Point, run: RunView) -> Sequence[Notice]:
        if self.lost and point == "turn":
            raise ControlError(CONFLICT, f"run {self.chat.run} no longer holds its session")
        # Before each model call, after every other source's notices: the user's word last.
        return await self._take() if point == "turn" else ()

    async def closing(self, run: RunView, answer: str | None) -> Closing:
        if run.turns_left <= 0:
            return Closing()  # the messages wait for the next run
        found = await self._take()
        return Closing("continue", found) if found else Closing()

    def summary(self) -> object | None:
        """The messages the run was started for, which its record's task joins."""
        return {"initial": list(self.chat.message_ids)} if self.chat.message_ids else None

    async def gate(self, effect: Effect) -> Refusal | None:
        """Before a call that may change something, the run must still hold its session.
        One that lost it, as after a suspend, is refused the call, and stops before its
        next model call."""
        if effect in ("read", "cancel") or await _held(self.chat):
            return None
        self.lost = True
        if (lose := _LOSE.get()) is not None:
            lose()  # the run stops as a lost lease stops it, after this refusal
        return Refusal(CONFLICT, f"run {self.chat.run} no longer holds its session")

    async def acknowledge(self, record: RunRecord) -> None:
        ids = record.delivered.get(SOURCE)
        if ids:
            context = self.chat.context
            await threaded(
                self.chat.state.deliver,
                context.project_id,
                context.session_id,
                list(ids),
                self.chat.run,
                holding=True,
            )
        if (
            self.chat.parent is None
            and record.stopped == "context_limit"
            and self.chat.context_stop is not None
            and self.chat.context_stop() == "research_state"
        ):
            # Common saved-run hook: resumed roots need the same consolidation
            # hold as ordinary service runs, which have separate finalization.
            context = self.chat.context
            after = 0
            while queued := await threaded(
                self.chat.state.messages,
                context.project_id,
                context.session_id,
                state="queued",
                after=after,
            ):
                await threaded(
                    self.chat.state.hold,
                    context.project_id,
                    context.session_id,
                    [message.message_id for message in queued],
                    "research_state",
                )
                after = queued[-1].number


def _notice(message: ChatMessage, shown: Mapping[str, str]) -> Notice:
    """A queued message as a run receives it: the user's own words, or the platform's
    notice when the platform wrote it, never the user's (CM-49). A message of the user's
    the view already holds, as one an interrupted run received, is named, not repeated
    (CM-29a, RS-12); its delivery is acknowledged all the same. One the user sent again
    (``SENT_AGAIN``) is their message once more, in their own words, not one to finish."""
    ids = (message.message_id,)
    if message.platform:
        payload = {"message_id": message.message_id, "author": message.author}
        return Notice(SOURCE, ids, PLATFORM_INPUT.text, {**payload, "text": message.text})
    if message.message_id in shown and message.reason != SENT_AGAIN:
        return Notice(SOURCE, ids, REDELIVERED.text, shown[message.message_id])
    return Notice(SOURCE, ids, message.text, None, user=True)


HELD: Final = "The agent's answer is being reviewed; it is shown when the review ends."
"""The run's event for a closing answer kept from the user while its final review runs."""
WENT_ON: Final = (
    "The agent answered while the session plan has steps it can still work, so the run "
    "goes on with them."
)
"""The run's event for a plans notice that carried the run past an answer
(``plan_tools.Plans.goes_on``): the answer was a message, not the run's end."""
HOLD_ENDED: Final = (
    "The review did not finish within the hold's limit; this is the agent's answer as it "
    "was before the review."
)
"""The run's event before an answer ``hold``'s limit released while the agent answered
its review's findings (CR-48)."""
UNNAMED_NOTICES: Final[tuple[Framing, ...]] = (PLANS, REVIEW_COUNTS)
"""The notices that name no IDs, the plan and the review counts, which the run's events
record each time the run is given one, by their framing (``source`` its ID), so that
they can be counted."""


class EventLog(TurnHook):
    """The run's events, written as it goes (RS-13, RS-14). The last hook."""

    name = "events"

    def __init__(self, chat: RunChat) -> None:
        self.chat = chat
        self.started = False
        self.seen = 0
        """Messages of the conversation already written as events."""
        self.written: dict[str, set[str]] = {}
        """Each source's notice IDs written as events."""
        self.replies = self.calls = 0
        self.purposes: dict[str, str] = {}
        """Each call's purpose, by its ID, for the result's event to carry."""
        self.withholding: int | None = None
        """The message whose answer is kept from the user, which a notice says is being
        reviewed, until its closing ends (consistency review, CR-48)."""
        self.kept: Mapping[str, Any] | None = None
        """That answer, when its closing held it for a response round: written only if it
        becomes the run's answer (the round ended without one, or ``hold``'s limit passed),
        never once the round's own answer stands. The run's record keeps it either way."""

    async def notices(self, point: Point, run: RunView) -> Sequence[Notice]:
        await self._catch_up(
            run.context.messages, run.context.usage, run.tool_records, run.offered, run
        )
        if point == "turn":
            await self.chat.write("model", {"turn": run.turns + 1})
        return ()

    async def model_returned(self, run: RunView) -> None:
        await self._catch_up(
            run.context.messages, run.context.usage, run.tool_records, run.offered, run
        )

    async def observe_tool(self, run: RunView, record: dict[str, Any]) -> None:
        await self._catch_up(
            run.context.messages, run.context.usage, run.tool_records, run.offered, run
        )

    async def accept(self, run: RunView) -> None:
        await self._catch_up(
            run.context.messages, run.context.usage, run.tool_records, run.offered, run
        )

    async def acknowledge(self, record: RunRecord) -> None:
        # A record whose calls only its stored history keeps has none inline: an empty
        # list, as its messages are, or None as no writer makes it now.
        usage = record.usage or ()
        await self._catch_up(record.messages, usage, record.tools, {}, None)
        kept, self.kept = self.kept, None
        if kept is not None and record.answer is not None and kept.get("content") == record.answer:
            await self._reply(kept, usage)
        await self.chat.write(
            "stopped",
            {
                "stopped": record.stopped,
                **_context_stop(record),
                **outage_of(record),
                "failure": record.failure,
                "final_text": record.final_text,
                "record": self.chat.run,
                **salvage_of(record),
            },
        )

    async def _catch_up(
        self,
        messages: Sequence[Mapping[str, Any]],
        usage: Sequence[ModelUsage],
        tools: Sequence[Mapping[str, Any]],
        offered: Mapping[str, AbstractSet[str]],
        run: RunView | None,
    ) -> None:
        chat = self.chat
        if not self.started:
            self.started = True
            pins = run.context.prompt_provenance if run is not None else None
            await chat.write(
                "started",
                {
                    "project": chat.context.project_id,
                    "session": chat.context.session_id,
                    "run_id": chat.run_id,
                    "role": "main" if chat.parent is None else "delegated",
                    "parent": chat.parent,
                    "delegation": chat.delegation,
                    "message_ids": list(chat.message_ids),
                    "prompt_provenance": (
                        pins.model_dump(mode="json") if pins is not None else None
                    ),
                    **(
                        {"connectors_unavailable": dict(chat.unavailable)}
                        if chat.unavailable
                        else {}
                    ),
                    **(
                        {"connectors": dict(chat.connectors)} if chat.connectors is not None else {}
                    ),
                },
            )
            if chat.task is not None:
                named = {"message_ids": list(chat.restates)} if chat.restates else {}
                await chat.write("user", {"message_id": None, "text": chat.task, **named})
            # What the run starts with; later user messages are notices.
            self.seen = min(len(messages), chat.prefix)
        for source, ids in offered.items():
            new = sorted(set(ids) - self.written.get(source, set()))
            if not new:
                continue
            self.written.setdefault(source, set()).update(new)
            if source == SOURCE:
                for message_id in new:
                    text = chat.texts.get(message_id, "")
                    await chat.write("user", {"message_id": message_id, "text": text})
            elif source == Plans.name:
                # The plan carried the run past an answer, which the user has seen already.
                await chat.write("notice", {"source": source, "ids": new, "text": WENT_ON})
            else:
                await chat.write("notice", {"source": source, "ids": new})
        if self.kept is not None and run is not None and not run.holding:
            kept, self.kept = self.kept, None
            if run.answer is not None and kept.get("content") == run.answer:
                # Released by the hold's limit, before the round's own answer.
                await chat.write("notice", {"source": "reviews", "ids": [], "text": HOLD_ENDED})
                await self._reply(kept, usage)
        for index in range(self.seen, len(messages)):
            message = messages[index]
            if run is not None and run.holding and index == self.withholding:
                # Held for its review's response round: the round's answer replaces it.
                self.kept = message
                continue
            if (
                run is not None
                and run.withheld
                and message.get("role") == "assistant"
                and not message.get("tool_calls")
                and index == len(messages) - 1
            ):
                # The closing answer waits for its review; the user is told so, once.
                if self.withholding != index:
                    self.withholding = index
                    await chat.write("notice", {"source": "reviews", "ids": [], "text": HELD})
                self.seen = index
                return
            if message.get("role") == "assistant":
                await self._reply(message, usage)
            elif message.get("role") == "user":
                content = message.get("content")
                said = body(content) if isinstance(content, str) else ""
                found = next(
                    (framing for framing in UNNAMED_NOTICES if said.startswith(framing.text)),
                    None,
                )
                if found is not None:
                    await chat.write(
                        "notice", {"source": found.id, "ids": [], "framing": found.version}
                    )
            elif message.get("role") == "tool":
                record: Mapping[str, Any] = tools[self.calls] if self.calls < len(tools) else {}
                self.calls += 1
                result = str(message.get("content") or "")
                call_id = message.get("tool_call_id")
                purpose = self.purposes.get(call_id) if isinstance(call_id, str) else None
                await chat.write(
                    "tool",
                    {
                        "turn": self.replies,
                        "call_id": call_id,
                        "name": record.get("tool"),
                        "result": result,
                        "outcome": tool_outcome(record),
                        # The result at a glance, from the record by code (B10, item 1),
                        # and the call's purpose, the agent's words, so that a row shows
                        # both without pairing the result with its call.
                        "gloss": tool_gloss(record, result),
                        **({"purpose": purpose} if purpose is not None else {}),
                        # When the call started and how long it took (run_timing).
                        **{key: record[key] for key in TIMING_KEYS if key in record},
                    },
                )
        self.seen = len(messages)

    async def _reply(self, message: Mapping[str, Any], usage: Sequence[ModelUsage]) -> None:
        used = usage[self.replies] if self.replies < len(usage) else None
        self.replies += 1
        calls = cast(list[dict[str, Any]], message.get("tool_calls") or [])
        shown = [shown_call(call) for call in calls]
        for call in shown:
            if isinstance(call.get("id"), str) and isinstance(call.get("purpose"), str):
                self.purposes[call["id"]] = call["purpose"]
        await self.chat.write(
            "assistant",
            {
                "turn": self.replies,
                "text": message.get("content"),
                # Each call's arguments as the harness ran them, and its purpose apart
                # from them, the agent's words (Purpose 3): what a card shows of a call.
                "tool_calls": shown,
                "usage": used.model_dump(mode="json") if used is not None else None,
            },
        )


def shown_call(call: Mapping[str, Any]) -> dict[str, Any]:
    """A tool call as the run's events show it: its arguments without its purpose, and
    the purpose, when it named a valid one, apart from them."""
    function = cast(Mapping[str, Any], call.get("function") or {})
    arguments = function.get("arguments")
    shown: dict[str, Any] = {
        "id": call.get("id"),
        "name": function.get("name"),
        "arguments": without(arguments) if isinstance(arguments, str) else arguments,
    }
    if isinstance(arguments, str) and (purpose := purpose_of(arguments)) is not None:
        shown["purpose"] = purpose
    return shown


def _context_stop(record: RunRecord) -> dict[str, Any]:
    """Why a run that folds stopped for its context, as its folds say (CM-43 to CM-45);
    or what tripped the runaway guard (RS-6f); or that the root's turn limit is a check-in
    waiting for the user (D102); or the category of a declined call and what declined it
    (CM-42a)."""
    refusal = record.summaries.get("refusal")
    if record.stopped == "model_refused" and isinstance(refusal, dict):
        found = cast(dict[str, Any], refusal)
        return {"reason": found.get("category"), "detail": found.get("said")}
    resources = record.summaries.get("resources")
    if record.stopped == "turn_limit" and isinstance(resources, dict):
        # A root that paused at its turn limit asks the user, with no report round (D102).
        found = cast(dict[str, Any], resources)
        return {"reason": "check_in", "detail": f"{found.get('total', 0):,} model calls"}
    runaway = record.summaries.get("runaway")
    if record.stopped == "runaway" and isinstance(runaway, dict):
        found = cast(dict[str, Any], runaway)
        return {"reason": found.get("rule"), "detail": found.get("detail")}
    folds = record.summaries.get("folds")
    if record.stopped != "context_limit" or not isinstance(folds, dict):
        return {}
    found = cast(dict[str, Any], folds)
    return {"reason": found.get("stopped"), "detail": found.get("detail")}


def _bounded(data: dict[str, Any]) -> dict[str, JsonValue]:
    """``data`` with every text short enough for an event, keeping head and tail. Tool
    calls too many to fit are left out, with their count, so the rest survives."""
    limit = TEXT_CHARS
    while True:
        found = cast(dict[str, JsonValue], _bound(data, limit))
        if len(_encoded(found)) <= MAX_EVENT_BYTES - 1024:
            return found
        if limit > 64:
            limit //= 2
        elif isinstance(calls := data.get("tool_calls"), list):
            data = {**data, "tool_calls": [{"omitted": len(cast(list[object], calls))}]}
        else:
            return found


def _bound(value: object, limit: int) -> object:
    if isinstance(value, str):
        return bound(value, limit)
    if isinstance(value, dict):
        return {str(k): _bound(v, limit) for k, v in cast(dict[object, object], value).items()}
    if isinstance(value, list | tuple):
        return [_bound(item, limit) for item in cast(Sequence[object], value)]
    return _scalar(value)


def _encoded(data: dict[str, JsonValue]) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode()


@asynccontextmanager
async def session_lease(
    state: RunState, context: ExecutionContext, run: str, *, clock: Clock = SYSTEM_CLOCK
) -> AsyncGenerator[None]:
    """Hold the session's run lease (RS-5) for ``run``, renewing it four times a lease;
    ``busy`` while another run holds it.

    A lease is lost when another holder took the session, or when no renewal succeeded
    for half the lease's time, by the monotonic clock or by wall time (a suspend stops
    the one, not the lease's expiry). The run then stops: the task that holds the lease
    is cancelled, and leaving raises ``conflict``, or ``lapsed`` when the store refused
    the renewals since the last that went through (``store_trouble``): a transient loss,
    which the run service marks for automatic recovery to retry (D100).
    """
    holder = secrets.token_hex(16)
    project, session = context.project_id, context.session_id
    await threaded(state.acquire, project, session, run, holder)
    owner = asyncio.current_task()
    stopping, lost = asyncio.Event(), asyncio.Event()
    lapsed: list[BaseException] = []
    """The store's refusal of the last renewal, when the lease ended for want of one."""

    def overdue(renewed: float, wall: datetime) -> bool:
        # Wall time too: a suspend stops the monotonic clock, not the lease's expiry.
        half = state.lease_seconds / 2
        return clock.monotonic() - renewed > half or (clock.now() - wall).total_seconds() > half

    async def renewals() -> None:
        renewed, wall = clock.monotonic(), clock.now()
        refused: BaseException | None = None  # the last renewal's failure, since one went through
        while not await wait_or_sleep(clock, stopping, state.lease_seconds / 4):
            if not overdue(renewed, wall):
                try:
                    await threaded(state.renew, project, session, holder)
                    renewed, wall, refused = clock.monotonic(), clock.now(), None
                    continue
                except ControlError as error:
                    _log.warning("the lease of run %s was not renewed: %s", run, error.message)
                    if error.kind == CONFLICT:  # another holder took the session
                        lose()
                        return
                    refused = error
                except Exception as error:
                    refused = error
                    _log.exception("the lease of run %s was not renewed", run)
            if overdue(renewed, wall):
                # The store's refusals since the last renewal lapsed it; anything else, or
                # no renewal tried (a suspend), lost it.
                lose(refused if refused is not None and store_trouble(refused) else None)
                return

    def lose(refusal: BaseException | None = None) -> None:
        """Stop the run: its session was taken, or, with the store's ``refusal`` of its
        renewals, its lease lapsed."""
        if not lost.is_set():
            if refusal is None:
                _log.error("run %s lost the lease of session %s; it stops", run, session)
            else:
                lapsed.append(refusal)
                _log.error(
                    "the control store refused the lease renewals of run %s of session %s: "
                    "it stops, for automatic recovery to retry",
                    run, session,
                )  # fmt: skip
            lost.set()
            if owner is not None:
                owner.cancel()

    token = _LOSE.set(lose)
    renewing = asyncio.create_task(renewals())
    try:
        yield
    except asyncio.CancelledError:
        if not lost.is_set() or owner is None:
            raise
        owner.uncancel()
        if lapsed:
            raise ControlError(
                LAPSED,
                f"run {run} stopped: the control store refused the renewals of its lease of "
                f"session {session!r} ({lapsed[0]})",
            ) from None
        raise ControlError(
            CONFLICT, f"run {run} lost the lease of session {session!r} and stopped"
        ) from None
    finally:
        _LOSE.reset(token)
        stopping.set()
        try:
            # Owned: a holder cancelled as it leaves, as a stopping service cancels a run
            # that is just ending, still waits for the renewal and releases the lease.
            with contextlib.suppress(Exception):
                await owned(renewing)
        finally:
            await threaded(state.release, project, session, holder)
