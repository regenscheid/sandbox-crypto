# SPDX-License-Identifier: MIT
"""Folding a main run's view (docs/specs/context-management.md, CM-17 to CM-20, CM-23,
CM-24, CM-24a, CM-27, CM-43 to CM-46).

At each safe point, before a model call, ``Folder`` measures the view in tokens (CM-28).
Past the trigger it starts a fold of the oldest span of the raw tail: about a chunk of
the oldest raw messages, never leaving fewer than the floor, ending at a boundary that
splits no call from its results: one where a user message arrived or a plan step
changed, when one lies within a quarter of a chunk of that size, and the nearest
otherwise (CM-23). Code builds its record: the skeleton, the marker lines and the search
keys (CM-18), checked to be at most a tenth of a chunk without its markers and to free
tokens (CM-20); a record that fails changes nothing. The enrichment call then writes its
narrative while the agent goes on (CM-19, ``enrich``), and the fold is archived when it
is ready and applied at the first safe point after: the view is rebuilt from the
archive, the state block, the fold region, and the raw tail after the record's span, its
old large tool results now stubs (CM-24). The rebuilt view replaces the conversation
the run sends, and the next call's size is a fresh estimate (CM-28).

Past the hard wall, a running fold is waited for, at most ``WAIT``, and applied, or its
span folds skeleton-only if it is not ready by then; then the run folds again,
skeleton-only, until the view is under the wall or the raw tail is at its floor. Under
the wall, a run that is closing (``closing``: its work finished, an answer of its taking
its closing, its report round) neither starts nor applies a fold or a merge, so that its
last calls read the prompt cache its earlier calls wrote; each such wait is a ``fold``
event ``held``. A fold ready when its run ends is archived already, and the next run's
start applies it; one still running is cancelled with the run, which records that its
call was (CM-24a).
Without an enrichment model, as a scripted run's or with the skeleton-only setting (the
control arm of question 4), every fold is skeleton-only and applied at once.

When the session's last main run was on another model whose ceiling was larger, the
run refits the view to its own geometry before its first call (CM-31): it folds, then
merges, until the view is under the trigger, each fold's and merge's narrative written
by the earlier model, which waits for it, at most ``WAIT`` in all, then skeleton-only
and by code, as when that model is not available; each step is a ``fold`` event. A view
still over the wall then stops the run: the switch is refused, ``research_state`` when
the session's decisions are what does not fit, ``irreducible`` otherwise; the record
keeps the refusal, so the next run refits from the earlier model again. A model changed
behind the same alias is not seen as a switch: the view catches up by the ordinary
folds at the next safe points.

Records merge into overviews (CM-21, ``overview``): the first-level records, once three
or more total 0.4 of a chunk, and the region's two oldest while it would pass its
budget. Below the wall the run's model updates the overview's narrative while the agent
goes on, as it writes a fold's; at the wall, after a context error, and without a model,
code merges at once (CM-21c). A merge whose stored markers are not its parts' is
rejected. Which markers render retired is decided at each rebuild (``markers``).

A gateway context error folds once, skeleton-only, and tries the call once more; a
second in a row stops the run (CM-43). After three folds that each freed less than a
tenth of the view, the run folds no more, and stops if the view then passes the wall
(CM-44). A view still over the wall with nothing left to fold stops the run (CM-45). The
run's record keeps the geometry, each fold with its enrichment calls' usage, and each
rebuild's parts, and each fold is a run event of kind ``fold`` (CM-46). A run whose
system message and tools pass a fifth of the ceiling, or whose scale λ would fall below
0.4, does not start (CM-27).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, MutableSequence, Sequence
from dataclasses import dataclass, field, replace
from itertools import accumulate, chain
from typing import TYPE_CHECKING, Any, Final, cast

from sandbox_science.contracts import SYSTEM_CLOCK, Clock, ExecutionContext, KernelInfo
from sandbox_science.orchestrator.aio import threaded
from sandbox_science.orchestrator.context.folding import FoldPoint
from sandbox_science.orchestrator.notices import FOLD_ENRICH, FOLD_OVERVIEW
from sandbox_science.orchestrator.plan_tools import NAMES as PLAN_NAMES
from sandbox_science.orchestrator.tokens import chars_per_token, estimate, view_tokens
from sandbox_science.orchestrator.worker_client import dump

from .archive import Archive, Archived, Entry, escape
from .collections import Collection
from .enrich import Enriched, EnrichmentProgress, enrich
from .evidence import ArchiveEvidence, EvidenceSource
from .geometry import Geometry, geometry
from .log import PATIENCE, patiently
from .markers import Judge
from .memory import UsageCollection
from .overview import FIRST_SHARE, MIN_PARTS, asked, merge, verify
from .reads import Read, Register
from .record import FORMAT, FoldRecord, stubbed
from .skeleton import skeleton
from .snapshot import inline
from .view import Earlier, Unit, View, session_view, settle

if TYPE_CHECKING:
    from sandbox_science.orchestrator.digest import Rendered
    from sandbox_science.orchestrator.model import ChatModel, Message, ToolSpec
    from sandbox_science.orchestrator.projects import ModelUsage

Json = dict[str, Any]
_log = logging.getLogger(__name__)

WEAK: Final = 0.1
"""A fold that frees less than this share of the view is weak (CM-44)."""
BREAKER: Final = 3
"""Weak folds in a row after which a run folds no more (CM-44): in a row, so that a run
of thousands of turns is not stopped by three weak folds far apart."""
WAIT: Final = 600.0
"""The longest wait, in seconds, for a running fold past the hard wall (CM-24)."""
PLAN_CHANGES: Final = PLAN_NAMES - {"plan_read"}
CONSOLIDATE: Final = (
    ". The session holds more current decisions than its view can show. Consolidate "
    "them, in the GUI or with the ledger command: record one decision that replaces "
    "several, reversing them with a reason that sums them up, or reverse those that no "
    "longer matter; reversed decisions' lines retire. Until then, or until the role's "
    "ceiling is raised, the session's messages are held."
)
"""What a ``research_state`` stop tells the user to do (CM-45)."""


@dataclass
class _Running:
    """A fold whose enrichment runs: its span, its record as code built it, and once it
    is ready, the record as archived (``kept``), which the run's end does not undo."""

    record: FoldRecord
    rows: tuple[Archived, ...]
    task: asyncio.Task[None] | None = None
    done: Enriched | None = None
    saving: asyncio.Task[None] | None = None
    kept: tuple[Archived, FoldRecord] | None = None
    progress: EnrichmentProgress = field(default_factory=EnrichmentProgress)
    """Only an actual in-flight enrichment call can need a cancellation estimate."""
    evidence: EvidenceSource | None = None
    """An overview validates against paged originals, without holding their bodies."""
    parts: tuple[tuple[str, FoldRecord], ...] = ()
    """A merge's parts, oldest first; its ``record`` is the overview as code built it."""


class Folder:
    """An agent's fold engine, independent of execution and hook lifecycle policy."""

    def __init__(
        self,
        archive: Archive,
        context: ExecutionContext,
        *,
        run: str,
        parent: str | None = None,
        view: View,
        start: Geometry,
        ceiling: int,
        chunk: int | None = None,
        calls: Sequence[ModelUsage] = (),
        runs: Sequence[str] = (),
        earlier: Earlier | None = None,
        kernels: Sequence[KernelInfo] | None = None,
        digest: Callable[[int], Rendered | str | None] | None = None,
        model: ChatModel | None = None,
        exists: Callable[[str], bool] | None = None,
        judge: Judge | None = None,
        consolidating: bool = False,
        switched: tuple[str, int] | None = None,
        former: ChatModel | None = None,
        carried: tuple[str, str] | None = None,
        admit: Callable[[Sequence[Message], Sequence[ToolSpec]], Awaitable[bool]] | None = None,
        release: Callable[[], None] | None = None,
        wait: float = WAIT,
        clock: Clock = SYSTEM_CLOCK,
        patience: float = PATIENCE,
    ) -> None:
        """``view`` is the run's view as it starts, built under ``start``, a geometry
        before the system message is known; ``calls`` are the session's earlier calls on
        the run's alias, which calibrate its characters per token; ``runs`` and
        ``earlier`` are ``session_view``'s; ``digest`` renders the research state within
        a budget in characters, for the state block of each rebuild (CM-26); ``model``
        writes the narratives, none for skeleton-only folds; ``exists`` says whether a
        ledger handle exists; ``judge`` decides which markers are retired; ``switched``
        names the alias and the ceiling of the session's last main run when it was on
        another model, and ``former`` that model, which writes the refit's narratives
        (CM-31). ``carried`` names the earlier run that kept a fold, and that fold, which
        this run applies at its start (CM-24a): the run lists it among its folds. ``events``
        writes a ``fold`` event, ``unheld`` names the loaded skills a rebuilt view no longer
        holds and ``refit`` tells the skills what it holds (CM-29b), and ``specs`` gives the
        tools the run sends; the harness sets them once it has made them. ``admit``
        reserves allowance before each narrative call, and ``release`` clears its
        in-flight hold after the call settles."""
        self.archive, self.context, self.run = archive, context, run
        self.parent = parent
        self.view, self.start, self.ceiling, self.chunk = view, start, ceiling, chunk
        self.calls, self.runs, self.earlier, self.kernels = (
            tuple(calls),
            tuple(runs),
            earlier,
            kernels,
        )
        self.model, self.exists, self.wait, self.digest = model, exists, wait, digest
        self.admit, self.release = admit, release
        self.judge = judge
        self.consolidating = consolidating
        """A consolidation run's: every current decision in one line, never a stop for
        them (CM-45)."""
        self.switched, self.former = switched, former
        self.deadline: float | None = None
        """When the refit stops waiting for the earlier model's calls (CM-31)."""
        self.refitted: Json | None = None
        """The refit on a switch of model, as the run's record keeps it (CM-31)."""
        self.clock, self.patience = clock, patience
        self.events: Callable[[Json], Awaitable[None]] | None = None
        self.refit: Callable[[View], None] | None = None
        self.unheld: Callable[[View], Sequence[tuple[str, str]]] | None = None
        """The loaded skills a rebuilt view no longer holds, at that rebuild or an earlier
        one and in this run or an earlier one (``View.removed``), but the run's start
        bodies, each with its revision, which that view's state block names (CM-29b); the
        harness sets it, and without it the view's ``removed`` are named."""
        self.dropped: tuple[tuple[str, str], ...] = ()
        """Those the last rebuild named."""
        self.specs: Callable[[], Sequence[ToolSpec]] = tuple
        self.geometry: Geometry | None = None
        self.running: _Running | None = None
        scope = (context.project_id, context.session_id, run)
        self.folds: MutableSequence[Json] = Collection[Json](archive.control, scope, "folds")
        self.rebuilds: MutableSequence[Json] = Collection[Json](archive.control, scope, "rebuilds")
        self.spent: MutableSequence[Json] = Collection[Json](archive.control, scope, "fold_calls")
        """Each enrichment call's usage, as the run's costs count it."""
        self.closing: Callable[[], str | None] | None = None
        """Why the run is closing, or ``None`` while it works: its folds then wait for the
        wall (CM-24). The lifecycle hook sets it (``FoldLifecycle.closing_reason``)."""
        self.held = 0
        """The safe points at which a fold that was due, or ready, waited for the wall."""
        self.holding: str | None = None
        """Why the last of them waited, until the run works again: its event says so once."""
        self.weak = 0
        self.overflows = 0
        self.over = False
        """Whether the region passes its budget with nothing left to merge."""
        self.overs = 0
        self.stopped: str | None = None
        """Why the run stopped for its context: ``start``, ``breaker``, ``overflow`` or
        ``irreducible``."""
        self.detail: str | None = None
        self.capped: int | None = None
        """The ceiling a context error capped at the largest input the model took."""
        self.learned: int | None = None
        """The largest input an earlier run's context error found the model takes: the
        cap a context error falls back to, the first call's among them."""
        self.on_cap: Callable[[int], None] | None = None
        """Told each cap, so later runs learn it."""
        self.propose: Callable[[str, Sequence[Archived], Sequence[object]], Json] | None = None
        """Checks and keeps the proposals of the fold archived as its first argument, over
        the span of the second (CM-15); what they came to. The harness sets it."""
        if carried is not None:
            self._carry(*carried)

    def _carry(self, earlier: str, fold: str) -> None:
        """List the fold ``earlier``'s run kept, which this run's view starts with, among
        this run's folds, marked ``carried`` with that run: it enters no other run's
        count, and its calls were counted by the run that made it (CM-46)."""
        for found, record in self.view.records:
            if found == fold:
                self.folds.append(
                    {
                        "fold": fold,
                        "level": record.level,
                        "span": [record.first[0], record.last[0]],
                        "state": record.state,
                        "stubs": len(record.stubs),
                        "carried": earlier,
                    }
                )

    @property
    def tripped(self) -> bool:
        return self.weak >= BREAKER

    def per_token(self, point: FoldPoint) -> float:
        return chars_per_token(
            chain(
                self.calls,
                point.context.usage.recent()
                if isinstance(point.context.usage, UsageCollection)
                else point.context.usage,
            )
        )

    def tokens(self, point: FoldPoint) -> int:
        """The view's tokens before the next call (CM-28)."""
        return view_tokens(
            point.context.size, point.context.usage[point.context.since :], self.per_token(point)
        )

    async def finish_background(self) -> None:
        """Cancel unfinished enrichment and join its accounting and canonical save."""
        running = self.running
        if running is None or running.task is None:
            return
        if not running.task.done():
            running.task.cancel()
        with contextlib.suppress(BaseException):
            await running.task
        self._count_cancelled(running)
        if running.saving is not None:  # a ready fold is kept (CM-24a)
            with contextlib.suppress(BaseException):
                await running.saving

    async def before_call(self, point: FoldPoint) -> bool:
        if self.geometry is None:
            per_token = self.per_token(point)
            system = len(dump([point.context.messages[0]])) + point.context.tools_chars
            found = geometry(
                self.ceiling, estimate(system, per_token), self.chunk, self.start.shares
            )
            self.geometry = found
            if (why := found.refused()) is not None:
                return self._stop("start", why)
            if abs(found.scale - self.start.scale) > 1e-6:
                await self._rebuild(point)  # the budgets shrink with λ
            if self.switched is not None and not await self._switch(point):
                return False
        wall, closing = self.geometry.wall, self.closing() if self.closing else None
        ready = self.running is not None and self.running.kept is not None
        if ready and (closing is None or self.tokens(point) > wall):
            await self._finish(point, self.tokens(point))
        if self.view.stop is not None:  # before any fold, merge or call (CM-45)
            return self._research_state()
        size = self.tokens(point)
        if size > wall and self.running is not None:
            await self._wait(point, size)
            size = self.tokens(point)
        while size > wall and await self._fold(point, size):
            size = self.tokens(point)
        while size > wall and await self._merge(point, size):  # no time for a call
            size = self.tokens(point)
        if closing is not None and size <= wall:
            return await self._closing(closing, size)
        self.holding = None
        running = self.running
        if size > self.geometry.trigger and running is not None and running.parts:
            # A fold is due: the merge's call gives way, its overview built by code, so
            # that the fold's narrative is written (they touch different records).
            if running.task is not None:
                running.task.cancel()
            await self._finish(point, size)
            size = self.tokens(point)
        if self.view.stop is not None:
            return self._research_state()
        if size > self.geometry.trigger and self.running is None and not self.tripped:
            if self.model is None:
                await self._fold(point, size)
            else:
                await self._begin(point)
            size = self.tokens(point)
        if self.view.stop is not None:
            return self._research_state()
        if self.running is None and size <= wall:
            due, over = self._due(point)
            await self._over(over)
            if due and self.model is None:
                await self._merges(point)
            elif due:
                await self._begin_merge(point, due)
            size = self.tokens(point)
        if self.view.stop is not None:  # decisions the view cannot show (CM-45)
            return self._research_state()
        if size <= wall:
            return True
        if self.tripped:
            return self._stop("breaker", f"three weak folds, and the view is {size:,} tokens")
        return self._stop("irreducible", f"nothing left to fold, and the view is {size:,} tokens")

    async def _closing(self, why: str, size: int) -> bool:
        """Under the wall, a closing run's call goes out on its view as it stands: a fold
        that is due waits, and one that is ready is kept for the next run (CM-24, CM-24a),
        so the call reads the prompt cache the run's earlier calls wrote (CM-32); merges
        wait too. Whether the call goes, which it does unless the view's decisions do not
        fit (CM-45)."""
        assert self.geometry is not None  # noqa: S101 - set at the first call
        if self.view.stop is not None:
            return self._research_state()
        running = self.running
        due = running is None and size > self.geometry.trigger and not self.tripped
        if due or (running is not None and running.kept is not None):
            self.held += 1
            if self.holding != why:
                self.holding = why
                await self._event({"state": "held", "reason": why, "tokens": size})
        return True

    async def overflow(self, point: FoldPoint) -> bool:
        self.overflows += 1
        self._cap(point)
        if self.overflows == 1:
            size = self.tokens(point)
            if self.running is not None:  # its span, skeleton-only now unless it is ready
                merging = bool(self.running.parts)
                if self.running.task is not None:
                    self.running.task.cancel()
                await self._finish(point, size)
                if not merging:
                    await self._merges(point)
                    return True
                size = self.tokens(point)
            if await self._fold(point, size):
                await self._merges(point)  # merges built by code, if they are due
                return True
        return self._stop("overflow", "the gateway refused the call for its length")

    def _cap(self, point: FoldPoint) -> None:
        """After a context error: the ceiling no larger than the largest input the model
        took in this run, which it is known to take (CM-43)."""
        largest = max((usage.input_tokens or 0 for usage in point.context.usage), default=0)
        largest = max(largest, self.learned or 0)
        if self.geometry is None or not largest or largest >= self.geometry.ceiling:
            return
        capped = geometry(largest, self.geometry.prompt, self.chunk, self.start.shares)
        if capped.refused() is not None:  # a report too small to be the model's limit
            return
        self.geometry, self.capped = capped, largest
        if self.on_cap is not None:
            self.on_cap(largest)
        _log.warning(
            "run %s caps its ceiling at %d tokens after a context error", self.run, largest
        )

    async def response_returned(self) -> None:
        """A committed answer ends the current sequence of context refusals."""
        self.overflows = 0

    def _research_state(self) -> bool:
        assert self.view.stop is not None  # noqa: S101 - the callers checked
        return self._stop("research_state", self.view.stop + CONSOLIDATE)

    def _stop(self, reason: str, detail: str) -> bool:
        self.stopped, self.detail = reason, detail
        _log.warning("run %s stops for its context (%s): %s", self.run, reason, detail)
        return False

    async def _span(self, point: FoldPoint) -> tuple[FoldRecord, list[Archived]] | None:
        """The next span and its record as code builds it, or ``None``: nothing to fold,
        or a record that fails its checks, which changes nothing. A record too large for
        its share is built again of half its span, down to one unit (CM-20)."""
        if self.tripped or self.geometry is None:
            return None
        shape, per_token = self.geometry, self.per_token(point)
        view = await threaded(self._view, per_token)
        taken = span(view.units, shape, per_token)
        record, rows = None, []
        while taken:
            rows = [p.row for unit in view.units[:taken] for p in unit if p.row is not None]
            sent = sum(part.chars for unit in view.units[:taken] for part in unit)
            reads = await threaded(self._reads, [row.message_id for row in rows])
            record = build(rows, shape, per_token, sent=sent, reads=reads)
            if record is not None or taken == 1:
                break
            taken = extend(view.units, max(1, taken // 2))
        if record is None:
            if rows:
                reason = {"state": "rejected", "span": _positions_of(rows), "reason": "too large"}
                await self._event(reason)
            return None
        return record, rows

    def _reads(self, messages: Sequence[str]) -> list[tuple[str, Read]]:
        return Register(self.archive.control).of_messages(self.context.project_id, messages)

    async def _fold(self, point: FoldPoint, before: int) -> bool:
        """One skeleton-only fold of the raw tail's oldest span, applied; whether one was."""
        found = await self._span(point)
        if found is None:
            return False
        record, rows = found
        kept = await self._keep(record, self.per_token(point))
        await self._applied(point, before, kept, rows)
        return True

    async def _begin(
        self, point: FoldPoint, model: ChatModel | None = None, *, now: bool = False
    ) -> None:
        """A fold whose narrative the enrichment call writes while the run goes on; or,
        ``now``, written by ``model`` and applied before the run goes on (CM-31)."""
        model = model or self.model
        found = await self._span(point)
        if found is None or model is None or self.geometry is None:
            return
        record, rows = found
        per_token = self.per_token(point)
        running = _Running(record, tuple(rows))
        before = self.tokens(point)
        running.progress.baseline_input_tokens = before
        running.task = asyncio.create_task(
            self._enrich(running, model, list(point.context.sent), self.specs(), per_token)
        )
        self.running = running
        await self._event({"state": "started", "span": _positions_of(rows)})
        if now:
            await self._settled(point, running, before)

    async def _settled(self, point: FoldPoint, running: _Running, before: int) -> None:
        """``running`` waited for, at most until the refit's deadline, then applied: as
        archived if it was ready, or as code built it."""
        if running.task is not None:
            left = None if self.deadline is None else self.deadline - self.clock.monotonic()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(running.task), max(0.0, left or 0.0))
            running.task.cancel()
        await self._finish(point, before)

    async def _switch(self, point: FoldPoint) -> bool:
        """The view refitted to this run's geometry before its first call, when the
        session's last main run was on another model with a larger ceiling (CM-31):
        folds, then merges, until the view is under the trigger, their narratives by
        the earlier model, waited for, or skeleton-only and by code without it; whether
        the run goes on, which it does not when the view is still over the wall."""
        assert self.geometry is not None  # noqa: S101 - set just before
        switched, self.switched = self.switched, None
        assert switched is not None  # noqa: S101 - the caller checked
        alias, ceiling = switched
        if ceiling <= self.geometry.ceiling:
            return True
        before = size = self.tokens(point)
        await self._event({"state": "refit", "from": alias, "ceiling": ceiling, "tokens": size})
        self.deadline = self.clock.monotonic() + self.wait
        while size > self.geometry.trigger and self.view.stop is None:
            if self._former() is not None:
                await self._begin(point, self._former(), now=True)
            else:
                await self._fold(point, size)
            after = self.tokens(point)
            await self._event({"state": "refit_step", "step": "fold", "tokens": after})
            if after >= size:
                break
            size = after
        while self.view.stop is None and (due := self._due(point)[0]):
            count = len(self.view.records)
            if self._former() is not None:
                await self._begin_merge(point, due, self._former(), now=True)
            else:
                await self._merge(point, size)
            size = self.tokens(point)
            await self._event({"state": "refit_step", "step": "merge", "tokens": size})
            if len(self.view.records) >= count:
                break
        self.deadline = None
        size = self.tokens(point)
        self.refitted = {"from": alias, "ceiling": ceiling, "before": before, "after": size}
        if size <= self.geometry.wall and self.view.stop is None:
            return True
        self.refitted["refused"] = True  # the next run refits from the earlier model again
        refused = (
            f"the switch from {alias}, whose ceiling was {ceiling:,} tokens, to this model's "
            f"{self.geometry.ceiling:,} is refused: "
        )
        if self.view.stop is not None:  # the session's decisions are what does not fit
            return self._stop("research_state", refused + self.view.stop + CONSOLIDATE)
        return self._stop(
            "irreducible",
            refused + f"refitted, the view is still {size:,} tokens, past the wall of "
            f"{self.geometry.wall:,}",
        )

    def _former(self) -> ChatModel | None:
        """The earlier model while the refit has time for its calls; none after."""
        if self.deadline is not None and self.clock.monotonic() >= self.deadline:
            return None
        return self.former

    async def _enrich(
        self,
        running: _Running,
        model: ChatModel,
        sent: list[Json],
        specs: Sequence[ToolSpec],
        per_token: float,
    ) -> None:
        """The enrichment, then the record archived: once begun, the archiving is not
        cancelled, so a fold is kept or not, never half."""
        assert self.geometry is not None  # noqa: S101 - set at the first call
        share = int(self.geometry.record * per_token)

        def spent(usage: ModelUsage) -> None:  # counted as each call returns
            self.spent.append(usage.model_dump(mode="json"))

        parts = running.parts
        from sandbox_science.orchestrator.model import GatewayModel

        if isinstance(model, GatewayModel):
            model = model.for_role("overview" if parts else "fold")
        running.progress.canonical_intent = (
            isinstance(model, GatewayModel) and model.durable_intents
        )
        framing, shown = (
            (FOLD_OVERVIEW, asked(running.record, parts)) if parts else (FOLD_ENRICH, None)
        )
        try:
            running.done = await enrich(
                model,
                sent,
                specs,
                running.record,
                running.evidence if running.evidence is not None else running.rows,
                share=share,
                exists=self.exists,
                spent=spent,
                framing=framing,
                shown=shown,
                admit=self.admit,
                release=self.release,
                progress=running.progress,
            )
            if parts and (why := verify(running.done.record, [r for _, r in parts])) is not None:
                attempts = running.done.attempts
                if attempts and attempts[-1]["outcome"] == "accepted":
                    attempts = (
                        *attempts[:-1],
                        {**attempts[-1], "outcome": "overview_validation_failed"},
                    )
                running.done = replace(
                    running.done, record=running.record, failed=why, attempts=attempts
                )
        except Exception as error:  # the fold stands, skeleton-only
            _log.warning("the enrichment of run %s failed: %r", self.run, error)
            failed = f"it failed ({type(error).__name__})"
            running.done = Enriched(running.record, (), failed)

        async def save() -> None:
            assert running.done is not None  # noqa: S101 - set above
            running.kept = await self._keep(running.done.record, per_token)
            done = running.done
            first = done.record.level == 1  # an overview proposes nothing (CM-15, CM-21)
            if self.propose is not None and done.proposals and done.failed is None and first:
                # Checked against the span once the fold is kept, and kept apart (CM-15).
                fold = running.kept[0].message_id
                try:
                    proposed = await threaded(self.propose, fold, running.rows, done.proposals)
                except Exception as error:  # the fold stands without them
                    _log.warning("the proposals of fold %s were not kept: %r", fold, error)
                    proposed = {"kept": 0, "failed": type(error).__name__}
                running.done = replace(done, proposed=proposed)

        running.saving = asyncio.create_task(save())
        await asyncio.shield(running.saving)

    async def _wait(self, point: FoldPoint, before: int) -> None:
        """Past the wall: the running fold, at most ``wait`` seconds, then applied, or its
        span skeleton-only (CM-24); the wait is a ``fold`` event."""
        running = self.running
        assert running is not None  # noqa: S101 - the caller checked
        assert running.task is not None  # noqa: S101 - every running fold has its task
        if running.parts:  # a merge: no time for its call at the wall, so code's (CM-21c)
            running.task.cancel()
            await self._finish(point, before)
            return
        began = self.clock.monotonic()
        await self._event({"state": "waiting"})
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(running.task), self.wait)
        running.task.cancel()
        waited = round(self.clock.monotonic() - began, 3)
        await self._event({"state": "waited", "seconds": waited, "ready": running.kept is not None})
        await self._finish(point, before)

    async def _finish(self, point: FoldPoint, before: int) -> None:
        """The running fold applied: as archived if it is ready, or its span
        skeleton-only."""
        running, self.running = self.running, None
        assert running is not None  # noqa: S101 - the callers checked
        for task in (running.task, running.saving):
            if task is not None:
                with contextlib.suppress(BaseException):
                    await task
        self._count_cancelled(running)
        if running.kept is not None:
            await self._applied(point, before, running.kept, running.rows, running.done)
            return
        if running.done is None:
            done = Enriched(running.record, (), "it was not ready")
        else:
            done = replace(
                running.done, record=running.record, failed=running.done.failed or "it was not kept"
            )
        kept = await self._keep(running.record, self.per_token(point))
        await self._applied(point, before, kept, running.rows, done)

    async def _keep(self, record: FoldRecord, per_token: float) -> tuple[Archived, FoldRecord]:
        """``record`` archived with the stubs it makes of the raw tail after it now; an
        overview makes none (CM-24: stubs are made at folds)."""
        if not record.parts:
            view = await threaded(self._view, per_token)
            last = record.last[0]
            after = [p.row for u in view.units for p in u if p.row and p.row.position > last]
            assert self.geometry is not None  # noqa: S101 - initialized before any fold
            protected = view.recent_ids(self.geometry.floor)
            record = replace(record, stubs=stubbed(after, view.stubs, protected=protected))
        entry = Entry(
            "user",
            "fold",
            record.text("this record", whole=True),
            source="folds",
            native=record.stored(),
            native_format=FORMAT,
        )
        row = await patiently(
            self.archive,
            self.context,
            self.run,
            entry,
            parent=self.parent,
            patience=self.patience,
            clock=self.clock,
        )
        return row, record

    async def _applied(
        self,
        point: FoldPoint,
        before: int,
        kept: tuple[Archived, FoldRecord],
        rows: Sequence[Archived],
        done: Enriched | None = None,
    ) -> None:
        """The view rebuilt with the archived fold ``kept``; its event."""
        row, record = kept
        await self._rebuild(point)
        freed = before - self.tokens(point)
        # Folds before the run's first call catch up on a session folded little or not at
        # all, such as one from before folds: the breaker counts the run's own (CM-44).
        # A merge frees only the region's room, and is no fold the breaker counts.
        if point.context.usage and not record.parts:
            self.weak = self.weak + 1 if freed < WEAK * before else 0
        calls = [usage.model_dump(mode="json") for usage in (done.calls if done else ())]
        made: Json = {
            "fold": row.message_id,
            "level": record.level,
            "span": _positions_of(rows) if rows else [record.first[0], record.last[0]],
            "state": record.state,
            "freed": freed,
            "stubs": len(record.stubs),
        }
        if record.parts:
            made["parts"] = list(record.parts)
        if done is not None and done.failed:
            made["reason"] = (
                f"{'built by code' if record.parts else 'skeleton-only'}: {done.failed}"
            )
        if done is not None and done.attempts:
            made["attempts"] = list(done.attempts)
        if done is not None and done.proposed is not None:
            made["proposals"] = done.proposed
        if self.dropped:  # the loaded skills its state block names as taken (CM-29b)
            made["skills"] = [skill for skill, _ in self.dropped]
        self.folds.append(made)
        await self._event({**made, "calls": calls} if calls else made)

    def _view(self, per_token: float, digest: Rendered | None = None) -> View:
        assert self.geometry is not None  # noqa: S101 - set at the first call
        return session_view(
            self.archive,
            self.context,
            geometry=self.geometry,
            per_token=per_token,
            runs=self.runs,
            earlier=self.earlier,
            judge=self.judge,
            digest=digest,
            consolidating=self.consolidating,
            scope_run=self.run if self.parent is not None else None,
        )

    def _digested(self, per_token: float) -> Rendered | None:
        """The research state within its budget, as the state block renders it."""
        if self.digest is None or self.geometry is None:
            return None
        found = self.digest(int(self.geometry.digest * per_token))
        if isinstance(found, str):
            from sandbox_science.orchestrator.digest import Rendered  # no cycle

            return Rendered(found)
        return found

    def _due(self, point: FoldPoint) -> tuple[list[tuple[str, FoldRecord]], bool]:
        """The records to merge now, oldest first (CM-21), and whether the region would
        pass its budget even so. The first-level ones, when three or more total 0.4 of a
        chunk; else, while the region would pass its budget, the two oldest if merging
        them frees room, or all of them if only that does. When even one overview of
        every record would pass the budget, as markers alone can, none: merging cannot
        bring it under, and spilling markers is step (f2b)'s."""
        if self.geometry is None:
            return [], False
        per_token, records = self.per_token(point), list(self.view.records)
        first = [(fold, record) for fold, record in records if record.level == 1]
        size = sum(estimate(len(record.text(fold)), per_token) for fold, record in first)
        if len(first) >= MIN_PARTS and size >= FIRST_SHARE * self.geometry.chunk:
            return first, False
        budget = int(self.geometry.region * per_token)
        if self.view.wanted <= budget:
            return [], False
        if len(records) < 2 or self._merged(records, per_token) > budget:
            return [], True
        two = records[:2]
        if self._merged(two, per_token) < sum(self._shown(fold, found) for fold, found in two):
            return two, False
        return records, False

    def _shown(self, fold: str, record: FoldRecord) -> int:
        """A record's characters in the region, as the view renders it."""
        return len(escape(record.text(fold, retired=self.view.retired.get(fold)))) + 2

    def _merged(self, parts: Sequence[tuple[str, FoldRecord]], per_token: float) -> int:
        """The characters an overview of ``parts`` built by code would take in the
        region, its parts' retired markers retired in it too."""
        assert self.geometry is not None  # noqa: S101 - the caller checked
        overview = merge(parts, int(self.geometry.record * per_token))
        gone: dict[int, str] = {}
        offset = 0
        for fold, record in parts:
            gone |= {offset + i: why for i, why in self.view.retired.get(fold, {}).items()}
            offset += len(record.markers)
        for index, marker in enumerate(overview.markers):
            if marker.get("kind") == "failures":
                gone.setdefault(index, "its fold was merged into an overview")
        return len(escape(overview.text("msg-" + "0" * 16, retired=gone))) + 2

    async def _over(self, over: bool) -> None:
        """A ``fold`` event when the region passes its budget though nothing is left to
        merge, and once more when it is back under (CM-46); spills are step (f2b)'s."""
        if over == self.over:
            return
        self.over = over
        if over:
            self.overs += 1
        assert self.geometry is not None  # noqa: S101 - set at the first call
        await self._event(
            {"state": "region_over_budget" if over else "region_within_budget",
             "chars": self.view.wanted, "budget_tokens": self.geometry.region}
        )  # fmt: skip

    async def _merge(self, point: FoldPoint, before: int) -> bool:
        """One merge that is due, built by code and applied (CM-21c); whether one was."""
        due, _ = self._due(point)
        if not due or self.geometry is None:
            return False
        per_token = self.per_token(point)
        record = merge(due, int(self.geometry.record * per_token))
        if (why := verify(record, [found for _, found in due])) is not None:
            await self._rejected(record, why)
            return False
        kept = await self._keep(record, per_token)
        await self._applied(point, before, kept, ())
        return True

    async def _merges(self, point: FoldPoint) -> None:
        """Every merge that is due, built by code: each leaves one record fewer."""
        while await self._merge(point, self.tokens(point)):
            pass

    async def _begin_merge(
        self,
        point: FoldPoint,
        due: list[tuple[str, FoldRecord]],
        model: ChatModel | None = None,
        *,
        now: bool = False,
    ) -> None:
        """A merge whose narrative the run's model updates while the run goes on; or,
        ``now``, updated by ``model`` and applied before the run goes on (CM-31)."""
        model = model or self.model
        if model is None or self.geometry is None:
            return
        per_token = self.per_token(point)
        record = merge(due, int(self.geometry.record * per_token))
        if (why := verify(record, [found for _, found in due])) is not None:
            await self._rejected(record, why)
            return
        first, last = record.first[0], record.last[0]
        evidence = ArchiveEvidence(
            self.archive,
            self.context,
            first,
            last,
            run=self.run if self.parent is not None else None,
        )
        running = _Running(record, (), evidence=evidence, parts=tuple(due))
        before = self.tokens(point)
        running.progress.baseline_input_tokens = before
        running.task = asyncio.create_task(
            self._enrich(running, model, list(point.context.sent), self.specs(), per_token)
        )
        self.running = running
        await self._event(
            {
                "state": "started",
                "level": record.level,
                "span": [first, last],
                "parts": list(record.parts),
            }
        )
        if now:
            await self._settled(point, running, before)

    async def _rejected(self, record: FoldRecord, why: str) -> None:
        _log.warning("run %s rejects a merge: %s", self.run, why)
        span = [record.first[0], record.last[0]]
        await self._event(
            {"state": "rejected", "span": span, "parts": list(record.parts), "reason": why}
        )

    async def _rebuild(self, point: FoldPoint) -> None:
        """The view rebuilt from the archive, sent from now on, its state block with the
        research state as it is now (CM-26)."""
        per_token = self.per_token(point)
        digest = await threaded(self._digested, per_token)
        view = await threaded(self._view, per_token, digest)
        self.dropped = tuple(self.unheld(view)) if self.unheld is not None else view.removed
        view = await settle(
            view,
            self.archive,
            self.context,
            run=self.run,
            parent=self.parent,
            kernels=self.kernels,
            skills=self.dropped,
            patience=self.patience,
            clock=self.clock,
        )
        point.context.rebuild(view.messages)
        self.view = view
        if len(self.rebuilds) < 100:
            self.rebuilds.append({"call": point.call_index, **view.summary()})
        if self.refit is not None:
            self.refit(view)
        await self._rendered(view)

    async def _rendered(self, view: View) -> None:
        """A ``fold`` event for each step that kept the region within its bound: a spill,
        a growth past its budget, a shortening of decisions (CM-21b, CM-46)."""
        found = view.bounded
        if found is None or self.geometry is None:
            return
        if "spilled" in found.steps:
            spilled: Json = {"state": "spilled", "spill": view.spilled}
            if found.spilled:
                spilled["handles"] = list(found.spilled)
            await self._event(spilled)
        if "grown" in found.steps:
            await self._event(
                {"state": "grown", "chars": found.size, "budget_tokens": self.geometry.region}
            )
        if found.shortened:
            await self._event({"state": "shortened", "decisions": list(found.shortened)})

    async def _event(self, data: Json) -> None:
        if self.events is not None:
            await self.events(data)

    def summary(self) -> object | None:
        running = self.running
        if running is not None and running.task is not None and running.kept is None:
            running.task.cancel()  # the run ended: so does its fold (CM-24a)
            if running.task.done():
                self._count_cancelled(running)
        if self.geometry is None:
            return None
        found: Json = {
            "geometry": self.geometry.summary(),
            "folds": inline(self.folds) or [],
            "folds_total": len(self.folds),
            "rebuilds": inline(self.rebuilds) or [],
            "calls": inline(self.spent) or [],
            "calls_total": len(self.spent),
            "weak_folds": self.weak,
        }
        if self.capped is not None:
            found["capped"] = self.capped
        if self.overs:
            found["region_over_budget"] = self.overs
        if self.held:
            found["held"] = self.held
        if self.refitted is not None:
            found["refit"] = self.refitted
        if running is not None and running.kept is not None:
            found["kept"] = running.kept[0].message_id  # ready: the next run applies it
        if self.stopped is not None:
            found |= {"stopped": self.stopped, "detail": self.detail}
        return found

    def _count_cancelled(self, running: _Running) -> None:
        """Count a stopped dispatch once; admission and answer validation do not count."""
        progress = running.progress
        if (
            progress.inflight_input_tokens is not None
            and not progress.canonical_intent
            and not progress.counted
        ):
            self.spent.append(_cancelled(progress.inflight_input_tokens))
            progress.counted = True


def _cancelled(input_tokens: int) -> Json:
    """The usage of an enrichment call cancelled before it returned, which the gateway
    never reported: its input estimated, as the view it was sent, and so marked (RS-6a);
    its cost unknown."""
    return {"cancelled": True, "estimated": True, "input_tokens": input_tokens, "cost": None}


def span(units: Sequence[Unit], shape: Geometry, per_token: float) -> int:
    """How many of the raw tail's oldest ``units`` the next fold takes: about a chunk,
    never leaving the raw tail below its floor, ending where a user message arrived or a
    plan step changed when one lies within a quarter of a chunk, and at the nearest unit
    boundary otherwise (CM-23); 0 when nothing can be taken."""
    sizes = [estimate(sum(part.chars for part in unit), per_token) for unit in units]
    room = sum(sizes) - shape.floor
    target = min(shape.chunk, room)
    if target <= 0:
        return 0
    ends = [(end, size) for end, size in enumerate(accumulate(sizes), 1) if size <= room]
    if not ends:
        return 0
    tasks = [
        (end, size)
        for end, size in ends
        if abs(size - target) <= shape.chunk / 4 and _boundary(units, end)
    ]
    return extend(units, min(tasks or ends, key=lambda found: abs(found[1] - target))[0])


def extend(units: Sequence[Unit], taken: int) -> int:
    """``taken`` units and any after them positioned among theirs (a notice between a
    call and its result): a fold covers every position up to its last."""
    last = max(_positions(units[:taken]), default=0)
    while taken < len(units) and min(_positions(units[taken : taken + 1]), default=last) < last:
        last = max(last, *_positions(units[taken : taken + 1]))
        taken += 1
    return taken


def _boundary(units: Sequence[Unit], end: int) -> bool:
    """Whether a task boundary lies after ``units[:end]``: a user message arrives next,
    or the last unit changed the plan."""
    if end < len(units):
        first = units[end][0].row
        if first is not None and first.entry.kind in ("user", "task", "comment"):
            return True
    last = units[end - 1][0].row
    calls = last.entry.tool_calls if last is not None else ()
    names = [cast(Json, call.get("function") or {}).get("name") for call in calls]
    return any(name in PLAN_CHANGES for name in names)


def _positions(units: Sequence[Unit]) -> list[int]:
    return [part.row.position for unit in units for part in unit if part.row is not None]


def _positions_of(rows: Sequence[Archived]) -> list[int]:
    return [rows[0].position, max(row.position for row in rows)] if rows else []


def build(
    rows: Sequence[Archived],
    shape: Geometry,
    per_token: float,
    *,
    sent: int | None = None,
    reads: Sequence[tuple[str, Read]] = (),
) -> FoldRecord | None:
    """A skeleton-only record of ``rows``, or ``None`` when it would pass a tenth of a
    chunk without its markers, or free nothing (CM-20): be no smaller than the span as
    the view sends it, ``sent`` characters, its stubs as stubs. ``reads`` are what the
    read register says the span's messages read."""
    if not rows:
        return None
    share = int(shape.record * per_token)
    made = skeleton(rows, share - share // 10 - 600, share // 10, per_token, reads)
    first, last = rows[0], max(rows, key=lambda row: row.position)
    record = FoldRecord(
        level=1,
        first=(first.position, first.message_id),
        last=(last.position, last.message_id),
        runs=tuple(dict.fromkeys(row.run for row in rows)),
        dates=(first.created, last.created),
        skeleton=made.lines,
        markers=made.markers,
        keys=made.keys,
    )
    spanned = sent if sent is not None else sum(len(dump(row.chat())) for row in rows)
    if record.chars > share or len(record.text("msg-" + "0" * 16)) >= spanned:
        return None
    return record
