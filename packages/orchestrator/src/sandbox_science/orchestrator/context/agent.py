# SPDX-License-Identifier: MIT
"""The shared owner of an agent's working conversation.

The root and delegated loops use the same state and archive-first operations. Run
policy (turns, accepted answers, deliveries and stop reasons) stays in the loop.
The backing archive retains full history independently of the folded model view.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, MutableSequence, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from typing import Final

from sandbox_science.orchestrator.hooks import Appended, MessageLog
from sandbox_science.orchestrator.images import IMAGE
from sandbox_science.orchestrator.model import (
    AssistantMessage,
    ChatModel,
    Message,
    ModelRefusedError,
    ModelTurn,
    ToolSpec,
)
from sandbox_science.orchestrator.projects import ModelUsage
from sandbox_science.orchestrator.prompts import PromptPins
from sandbox_science.orchestrator.worker_client import dump

from .folding import FoldPoint, Folds
from .history import capture
from .history.capture import prompt_pins
from .history.collections import Collection
from .history.limits import WorkingMemoryLimitError
from .history.log import RunArchive
from .history.memory import VIEW_BYTES, RunMemory

MAX_INPUT_CHARS: Final = 400_000
"""Default character budget including tool schemas, about 100,000 English tokens."""
_OVER_VIEW: Final = (
    "active model payload exceeds the working-state ceiling; original evidence remains stored"
)


class _Counted:
    """A stored history's characters as ``AgentContext.size`` counts them: each message's
    once, kept as running totals, and its rebuilt view's at the last rebuild."""

    def __init__(self, messages: Collection[Message]) -> None:
        self.messages = messages
        self.totals = [0]
        """The characters of the first ``i`` messages, at ``totals[i]``."""
        self.rebuilt: list[Message] | None = None
        self.rebuilt_chars = 0

    def since(self, start: int) -> int:
        """The characters of the messages from ``start`` on, counting those added since
        the last count, read together (``Collection.values``)."""
        totals = self.totals
        for message in self.messages.values(len(totals) - 1, len(self.messages)):
            totals.append(totals[-1] + len(dump(message)) + 2)
        start = min(max(start, 0), len(self.messages))
        return totals[len(self.messages)] - totals[start]


def _replayed(message: Message) -> tuple[Message, int]:
    """``message`` as a model call sends it, an answer as its adapter replays it, and the
    bytes the working-state ceiling counts for it, what an answer carries included."""
    if isinstance(message, AssistantMessage):
        message = message.replay()
    used = len(dump(message).encode()) + 2
    if isinstance(message, AssistantMessage):
        used += len(message.native or b"")
        used += len(dump(message.adapter_state or {}).encode())
        used += len((message.prefix or "").encode())
    return message, used


class _Replayed:
    """A stored history's view as model calls send it (``AgentContext.sent``). A stored
    message never changes, so each is read once, together with the others added since
    (``Collection.values``), and replayed once; those from the view's start on are kept
    with their bytes, as the view holds them. A fold's rebuilt view is replayed once per
    rebuild."""

    def __init__(self, messages: Collection[Message]) -> None:
        self.messages = messages
        self.first: tuple[Message, int] | None = None
        """The system message, replayed, and its bytes."""
        self.start = 1
        """The position of the first message ``kept`` holds."""
        self.kept: list[Message] = []
        self.sizes: list[int] = []
        self.kept_bytes = 0
        self.rebuilt: list[Message] | None = None
        self.rebuilt_view: list[Message] = []
        self.rebuilt_bytes = 0
        self.parts = capture.Parts()
        """The capture's parts of the view's messages (``capture.request``)."""

    def view(self, rebuilt: list[Message] | None, base: int) -> tuple[list[Message], int]:
        """What the next call sends, and its bytes: the system message, then ``rebuilt``
        and the messages from ``base`` on, or without a rebuilt view every other."""
        if self.first is None:
            self.first = _replayed(self.messages[0])
        start = max(base, 1) if rebuilt is not None else 1
        if not self.start <= start <= self.start + len(self.kept):
            self.start, self.kept, self.sizes, self.kept_bytes = start, [], [], 0
        elif start > self.start:  # a fold moved the view's start: what it left goes
            gone = start - self.start
            self.kept_bytes -= sum(self.sizes[:gone])
            del self.kept[:gone], self.sizes[:gone]
            self.start = start
        for message in self.messages.values(self.start + len(self.kept), len(self.messages)):
            replayed, used = _replayed(message)
            self.kept.append(replayed)
            self.sizes.append(used)
            self.kept_bytes += used
        first, used = self.first
        if rebuilt is None:
            return [first, *self.kept], used + self.kept_bytes
        if rebuilt is not self.rebuilt:
            found = [_replayed(message) for message in rebuilt]
            self.rebuilt, self.rebuilt_view = rebuilt, [message for message, _ in found]
            self.rebuilt_bytes = sum(size for _, size in found)
        return [first, *self.rebuilt_view, *self.kept], used + self.rebuilt_bytes + self.kept_bytes


@dataclass
class AgentContext:
    messages: MutableSequence[Message]
    prompt_provenance: PromptPins | None = None
    max_input_chars: int = MAX_INPUT_CHARS
    tools_chars: int = 0
    usage: MutableSequence[ModelUsage] = field(default_factory=list[ModelUsage])
    log: MessageLog | None = field(default=None, repr=False)
    folds: Folds | None = field(default=None, repr=False)
    rebuilt: list[Message] | None = field(default=None, repr=False)
    base: int = field(default=0, repr=False)
    since: int = 0
    memory: RunMemory | None = field(default=None, repr=False)
    _counted: _Counted | None = field(default=None, init=False, repr=False, compare=False)
    _replayed: _Replayed | None = field(default=None, init=False, repr=False, compare=False)

    @classmethod
    def start(
        cls,
        messages: Sequence[Message],
        *,
        prompt_provenance: PromptPins | None = None,
        max_input_chars: int = MAX_INPUT_CHARS,
        tools_chars: int = 0,
        log: MessageLog | None = None,
        memory: RunMemory | None = None,
        folds: Folds | None = None,
    ) -> AgentContext:
        """Initialize one attempt against its archive or confined scratch store.

        Store lifetime belongs to the caller. Archived stores retain references,
        not repeated copies of the full transcript, across folded working views.
        """
        if memory is None and isinstance(log, RunArchive):
            memory = RunMemory.archived(log)
        return cls(
            messages=memory.messages(messages) if memory is not None else list(messages),
            prompt_provenance=prompt_provenance,
            max_input_chars=min(max_input_chars, VIEW_BYTES)
            if memory is not None
            else max_input_chars,
            tools_chars=tools_chars,
            usage=memory.usage() if memory is not None else [],
            log=log,
            folds=folds,
            memory=memory,
        )

    def working(self) -> Iterator[Message]:
        if self.rebuilt is None:
            yield from self.messages
        else:
            yield self.messages[0]
            yield from self.rebuilt
            yield from self.messages[self.base :]

    @property
    def sent(self) -> list[Message]:
        """What the next model call sends: the system message, the view a fold rebuilt,
        if one did, and the messages added since.

        A stored history (``Collection``) only grows, and its messages never change, so
        its view is kept as it is sent (``_Replayed``) and each call reads and replays
        only the messages added since the last; a plain list is replayed afresh."""
        if isinstance(self.messages, Collection):
            replayed = self._replayed
            if replayed is None or replayed.messages is not self.messages:
                replayed = self._replayed = _Replayed(self.messages)
            view, used = replayed.view(self.rebuilt, self.base)
            if self.memory is not None and used > VIEW_BYTES:
                raise WorkingMemoryLimitError(_OVER_VIEW)
            return view
        kept: list[Message] = []
        used = 0
        for message in self.working():
            message, size = _replayed(message)
            used += size
            if self.memory is not None and used > VIEW_BYTES:
                raise WorkingMemoryLimitError(_OVER_VIEW)
            kept.append(message)
        return kept

    def rebuild(self, view: Sequence[Message]) -> None:
        """Send ``view`` after the system message from now on, in place of everything
        the conversation holds now (a fold, CM-24): a rebuild, after which the view's
        size is estimated afresh until a call reports (CM-28)."""
        self.rebuilt, self.base, self.since = list(view), len(self.messages), len(self.usage)

    @property
    def size(self) -> int:
        """What the next model call would send, in characters.

        A stored history (``Collection``) only grows, and its messages never change, so
        each message's characters are counted once, as it is first read, and the sum of
        those since the view's ``base`` is kept; a fold's rebuilt view is counted once
        per rebuild. A plain list is counted afresh each time."""
        if not isinstance(self.messages, Collection):
            return 2 + sum(len(dump(message)) + 2 for message in self.working()) + self.tools_chars
        counted = self._counted
        if counted is None or counted.messages is not self.messages:
            counted = self._counted = _Counted(self.messages)
        if self.rebuilt is None:
            return 2 + counted.since(0) + self.tools_chars
        if counted.rebuilt is not self.rebuilt:
            counted.rebuilt = self.rebuilt
            counted.rebuilt_chars = sum(len(dump(message)) + 2 for message in self.rebuilt)
        first = counted.since(0) - counted.since(1)
        return 2 + first + counted.rebuilt_chars + counted.since(self.base) + self.tools_chars

    def restore(self, view: Sequence[Message] | None, *, base: int, since: int) -> None:
        """Apply a trusted fold result atomically without changing archive scope."""
        self.rebuilt, self.base, self.since = (
            # The view already in place stays as it is, counted (``size``).
            (self.rebuilt if view is self.rebuilt else list(view) if view is not None else None),
            base,
            since,
        )

    async def before_call(self, *, call_index: int) -> bool:
        """Prepare the working view at a safe point; execution owns the call index."""
        return self.folds is None or await self.folds.before_call(FoldPoint(self, call_index))

    async def overflow(self, *, call_index: int) -> bool:
        """Recover a refused context without replaying tools or changing run policy."""
        return self.folds is not None and await self.folds.overflow(FoldPoint(self, call_index))

    async def complete(self, model: ChatModel, specs: Sequence[ToolSpec]) -> ModelTurn:
        """Send the current view with its prompt pins.

        Failed/refused dispatches are accounted by the gateway admission journal;
        they do not become answered responses in this conversation's usage list.
        """
        sent = self.sent
        # A stored history's messages never change, so each one's capture is made once.
        replayed = self._replayed if isinstance(self.messages, Collection) else None
        parts = replayed.parts if replayed is not None else None
        with prompt_pins(self.prompt_provenance), capture.reusing(parts):
            return await model.complete(sent, specs)

    def record_reply(
        self,
        reply: ModelTurn,
        *,
        input_size: int,
        prepared_ms: int | None = None,
        recorded_ms: int | None = None,
    ) -> None:
        """Retain usage and bounded replay diagnostics for an answered response, with the
        loop's own time around it (``ModelUsage.prepared_ms``, ``recorded_ms``)."""
        answered = len(reply.text or "") + sum(len(call.arguments) for call in reply.tool_calls)
        self.usage.append(
            ModelUsage(
                model=reply.model,
                input_tokens=reply.input_tokens,
                output_tokens=reply.output_tokens,
                cache_read_input_tokens=reply.cache_read_input_tokens,
                cache_creation_input_tokens=reply.cache_creation_input_tokens,
                characters=input_size + answered,
                cost=reply.cost,
                cost_source=reply.cost_source,
                gateway_version=reply.gateway_version,
                upstream=dict(reply.upstream) if reply.upstream else None,
                thinking_replay=(reply.thinking_replay or "")[:300] or None,
                retried=list(reply.retried[:16]),
                refusals=[reply.refused] if reply.refused is not None else [],
                started_at=reply.started_at,
                duration_ms=reply.duration_ms,
                prepared_ms=prepared_ms,
                recorded_ms=recorded_ms,
            )
        )

    def record_refusal(self, error: ModelRefusedError) -> None:
        """Retain a declined call's usage (CM-42a): the last declined call's model and
        tokens, the cost of every declined call, and each of them. It ends the run, so no
        answer follows it."""
        last = error.refusals[-1]
        self.usage.append(
            ModelUsage(
                intent_id=error.intent_id,
                model=last.model,
                input_tokens=last.input_tokens,
                output_tokens=last.output_tokens,
                cost=error.cost,
                cost_source=last.cost_source if error.cost is not None else None,
                refusals=list(error.refusals),
            )
        )

    async def append(
        self,
        message: Message,
        appended: Appended,
        *,
        consumed: Mapping[str, AbstractSet[str]] | None = None,
    ) -> None:
        """Add a message to the conversation, kept first by the run's log if it has one."""
        image = message.get(IMAGE)
        if self.log is not None:
            if appended.kind == "assistant":
                appended = replace(
                    appended,
                    usage=self.usage[-1],
                    usage_index=len(self.usage),
                    consumed=consumed,
                )
            message = await self.log.append(message, appended)
        if image is not None:
            message = {**message, IMAGE: image}
        if isinstance(self.messages, Collection) and isinstance(self.log, RunArchive):
            self.messages.append_encoded(
                {"archive_message": self.log.last_message, **({IMAGE: image} if image else {})}
            )
        else:
            self.messages.append(message)
