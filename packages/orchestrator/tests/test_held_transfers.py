# SPDX-License-Identifier: MIT
"""The operator's view and release of held transfer reservations (``sandbox-science-
artifacts transfers``), from the state the third test run left on the cluster, and the
control store's version 95, which gave every reservation an owner, a time and a state."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from sandbox_science.contracts.slots import HELD_SECONDS
from sandbox_science.orchestrator import artifact_s3
from sandbox_science.orchestrator.artifact_blobs import Blob
from sandbox_science.orchestrator.artifact_config import install as configure
from sandbox_science.orchestrator.artifacts import (
    RELEASED,
    ArtifactInventory,
    ArtifactLimits,
    TransferRefusedError,
)
from sandbox_science.orchestrator.cli_artifacts import main
from sandbox_science.orchestrator.control import migrations
from sandbox_science.orchestrator.documents import DocumentError, DocumentStore
from sandbox_science.orchestrator.documents.errors import INVALID_REQUEST
from sandbox_science.orchestrator.held_transfers import held, release
from sandbox_science.orchestrator.projects import ProjectStore
from sandbox_science.orchestrator.upload_streams import acquire
from sandbox_science.orchestrator.uploads import UserUploads
from sandbox_science.testing import FakeClock

from .test_artifact_blobs import install
from .test_artifact_inventory import SOURCE, snapshot
from .test_artifact_s3 import SETTINGS, FakeS3, SDKError
from .test_uploads import prepared

PDF = b"%PDF the paper the agent downloaded"
CALIBRATION = b'{"rank": 637}'
REASON = "rows left by the media-type fault before the fix; their blobs are referenced"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def inventory(tmp_path: Path, clock: FakeClock):
    documents = prepared(tmp_path)  # projects p1 and p2, each with session s1
    try:
        yield ArtifactInventory(documents, clock=clock)
    finally:
        documents.close()


def _cluster(inventory: ArtifactInventory, clock: FakeClock) -> list[str]:
    """What the third run left: two reservations from before version 95, so with no
    owner, whose blobs committed revisions reference, and four publications still pinned
    to those bytes, held. The reservations' identities."""
    upgraded = clock.now().isoformat()
    identities = []
    for data, path in ((PDF, "beullens.pdf"), (CALIBRATION, "calibration.json")):
        assert install(inventory, data, f"recorded-{path}").revision is not None
        for attempt in ("t35", "t50"):
            operation = f"{attempt}-{path}"
            worker = snapshot(data, path=path, id=f"art-{operation}")
            inventory.begin(SOURCE, operation, path, None)
            inventory.pin(SOURCE, operation, path, None, worker)
            inventory.hold(SOURCE, operation, path, None, "artifact transfer admission is full")
        identity = f"transfer-{path.split('.')[0]}"
        with inventory.documents.control.write() as tx:
            tx.sql.execute(
                "INSERT INTO artifact_transfers(identity,project,bytes,sha256,created_at) "
                "VALUES (?,'p1',?,?,?)",
                (identity, len(data), hashlib.sha256(data).hexdigest(), upgraded),
            )
        identities.append(identity)
    return identities


def _operations(inventory: ArtifactInventory) -> list[tuple[str, str, str | None]]:
    with inventory.documents.control.read() as tx:
        return tx.sql.execute(
            "SELECT operation,state,json_extract(receipt,'$.state') FROM artifact_operations "
            "WHERE operation GLOB 't*' ORDER BY operation"
        ).fetchall()


def test_the_clusters_rows_are_listed_and_released_and_a_retry_starts_fresh(
    inventory: ArtifactInventory, clock: FakeClock
) -> None:
    identities = _cluster(inventory, clock)
    with pytest.raises(DocumentError, match="retrying will not help until they are released"):
        inventory.reserve_transfer("p1", 1, "c" * 64, actor="s1", operation="later")
    listed = {transfer.identity: transfer for transfer in held(inventory, clock=clock)}
    assert sorted(listed) == sorted(identities)
    for transfer in listed.values():
        assert (transfer.state, transfer.referenced) == ("active", True)
        assert transfer.owner == {"actor": "", "operation": ""}
        assert len(transfer.operations) == 2
        assert all(o["held"] == "artifact transfer admission is full" for o in transfer.operations)
    before = _operations(inventory)
    # A preview changes nothing, and says what a release would do.
    preview = release(inventory, identities[0], reason=REASON, clock=clock)
    assert (preview.action, preview.applied, preview.refused) == ("release", False, None)
    assert _operations(inventory) == before
    for identity in identities:
        done = release(inventory, identity, reason=REASON, apply=True, clock=clock)
        assert (done.action, done.applied) == ("release", True)
        assert len(done.failed) == 2
    assert held(inventory, clock=clock) == []
    after = _operations(inventory)
    assert [(state, receipt) for _, state, receipt in after] == [("done", "failed")] * 4
    with inventory.documents.control.read() as tx:
        messages = tx.sql.execute(
            "SELECT json_extract(receipt,'$.message') FROM artifact_operations "
            "WHERE operation GLOB 't*'"
        ).fetchall()
        releases = tx.sql.execute(
            "SELECT identity,outcome,operations,reason FROM transfer_releases ORDER BY identity"
        ).fetchall()
    assert {message for (message,) in messages} == {RELEASED + REASON}
    assert [(identity, outcome, reason) for identity, outcome, _, reason in releases] == [
        (identity, "released", REASON) for identity in sorted(identities)
    ]
    # Each operation a release failed is kept with its session, as its receipt is keyed.
    actor = SOURCE.context.session_id
    assert [json.loads(operations) for _, _, operations, _ in releases] == [
        [{"actor": actor, "operation": f"{attempt}-{path}"} for attempt in ("t35", "t50")]
        for path in ("beullens.pdf", "calibration.json")
    ]
    # A replay of a released publication reads its failed receipt; a new one is admitted.
    replay = inventory.begin(SOURCE, "t35-beullens.pdf", "beullens.pdf", None)
    assert replay.receipt is not None
    assert replay.receipt.state == "failed"
    for later in ("later-1", "later-2"):
        inventory.reserve_transfer("p1", 1, "c" * 64, actor="s1", operation=later)
    # The blobs stay: committed revisions reference them.
    for data in (PDF, CALIBRATION):
        assert inventory.blobs.path(hashlib.sha256(data).hexdigest()).exists()


def test_a_release_reason_is_bounded_in_bytes_as_the_store_checks_it(
    inventory: ArtifactInventory, clock: FakeClock
) -> None:
    """300 accented letters are 600 bytes, over ``transfer_releases``' 512-byte check:
    the release refuses them as an invalid request, before it writes anything."""
    first, _ = _cluster(inventory, clock)
    with pytest.raises(DocumentError, match="1 to 400 bytes") as refused:
        release(inventory, first, reason="\u00e9" * 300, apply=True, clock=clock)
    assert refused.value.kind == INVALID_REQUEST
    assert len(held(inventory, clock=clock)) == 2
    done = release(inventory, first, reason="\u00e9" * 200, apply=True, clock=clock)
    assert done.applied


def test_a_release_leaves_a_live_runs_publication_of_the_same_bytes_alone(
    inventory: ArtifactInventory, clock: FakeClock, tmp_path: Path
) -> None:
    """The cluster's step: a reservation from before version 95, of the PDF's bytes, is
    released while a live run of another session has pinned and reserved the same bytes
    for its own publication. The release fails the stuck publications of the session no
    run holds, and leaves the live one alone, which then commits."""
    _cluster(inventory, clock)
    # The calibration file's row goes first, so that the live run gets a slot.
    assert release(inventory, "transfer-calibration", reason=REASON, apply=True, clock=clock)
    with closing(ProjectStore(tmp_path)) as projects:
        projects.open_session("p1", "s2", dedicated=False)
    live = SOURCE.model_copy(
        update={"context": SOURCE.context.model_copy(update={"session_id": "s2"})}
    )
    worker = snapshot(PDF, path="beullens.pdf", id="art-live")
    inventory.begin(live, "live-op", "beullens.pdf", None)
    inventory.pin(live, "live-op", "beullens.pdf", None, worker)
    with inventory.documents.control.write() as tx:
        tx.sql.execute(
            "INSERT INTO run_leases VALUES ('p1','s2',?,'holder',?,?)",
            (LATER, clock.now().isoformat(), clock.now().timestamp()),
        )
    reserved = inventory.reserve_transfer(
        "p1", len(PDF), hashlib.sha256(PDF).hexdigest(), actor="s2", operation="live-op"
    )
    done = release(inventory, "transfer-beullens", reason=REASON, apply=True, clock=clock)
    assert (done.action, done.failed) == ("release", ("t35-beullens.pdf", "t50-beullens.pdf"))
    # The listing says which pinned publication's session a run holds.
    (own,) = [t for t in held(inventory, clock=clock) if t.identity == reserved]
    assert [(o["operation"], o["live"]) for o in own.operations] == [("live-op", True)]
    receipt = inventory.finish(
        live,
        "live-op",
        "beullens.pdf",
        None,
        worker,
        b"",
        blob=Blob(hashlib.sha256(PDF).hexdigest(), len(PDF)),
        transfer=reserved,
    )
    assert receipt.state == "recorded", receipt.message


CRASHED = "20261128T040000000000Z-run-crashed"
LATER = "20261128T050000000000Z-run-later"


def _lease(inventory: ArtifactInventory, clock: FakeClock, run: str) -> None:
    """Session s1's run lease, held by ``run`` and renewed now, as the run service holds it."""
    with inventory.documents.control.write() as tx:
        tx.sql.execute(
            "INSERT OR REPLACE INTO run_leases VALUES ('p1','s1',?,'holder',?,?)",
            (run, clock.now().isoformat(), clock.now().timestamp()),
        )


def test_a_reservation_is_released_only_once_the_run_that_held_it_is_gone(
    inventory: ArtifactInventory, clock: FakeClock
) -> None:
    """A reservation names the run that held its session's lease when it was made. A
    release waits while that run lives, however long its transfer takes, and goes ahead
    once it is gone, while a later run of the session works. One from before version 95,
    with no owner, waits for no run."""
    legacy, _ = _cluster(inventory, clock)
    assert release(inventory, legacy, reason=REASON, apply=True, clock=clock).applied
    _lease(inventory, clock, CRASHED)
    crashed = inventory.reserve_transfer("p1", 1, "c" * 64, actor="s1", operation="crashed")
    _lease(inventory, clock, LATER)  # the run crashed; a later run of the session works
    assert release(inventory, crashed, reason=REASON, apply=True, clock=clock).applied
    long = inventory.reserve_transfer("p1", 1, "d" * 64, actor="s1", operation="long")
    clock.advance(2 * HELD_SECONDS)  # a long transfer, its run still renewing its lease
    _lease(inventory, clock, LATER)
    (found,) = [t for t in held(inventory, clock=clock) if t.identity == long]
    assert (found.holder, found.live) == (LATER, True)
    refused = release(inventory, long, reason=REASON, apply=True, clock=clock)
    assert refused.refused is not None
    assert f"its run {LATER} in session s1 is live" in refused.refused
    clock.advance(120)  # its lease lapsed: the run's process is gone
    assert release(inventory, long, reason=REASON, apply=True, clock=clock).applied


def test_whether_retrying_helps_follows_the_holder_not_the_age(
    inventory: ArtifactInventory, clock: FakeClock
) -> None:
    """Slots held past ``HELD_SECONDS`` by a run that still lives are a long transfer in
    progress: retrying helps. Held by a run that is gone, they free only when released."""
    _lease(inventory, clock, CRASHED)
    for sha in ("a" * 64, "b" * 64):
        inventory.reserve_transfer("p1", 1, sha, actor="s1", operation=f"op-{sha[0]}")
    clock.advance(2 * HELD_SECONDS)
    _lease(inventory, clock, CRASHED)
    with pytest.raises(TransferRefusedError) as busy:
        inventory.reserve_transfer("p1", 1, "c" * 64, actor="s1", operation="op-c")
    assert busy.value.retry is True
    _lease(inventory, clock, LATER)
    with pytest.raises(TransferRefusedError) as stuck:
        inventory.reserve_transfer("p1", 1, "c" * 64, actor="s1", operation="op-c")
    assert stuck.value.retry is False
    assert stuck.value.message.endswith("retrying will not help until they are released")


def _orphaned(inventory: ArtifactInventory, data: bytes, operation: str) -> tuple[str, Blob]:
    """A publication that failed after installing its blob, before its commit: its
    reservation orphaned, its operation still a pinned transfer."""
    worker = snapshot(data, id=f"art-{operation}")
    inventory.begin(SOURCE, operation, "out.bin", None)
    inventory.pin(SOURCE, operation, "out.bin", None, worker)
    identity = inventory.reserve_transfer(
        "p1", len(data), worker.sha256, actor="s1", operation=operation
    )
    writer = inventory.blobs.writer(Blob(worker.sha256, len(data)))
    writer.write(data)
    blob = writer.commit()
    writer.discard()
    assert inventory.release_transfer("p1", identity, installed=blob) == "orphaned"
    return identity, blob


def test_a_release_completes_the_publication_its_reservation_was_made_for(
    inventory: ArtifactInventory, clock: FakeClock
) -> None:
    identity, blob = _orphaned(inventory, b"bytes installed, never committed", "orphan")
    preview = release(inventory, identity, reason="recovering a failed commit", clock=clock)
    assert preview.action == "complete"
    done = release(
        inventory, identity, reason="recovering a failed commit", apply=True, clock=clock
    )
    assert (done.action, done.completed, done.failed) == ("complete", "orphan", ())
    assert held(inventory, clock=clock) == []
    (revision,) = inventory.list("p1").entries
    assert (revision.reference.sha256, revision.content_retained) == (blob.sha256, True)
    replay = inventory.begin(SOURCE, "orphan", "out.bin", None)
    assert replay.receipt is not None
    assert replay.receipt.state == "recorded"
    with inventory.documents.control.read() as tx:
        assert tx.sql.execute("SELECT outcome FROM transfer_releases").fetchall() == [
            ("completed",)
        ]


def _unarchived(inventory: ArtifactInventory, data: bytes, operation: str) -> tuple[str, Blob]:
    """A publication whose blob was installed but whose remote copy failed: its
    reservation orphaned, its operation still a pinned transfer."""
    worker = snapshot(data, id=f"art-{operation}")
    inventory.begin(SOURCE, operation, "out.bin", None)
    inventory.pin(SOURCE, operation, "out.bin", None, worker)
    identity = inventory.reserve_transfer(
        "p1", len(data), worker.sha256, actor="s1", operation=operation
    )
    blob = Blob(worker.sha256, len(data))
    writer = inventory.blobs.writer(blob)
    writer.write(data)
    with pytest.raises(DocumentError, match="archival failed"):
        writer.commit()
    writer.discard()
    assert writer.installed
    assert inventory.release_transfer("p1", identity, installed=blob) == "orphaned"
    return identity, blob


def test_a_release_completes_only_once_the_remote_copy_reads_back(
    inventory: ArtifactInventory, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With S3 backing a publication succeeds only once its bytes are uploaded and read
    back; so does an operator's completion, before its acknowledgement lets the worker
    free its replica. A remote that refuses leaves the release a release."""
    remote = FakeS3()
    monkeypatch.setattr(artifact_s3, "connect", lambda *_: (remote, (SDKError,)))
    configure(inventory.blobs.root, SETTINGS)

    def refuse() -> None:
        raise SDKError(503)

    monkeypatch.setattr(remote, "on_put", refuse)
    first, blob = _unarchived(inventory, b"bytes the remote never took", "first")
    second, other = _unarchived(inventory, b"bytes the remote takes later", "second")
    done = release(inventory, first, reason="the remote is down", apply=True, clock=clock)
    assert (done.action, done.applied, done.failed) == ("release", True, ("first",))
    assert SETTINGS.key(blob.sha256) not in remote.objects
    with inventory.documents.control.read() as tx:
        assert tx.sql.execute("SELECT count(*) FROM artifact_retention_outbox").fetchone() == (0,)
    monkeypatch.setattr(remote, "on_put", None)
    done = release(inventory, second, reason="the remote is back", apply=True, clock=clock)
    assert (done.action, done.completed) == ("complete", "second")
    assert remote.objects[SETTINGS.key(other.sha256)] == b"bytes the remote takes later"
    with inventory.documents.control.read() as tx:
        assert tx.sql.execute("SELECT count(*) FROM artifact_retention_outbox").fetchone() == (1,)


def test_a_publication_that_cannot_complete_now_is_released_instead(
    inventory: ArtifactInventory, clock: FakeClock
) -> None:
    install(inventory, b"another file", "other")
    identity, _ = _orphaned(inventory, b"bytes over the revision count", "orphan")
    inventory.limits = ArtifactLimits(project_revisions=1)
    done = release(inventory, identity, reason="the count is full", apply=True, clock=clock)
    assert (done.action, done.applied, done.failed) == ("release", True, ("orphan",))
    assert [entry.reference.revision for entry in inventory.list("p1").entries] == [1]
    assert held(inventory, clock=clock) == []


def test_a_release_leaves_a_live_runs_own_publication_of_an_orphan_alone(
    inventory: ArtifactInventory, clock: FakeClock
) -> None:
    """An orphan's own publication may be resumed by its session's live run: an operator
    who releases the orphan while completing that publication fails (the revision count
    is full) leaves it to the run, as any live run's publication of the same bytes."""
    install(inventory, b"another file", "other")
    identity, _ = _orphaned(inventory, b"bytes over the revision count", "orphan")
    _lease(inventory, clock, LATER)  # the session's live run
    inventory.limits = ArtifactLimits(project_revisions=1)
    done = release(inventory, identity, reason="the count is full", apply=True, clock=clock)
    assert (done.action, done.applied, done.failed) == ("release", True, ())
    with inventory.documents.control.read() as tx:
        (state,) = tx.sql.execute(
            "SELECT state FROM artifact_operations WHERE operation='orphan'"
        ).fetchone()
    assert state == "transfer"  # still the run's to resume


def test_an_uploads_reservation_is_released_once_no_request_owns_it(
    inventory: ArtifactInventory, clock: FakeClock
) -> None:
    uploads = UserUploads(inventory.documents, clock=clock)
    with inventory.documents.control.write() as tx:
        tx.sql.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON user_upload_blobs "
            "BEGIN SELECT RAISE(ABORT,'test refused commit'); END"
        )
    with pytest.raises(DocumentError):
        uploads.create("p1", "s1", "u1", "notes.md", "text/markdown", b"notes")
    with inventory.documents.control.write() as tx:
        tx.sql.execute("DROP TRIGGER fail")
    (transfer,) = held(inventory, clock=clock)
    assert (transfer.kind, transfer.state) == ("upload_transfer", "orphaned")
    assert transfer.owner == {"session": "s1", "upload_id": "u1"}
    owner = acquire(uploads.blobs.root, "p1", "s1", "u1")
    try:
        # A preview takes no lock, so it never gets in a request's way; only a release
        # learns that a request owns the upload ID.
        preview = release(inventory, transfer.identity, reason=REASON, clock=clock)
        assert (preview.action, preview.applied, preview.refused) == ("release", False, None)
        refused = release(inventory, transfer.identity, reason=REASON, apply=True, clock=clock)
    finally:
        owner.close()
    assert refused.refused is not None
    assert refused.refused.startswith("an upload is in progress")
    assert release(inventory, transfer.identity, reason=REASON, apply=True, clock=clock).applied
    assert held(inventory, clock=clock) == []
    assert uploads.create("p1", "s1", "u1", "notes.md", "text/markdown", b"notes").size == 5


def test_the_command_lists_previews_and_releases(
    inventory: ArtifactInventory, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    identities = _cluster(inventory, clock)
    database = str(inventory.documents.path)
    assert main(["transfers", "--database", database, "--list"]) == 0
    listed = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert sorted(entry["identity"] for entry in listed) == sorted(identities)
    assert main(["transfers", "--database", database, "--release", identities[0]]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert (preview["action"], preview["applied"]) == ("release", False)
    assert main(["transfers", "--database", database, "--release", identities[0], "--apply"]) == 1
    assert "--reason" in capsys.readouterr().err
    assert main(["transfers", "--database", database, "--release", "transfer-none"]) == 1
    assert "no transfer reservation transfer-none" in capsys.readouterr().err
    command = ["transfers", "--database", database, "--release", identities[0], "--apply"]
    assert main([*command, "--reason", REASON]) == 0
    done = json.loads(capsys.readouterr().out)
    assert (done["action"], done["applied"]) == ("release", True)
    assert len(done["failed"]) == 2


def test_version_95_gives_earlier_reservations_a_time_and_no_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "control.sqlite3"
    with monkeypatch.context() as old:
        old.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[: 94 - migrations.BASELINE + 1])
        old.setattr(migrations, "VERSION", 94)
        prepared(tmp_path).close()
        with closing(DocumentStore(path)) as documents, documents.control.write() as tx:
            tx.sql.execute(
                "INSERT INTO artifact_transfers VALUES ('transfer-old','p1',3746,?)", ("e" * 64,)
            )
            tx.sql.execute(
                "INSERT INTO user_upload_transfers VALUES "
                "('upload-old','p1','s1','u1','a.md','text/markdown',10,NULL,1)"
            )
    with closing(DocumentStore(path)) as documents:
        with documents.control.read() as tx:
            artifact = tx.sql.execute(
                "SELECT actor,operation,created_at,state,holder FROM artifact_transfers"
            ).fetchone()
            upload = tx.sql.execute("SELECT created_at,state FROM user_upload_transfers").fetchone()
        assert artifact[:2] == ("", "")
        assert artifact[3] == "active"
        assert artifact[4] == ""  # no run is recorded as holding it: it waits for none
        assert artifact[2]
        assert upload[1] == "active"
        assert upload[0] == artifact[2]
        for statement in (
            "UPDATE artifact_transfers SET state='gone'",
            "INSERT INTO transfer_releases VALUES "
            "('t','artifact_transfer','x','p1',1,NULL,'{}','t','active','lost','[]','why')",
        ):
            with pytest.raises(sqlite3.IntegrityError), documents.control.write() as tx:
                tx.sql.execute(statement)
        with documents.control.write() as tx:
            tx.sql.execute(
                "INSERT INTO transfer_releases VALUES "
                "('t','artifact_transfer','x','p1',1,NULL,'{}','t','active','released','[]','why')"
            )
        for statement in (
            "UPDATE transfer_releases SET reason='other'",
            "DELETE FROM transfer_releases",
        ):
            with (
                pytest.raises(sqlite3.IntegrityError, match="written once"),
                documents.control.write() as tx,
            ):
                tx.sql.execute(statement)
