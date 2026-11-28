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
A file recorded by its hash and size because no transfer slot was free waits for its
bytes: a later recording point of the run keeps them once one is (``FileRecorder``).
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
MAX_WAITING: Final = 20
"""Files of a run that wait for their bytes to be kept, recorded by their hash and size
while no transfer slot was free (``FileRecorder.waiting``)."""
MAX_KEEP_TRIES: Final = 3
"""Publications that try to keep one such file's bytes before the recorder gives up."""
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


@dataclass
class _Waiting:
    """A file recorded by its hash and size because no transfer was admitted then, whose
    bytes a later recording point keeps, once a slot is free."""

    path: str
    artifact_id: str
    revision: int
    sha256: str
    size: int
    key: str
    """The recording's key: the call's execution, or its operation."""
    tool_call: str
    model: str | None
    attribution: dict[str, Any]
    tries: int = 0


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
        self.waiting: dict[str, _Waiting] = {}
        """Up to ``MAX_WAITING`` files, by path, recorded by their hash and size only while
        no transfer slot was free, whose bytes a later recording point keeps."""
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
        touched = {*written.paths, *written.deleted}
        # A file this call wrote or deleted has a later record than the one that waits,
        # unless the call is a replay that records that revision again.
        superseded = {path: self.waiting.pop(path) for path in touched if path in self.waiting}
        waiting = list(self.waiting.values())
        if not touched and not waiting:
            return recorded
        try:
            if touched:
                await self._record(written, recorded, tool_call, model, operation)
                self._replayed(superseded, recorded)
            await self._keep_later(waiting, recorded)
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

    def _replayed(self, superseded: dict[str, _Waiting], recorded: Recorded) -> None:
        """A replayed call records the revision that waits again: it still waits."""
        for entry in recorded.files:
            found = superseded.get(str(entry["path"]))
            if (
                found is not None
                and found.path not in self.waiting
                and not entry["content_retained"]
                and (entry["artifact_id"], entry["revision"]) == (found.artifact_id, found.revision)
            ):
                self.waiting[found.path] = found

    def _listed(self, entries: Sequence[dict[str, Any]]) -> None:
        """The run's list takes revisions it recorded (RA-36); ``kept`` those that kept
        the bytes of a file recorded by its hash only."""
        self.total += len(entries)
        self.files.extend(entries[: max(0, MAX_LISTED - len(self.files))])
        later = [entry for entry in entries if "kept_for" in entry]
        self.kept.extend(later[: max(0, MAX_LISTED - len(self.kept))])

    async def keep_now(self) -> list[dict[str, Any]]:
        """Keep the bytes of every file still waiting, each publication waiting up to the
        publisher's ``transfer_wait`` in all for a slot that transfers in progress hold:
        what a delegated run does before its result is checked, so that a result file a
        busy slot left with only its hash pins its bytes. The entries of every revision
        the run kept such bytes in (``kept``), at this point or an earlier one, a job's
        recording in the background included."""
        kept: list[dict[str, Any]] = []
        deadline = self.publisher.clock.monotonic() + self.publisher.transfer_wait
        async with self._keeping:
            budget = MAX_BYTES
            for found in list(self.waiting.values()):
                if self.waiting.get(found.path) is not found:
                    continue
                left = deadline - self.publisher.clock.monotonic()
                done = await self._try_keep(found, budget, wait=max(0.0, left))
                if isinstance(done, dict):
                    budget -= int(done["size"])
                    kept.append(done)
        self._listed(kept)
        return list(self.kept)

    async def _keep_later(self, waiting: Sequence[_Waiting], recorded: Recorded) -> None:
        """At a recording point, keep the bytes of the files earlier calls, or a job's
        recording in the background, recorded by their hash and size only for want of a
        transfer slot, once ``room`` says one is free; a file that still finds none waits
        for a later point. The bytes count against this call's ``MAX_BYTES``."""
        if not waiting:
            return
        async with self._keeping:
            budget = MAX_BYTES - sum(
                int(entry["size"]) for entry in recorded.files if entry["content_retained"]
            )
            for found in waiting:
                if self.waiting.get(found.path) is not found or found.size > budget:
                    continue  # recorded again since, kept by another point, or no budget
                requires = "execution_id" in found.attribution
                try:
                    room = await self.publisher.room(found.size, requires_operation=requires)
                except (DocumentError, ValueError) as error:
                    _log.warning("keeping the bytes of %s failed: %s", found.path, error)
                    return
                if room != "content":
                    continue  # still no slot: a later point tries again
                done = await self._try_keep(found, budget, wait=0.0)
                if isinstance(done, dict):
                    budget -= int(done["size"])
                    recorded.kept_later.append(done)

    async def _try_keep(
        self, found: _Waiting, budget: int, *, wait: float
    ) -> dict[str, Any] | bool:
        """``_keep``, whose failure gives up on the file; the file no longer waits unless
        it should (``True``)."""
        try:
            done = await self._keep(found, budget, wait=wait)
        except (WorkerAPIError, DocumentError, ValueError) as error:
            _log.warning("keeping the bytes of %s failed: %s", found.path, error)
            done = False
        if done is not True:
            self.waiting.pop(found.path, None)
        return done

    async def _keep(self, found: _Waiting, budget: int, *, wait: float) -> dict[str, Any] | bool:
        """Keep the bytes of a file recorded by its hash and size only, while it is its
        path's head and the file still holds them: a new revision of the same bytes, with
        them (bytes kept now are no reproduction of a revision that kept only a hash),
        under an operation of its own and the call's attribution. Its entry, ``True`` to
        wait for a later point, or ``False`` to give up. A publication refused again is
        closed as a reproduction of the revision that kept the hash, so that it holds
        nothing while the file waits."""
        heads, _, _ = await self.publisher.find(path=found.path)
        head = heads[0] if heads else None
        if (
            head is None
            or head.deleted
            or head.content_retained
            or (head.reference.artifact_id, head.reference.revision)
            != (found.artifact_id, found.revision)
        ):
            return False  # a later revision, or one with its bytes, is the head
        if found.size > budget:
            return True
        content = await self.client.read_file(
            ReadFileRequest(context=self.context, path=found.path, length=0)
        )
        if (content.sha256, content.size) != (found.sha256, found.size):
            return False  # the file no longer holds the bytes recorded by their hash
        found.tries += 1
        operation = (
            "rec-"
            + hashlib.sha256(
                f"{found.key}\0{found.path}\0kept\0{found.tries}".encode()
            ).hexdigest()[:40]
        )
        outcome = await self.publisher.publish(
            PublishRequest(context=self.context, path=found.path),
            operation,
            tool_call=found.tool_call,
            model=found.model,
            attribution=found.attribution,
            max_bytes=budget,
            wait=wait,
            keeps=head.reference,
        )
        receipt = outcome.receipt
        if receipt.state == "recorded" and receipt.revision is not None:
            if receipt.worker_snapshot is not None:
                _log.info("kept the bytes of %s, recorded by their hash only", found.path)
                entry = _entry(found.path, receipt.revision, reproduced=receipt.reproduced)
                return {**entry, "kept_for": found.revision}
            return False
        if outcome.unkept is not None and outcome.worker is not None:
            source = self.publisher.source(found.tool_call, found.model, **found.attribution)
            await self.publisher.finish_unretained(
                source, operation, found.path, outcome.worker, outcome.unkept,
                replaces=head.reference,
            )  # fmt: skip
            transient = outcome.unkept == "admission" or bool(outcome.retry)
            return transient and found.tries < MAX_KEEP_TRIES
        return False

    def _wait(
        self,
        entry: dict[str, Any],
        key: str,
        tool_call: str,
        model: str | None,
        attribution: dict[str, Any],
    ) -> None:
        """A file just recorded by its hash and size only, for want of a transfer slot,
        waits for its bytes, while fewer than ``MAX_WAITING`` do."""
        path = str(entry["path"])
        if entry["content_retained"] or entry["deleted"]:
            return
        if path not in self.waiting and len(self.waiting) >= MAX_WAITING:
            _log.warning("%s keeps only its hash: %d files wait already", path, MAX_WAITING)
            return
        self.waiting[path] = _Waiting(
            path,
            str(entry["artifact_id"]),
            int(entry["revision"]),
            str(entry["sha256"]),
            int(entry["size"]),
            key,
            tool_call,
            model,
            dict(attribution),
        )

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
            elif room == "admission":
                self._wait(entry, key, tool_call, model, attribution)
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
        refused = outcome.unkept
        if receipt.state != "recorded" and refused is not None and outcome.worker:
            receipt = await self.publisher.finish_unretained(
                source, operation, path, outcome.worker, refused
            )
            _log.warning(
                "recorded %s without its bytes (%s): %s",
                path,
                NOT_KEPT[refused],
                outcome.receipt.message,
            )
        else:
            refused = None
        if receipt.state != "recorded" or receipt.revision is None:
            _log.warning("recording %s was held: %s", path, receipt.message)
            return receipt.message or f"the publication was {receipt.state}"
        entry = _entry(
            path,
            receipt.revision,
            reproduced=receipt.reproduced,
            retained=receipt.worker_snapshot is not None,
        )
        if refused == "admission" or (refused is not None and outcome.retry):
            # Refused while transfers in progress held the slots or the quota: no answer.
            self._wait(entry, key, tool_call, model, attribution)
        return entry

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
