# SPDX-License-Identifier: MIT
"""Folding sees context and a diagnostic call index, independent of loop policy; the
lifecycle hook tells it when the run is closing, which it reads from the run's turns."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Protocol

from sandbox_science.orchestrator.hooks import TurnHook

if TYPE_CHECKING:
    from sandbox_science.orchestrator.hooks import RunView
    from sandbox_science.orchestrator.model import Message
    from sandbox_science.orchestrator.projects import ModelUsage
    from sandbox_science.orchestrator.prompts import PromptPins


class ContextView(Protocol):
    """Read-only conversation inputs shared by hooks and context consumers."""

    @property
    def messages(self) -> Sequence[Message]: ...

    @property
    def prompt_provenance(self) -> PromptPins | None: ...

    @property
    def usage(self) -> Sequence[ModelUsage]: ...

    @property
    def since(self) -> int: ...

    @property
    def size(self) -> int: ...


class FoldingView(ContextView, Protocol):
    """Live fold inputs and updates, preserving bounded payload and usage access."""

    @property
    def tools_chars(self) -> int: ...

    @property
    def sent(self) -> Sequence[Message]: ...

    @property
    def rebuilt(self) -> Sequence[Message] | None:
        """The view a fold rebuilt, which calls send after the system message, if any."""
        ...

    def rebuild(self, view: Sequence[Message]) -> None:
        """Replace the working view after its canonical fold has been kept."""
        ...

    def restore(self, view: Sequence[Message] | None, *, base: int, since: int) -> None:
        """Apply a trusted remote fold's view and exact measurement offsets."""
        ...


@dataclass(frozen=True)
class FoldPoint:
    """A safe point with live context and the execution loop's diagnostic call index."""

    context: FoldingView
    call_index: int


class Folds(Protocol):
    """Local or remote folding; execution owns the decision to attempt a model call."""

    async def before_call(self, point: FoldPoint) -> bool:
        """Fold if needed; false means the working view cannot fit another call."""
        ...

    async def overflow(self, point: FoldPoint) -> bool:
        """Whether folding after a refused model call made room for a retry."""
        ...


class FoldEngine(Folds, Protocol):
    """The authoritative engine's lifecycle; remote folding need not own cleanup."""

    closing: Callable[[], str | None] | None
    """Why the run is closing, or ``None`` while it works
    (``FoldLifecycle.closing_reason``): under the hard wall a closing run's folds wait
    (docs/specs/context-management.md, CM-24)."""

    async def finish_background(self) -> None:
        """Cancel unfinished enrichment, account it, and join any canonical save."""
        ...

    async def response_returned(self) -> None:
        """Reset overflow tracking after the loop commits an answered response."""
        ...

    def summary(self) -> object | None:
        """The engine's final accounting and reconstruction diagnostics."""
        ...


FINISHING: Final = frozenset({"plan_finish", "submit_result"})
"""The tools whose success finishes a run's work: the session plan, or a delegated run's
result."""
READING: Final = frozenset({"plan_read"})
"""The tools whose success after a finish is no work: reading the finished plan."""


class FoldLifecycle(TurnHook):
    """Keep folding at its existing hook position while context owns its lifecycle, and
    tell the engine when the run is closing (``closing_reason``, CM-24): from a finish of
    its work to its next call that does work, at the call after an answer of its, and in
    its report round at a limit. It reads the run's turns as they are committed, from
    what it is given (``model_returned``, ``tool_committed``): no store read, and in a
    confined run no round trip of its own."""

    name = "folds"

    def __init__(self, engine: FoldEngine) -> None:
        self.engine = engine
        self.finished = False
        """Whether the run finished its work (``FINISHING``) with no successful call since
        but those that read the plan (``READING``): a run that works on after its finish,
        to answer a review's findings or a message, or a child that submitted early, folds
        as any working run does."""
        self.answered = False
        """Whether the run's latest reply was an answer: no result of a call of it was
        committed since it returned, so the next call is its closing's, or carries it on."""
        self.run: RunView | None = None
        """The run, as the hook last saw it: the same transcript for the whole run."""
        engine.closing = self.closing_reason

    def closing_reason(self) -> str | None:
        """Why the run is closing: ``report`` in its report round at a limit (RS-6f),
        ``finished`` once it finished its work, ``answered`` at the call after an answer;
        ``None`` while it works."""
        if self.run is not None and self.run.halted is not None:
            return "report"
        if self.finished:
            return "finished"
        return "answered" if self.answered else None

    def lease(self) -> AbstractAsyncContextManager[None]:
        return self._held()

    @asynccontextmanager
    async def _held(self) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            await self.engine.finish_background()

    async def model_returned(self, run: RunView) -> None:
        self.run = run
        self.answered = True  # until a result of one of its calls is committed
        await self.engine.response_returned()

    def tool_committed(self, run: RunView, record: Mapping[str, Any]) -> None:
        self.run = run
        self.answered = False
        if record.get("error") is not None:
            return  # a call that failed, was refused or did not run does no work
        tool = record.get("tool")
        if tool in FINISHING:
            self.finished = True
        elif tool not in READING:
            self.finished = False

    def summary(self) -> object | None:
        return self.engine.summary()
