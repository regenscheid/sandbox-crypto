# SPDX-License-Identifier: MIT
"""The control service's reports of the transfer reservations its store holds, which the
bundle's alert reads (``slot_report.py``, contracts/slots.py)."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from sandbox_science.contracts.slots import HELD_SECONDS, LIVE_HELD_SECONDS, SLOT_EVENT
from sandbox_science.contracts.worker import PROTOCOL_HEADER, PROTOCOL_VERSION
from sandbox_science.orchestrator.artifacts import ArtifactInventory
from sandbox_science.orchestrator.confinement.server import ControlSettings, create_app
from sandbox_science.orchestrator.control import ControlStore, store_path
from sandbox_science.orchestrator.documents import DocumentStore
from sandbox_science.orchestrator.slot_report import SlotReport
from sandbox_science.testing import FakeClock, eventually

from .test_confinement_control import TOKEN, WORKER, private
from .test_uploads import prepared


def _events(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == SLOT_EVENT]


async def test_a_record_names_the_oldest_slot_whose_holder_is_gone_and_counts_orphans_apart(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A reservation whose run still holds its session's lease is a transfer in progress,
    however old: only one whose holder is gone, or unknown and old, is stale, and the
    oldest stale one is what the alert reads. Orphans hold bytes, not slots: they are
    counted apart, never as the oldest."""
    clock = FakeClock()
    documents = prepared(tmp_path)
    try:
        report = SlotReport(ControlStore(documents.control.path, readonly=True), clock=clock)
        assert await report.run_once() == []  # nothing held, nothing logged
        inventory = ArtifactInventory(documents, clock=clock)
        orphan = inventory.reserve_transfer("p1", 1, "a" * 64, actor="s1", operation="one")
        with documents.control.write() as tx:
            tx.sql.execute(
                "UPDATE artifact_transfers SET state='orphaned' WHERE identity=?", (orphan,)
            )
            tx.sql.execute(
                "INSERT INTO run_leases VALUES ('p1','s1','20261128T040000000000Z-run-r','h',?,?)",
                (clock.now().isoformat(), clock.now().timestamp()),
            )
        long = inventory.reserve_transfer("p1", 1, "b" * 64, actor="s1", operation="two")
        clock.advance(2 * HELD_SECONDS)
        with documents.control.write() as tx:
            tx.sql.execute("UPDATE run_leases SET renewed_at=?", (clock.now().timestamp(),))
            tx.sql.execute(
                "INSERT INTO user_upload_transfers (identity,project,session,upload_id,filename,"
                "media,bytes,sha256,retained,created_at,state) "
                "VALUES ('upload-1','p1','s1','u1','a.md','text/markdown',1,NULL,1,?,'active')",
                (clock.now().isoformat(),),
            )
        caplog.set_level(logging.INFO, logger="sandbox_science.orchestrator.slot_report")
        found = await report.run_once()
        live = {"held": 1, "stale": 0, "orphaned": 1, "oldest_seconds": 0, "oldest": ""}
        assert found == [
            # The long transfer's run lives: it is the oldest live one, not a stale one.
            {
                "kind": "artifact_transfer",
                **live,
                "oldest_live_seconds": 2 * HELD_SECONDS,
                "oldest_live": long,
            },
            {
                "kind": "upload_transfer",
                "held": 1,
                "stale": 0,
                "orphaned": 0,
                "oldest_seconds": 0,
                "oldest": "",
                "oldest_live_seconds": 0,
                "oldest_live": "upload-1",
            },
        ]
        # Its run is gone: the long transfer will not finish, and it is the oldest stale.
        with documents.control.write() as tx:
            tx.sql.execute("DELETE FROM run_leases")
        (artifact, _) = await report.run_once()
        assert artifact == {
            "kind": "artifact_transfer",
            "held": 1,
            "stale": 1,
            "orphaned": 1,
            "oldest_seconds": 2 * HELD_SECONDS,
            "oldest": long,
            "oldest_live_seconds": 0,
            "oldest_live": "",
        }
        levels = [(getattr(r, "kind"), r.levelno) for r in _events(caplog)]  # noqa: B009
        assert levels[-2:] == [
            ("artifact_transfer", logging.WARNING),
            ("upload_transfer", logging.INFO),
        ]
    finally:
        documents.close()


async def test_a_live_runs_reservation_held_past_any_deadline_is_logged_at_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A run that renews its lease but whose transfer never ends, a write hung in the
    kernel, holds a slot no release can free while it lives: past ``LIVE_HELD_SECONDS``,
    longer than any transfer's deadline, the record names it and is logged at warning,
    which the bundle's second slot alert reads."""
    clock = FakeClock()
    documents = prepared(tmp_path)
    try:
        report = SlotReport(ControlStore(documents.control.path, readonly=True), clock=clock)
        with documents.control.write() as tx:
            tx.sql.execute(
                "INSERT INTO run_leases VALUES ('p1','s1','20261128T040000000000Z-run-r','h',?,?)",
                (clock.now().isoformat(), clock.now().timestamp()),
            )
        hung = ArtifactInventory(documents, clock=clock).reserve_transfer(
            "p1", 1, "a" * 64, actor="s1", operation="hung"
        )
        clock.advance(LIVE_HELD_SECONDS)
        with documents.control.write() as tx:
            tx.sql.execute("UPDATE run_leases SET renewed_at=?", (clock.now().timestamp(),))
        caplog.set_level(logging.INFO, logger="sandbox_science.orchestrator.slot_report")
        (record,) = await report.run_once()
        assert (record["stale"], record["oldest_seconds"]) == (0, 0)
        assert (record["oldest_live_seconds"], record["oldest_live"]) == (LIVE_HELD_SECONDS, hung)
        (logged,) = _events(caplog)
        assert logged.levelno == logging.WARNING
    finally:
        documents.close()


async def test_a_store_sqlite_cannot_read_is_logged_and_the_report_goes_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A page SQLite cannot read raises SQLite's own error, not the store's: the report
    logs it and returns, as the worker's does, so its loop goes on to the next minute."""
    documents = prepared(tmp_path)
    path = documents.control.path
    try:
        inventory = ArtifactInventory(documents)
        inventory.reserve_transfer("p1", 1, "a" * 64, actor="s1", operation="one")
    finally:
        documents.close()
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        (root,) = db.execute(
            "SELECT rootpage FROM sqlite_master WHERE name='artifact_transfers'"
        ).fetchone()
        (size,) = db.execute("PRAGMA page_size").fetchone()
    with path.open("r+b") as raw:  # the table's page is unreadable
        raw.seek((root - 1) * size)
        raw.write(b"\xff" * size)
    report = SlotReport(ControlStore(path, readonly=True), clock=FakeClock())
    caplog.set_level(logging.ERROR, logger="sandbox_science.orchestrator.slot_report")
    assert await report.run_once() == []
    assert "could not read the held transfer reservations" in caplog.text


def test_a_store_not_made_yet_reports_nothing(tmp_path: Path) -> None:
    missing = ControlStore(tmp_path / "control.sqlite3", readonly=True)
    assert SlotReport(missing).records() == []
    with pytest.raises(ValueError, match="positive"):
        SlotReport(missing, interval=0)


async def test_the_control_service_reports_the_reservations_its_store_holds(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def ready(request: web.Request) -> web.Response:
        return web.json_response(
            {"protocol": PROTOCOL_VERSION, "ready": True},
            headers={PROTOCOL_HEADER: str(PROTOCOL_VERSION)},
        )

    state = tmp_path / "state"
    documents = DocumentStore(store_path(state))
    try:
        ArtifactInventory(documents).reserve_transfer(
            "p", 1, "a" * 64, actor="s1", operation="young"
        )
    finally:
        documents.close()
    worker = web.Application()
    worker.router.add_get("/v1/ready", ready)
    caplog.set_level(logging.INFO, logger="sandbox_science.orchestrator.slot_report")
    async with TestServer(worker) as backend:
        base: dict[str, Any] = {
            "state_dir": state,
            "worker": str(backend.make_url("")),
            "worker_token_file": private(tmp_path / "worker.token", WORKER),
            "runtime_token_file": private(tmp_path / "runtime.token", TOKEN),
            "generation": "runtime-test",
            "projects": ("p",),
            "main": "main",
            "image_revision": "a" * 40,
        }
        async with TestClient(TestServer(create_app(ControlSettings(**base)))):
            await eventually(lambda: bool(_events(caplog)))
    (record,) = _events(caplog)
    # Made just now with no run holding the lease: held, not yet stale.
    found = [getattr(record, field) for field in ("kind", "held", "stale")]
    assert found == ["artifact_transfer", 1, 0]
