# SPDX-License-Identifier: MIT
"""Provisioning operations' permission requests, in the policy middleware's event store.

When the policy escalates any file of a resolved install, the operation asks once for the
exact set (Conda provisioning, CP-8; open question 3): an ``escalation`` record whose
``target`` is a ``packages`` key (``sandbox_science.policy.approvals``) and whose
``files`` list each file by its path at the package cache. An operator answers it like
any permission request (D76): ``sandbox-science-policy-middleware approve --request N``.
The middleware then lets exactly those files download to the environment's sandbox under
the same policy revision, and the operation installs. However the operation ends
(installed, denied, timed out, cancelled, failed or cut short by a restart), the worker
then withdraws its request: a denial marked ``withdrawn``, after which nothing grants its
files again, a late approval included, and the command line refuses to answer it. The
denial is built from the request's key, which the worker holds, so a store it cannot read
does not stop it; a withdrawal that fails is tried again, and the request's own deadline
(``valid_until``) ends the grant in any case.

The user's answers the workspace relays name the grants they come from (D97) and the user
who gave them (``by``), which the answer's record keeps. When the user revokes a grant,
the worker withdraws the HTTP and MCP requests a live approval naming it answers, with the
same kind of denial, naming the user who revoked it, which for them only ends their
approvals (``granted_by``, ``withdraw``): the middleware asks again on the next try.

The same store holds the middleware's tool-list drifts and their acceptances, which the
classification review reads (``drifts``) and the user's acceptances, relayed by the
workspace, add to (``record_acceptance``; docs/MCP-CONNECTORS.md, CL-3, CL-4).

The store is the middleware's (``events.db`` in its state directory, which the worker's
``policy_store`` names). Writes and reads are blocking: callers run them in a thread.

The worker's answers, refusals and supersessions end a request one way only: each refuses
a request answered already, whoever answered it, under a lock of its own, and decides again
in the store's write transaction that appends its record, on the records other writers
stored since it read (``_ending``), since the middleware's command line, another process,
answers outside that lock. The operator's newest answer still decides there (D76).
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Final

from sandbox_science.event_store import EventStore, EventStoreError, Record, StoreReader
from sandbox_science.policy.approvals import (
    DENIAL,
    ESCALATION,
    KINDS,
    Answer,
    AnsweredBy,
    Approvals,
    PermissionRequest,
    RequestKey,
    prepare_answer,
    withdrawal_payload,
)
from sandbox_science.policy.detection import (
    ACCEPTED_RECORD,
    CLASSIFICATION_ACCEPTED,
    DRIFT_KINDS,
    DRIFT_RECORD,
    LISTING_REPORTED_RECORD,
    RUNTIME_SOURCE,
    DriftLedger,
)

from .provision_events import checked_payload

_log = logging.getLogger(__name__)

SOURCE: Final = "worker"
"""The source of the records the worker writes."""
ANSWERS: Final = "workspace"
"""The source of the user's answers the workspace relays (D97)."""
RUNTIME: Final = RUNTIME_SOURCE
"""The source of drifts of listings the agent runtime's direct client reported (D98)."""
STORE_TIMEOUT: Final = 5.0


class PermissionStoreError(Exception):
    """A permission request could not be recorded or read."""


class Permissions:
    """The worker's permission requests and their answers, in one event store."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._approvals = Approvals()
        self._writer: EventStore | None = None
        self._lock = threading.Lock()
        self._deciding = threading.RLock()
        """Held while an answer, a withdrawal or a supersession reads the ledger and appends
        its record, so that two of them never both decide one request."""
        self._keys: dict[int, RequestKey] = {}
        """The requests this worker recorded since it started, by sequence number."""
        self._drifts = DriftLedger()
        self._drift_lock = threading.Lock()
        self._drift_seq = 0

    def _store(self) -> EventStore:
        with self._lock:
            if self._writer is None:
                self._writer = EventStore(self.path, timeout=STORE_TIMEOUT)
            return self._writer

    def request(self, key: RequestKey, payload: Mapping[str, object]) -> int:
        """Record a permission request and return its sequence number. Blocking."""
        seq = self.request_record(key, payload)
        try:
            self.refresh()
        except PermissionStoreError as exc:
            _log.warning("permission request %d: %s", seq, exc)
        return seq

    def request_record(self, key: RequestKey, payload: Mapping[str, object]) -> int:
        """One bounded durable append; admission and this commit run on the serving loop."""
        try:
            record = self._store().append(ESCALATION, SOURCE, {**payload, "target": key.payload()})
        except EventStoreError as exc:
            raise PermissionStoreError(
                f"the permission request could not be recorded: {exc}"
            ) from exc
        with self._lock:
            self._keys[record.seq] = key
        return record.seq

    def observation(self, kind: str, payload: Mapping[str, object]) -> int:
        """Append only bounded provision.* observations, never a permission answer."""
        copied = checked_payload(kind, payload)
        try:
            return self._store().append(kind, SOURCE, copied).seq
        except EventStoreError:
            raise PermissionStoreError("provision observation append outcome unknown") from None

    def refresh(self) -> None:
        """Read the records added since the last look. Blocking."""
        if not self.path.is_file():
            return
        try:
            with StoreReader(self.path, timeout=STORE_TIMEOUT) as reader:
                after = self._approvals.last_seq
                self._approvals.load(list(reader.records(after=after, kinds=KINDS)))
        except EventStoreError as exc:
            raise PermissionStoreError(f"the event store cannot be read: {exc}") from exc

    def pending(self, seq: int) -> PermissionRequest | None:
        """The recorded request ``seq``, as the store holds it."""
        return self._approvals.request(seq)

    def answer(self, seq: int) -> Answer | None:
        """The newest answer to request ``seq``."""
        return self._approvals.answer_to(seq)

    def unanswered(self) -> list[PermissionRequest]:
        """The requests nobody answered and the worker did not withdraw, oldest first."""
        return [r for r in self._approvals.unanswered() if not self._approvals.withdrawn(r.seq)]

    def withdrawn(self, seq: int) -> bool:
        return self._approvals.withdrawn(seq)

    def confirms(self, seq: int, reason: str, call: Mapping[str, str | int], now: datetime) -> bool:
        """Whether a refusal with ``reason`` naming request ``seq`` is one the ledger gives
        a call whose key has the fields ``call`` (``Approvals.confirms``)."""
        return self._approvals.confirms(seq, reason, call, now)

    def escalations(self, seqs: Iterable[int]) -> dict[int, dict[str, object]]:
        """The payloads of the escalation records ``seqs``, for what their cards show.
        Blocking."""
        wanted = set(seqs)
        if not wanted or not self.path.is_file():
            return {}
        found: dict[int, dict[str, object]] = {}
        try:
            with StoreReader(self.path, timeout=STORE_TIMEOUT) as reader:
                for record in reader.records(after=min(wanted) - 1, kinds=(ESCALATION,)):
                    if record.seq in wanted:
                        with contextlib.suppress(ValueError):
                            found[record.seq] = record.data()
                    if record.seq >= max(wanted):
                        break
        except EventStoreError as exc:
            raise PermissionStoreError(f"the event store cannot be read: {exc}") from exc
        return found

    def answer_request(
        self,
        seq: int,
        *,
        approve: bool,
        scope: str,
        hours: float | None,
        now: datetime,
        grants: tuple[str, ...] = (),
        by: AnsweredBy | None = None,
    ) -> tuple[int, str]:
        """Record the user's answer to request ``seq``, which the workspace relays, as the
        source ``workspace``, naming the grants it comes from and the user who gave it: the
        record's number and kind. ValueError if it cannot be answered so: a request ends
        one way only, so one answered already, refused by the run that delegated its
        caller, withdrawn or superseded is refused, as an answer, a refusal and a
        supersession decide in turn. Blocking."""
        with self._deciding:
            self.refresh()

            def decide() -> tuple[str, dict[str, object]]:
                self._unended(seq)
                return prepare_answer(
                    self._approvals, seq, approve=approve, scope=scope, hours=hours, now=now,
                    grants=grants, by=by,
                )  # fmt: skip

            try:
                record = self._ending(ANSWERS, decide)
            except EventStoreError as exc:
                raise PermissionStoreError(f"the answer could not be recorded: {exc}") from exc
        try:
            self.refresh()
        except PermissionStoreError as exc:
            _log.warning("request %d was answered, but the store cannot be read: %s", seq, exc)
        return record.seq, record.kind

    def withdraw(self, seq: int, reason: str, now: datetime, by: AnsweredBy | None = None) -> None:
        """Close request ``seq`` for good, answered or not, as its operation ends or ``by``
        revoked its grant: a denial marked ``withdrawn``. Blocking.

        The denial is built from the request's key, as this worker recorded it or the store
        holds it, so that a failed read does not stop it; a second one is harmless.
        """
        del now  # a withdrawal has no expiry
        with self._deciding:
            try:
                self.refresh()
            except PermissionStoreError as exc:
                _log.warning("withdrawing request %d without reading the store: %s", seq, exc)
            if self._approvals.withdrawn(seq):
                return
            self._withdraw(seq, reason, by)

    def refuse(self, seq: int, now: datetime) -> int:
        """Deny request ``seq``, one call's, for the run that delegated its caller (D99), only
        while it is unanswered and not withdrawn, under the lock answers take: a request
        ends one way only, so whichever comes first of the user's answer and this refusal
        decides, and the other is refused. The denial's record number; ValueError when the
        request has ended already. Blocking."""
        with self._deciding:
            self.refresh()

            def decide() -> tuple[str, dict[str, object]]:
                self._unended(seq)
                return prepare_answer(
                    self._approvals, seq, approve=False, scope="call", hours=None, now=now
                )

            try:
                # The worker's own record: the user did not answer it.
                record = self._ending(SOURCE, decide)
            except EventStoreError as exc:
                raise PermissionStoreError(f"the refusal could not be recorded: {exc}") from exc
        try:
            self.refresh()
        except PermissionStoreError as exc:
            _log.warning("request %d was refused, but the store cannot be read: %s", seq, exc)
        return record.seq

    def _unended(self, seq: int) -> None:
        """ValueError for a request that has ended: answered, refused or withdrawn."""
        if self._approvals.withdrawn(seq):
            return  # prepare_answer says how it was withdrawn
        found = self._approvals.answer_to(seq)
        if found is not None:
            said = "approved" if found.kind == "approval" else "denied"
            raise ValueError(f"permission request {seq} was {said} already")

    def _ending(self, source: str, decide: Callable[[], tuple[str, dict[str, object]]]) -> Record:
        """Append the request's ending that ``decide`` makes from the ledger as read, and
        made again, in the store's write transaction that appends it, on the records any
        other writer stored since: ValueError, from ``decide``, when the request has ended,
        as when the middleware's command line answered it meanwhile. Call holding
        ``_deciding``; EventStoreError when the store fails."""
        seen = self._approvals.last_seq
        kind, payload = decide()

        def again(later: Sequence[Record]) -> None:
            self._approvals.load(later)
            decide()

        return self._store().append_checked(
            kind, source, payload, after=seen, kinds=KINDS, check=again
        )

    def supersede(self, seq: int, by: int, now: datetime) -> None:
        """Withdraw MCP request ``seq`` for ``by``, a later request of the same call under
        another policy revision (CS-37), only while neither is answered or withdrawn: the
        check and the withdrawal are one step, under the lock answers take, so a user's
        answer and the supersession never both land. Whichever comes first decides, and the
        other is refused: an answer after it names ``by``. ValueError when one is answered
        or withdrawn. Blocking."""
        del now  # a withdrawal has no expiry
        with self._deciding:
            self.refresh()

            def unended() -> None:
                for number in (seq, by):
                    if self._approvals.answer_to(number) is not None or self._approvals.withdrawn(
                        number
                    ):
                        raise ValueError(f"request {number} is answered or withdrawn")

            self._withdraw(seq, f"superseded by request {by}", None, superseded_by=by, only=unended)

    def _withdraw(
        self,
        seq: int,
        reason: str,
        by: AnsweredBy | None,
        *,
        superseded_by: int | None = None,
        only: Callable[[], None] | None = None,
    ) -> None:
        """Append the withdrawal of ``seq``; with ``only``, as a request's ending, only
        while ``only`` accepts the ledger as read and again as stored (``_ending``)."""
        with self._lock:
            key = self._keys.get(seq)
        if key is None:
            request = self._approvals.request(seq)
            if request is None:
                raise PermissionStoreError(f"request {seq} is not known: it cannot be withdrawn")
            key = request.key

        def decide() -> tuple[str, dict[str, object]]:
            if only is not None:
                only()
            return DENIAL, withdrawal_payload(seq, key, reason, by, superseded_by=superseded_by)

        try:
            if only is None:
                kind, payload = decide()
                self._store().append(kind, SOURCE, payload)
            else:
                self._ending(SOURCE, decide)
        except EventStoreError as exc:
            raise PermissionStoreError(f"request {seq} could not be withdrawn: {exc}") from exc
        try:
            self.refresh()
        except PermissionStoreError as exc:
            _log.warning("request %d was withdrawn, but the store cannot be read: %s", seq, exc)

    def granted_by(self, grant: str, now: datetime) -> list[PermissionRequest]:
        """The HTTP and MCP requests a live approval naming ``grant`` answers, not yet
        withdrawn (``Approvals.granted_by``). Blocking."""
        self.refresh()
        found = (self._approvals.request(seq) for seq in self._approvals.granted_by(grant, now))
        return [request for request in found if request is not None]

    def withdraw_operations(self, operations: Iterable[str], reason: str, now: datetime) -> None:
        """Close every request these operations made that is still open, those a crash or a
        stop left before the operation noted them included. Blocking."""
        self.refresh()
        for seq in self._approvals.packages_requests(operations):
            self.withdraw(seq, reason, now)

    def close_operation(self, operation: str, seq: int | None, reason: str, now: datetime) -> None:
        """Close the requests of an operation that ends: the one it noted, from its key even
        if the store cannot be read, and any other the store holds for it. Blocking."""
        failed: PermissionStoreError | None = None
        if seq is not None:
            try:
                self.withdraw(seq, reason, now)
            except PermissionStoreError as exc:
                failed = exc
        try:
            self.withdraw_operations([operation], reason, now)
        except PermissionStoreError as exc:
            failed = failed or exc
        if failed is not None:
            raise failed

    def drifts(self) -> DriftLedger:
        """The middleware's tool-list drifts and their acceptances, read up to now. Blocking."""
        with self._drift_lock:
            if self.path.is_file():
                try:
                    with StoreReader(self.path, timeout=STORE_TIMEOUT) as reader:
                        records = list(reader.records(after=self._drift_seq, kinds=DRIFT_KINDS))
                except EventStoreError as exc:
                    raise PermissionStoreError(f"the event store cannot be read: {exc}") from exc
                self._drifts.load(records)
                if records:
                    self._drift_seq = records[-1].seq
            return self._drifts

    def record_acceptance(self, kind: str, payload: Mapping[str, object]) -> Record:
        """Record the user's acceptance, relayed by the workspace (source ``workspace``): of
        a drifted tool list (``mcp-tools-accepted``) or of a classification revision
        (``mcp-classification-accepted``). Blocking."""
        if kind not in (ACCEPTED_RECORD, CLASSIFICATION_ACCEPTED):
            raise ValueError(f"{kind!r} is not an acceptance")
        try:
            return self._store().append(kind, ANSWERS, payload)
        except EventStoreError as exc:
            raise PermissionStoreError(f"the acceptance could not be recorded: {exc}") from exc

    def record_drift(self, payload: Mapping[str, object], *, kind: str = DRIFT_RECORD) -> int:
        """Record, from a listing the agent runtime's client read and reported (source
        ``runtime``, D98), its drift, which the middleware's ``DriftLedger`` reads as its
        own, or (``mcp-tools-listing-reported``) that the report was taken. Blocking."""
        if kind not in (DRIFT_RECORD, LISTING_REPORTED_RECORD):
            raise ValueError(f"{kind!r} is not a listing record")
        try:
            return self._store().append(kind, RUNTIME, payload).seq
        except EventStoreError as exc:
            raise PermissionStoreError(f"the drift could not be recorded: {exc}") from exc

    def close(self) -> None:
        with self._lock:
            if self._writer is not None:
                self._writer.close()
                self._writer = None
