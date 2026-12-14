# SPDX-License-Identifier: MIT
"""VM-owned bounded root admission and explicit recovery branch scheduling."""

import asyncio
import logging
from collections.abc import Callable
from typing import Final

from pydantic import JsonValue, TypeAdapter

from sandbox_science.contracts import Clock, wait_or_sleep
from sandbox_science.orchestrator.looks import Looks

from .transport import Capability, Channel, TransportError
from .wire import Queue, ResumeBranch, ResumeReady, Waiting, payload, typed

_log = logging.getLogger(__name__)

POLL_SECONDS: Final = 2.0
"""The wait between two polls that went through."""
REQUEST_SECONDS: Final = 30.0
"""How long the runtime waits for control's answer to a poll's request; past it, the
answer is ``unavailable``, its outcome unknown. A run that control admitted all the same
is control's to run, and a Resume's branches are offered again (``selection``)."""
RETRIED: Final = frozenset({"unavailable", "internal"})
"""The answers of control after which a poll is made again (RS-3b): its store's trouble,
a request whose outcome is unknown, or a failure of control's own."""


class Scheduling:
    def __init__(
        self,
        channel: Channel,
        projects: frozenset[str],
        capacity: Callable[[], bool],
        *,
        timeout: float = REQUEST_SECONDS,
    ) -> None:
        self.channel, self.projects, self.capacity = channel, projects, capacity
        self.timeout = timeout
        """How long each of a poll's requests waits for its answer (``REQUEST_SECONDS``)."""
        self.active: dict[tuple[str, str, str, str], asyncio.Task[JsonValue]] = {}

    async def serve(self, ended: asyncio.Event, clock: Clock, looks: Looks) -> None:
        """Poll every 2 s until the connection has ``ended``. A poll that control answers
        ``unavailable`` or ``internal`` while the connection lives is made again, as the
        run service's failed looks are (RS-3a, RS-3b): after 1 s, the wait doubling up to
        60 s. Once polls have failed for 600 s in a row, the last error ends the runtime,
        as any other error does at once."""
        while not ended.is_set():
            try:
                await self.poll()
            except TransportError as error:
                if error.kind not in RETRIED or ended.is_set() or self.channel.closed:
                    raise
                failing, wait = looks.failed(error)
                since = failing.since.isoformat()
                if wait is None:
                    _log.error(
                        "the runtime's polls of control have failed for %.0f s, %d in a row "
                        "since %s, the last %s: it stops",
                        clock.monotonic() - failing.began, failing.failures, since,
                        failing.error,
                    )  # fmt: skip
                    raise
                _log.warning(
                    "a poll of control failed (%s: %s), %d in a row since %s; it polls again "
                    "in %g s, its runs going on",
                    failing.error, error, failing.failures, since, wait,
                )  # fmt: skip
                await wait_or_sleep(clock, ended, wait)
                continue
            if (failing := looks.went_through()) is not None:
                _log.info(
                    "the runtime's polls of control work again, after %d failures since %s",
                    failing.failures, failing.since.isoformat(),
                )  # fmt: skip
            await wait_or_sleep(clock, ended, POLL_SECONDS)

    async def poll(self) -> None:
        for key, task in tuple(self.active.items()):
            if task.done():
                self.active.pop(key)
                TypeAdapter(bool).validate_python(await task)
        queue = typed(
            Queue, await self.channel.request(Capability.QUEUE, None, timeout=self.timeout)
        )
        for entry in queue.entries:
            if entry.project not in self.projects:
                raise TransportError("denied", "control returned work outside its scope")
            if not self.capacity():
                break
            await self.channel.request(Capability.ADMIT, payload(entry), timeout=self.timeout)
            if entry.request is not None:
                await self.resume(entry)

    async def resume(self, entry: Waiting) -> None:
        request = entry.request
        if request is None:
            raise TransportError("invalid_request", "Resume scheduling requires a request")
        ready = typed(
            ResumeReady,
            await self.channel.request(
                Capability.RESUME_NEXT, payload(entry), timeout=self.timeout
            ),
        )
        for work in ready.work:
            key = entry.project, entry.session, request, work
            if key in self.active:
                continue
            if len(self.active) >= 16 or not self.capacity():
                break
            branch = ResumeBranch(
                project=entry.project, session=entry.session, request=request, work=work
            )
            self.active[key] = asyncio.create_task(
                self.channel.request(Capability.RESUME_BRANCH, payload(branch), timeout=None),
                name="confined recovery branch " + work,
            )

    async def close(self) -> None:
        for task in self.active.values():
            task.cancel()
        await asyncio.gather(*self.active.values(), return_exceptions=True)
        self.active.clear()
