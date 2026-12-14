# SPDX-License-Identifier: MIT
"""Control's side of the runtime's polls (run-service spec RS-3b).

Every 2 s the runtime polls control's queue, admits what it lists and asks for a Resume's
ready branches, which it then dispatches. The queue's look is the run service's look
(RS-3a): the store's trouble is answered ``unavailable``, after which the runtime polls
again. One poll's handling runs at a time for the runtime's connection, so that a poll
the runtime made again after its own wait for an answer ran out waits for the one still
handled instead of overlapping it, for as long as the runtime waits for an answer at
most; after that it is answered ``unavailable`` too.

What a poll claims stays claimed whether or not its answer reaches the runtime. A run
an admission claimed is control's to run: its loop reaches the runtime as control's own
``run`` request, and the next poll no longer lists its session. Asking for a Resume's
next branches claims none, so the next poll is offered them again; a branch is claimed
only as it runs, by its own request, which waits for as long as its work does.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Iterable
from contextlib import asynccontextmanager
from typing import Final

from pydantic import JsonValue

from sandbox_science.orchestrator.control.errors import store_trouble
from sandbox_science.orchestrator.looks import described
from sandbox_science.orchestrator.service import RunService

from .scheduling import REQUEST_SECONDS
from .transport import Capability, TransportError
from .wire import Queue, ResumeBranch, ResumeReady, Waiting, payload, typed

_log = logging.getLogger(__name__)

SELECTION: Final = frozenset(
    {Capability.QUEUE, Capability.ADMIT, Capability.RESUME_NEXT, Capability.RESUME_BRANCH}
)
"""The capabilities of the runtime's polls, and of the branches they dispatch."""
POLL_WAIT: Final = REQUEST_SECONDS
"""Seconds a poll waits for the one still handled: the runtime's own wait for an answer
(``Scheduling``), past which it waits for this one no longer either."""
STORE_BUSY: Final = "the control store is busy: poll again"
"""What control answers, ``unavailable``, to a poll its store's trouble failed."""
BEHIND: Final = "the poll before this one is still being handled: poll again"
"""What control answers, ``unavailable``, to a poll that waited for its turn too long."""


@asynccontextmanager
async def store_unavailable(service: RunService, *, look: bool = False) -> AsyncGenerator[None]:
    """The control store's trouble (``store_trouble``) as ``unavailable``, after which the
    runtime polls again; any other failure goes on, to be answered ``internal``. A
    ``look``, the queue's, is counted as the run service's (``RunService.health``)."""
    try:
        yield
    except TransportError:
        raise
    except Exception as error:
        failing = service.looks.failed(error)[0] if look else None
        if not store_trouble(error):
            raise
        if failing is not None:
            _log.warning(
                "a look of the run service failed (%s: %s), %d in a row since %s; the runtime "
                "polls again, its runs going on",
                failing.error, error, failing.failures, failing.since.isoformat(),
            )  # fmt: skip
        else:
            _log.warning("a poll met the control store's trouble (%s: %s)", described(error), error)
        raise TransportError("unavailable", STORE_BUSY) from None
    if look and (failing := service.looks.went_through()) is not None:
        _log.info(
            "the run service's looks work again, after %d failures since %s",
            failing.failures, failing.since.isoformat(),
        )  # fmt: skip


class Selection:
    """The runtime's polls for one connection's run service, ``projects`` its scope, one
    poll's handling at a time."""

    def __init__(self, service: RunService, projects: Iterable[str]) -> None:
        self.service, self.projects = service, frozenset(projects)
        self.wait = POLL_WAIT
        """How long a poll waits for its turn (``POLL_WAIT``, read as the connection
        begins)."""
        self._turn = asyncio.Lock()

    async def handle(self, kind: Capability, value: JsonValue) -> JsonValue:
        """Answer one of the ``SELECTION`` capabilities."""
        if kind is Capability.QUEUE:
            return await self._queue(value)
        selected = typed(ResumeBranch if kind is Capability.RESUME_BRANCH else Waiting, value)
        if selected.project not in self.projects:
            raise TransportError("denied", "project is outside this capability")
        if kind is Capability.ADMIT:
            async with self.turn(), store_unavailable(self.service):
                return await self.service.start_selected(
                    selected.project, selected.session, request=selected.request
                )
        if selected.request is None:
            raise TransportError("invalid_request", "Resume requires its explicit request")
        if kind is Capability.RESUME_NEXT:
            async with self.turn(), store_unavailable(self.service):
                ready = await self.service.resume_next(
                    selected.project, selected.session, selected.request
                )
            return payload(ResumeReady(work=ready))
        if kind is not Capability.RESUME_BRANCH:
            raise TransportError("denied", "not a capability of the runtime's polls")
        # A branch takes no turn: it runs for as long as its work does.
        branch = typed(ResumeBranch, value)
        return await self.service.resume_branch(
            branch.project, branch.session, branch.request, branch.work
        )

    async def _queue(self, value: JsonValue) -> JsonValue:
        if value is not None:
            raise TransportError("invalid_request", "queue accepts no caller scope")
        # The runtime's poll is the service's look (RS-3a, RS-3b).
        async with self.turn(), store_unavailable(self.service, look=True):
            await self.service.maintenance_tick()
            waiting = [
                Waiting(project=project, session=session, request=request)
                for project, session, request in await self.service.waiting_resumes()
                if project in self.projects
            ]
            waiting.extend(
                Waiting(project=project, session=session)
                for project, session in await self.service.waiting_work()
                if project in self.projects
            )
        return payload(Queue(entries=tuple(waiting[:128]), more=len(waiting) > 128))

    @asynccontextmanager
    async def turn(self) -> AsyncGenerator[None]:
        """This poll's turn: once the poll still handled has ended, or, after ``wait``,
        ``unavailable``, so that a hung handler holds no later poll for longer than the
        runtime waits for its answer."""
        if self._turn.locked():
            _log.info("a poll waits for the one before it, still being handled")
        try:
            async with asyncio.timeout(self.wait):
                await self._turn.acquire()
        except TimeoutError:
            _log.warning(
                "a poll waited %g s for the one before it: answered unavailable", self.wait
            )
            raise TransportError("unavailable", BEHIND) from None
        try:
            yield
        finally:
            self._turn.release()
