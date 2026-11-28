# SPDX-License-Identifier: MIT
"""The control service's reports of the transfer reservations its store holds, which the
bundle's alert reads (``slot_report.py``, contracts/slots.py)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from sandbox_science.contracts.slots import HELD_SECONDS, SLOT_EVENT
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


async def test_a_record_of_each_kind_held_names_the_oldest_and_warns_past_the_bound(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    clock = FakeClock()
    documents = prepared(tmp_path)
    try:
        report = SlotReport(ControlStore(documents.control.path, readonly=True), clock=clock)
        assert await report.run_once() == []  # nothing held, nothing logged
        inventory = ArtifactInventory(documents, clock=clock)
        first = inventory.reserve_transfer("p1", 1, "a" * 64, actor="s1", operation="one")
        clock.advance(HELD_SECONDS)
        inventory.reserve_transfer("p1", 1, "b" * 64, actor="s1", operation="two")
        with documents.control.write() as tx:
            tx.sql.execute(
                "UPDATE artifact_transfers SET state='orphaned' WHERE identity=?", (first,)
            )
            tx.sql.execute(
                "INSERT INTO user_upload_transfers (identity,project,session,upload_id,filename,"
                "media,bytes,sha256,retained,created_at,state) "
                "VALUES ('upload-1','p1','s1','u1','a.md','text/markdown',1,NULL,1,?,'active')",
                (clock.now().isoformat(),),
            )
        caplog.set_level(logging.INFO, logger="sandbox_science.orchestrator.slot_report")
        found = await report.run_once()
        assert found == [
            {
                "kind": "artifact_transfer",
                "held": 2,
                "orphaned": 1,
                "oldest_seconds": HELD_SECONDS,
                "oldest": first,
            },
            {
                "kind": "upload_transfer",
                "held": 1,
                "orphaned": 0,
                "oldest_seconds": 0,
                "oldest": "upload-1",
            },
        ]
        levels = [(getattr(r, "kind"), r.levelno) for r in _events(caplog)]  # noqa: B009
        assert levels == [("artifact_transfer", logging.WARNING), ("upload_transfer", logging.INFO)]
    finally:
        documents.close()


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
        held = ArtifactInventory(documents).reserve_transfer(
            "p", 1, "a" * 64, actor="s1", operation="crashed"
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
    assert (getattr(record, "kind"), getattr(record, "oldest")) == ("artifact_transfer", held)  # noqa: B009
