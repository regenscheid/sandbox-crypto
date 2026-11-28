# SPDX-License-Identifier: MIT
"""The transfer reservations the control store holds, reported for the operator's alert
(``contracts/slots.py``; docs/KUBERNETES-BUNDLE.md, "Alert rules").

Every ``interval`` the control service logs ``event: scarce_slot_held`` for each kind of
reservation it holds any of, ``artifact_transfer`` and ``upload_transfer``: how many,
how many of them are orphaned, and the oldest's age and identity. A reservation older
than ``HELD_SECONDS`` is logged at warning, and the bundle's alert fires on it; the
operator's ``sandbox-science-artifacts transfers`` lists and releases them.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Final

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.contracts.slots import (
    HELD_SECONDS,
    REPORT_SECONDS,
    SLOT_EVENT,
    SlotKind,
    held_record,
)

from .control import ControlError, ControlStore

_log = logging.getLogger(__name__)

_KINDS: Final[tuple[tuple[SlotKind, str], ...]] = (
    ("artifact_transfer", "artifact_transfers"),
    ("upload_transfer", "user_upload_transfers"),
)
"""Each kind of reservation, and its table."""


class SlotReport:
    """Reads the reservations from ``control`` and logs a record of each kind held."""

    def __init__(
        self,
        control: ControlStore,
        *,
        interval: float = REPORT_SECONDS,
        clock: Clock = SYSTEM_CLOCK,
    ) -> None:
        if interval <= 0:
            raise ValueError("the report interval is positive")
        self.control, self.interval, self.clock = control, interval, clock

    def records(self) -> list[dict[str, str | int]]:
        """One record of each kind of reservation the store holds any of."""
        if self.control.missing:
            return []
        now = self.clock.now()
        found: list[dict[str, str | int]] = []
        with self.control.read() as tx:
            for kind, table in _KINDS:
                rows = tx.sql.execute(
                    f"SELECT identity,created_at,state='orphaned' FROM {table}"  # noqa: S608 - fixed names
                ).fetchall()
                held = [(str(i), str(at), bool(orphaned)) for i, at, orphaned in rows]
                if (record := held_record(kind, held, now)) is not None:
                    found.append(record)
        return found

    async def run_once(self) -> list[dict[str, str | int]]:
        """Log the records once; a store that cannot be read is logged as an error."""
        try:
            found = await asyncio.to_thread(self.records)
        except ControlError as error:
            _log.error("could not read the held transfer reservations: %s", error.message)
            return []
        for record in found:
            stale = int(record["oldest_seconds"]) >= HELD_SECONDS
            _log.log(
                logging.WARNING if stale else logging.INFO,
                "%s %s reservations held, the oldest (%s) for %s s",
                record["held"],
                record["kind"],
                record["oldest"],
                record["oldest_seconds"],
                extra={"event": SLOT_EVENT, **record},
            )
        return found

    async def run(self, stop: asyncio.Event) -> None:
        """Report at once, then every ``interval``, until ``stop`` is set."""
        while not stop.is_set():
            await self.run_once()
            if await wait_or_sleep(self.clock, stop, self.interval):
                return
