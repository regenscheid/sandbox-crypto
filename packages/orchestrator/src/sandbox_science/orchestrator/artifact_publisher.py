# SPDX-License-Identifier: MIT
"""Cancellation-owned explicit publication, with a durable uncertain-outcome fence."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any, Final, TypeVar

from pydantic import ValidationError

from sandbox_science.contracts import (
    SYSTEM_CLOCK,
    ArtifactRef,
    Clock,
    ErrorKind,
    ExecutionContext,
    PublishRequest,
)
from sandbox_science.contracts.artifact_inventory import (
    ArtifactPublicationSource,
    ArtifactReceipt,
    ArtifactRevision,
    ArtifactRevisionRef,
    ArtifactSnapshot,
    ContentNote,
)

from .aio import OwnedExecutor, owned
from .artifact_blobs import Blob, BlobWriter
from .artifact_retention import RetentionDrain, RetentionOutbox, drain
from .artifacts import (
    ArtifactInventory,
    ArtifactOperation,
    ExecutionReplay,
    Room,
    TransferRefusedError,
    scoped_path,
)
from .documents.errors import DocumentError
from .worker_client import WorkerAPIError, WorkerClient

_T = TypeVar("_T")
_log = logging.getLogger(__name__)

TRANSFER_WAIT_SECONDS: Final = 120.0
"""The longest a publication made on request (``publish``, a delegated run's result files)
waits for a transfer slot or quota that transfers in progress hold, before its refusal
says to retry when they finish; recording does not wait, and keeps a file's bytes later
(``FileRecorder``)."""
TRANSFER_POLL_SECONDS: Final = 0.5
"""How often a publication waiting for a transfer slot tries again."""
TRANSFER_DEADLINE_SECONDS: Final = 1800.0
"""The longest one publication's transfer may hold its slot, from its reservation to its
commit (``ArtifactPublisher.transfer_deadline``): past it the transfer fails, its
reservation is given back, and the refusal says retrying may help. The worker's stream
and the S3 upload and read-back are stopped at it; a write or fsync the kernel never
finishes cannot be, and the alert on a reservation a live run holds that long
(``LIVE_HELD_SECONDS``) is the operator's word to restart control."""


class TransferDeadlineError(TimeoutError):
    """A publication's transfer that did not finish within its deadline."""


@dataclass(frozen=True)
class ArtifactPublicationOutcome:
    """Keep the real worker outcome even when control retention/transfer is refused."""

    worker: ArtifactRef | None
    receipt: ArtifactReceipt
    refused: ErrorKind | None = None
    """The kind of the worker's definite refusal that held this publication, such as
    ``not_found`` for a path with no file; ``None`` when the outcome is unknown, the
    store held it, or it was recorded."""
    unkept: ContentNote | None = None
    """Why the store's transfer admission or retention quota refused the bytes
    (``admission``, ``quota``), which the receipt's message names; ``None`` otherwise."""
    retry: bool | None = None
    """Whether that refusal says retrying can succeed without an operator: only while
    the slots are held by transfers in progress. ``None`` for any other outcome."""


class ArtifactPublisher:
    """An injected trusted run binding; arguments never select authors or projects.

    The caller must drain ``aclose`` before closing the client or shared control store.
    Caller cancellation detaches only its await, not admitted network/SQL ownership.
    """

    def __init__(
        self,
        inventory: ArtifactInventory,
        client: WorkerClient,
        context: ExecutionContext,
        *,
        run_id: str,
        alias: str | None = None,
        clock: Clock = SYSTEM_CLOCK,
        transfer_deadline: float = TRANSFER_DEADLINE_SECONDS,
    ) -> None:
        self.inventory, self.client, self.context = inventory, client, context
        self.run_id, self.alias = run_id, alias
        self.endpoint = client.base_url
        self.clock = clock
        self.transfer_wait, self.transfer_poll = TRANSFER_WAIT_SECONDS, TRANSFER_POLL_SECONDS
        self.transfer_deadline = transfer_deadline
        """How long one transfer may hold its slot (``TRANSFER_DEADLINE_SECONDS``)."""
        self._owner = OwnedExecutor(8, "artifact-inventory")

    async def drain_retention(self, *, limit: int = 8) -> RetentionDrain:
        """Retry bounded pending cleanup delivery without selecting new research work."""
        if not self._owner.admits:
            return RetentionDrain(failed=1)
        return await self._owner.submit(
            drain(
                RetentionOutbox(self.inventory.documents.control),
                self.client,
                self.context.project_id,
                limit=limit,
            )
        )

    async def _acknowledge(self, operation: str) -> None:
        try:
            await drain(
                RetentionOutbox(self.inventory.documents.control),
                self.client,
                self.context.project_id,
                limit=1,
                operation=(self.context.session_id, operation),
            )
        except Exception as error:
            _log.error("retained artifact ACK remains pending (%s)", type(error).__name__)

    async def _sql(self, call: Callable[[], _T]) -> _T:
        return await owned(self._owner.thread(call))

    def source(
        self, tool_call: str, model: str | None = None, **attribution: Any
    ) -> ArtifactPublicationSource:
        """The trusted attribution of this run's call; ``attribution`` adds a recorded
        file's kind, role and execution (RA-34), never a project or author."""
        return ArtifactPublicationSource.model_validate(
            {
                **attribution,
                "context": self.context,
                "run_id": self.run_id,
                "tool_call": tool_call,
                "alias": self.alias,
                "model": model,
                "worker_endpoint_sha256": hashlib.sha256(self.endpoint.encode()).hexdigest(),
            }
        )

    def kept_source(self, like: ArtifactPublicationSource) -> ArtifactPublicationSource:
        """The attribution of a publication that keeps the bytes of a file a call of this
        session recorded by their hash only: that call's, in this run's context and with
        its worker binding. Another session's is refused, as no argument selects an
        author."""
        if (like.context.project_id, like.context.session_id) != (
            self.context.project_id,
            self.context.session_id,
        ):
            raise ValueError("a kept file's publication is another session's")
        return like.model_copy(
            update={
                "context": self.context,
                "worker_endpoint_sha256": hashlib.sha256(self.endpoint.encode()).hexdigest(),
            }
        )

    async def claim_keeping(self, reference: ArtifactRevisionRef) -> bool:
        """Claim, for this run, the keeping of a waiting file's bytes
        (``ArtifactInventory.claim_keeping``)."""
        return await self._sql(
            lambda: self.inventory.claim_keeping(self.context.project_id, reference, self.run_id)
        )

    async def fits_after(self, reference: ArtifactRevisionRef) -> bool:
        """Whether a waiting file's bytes would fit the quota once the transfers in
        progress have finished (``ArtifactInventory.fits_after``)."""
        blob = Blob(reference.sha256, reference.size)
        return await self._sql(lambda: self.inventory.fits_after(self.context.project_id, blob))

    async def unkeepable(self, reference: ArtifactRevisionRef, reason: str) -> None:
        """Say that a waiting file's bytes can no longer be kept, and why
        (``ArtifactInventory.unkeepable``)."""
        await self._sql(
            lambda: self.inventory.unkeepable(
                self.context.project_id, reference, self.run_id, reason
            )
        )

    async def release_keeping(self, reference: ArtifactRevisionRef) -> None:
        """Give up this run's claim to keep a waiting file's bytes."""
        await self._sql(
            lambda: self.inventory.release_keeping(self.context.project_id, reference, self.run_id)
        )

    async def waiting(self, *, after: int = 0, limit: int) -> list[tuple[int, ArtifactRevision]]:
        """The session's files whose latest revision kept only their hash and size for
        want of a transfer slot or quota (``ArtifactInventory.waiting``)."""
        return await self._sql(
            lambda: self.inventory.waiting(
                self.context.project_id, self.context.session_id, after=after, limit=limit
            )
        )

    async def room(self, size: int, *, requires_operation: bool = False) -> Room:
        """What the project's budget leaves for a revision of ``size`` bytes."""
        return await self._sql(
            lambda: self.inventory.room(
                self.context.project_id, size, requires_operation=requires_operation
            )
        )

    async def prior_execution(
        self, operation: str, path: str, source: ArtifactPublicationSource
    ) -> ExecutionReplay | None:
        """Read a prior capture of the same worker execution without republishing it."""
        replay = await self._sql(lambda: self.inventory.prior_execution(source, operation, path))
        if replay is not None and replay.content_retained and self._owner.admits:
            await self._owner.submit(self._acknowledge(operation))
        return replay

    async def begin_execution_record(
        self, source: ArtifactPublicationSource, operation: str, path: str, media_type: str | None
    ) -> ArtifactOperation:
        return await self._sql(lambda: self.inventory.begin(source, operation, path, media_type))

    async def finish_execution_metadata(
        self,
        source: ArtifactPublicationSource,
        operation: str,
        path: str,
        *,
        sha256: str,
        size: int,
        media_type: str,
        note: ContentNote,
    ) -> ArtifactReceipt:
        return await self._sql(
            lambda: self.inventory.finish_execution_metadata(
                source,
                operation,
                path,
                sha256=sha256,
                size=size,
                media_type=media_type,
                note=note,
            )
        )

    async def finish_unretained(
        self,
        source: ArtifactPublicationSource,
        operation: str,
        path: str,
        worker: ArtifactRef,
        note: ContentNote,
        media_type: str | None = None,
        *,
        replaces: ArtifactRevisionRef | None = None,
    ) -> ArtifactReceipt:
        """Record a pinned transfer the store refused by its snapshot's hash and size;
        with ``replaces``, only while that revision is still its path's head."""
        return await self._sql(
            lambda: self.inventory.finish_unretained(
                source, operation, path, media_type, worker, note, replaces=replaces
            )
        )

    async def finish_execution_deletion(
        self, source: ArtifactPublicationSource, operation: str, path: str
    ) -> ArtifactReceipt:
        return await self._sql(
            lambda: self.inventory.finish_execution_deletion(source, operation, path)
        )

    async def find(
        self,
        *,
        path: str | None = None,
        contains: str | None = None,
        media_type: str | None = None,
        results_only: bool = False,
        before: int | None = None,
    ) -> tuple[tuple[ArtifactRevision, ...], int | None, set[str]]:
        """The project's artifacts at their latest revision, ten at a time, the most
        recently changed first, the next page's cursor, and which are results (RA-37).
        ``path`` is one as this session's tools name it, or as the listing names it,
        ``sessions/<session>/…``: an agent gives back the path it was shown (lab 39)."""
        project = self.context.project_id
        scoped = None if path is None else scoped_path(path, self.context.session_id)

        def read() -> tuple[tuple[ArtifactRevision, ...], int | None, set[str]]:
            found, after = self.inventory.recent(
                project,
                before=before,
                group="results" if results_only else None,
                contains=contains,
                at_path=scoped,
                media_type=media_type,
            )
            results = self.inventory.results(project, [e.reference.artifact_id for e in found])
            return found, after, results

        return await self._sql(read)

    async def record_metadata(
        self,
        source: ArtifactPublicationSource,
        path: str,
        *,
        sha256: str,
        size: int,
        media_type: str,
        note: ContentNote,
    ) -> tuple[ArtifactRevisionRef, bool]:
        """A revision with the file's hash and size, without its bytes."""
        return await self._sql(
            lambda: self.inventory.record_metadata(
                source, path, sha256=sha256, size=size, media_type=media_type, note=note
            )
        )

    async def record_deletion(
        self, source: ArtifactPublicationSource, path: str
    ) -> ArtifactRevisionRef | None:
        """A tombstone, when a live artifact is at ``path``."""
        return await self._sql(lambda: self.inventory.record_deletion(source, path))

    async def publish(
        self,
        request: PublishRequest,
        operation: str,
        *,
        tool_call: str,
        model: str | None = None,
        attribution: dict[str, Any] | None = None,
        max_bytes: int | None = None,
        wait: float = 0.0,
        keeps: ArtifactRevisionRef | None = None,
        like: ArtifactPublicationSource | None = None,
    ) -> ArtifactPublicationOutcome:
        """Reserve, snapshot once, pin the known outcome, then verify/retain exact bytes,
        at most ``max_bytes`` of them (the inventory's limit when lower or not given).

        A transfer the slots or the quota refuse while transfers in progress hold them
        waits for them, up to ``wait`` seconds (``_reserve``): a publication made on
        request waits ``transfer_wait``, recording none. With
        ``keeps``, a revision that kept only its file's hash and size, the publication
        keeps those bytes: the snapshot must have that hash and size, and the commit
        follows that revision only while it is its path's head; ``like`` is the
        publication of the call that recorded it, whose attribution it keeps
        (``kept_source``)."""
        if request.context != self.context:
            raise ValueError("artifact publisher context differs")
        if not self._owner.admits:
            return ArtifactPublicationOutcome(
                None,
                ArtifactReceipt(
                    state="held",
                    operation_id=operation,
                    message="artifact publisher is closing or at its admission limit",
                ),
            )
        source = (
            self.kept_source(like)
            if like is not None
            else self.source(tool_call, model, **(attribution or {}))
        )
        limit = self.inventory.limits.artifact_bytes
        bound = limit if max_bytes is None else max(0, min(max_bytes, limit))
        return await self._owner.submit(
            self._publish(request, operation, source, bound, wait=wait, keeps=keeps)
        )

    def _binding(self) -> None:
        if self.client.base_url != self.endpoint:
            raise ValueError("artifact worker endpoint changed during publication")

    async def _publish(
        self,
        request: PublishRequest,
        operation: str,
        source: ArtifactPublicationSource,
        bound: int,
        *,
        wait: float = 0.0,
        keeps: ArtifactRevisionRef | None = None,
    ) -> ArtifactPublicationOutcome:
        outcome = await self._capture(request, operation, source, bound, wait=wait, keeps=keeps)
        # The successful scientific receipt is final before best-effort delivery.
        # No ACK exception can enter the capture's held-outcome handler below.
        if outcome.receipt.state == "recorded":
            await self._acknowledge(operation)
        return outcome

    async def _capture(
        self,
        request: PublishRequest,
        operation: str,
        source: ArtifactPublicationSource,
        bound: int,
        *,
        wait: float = 0.0,
        keeps: ArtifactRevisionRef | None = None,
    ) -> ArtifactPublicationOutcome:
        worker: ArtifactRef | None = None
        transfer: str | None = None
        staged: BlobWriter | None = None
        committed = False
        deadline: float | None = None
        try:
            self._binding()
            state = await self._sql(
                lambda: self.inventory.begin(source, operation, request.path, request.media_type)
            )
            worker = state.worker
            if state.state == "done" and state.receipt is not None:
                return ArtifactPublicationOutcome(worker, state.receipt)
            if state.state == "intent" and not state.fresh:
                return ArtifactPublicationOutcome(
                    None,
                    ArtifactReceipt(
                        state="held",
                        operation_id=operation,
                        message=(
                            "worker publication outcome is unknown; retained intent "
                            "will not republish a mutable path"
                        ),
                    ),
                )
            if state.fresh:
                self._binding()
                new_worker = await self.client.publish_snapshot(request)
                worker = new_worker
                # Save the known outcome even if the endpoint changed meanwhile. The
                # original intent binding still fences reuse, and bytes are not fetched.
                await self._sql(
                    lambda: self.inventory.pin(
                        source, operation, request.path, request.media_type, new_worker
                    )
                )
            assert worker is not None  # noqa: S101 - pinned transfers retain worker ref
            pinned_worker = worker
            snapshot = ArtifactSnapshot.model_validate(pinned_worker.model_dump())
            if (
                snapshot.project_id != self.context.project_id
                or snapshot.source_path != request.path
            ):
                raise ValueError("worker snapshot project/path differs from request")
            self._binding()
            if snapshot.size > bound:
                raise ValueError("artifact exceeds retained byte allowance")
            if keeps is not None and (snapshot.sha256, snapshot.size) != (keeps.sha256, keeps.size):
                raise ValueError(
                    f"{request.path} no longer holds the bytes revision {keeps.revision} "
                    "recorded by their hash"
                )
            transfer = await self._reserve(snapshot, operation, wait)
            # From its reservation the transfer holds a slot: it has a deadline.
            deadline = self.clock.monotonic() + self.transfer_deadline
            staged = await self._sql(
                lambda: self.inventory.blobs.writer(Blob(snapshot.sha256, snapshot.size))
            )
            writer = staged

            async def write(chunk: bytes) -> None:
                await self._sql(lambda: writer.write(chunk))

            await self._bounded(
                self.client.stream_artifact_content(pinned_worker, write, max_bytes=bound),
                deadline,
            )
            self._binding()
            within = max(0.0, deadline - self.clock.monotonic())
            blob = await self._sql(lambda: writer.commit(within=within))
            reservation = transfer
            receipt = await self._sql(
                lambda: self.inventory.finish(
                    source,
                    operation,
                    request.path,
                    request.media_type,
                    pinned_worker,
                    b"",
                    blob=blob,
                    transfer=reservation,
                    replaces=keeps,
                )
            )
            committed = True
            return ArtifactPublicationOutcome(worker, receipt)
        except (
            WorkerAPIError,
            DocumentError,
            ValidationError,
            ValueError,
            UnicodeError,
            sqlite3.DatabaseError,
            OSError,
        ) as error:
            # There is no transaction across worker and control. Keep a known worker
            # reference, including when quota or content verification refuses ingestion.
            message = str(error)[:512]
            refused = (
                error.kind if isinstance(error, WorkerAPIError) and not error.uncertain else None
            )
            refusal = error if isinstance(error, TransferRefusedError) else None
            late = deadline is not None and self.clock.monotonic() >= deadline
            if late:
                message = (
                    f"the transfer did not finish within {self.transfer_deadline:.0f} s, its "
                    "deadline: its slot is given back, and retrying may help"
                )
            receipt = ArtifactReceipt(state="held", operation_id=operation, message=message)
            try:
                # A keeping that cannot finish now ends: a later point or run keeps the
                # file under an operation of its own, so none stays pinned for it.
                end = self.inventory.abandon if keeps is not None else self.inventory.hold
                receipt = await self._sql(
                    lambda: end(source, operation, request.path, request.media_type, message)
                )
            except (
                DocumentError,
                ValidationError,
                ValueError,
                UnicodeError,
                sqlite3.DatabaseError,
            ):
                # Failed reservation, corruption, or storage failure cannot promise
                # durable audit. Existing intent/pin is never cleared to force a retry.
                receipt = receipt.model_copy(
                    update={
                        "message": ("hold observation could not be retained: " + receipt.message)[
                            :512
                        ]
                    }
                )
            return ArtifactPublicationOutcome(
                worker,
                receipt,
                refused,
                unkept=None if refusal is None else refusal.note,
                retry=True if late else None if refusal is None else refusal.retry,
            )
        finally:
            installed = staged.expected if staged is not None and staged.installed else None
            if staged is not None:
                await self._sql(staged.discard)
            if transfer is not None and not committed:
                await self._release(transfer, installed)

    async def _bounded(self, work: Coroutine[Any, Any, None], deadline: float) -> None:
        """``work`` until ``deadline`` by this publisher's clock, then stopped: a worker
        stream that trickles ends in ``TransferDeadlineError``."""
        task = asyncio.ensure_future(work)
        timer = asyncio.ensure_future(self.clock.sleep(max(0.0, deadline - self.clock.monotonic())))
        try:
            done, _ = await asyncio.wait({task, timer}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            task.cancel()
            raise
        finally:
            timer.cancel()
        if task not in done:
            task.cancel()
            await asyncio.wait({task})
            raise TransferDeadlineError(f"the transfer passed its {self.transfer_deadline} s")
        task.result()

    async def _reserve(self, snapshot: ArtifactSnapshot, operation: str, wait: float) -> str:
        """A transfer reservation for ``snapshot``'s bytes. A refusal that says retrying
        helps, since transfers in progress hold the slots or the quota, is tried again
        every ``transfer_poll`` seconds for up to ``wait``, while the publisher admits
        work; the last refusal is raised."""
        deadline = self.clock.monotonic() + max(0.0, wait)
        while True:
            try:
                return await self._sql(
                    lambda: self.inventory.reserve_transfer(
                        self.context.project_id,
                        snapshot.size,
                        snapshot.sha256,
                        actor=self.context.session_id,
                        operation=operation,
                    )
                )
            except TransferRefusedError as refusal:
                left = deadline - self.clock.monotonic()
                if not refusal.retry or left <= 0 or not self._owner.admits:
                    raise
            await self.clock.sleep(min(self.transfer_poll, left))

    async def _release(self, transfer: str, installed: Blob | None) -> None:
        """Give back a reservation after a failure before its commit: released, or, when
        its installed blob has no committed reference, orphaned, so that it takes no slot
        while its bytes stay charged. Possibly used bytes are never removed. A store that
        fails here leaves it active, for an operator to release."""
        try:
            await self._sql(
                lambda: self.inventory.release_transfer(
                    self.context.project_id, transfer, installed=installed
                )
            )
        except (DocumentError, ValidationError, ValueError, sqlite3.DatabaseError) as error:
            _log.error("transfer reservation %s stays held (%s)", transfer, type(error).__name__)

    async def aclose(self) -> None:
        """Stop admission and drain actual admitted tasks, under repeated cancellation.
        Cleanup owns the borrowed store and client until the work finishes."""
        await self._owner.aclose()
