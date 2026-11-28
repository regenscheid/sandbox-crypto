# SPDX-License-Identifier: MIT
"""The capture leases the worker holds, reported for the operator's alert
(``contracts/slots.py``; docs/KUBERNETES-BUNDLE.md, "Alert rules").

Every ``interval`` the worker logs ``event: scarce_slot_held`` with ``kind:
capture_lease`` while it holds any: how many, how many are stale (``held``, their host
work drained and their guest cleanup unknown, or older than ``HELD_SECONDS``, longer
than a capture may take), and the oldest stale one's age and publication. A lease holds
its slot until it goes, so none is reported as orphaned. A stale one older than
``HELD_SECONDS`` is logged at warning, and the bundle's alert fires on it; ``captures``
lists them, and ``captures --clear`` forgets one on the operator's word with the worker
stopped.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime

from sandbox_science.contracts import Clock
from sandbox_science.contracts.slots import (
    HELD_SECONDS,
    REPORT_SECONDS,
    SLOT_EVENT,
    Held,
    held_record,
)

from .store import Store

_log = logging.getLogger(__name__)


class LeaseReport:
    """Reads the capture leases from ``store`` and logs a record while any are held."""

    def __init__(self, store: Store, *, clock: Clock, interval: float = REPORT_SECONDS) -> None:
        if interval <= 0:
            raise ValueError("the report interval is positive")
        self.store, self.clock, self.interval = store, clock, interval

    def record(self) -> dict[str, str | int] | None:
        """The record of the leases held now; ``None`` when none is."""
        now = self.clock.now()
        held = [
            Held(
                lease.publication_id,
                lease.reserved_at,
                lease.phase == "held" or _old(lease.reserved_at, now),
            )
            for lease in self.store.capture_leases()
        ]
        return held_record("capture_lease", held, now)

    def report(self) -> dict[str, str | int] | None:
        """Log the record once; a store that cannot be read is logged as an error."""
        try:
            found = self.record()
        except (ValueError, sqlite3.Error) as error:
            _log.error("could not read the capture leases: %s", type(error).__name__)
            return None
        if found is not None:
            stale = int(found["oldest_seconds"]) >= HELD_SECONDS
            _log.log(
                logging.WARNING if stale else logging.INFO,
                "%s capture leases held, the oldest (%s) for %s s",
                found["held"],
                found["oldest"],
                found["oldest_seconds"],
                extra={"event": SLOT_EVENT, **found},
            )
        return found

    async def run(self) -> None:
        """Report at once, then every ``interval``, until cancelled."""
        while True:
            self.report()
            await self.clock.sleep(self.interval)


def _old(reserved_at: str, now: datetime) -> bool:
    """Whether a lease reserved at ``reserved_at`` is older than ``HELD_SECONDS``."""
    try:
        return (now - datetime.fromisoformat(reserved_at)).total_seconds() >= HELD_SECONDS
    except ValueError:
        return True
