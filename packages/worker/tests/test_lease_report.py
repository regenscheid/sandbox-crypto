# SPDX-License-Identifier: MIT
"""How long each capture lease has held admission: the worker store's version 15, which
records when a lease was reserved, and the worker's reports of the leases it holds,
which the bundle's alert reads (contracts/slots.py)."""

from __future__ import annotations

import contextlib
import logging
import sqlite3
from pathlib import Path

import pytest

from sandbox_science.contracts import new_id
from sandbox_science.contracts.slots import HELD_SECONDS, SLOT_EVENT
from sandbox_science.testing import FakeClock
from sandbox_science.worker import schema
from sandbox_science.worker.lease_report import LeaseReport
from sandbox_science.worker.store import Store


def test_version_15_gives_a_lease_from_before_the_upgrades_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "worker.sqlite3"
    with monkeypatch.context() as old:
        old.setattr(schema, "MIGRATIONS", schema.MIGRATIONS[:-1])
        Store(path).close()
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute(
            "INSERT INTO artifact_capture_leases VALUES (?,?,?,?,?,?,?,?)",
            ("pub-" + "1" * 24, "env1", "", "", "active", 0, "", ""),
        )
    store = Store(path)
    try:
        (lease,) = store.capture_leases()
        assert lease.reserved_at
        fresh = store.reserve_capture(new_id("pub"), "env1", "2026-11-28T04:32:57+00:00")
        assert fresh.reserved_at == "2026-11-28T04:32:57+00:00"
        # A dispatch keeps the time it was reserved at.
        sent = store.dispatch_capture(fresh, "inc-" + "2" * 24, new_id("cap"))
        assert sent.reserved_at == fresh.reserved_at
        assert {lease.reserved_at for lease in store.capture_leases()} == {
            lease.reserved_at,
            fresh.reserved_at,
        }
    finally:
        store.close()


def test_the_report_names_the_oldest_lease_and_warns_past_the_bound(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    clock = FakeClock()
    store = Store(tmp_path / "worker.sqlite3")
    try:
        report = LeaseReport(store, clock=clock)
        assert report.report() is None  # nothing held, nothing logged
        first = store.reserve_capture(new_id("pub"), "env1", clock.now().isoformat())
        clock.advance(30)
        second = store.reserve_capture(new_id("pub"), "env1", clock.now().isoformat())
        store.finish_capture(
            store.dispatch_capture(second, "inc-" + "3" * 24, new_id("cap")), certain=False
        )
        clock.advance(HELD_SECONDS - 30)
        caplog.set_level(logging.INFO, logger="sandbox_science.worker.lease_report")
        found = report.report()
        assert found == {
            "kind": "capture_lease",
            "held": 2,
            # The held one's guest cleanup is unknown; the active one outlived any capture.
            "stale": 2,
            "orphaned": 0,  # a lease holds its slot until it goes
            "oldest_seconds": HELD_SECONDS,
            "oldest": first.publication_id,
            "oldest_live_seconds": 0,  # none is live: both are stale
            "oldest_live": "",
        }
        (record,) = [r for r in caplog.records if getattr(r, "event", None) == SLOT_EVENT]
        assert record.levelno == logging.WARNING
        assert getattr(record, "oldest_seconds") == HELD_SECONDS  # noqa: B009 - an extra
    finally:
        store.close()
