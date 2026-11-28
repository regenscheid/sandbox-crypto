# SPDX-License-Identifier: MIT
"""Every file a call writes, recorded as an artifact revision by itself (research
artifacts, RA-27 to RA-35).

After a call ends, the recorder takes the files the worker reported written and
deleted, leaves out the project's ignore patterns, and records each one: its bytes up
to 1 GiB while the project's budget allows and a transfer of them is admitted,
otherwise its hash and size, with the reason; a deleted artifact gets a tombstone. One
call records at most 100 files and 2 GiB of bytes; what it leaves out, and why, is
reported with the call, and the call's record names each file it wrote that was left
out, with its reason.
A file recorded by its hash and size for want of a transfer slot or quota waits for its
bytes: a later recording point of any run of the session keeps them once there is room
(``FileRecorder``).
A project that records results only records nothing here. The worker reported the
files written while the call ran; that is what a revision says, never that the call
wrote them (RA-34). Files the worker did not attribute to the call, and any file in
another session's upload area, are not recorded as the call's.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import posixpath
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from sandbox_science.contracts import (
    ErrorKind,
    Execution,
    ExecutionState,
    FileEntry,
    ListFilesRequest,
    PublishRequest,
    ReadFileRequest,
)
from sandbox_science.contracts.artifact_inventory import (
    NOT_KEPT,
    ArtifactPublicationSource,
    ArtifactReceipt,
    ArtifactRevision,
    ArtifactRevisionRef,
    ContentNote,
    artifact_path,
)
from sandbox_science.contracts.context import other_sessions_upload

from . import jsontext
from .artifact_publisher import ArtifactPublisher
from .artifacts import RELEASED, ExecutionReplay
from .documents.errors import DocumentError
from .file_settings import IgnoreRules, ProjectFiles
from .hooks import TurnHook
from .worker_client import WorkerAPIError

_log = logging.getLogger(__name__)

MAX_FILES: Final = 100
"""Files one call records (RA-30)."""
MAX_BYTES: Final = 2 * 1024**3
"""Bytes one call records (RA-30)."""
MAX_HASHED: Final = 4 * 1024**3
"""The largest file hashed; a larger one is a gap (RA-31)."""
MAX_LISTED: Final = 200
"""Recorded files a run keeps the list of (RA-36)."""
MAX_REASON: Final = 600
"""Characters of the reason a call's record gives for one file it left out."""
MAX_KEPT: Final = 20
"""Files one recording point keeps the bytes of, which a call of the session recorded
by their hash and size only, for want of a transfer slot or quota (``FileRecorder``)."""
MAX_KEPT_BYTES: Final = 256 * 1024**2
"""Bytes of such files one recording point keeps, before its call's result goes back to
the model; one file over it is kept alone, so that a large file is not starved."""
MAX_SCANNED: Final = 200
"""Such files one recording point reads, to keep the bytes of those there is room for."""
MAX_KEEP_TRIES: Final = 3
"""Publications that try to keep one such file's bytes in a run, after which the run
leaves the file to a later one."""
_TERMINAL: Final = {
    ExecutionState.SUCCEEDED: "succeeded",
    ExecutionState.FAILED: "failed",
    ExecutionState.TIMED_OUT: "timed_out",
    ExecutionState.CANCELLED: "cancelled",
    ExecutionState.LOST: "lost",
}


@dataclass(frozen=True)
class Written:
    """The files a call changed, as the worker reported them."""

    paths: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    incomplete: bool = False
    """The worker's lists were cut short: some files may be missing from them."""
    execution: Execution | None = None
    unattributed: int = 0
    """Files that changed while the call ran that the worker did not attribute to it."""
    earlier: dict[str, tuple[int, str | None]] = field(
        default_factory=dict[str, tuple[int, str | None]]
    )
    """A restarted job's files that a lost attempt wrote and no later attempt wrote, each
    with that attempt and the digest the next attempt found."""
    attempt: int | None = None
    """A restarted job's last attempt, which wrote ``paths`` but those in ``earlier``."""

    @classmethod
    def of(cls, execution: Execution) -> Written:
        result = execution.result
        if result is None:
            return cls(execution=execution)
        paths = attributed(execution, result.written_files)
        deleted = attributed(execution, result.deleted_files)
        earlier = earlier_files(execution, paths)
        job = execution.job
        return cls(
            (*paths, *(path for path in earlier if path not in paths)),
            deleted,
            result.written_files_truncated
            or result.deleted_files_truncated
            or any(
                attempt.survived is None or attempt.survived_truncated
                for attempt in (job.attempts if job is not None else ())
            ),
            execution,
            len(attributed(execution, result.unattributed_files))
            + sum(len(a.survived_unattributed) for a in (job.attempts if job else ())),
            earlier,
            job.attempt if job is not None and job.attempts else None,
        )


def earlier_files(execution: Execution, later: Sequence[str]) -> dict[str, tuple[int, str | None]]:
    """The files a restarted job's lost attempts wrote that no later attempt wrote
    (``later``, the last attempt's): each by the latest attempt that wrote it, with the
    digest the next attempt found. One a later attempt deleted is among them: it is
    reported as written and gone."""
    job = execution.job
    found: dict[str, tuple[int, str | None]] = {}
    for attempt in job.attempts if job is not None else ():
        for file in attempt.survived or ():
            if file.path not in later and attributed(execution, (file.path,)):
                found[file.path] = (attempt.attempt, file.sha256)
    return found


def attributed(execution: Execution, paths: Sequence[str]) -> tuple[str, ...]:
    """The ``paths`` an execution's result names that can be its own: never a file in
    another session's upload area, whatever the worker reported."""
    session = execution.context.session_id
    return tuple(path for path in paths if not other_sessions_upload(session, path))


@dataclass
class Recorded:
    """What one call's files became: revisions, tombstones and the files left out."""

    files: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    left_out: Counter[str] = field(default_factory=Counter[str])
    """Files not recorded, by reason."""
    unrecorded: dict[str, str] = field(default_factory=dict[str, str])
    """Up to ``MAX_FILES`` of the files the call wrote that were left out, each with its
    reason, for the call's record: the files it wrote that no revision names
    (``unrecorded``). A path it deleted is counted in ``left_out`` only."""
    incomplete: bool = False
    failed: str | None = None
    """Why recording stopped part way; the files recorded before stay."""
    unattributed: int = 0
    """Files not recorded as the call's, since the worker did not attribute them to it."""
    kept_later: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    """Files earlier calls recorded by their hash and size only, for want of a transfer
    slot, whose bytes this recording point kept: each its new revision's entry, with
    ``kept_for`` the revision that kept only the hash."""

    def leave(
        self,
        paths: Sequence[str],
        reason: str,
        detail: str | None = None,
        *,
        written: bool = True,
    ) -> None:
        """``paths`` are left out for ``reason``, which counts them; each one the call
        wrote is named in its record with ``detail`` too, such as what the store said. A
        path it deleted (``written`` false) is counted only: it is no file written but not
        recorded."""
        if not paths:
            return
        self.left_out[reason] += len(paths)
        if not written:
            return
        said = f"{reason}: {detail}" if detail else reason
        for path in paths[: max(0, MAX_FILES - len(self.unrecorded))]:
            self.unrecorded.setdefault(path, said[:MAX_REASON])

    def listed(self) -> list[dict[str, str]]:
        """The files left out, as the call's record names them."""
        return [{"path": path, "reason": reason} for path, reason in self.unrecorded.items()]

    def summary(self) -> dict[str, Any] | None:
        """The call's report for the model and its record; ``None`` when nothing happened."""
        if not (
            self.files
            or self.left_out
            or self.incomplete
            or self.failed
            or self.unattributed
            or self.kept_later
        ):
            return None
        report: dict[str, Any] = {
            "recorded": sum(1 for f in self.files if not f["deleted"]),
            "deleted": sum(1 for f in self.files if f["deleted"]),
            "without_content": sum(
                1 for f in self.files if not f["deleted"] and not f["content_retained"]
            ),
        }
        if self.left_out:
            report["left_out"] = dict(self.left_out)
        if self.incomplete:
            report["incomplete"] = "the worker's list of changed files was cut short"
        if self.failed:
            report["failed"] = self.failed
        if self.unattributed:
            report["not_attributed"] = (
                f"{self.unattributed} files changed while the call ran that a file request or "
                "another session's call may have written; not recorded as this call's"
            )
        if self.kept_later:
            report["kept_later"] = len(self.kept_later)
        return report


class FileRecorder:
    """Records a run's calls' files through its artifact publisher (RA-27)."""

    def __init__(
        self,
        publisher: ArtifactPublisher,
        settings: ProjectFiles,
        *,
        role: str = "main",
        parent_run: str | None = None,
        delegation: str | None = None,
    ) -> None:
        self.publisher, self.settings = publisher, settings
        self.client, self.context = publisher.client, publisher.context
        self.role, self.parent_run, self.delegation = role, parent_run, delegation
        self.files: list[dict[str, Any]] = []
        """Up to ``MAX_LISTED`` of the run's recorded files, for its record (RA-36)."""
        self.total = 0
        self.gaps: Counter[str] = Counter()
        """The calls' gaps, by reason: files left out, lists the worker cut short
        (``incomplete``) and recordings that stopped part way (``failed``)."""
        self._tries: Counter[tuple[str, int]] = Counter()
        """The publications this run made to keep each waiting revision's bytes."""
        self._after = 0
        """The row after which the next recording point reads the waiting files, so that
        each in turn is tried however many wait."""
        self.kept: list[dict[str, Any]] = []
        """Up to ``MAX_LISTED`` of the run's revisions that kept the bytes of a file
        recorded by its hash only, at any recording point (``keep_now``)."""
        self._keeping = asyncio.Lock()
        """One keeping of waiting files at a time: a job's files are recorded in the
        background while later calls' are."""

    async def record(
        self,
        written: Written,
        *,
        tool_call: str,
        model: str | None,
        operation: str | None = None,
    ) -> Recorded:
        """Record one call's files; failures leave gaps and never fail the call, and the
        files recorded before a failure stay recorded and reported. ``operation`` keys a
        call without an execution, such as ``write_file`` (the harness's operation ID)."""
        recorded = Recorded(incomplete=written.incomplete, unattributed=written.unattributed)
        try:
            if written.paths or written.deleted:
                await self._record(written, recorded, tool_call, model, operation)
            kept = sum(int(e["size"]) for e in recorded.files if e["content_retained"])
            await self._keep_later(
                recorded.kept_later, MAX_BYTES - kept, wait=0.0, point_bytes=MAX_KEPT_BYTES
            )
        except Exception as error:  # recording never costs the call its result
            _log.exception("recording the files of call %s stopped", tool_call)
            recorded.failed = f"recording stopped part way ({type(error).__name__})"
        finally:
            if written.attempt is not None:
                # A restarted job's files, each by the attempt that wrote it.
                for entry in recorded.files:
                    writer = written.earlier.get(str(entry["path"]))
                    entry["attempt"] = writer[0] if writer is not None else written.attempt
            self._listed([*recorded.files, *recorded.kept_later])
            self.gaps.update(recorded.left_out)
            self.gaps.update(
                ["incomplete"] * recorded.incomplete + ["failed"] * bool(recorded.failed)
            )
        return recorded

    def _listed(self, entries: Sequence[dict[str, Any]]) -> None:
        """The run's list takes revisions it recorded (RA-36); ``kept`` those that kept
        the bytes of a file recorded by its hash only."""
        self.total += len(entries)
        self.files.extend(entries[: max(0, MAX_LISTED - len(self.files))])
        later = [entry for entry in entries if "kept_for" in entry]
        self.kept.extend(later[: max(0, MAX_LISTED - len(self.kept))])

    async def keep_now(self) -> list[dict[str, Any]]:
        """Keep the bytes of the session's files that wait, each publication waiting for a
        slot that transfers in progress hold, all of it within the publisher's
        ``transfer_wait``, waiting for a keeping in the background included: what a
        delegated run does before its result is checked, so that a result file a busy slot
        left with only its hash pins its bytes. A file not kept by then stays hash-only.
        The entries of every revision this run kept such bytes in (``kept``), at this
        point or an earlier one, a job's recording in the background included."""
        kept: list[dict[str, Any]] = []
        bound = self.publisher.transfer_wait
        try:
            async with asyncio.timeout(bound):
                await self._keep_later(kept, MAX_BYTES, wait=bound)
        except TimeoutError:
            _log.warning("keeping the bytes of the files that wait stopped after %.0f s", bound)
        self._listed(kept)
        return list(self.kept)

    async def _keep_later(
        self,
        kept: list[dict[str, Any]],
        budget: int,
        *,
        wait: float,
        point_bytes: int | None = None,
    ) -> None:
        """At a recording point, keep the bytes of the session's files that a call of any
        of its runs, a job's recording in the background included, recorded by their hash
        and size only for want of a transfer slot or quota, as many as ``MAX_KEPT``, while
        there is room; those it cannot keep now wait for a later point, of this run or a
        later one, a Resume included. ``kept`` takes each new revision's entry as it
        commits; the bytes count against ``budget``, and a recording point keeps at most
        ``point_bytes`` of them, one larger file alone. With ``wait``, a file the slots or
        the quota do not admit now is tried anyway, its publication waiting for them."""
        async with self._keeping:
            found = await self.publisher.waiting(after=self._after, limit=MAX_SCANNED)
            if not found and self._after:
                found = await self.publisher.waiting(limit=MAX_SCANNED)
            self._after = found[-1][0] if len(found) == MAX_SCANNED else 0
            tried = 0
            for index, (_, revision) in enumerate(found):
                if tried >= MAX_KEPT:
                    self._after = found[index - 1][0]  # the rest are first at the next point
                    break
                reference = revision.reference
                done_bytes = sum(int(entry["size"]) for entry in kept)
                if (
                    self._tries[(reference.artifact_id, reference.revision)] >= MAX_KEEP_TRIES
                    or reference.size > budget
                    or (
                        point_bytes is not None
                        and done_bytes > 0
                        and done_bytes + reference.size > point_bytes
                    )
                    # Only a run in the environment the file was written in can reach it.
                    or revision.publication.context.environment_id != self.context.environment_id
                ):
                    continue
                requires = revision.publication.execution_id is not None
                try:
                    room = await self.publisher.room(reference.size, requires_operation=requires)
                except (DocumentError, ValueError) as error:
                    _log.warning("keeping the bytes of %s failed: %s", revision.path, error)
                    return
                if room == "full" or (room != "content" and wait <= 0):
                    continue  # still no room: a later point tries again
                if room == "metadata" and not await self.publisher.fits_after(reference):
                    continue  # the quota is full, and no transfer in progress can free it
                if not await self.publisher.claim_keeping(reference):
                    continue  # another run of the session keeps it, or it cannot be kept
                tried += 1
                try:
                    done = await self._try_keep(revision, budget, wait=wait)
                finally:
                    await self.publisher.release_keeping(reference)
                if done is not None:
                    budget -= reference.size
                    kept.append(done)

    async def _unkeepable(self, reference: ArtifactRevisionRef, path: str, reason: str) -> None:
        """The file's bytes can no longer be kept: say so in the store, so that no run of
        the session hashes it again; its revision stays hash-only."""
        _log.warning("the bytes of %s can no longer be kept: %s", path, reason)
        await self.publisher.unkeepable(reference, reason)

    async def _try_keep(
        self, revision: ArtifactRevision, budget: int, *, wait: float
    ) -> dict[str, Any] | None:
        """``_keep``, whose failure leaves the file to a later point."""
        try:
            return await self._keep(revision, budget, wait=wait)
        except (WorkerAPIError, DocumentError, ValueError) as error:
            _log.warning("keeping the bytes of %s failed: %s", revision.path, error)
            return None

    async def _keep(
        self, revision: ArtifactRevision, budget: int, *, wait: float
    ) -> dict[str, Any] | None:
        """Keep the bytes of a file a call recorded by its hash and size only, while that
        revision is its path's head and the file still holds them: a new revision of the
        same bytes, with them (bytes kept now are no reproduction of a revision that kept
        only a hash), under an operation of its own and the attribution of the call that
        wrote the file. Its entry, or ``None`` when it is not kept now. A publication
        that cannot finish is ended by the publisher, failed, so that nothing stays pinned
        while the file waits; one that finds another run kept the bytes first is a
        reproduction of its revision."""
        reference = revision.reference
        path = _workspace(revision.path, self.context.session_id)
        heads, _, _ = await self.publisher.find(path=path)
        head = heads[0] if heads else None
        if head is None or head.reference != reference or head.content_retained or head.deleted:
            return None  # a later revision is the head
        key = (reference.artifact_id, reference.revision)
        self._tries[key] += 1
        try:
            content = await self.client.read_file(
                ReadFileRequest(context=self.context, path=path, length=0)
            )
        except WorkerAPIError as error:
            if error.kind is not ErrorKind.NOT_FOUND:
                raise
            await self._unkeepable(reference, path, "the file is gone")
            return None
        if (content.sha256, content.size) != (reference.sha256, reference.size):
            await self._unkeepable(
                reference, path, "the file no longer holds the bytes its revision recorded"
            )
            return None
        operation = (
            "rec-"
            + hashlib.sha256(
                f"{reference.artifact_id}\0{reference.revision}\0kept\0"
                f"{self.publisher.run_id}\0{self._tries[key]}".encode()
            ).hexdigest()[:40]
        )
        like = revision.publication
        outcome = await self.publisher.publish(
            PublishRequest(context=self.context, path=path),
            operation,
            tool_call=like.tool_call,
            model=like.model,
            max_bytes=budget,
            wait=wait,
            keeps=reference,
            like=like,
        )
        receipt = outcome.receipt
        if receipt.state != "recorded" or receipt.revision is None:
            return None  # the publisher ended it: nothing stays pinned while the file waits
        if receipt.worker_snapshot is None or receipt.reproduced:
            return None  # another run kept these bytes first
        _log.info("kept the bytes of %s, recorded by their hash only", path)
        entry = _entry(path, receipt.revision, reproduced=receipt.reproduced)
        return {**entry, "kept_for": reference.revision}

    async def _record(
        self,
        written: Written,
        recorded: Recorded,
        tool_call: str,
        model: str | None,
        operation: str | None,
    ) -> None:
        try:
            settings = self.settings.get(self.context.project_id)
        except DocumentError:
            _log.exception("the project's file settings could not be read")
            recorded.leave(written.paths, "settings unavailable")
            recorded.leave(written.deleted, "settings unavailable", written=False)
            return
        if settings.recording == "results":
            return
        rules = IgnoreRules(settings.ignore)
        # Matching is bounded, but a thousand paths are still kept off the event loop.
        paths, unusable = await asyncio.to_thread(_kept, rules, written.paths)
        gone, unusable_gone = await asyncio.to_thread(_kept, rules, written.deleted)
        recorded.leave(unusable, "a name no artifact can have")
        recorded.leave(unusable_gone, "a name no artifact can have", written=False)
        execution = written.execution
        attribution: dict[str, Any] = {
            "kind": "execution_record",
            "role": self.role,
            "parent_run": self.parent_run,
            "delegation": self.delegation,
        }
        if execution is not None:
            attribution["execution_id"] = execution.execution_id
            attribution["attempt_state"] = _TERMINAL.get(execution.state)
        source = self.publisher.source(tool_call, model, **attribution)
        key = execution.execution_id if execution is not None else operation or tool_call
        prior: dict[str, ExecutionReplay] = {}
        if execution is not None:
            for path in paths[:MAX_FILES]:
                operation_id = self._content_operation(key, path)
                try:
                    receipt = await self.publisher.prior_execution(operation_id, path, source)
                except (DocumentError, ValueError) as error:
                    _log.warning("recording %s could not reuse its capture: %s", path, error)
                    receipt = ExecutionReplay(
                        ArtifactReceipt(
                            state="held",
                            operation_id=operation_id,
                            message="existing execution capture has a different identity",
                        )
                    )
                if receipt is not None:
                    prior[path] = receipt
        for path in [p for p in paths if p in written.earlier and p not in prior]:
            refusal = await self._unchanged(path, written.earlier[path])
            if refusal is not None:
                recorded.leave([path], refusal)
                paths.remove(path)
        sizes, unlisted = await self._sizes([path for path in paths if path not in prior])
        budget = MAX_BYTES
        limit = self.publisher.inventory.limits.artifact_bytes
        attempts = 0
        for index, path in enumerate(paths):
            if attempts >= MAX_FILES:
                recorded.leave(paths[index:], "over the 100-file limit of a call")
                break
            attempts += 1  # every file tried counts, recorded or not
            replay = prior.get(path)
            if replay is not None:
                if replay.resume_original_transfer:
                    try:
                        entry = await self._content(
                            path, key, tool_call, model, attribution, budget
                        )
                    except (WorkerAPIError, DocumentError, ValueError) as error:
                        _log.warning("resuming recorded transfer %s failed: %s", path, error)
                        recorded.leave([path], "could not be recorded", str(error))
                        continue
                    if isinstance(entry, str):
                        recorded.leave([path], "original transfer remains held", entry)
                    else:
                        if entry["content_retained"]:
                            budget -= entry["size"]
                        recorded.files.append(entry)
                    continue
                receipt = replay.receipt
                if receipt.state == "recorded" and receipt.revision is not None:
                    entry = _entry(
                        path,
                        receipt.revision,
                        reproduced=receipt.reproduced,
                        retained=replay.content_retained,
                        deleted=replay.deleted,
                    )
                    if entry["content_retained"]:
                        budget = max(0, budget - entry["size"])
                    recorded.files.append(entry)
                elif receipt.state != "failed" or receipt.message.startswith(RELEASED):
                    # A failed receipt is a deletion's no-op, unless an operator released
                    # the transfer the capture held: then the file was written, not recorded.
                    recorded.leave([path], receipt.message or "execution capture unavailable")
                continue
            size = sizes.get(path)
            if size is None:
                recorded.leave([path], unlisted.get(path, "gone, or not a regular file"))
                continue
            if size > MAX_HASHED:
                recorded.leave([path], "larger than 4 GiB")
                continue
            try:
                room = await self.publisher.room(size, requires_operation=execution is not None)
                if room == "full":
                    recorded.leave(paths[index:], "the project's artifact storage is full")
                    break
                if room == "content" and size > budget:
                    room = "metadata"
                note: ContentNote = (
                    "too_large" if size > limit else "admission" if room == "admission" else "quota"
                )
                entry = await (
                    self._content(path, key, tool_call, model, attribution, budget)
                    if room == "content"
                    else self._metadata(source, key, path, note)
                )
            except (WorkerAPIError, DocumentError, ValueError) as error:
                _log.warning("recording %s failed: %s", path, error)
                recorded.leave([path], "could not be recorded", str(error))
                continue
            if entry is None or isinstance(entry, str):
                recorded.leave([path], "could not be recorded", entry)
                continue
            if entry["content_retained"]:
                budget -= entry["size"]  # the bytes kept, which the transfer bounded
            recorded.files.append(entry)
        for index, path in enumerate(gone):
            if attempts >= MAX_FILES:
                recorded.leave(gone[index:], "over the 100-file limit of a call", written=False)
                break
            attempts += 1
            try:
                entry = await self._deletion(source, key, path)
            except (DocumentError, ValueError) as error:
                _log.warning("recording the deletion of %s failed: %s", path, error)
                recorded.leave([path], "could not be recorded", str(error), written=False)
                continue
            if entry is not None:
                recorded.files.append(entry)

    async def _unchanged(self, path: str, written: tuple[int, str | None]) -> str | None:
        """Why a lost attempt's file is not recorded as its revision: it is gone, or no
        longer the bytes the worker hashed when the next attempt found it; None to record."""
        attempt, digest = written
        if digest is None:
            return f"written by attempt {attempt}, too large to hash when the next started"
        try:
            content = await self.client.read_file(
                ReadFileRequest(context=self.context, path=path, length=0)
            )
        except WorkerAPIError:
            return f"written by attempt {attempt}, gone by the job's end"
        if content.sha256 != digest:
            return f"written by attempt {attempt}, changed since by a writer not the job's"
        return None

    async def _sizes(self, paths: Sequence[str]) -> tuple[dict[str, int], dict[str, str]]:
        """Each regular file's size, from one listing of each directory, and why the
        others have none."""
        sizes: dict[str, int] = {}
        unlisted: dict[str, str] = {}
        for directory in sorted({posixpath.dirname(p) or "." for p in paths[: MAX_FILES * 2]}):
            here = [p for p in paths if (posixpath.dirname(p) or ".") == directory]
            try:
                listing = await self.client.list_files(
                    ListFilesRequest(context=self.context, path=directory)
                )
            except (WorkerAPIError, ValueError) as error:
                _log.warning("listing %s failed: %s", directory, error)
                unlisted.update(dict.fromkeys(here, "its directory could not be listed"))
                continue
            entries: dict[str, FileEntry] = {e.name: e for e in listing.entries}
            for path in here:
                entry = entries.get(posixpath.basename(path))
                if entry is not None and entry.type == "file":
                    sizes[path] = entry.size
                elif entry is None and listing.truncated:
                    unlisted[path] = "its directory's listing was cut short"
        return sizes, unlisted

    async def _content(
        self,
        path: str,
        key: str,
        tool_call: str,
        model: str | None,
        attribution: dict[str, Any],
        budget: int,
    ) -> dict[str, Any] | str:
        """The file's revision with its bytes; when the store's transfer admission or
        quota refuses them, its revision by the hash and size the worker's snapshot gave,
        which says why the bytes were not kept (RA-31, RA-32); else why it was held."""
        artifact_path(path)
        operation = self._content_operation(key, path)
        outcome = await self.publisher.publish(
            PublishRequest(context=self.context, path=path),
            operation,
            tool_call=tool_call,
            model=model,
            attribution=attribution,
            max_bytes=budget,  # a grown file cannot pass the call's limit
        )
        receipt = outcome.receipt
        source = self.publisher.source(tool_call, model, **attribution)
        if receipt.state != "recorded" and "publisher binding" in receipt.message:
            replay = await self.publisher.prior_execution(operation, path, source)
            if replay is not None:
                receipt = replay.receipt
        if receipt.state != "recorded" and outcome.unkept is not None and outcome.worker:
            receipt = await self.publisher.finish_unretained(
                source, operation, path, outcome.worker, outcome.unkept
            )
            _log.warning(
                "recorded %s without its bytes (%s): %s",
                path,
                NOT_KEPT[outcome.unkept],
                outcome.receipt.message,
            )
        if receipt.state != "recorded" or receipt.revision is None:
            _log.warning("recording %s was held: %s", path, receipt.message)
            return receipt.message or f"the publication was {receipt.state}"
        # Kept by its hash for want of a slot or quota, the file waits for its bytes
        # (``_keep_later``): the store holds its revision with the reason.
        return _entry(
            path,
            receipt.revision,
            reproduced=receipt.reproduced,
            retained=receipt.worker_snapshot is not None,
        )

    @staticmethod
    def _content_operation(key: str, path: str) -> str:
        return "rec-" + hashlib.sha256(f"{key}\0{path}".encode()).hexdigest()[:40]

    async def _metadata(
        self,
        source: ArtifactPublicationSource,
        key: str,
        path: str,
        note: ContentNote,
    ) -> dict[str, Any] | None:
        artifact_path(path)
        operation = self._content_operation(key, path)
        media = mimetypes.guess_type(path, strict=False)[0] or "application/octet-stream"
        if source.execution_id is not None:
            try:
                state = await self.publisher.begin_execution_record(source, operation, path, media)
            except DocumentError:
                # Another recorder may have completed the same execution while we
                # were checking capacity. The lookup verifies the saved identity.
                replay = await self.publisher.prior_execution(operation, path, source)
                if replay is None:
                    raise
                return _replayed_entry(path, replay)
            if not state.fresh:
                replay = await self.publisher.prior_execution(operation, path, source)
                if replay is not None and replay.receipt.state == "recorded":
                    return _replayed_entry(path, replay)
                _log.warning("recording %s was held: original metadata intent is unfinished", path)
                return None
        content = await self.client.read_file(
            ReadFileRequest(context=self.context, path=path, length=0)
        )
        if source.execution_id is None:
            reference, reproduced = await self.publisher.record_metadata(
                source, path, sha256=content.sha256, size=content.size, media_type=media, note=note
            )
            return _entry(path, reference, reproduced=reproduced, retained=False)
        receipt = await self.publisher.finish_execution_metadata(
            source,
            operation,
            path,
            sha256=content.sha256,
            size=content.size,
            media_type=media,
            note=note,
        )
        assert receipt.revision is not None  # noqa: S101 - finish commits a revision
        return _entry(path, receipt.revision, reproduced=receipt.reproduced, retained=False)

    async def _deletion(
        self, source: ArtifactPublicationSource, key: str, path: str
    ) -> dict[str, Any] | None:
        artifact_path(path)
        if source.execution_id is None:
            reference = await self.publisher.record_deletion(source, path)
            return None if reference is None else _entry(path, reference, deleted=True)
        operation = self._content_operation(key, path)
        replay = await self.publisher.prior_execution(operation, path, source)
        if replay is not None:
            receipt = replay.receipt
            if receipt.state == "recorded" and receipt.revision is not None:
                return _entry(
                    path,
                    receipt.revision,
                    reproduced=receipt.reproduced,
                    retained=replay.content_retained,
                    deleted=replay.deleted,
                )
            if receipt.state == "failed":
                return None
            _log.warning("recording deletion %s was held: %s", path, receipt.message)
            return None
        try:
            state = await self.publisher.begin_execution_record(source, operation, path, None)
        except DocumentError:
            replay = await self.publisher.prior_execution(operation, path, source)
            if replay is None:
                raise
            return _replayed_entry(path, replay)
        if not state.fresh:
            replay = await self.publisher.prior_execution(operation, path, source)
            return None if replay is None else _replayed_entry(path, replay)
        receipt = await self.publisher.finish_execution_deletion(source, operation, path)
        return None if receipt.revision is None else _entry(path, receipt.revision, deleted=True)


def _entry(
    path: str,
    reference: ArtifactRevisionRef,
    *,
    reproduced: bool = False,
    retained: bool = True,
    deleted: bool = False,
) -> dict[str, Any]:
    return {
        "path": path,
        "artifact_id": reference.artifact_id,
        "revision": reference.revision,
        "sha256": reference.sha256,
        "size": reference.size,
        "content_retained": retained and not deleted,
        "deleted": deleted,
        "reproduced": reproduced,
    }


def _replayed_entry(path: str, replay: ExecutionReplay) -> dict[str, Any] | None:
    receipt = replay.receipt
    if receipt.state != "recorded" or receipt.revision is None:
        return None
    return _entry(
        path,
        receipt.revision,
        reproduced=receipt.reproduced,
        retained=replay.content_retained,
        deleted=replay.deleted,
    )


class RecordedFiles(TurnHook):
    """Keeps the run's recorded files in its record, under ``files`` (RA-36)."""

    name = "files"

    def __init__(self, recorder: FileRecorder) -> None:
        self.recorder = recorder

    def summary(self) -> object | None:
        recorder = self.recorder
        if not recorder.total and not recorder.gaps:
            return None
        found: dict[str, Any] = {"total": recorder.total, "files": list(recorder.files)}
        if recorder.gaps:
            found["gaps"] = dict(recorder.gaps)
        return found


def with_recorded(text: str, report: dict[str, Any]) -> str:
    """A tool result with the report of its recorded files beside it."""
    import json

    try:
        value = jsontext.loads(text)
    except ValueError:
        value = None
    if isinstance(value, dict):
        return json.dumps({**value, "recorded_files": report}, ensure_ascii=False)
    return f"{text}\n[recorded files: {json.dumps(report, ensure_ascii=False)}]"


def _kept(rules: IgnoreRules, paths: Sequence[str]) -> tuple[list[str], list[str]]:
    """The paths the patterns keep, and those with a name nothing can match."""
    kept: list[str] = []
    unusable: list[str] = []
    for path in paths:
        try:
            if not rules.ignores(path):
                kept.append(path)
        except ValueError:
            unusable.append(path)
    return kept, unusable


def _workspace(logical: str, session: str) -> str:
    """A recorded file's path as the session's tools name it: its artifact path without
    the session's own area, ``shared/…`` as it is."""
    return logical.removeprefix(f"sessions/{session}/")
