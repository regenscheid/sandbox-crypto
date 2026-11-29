# SPDX-License-Identifier: MIT
"""Every file a call writes, recorded as an artifact revision by itself (research
artifacts, RA-27 to RA-35), through a real worker's HTTP API."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest
import pytest_asyncio

from sandbox_science.contracts import (
    AttemptFile,
    ErrorKind,
    Execution,
    JobAttempt,
    JobDetails,
    PublishRequest,
    ReadFileRequest,
    WriteFileRequest,
)
from sandbox_science.contracts.artifact_inventory import ArtifactRevision
from sandbox_science.contracts.worker import TERMINAL_STATES
from sandbox_science.orchestrator import recording as recording_module
from sandbox_science.orchestrator.artifact_publisher import ArtifactPublisher
from sandbox_science.orchestrator.artifacts import ArtifactInventory, ArtifactLimits
from sandbox_science.orchestrator.documents import USER, DocumentStore
from sandbox_science.orchestrator.file_settings import DEFAULT_IGNORE, ProjectFiles
from sandbox_science.orchestrator.jobs import JobNotices, JobTools
from sandbox_science.orchestrator.recording import FileRecorder, RecordedFiles, Written
from sandbox_science.orchestrator.tools import Toolbox, ToolOutcome
from sandbox_science.orchestrator.worker_client import WorkerAPIError, WorkerClient
from sandbox_science.testing import eventually

from .scripted import ToolCall
from .test_artifact_publication import CONTEXT, TOKEN
from .test_artifact_publication import worker_url as worker_url

pytestmark = pytest.mark.asyncio


@dataclass
class Recording:
    toolbox: Toolbox
    inventory: ArtifactInventory
    files: ProjectFiles
    recorder: FileRecorder
    calls: int = 0

    async def call(self, name: str, **arguments: Any) -> ToolOutcome:
        self.calls += 1
        call = ToolCall(id=f"call{self.calls}", name=name, arguments=json.dumps(arguments))
        return await self.toolbox.call(call, f"op{self.calls}", model="gateway-model")

    async def shell(self, script: str) -> ToolOutcome:
        return await self.call("shell", script=script)

    def heads(self) -> dict[str, ArtifactRevision]:
        found: dict[str, ArtifactRevision] = {}
        after = ""
        while True:
            page = self.inventory.list("p1", after=after)
            found.update({entry.path: entry for entry in page.entries})
            if page.next_after is None:
                return found
            after = page.next_after


@pytest_asyncio.fixture
async def recording(worker_url: str, tmp_path: Path) -> AsyncIterator[Recording]:
    documents = DocumentStore(tmp_path / "control.sqlite3")
    inventory = ArtifactInventory(documents, limits=ArtifactLimits(artifact_bytes=1024))
    files = ProjectFiles(documents)
    async with WorkerClient(worker_url, TOKEN) as client:
        publisher = ArtifactPublisher(inventory, client, CONTEXT, run_id="run1", alias="research")
        recorder = FileRecorder(
            publisher, files, role="delegated", parent_run="20261014T120000000000Z-root",
            delegation="dlg-1",
        )  # fmt: skip
        toolbox = Toolbox(client, CONTEXT, artifacts=publisher, recorder=recorder)
        yield Recording(toolbox, inventory, files, recorder)
        await publisher.aclose()
    documents.close()


async def test_a_calls_files_become_revisions(recording: Recording) -> None:
    outcome = await recording.shell(
        "mkdir -p notes data .cache/pip $PROJECT_SHARED && echo hello > notes/summary.md"
        " && echo cached > .cache/pip/x && head -c 2048 /dev/zero > data/big.bin"
        " && echo '@book{x}' > $PROJECT_SHARED/bibliography.bib"
    )
    report = outcome.record["recorded_files"]
    assert (report["recorded"], report["without_content"], report["deleted"]) == (3, 1, 0)
    assert json.loads(outcome.text)["recorded_files"]["recorded"] == 3  # the model is told
    heads = recording.heads()
    assert set(heads) == {
        "sessions/s1/notes/summary.md", "sessions/s1/data/big.bin", "shared/bibliography.bib",
    }  # fmt: skip
    summary = heads["sessions/s1/notes/summary.md"]
    assert recording.inventory.content("p1", summary.reference) == b"hello\n"
    big = heads["sessions/s1/data/big.bin"]
    assert (big.content_retained, big.content_note, big.reference.size) == (
        False, "too_large", 2048,
    )  # fmt: skip
    source = summary.publication
    execution = outcome.record["execution"]
    assert (source.kind, source.role, source.delegation, source.tool_call) == (
        "execution_record", "delegated", "dlg-1", "call1",
    )  # fmt: skip
    assert (source.execution_id, source.attempt_state) == (execution["execution_id"], "succeeded")
    assert source.model == "gateway-model"


async def test_deletions_and_rewrites(recording: Recording) -> None:
    await recording.shell("echo one > a.txt && echo two > b.txt && head -c 2048 /dev/zero > c.bin")
    again = await recording.call(
        "python",
        code="import os\nos.remove('a.txt')\nopen('c.bin', 'wb').write(bytes(2048))",
    )
    report = again.record["recorded_files"]
    assert (report["deleted"], report["recorded"]) == (1, 1)
    # Only c.bin, recorded by its hash: a tombstone has no content to keep or leave out.
    assert report["without_content"] == 1
    heads = recording.heads()
    assert heads["sessions/s1/a.txt"].deleted
    assert heads["sessions/s1/a.txt"].reference.revision == 2
    assert heads["sessions/s1/c.bin"].reference.revision == 1  # the same content: reproduced
    assert [f["reproduced"] for f in report["files"] if f["path"] == "c.bin"] == [True]


async def test_a_failed_calls_files_say_so(recording: Recording) -> None:
    outcome = await recording.call(
        "python", code="open('partial.csv', 'w').write('a,b\\n')\nraise ValueError('half done')"
    )
    assert outcome.record["execution"]["state"] == "failed"
    head = recording.heads()["sessions/s1/partial.csv"]
    assert head.publication.attempt_state == "failed"


async def test_write_file_is_recorded_too(recording: Recording) -> None:
    outcome = await recording.call("write_file", path="draft.md", content="# Draft\n")
    assert outcome.record["recorded_files"]["recorded"] == 1
    head = recording.heads()["sessions/s1/draft.md"]
    assert (head.publication.execution_id, head.publication.tool_call) == (None, "call1")


async def test_write_file_can_create_and_replace_shared_text_with_preconditions(
    recording: Recording,
) -> None:
    path = "shared/research.md"
    without = await recording.call("write_file", path=path, content="first")
    assert json.loads(without.text)["error"]["kind"] == "invalid_request"

    created = await recording.call("write_file", path=path, content="first", create_only=True)
    first_hash = created.record["write"]["sha256"]
    assert first_hash == recording.heads()[path].reference.sha256

    replaced = await recording.call(
        "write_file", path=path, content="second", expected_sha256=first_hash
    )
    assert replaced.record["write"]["sha256"] == recording.heads()[path].reference.sha256
    assert recording.heads()[path].reference.revision == 2
    stale = await recording.call(
        "write_file", path=path, content="third", expected_sha256=first_hash
    )
    assert json.loads(stale.text)["error"]["kind"] == "conflict"
    assert recording.heads()[path].reference.revision == 2


async def test_a_call_records_at_most_100_files(recording: Recording) -> None:
    outcome = await recording.shell(
        "mkdir -p many && for i in $(seq 1 105); do echo $i > many/$i; done"
    )
    report = outcome.record["recorded_files"]
    assert report["recorded"] == 100
    assert report["left_out"] == {"over the 100-file limit of a call": 5}
    assert len(recording.heads()) == 100


async def test_results_only_records_nothing(recording: Recording) -> None:
    change = {"expected": 0, "recording": "results", "ignore": list(DEFAULT_IGNORE)}
    recording.files.change("p1", {**change, "operation_id": "o1"}, USER)
    outcome = await recording.shell("echo x > x.txt")
    assert "recorded_files" not in outcome.record
    assert recording.heads() == {}


async def test_the_project_patterns_apply(recording: Recording) -> None:
    change = {"expected": 0, "recording": "all", "ignore": ["*.log", "scratch/"]}
    recording.files.change("p1", {**change, "operation_id": "o1"}, USER)
    await recording.shell("mkdir -p scratch .cache && echo a > run.log && echo b > scratch/c"
                          " && echo d > .cache/e && echo f > kept.txt")  # fmt: skip
    assert set(recording.heads()) == {"sessions/s1/kept.txt", "sessions/s1/.cache/e"}


async def test_the_run_keeps_its_list_of_recorded_files(recording: Recording) -> None:
    await recording.shell("echo a > a.txt && echo b > b.txt")
    hooks = [h for h in recording.toolbox.turn_hooks() if isinstance(h, RecordedFiles)]
    assert len(hooks) == 1
    summary = hooks[0].summary()
    assert isinstance(summary, dict)
    assert summary["total"] == 2
    assert [f["path"] for f in summary["files"]] == ["a.txt", "b.txt"]


async def test_the_run_keeps_its_calls_gaps(recording: Recording) -> None:
    """RA-36: the run's list says what its calls left out, by reason, over all its calls."""
    await recording.shell("mkdir -p many && for i in $(seq 1 103); do echo $i > many/$i; done")
    await recording.shell("for i in $(seq 1 102); do echo $i > many/b$i; done")
    hooks = [h for h in recording.toolbox.turn_hooks() if isinstance(h, RecordedFiles)]
    summary = hooks[0].summary()
    assert isinstance(summary, dict)
    assert summary["total"] == 200
    assert summary["gaps"] == {"over the 100-file limit of a call": 5}


async def test_a_full_budget_keeps_hashes_and_then_stops(worker_url: str, tmp_path: Path) -> None:
    documents = DocumentStore(tmp_path / "control.sqlite3")
    inventory = ArtifactInventory(
        documents, limits=ArtifactLimits(project_bytes=4, project_revisions=2)
    )
    async with WorkerClient(worker_url, TOKEN) as client:
        publisher = ArtifactPublisher(inventory, client, CONTEXT, run_id="run1")
        recorder = FileRecorder(publisher, ProjectFiles(documents))
        toolbox = Toolbox(client, CONTEXT, artifacts=publisher, recorder=recorder)
        call = ToolCall(
            id="c1",
            name="shell",
            arguments=json.dumps({"script": "echo 123456 > a; echo 2 > b; echo 3 > c"}),
        )
        outcome = await toolbox.call(call, "op1")
        await publisher.aclose()
    report = outcome.record["recorded_files"]
    assert (report["recorded"], report["without_content"]) == (2, 1)  # a is 7 bytes of 4
    assert report["left_out"] == {"the project's artifact storage is full": 1}
    notes = {e.path: e.content_note for e in inventory.list("p1").entries}
    assert notes == {"sessions/s1/a": "quota", "sessions/s1/b": None}
    documents.close()


async def test_a_pdf_helpers_files_are_recorded(recording: Recording) -> None:
    pdf_oxide = pytest.importorskip("pdf_oxide")
    client = recording.toolbox.client
    capabilities = await client.capabilities(CONTEXT.environment_id)
    toolbox = Toolbox(
        client, CONTEXT, features=capabilities.features, artifacts=recording.toolbox.artifacts,
        recorder=recording.recorder,
    )  # fmt: skip
    data = bytes(pdf_oxide.Pdf.from_markdown("# GF(17)\n\nEvery a has a^17 = a.\n").to_bytes())
    await client.write_file(
        WriteFileRequest(
            context=CONTEXT, path="note.pdf", content_b64=base64.b64encode(data).decode()
        )
    )
    arguments = {"path": "note.pdf", "page": 1, "dpi": 50}
    call = ToolCall(id="render", name="pdf_render", arguments=json.dumps(arguments))
    outcome = await toolbox.call(call, "op-render")
    assert outcome.record["recorded_files"]["recorded"] == 1
    (png,) = [path for path in recording.heads() if path.endswith(".png")]
    assert recording.heads()[png].publication.tool_call == "render"


async def test_every_file_tried_counts_toward_the_limit(
    recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*args: Any, **kwargs: Any) -> Any:
        raise WorkerAPIError(ErrorKind.UNAVAILABLE, "the worker is busy")

    monkeypatch.setattr(recording.toolbox.artifacts, "publish", refused)
    outcome = await recording.shell(
        "mkdir -p many && for i in $(seq 1 105); do echo $i > many/$i; done"
    )
    assert outcome.record["recorded_files"]["left_out"] == {
        "could not be recorded": 100, "over the 100-file limit of a call": 5,
    }  # fmt: skip


async def test_the_calls_byte_limit_counts_the_bytes_kept(
    recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that grew after its listing cannot carry a call past its limit."""
    monkeypatch.setattr(recording_module, "MAX_BYTES", 10)

    async def small(paths: Any) -> tuple[dict[str, int], dict[str, str]]:
        return dict.fromkeys(paths, 1), {}  # listed as 1 byte each: they grew

    monkeypatch.setattr(recording.recorder, "_sizes", small)
    outcome = await recording.shell("echo 1234567 > a.txt && echo 7654321 > b.txt")  # 8 bytes each
    report = outcome.record["recorded_files"]
    assert (report["recorded"], report["left_out"]) == (1, {"could not be recorded": 1})
    kept = sum(e.reference.size for e in recording.heads().values() if e.content_retained)
    assert kept <= 10


async def test_two_write_files_with_one_model_call_id_keep_both(recording: Recording) -> None:
    """Gateways that number calls per answer repeat call_0; the harness's operation differs."""
    for operation, text in (("op-a", "first"), ("op-b", "second")):
        arguments = json.dumps({"path": "notes.md", "content": text})
        call = ToolCall(id="call_0", name="write_file", arguments=arguments)
        await recording.toolbox.call(call, operation)
    head = recording.heads()["sessions/s1/notes.md"]
    assert head.reference.revision == 2
    assert recording.inventory.content("p1", head.reference) == b"second"
    empty = ToolCall(
        id="", name="write_file", arguments=json.dumps({"path": "e.md", "content": "x"})
    )
    outcome = await recording.toolbox.call(empty, "op-c")
    assert outcome.record["recorded_files"]["recorded"] == 1
    assert recording.heads()["sessions/s1/e.md"].publication.tool_call == "op-c"


async def test_tombstones_count_toward_the_limit(
    recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    await recording.shell("echo a > a && echo b > b && echo c > c")
    monkeypatch.setattr(recording_module, "MAX_FILES", 2)
    outcome = await recording.shell("rm a b c")
    report = outcome.record["recorded_files"]
    assert (report["deleted"], report["left_out"]) == (2, {"over the 100-file limit of a call": 1})
    assert "unrecorded" not in report  # a deleted path is no file written but not recorded


async def test_a_directory_that_cannot_be_listed_says_so(
    recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unlisted(*args: Any, **kwargs: Any) -> Any:
        raise WorkerAPIError(ErrorKind.UNAVAILABLE, "the executor went away")

    monkeypatch.setattr(recording.toolbox.client, "list_files", unlisted)
    outcome = await recording.shell("echo a > a.txt")
    assert outcome.record["recorded_files"]["left_out"] == {"its directory could not be listed": 1}


async def test_files_recorded_before_a_failure_stay(
    recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    await recording.shell("echo a > old.txt")

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the store went away")

    monkeypatch.setattr(recording.toolbox.artifacts, "finish_execution_deletion", broken)
    outcome = await recording.shell("echo b > new.txt && rm old.txt")
    report = outcome.record["recorded_files"]
    assert report["recorded"] == 1
    assert "RuntimeError" in report["failed"]
    assert [f["path"] for f in recording.recorder.files] == ["old.txt", "new.txt"]


async def test_a_jobs_files_are_recorded_when_the_run_sees_it_end(recording: Recording) -> None:
    client = recording.toolbox.client
    jobs = JobTools(client, CONTEXT, run_id="run1")
    jobs.recorder = recording.recorder
    script = "mkdir -p out && echo 42 > out/n.txt"
    await jobs.start(
        {"script": script, "purpose": "write n", "expected_progress": "none"}, "op-job"
    )
    (job,) = (await client.jobs(CONTEXT, limit=10)).jobs

    async def ended() -> bool:
        execution = await client.get(job.execution_id, project_id="p1")
        return execution.state in TERMINAL_STATES

    await eventually(ended, timeout=30)
    (notice,) = await jobs.notices()
    assert cast(dict[str, Any], notice["recorded_files"])["recorded"] == 1
    head = recording.heads()["sessions/s1/out/n.txt"]
    assert (head.publication.tool_call, head.publication.execution_id) == (
        "op-job", job.execution_id,
    )  # fmt: skip
    assert recording.inventory.content("p1", head.reference) == b"42\n"


def transfers(recording: Recording) -> int:
    """The project's artifact transfers held now (``ArtifactInventory.reserve_transfer``)."""
    with recording.inventory.documents.control.read() as tx:
        row = tx.sql.execute("SELECT count(*) FROM artifact_transfers WHERE project='p1'")
        return int(row.fetchone()[0])


async def test_a_stopped_runs_job_recording_finishes_and_frees_its_transfer(
    recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run stopped while its job notices record an ended job's files, after a tool
    result went on without them, stops making them as its lease ends (``JobNotices``);
    the transfer under way is the artifact publisher's own work, which finishes: the file
    is recorded and its reservation freed, so the project's two stay free for others."""
    client = recording.toolbox.client
    jobs = JobTools(client, CONTEXT, run_id="run1")
    jobs.recorder = recording.recorder
    await jobs.start(
        {"script": "mkdir -p out && echo 42 > out/n.txt", "purpose": "write n",
         "expected_progress": "none"},
        "op-job",
    )  # fmt: skip
    (job,) = (await client.jobs(CONTEXT, limit=10)).jobs

    async def ended() -> bool:
        return (await client.get(job.execution_id, project_id="p1")).state in TERMINAL_STATES

    await eventually(ended, timeout=30)
    streaming, release = asyncio.Event(), asyncio.Event()
    stream = client.stream_artifact_content

    async def held(*args: Any, **kwargs: Any) -> Any:
        streaming.set()
        await release.wait()
        return await stream(*args, **kwargs)

    monkeypatch.setattr(client, "stream_artifact_content", held)
    notices = JobNotices(jobs, max_chars=10_000)

    async def stopped() -> None:
        async with notices.lease():
            notices.making = asyncio.create_task(jobs.notices())  # as a result left it
            await asyncio.Event().wait()

    run = asyncio.create_task(stopped())
    try:
        await asyncio.wait_for(streaming.wait(), 30)
        assert transfers(recording) == 1  # the recording holds one of the project's two
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        assert notices.making is None
    finally:
        release.set()
    await eventually(lambda: transfers(recording) == 0, timeout=30)
    assert (
        recording.inventory.content("p1", recording.heads()["sessions/s1/out/n.txt"].reference)
        == b"42\n"
    )


async def test_later_run_reuses_finished_job_capture(
    recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = recording.toolbox.client
    jobs = JobTools(client, CONTEXT, run_id="run1")
    jobs.recorder = recording.recorder
    await jobs.start(
        {
            "script": "echo 42 > job-output.txt",
            "purpose": "write output",
            "expected_progress": "none",
        },
        "op-job-reused",
    )
    (job,) = (await client.jobs(CONTEXT, limit=10)).jobs

    async def ended() -> bool:
        return (await client.get(job.execution_id, project_id="p1")).state in TERMINAL_STATES

    await eventually(ended, timeout=30)
    (notice,) = await jobs.notices()
    assert cast(dict[str, Any], notice["recorded_files"])["recorded"] == 1
    original = recording.heads()["sessions/s1/job-output.txt"]

    publisher = ArtifactPublisher(recording.inventory, client, CONTEXT, run_id="run2")
    second = FileRecorder(publisher, recording.files, role="main")

    async def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a later run must not recapture a mutable worker path")

    async def no_current_paths(paths: Sequence[str]) -> tuple[dict[str, int], dict[str, str]]:
        assert not paths
        return {}, {}

    monkeypatch.setattr(publisher, "publish", forbidden)
    monkeypatch.setattr(publisher, "room", forbidden)
    monkeypatch.setattr(second, "_sizes", no_current_paths)
    try:
        execution = await client.get(job.execution_id, project_id="p1")
        again = await second.record(
            Written.of(execution), tool_call=execution.operation_id, model=None
        )
    finally:
        await publisher.aclose()

    report = again.summary()
    assert report is not None
    assert report["recorded"] == 1
    assert again.files[0]["reproduced"] is True
    assert recording.heads()["sessions/s1/job-output.txt"].reference == original.reference


async def test_later_run_cannot_recapture_unfinished_execution(recording: Recording) -> None:
    first = recording.toolbox.artifacts
    assert first is not None
    original = first.source(
        "op-job", None, kind="execution_record", execution_id="job1", attempt_state="succeeded"
    )
    recording.inventory.begin(original, "rec-unfinished", "job-output.txt", None)
    assert recording.inventory.prior_execution(original, "rec-unfinished", "job-output.txt") is None

    later = ArtifactPublisher(recording.inventory, recording.toolbox.client, CONTEXT, run_id="run2")
    try:
        same_execution = later.source(
            "op-job", None, kind="execution_record", execution_id="job1", attempt_state="succeeded"
        )
        receipt = recording.inventory.prior_execution(
            same_execution, "rec-unfinished", "job-output.txt"
        )
        assert receipt is not None
        assert receipt.receipt.state == "held"
        assert "will not be recaptured" in receipt.receipt.message
    finally:
        await later.aclose()


async def test_later_observer_recovers_capture_that_won_the_reservation_race(
    recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = recording.toolbox.client
    jobs = JobTools(client, CONTEXT, run_id="run1")
    await jobs.start(
        {
            "script": "echo race > job-race.txt",
            "purpose": "write output",
            "expected_progress": "none",
        },
        "op-job-race",
    )
    (job,) = (await client.jobs(CONTEXT, limit=10)).jobs

    async def ended() -> bool:
        return (await client.get(job.execution_id, project_id="p1")).state in TERMINAL_STATES

    await eventually(ended, timeout=30)
    execution = await client.get(job.execution_id, project_id="p1")
    written = Written.of(execution)
    publisher = ArtifactPublisher(recording.inventory, client, CONTEXT, run_id="run2")
    second = FileRecorder(publisher, recording.files, role="main")
    publish = publisher.publish
    first_recorded = False

    async def after_first_observer(*args: Any, **kwargs: Any) -> Any:
        nonlocal first_recorded
        if not first_recorded:
            first_recorded = True
            first = await recording.recorder.record(
                written, tool_call=execution.operation_id, model=None
            )
            assert first.summary() is not None
        return await publish(*args, **kwargs)

    monkeypatch.setattr(publisher, "publish", after_first_observer)
    try:
        again = await second.record(written, tool_call=execution.operation_id, model=None)
    finally:
        await publisher.aclose()

    report = again.summary()
    assert report is not None
    assert report["recorded"] == 1
    assert again.files[0]["reproduced"] is True
    assert recording.heads()["sessions/s1/job-race.txt"].reference.revision == 1


async def test_later_run_reuses_metadata_before_reading_changed_file(recording: Recording) -> None:
    recording.inventory.limits = ArtifactLimits(artifact_bytes=4)
    client = recording.toolbox.client
    jobs = JobTools(client, CONTEXT, run_id="run1")
    jobs.recorder = recording.recorder
    await jobs.start(
        {
            "script": "echo original > oversized.txt",
            "purpose": "write file",
            "expected_progress": "none",
        },
        "op-metadata",
    )
    (job,) = (await client.jobs(CONTEXT, limit=10)).jobs

    async def ended() -> bool:
        return (await client.get(job.execution_id, project_id="p1")).state in TERMINAL_STATES

    await eventually(ended, timeout=30)
    (notice,) = await jobs.notices()
    assert cast(dict[str, Any], notice["recorded_files"])["without_content"] == 1
    original = recording.heads()["sessions/s1/oversized.txt"].reference
    recording.inventory.limits = ArtifactLimits(artifact_bytes=1024)
    await recording.shell("echo changed > oversized.txt")
    changed = recording.heads()["sessions/s1/oversized.txt"].reference
    assert changed != original

    publisher = ArtifactPublisher(recording.inventory, client, CONTEXT, run_id="run2")
    later = FileRecorder(publisher, recording.files, role="main")
    try:
        execution = await client.get(job.execution_id, project_id="p1")
        replay = await later.record(
            Written.of(execution), tool_call=execution.operation_id, model=None
        )
    finally:
        await publisher.aclose()
    assert replay.files[0]["revision"] == original.revision
    assert replay.files[0]["reproduced"] is True
    assert replay.files[0]["content_retained"] is False
    assert recording.heads()["sessions/s1/oversized.txt"].reference == changed


async def test_later_run_reuses_deletion_before_tombstoning_recreated_file(
    recording: Recording,
) -> None:
    await recording.shell("echo original > recreated.txt")
    client = recording.toolbox.client
    jobs = JobTools(client, CONTEXT, run_id="run1")
    jobs.recorder = recording.recorder
    await jobs.start(
        {"script": "rm recreated.txt", "purpose": "delete file", "expected_progress": "none"},
        "op-deletion",
    )
    (job,) = (await client.jobs(CONTEXT, limit=10)).jobs

    async def ended() -> bool:
        return (await client.get(job.execution_id, project_id="p1")).state in TERMINAL_STATES

    await eventually(ended, timeout=30)
    (notice,) = await jobs.notices()
    assert cast(dict[str, Any], notice["recorded_files"])["deleted"] == 1
    tombstone = recording.heads()["sessions/s1/recreated.txt"].reference
    await recording.shell("echo new > recreated.txt")
    recreated = recording.heads()["sessions/s1/recreated.txt"].reference
    assert recreated != tombstone

    publisher = ArtifactPublisher(recording.inventory, client, CONTEXT, run_id="run2")
    later = FileRecorder(publisher, recording.files, role="main")
    try:
        execution = await client.get(job.execution_id, project_id="p1")
        replay = await later.record(
            Written.of(execution), tool_call=execution.operation_id, model=None
        )
    finally:
        await publisher.aclose()
    assert replay.files[0]["revision"] == tombstone.revision
    assert replay.files[0]["deleted"] is True
    assert recording.heads()["sessions/s1/recreated.txt"].reference == recreated


async def test_metadata_race_reuses_first_observers_receipt(
    recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    await recording.shell("echo original > raced-metadata.txt")
    path = "raced-metadata.txt"
    client = recording.toolbox.client
    first = recording.recorder
    publisher = ArtifactPublisher(recording.inventory, client, CONTEXT, run_id="run2")
    second = FileRecorder(publisher, recording.files, role="main")
    attribution = {
        "kind": "execution_record",
        "execution_id": "exec-race",
        "attempt_state": "succeeded",
    }
    original = first.publisher.source("call-race", **attribution)
    later = publisher.source("call-race", **attribution)
    begin = publisher.begin_execution_record

    async def after_first_observer(*args: Any, **kwargs: Any) -> Any:
        await first._metadata(original, "exec-race", path, "quota")
        return await begin(*args, **kwargs)

    monkeypatch.setattr(publisher, "begin_execution_record", after_first_observer)
    try:
        entry = await second._metadata(later, "exec-race", path, "quota")
    finally:
        await publisher.aclose()
    assert entry is not None
    assert entry["reproduced"] is True
    assert entry["content_retained"] is False
    assert recording.heads()["sessions/s1/raced-metadata.txt"].reference.revision == 1


async def test_deletion_race_reuses_first_observers_tombstone(
    recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    await recording.shell("echo original > raced-delete.txt")
    path = "raced-delete.txt"
    client = recording.toolbox.client
    first = recording.recorder
    publisher = ArtifactPublisher(recording.inventory, client, CONTEXT, run_id="run2")
    second = FileRecorder(publisher, recording.files, role="main")
    attribution = {
        "kind": "execution_record",
        "execution_id": "exec-delete",
        "attempt_state": "succeeded",
    }
    original = first.publisher.source("call-delete", **attribution)
    later = publisher.source("call-delete", **attribution)
    begin = publisher.begin_execution_record

    async def after_first_observer(*args: Any, **kwargs: Any) -> Any:
        await first._deletion(original, "exec-delete", path)
        return await begin(*args, **kwargs)

    monkeypatch.setattr(publisher, "begin_execution_record", after_first_observer)
    try:
        entry = await second._deletion(later, "exec-delete", path)
    finally:
        await publisher.aclose()
    assert entry is not None
    assert entry["reproduced"] is True
    assert entry["deleted"] is True
    assert recording.heads()["sessions/s1/raced-delete.txt"].reference.revision == 2


async def test_metadata_reproduction_stays_hash_only_when_head_retains_bytes(
    recording: Recording,
) -> None:
    await recording.shell("echo original > hash-only.txt")
    first = recording.recorder
    source = first.publisher.source(
        "call-hash", kind="execution_record", execution_id="exec-hash", attempt_state="succeeded"
    )
    entry = await first._metadata(source, "exec-hash", "hash-only.txt", "quota")
    assert entry is not None
    assert entry["content_retained"] is False
    publisher = ArtifactPublisher(
        recording.inventory, recording.toolbox.client, CONTEXT, run_id="run2"
    )
    try:
        later = publisher.source(
            "call-hash",
            kind="execution_record",
            execution_id="exec-hash",
            attempt_state="succeeded",
        )
        replay = await publisher.prior_execution(
            first._content_operation("exec-hash", "hash-only.txt"), "hash-only.txt", later
        )
    finally:
        await publisher.aclose()
    assert replay is not None
    assert replay.content_retained is False
    assert replay.receipt.reproduced is True


async def test_execution_record_needs_operation_room(recording: Recording) -> None:
    await recording.shell("echo original > operation-room.txt")
    recording.inventory.limits = ArtifactLimits(project_operations=1)
    assert recording.inventory.room("p1", 1, requires_operation=True) == "full"


async def test_pinned_transfer_finishes_at_operation_cap(recording: Recording) -> None:
    client = recording.toolbox.client
    jobs = JobTools(client, CONTEXT, run_id="run1")
    await jobs.start(
        {
            "script": "echo pinned > pinned.txt",
            "purpose": "write file",
            "expected_progress": "none",
        },
        "op-pinned",
    )
    (job,) = (await client.jobs(CONTEXT, limit=10)).jobs

    async def ended() -> bool:
        return (await client.get(job.execution_id, project_id="p1")).state in TERMINAL_STATES

    await eventually(ended, timeout=30)
    execution = await client.get(job.execution_id, project_id="p1")
    source = recording.recorder.publisher.source(
        execution.operation_id,
        kind="execution_record",
        role="delegated",
        parent_run="20261014T120000000000Z-root",
        delegation="dlg-1",
        execution_id=execution.execution_id,
        attempt_state="succeeded",
    )
    operation = recording.recorder._content_operation(execution.execution_id, "pinned.txt")
    recording.inventory.begin(source, operation, "pinned.txt", None)
    worker = await client.publish_snapshot(PublishRequest(context=CONTEXT, path="pinned.txt"))
    recording.inventory.pin(source, operation, "pinned.txt", None, worker)
    recording.inventory.limits = ArtifactLimits(project_operations=1)
    recorded = await recording.recorder.record(
        Written.of(execution), tool_call=execution.operation_id, model=None
    )
    report = recorded.summary()
    assert report is not None
    assert report["recorded"] == 1
    assert recording.heads()["sessions/s1/pinned.txt"].reference.sha256 == worker.sha256


async def test_replayed_bytes_reduce_remaining_capture_budget(
    recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recording_module, "MAX_BYTES", 10)
    client = recording.toolbox.client
    jobs = JobTools(client, CONTEXT, run_id="run1")
    await jobs.start(
        {
            "script": "printf 123456 > a-budget.txt; printf 123456 > b-budget.txt",
            "purpose": "write two files",
            "expected_progress": "none",
        },
        "op-two-files",
    )
    (job,) = (await client.jobs(CONTEXT, limit=10)).jobs

    async def ended() -> bool:
        return (await client.get(job.execution_id, project_id="p1")).state in TERMINAL_STATES

    await eventually(ended, timeout=30)
    execution = await client.get(job.execution_id, project_id="p1")
    real_sizes = recording.recorder._sizes

    async def first_listing(paths: Sequence[str]) -> tuple[dict[str, int], dict[str, str]]:
        sizes, gaps = await real_sizes(paths)
        sizes.pop("b-budget.txt", None)
        gaps["b-budget.txt"] = "listing unavailable"
        return sizes, gaps

    monkeypatch.setattr(recording.recorder, "_sizes", first_listing)
    first = await recording.recorder.record(
        Written.of(execution), tool_call=execution.operation_id, model=None
    )
    assert len(first.files) == 1
    monkeypatch.setattr(recording.recorder, "_sizes", real_sizes)
    second = await recording.recorder.record(
        Written.of(execution), tool_call=execution.operation_id, model=None
    )
    assert [(entry["path"], entry["content_retained"]) for entry in second.files] == [
        ("a-budget.txt", True),
        ("b-budget.txt", False),
    ]


async def test_code_reaches_the_shared_area_the_file_tools_name(recording: Recording) -> None:
    """The file and PDF tools' shared/ is $PROJECT_SHARED in code; a relative shared/ in
    code is a folder of the session's own, and each code tool says so (lab 38)."""
    described = {spec.name: spec.description for spec in recording.toolbox.specs}
    assert all("$PROJECT_SHARED" in described[name] for name in ("shell", "python"))
    await recording.shell(
        "mkdir -p $PROJECT_SHARED/papers shared && echo project > $PROJECT_SHARED/papers/p.txt"
        " && echo session > shared/local.txt"
    )
    found = await recording.call("read_file", path="shared/papers/p.txt")
    assert "project" in found.text
    missing = await recording.call("read_file", path="shared/local.txt")
    assert "session" not in missing.text
    assert "shared/papers/p.txt" in recording.heads()


async def test_an_import_is_anchored_on_its_files_revision(
    recording: Recording, tmp_path: Path
) -> None:
    """M2 of #457's review (CM-9, the coordinator's decision): a results file a call wrote
    is imported as observed, anchored on the revision the call recorded and the line; a
    file no call recorded is recorded at import and imported as interpreted on it."""
    from sandbox_science.orchestrator.ledger import Ledger
    from sandbox_science.orchestrator.ledger.tool import LedgerTool
    from sandbox_science.orchestrator.projects import ProjectStore

    projects = ProjectStore(tmp_path)
    projects.create("p1", "minimal", "sha256:" + "a" * 64)
    projects.open_session("p1", "s1", dedicated=False)
    projects.close()
    client = recording.toolbox.client
    ledgers = LedgerTool(
        Ledger(recording.files.documents), CONTEXT, run_id="run1", role="main",
        read=client.read_file,
    )  # fmt: skip
    ledgers.recorder = recording.recorder

    def line(n: int) -> str:
        change = {"type": "issue", "title": f"Order {n}", "statement": f"Is the order {n}?"}
        return json.dumps({"operation_id": f"op-{n}", "reason": "Ran.", "changes": [change]})

    async def imported(path: str, n: int) -> tuple[str | None, list[dict[str, Any]]]:
        read = await client.read_file(ReadFileRequest(context=CONTEXT, path=path))
        text, _ = await ledgers.call(
            "ledger_import", {"path": path, "sha256": read.sha256}, operation=f"import-{n}",
            call_id=f"import-{n}", model="m",
        )  # fmt: skip
        assert json.loads(text).get("lines") == 1, text
        view = ledgers.ledger.entry("p1", f"I-{n}")
        return view.basis, view.anchors

    await recording.shell(f"echo '{line(1)}' > ran.jsonl")
    head = recording.heads()["sessions/s1/ran.jsonl"]
    assert await imported("ran.jsonl", 1) == (
        "observed",
        [{"artifact": head.reference.artifact_id, "revision": 1, "line": 1,
          "sha256": head.reference.sha256}],
    )  # fmt: skip
    data = base64.b64encode(f"{line(2)}\n".encode()).decode()
    await client.write_file(WriteFileRequest(context=CONTEXT, path="put.jsonl", content_b64=data))
    assert "sessions/s1/put.jsonl" not in recording.heads()
    basis, anchors = await imported("put.jsonl", 2)
    put = recording.heads()["sessions/s1/put.jsonl"]
    assert put.publication.execution_id is None
    assert (basis, anchors[0]["artifact"]) == ("interpreted", put.reference.artifact_id)


async def test_a_restarted_jobs_files_are_every_attempts_still_there(
    recording: Recording,
) -> None:
    """Attempt 1 wrote result.txt, both.txt, removed.txt, changed.txt and gone.txt, and was
    lost; attempt 2 resumed, skipped result.txt, rewrote both.txt and deleted removed.txt;
    meanwhile another writer changed changed.txt and removed gone.txt."""
    first = {"result.txt": b"r1\n", "both.txt": b"b1\n", "removed.txt": b"x\n"}
    first |= {"changed.txt": b"c1\n", "gone.txt": b"g\n"}
    client = recording.toolbox.client
    for name, body in first.items():  # the platform's writes, not a call's: nothing recorded
        await client.write_file(
            WriteFileRequest(
                context=CONTEXT, path=name, content_b64=base64.b64encode(body).decode()
            )
        )
    outcome = await recording.shell("true")  # the job's execution: it recorded nothing
    files = tuple(
        AttemptFile(path=name, size=len(body), sha256=hashlib.sha256(body).hexdigest())
        for name, body in first.items()
    )
    await recording.shell(
        "printf 'b2\\n' > both.txt && rm removed.txt gone.txt && printf 'c2\\n' > changed.txt"
    )
    base = Execution.model_validate(outcome.record["execution"])
    lost = JobAttempt(
        attempt=1,
        attempt_id="att-1",
        sent=True,
        started_at=base.submitted_at,
        lost_at=base.submitted_at,
        reason="the sandbox executor incarnation stopped during this attempt",
        stdout_path=f".jobs/{base.execution_id}/stdout.log",
        stderr_path=f".jobs/{base.execution_id}/stderr.log",
        survived=files,
    )
    job = JobDetails(
        purpose="sweep",
        expected_progress="cells",
        timeout_seconds=3600,
        stdout_path=f".jobs/{base.execution_id}/attempt-2/stdout.log",
        stderr_path=f".jobs/{base.execution_id}/attempt-2/stderr.log",
        restart=True,
        attempt=2,
        attempts=(lost,),
    )
    assert base.result is not None
    execution = base.model_copy(
        update={
            "kind": "job",
            "job": job,
            "result": base.result.model_copy(
                update={"written_files": ("both.txt",), "deleted_files": ("removed.txt",)}
            ),
        }
    )
    written = Written.of(execution)
    assert written.earlier == {
        name: (1, file.sha256)
        for name, file in zip(first, files, strict=True)
        if name != "both.txt"
    }
    recorded = await recording.recorder.record(written, tool_call="op-job", model=None)
    by_path = {entry["path"]: entry for entry in recorded.files}
    assert by_path["result.txt"]["attempt"] == 1  # attempt 1's, never rewritten
    assert by_path["result.txt"]["sha256"] == files[0].sha256
    assert by_path["both.txt"]["attempt"] == 2  # rewritten by the later attempt
    assert "changed.txt" not in by_path
    assert "gone.txt" not in by_path
    assert recorded.left_out["written by attempt 1, gone by the job's end"] == 2
    assert recorded.left_out["written by attempt 1, changed since by a writer not the job's"] == 1
