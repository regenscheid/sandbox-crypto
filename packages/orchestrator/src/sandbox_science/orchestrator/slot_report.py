# SPDX-License-Identifier: MIT
"""The transfer reservations the control store holds, reported for the operator's alert
(``contracts/slots.py``; docs/KUBERNETES-BUNDLE.md, "Alert rules").

Every ``interval`` the control service logs ``event: scarce_slot_held`` for each kind of
reservation it holds any of, ``artifact_transfer`` and ``upload_transfer``: how many
take a slot, how many of those are stale, how many are orphaned, and the age and
identity of the oldest stale one and of the oldest live one. A publication's reservation
is stale once the run that held its session's lease is gone (``stale_transfer``), an
upload's once it is held longer than ``HELD_SECONDS``, the upload request's bound. A
stale one older than that is logged at warning, and the bundle's alert fires on it; so
is a live one held past ``LIVE_HELD_SECONDS``, longer than any transfer's deadline, whose
run may be hung. The operator's ``sandbox-science-artifacts transfers`` lists and
releases them.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.contracts.slots import (
    HELD_SECONDS,
    LIVE_HELD_SECONDS,
    REPORT_SECONDS,
    SLOT_EVENT,
    Held,
    held_record,
)

from .artifacts import stale_transfer
from .control import ControlError, ControlStore

_log = logging.getLogger(__name__)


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
        with self.control.read() as tx:
            db = tx.sql
            transfers = [
                Held(
                    identity,
                    created,
                    state == "active"
                    and stale_transfer(db, project, actor, holder, operation, created, now),
                    state == "orphaned",
                )
                for identity, project, actor, holder, operation, created, state in db.execute(
                    "SELECT identity,project,actor,holder,operation,created_at,state "
                    "FROM artifact_transfers"
                ).fetchall()
            ]
            uploads = [
                Held(
                    identity, created, state == "active" and _old(created, now), state == "orphaned"
                )
                for identity, created, state in db.execute(
                    "SELECT identity,created_at,state FROM user_upload_transfers"
                ).fetchall()
            ]
        found = (
            held_record("artifact_transfer", transfers, now),
            held_record("upload_transfer", uploads, now),
        )
        return [record for record in found if record is not None]

    async def run_once(self) -> list[dict[str, str | int]]:
        """Log the records once; a store that cannot be read is logged as an error."""
        try:
            found = await asyncio.to_thread(self.records)
        except (ControlError, sqlite3.Error) as error:
            _log.error("could not read the held transfer reservations: %s", error)
            return []
        for record in found:
            stale = (
                int(record["oldest_seconds"]) >= HELD_SECONDS
                or int(record["oldest_live_seconds"]) >= LIVE_HELD_SECONDS
            )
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


def _old(created: str, now: datetime) -> bool:
    """Whether a reservation made at ``created`` is older than ``HELD_SECONDS``."""
    try:
        return (now - datetime.fromisoformat(created)).total_seconds() >= HELD_SECONDS
    except ValueError:
        return True
