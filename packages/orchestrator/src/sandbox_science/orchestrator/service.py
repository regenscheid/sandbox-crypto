# SPDX-License-Identifier: MIT
"""Durable scheduling and bookkeeping for GUI chat and explicit tree recovery.

The normal launcher delegates agent-loop execution to its separate OpenShell
runtime. This service renews authority, reconciles receipts and expired leases,
validates runtime-selected admissions, and owns cancellation/final cleanup.
Research code executes through scoped worker capabilities.

Fresh chat and unoffered annotations can start new work within current budgets.
Original offered input stays attached to unfinished work: neither restart, a retry
delay nor fresh chat permits fresh paid replay. Explicit Resume reconciles the selected
work tree and reuses its original grants and effect identities.

A research_state context stop retains a consolidation hold. Fresh input can ask
for help consolidating decisions; a confirmed decision change clears that
prerequisite, while unfinished work still requires explicit Resume. A replacement
service first observes the current decision set without treating restart as change.

Figure checks run independently and never hold up a research run.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import secrets
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

from pydantic import JsonValue

from sandbox_science.contracts import SYSTEM_CLOCK, Clock

from .aio import owned, threaded
from .chat import SOURCE, outage_of, salvage_of, session_lease
from .context.folding import FoldLifecycle
from .context.history import Archive, Folder
from .context.history.markers import Decided, current_decisions
from .context.history.receipts import Receipts
from .continuity.auto_continuation import AutoContinuation
from .continuity.auto_recovery import AutoRecovery, interruption, mark_transient
from .continuity.outage import UNAVAILABLE, unavailable_of
from .continuity.records import WorkRecords
from .continuity.recovery import Recovery
from .continuity.transient import Transient
from .control import ControlError
from .control.errors import BUSY, LAPSED
from .delegation.records import DelegationRecords
from .documents.annotations import Annotations
from .documents.tool import REQUESTS_TASK, WorkRequests
from .figurechecks import FigureChecks
from .harness import Harness, RunRequest, admit, save
from .hooks import TurnHook
from .ledger import Ledger
from .looks import LOOK_FAILING_MAX, LOOK_RETRY, LOOK_RETRY_MAX, Looks
from .model import GATEWAY_BUDGET
from .projects import ProjectError, run_name
from .questions import INTERRUPTED, Questions
from .runstate import RESEARCH_STATE, RunState, head_and_tail
from .tools import ToolOutcome

_log = logging.getLogger(__name__)

MAX_ACTIVE_ROOTS: Final = 4
POLL_SECONDS: Final = 1.0
"""The percent of the project's daily MAIN budget one run may use, by default (RS-6a)."""
BEAT_SECONDS: Final = 10.0
AUTO_RECOVERY_SECONDS: Final = 10.0
RETRY_SECONDS: Final = 30.0
MAX_WAIT: Final = 900.0
"""The longest wait between a session's failing runs."""
MAX_FAILURES: Final = 5
"""Failed runs in a row after which a session's messages are held."""


class LogSink:
    """A run's progress, to the service's log; the GUI reads the run's events."""

    def note(self, text: str) -> None:
        _log.info("%s", text)

    def error(self, text: str) -> None:
        _log.warning("%s", text)

    async def tool(self, name: str, arguments: str, outcome: ToolOutcome) -> None:
        return None


@dataclass
class _Active:
    task: asyncio.Task[None] | None = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    run: str | None = None
    """The run's name, once it is admitted."""
    phase: Literal["starting", "running", "saving"] = "starting"
    """Only a ``running`` run is cancelled: never its saving and acknowledgements."""
    message_ids: list[str] = field(default_factory=list[str])
    request_ids: list[str] = field(default_factory=list[str])
    """The work requests that waited when the run began."""
    recovery: Recovery | None = None
    consolidate: bool = False
    """A consolidation run, for a message written after a ``research_state`` stop."""


class RunService:
    """Runs a harness's sessions for the GUI. The harness needs its stores."""

    def __init__(
        self,
        harness: Harness,
        *,
        poll: float = POLL_SECONDS,
        retry: float = RETRY_SECONDS,
        clock: Clock = SYSTEM_CLOCK,
        look_retry: float = LOOK_RETRY,
        look_retry_max: float = LOOK_RETRY_MAX,
        failing_max: float = LOOK_FAILING_MAX,
    ) -> None:
        if harness.stores is None:
            raise ValueError("the run service needs the state directory's stores")
        self.harness, self.stores = harness, harness.stores
        self.poll, self.retry, self.clock = poll, retry, clock
        self.looks = Looks(
            clock, retry=look_retry, retry_max=look_retry_max, failing_max=failing_max
        )
        """Its looks failing in a row, if they are (RS-3a): ``serve``'s, or in the confined
        deployment the runtime's polls, which control counts; what ``health`` says."""
        self.runs: RunState = harness.stores.runs
        self.active: dict[tuple[str, str], _Active] = {}
        self.waiting_until: dict[tuple[str, str], float] = {}
        self.failures: dict[tuple[str, str], int] = {}
        self.annotations = Annotations(harness.stores.documents)
        self.delegations = DelegationRecords(harness.stores.documents, clock=clock)
        self.questions = Questions(harness.stores.documents, clock=clock)
        self.held: dict[tuple[str, str], set[str]] = {}
        """Work requests that start no run, as held messages do not (RS-9, RS-11, RS-12):
        the session's next run is offered them with the others."""
        self.holder = secrets.token_hex(16)
        self._beaten = -BEAT_SECONDS
        self._auto_checked = -AUTO_RECOVERY_SECONDS
        self._auto_after = ("", "", "")
        self._continue_after = ("", "", "")
        self.auto_recovery = AutoRecovery(
            harness.stores.projects.control,
            clock=clock,
            interrupted=harness.settings.recover_interrupted,
        )
        self.auto_continuation = AutoContinuation(
            harness.stores.projects.control, harness.stores.documents, self.runs
        )
        self.ledger = Ledger(harness.stores.documents)
        assert harness.figures is not None  # noqa: S101 - a harness with stores has them
        self.figures: FigureChecks = harness.figures
        """The harness's figure checks, with its figure checker, which the service drains
        at each look and the runs' closings drain for their projects (FG-22)."""
        self.local_branches: set[asyncio.Task[bool]] = set()
        self.checking: asyncio.Task[int] | None = None
        """The figure checks running, which the next look does not start again."""
        self.lost: Transient | None = None
        """Set before ``close`` when the service ends because its runtime or worker was
        lost rather than shut down: the interrupted trees are then retried (D100)."""
        self.unwound: dict[tuple[str, str], str] = {}
        """Each session's run that its own task ended with no Stop, as the service ends or
        its runtime's connection closes under it: a run ``interrupted``, or a Resume whose
        branches ended unfinished. ``close`` records its loss with the other runs' when
        the service ends for a loss (``lost``), even once a look let go of its task."""
        self.marks: dict[tuple[str, str], tuple[tuple[int, int], tuple[Decided, ...]]] = {}
        """When each session's messages were held for its research state: the ledger's
        mark, and the session's current decisions, whose change queues again those that
        no research work was offered (``RunState.lift``)."""

    async def serve(self) -> None:
        """Run until cancelled. The runs in progress then end ``interrupted``.

        A look that fails is tried again after a wait that grows with each failure in a
        row, the runs in progress going on meanwhile; only once looks have failed for
        ``failing_max`` does the service end. When that is the control store's trouble,
        the runs' interruption is a transient loss (``persistence``), so that automatic
        recovery retries their trees once the store is back (D100). The service's start
        is its first look: a store that is busy as it starts holds it up, as later."""
        backfilled = False
        try:
            while True:
                try:
                    if not backfilled:
                        # Texts saved before figure checks were built are checked once now.
                        await threaded(self.figures.backfill)
                        backfilled = True
                    await self.tick()
                except Exception as error:  # a cancel is a shutdown: it goes on
                    wait = self._failed(error)
                else:
                    self._looked()
                    wait = self.poll
                await self.clock.sleep(wait)
        finally:
            await self.close()

    def _failed(self, error: Exception) -> float:
        """Count a look that failed and log it: the wait before the next. Raises ``error``
        once looks have failed for ``failing_max``, a store's trouble set as the loss."""
        failing, wait = self.looks.failed(error)
        since = failing.since.isoformat()
        if wait is None:
            _log.error(
                "the run service's looks have failed for %.0f s, %d in a row since %s, the "
                "last %s: it stops",
                self.clock.monotonic() - failing.began, failing.failures, since, failing.error,
            )  # fmt: skip
            if failing.store:
                self.lost = "persistence"
            raise error
        _log.warning(
            "a look of the run service failed (%s: %s), %d in a row since %s; it looks "
            "again in %g s, its runs going on",
            failing.error, error, failing.failures, since, wait,
            exc_info=None if failing.store else error,
        )  # fmt: skip
        return wait

    def _looked(self) -> None:
        """A look went through: any failures in a row are over."""
        failing = self.looks.went_through()
        if failing is not None:
            _log.info(
                "the run service's looks work again, after %d failures since %s",
                failing.failures, failing.since.isoformat(),
            )  # fmt: skip

    def health(self) -> dict[str, JsonValue]:
        """How the service's looks go, for its status (RS-3a): ``failing``, since when, how
        many in a row and the last one's error, so that an operator sees a store's trouble
        before the runs it holds up do."""
        return self.looks.health()

    async def close(self) -> None:
        """Join admitted work and reconcile inputs before another runtime may select it."""
        await owned(self._close())

    async def _close(self) -> None:
        tasks: list[asyncio.Task[object]] = [*self.local_branches]
        if self.checking is not None:
            tasks.append(self.checking)
        active = tuple(self.active.items())
        tasks.extend(value.task for _, value in active if value.task is not None)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        ended = {key: value.run for key, value in active if value.run is not None}
        for (project, session), run in ended.items():
            try:
                await self._ended(project, session, run)
            except Exception:  # as on a store still in trouble: the others go on
                _log.exception("run %s of session %s was not ended here", run, session)
        if self.lost is not None:
            # Each run that ended with the service was lost with it: one its close ended,
            # and one its own task ended as it went, which a look may have let go of first.
            for (project, session), run in {**self.unwound, **ended}.items():
                try:
                    await threaded(
                        mark_transient,
                        self.stores.projects.control,
                        project,
                        session,
                        run,
                        self.lost,
                        clock=self.clock,
                    )
                except Exception:  # cleanup of the other runs must go on
                    _log.exception("the %s of run %s was not recorded", self.lost, run)
        self.active.clear()
        self.unwound.clear()
        self.local_branches.clear()

    async def tick(self) -> None:
        """One local-service cycle; confined runtimes select work through capabilities."""
        await self.maintenance_tick()
        for project, session, request in await self.waiting_resumes():
            await self.start_selected(project, session, request=request)
            for work in await self.resume_next(project, session, request):
                task = asyncio.create_task(self.resume_branch(project, session, request, work))
                self.local_branches.add(task)
                task.add_done_callback(self.local_branches.discard)
        for project, session in await self.waiting_work():
            await self.start_selected(project, session)

    async def maintenance_tick(self) -> None:
        """Renew/reconcile existing authority without selecting or admitting new roots."""
        now = self.clock.monotonic()
        if now - self._beaten >= BEAT_SECONDS:
            await threaded(self.runs.beat, self.holder)
            self._beaten = now
        if self.checking is None or self.checking.done():
            ended = self.checking
            if ended is not None and not ended.cancelled() and ended.exception() is not None:
                _log.warning("figure checks failed: %r", ended.exception())
            self.checking = asyncio.create_task(self.figures.drain())
        for dead in await threaded(self.runs.dead):
            mine = self.active.get((dead.project, dead.session))
            if mine is not None and mine.run == dead.run:
                continue  # alive: its renewals lag, as after a suspend
            if await threaded(self.runs.reap, dead):
                _log.warning("run %s of session %s was interrupted", dead.run, dead.session)
                await self._ended(dead.project, dead.session, dead.run)
        for _, session, question in await threaded(self.questions.close_orphans):
            _log.warning("question %s of session %s had no run: closed", question, session)
        for key, active in list(self.active.items()):
            if active.task is not None and active.task.done():
                del self.active[key]
            elif (
                active.phase == "running"
                and not active.stop.is_set()
                and active.run is not None
                and await threaded(self.runs.cancelled, *key, active.run)
                and active.phase == "running"  # still, after the read
            ):
                active.stop.set()
                if active.task is not None:
                    active.task.cancel()
        for key in await threaded(self.runs.held_for, RESEARCH_STATE):
            if key not in self.active:
                await self._consolidated(*key)
        if now - self._auto_checked >= AUTO_RECOVERY_SECONDS:
            self._auto_checked = now
            await self.auto_recovery_tick()
            await self.auto_continuation_tick()
            await self.cost_notice_tick()
            await self.consumed_tick()

    async def auto_recovery_tick(self) -> None:
        """Offer bounded transient-failure recovery (D100); dispatch keeps its normal gates."""
        page = await threaded(self.auto_recovery.candidates, after=self._auto_after)
        self._auto_after = page[-1] if len(page) == 100 else ("", "", "")
        for project, session, root in page:
            if (project, session) in self.active:
                continue
            request = await threaded(self.auto_recovery.queue, project, session, root)
            if request is not None:
                _log.info(
                    "session %s queued automatic Resume %s for a transient failure",
                    session,
                    request,
                )

    async def consumed_tick(self) -> None:
        """Deliver held input a model response consumed (RS-9), in a session with nothing
        queued, whose next look would have done it: the chat reads such input as answered,
        and never writes to deliver it."""
        for project, session in await threaded(self.runs.consumed_held):
            await threaded(self.runs.reconcile_inputs, project, session)
        for project, session in await threaded(self.annotations.consumed):
            await threaded(self.annotations.reconcile_receipts, project, session)

    async def cost_notice_tick(self) -> None:
        """Record each project's newly crossed cost notice (D102); a notice stops nothing."""
        for project in await threaded(self.runs.noticed_projects):
            await threaded(self.runs.note_cost_crossings, project)

    async def auto_continuation_tick(self) -> None:
        """Queue one next root for an answered checkpoint with an active plan."""
        page = await threaded(self.auto_continuation.candidates, after=self._continue_after)
        self._continue_after = page[-1] if len(page) == 100 else ("", "", "")
        for project, session, root in page:
            if (project, session) in self.active:
                continue
            try:
                message = await threaded(self.auto_continuation.queue, project, session, root)
            except ControlError as error:
                _log.warning("plan continuation for session %s was not queued: %s", session, error)
                continue
            if message is not None:
                _log.info("session %s queued plan continuation %s", session, message)

    async def waiting_work(self) -> tuple[tuple[str, str], ...]:
        """Enumerate eligible work without admitting or starting an agent loop. A session
        whose research waits for the model service starts no fresh run: what the user
        writes meanwhile waits for the Resume that continues that research, whose
        continuation answers it with the rest, oldest first (D100)."""
        # A request the user sent again starts a run by itself, as a new one does, whatever
        # an earlier run's end held of it here.
        released = await threaded(self.annotations.released)
        for held in self.held.values():
            held.difference_update(released)
        waiting = set(await threaded(self.runs.waiting))
        for project, session, request in await threaded(self.annotations.waiting):
            if request not in self.held.get((project, session), ()):
                waiting.add((project, session))
        for project, session in waiting:
            await threaded(self.runs.reconcile_inputs, project, session)
            await threaded(self.annotations.reconcile_receipts, project, session)
        eligible = set(await threaded(self.runs.waiting))
        eligible.update(
            (p, s)
            for p, s, request in await threaded(self.annotations.waiting)
            if request not in self.held.get((p, s), ())
        )
        now = self.clock.monotonic()
        return tuple(
            [
                key
                for key in sorted(waiting & eligible)
                if key not in self.active
                and self.waiting_until.get(key, now) <= now
                and not await threaded(self.runs.waits_for_model, *key)
            ]
        )

    async def waiting_resumes(self) -> tuple[tuple[str, str, str], ...]:
        queued = await threaded(WorkRecords(self.stores.projects.control).queued)
        waiting = {(p, s, q) for p, s, q, _ in queued if (p, s) not in self.active}
        waiting.update(
            (p, s, active.recovery.request)
            for (p, s), active in self.active.items()
            if active.recovery is not None
        )
        return tuple(sorted(waiting))

    async def resume_next(self, project: str, session: str, request: str) -> tuple[str, ...]:
        active = self.active.get((project, session))
        recovery = active.recovery if active else None
        return () if recovery is None or recovery.request != request else await recovery.next()

    async def resume_branch(self, project: str, session: str, request: str, work: str) -> bool:
        active = self.active.get((project, session))
        recovery = active.recovery if active else None
        if recovery is None or recovery.request != request:
            return False
        return await recovery.branch(work)

    async def start_selected(
        self, project: str, session: str, *, request: str | None = None
    ) -> bool:
        """Validate a runtime-selected queue entry and own its trusted bookkeeping.

        Selection grants nothing: recheck queue eligibility and the session lease.
        The configured harness loop runner owns actual agent-loop execution.
        """
        key = project, session
        await threaded(self.runs.reconcile_inputs, project, session)
        await threaded(self.annotations.reconcile_receipts, project, session)
        if request is not None:
            if (project, session, request) not in await self.waiting_resumes():
                return False
            if await threaded(self.runs.leased, *key):
                return False
            if key in self.active or len(self.active) >= MAX_ACTIVE_ROOTS:
                return False
            recovery = Recovery(self.harness, project, session, request)
            active = self.active[key] = _Active(
                recovery=recovery, run=recovery.run_name, phase="running"
            )
            self.unwound.pop(key, None)  # the session's next run: its last one is let go
            active.task = asyncio.create_task(self._run(*key, active))
            return True
        if any((p, s) == key for p, s, _ in await self.waiting_resumes()):
            return False
        if key not in await self.waiting_work():
            return False
        consolidate = False
        if key in self.marks:
            queued = await threaded(self.runs.messages, *key, state="queued")
            held = [m.message_id for m in queued if m.reason == RESEARCH_STATE]
            new = [m for m in queued if m.reason != RESEARCH_STATE]
            if held and not new:
                self.marks.pop(key)
            else:
                await threaded(self.runs.hold, *key, held, RESEARCH_STATE)
                self._hold(*key, await self._requests(*key))
                if not new:
                    return False
                consolidate = True
        if await threaded(self.runs.leased, *key):
            return False
        # No await separates this final active check from assignment. Concurrent
        # runtime admissions cannot create duplicate bookkeeping tasks here.
        if key in self.active or len(self.active) >= MAX_ACTIVE_ROOTS:
            return False
        active = self.active[key] = _Active(consolidate=consolidate)
        self.unwound.pop(key, None)  # the session's next run: its last one is let go
        active.task = asyncio.create_task(self._run(*key, active))
        return True

    async def _ended(self, project: str, session: str, run: str, *, hold: bool = True) -> None:
        """End a run whose holder is gone (RS-12): from its record if it was saved,
        otherwise as ``interrupted``, with the messages it was offered held, or, for a
        run that stopped itself (``hold`` false), left queued for the next run (RS-9).
        Its tree ends with it, and its open questions close, whatever fails before
        (PD-40, PD-23)."""
        works = WorkRecords(self.stores.projects.control)
        work = await threaded(works.for_run, project, session, run)
        cancelled = await threaded(self.runs.cancelled, project, session, run)
        if work is not None:
            await threaded(works.interrupt_run, project, session, run, stopped=cancelled)
        try:
            await self._root_ended(project, session, run, hold=hold)
        finally:
            try:
                for delegation_id, _ in await threaded(
                    self.delegations.abandon, project, session, parent=run
                ):
                    _log.warning("delegation %s of run %s was interrupted", delegation_id, run)
            finally:
                if cancelled or work is None or work.state in ("completed", "stopped"):
                    for question in await threaded(
                        self.questions.close,
                        project,
                        session,
                        run=run,
                        state="interrupted",
                        reason=INTERRUPTED,
                    ):
                        _log.warning("question %s of run %s was interrupted", question, run)

    async def _root_ended(self, project: str, session: str, run: str, *, hold: bool) -> None:
        runs = self.runs
        try:
            record = await threaded(self.stores.projects.run, project, session, run)
        except ProjectError:
            record = None
        # An assistant receipt is durable before final save. Recover it even when
        # the process died with no RunRecord, so consumed user messages stay consumed.
        receipts = Receipts(self.stores.projects.control, project, session, run)
        after = ""
        while page := await threaded(receipts.page, SOURCE, after=after):
            await threaded(runs.deliver, project, session, list(page), run)
            after = page[-1]
        after = ""
        while page := await threaded(receipts.page, WorkRequests.name, after=after):
            await threaded(
                self.annotations.acknowledge, project, session, run.partition("-")[2], list(page)
            )
            after = page[-1]
        await threaded(self.annotations.reconcile_receipts, project, session)
        stopped: dict[str, JsonValue]
        if record is not None:
            # It died after saving its record, before acknowledging it.
            if record.stored_history is None:
                await threaded(
                    runs.deliver, project, session, record.delivered.get(SOURCE, []), run
                )
            stopped = {
                "stopped": record.stopped,
                "failure": record.failure,
                "final_text": head_and_tail(record.final_text),
                "record": run,
                **outage_of(record),
                **salvage_of(record),
            }
        else:
            stopped = {
                "stopped": (
                    "cancelled"
                    if await threaded(runs.cancelled, project, session, run)
                    else "interrupted"
                ),
                "failure": None,
                "final_text": None,
                "record": None,
            }
            lost = await threaded(interruption, self.stores.projects.control, project, session, run)
            if lost is not None and stopped["stopped"] == "interrupted":
                # Why the run was interrupted, as its environment claim saw it: a worker
                # away past the outage window, which automatic recovery takes up once it
                # answers (D100), or a claim the worker ended. A user's stop wins.
                stopped["reason"] = lost.get("reason") or (
                    "worker_unreachable" if lost.get("kind") == "worker_loss" else None
                )
                stopped["detail"] = lost.get("why")
        if hold:
            offered = await threaded(runs.offered_to, project, session, run)
            await threaded(runs.hold, project, session, offered)
            # A run's name is its start time, a dash and its ID, which leased them.
            run_id = run.partition("-")[2]
            claimed = await threaded(self.annotations.claimed, project, session, run_id)
            self._hold(project, session, claimed)
        if not await threaded(runs.ended, project, session, run):
            await threaded(runs.append, project, session, run, "stopped", stopped)

    async def _run(self, project: str, session: str, active: _Active) -> None:
        key = project, session
        try:
            if active.recovery is None:
                failed = await self._started(project, session, active)
            else:
                failed = await active.recovery.run(LogSink(), active.stop)
                if failed and active.run is not None:
                    # Its branches ended unfinished, as when its runtime's connection closed
                    # under one: the service's close records its loss with the others', on
                    # a loss alone, whatever a look let go of meanwhile (``unwound``).
                    # Automatic recovery reads each branch's own cause, so a branch that
                    # failed of itself is not retried for it.
                    self.unwound[key] = active.run
        except asyncio.CancelledError:
            if not active.stop.is_set():
                # Interrupted with no Stop: the service ends, or its runtime's connection
                # closed under the run. Its own task ends it ``interrupted``, its offered
                # messages held (RS-16), whatever a look let go of meanwhile; the service's
                # close records its loss with the others' (``unwound``).
                if active.run is not None:
                    self.unwound[key] = active.run
                    try:
                        await owned(self._ended(project, session, active.run))
                    except Exception:  # as on a store still in trouble: it is interrupted
                        _log.exception(
                            "run %s of session %s was not ended here", active.run, session
                        )
                raise
            # Cancelled outside its loop: what it was offered waits for the user too.
            await threaded(self.runs.hold, project, session, active.message_ids)
            self._hold(project, session, active.request_ids)
            if active.run is not None:
                await self._ended(project, session, active.run)
            return
        except ControlError as error:
            if error.kind == BUSY:
                # Another run, or another service, took the session first.
                _log.info("session %s is busy: %s", session, error.message)
                self.waiting_until[key] = self.clock.monotonic() + self.retry
                return
            _log.warning("a run of session %s stopped: %s", session, error.message)
            failed = True
            if error.kind == LAPSED and active.run is not None:
                # The store refused its lease's renewals: a transient loss that automatic
                # recovery retries (D100), where a session another run took is not. The
                # mark comes first, so that the run's ``stopped`` event says why.
                try:
                    await threaded(
                        mark_transient,
                        self.stores.projects.control,
                        project,
                        session,
                        active.run,
                        "persistence",
                        clock=self.clock,
                        why=error.message,
                    )
                except Exception:  # the store may refuse this too: the run still ends
                    _log.exception("the persistence loss of run %s was not recorded", active.run)
        except Exception:
            _log.exception("a run of session %s could not run", session)
            failed = True
        if failed and active.run is not None:
            # A run that stopped without its record (a lost lease) still ends.
            await self._ended(project, session, active.run, hold=False)
        if not failed:
            self.failures.pop(key, None)
            return
        count = self.failures[key] = self.failures.get(key, 0) + 1
        if count >= MAX_FAILURES:
            _log.error("%d runs of session %s failed in a row: its messages wait", count, session)
            queued = await threaded(self.runs.messages, project, session, state="queued")
            ids = [message.message_id for message in queued]
            await threaded(self.runs.hold, project, session, ids, f"{count} runs failed in a row")
            self._hold(project, session, await self._requests(project, session))
            self.failures.pop(key)
            return
        wait = min(self.retry * 2 ** (count - 1), MAX_WAIT)
        self.waiting_until[key] = self.clock.monotonic() + wait

    async def _consolidated(self, project: str, session: str) -> None:
        """Observe the consolidation prerequisite, retaining holds across restart.

        A changed decision set clears that prerequisite, but durable work still
        requires explicit Resume. Read decisions only when the ledger mark moved.
        """
        key = project, session
        mark = await threaded(self.ledger.mark, project)
        seen = self.marks.get(key)
        if seen is not None and seen[0] == mark:
            return
        decided = await threaded(self._decided, project, session)
        if seen is None:
            self.marks[key] = (mark, decided)
            return  # Restart is not evidence that the prerequisite changed.
        if seen[1] == decided:
            self.marks[key] = (mark, decided)  # another change of the ledger
            return
        self.marks.pop(key, None)
        self.held.pop(key, None)
        # The changed prerequisite no longer calls for consolidation: what no research work
        # was offered is queued again. What durable work was offered, unfinished or
        # stopped, still waits for the user, held for that work alone.
        count = await threaded(self.runs.lift, project, session, RESEARCH_STATE)
        _log.info("session %s: %d messages queued again for its research state", session, count)

    def _decided(self, project: str, session: str) -> tuple[Decided, ...]:
        """The session's current decisions, as its fold records name them and the ledger
        holds them now."""
        return current_decisions(
            Archive(self.stores.projects.control), self.ledger, project, session
        )

    def _hold(self, project: str, session: str, requests: Iterable[str]) -> None:
        self.held.setdefault((project, session), set()).update(requests)

    async def _requests(self, project: str, session: str) -> list[str]:
        """The session's waiting work requests that may start a run."""
        found = await threaded(self.annotations.waiting, (project, session))
        held = self.held.get((project, session), set())
        return [request for _, _, request in found if request not in held]

    async def _started(self, project: str, session: str, active: _Active) -> bool:
        """Run the session's queued messages, or else its waiting work requests; whether
        the run failed."""
        runs, stores = self.runs, self.stores
        sink = LogSink()
        # The session runs where it was opened: in the project's environment, or its own.
        known = (await threaded(stores.projects.get, project)).sessions.get(session)
        dedicated = known is not None and known.dedicated
        if (
            known is not None
            and known.closed_at is not None
            and not await threaded(runs.messages, project, session, state="queued")
        ):
            # A comment does not reopen a closed session: it waits for the session's next run.
            self._hold(project, session, await self._requests(project, session))
            return False
        admitted = await admit(
            self.harness.client,
            stores.projects,
            RunRequest(project, session, "", dedicated=dedicated),
            sink,
            min_isolation_tier=self.harness.settings.min_isolation_tier,
        )
        active.run = name = run_name(admitted.started_at, admitted.run_id)
        async with session_lease(runs, admitted.context, name, clock=self.clock):
            # Select under the lease in one write: a late correction cannot be
            # combined with an already claimed synthetic plan continuation.
            selected = set(
                await threaded(self.auto_continuation.claim_queued, project, session, name)
            )
            queued = [
                message
                for message in await threaded(runs.messages, project, session, state="queued")
                if message.message_id in selected
            ]
            # A consolidation run is for the new messages alone: the requests wait.
            requests = [] if active.consolidate else await self._requests(project, session)
            if not queued and not requests:
                return False
            ids = active.message_ids = [message.message_id for message in queued]
            active.request_ids = requests
            # The run is offered every request that waits, held or not.
            self.held.pop((project, session), None)
            request = dataclasses.replace(
                admitted.request,
                task="\n\n".join(message.text for message in queued) if queued else REQUESTS_TASK,
                message_ids=tuple(ids),
                requests=not queued,
                consolidate=active.consolidate,
            )
            active.phase = "running"
            finished = await self.harness.start(
                dataclasses.replace(admitted, request=request), sink, stop=active.stop
            )
            active.phase = "saving"
            status = await save(
                finished.fields(),
                finished.status,
                finished.hooks,
                projects=stores.projects,
                error=sink.error,
            )
            if (said := unavailable_of(finished.transcript.summaries)) is not None:
                # The model service cannot be reached: nothing retries it, neither this
                # service's backoff nor automatic recovery, and what the run was offered
                # waits, once, for the user's Resume (D100, the owner's decision of
                # 2026-12-15).
                _log.warning(
                    "the model service is unavailable; session %s waits for Resume: %s",
                    session,
                    said,
                )
                offered = await threaded(runs.offered_to, project, session, name)
                await threaded(runs.hold, project, session, offered, UNAVAILABLE)
                self._hold(project, session, active.request_ids)
            if finished.transcript.stopped == GATEWAY_BUDGET:
                # Every call fails the same way until the gateway's budget is raised or
                # resets: what waits for the session waits that long (RS-6d).
                _log.warning("the model gateway's budget is spent; session %s waits", session)
                self.waiting_until[project, session] = self.clock.monotonic() + MAX_WAIT
            if finished.transcript.stopped == "context_limit" and any(
                isinstance(hook, FoldLifecycle)
                and isinstance(hook.engine, Folder)
                and hook.engine.stopped == RESEARCH_STATE
                for hook in finished.hooks
            ):
                # The next run would stop the same way: what waits, waits for a change of
                # the ledger or the user (CM-45).
                mark = await threaded(self.ledger.mark, project)
                self.marks[project, session] = (
                    mark,
                    await threaded(self._decided, project, session),
                )
                # UserMessages already held queued input before the stopped event.
                # Do not capture fresh chat arriving after that acknowledged stop.
                self._hold(project, session, [*active.request_ids, *unanswered(finished.hooks)])
            if finished.transcript.stopped == "cancelled":
                # What it was offered and did not answer waits for the user (RS-11).
                offered = await threaded(runs.offered_to, project, session, name)
                await threaded(runs.hold, project, session, offered)
                self._hold(project, session, [*active.request_ids, *unanswered(finished.hooks)])
        return finished.transcript.failure is not None or status == 1


def unanswered(hooks: Sequence[TurnHook]) -> set[str]:
    """The work requests a run was offered and no model call of it saw."""
    found: set[str] = set()
    for hook in hooks:
        if isinstance(hook, WorkRequests):
            found |= hook.unanswered()
    return found
