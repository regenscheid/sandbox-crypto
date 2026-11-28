# SPDX-License-Identifier: MIT
"""The capture leases the worker holds, reported for the operator's alert
(``contracts/slots.py``; docs/KUBERNETES-BUNDLE.md, "Alert rules").

Every ``interval`` the worker logs ``event: scarce_slot_held`` with ``kind:
capture_lease`` while it holds any: how many, how many are ``held`` (their host work
drained, their guest cleanup unknown, reported as ``orphaned``), and the oldest's age
and publication. A lease older than ``HELD_SECONDS`` is logged at warning, and the
bundle's alert fires on it; ``captures`` lists them, and ``captures --clear`` forgets
one on the operator's word with the worker stopped.
"""

from __future__ import annotations

import logging
import sqlite3

from sandbox_science.contracts import Clock
from sandbox_science.contracts.slots import HELD_SECONDS, REPORT_SECONDS, SLOT_EVENT, held_record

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
        leases = self.store.capture_leases()
        held = [
            (lease.publication_id, lease.reserved_at, lease.phase == "held") for lease in leases
        ]
        return held_record("capture_lease", held, self.clock.now())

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
