# SPDX-License-Identifier: MIT
"""Scarce slots after a failure, walked end to end: a fault at each step of a publication
and of an original upload, and what it leaves held (docs/ARTIFACTS.md, "Held
reservations"; the audit's class A/C).

A project may hold two transfers at once (``artifact_transfers``, ``user_upload_transfers``).
A reservation names its owner and when it was made. A failure the code raises itself
before its commit releases it when nothing was installed, or when the installed blob is
already referenced by a committed revision or upload; otherwise it is ``orphaned``: its
bytes stay charged, since no revision references the blob, but it no longer takes a slot.

Each row of ``PUBLISH`` and ``UPLOAD`` injects one fault at one step for two
publications (or uploads) in turn, the project's two slots, lifts it, and asserts what
the specification says follows: the faulted receipts, then that three later ones succeed,
that no reservation is left active, and how many are left orphaned. A publication runs
``ArtifactPublisher.publish`` against the real in-process worker over HTTP with real
control and blob stores; an upload runs ``UserUploads``' receive, pin, install and
record. Faults are injected at the lowest boundary: a SQLite trigger for a step inside a
control-store transaction, a middleware in the worker's HTTP channel for a worker call, a
file where a blob's directory goes for the blob store, and a remote that loses its reply
for S3 backing.
"""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import json
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal, cast

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

from sandbox_science.contracts import ErrorKind, PublishRequest, WriteFileRequest
from sandbox_science.contracts.artifact_inventory import ArtifactRevision
from sandbox_science.contracts.slots import HELD_SECONDS
from sandbox_science.contracts.worker import TERMINAL_STATES
from sandbox_science.orchestrator import artifact_s3
from sandbox_science.orchestrator import recording as recording_module
from sandbox_science.orchestrator.artifact_config import install as configure
from sandbox_science.orchestrator.artifact_publisher import (
    ArtifactPublicationOutcome,
    ArtifactPublisher,
)
from sandbox_science.orchestrator.artifacts import (
    KEEP_CLAIM_SECONDS,
    ArtifactInventory,
    ArtifactLimits,
    TransferRefusedError,
)
from sandbox_science.orchestrator.consistency.artifacts import project_artifact
from sandbox_science.orchestrator.consistency.store import ReviewStore
from sandbox_science.orchestrator.context.agent import AgentContext
from sandbox_science.orchestrator.delegation.outcome import Outcome
from sandbox_science.orchestrator.documents import DocumentError, DocumentStore
from sandbox_science.orchestrator.file_settings import ProjectFiles
from sandbox_science.orchestrator.held_transfers import release
from sandbox_science.orchestrator.jobs import JobTools
from sandbox_science.orchestrator.loop import Transcript
from sandbox_science.orchestrator.projects import ProjectStore
from sandbox_science.orchestrator.recording import FileRecorder, Written
from sandbox_science.orchestrator.tools import Toolbox, ToolOutcome
from sandbox_science.orchestrator.upload_streams import acquire
from sandbox_science.orchestrator.uploads import UserUploads
from sandbox_science.orchestrator.view_image import ImageViewer
from sandbox_science.orchestrator.worker_client import WorkerClient
from sandbox_science.testing import FakeClock, eventually
from sandbox_science.worker.app import create_app
from sandbox_science.worker.artifacts import Blobs
from sandbox_science.worker.backends import LocalBackend
from sandbox_science.worker.manager import ExecutionManager
from sandbox_science.worker.settings import LocalBackendSettings
from sandbox_science.worker.store import Store

from .scripted import ToolCall
from .test_artifact_publication import CONTEXT, TOKEN
from .test_artifact_s3 import SETTINGS, FakeS3, SDKError
from .test_delegation_tasks import DONE
from .test_uploads import prepared

LATER: Final = 3
"""Publications or uploads after the faulted ones: more than a project's two slots."""


# --- The tables ------------------------------------------------------------------------


@dataclass(frozen=True)
class Publish:
    """A fault at one step of ``ArtifactPublisher._capture``, and what follows.

    ``receipt`` is the faulted publications' receipt; ``orphaned`` the reservations they
    leave orphaned, one for each blob installed that no committed revision references;
    ``before`` what is recorded first: the same bytes at another path (``kept``), the same
    bytes at the same path as ``application/pdf`` (``pdf``), or another file (``other``)."""

    step: str
    fault: str
    receipt: Literal["held", "recorded"]
    orphaned: int = 0
    before: Literal["kept", "pdf", "other"] | None = None
    media: str | None = None

    @property
    def id(self) -> str:
        return f"{self.step}-{self.fault}" + (f"-{self.before}" if self.before else "")


PUBLISH: Final = (
    Publish("begin", "operation_insert", "held"),
    Publish("snapshot", "worker_refuses", "held"),
    Publish("pin", "operation_pin", "held"),
    Publish("reserve", "transfer_insert", "held"),
    Publish("stream", "worker_fails_content", "held"),
    Publish("install", "blob_directory", "held"),
    Publish("archive", "remote_reply_lost", "held", orphaned=2),
    Publish("revision", "revision_insert", "held", orphaned=2),
    Publish("acknowledgement", "outbox_insert", "held", orphaned=2),
    Publish("acknowledgement", "outbox_insert", "held", before="kept"),
    # The third run: the bytes recorded as application/pdf, then published as
    # application/octet-stream, failed the acknowledgement and held both slots.
    Publish(
        "acknowledgement", "media_type", "recorded", before="pdf", media="application/octet-stream"
    ),
    Publish("commit", "revision_count", "held", orphaned=2, before="other"),
    Publish("delivery", "worker_fails_retention", "recorded"),
)


@dataclass(frozen=True)
class Upload:
    """A fault at one step of an original upload (``UploadWriter``), and what follows:
    ``orphaned`` and ``before`` as for ``Publish``."""

    step: str
    fault: str
    orphaned: int = 0
    before: Literal["kept"] | None = None

    @property
    def id(self) -> str:
        return f"{self.step}-{self.fault}" + (f"-{self.before}" if self.before else "")


UPLOAD: Final = (
    Upload("admission", "transfer_insert"),
    Upload("lease", "owner"),
    Upload("receive", "long_body"),
    Upload("pin", "upload_pin"),
    Upload("install", "blob_directory"),
    Upload("archive", "remote_reply_lost", orphaned=2),
    Upload("record", "upload_insert", orphaned=2),
    Upload("record", "upload_insert", before="kept"),
)


# --- The bench -------------------------------------------------------------------------


@dataclass
class Channel:
    """Faults armed on the worker's HTTP channel: requests whose ``METHOD path`` starts
    with a key fail with that status, as many times as its count says; those that start
    with a key of ``holds`` wait for its event first, as a slow transfer does."""

    failing: dict[str, tuple[int, int]] = field(default_factory=dict[str, tuple[int, int]])
    met: list[str] = field(default_factory=list[str])
    holds: dict[str, asyncio.Event] = field(default_factory=dict[str, asyncio.Event])

    def arm(self, route: str, status: int, times: int = 1_000) -> None:
        self.failing[route] = (status, times)

    def lift(self) -> None:
        self.failing.clear()


@pytest_asyncio.fixture
async def worker(tmp_path: Path) -> AsyncIterator[tuple[str, Channel]]:
    """The in-process worker over HTTP, with ``Channel`` inside its token guard."""
    root = tmp_path / "worker"
    root.mkdir()
    store = Store(root / "worker.sqlite3")
    manager = ExecutionManager(
        store,
        LocalBackend(LocalBackendSettings(python=sys.executable), root),
        Blobs(root / "artifacts"),
        pool_id="test-pool",
        max_artifact_size=1 << 20,
        state_dir=root,
    )
    channel = Channel()

    @web.middleware
    async def faults(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        line = f"{request.method} {request.path}"
        for route, gate in list(channel.holds.items()):
            if line.startswith(route):
                await gate.wait()
        for route, (status, times) in list(channel.failing.items()):
            if line.startswith(route) and times > 0:
                channel.failing[route] = (status, times - 1)
                channel.met.append(line)
                kind = ErrorKind.CONFLICT if status == 409 else ErrorKind.UNAVAILABLE
                body = {"error": {"kind": kind.value, "message": "synthetic worker fault"}}
                return web.json_response(body, status=status)
        return await handler(request)

    app = create_app(manager, TOKEN)
    app.middlewares.append(faults)
    await manager.start()
    try:
        async with TestServer(app) as server:
            yield str(server.make_url("/")).rstrip("/"), channel
    finally:
        await manager.close()
        store.close()


@pytest.fixture
def remote(monkeypatch: pytest.MonkeyPatch) -> FakeS3:
    service = FakeS3()
    monkeypatch.setattr(artifact_s3, "connect", lambda *_: (service, (SDKError,)))
    return service


def _sql(documents: DocumentStore, statement: str) -> None:
    with documents.control.write() as tx:
        tx.sql.execute(statement)


def _trigger(documents: DocumentStore, when: str) -> None:
    _sql(
        documents,
        f"CREATE TRIGGER injected_fault {when} BEGIN SELECT RAISE(ABORT,'injected fault'); END",
    )


def _slots(documents: DocumentStore, table: str) -> list[tuple[str, str]]:
    """Each reservation of ``table`` with its state."""
    with documents.control.read() as tx:
        rows = tx.sql.execute(f"SELECT identity,state FROM {table} ORDER BY identity").fetchall()
    return [(str(identity), str(state)) for identity, state in rows]


def _block(root: Path, data: bytes) -> Path:
    """A file where the blob of ``data``'s hash directory goes: installing it fails."""
    directory = root / "blobs" / hashlib.sha256(data).hexdigest()[:2]
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.write_bytes(b"in the way")
    return directory


@dataclass
class Publications:
    client: WorkerClient
    documents: DocumentStore
    inventory: ArtifactInventory
    publisher: ArtifactPublisher
    channel: Channel
    remote: FakeS3
    calls: int = 0

    async def write(self, path: str, data: bytes) -> None:
        content = base64.b64encode(data).decode()
        await self.client.write_file(
            WriteFileRequest(context=CONTEXT, path=path, content_b64=content)
        )

    async def publish(self, path: str, media: str | None = None) -> ArtifactPublicationOutcome:
        self.calls += 1
        return await self.publisher.publish(
            PublishRequest(context=CONTEXT, path=path, media_type=media),
            f"op{self.calls}",
            tool_call=f"call{self.calls}",
        )


@pytest_asyncio.fixture
async def publications(
    worker: tuple[str, Channel], tmp_path: Path, remote: FakeS3
) -> AsyncIterator[Publications]:
    url, channel = worker
    documents = DocumentStore(tmp_path / "control.sqlite3")
    inventory = ArtifactInventory(documents)
    async with WorkerClient(url, TOKEN) as client:
        publisher = ArtifactPublisher(inventory, client, CONTEXT, run_id="run1")
        try:
            yield Publications(client, documents, inventory, publisher, channel, remote)
        finally:
            await publisher.aclose()
    documents.close()


def _content(name: str) -> bytes:
    return f"the bytes of {name}\n".encode()


async def _arm_publish(
    bench: Publications, case: Publish, faulted: list[str]
) -> Callable[[], None]:
    """Inject ``case``'s fault; the function that lifts it."""
    documents, inventory = bench.documents, bench.inventory
    match case.fault:
        case "operation_insert":
            _trigger(documents, "BEFORE INSERT ON artifact_operations")
        case "operation_pin":
            _trigger(documents, "BEFORE UPDATE ON artifact_operations WHEN NEW.state='transfer'")
        case "transfer_insert":
            _trigger(documents, "BEFORE INSERT ON artifact_transfers")
        case "revision_insert":
            _trigger(documents, "BEFORE INSERT ON artifact_revisions")
        case "outbox_insert":
            _trigger(documents, "BEFORE INSERT ON artifact_retention_outbox")
        case "worker_refuses":
            bench.channel.arm("POST /v1/artifacts", 409)
        case "worker_fails_content":
            bench.channel.arm("GET /v1/artifacts/", 503)
        case "worker_fails_retention":
            bench.channel.arm("POST /v1/artifacts/", 503)
        case "blob_directory":
            blocked = [_block(inventory.blobs.root, _content(path)) for path in faulted]

            def unblock() -> None:
                for path in blocked:
                    path.unlink()

            return unblock
        case "remote_reply_lost":
            configure(inventory.blobs.root, SETTINGS)
            bench.remote.put_failure = True

            def answer() -> None:
                bench.remote.put_failure = False

            return answer
        case "revision_count":
            before = inventory.limits
            with documents.control.read() as tx:
                (count,) = tx.sql.execute(
                    "SELECT revisions FROM artifact_usage WHERE project='p1'"
                ).fetchone()
            inventory.limits = ArtifactLimits(project_revisions=count)

            def restore() -> None:
                inventory.limits = before

            return restore
        case "media_type":
            return lambda: None
        case _:
            raise AssertionError(case.fault)

    def lift() -> None:
        bench.channel.lift()
        with documents.control.write() as tx:
            tx.sql.execute("DROP TRIGGER IF EXISTS injected_fault")

    return lift


@pytest.mark.parametrize("case", PUBLISH, ids=[case.id for case in PUBLISH])
async def test_a_failed_publication_leaves_no_slot_held(
    publications: Publications, case: Publish
) -> None:
    bench = publications
    faulted = ["paper-a.pdf", "paper-b.pdf"]
    for path in faulted:
        await bench.write(path, _content(path))
        if case.before == "kept":
            await bench.write(f"copy-of-{path}", _content(path))
            assert (await bench.publish(f"copy-of-{path}")).receipt.state == "recorded"
        elif case.before == "pdf":
            assert (await bench.publish(path, "application/pdf")).receipt.state == "recorded"
    if case.before == "other":
        await bench.write("other.txt", b"another file\n")
        assert (await bench.publish("other.txt")).receipt.state == "recorded"
    lift = await _arm_publish(bench, case, faulted)
    outcomes = [await bench.publish(path, case.media) for path in faulted]
    lift()
    assert [outcome.receipt.state for outcome in outcomes] == [case.receipt] * 2, [
        outcome.receipt.message for outcome in outcomes
    ]
    # Nothing holds a slot: the project's two slots admit three more publications.
    for index in range(LATER):
        path = f"later-{index}.txt"
        await bench.write(path, _content(path))
        later = await bench.publish(path)
        assert later.receipt.state == "recorded", later.receipt.message
    slots = _slots(bench.documents, "artifact_transfers")
    assert [state for _, state in slots] == ["orphaned"] * case.orphaned
    if case.receipt == "recorded":
        if case.media is not None:  # a new revision, of the media type published
            head = bench.inventory.recent("p1", at_path=f"sessions/s1/{faulted[0]}")[0][0]
            assert (head.reference.revision, head.reference.media_type) == (2, case.media)
        return
    # A retry is recorded; its revision references the blob, which releases the
    # orphaned reservation that charged it meanwhile.
    retried = await bench.publish(faulted[0], case.media)
    assert retried.receipt.state == "recorded", retried.receipt.message
    slots = _slots(bench.documents, "artifact_transfers")
    assert [state for _, state in slots] == ["orphaned"] * max(0, case.orphaned - 1)


async def test_an_orphan_charges_its_blob_once_and_never_refuses_its_own_retry(
    publications: Publications,
) -> None:
    """An orphan charges its blob's bytes, which a commit of the same bytes releases:
    it must not refuse that commit, and a second failure of the same bytes adds no
    second charge."""
    bench = publications
    bench.inventory.limits = ArtifactLimits(project_bytes=1500)
    data = b"x" * 600
    await bench.write("big.bin", data)
    _trigger(bench.documents, "BEFORE INSERT ON artifact_revisions")
    for _ in range(2):
        assert (await bench.publish("big.bin")).receipt.state == "held"
    _sql(bench.documents, "DROP TRIGGER injected_fault")
    assert [state for _, state in _slots(bench.documents, "artifact_transfers")] == ["orphaned"]
    retried = await bench.publish("big.bin")
    assert retried.receipt.state == "recorded", retried.receipt.message
    assert _slots(bench.documents, "artifact_transfers") == []


def test_a_quota_refusal_caused_by_transfers_in_progress_says_retrying_helps(
    tmp_path: Path,
) -> None:
    """Bytes reserved by transfers still in progress leave a quota whose overflow goes
    when they finish: the refusal says so, and the same request is admitted then."""
    documents = DocumentStore(tmp_path / "control.sqlite3")
    try:
        inventory = ArtifactInventory(
            documents, limits=ArtifactLimits(project_bytes=1000), clock=FakeClock()
        )
        first = inventory.reserve_transfer("p1", 600, "a" * 64, actor="s1", operation="first")
        with pytest.raises(TransferRefusedError) as refused:
            inventory.reserve_transfer("p1", 600, "b" * 64, actor="s1", operation="second")
        assert refused.value.retry is True
        # Their transfers may commit new bytes rather than free any: retrying may help.
        assert refused.value.message.endswith("in progress: retrying may help once they finish")
        inventory.release_transfer("p1", first)
        assert inventory.reserve_transfer("p1", 600, "b" * 64, actor="s1", operation="second")
        # A quota full without them is no transient refusal.
        with pytest.raises(TransferRefusedError) as full:
            inventory.reserve_transfer("p1", 600, "c" * 64, actor="s1", operation="third")
        assert full.value.retry is True  # the second's 600 bytes are still in progress
        inventory.limits = ArtifactLimits(project_bytes=500)
        with pytest.raises(TransferRefusedError) as tightened:
            inventory.reserve_transfer("p1", 600, "c" * 64, actor="s1", operation="third")
        assert tightened.value.retry is False
        assert "retrying will not help" in tightened.value.message
    finally:
        documents.close()


def _upload(
    uploads: UserUploads, upload_id: str, data: bytes, *, declared: int | None = None
) -> None:
    """Upload ``data`` as ``upload_id``, its length declared as ``declared`` (its own by
    default), as the workspace's route receives a body: begin, write, commit."""
    size = len(data) if declared is None else declared
    with uploads.begin("p1", "s1", upload_id, f"{upload_id}.md", "text/markdown", size) as writer:
        writer.write(data)
        writer.commit()


@pytest.mark.parametrize("case", UPLOAD, ids=[case.id for case in UPLOAD])
def test_a_failed_upload_leaves_no_slot_held(tmp_path: Path, remote: FakeS3, case: Upload) -> None:
    documents = prepared(tmp_path)
    try:
        uploads = UserUploads(documents)
        faulted = ["u0", "u1"]
        if case.before == "kept":
            for upload_id in faulted:
                _upload(uploads, f"copy-of-{upload_id}", _content(upload_id))
        blocked: list[Path] = []
        held = []
        match case.fault:
            case "transfer_insert":
                _trigger(documents, "BEFORE INSERT ON user_upload_transfers")
            case "upload_pin":
                _trigger(documents, "BEFORE UPDATE OF sha256 ON user_upload_transfers")
            case "upload_insert":
                _trigger(documents, "BEFORE INSERT ON user_upload_blobs")
            case "blob_directory":
                blocked = [_block(uploads.blobs.root, _content(u)) for u in faulted]
            case "remote_reply_lost":
                configure(uploads.blobs.root, SETTINGS)
                remote.put_failure = True
            case "owner":
                held = [acquire(uploads.blobs.root, "p1", "s1", u) for u in faulted]
            case "long_body":
                pass
            case _:
                raise AssertionError(case.fault)
        declared = 4 if case.fault == "long_body" else None
        for upload_id in faulted:
            with pytest.raises(DocumentError):
                _upload(uploads, upload_id, _content(upload_id), declared=declared)
        _sql(documents, "DROP TRIGGER IF EXISTS injected_fault")
        for path in blocked:
            path.unlink()
        for lease in held:
            lease.close()
        remote.put_failure = False
        # Nothing holds a slot: the project's two slots admit three more uploads.
        for index in range(LATER):
            _upload(uploads, f"later-{index}", _content(f"later-{index}"))
        slots = _slots(documents, "user_upload_transfers")
        assert [state for _, state in slots] == ["orphaned"] * case.orphaned
        # A retry of the same upload ID completes, taking over an orphaned reservation.
        for upload_id in faulted:
            _upload(uploads, upload_id, _content(upload_id))
        assert _slots(documents, "user_upload_transfers") == []
    finally:
        documents.close()


def test_a_failed_takeover_of_an_orphaned_upload_leaves_it_orphaned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry takes an orphaned upload's reservation over, and fails after taking it,
    before its writer exists (no file descriptor for its scratch): the reservation goes
    back to orphaned, taking no slot, rather than staying active with no owner."""
    documents = prepared(tmp_path)
    try:
        uploads = UserUploads(documents)
        faulted = ["u0", "u1"]
        _trigger(documents, "BEFORE INSERT ON user_upload_blobs")
        for upload_id in faulted:
            with pytest.raises(DocumentError):
                _upload(uploads, upload_id, _content(upload_id))
        _sql(documents, "DROP TRIGGER injected_fault")
        original = tempfile.TemporaryFile

        def exhausted(*args: Any, **kwargs: Any) -> Any:
            raise OSError(errno.EMFILE, "Too many open files")

        monkeypatch.setattr(tempfile, "TemporaryFile", exhausted)
        for upload_id in faulted:
            with pytest.raises(DocumentError):
                _upload(uploads, upload_id, _content(upload_id))
        monkeypatch.setattr(tempfile, "TemporaryFile", original)
        slots = _slots(documents, "user_upload_transfers")
        assert [state for _, state in slots] == ["orphaned", "orphaned"]
        for index in range(LATER):
            _upload(uploads, f"later-{index}", _content(f"later-{index}"))
        for upload_id in faulted:
            _upload(uploads, upload_id, _content(upload_id))
        assert _slots(documents, "user_upload_transfers") == []
    finally:
        documents.close()


# --- Recording when no transfer is admitted ---------------------------------------------


@dataclass
class Recording:
    toolbox: Toolbox
    recorder: FileRecorder
    documents: DocumentStore
    inventory: ArtifactInventory
    clock: FakeClock
    calls: int = 0

    async def call(self, name: str, **arguments: Any) -> ToolOutcome:
        self.calls += 1
        call = ToolCall(id=f"call{self.calls}", name=name, arguments=json.dumps(arguments))
        return await self.toolbox.call(call, f"op{self.calls}", model="gateway-model")

    def head(self, path: str) -> ArtifactRevision:
        found, _ = self.inventory.recent("p1", at_path=f"sessions/s1/{path}")
        assert found, path
        return found[0]


@pytest_asyncio.fixture
async def recording(worker: tuple[str, Channel], tmp_path: Path) -> AsyncIterator[Recording]:
    url, _ = worker
    clock = FakeClock()
    documents = DocumentStore(tmp_path / "control.sqlite3")
    inventory = ArtifactInventory(documents, clock=clock)
    async with WorkerClient(url, TOKEN) as client:
        publisher = ArtifactPublisher(inventory, client, CONTEXT, run_id="run1")
        recorder = FileRecorder(publisher, ProjectFiles(documents), role="delegated")
        toolbox = Toolbox(client, CONTEXT, artifacts=publisher, recorder=recorder)
        try:
            yield Recording(toolbox, recorder, documents, inventory, clock)
        finally:
            await publisher.aclose()
    documents.close()


async def _submitted(record: dict[str, Any], files: list[str]) -> dict[str, Any]:
    """What ``submit_result`` answers a task that names ``files`` as its results, after
    a call whose record is ``record``."""
    outcome = Outcome(task=True)
    await outcome.observe_tool(Transcript(context=AgentContext(messages=[])), record)
    text, _ = await outcome.submit(json.dumps({**DONE, "result_files": files}))
    return json.loads(text)


async def test_held_slots_leave_a_written_file_in_the_record_without_its_bytes(
    recording: Recording,
) -> None:
    """The third run: two reservations its failures left took the project's two slots.
    Here a crash leaves them, older than ``HELD_SECONDS``. A file a call writes is still
    recorded, by its hash and size, saying why its bytes were not kept; the result check
    pins it, the image viewer finds it, a reviewer is told its bytes were not kept, and a
    publication's refusal names the holders and says retrying will not help."""
    for crashed in ("crashed-1", "crashed-2"):
        recording.inventory.reserve_transfer("p1", 10, "a" * 64, actor="s9", operation=crashed)
        recording.clock.advance(1)
    recording.clock.advance(HELD_SECONDS)
    written = await recording.call("write_file", path="table.txt", content="1 1 1 1\n")
    report = written.record["recorded_files"]
    assert (report["recorded"], report["without_content"]) == (1, 1)
    head = recording.head("table.txt")
    assert (head.content_retained, head.content_note) == (False, "admission")
    assert head.reference.sha256 == hashlib.sha256(b"1 1 1 1\n").hexdigest()
    answer = await _submitted(written.record, ["table.txt"])
    assert "error" not in answer, answer
    viewed = await ImageViewer(recording.inventory, CONTEXT).call({"path": "table.txt"})
    assert "no recorded file" not in json.dumps(viewed.record)
    reviews = ReviewStore(recording.documents, artifacts=recording.inventory)
    _, payload, complete = project_artifact(reviews, "p1", head.reference, head.publication)
    assert not complete
    assert payload["availability"] == "hash_only"
    assert payload["reason"].startswith("recorded by hash, bytes not kept: ")
    assert "transfer slots were held" in payload["reason"]
    published = await recording.call("publish", path="table.txt")
    error = json.loads(published.text)["error"]
    assert error["kind"] == "unavailable"
    assert "2 transfers of project p1 held since" in error["message"]
    assert "by operations crashed-1, crashed-2" in error["message"]
    assert error["message"].endswith("retrying will not help until they are released")
    assert "may be made again" not in error["message"]


async def test_a_transfer_refused_after_its_room_was_checked_is_recorded_without_its_bytes(
    recording: Recording,
) -> None:
    """Other transfers take the slots between the room check and the reservation: the
    recorder falls back to the hash and size the worker's snapshot gave."""
    now = recording.clock.now().isoformat()
    rows = ",".join(
        f"('transfer-{n}','p1',10,'{'b' * 64}','s9','other-{n}','{now}','active')" for n in (1, 2)
    )
    _sql(
        recording.documents,
        "CREATE TRIGGER take_slots AFTER UPDATE ON artifact_operations "
        "WHEN NEW.state='transfer' AND OLD.state='intent' BEGIN INSERT OR IGNORE INTO "
        "artifact_transfers(identity,project,bytes,sha256,actor,operation,created_at,state) "
        f"VALUES {rows}; END",
    )
    written = await recording.call("write_file", path="table.txt", content="2 2\n")
    report = written.record["recorded_files"]
    assert (report["recorded"], report["without_content"]) == (1, 1), report
    head = recording.head("table.txt")
    assert (head.content_retained, head.content_note) == (False, "admission")
    answer = await _submitted(written.record, ["table.txt"])
    assert "error" not in answer, answer
    # Its receipt is final: a replay of the call, under its operation, reads it back.
    _sql(recording.documents, "DROP TRIGGER take_slots")
    call = ToolCall(
        id="call1", name="write_file", arguments='{"path": "table.txt", "content": "2 2\\n"}'
    )
    replayed = await recording.toolbox.call(call, "op1", model="gateway-model")
    (entry,) = replayed.record["recorded_files"]["files"]
    assert (entry["revision"], entry["content_retained"]) == (head.reference.revision, False)
    # The refusal said retrying helps: once the slots free, the next point keeps the bytes.
    _sql(recording.documents, "DELETE FROM artifact_transfers WHERE operation GLOB 'other-*'")
    later = await recording.call("shell", script="true")
    (kept,) = later.record["recorded_files"]["kept_later_files"]
    assert (kept["path"], kept["kept_for"]) == ("table.txt", head.reference.revision)
    assert recording.head("table.txt").content_retained


def _busy(recording: Recording) -> list[str]:
    """Two transfers in progress hold the project's two slots: made just now, with no run
    holding the session's lease, so that a refusal says retrying helps. Their identities."""
    return [
        recording.inventory.reserve_transfer("p1", 10, "a" * 64, actor="s9", operation=f"busy-{n}")
        for n in (1, 2)
    ]


async def _free_once_tried(recording: Recording, identity: str) -> None:
    """Free the slot ``identity`` holds once a publication is pinned, so has met the
    slots full: its reservation is tried right after its pin."""

    def pinned() -> bool:
        with recording.documents.control.read() as tx:
            found = tx.sql.execute("SELECT 1 FROM artifact_operations WHERE state='transfer'")
            return found.fetchone() is not None

    await eventually(pinned, timeout=30)
    await asyncio.sleep(0.2)
    recording.inventory.release_transfer("p1", identity, installed=None)


async def test_a_file_a_busy_slot_left_with_its_hash_keeps_its_bytes_at_the_next_point(
    recording: Recording,
) -> None:
    """Transfers in progress hold both slots, so a file a call writes is recorded by its
    hash and size: no final answer. While the slots stay busy the file waits; at the run's
    next recording point after one frees, a call that writes nothing included, the
    recorder keeps its bytes, a new revision of the same bytes, attributed to the call
    that wrote it, which that point's record names as kept later and the result check
    pins."""
    busy = _busy(recording)
    written = await recording.call("write_file", path="table.txt", content="5 5 5\n")
    first = recording.head("table.txt")
    assert (first.content_retained, first.content_note) == (False, "admission")
    waited = await recording.call("shell", script="true")
    assert "recorded_files" not in waited.record  # still no slot: it waits
    recording.inventory.release_transfer("p1", busy[0], installed=None)
    later = await recording.call("shell", script="true")
    (kept,) = later.record["recorded_files"]["kept_later_files"]
    head = recording.head("table.txt")
    assert head.content_retained
    assert head.reference.revision == first.reference.revision + 1
    assert head.reference.sha256 == first.reference.sha256
    assert recording.inventory.content("p1", head.reference) == b"5 5 5\n"
    assert (kept["revision"], kept["kept_for"]) == (head.reference.revision, 1)
    assert head.publication.tool_call == first.publication.tool_call
    outcome = Outcome(task=True)
    for record in (written.record, later.record):
        await outcome.observe_tool(Transcript(context=AgentContext(messages=[])), record)
    answer = json.loads(
        (await outcome.submit(json.dumps({**DONE, "result_files": ["table.txt"]})))[0]
    )
    assert "error" not in answer, answer
    (pinned,) = outcome.pinned
    assert (pinned["revision"], pinned["content_retained"]) == (head.reference.revision, True)
    again = await recording.call("shell", script="true")
    assert "recorded_files" not in again.record  # kept once


async def _ended_job(recording: Recording, script: str) -> tuple[JobTools, str]:
    """A job of the run, started with ``script`` and ended, whose notice has not been
    made: the job tools, with the run's recorder, and its execution."""
    client = recording.toolbox.client
    jobs = JobTools(client, CONTEXT, run_id="run1")
    jobs.recorder = recording.recorder
    await jobs.start({"script": script, "purpose": "write n",
                      "expected_progress": "none"}, "op-job")  # fmt: skip
    (job,) = (await client.jobs(CONTEXT, limit=10)).jobs

    async def ended() -> bool:
        execution = await client.get(job.execution_id, project_id="p1")
        return execution.state in TERMINAL_STATES

    await eventually(ended, timeout=30)
    return jobs, job.execution_id


@pytest.mark.parametrize("busy_at", ["room", "reservation"])
async def test_a_jobs_file_its_background_recording_left_with_its_hash_keeps_its_bytes(
    recording: Recording, busy_at: str
) -> None:
    """An ended job's files are recorded in the background and can meet slots
    other transfers hold, at the room check or, taken meanwhile, at the reservation,
    whose refusal says retrying helps. The file is not left out: it is recorded by its
    hash and waits as a call's does, and the run's next recording point keeps its bytes,
    attributed to the job."""
    jobs, execution = await _ended_job(recording, "echo 42 > n.txt")
    if busy_at == "room":
        busy = _busy(recording)
    else:
        now = recording.clock.now().isoformat()
        rows = ",".join(
            f"('busy-{n}','p1',10,'{'b' * 64}','s9','busy-{n}','{now}','active')" for n in (1, 2)
        )
        _sql(
            recording.documents,
            "CREATE TRIGGER take_slots AFTER UPDATE ON artifact_operations "
            "WHEN NEW.state='transfer' AND OLD.state='intent' BEGIN INSERT OR IGNORE INTO "
            "artifact_transfers(identity,project,bytes,sha256,actor,operation,created_at,state) "
            f"VALUES {rows}; END",
        )
        busy = ["busy-1", "busy-2"]
    (notice,) = await jobs.notices()
    assert cast(dict[str, Any], notice["recorded_files"])["without_content"] == 1
    assert "left_out" not in cast(dict[str, Any], notice["recorded_files"])
    if busy_at == "reservation":
        _sql(recording.documents, "DROP TRIGGER take_slots")
    recording.inventory.release_transfer("p1", busy[0], installed=None)
    later = await recording.call("shell", script="true")
    (kept,) = later.record["recorded_files"]["kept_later_files"]
    assert kept["path"] == "n.txt"
    head = recording.head("n.txt")
    assert head.content_retained
    assert head.publication.execution_id == execution
    assert recording.inventory.content("p1", head.reference) == b"42\n"


async def test_a_recording_cancelled_mid_transfer_leaves_no_slot_held(
    recording: Recording, worker: tuple[str, Channel]
) -> None:
    """A run that is stopped cancels the background recording of an ended job's files at
    its lease exit, here while a file's transfer is under way. The cancel
    detaches the recording, not the publisher's owned transfer, which the run's close
    waits for: once the transfer ends, failing here, its reservation is released, as
    nothing was installed, so no slot stays held."""
    _, channel = worker
    jobs, _ = await _ended_job(recording, "echo 42 > n.txt")
    gate = asyncio.Event()
    channel.holds["GET /v1/artifacts/"] = gate  # the transfer of the file's bytes waits
    making = asyncio.create_task(jobs.notices())

    def reserved() -> bool:
        return [state for _, state in _slots(recording.documents, "artifact_transfers")] == [
            "active"
        ]

    try:
        await eventually(reserved, timeout=30)
        making.cancel()
        await asyncio.wait({making})
        assert making.cancelled()
        assert reserved()  # its owned transfer goes on
        channel.arm("GET /v1/artifacts/", 503)
    finally:
        gate.set()  # a failed row must not hold the worker's request at teardown
    publisher = recording.toolbox.artifacts
    assert publisher is not None
    await publisher.aclose()  # the run's close
    assert _slots(recording.documents, "artifact_transfers") == []


async def test_a_later_run_keeps_the_bytes_a_busy_slot_left_with_their_hash(
    recording: Recording, worker: tuple[str, Channel]
) -> None:
    """The files that wait are the store's, not a run's memory: a run that ends, or
    crashes, before a slot frees leaves them to a later run of the session, a Resume
    included, whose first recording point keeps their bytes under the attribution of the
    call that wrote them."""
    busy = _busy(recording)
    await recording.call("write_file", path="table.txt", content="9 9\n")
    first = recording.head("table.txt")
    assert not first.content_retained
    for identity in busy:
        recording.inventory.release_transfer("p1", identity, installed=None)
    url, _ = worker
    async with WorkerClient(url, TOKEN) as client:
        publisher = ArtifactPublisher(recording.inventory, client, CONTEXT, run_id="run2")
        later = FileRecorder(publisher, ProjectFiles(recording.documents), role="main")
        try:
            done = await later.record(Written(), tool_call="call-later", model=None)
        finally:
            await publisher.aclose()
    (kept,) = done.kept_later
    head = recording.head("table.txt")
    assert (kept["revision"], head.reference.revision, head.content_retained) == (2, 2, True)
    assert (head.publication.run_id, head.publication.tool_call) == (
        first.publication.run_id,
        first.publication.tool_call,
    )


async def test_a_burst_of_files_a_busy_slot_left_with_their_hash_all_keep_their_bytes(
    recording: Recording,
) -> None:
    """Twenty-five files written at once while the slots are busy are all recorded by
    their hash. None stays so for good: a recording point keeps the bytes of twenty, the
    next point those of the rest."""
    busy = _busy(recording)
    await recording.call("shell", script="for n in $(seq 1 25); do echo $n > f$n.txt; done")
    assert not recording.head("f25.txt").content_retained
    for identity in busy:
        recording.inventory.release_transfer("p1", identity, installed=None)
    points = [await recording.call("shell", script="true") for _ in range(2)]
    kept = [len(point.record["recorded_files"]["kept_later_files"]) for point in points]
    assert kept == [20, 5]
    assert all(recording.head(f"f{n}.txt").content_retained for n in range(1, 26))


async def test_a_file_the_quota_left_with_its_hash_while_transfers_ran_keeps_its_bytes(
    recording: Recording,
) -> None:
    """Near the quota, transfers in progress charge what is left, so the room check says
    only the file's hash and size fit (``quota``). The file waits as one a busy slot left
    does: once the transfers end, a recording point keeps its bytes."""
    recording.inventory.limits = ArtifactLimits(project_bytes=100)
    running = recording.inventory.reserve_transfer(
        "p1", 98, "d" * 64, actor="s9", operation="running"
    )
    await recording.call("write_file", path="table.txt", content="1 2 3\n")
    first = recording.head("table.txt")
    assert (first.content_retained, first.content_note) == (False, "quota")
    recording.inventory.release_transfer("p1", running, installed=None)
    later = await recording.call("shell", script="true")
    (kept,) = later.record["recorded_files"]["kept_later_files"]
    assert kept["path"] == "table.txt"
    assert recording.head("table.txt").content_retained


async def test_a_result_check_keeps_the_files_that_wait_within_its_bound(
    recording: Recording, worker: tuple[str, Channel]
) -> None:
    """submit_result keeps the bytes of the files that wait within the publisher's
    ``transfer_wait`` in all, a keeping in the background included: one that takes
    longer stops there, and the result pins the file's revision that kept its hash."""
    busy = _busy(recording)
    written = await recording.call("write_file", path="table.txt", content="8 8 8\n")
    for identity in busy:
        recording.inventory.release_transfer("p1", identity, installed=None)
    _, channel = worker
    gate = asyncio.Event()
    channel.holds["GET /v1/artifacts/"] = gate  # the keeping's transfer does not end
    publisher = recording.toolbox.artifacts
    assert publisher is not None
    publisher.transfer_wait = 0.5
    outcome = Outcome(task=True)
    outcome.keeper = recording.recorder.keep_now
    await outcome.observe_tool(Transcript(context=AgentContext(messages=[])), written.record)
    try:
        submitted = outcome.submit(json.dumps({**DONE, "result_files": ["table.txt"]}))
        text, _ = await asyncio.wait_for(submitted, timeout=10)
    finally:
        gate.set()
    assert "error" not in json.loads(text), text
    (pinned,) = outcome.pinned
    assert (pinned["revision"], pinned["content_retained"]) == (1, False)


async def test_a_parent_and_a_child_keep_a_waiting_file_once(
    recording: Recording, worker: tuple[str, Channel]
) -> None:
    """A parent's and a delegated child's recorders read the session's waiting files
    alike, each with its own lock. The first to reach a file claims it in the store, so
    that the other does not capture, transfer and hold a slot for it as well: one keeps
    its bytes, and no publication is left pinned, nor any slot held."""
    busy = _busy(recording)
    await recording.call("write_file", path="table.txt", content="5 6 7\n")
    for identity in busy:
        recording.inventory.release_transfer("p1", identity, installed=None)
    url, channel = worker
    gate = asyncio.Event()
    channel.holds["GET /v1/artifacts/"] = gate  # each keeping's transfer waits

    def pinned() -> int:
        with recording.documents.control.read() as tx:
            (count,) = tx.sql.execute(
                "SELECT count(*) FROM artifact_operations WHERE state='transfer'"
            ).fetchone()
        return int(count)

    async with WorkerClient(url, TOKEN) as client:
        publisher = ArtifactPublisher(recording.inventory, client, CONTEXT, run_id="run-child")
        child = FileRecorder(publisher, ProjectFiles(recording.documents), role="delegated")
        points = [
            asyncio.create_task(recorder.record(Written(), tool_call=call, model=None))
            for recorder, call in ((recording.recorder, "call-parent"), (child, "call-child"))
        ]
        try:
            await eventually(lambda: pinned() >= 1, timeout=30)
            await asyncio.sleep(0.5)  # the other run reaches the file too, if it may
        finally:
            gate.set()
        done = await asyncio.gather(*points)
        await publisher.aclose()
    kept = [entry for recorded in done for entry in recorded.kept_later]
    assert [entry["path"] for entry in kept] == ["table.txt"]
    assert pinned() == 0
    assert _slots(recording.documents, "artifact_transfers") == []
    assert recording.head("table.txt").content_retained


async def test_a_keeping_that_slips_past_an_expired_claim_ends_as_a_reproduction(
    recording: Recording, worker: tuple[str, Channel]
) -> None:
    """A claim outlives only a run that stopped while keeping; past it another run takes
    the file over. Should the first still be keeping, both transfer: the one that commits
    second finds the bytes kept already and ends as a reproduction of that revision, its
    worker copy acknowledged, so no publication is left pinned and the review reports no
    unresolved one."""
    busy = _busy(recording)
    await recording.call("write_file", path="table.txt", content="8 7 6\n")
    for identity in busy:
        recording.inventory.release_transfer("p1", identity, installed=None)
    url, channel = worker
    gate = asyncio.Event()
    channel.holds["GET /v1/artifacts/"] = gate

    def pinned() -> int:
        with recording.documents.control.read() as tx:
            (count,) = tx.sql.execute(
                "SELECT count(*) FROM artifact_operations WHERE state='transfer'"
            ).fetchone()
        return int(count)

    async with WorkerClient(url, TOKEN) as client:
        publisher = ArtifactPublisher(recording.inventory, client, CONTEXT, run_id="run-later")
        later = FileRecorder(publisher, ProjectFiles(recording.documents), role="main")
        first = asyncio.create_task(recording.recorder.record(Written(), tool_call="a", model=None))
        try:
            await eventually(lambda: pinned() == 1, timeout=30)
            recording.clock.advance(KEEP_CLAIM_SECONDS + 1)  # the first run's claim lapses
            second = asyncio.create_task(later.record(Written(), tool_call="b", model=None))
            await eventually(lambda: pinned() == 2, timeout=30)
        finally:
            gate.set()
        done = await asyncio.gather(first, second)
        await publisher.aclose()
    with recording.documents.control.read() as tx:
        # Every keeping operation as it ended, so that a failure says which ended how.
        operations = tx.sql.execute(
            "SELECT operation,state,receipt FROM artifact_operations "
            "WHERE operation GLOB 'rec-*' ORDER BY rowid"
        ).fetchall()
    ended = "; ".join(
        f"{op[:12]} {state} {(receipt or '')[:400]}" for op, state, receipt in operations
    )
    kept = [entry for recorded in done for entry in recorded.kept_later]
    assert [entry["path"] for entry in kept] == ["table.txt"], ended
    assert pinned() == 0, ended
    with recording.documents.control.read() as tx:
        receipts = tx.sql.execute(
            "SELECT json_extract(receipt,'$.state'),json_extract(receipt,'$.reproduced') "
            "FROM artifact_operations WHERE operation GLOB 'rec-*' AND json_extract("
            "receipt,'$.worker_snapshot') IS NOT NULL ORDER BY rowid"
        ).fetchall()
    assert sorted(receipts) == [("recorded", 0), ("recorded", 1)], ended


@pytest.mark.parametrize("change", ["rewritten", "gone"])
async def test_a_waiting_file_that_can_never_be_kept_stops_waiting(
    recording: Recording, tmp_path: Path, change: str
) -> None:
    """A file a busy slot left with only its hash, then changed without a new record (a
    file request rewrote it) or gone: its bytes can never be kept. The first recording
    point that finds so says it in the store, with why, and the file waits no more, so
    that no later point or run hashes it again; its revision stays hash-only."""
    busy = _busy(recording)
    await recording.call("write_file", path="table.txt", content="3 3 3\n")
    first = recording.head("table.txt")
    for identity in busy:
        recording.inventory.release_transfer("p1", identity, installed=None)
    if change == "rewritten":
        content = base64.b64encode(b"other bytes\n").decode()
        await recording.toolbox.client.write_file(
            WriteFileRequest(context=CONTEXT, path="table.txt", content_b64=content)
        )
    else:
        (found,) = [p for p in (tmp_path / "worker").rglob("table.txt") if p.is_file()]
        found.unlink()
    await recording.call("shell", script="true")
    assert recording.inventory.waiting("p1", "s1", limit=10) == []
    reason = recording.inventory.unkept_reason("p1", first.reference)
    assert reason == (
        "the file no longer holds the bytes its revision recorded"
        if change == "rewritten"
        else "the file is gone"
    )
    assert not recording.head("table.txt").content_retained


async def test_a_file_written_in_another_environment_is_left_to_a_run_that_reaches_it(
    recording: Recording,
) -> None:
    """A delegated child in an environment of its own recorded a file by its hash only:
    a run in another environment cannot reach it, so it neither tries to keep it nor
    says it is gone; the file waits for a run that can."""
    elsewhere = CONTEXT.model_copy(update={"environment_id": "env-child"})
    publisher = recording.toolbox.artifacts
    assert publisher is not None
    source = publisher.source("call-child").model_copy(update={"context": elsewhere})
    reference, _ = recording.inventory.record_metadata(
        source, "child.txt", sha256="e" * 64, size=6, media_type="text/plain", note="admission"
    )
    await recording.call("shell", script="true")
    assert recording.inventory.unkept_reason("p1", reference) is None
    (waiting,) = recording.inventory.waiting("p1", "s1", limit=10)
    assert waiting[1].reference == reference


async def test_a_result_check_leaves_a_file_a_full_quota_cannot_keep(
    recording: Recording,
) -> None:
    """A file the quota left with only its hash, while no transfer is in progress that
    could free room: submit_result's keeping does not capture it for nothing, as its
    bytes cannot be kept until an operator frees space or raises the quota."""
    await recording.call("write_file", path="first.txt", content="the first file\n")
    used = recording.head("first.txt").reference.size
    recording.inventory.limits = ArtifactLimits(project_bytes=used)  # full
    await recording.call("write_file", path="table.txt", content="2 4 6\n")
    first = recording.head("table.txt")
    assert (first.content_retained, first.content_note) == (False, "quota")

    def operations() -> int:
        with recording.documents.control.read() as tx:
            (count,) = tx.sql.execute("SELECT count(*) FROM artifact_operations").fetchone()
        return int(count)

    before = operations()
    assert await recording.recorder.keep_now() == []
    assert operations() == before  # nothing captured
    (waiting,) = recording.inventory.waiting("p1", "s1", limit=10)
    assert waiting[1].reference == first.reference  # it waits for room


async def test_a_recording_point_keeps_a_bounded_number_of_bytes(
    recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recording point keeps the waiting files' bytes before its call's result goes
    back to the model: it keeps at most ``MAX_KEPT_BYTES`` of them (here 10), one file
    over it included so that a large one is not starved; the rest waits for the next
    point."""
    monkeypatch.setattr(recording_module, "MAX_KEPT_BYTES", 10, raising=False)
    busy = _busy(recording)
    await recording.call("shell", script="for n in 1 2 3; do echo $n$n$n$n$n > f$n.txt; done")
    for identity in busy:
        recording.inventory.release_transfer("p1", identity, installed=None)
    points = [await recording.call("shell", script="true") for _ in range(3)]
    kept = [len(point.record["recorded_files"]["kept_later_files"]) for point in points]
    assert kept == [1, 1, 1]  # 6 bytes each: a second would pass 10
    assert all(recording.head(f"f{n}.txt").content_retained for n in (1, 2, 3))


async def test_two_recording_points_at_once_keep_a_waiting_file_once(
    recording: Recording,
) -> None:
    """A job's files recorded in the background and a call's own recording can
    be two recording points at once: a file that waits is kept by one of them, once."""
    busy = _busy(recording)
    await recording.call("write_file", path="table.txt", content="8 8\n")
    assert not recording.head("table.txt").content_retained
    recording.inventory.release_transfer("p1", busy[0], installed=None)
    both = await asyncio.gather(*(recording.call("shell", script="true") for _ in range(2)))
    kept = [
        entry
        for outcome in both
        for entry in cast(dict[str, Any], outcome.record.get("recorded_files") or {}).get(
            "kept_later_files", []
        )
    ]
    assert [entry["path"] for entry in kept] == ["table.txt"]
    head = recording.head("table.txt")
    assert (head.reference.revision, head.content_retained) == (2, True)


LIVE_RUN: Final = "20261128T060000000000Z-run-live"


def _live(recording: Recording, tmp_path: Path) -> None:
    """Session s1 has a live run: its project and session exist, and the run holds the
    session's lease, renewed now by the inventory's clock."""
    with closing(ProjectStore(tmp_path)) as projects:
        projects.create("p1", "minimal", "sha256:" + "a" * 64)
        projects.open_session("p1", "s1", dedicated=False)
    now = recording.clock.now()
    _sql(
        recording.documents,
        f"INSERT INTO run_leases VALUES ('p1','s1','{LIVE_RUN}','holder','{now.isoformat()}',"
        f"{now.timestamp()})",
    )


def _stuck(recording: Recording, content: bytes) -> str:
    """A reservation from before version 95 of ``content``'s bytes, as the cluster has:
    no owner, held since the upgrade. Its identity."""
    _sql(
        recording.documents,
        "INSERT INTO artifact_transfers(identity,project,bytes,sha256,created_at) VALUES "
        f"('transfer-stuck','p1',{len(content)},'{hashlib.sha256(content).hexdigest()}',"
        f"'{recording.clock.now().isoformat()}')",
    )
    return "transfer-stuck"


async def test_a_release_leaves_a_live_runs_waiting_publish_of_the_same_bytes_alone(
    recording: Recording, tmp_path: Path
) -> None:
    """The cluster's step: an operator releases a stuck reservation of a file's bytes
    while the live run's publish of the same bytes waits for a slot. The publish is not
    failed: it takes the freed slot and keeps the bytes."""
    content = b"6 6 6\n"
    await recording.call("write_file", path="table.txt", content=content.decode())
    _live(recording, tmp_path)
    stuck = _stuck(recording, content)
    recording.inventory.reserve_transfer("p1", 1, "c" * 64, actor="s9", operation="busy")
    publisher = recording.toolbox.artifacts
    assert publisher is not None
    publisher.transfer_poll = 0.05

    def pinned() -> bool:
        with recording.documents.control.read() as tx:
            found = tx.sql.execute("SELECT 1 FROM artifact_operations WHERE state='transfer'")
            return found.fetchone() is not None

    waiting = asyncio.create_task(recording.call("publish", path="table.txt"))
    await eventually(pinned, timeout=30)
    await asyncio.sleep(0.2)  # it met both slots held, and waits
    done = release(
        recording.inventory, stuck, reason="the cluster's stuck row", apply=True,
        clock=recording.clock,
    )  # fmt: skip
    assert (done.action, done.applied, done.failed) == ("release", True, ())
    published = await waiting
    assert "error" not in json.loads(published.text), published.text


async def test_a_release_leaves_a_live_runs_keeping_of_the_same_bytes_alone(
    recording: Recording, worker: tuple[str, Channel], tmp_path: Path
) -> None:
    """An operator releases a stuck reservation of a file's bytes while the live run's
    recorder keeps the bytes of the same file, which busy slots left with only its hash,
    its transfer under way. The keeping is not failed: it commits, kept later."""
    busy = _busy(recording)
    content = b"7 7 7\n"
    await recording.call("write_file", path="table.txt", content=content.decode())
    assert not recording.head("table.txt").content_retained
    _live(recording, tmp_path)
    for identity in busy:
        recording.inventory.release_transfer("p1", identity, installed=None)
    stuck = _stuck(recording, content)
    _, channel = worker
    gate = asyncio.Event()
    channel.holds["GET /v1/artifacts/"] = gate  # the keeping's transfer waits

    def keeping() -> bool:
        return len(_slots(recording.documents, "artifact_transfers")) == 2

    point = asyncio.create_task(recording.call("shell", script="true"))
    try:
        await eventually(keeping, timeout=30)
        done = release(
            recording.inventory, stuck, reason="the cluster's stuck row", apply=True,
            clock=recording.clock,
        )  # fmt: skip
        assert (done.action, done.applied, done.failed) == ("release", True, ())
    finally:
        gate.set()  # a failed row must not hold the worker's request at teardown
    later = await point
    (kept,) = later.record["recorded_files"]["kept_later_files"]
    assert kept["path"] == "table.txt"
    assert recording.head("table.txt").content_retained


async def test_a_transfer_past_its_deadline_gives_its_slot_back_and_says_retrying_helps(
    recording: Recording, worker: tuple[str, Channel]
) -> None:
    """A live run's transfer that never ends, here the worker's stream, held, would hold
    its slot with no way out while the run lives. Past the publisher's deadline it fails:
    its reservation is given back, and the publish's error says retrying may help."""
    await recording.call("write_file", path="table.txt", content="4 4 4\n")
    _, channel = worker
    gate = asyncio.Event()
    channel.holds["GET /v1/artifacts/"] = gate  # the stream does not end
    publisher = recording.toolbox.artifacts
    assert publisher is not None
    publisher.transfer_deadline = 1.0
    try:
        published = await asyncio.wait_for(recording.call("publish", path="table.txt"), 10)
    finally:
        gate.set()
    error = json.loads(published.text)["error"]
    assert error["kind"] == "unavailable"
    assert "did not finish within 1 s, its deadline" in error["message"]
    assert error["message"].endswith("its slot is given back, and retrying may help")
    assert _slots(recording.documents, "artifact_transfers") == []


async def test_a_publish_waits_for_a_slot_transfers_in_progress_hold(
    recording: Recording,
) -> None:
    """The agent's publish meets both slots held by transfers in progress, as a job's
    files recorded in the background may hold them: it waits for one, and keeps the
    file's bytes, instead of answering with a refusal. Past its wait, the refusal says
    to retry once they finish, never that retrying will not help."""
    await recording.call("write_file", path="table.txt", content="6 6\n")
    busy = _busy(recording)
    publisher = recording.toolbox.artifacts
    assert publisher is not None
    publisher.transfer_poll = 0.05
    freeing = asyncio.create_task(_free_once_tried(recording, busy[0]))
    published = await recording.call("publish", path="table.txt")
    await freeing
    assert "error" not in json.loads(published.text), published.text
    busy.append(
        recording.inventory.reserve_transfer("p1", 1, "b" * 64, actor="s9", operation="busy-3")
    )
    publisher.transfer_wait = 0.2
    refused = await recording.call("publish", path="table.txt")
    error = json.loads(refused.text)["error"]
    assert error["kind"] == "unavailable"
    assert error["message"].endswith("they are in progress: retry when they finish")


async def test_a_result_file_a_busy_slot_left_with_its_hash_is_pinned_with_its_bytes(
    recording: Recording,
) -> None:
    """A delegated run's result file recorded by its hash while transfers in progress
    held the slots: submit_result first keeps the bytes of the files that wait, waiting
    for a slot, so that the result pins the revision with them."""
    busy = _busy(recording)
    written = await recording.call("write_file", path="table.txt", content="7 7\n")
    assert not recording.head("table.txt").content_retained
    publisher = recording.toolbox.artifacts
    assert publisher is not None
    publisher.transfer_poll = 0.05
    outcome = Outcome(task=True)
    outcome.keeper = recording.recorder.keep_now
    await outcome.observe_tool(Transcript(context=AgentContext(messages=[])), written.record)
    freeing = asyncio.create_task(_free_once_tried(recording, busy[0]))
    text, _ = await outcome.submit(json.dumps({**DONE, "result_files": ["table.txt"]}))
    await freeing
    assert "error" not in json.loads(text), text
    head = recording.head("table.txt")
    assert head.content_retained
    (pinned,) = outcome.pinned
    assert (pinned["revision"], pinned["content_retained"]) == (head.reference.revision, True)


async def test_a_kept_revision_heard_of_late_never_puts_older_bytes_back() -> None:
    """The result check hears of a kept revision at submit_result, after the run's later
    calls: it follows only the revision whose bytes it kept (``kept_for``), so a later
    revision of the path stays the one pinned, and one the check never saw, such as a
    job's file, is taken."""

    def entry(path: str, revision: int, kept: bool) -> dict[str, Any]:
        return {"path": path, "artifact_id": f"artifact-{path[0]}", "revision": revision,
                "sha256": "a" * 64, "size": 4, "content_retained": kept, "deleted": False,
                "reproduced": False}  # fmt: skip

    outcome = Outcome(task=True)
    transcript = Transcript(context=AgentContext(messages=[]))
    for files in ([entry("table.txt", 1, False)], [entry("table.txt", 3, True)]):
        await outcome.observe_tool(transcript, {"recorded_files": {"files": files}})
    late = [
        {**entry("table.txt", 2, True), "kept_for": 1},
        {**entry("n.txt", 2, True), "kept_for": 1},
    ]

    async def keeper() -> list[dict[str, Any]]:
        return late

    outcome.keeper = keeper
    text, _ = await outcome.submit(json.dumps({**DONE, "result_files": ["table.txt", "n.txt"]}))
    assert "error" not in json.loads(text), text
    pinned = {str(found["path"]): found["revision"] for found in outcome.pinned}
    assert pinned == {"table.txt": 3, "n.txt": 2}


async def test_a_file_written_but_not_recorded_is_named_so_by_the_result_check(
    recording: Recording,
) -> None:
    """A file recording left out is not a file the calls did not write: the result
    check says it was written but not recorded, and why."""
    await recording.call("write_file", path="first.txt", content="first\n")
    recording.inventory.limits = ArtifactLimits(project_revisions=1)
    written = await recording.call("write_file", path="table.txt", content="3 3\n")
    report = written.record["recorded_files"]
    reason = "the project's artifact storage is full"
    assert report["left_out"] == {reason: 1}
    assert report["unrecorded"] == [{"path": "table.txt", "reason": reason}]
    answer = await _submitted(written.record, ["table.txt"])
    (problem,) = answer["error"]["problems"]
    assert problem["at"] == "result_files"
    assert problem["problem"].startswith(f"table.txt was written but not recorded: {reason}")
    assert "wrote or published no file" not in problem["problem"]


async def test_a_deletion_left_out_is_never_named_written_but_not_recorded(
    recording: Recording,
) -> None:
    """A path the call deleted is not a file it wrote: when its tombstone cannot be
    recorded, the call's record counts the gap and names no deleted path among the files
    written but not recorded, so the result check never says it was written."""
    await recording.call("write_file", path="table.txt", content="4 4\n")
    recording.inventory.limits = ArtifactLimits(project_operations=1)  # the tombstone's is over
    deleted = await recording.call("shell", script="rm table.txt")
    report = deleted.record["recorded_files"]
    assert report["left_out"] == {"could not be recorded": 1}, report
    assert "unrecorded" not in report
    answer = await _submitted(deleted.record, ["table.txt"])
    assert "written but not recorded" not in json.dumps(answer)


async def test_a_capture_an_operator_released_is_written_but_not_recorded_on_replay(
    recording: Recording,
) -> None:
    """A call's capture failed after its blob was installed, and an operator released
    its reservation, marking the capture failed: recording the same execution again
    leaves the file out with the operator's reason, never silently."""
    _trigger(recording.documents, "BEFORE INSERT ON artifact_retention_outbox")
    written = await recording.call("shell", script="echo results > table.txt")
    assert written.record["recorded_files"]["left_out"] == {"could not be recorded": 1}
    ((identity, state),) = _slots(recording.documents, "artifact_transfers")
    assert state == "orphaned"
    # The fault still refuses the commit, so the release cannot complete the capture.
    done = release(
        recording.inventory,
        identity,
        reason="its commit keeps failing",
        apply=True,
        clock=recording.clock,
    )
    assert (done.action, done.applied, len(done.failed)) == ("release", True, 1)
    assert written.written is not None
    again = await recording.recorder.record(written.written, tool_call="call1", model=None)
    assert again.files == []
    assert again.unrecorded == {"table.txt": "released by an operator: its commit keeps failing"}


async def test_a_hash_only_record_of_kept_bytes_under_another_media_type_reproduces_them(
    recording: Recording,
) -> None:
    """The media-type rule is for kept bytes, whose acknowledgement repeats the snapshot's
    type: the same bytes recorded by their hash under another type (the recorder guesses
    in control, the worker with its own tables, an agent can name one) are a reproduction,
    so the head keeps its bytes."""
    content = "{\\rtf1 the same bytes}\n"
    await recording.call("write_file", path="notes.rtf", content=content)
    published = await recording.call("publish", path="notes.rtf", media_type="text/plain")
    assert "error" not in json.loads(published.text), published.text
    kept = recording.head("notes.rtf")
    assert (kept.reference.media_type, kept.content_retained) == ("text/plain", True)
    recording.inventory.limits = ArtifactLimits(artifact_bytes=4)  # recorded by hash only
    again = await recording.call("write_file", path="notes.rtf", content=content)
    (entry,) = again.record["recorded_files"]["files"]
    assert entry["reproduced"] is True
    head = recording.head("notes.rtf")
    assert head.reference == kept.reference
    assert head.content_retained
