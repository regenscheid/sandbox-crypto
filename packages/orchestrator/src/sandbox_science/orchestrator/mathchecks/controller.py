# SPDX-License-Identifier: MIT
"""Live harness driver for durable document math work; no idle scheduler or model.

The figure check's findings and the figures of the run's own chat messages (FG-22) are
handed over at the same closing, as notices of their own: the run's closing drains its
project's saved figures and checks its new messages' figures (``ChatFigures``)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import TYPE_CHECKING, Any, Final

from sandbox_science.contracts import new_id
from sandbox_science.orchestrator.aio import lease, owned, threaded
from sandbox_science.orchestrator.consistency.store import ReviewStore
from sandbox_science.orchestrator.documents.project_macros import needs_refresh
from sandbox_science.orchestrator.documents.store import DocumentStore
from sandbox_science.orchestrator.figurefindings import ChatFigures, FigureNotices
from sandbox_science.orchestrator.hooks import Closing, Notice, Point, RunView, TurnHook
from sandbox_science.orchestrator.mathchecks.notices import MathNotices
from sandbox_science.orchestrator.notices import CHAT_FIGURES, FIGURES, MATH

from .comments import metadata, remaining
from .jobs import Checker, MathJobs
from .responses import metadata as response_metadata
from .responses import remaining as response_remaining
from .statements import remaining as statement_remaining

if TYPE_CHECKING:
    from sandbox_science.orchestrator.figurechecks import FigureChecks
    from sandbox_science.orchestrator.projects import RunRecord
    from sandbox_science.orchestrator.runstate import RunEvent

_log = logging.getLogger(__name__)

CLOSING_WAIT: Final = 10.0
"""Seconds a closing waits for the checks it started; what takes longer goes on, and its
findings come at a later closing."""
DRAINS: Final = 4
"""Drains of its project's saved texts a closing makes, each of up to four texts."""


class MathController:
    def __init__(
        self,
        store: ReviewStore,
        project: str,
        session: str,
        run: str,
        *,
        checker: Checker | None = None,
        figures: FigureChecks | None = None,
        events: Callable[..., Sequence[RunEvent]] | None = None,
    ) -> None:
        """``figures`` is the harness's figure checks, which the run's closing drains for
        its project, and ``events`` reads the run's chat messages that may hold figures
        after an event's number (``after``; ``RunState.answers``), whose figures the
        closing checks (FG-22)."""
        store.scope(project, session)
        self.store, self.project, self.session, self.run = store, project, session, run
        self.jobs, self.notice_store = MathJobs(store), MathNotices(store)
        self.checker, self.owner = checker, new_id("math-owner")
        self.seen: set[str] = set()
        self.delivered: set[str] = set()
        self.task: asyncio.Task[None] | None = None
        self.figures = figures
        self.figure_notices = FigureNotices(store)
        self.figures_seen: set[str] = set()
        self.figures_delivered: set[str] = set()
        self.chat = (
            None if figures is None or events is None else ChatFigures(figures, events, project)
        )
        self.drain_task: asyncio.Task[None] | None = None
        """The closing's drain of its project's saved figures, while it runs."""
        self.chat_task: asyncio.Task[list[dict[str, Any]]] | None = None
        """The closing's check of the run's chat figures, while it runs or until a closing
        takes the figures that failed."""

    async def _drain(self) -> None:
        # Eight bounded steps: <=256 formulas or16 historical maps, then yield to
        # the author. Durable remaining work is explicitly visible and resumable.
        check: str | None = None
        for _ in range(8):
            if check is None:
                check = await threaded(self.jobs.claim, self.project, self.owner)
                if check is None:
                    return
            ended = await self.jobs.step(check, self.owner, self.checker)
            if ended:
                check = None
            else:
                if await threaded(self.blocked, check):
                    return

    def blocked(self, check: str) -> bool:
        if self.store.documents.control.missing:
            return False
        with self.store.documents.control.read() as tx:
            db = tx.sql
            if (response := response_metadata(db, check)) is not None:
                return bool(
                    db.execute(
                        "SELECT blocked IS NOT NULL AND blocked!='' FROM text_math_sources "
                        "WHERE subject_type='response' AND subject_id=?",
                        (response["source"],),
                    ).fetchone()[0]
                )
            if (meta := metadata(db, check)) is not None:
                return bool(
                    db.execute(
                        "SELECT blocked IS NOT NULL AND blocked!='' FROM text_math_sources "
                        "WHERE subject_type='comment' AND subject_id=?",
                        (meta["entry_id"],),
                    ).fetchone()[0]
                )
            return bool(
                db.execute(
                    (
                        "SELECT blocked IS NOT NULL AND blocked!='' FROM math_sources "
                        "WHERE document=(SELECT document FROM "
                        "math_jobs WHERE check_id=?)"
                    ),
                    (check,),
                ).fetchone()[0]
            )

    def safe_point(self) -> None:
        if self.task is None or self.task.done():
            # Consume an earlier exception at the closing boundary; never silently
            # start another batch after a failed renderer/store step.
            if self.task is not None and self.task.exception() is not None:
                return
            self.task = asyncio.create_task(self._drain())

    async def closing(self) -> dict[str, Any]:
        self.safe_point()
        pending = False
        if self.task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self.task), timeout=10)
            except TimeoutError:
                pending = True
            except Exception:
                # Source commits remain valid. A fenced/failed step stays queued;
                # the summary discloses failure rather than fabricating a verdict.
                return {
                    "pending": True,
                    "detail": "A math check step failed; durable work remains queued.",
                }
        return {
            "pending": pending or await threaded(self.remaining),
            "renderer": "configured" if self.checker else "unavailable",
            "counts": await threaded(self.notice_store.counts, self.project, self.session),
        }

    def remaining(self) -> bool:
        if self.store.documents.control.missing:
            return False
        with self.store.documents.control.read() as tx:
            db = tx.sql
            return (
                needs_refresh(db, self.project)
                or remaining(db, self.project)
                or response_remaining(db, self.project)
                or statement_remaining(db, self.project)
                or db.execute(
                    (
                        "SELECT 1 FROM math_sources WHERE project=? AND (completed<target OR "
                        "retry_requested=1 OR EXISTS(SELECT 1 FROM math_jobs j WHERE "
                        "j.document=math_sources.document AND j.state='running')) LIMIT 1"
                    ),
                    (self.project,),
                ).fetchone()
                is not None
            )

    async def notices(self) -> list[dict[str, Any]]:
        return await threaded(
            self.notice_store.pending, self.project, self.session, self.run, self.seen
        )

    def start_figures(self) -> None:
        """Start the closing's figure checks, each unless it still runs from an earlier
        closing: the drain of the project's saved figures, so that the findings of this
        turn's reach its closing (CR-37), and the check of the run's new chat messages'
        figures, which does not wait for a drain the run service holds."""
        figures = self.figures
        if figures is None:
            return
        if self.drain_task is None or self.drain_task.done():
            self.drain_task = asyncio.create_task(self._drain_figures(figures))
        if self.chat is not None and (self.chat_task is None or self.chat_task.done()):
            self.chat_task = asyncio.create_task(self._chat_figures(self.chat, self.chat_task))

    async def _drain_figures(self, figures: FigureChecks) -> None:
        for _ in range(DRAINS):
            if not await figures.drain(self.project):
                return

    @staticmethod
    async def _chat_figures(
        chat: ChatFigures, earlier: asyncio.Task[list[dict[str, Any]]] | None
    ) -> list[dict[str, Any]]:
        """The chat figures that failed: those of the run's new messages, after those an
        earlier check found once its closing had stopped waiting for it."""
        failed = _result(earlier) if earlier is not None else []
        return failed + await chat.failed()

    async def figure_closing(self, wait: float) -> list[dict[str, Any]]:
        """Wait up to ``wait`` seconds for the figure checks started for this closing:
        the chat figures that failed, or none while their check goes on, which a later
        closing takes. A drain that fails is logged; the run service drains them too."""
        tasks = {task for task in (self.drain_task, self.chat_task) if task is not None}
        if tasks:
            await asyncio.wait(tasks, timeout=max(0.0, wait))
        drained = self.drain_task
        if drained is not None and drained.done():
            self.drain_task = None
            if not drained.cancelled() and (error := drained.exception()) is not None:
                _log.warning("the figure checks of project %s failed: %r", self.project, error)
        task = self.chat_task
        if task is None or not task.done():
            return []
        self.chat_task = None
        return _result(task)

    async def figure_findings(self) -> list[dict[str, Any]]:
        return await threaded(
            self.figure_notices.pending, self.project, self.session, self.run, self.figures_seen
        )

    @asynccontextmanager
    async def active(self) -> AsyncGenerator[None]:
        try:
            configuration = await threaded(self.checker.identity) if self.checker else None
        except (OSError, ValueError):
            configuration = None
        await threaded(self.jobs.retry_unavailable, self.project, configuration)

        def renew() -> None:
            self.notice_store.renew(self.project, self.session, self.run)
            self.figure_notices.renew(self.project, self.session, self.run)

        try:
            async with lease(renew, interval=30, name="math notice"):
                yield
        finally:

            async def cleanup() -> None:
                tasks: list[asyncio.Task[Any]] = [
                    task
                    for task in (self.task, self.drain_task, self.chat_task)
                    if task is not None
                ]
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await threaded(
                    self.notice_store.release, self.project, self.session, self.run, self.delivered
                )
                await threaded(
                    self.figure_notices.release,
                    self.project,
                    self.session,
                    self.run,
                    self.figures_delivered,
                )
                await threaded(self.release_work)

            await owned(cleanup())

    def release_work(self) -> None:
        # Cursor/proofs/results survive; a later owner can resume immediately.
        with self.store.documents.control.write() as tx:
            db = tx.sql
            db.execute(
                "UPDATE math_jobs SET lease_until=0 WHERE owner=? AND state='running'",
                (self.owner,),
            )


def _result(task: asyncio.Task[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """What a finished figure check found; nothing, logged, when it failed."""
    if task.cancelled():
        return []
    if (error := task.exception()) is not None:
        _log.warning("the closing's figure checks failed: %r", error)
        return []
    return task.result()


class MathChecks(TurnHook):
    """Document math checks in a run: a bounded batch before each turn, findings at a
    closing answer with a response round, and at the end the bound on delivered
    findings never fixed. A failed run's acknowledgement finalizes nothing. The figure
    check's findings (``figure``) and the run's chat figures that failed
    (``chat-figures``) are handed over at the same closing, as notices of their own
    (FG-22, CR-37); the chat's need no acknowledgement, since they make no finding."""

    name = "math"
    figure = "figure"
    chat = "chat-figures"

    def __init__(self, controller: MathController) -> None:
        self.controller = controller
        self.result: dict[str, Any] | None = None

    def lease(self) -> AbstractAsyncContextManager[None]:
        return self.controller.active()

    async def notices(self, point: Point, run: RunView) -> Sequence[Notice]:
        if point == "turn":
            self.controller.safe_point()
        return ()

    async def model_returned(self, run: RunView) -> None:
        self.controller.delivered.update(run.delivered_ids(self.name))
        self.controller.figures_delivered.update(run.delivered_ids(self.figure))

    async def closing(self, run: RunView, answer: str | None) -> Closing:
        controller = self.controller
        started = asyncio.get_running_loop().time()
        if run.can_respond:
            controller.start_figures()
        self.result = await controller.closing()
        if not run.can_respond:
            return Closing()
        waited = asyncio.get_running_loop().time() - started
        chat = await controller.figure_closing(CLOSING_WAIT - waited)
        found = await controller.notices()
        ids = tuple(str(notice["notice_id"]) for notice in found)
        controller.seen.update(ids)
        figures = await controller.figure_findings()
        notices: tuple[Notice, ...] = ()
        if found:
            notices += (Notice(self.name, ids, MATH.text, found),)
        if figures:
            figure_ids = tuple(str(notice["notice_id"]) for notice in figures)
            controller.figures_seen.update(figure_ids)
            notices += (Notice(self.figure, figure_ids, FIGURES.text, figures),)
        if chat:
            chat_ids = tuple(str(failure["notice_id"]) for failure in chat)
            notices += (Notice(self.chat, chat_ids, CHAT_FIGURES.text, chat),)
        return Closing("respond", notices)

    async def accept(self, run: RunView) -> None:
        controller = self.controller
        if controller.figures_delivered:
            await threaded(
                controller.figure_notices.bound, controller.project, controller.session,
                controller.run, controller.figures_delivered,
            )  # fmt: skip
        if not controller.delivered:
            return
        scope = controller.project, controller.session
        await threaded(controller.notice_store.bound, *scope, controller.run, controller.delivered)
        if self.result is not None:
            self.result["counts"] = await threaded(controller.notice_store.counts, *scope)

    def summary(self) -> object | None:
        return self.result

    async def acknowledge(self, record: RunRecord) -> None:
        if ids := record.delivered.get(self.name):
            await asyncio.to_thread(self._acknowledge, record, ids)
        if ids := record.delivered.get(self.figure):
            await asyncio.to_thread(self._acknowledge_figures, record, ids)

    def _acknowledge_figures(self, record: RunRecord, ids: list[str]) -> None:
        documents = self.controller.store.documents
        store = DocumentStore(documents.path, producer=documents.producer)
        try:
            FigureNotices(ReviewStore(store)).acknowledge(
                record.context.project_id,
                record.context.session_id,
                record.run_id,
                ids,
                finalize=record.failure is None,
            )
        finally:
            store.close()

    def _acknowledge(self, record: RunRecord, ids: list[str]) -> None:
        documents = self.controller.store.documents
        store = DocumentStore(documents.path, producer=documents.producer)
        try:
            MathNotices(ReviewStore(store)).acknowledge(
                record.context.project_id,
                record.context.session_id,
                record.run_id,
                ids,
                finalize=record.failure is None,
            )
        finally:
            store.close()
