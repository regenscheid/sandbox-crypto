# SPDX-License-Identifier: MIT
"""What the ``pending``, ``approve`` and ``deny`` commands of the policy middleware and the
MCP proxy share: each reads its own event store and appends to it as the operator.

A request ends one way only, whoever ends it (``prepare_answer``): the operator's answer,
the user's, the worker's refusal for a delegating run, its withdrawal or supersession.
Each writer decides on the records it read and decides again, in the store's write
transaction that appends its record, on those stored since (``EventStore.append_checked``),
so that the command line, another process than the worker, never ends a request the
worker ended meanwhile, nor the other way round."""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta
from typing import Final

from .keys import DEFAULT_SCOPES, check_scope
from .ledger import APPROVAL, DENIAL, Approvals, RecordLike
from .records import AnsweredBy, answer_payload
from .render import pending_lines, request_lines

MAX_APPROVAL_HOURS: Final = 24 * 30

Check = Callable[[Sequence[RecordLike]], None]
"""Decides again on the records stored since those read; raises ValueError to refuse."""
Append = Callable[[str, dict[str, object], int, Check], int]
"""Appends a record of a kind and payload as the operator, once the check accepts the
records stored after the sequence number given, in the write transaction that appends it
(``EventStore.append_checked``); returns its sequence number."""


def prepare_answer(
    approvals: Approvals,
    seq: int,
    *,
    approve: bool,
    scope: str | None,
    hours: float | None,
    now: datetime,
    grants: tuple[str, ...] = (),
    by: AnsweredBy | None = None,
) -> tuple[str, dict[str, object]]:
    """The kind and payload of an approval or denial of request ``seq``; ValueError if invalid.

    The scope defaults to the request itself; an approval lasts ``hours``. ``grants`` names
    the workspace's grants the answer comes from, and ``by`` the user who gave it. A request
    ends one way only, so one answered already, withdrawn or superseded is refused, saying
    how it ended; a later request of the same call, once an approval expired, is answered
    on its own.
    """
    request = approvals.request(seq)
    if request is None:
        raise ValueError(f"no permission request {seq}")
    if approvals.withdrawn(seq):
        if request.key.kind == "packages":
            raise ValueError(
                f"permission request {seq} was withdrawn: its provisioning operation has "
                "ended, and its files can no longer be granted"
            )
        later = approvals.superseded_by(seq)
        if later is not None:
            raise ValueError(
                f"permission request {seq} was superseded by request {later}, the same call "
                "under the project's new policy revision: the call waits on that one, so "
                f"answer request {later}"
            )
        raise ValueError(
            f"permission request {seq} was withdrawn when its grant was revoked; "
            "a new try asks again"
        )
    found = approvals.answer_to(seq)
    if found is not None:
        said = "approved" if found.kind == "approval" else "denied"
        raise ValueError(f"permission request {seq} was {said} already")
    scope = scope or DEFAULT_SCOPES[request.key.kind]
    problem = check_scope(request.key.kind, scope)
    if problem is not None:
        raise ValueError(problem)
    expires = None
    if approve and hours is not None:
        if not 0 < hours <= MAX_APPROVAL_HOURS:
            raise ValueError(
                f"an approval lasts more than 0 and at most {MAX_APPROVAL_HOURS} hours"
            )
        expires = now + timedelta(hours=hours)
    return (APPROVAL if approve else DENIAL), answer_payload(request, scope, expires, grants, by)


def pending(records: Iterable[RecordLike], seq: int | None = None) -> int:
    """Print the requests nobody answered, or request ``seq`` in full; the exit status."""
    approvals = Approvals()
    approvals.load(records)
    if seq is not None:
        shown = request_lines(approvals, seq)
        if shown is None:
            print(f"error: no permission request {seq}", file=sys.stderr)
            return 1
        print("\n".join(shown))
        return 0
    lines = pending_lines(approvals)
    print("\n".join(lines) if lines else "no permission requests are waiting")
    return 0


def answer(
    records: Iterable[RecordLike],
    append: Append,
    seq: int,
    *,
    approve: bool,
    scope: str | None,
    hours: float | None,
    now: datetime,
) -> int:
    """Append an approval or a denial of permission request ``seq``; the exit status. The
    answer is decided on ``records`` and decided again on those stored since, in the
    transaction that appends it, so that a request another writer ended meanwhile is
    refused as one that had ended before."""
    approvals = Approvals()
    approvals.load(records)
    seen = approvals.last_seq

    def decide() -> tuple[str, dict[str, object]]:
        return prepare_answer(approvals, seq, approve=approve, scope=scope, hours=hours, now=now)

    def again(later: Sequence[RecordLike]) -> None:
        approvals.load(later)
        decide()

    try:
        kind, payload = decide()
        record = append(kind, payload, seen, again)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{'approved' if approve else 'denied'} request {seq} as record {record}")
    files = approvals.files(seq)
    if files and approve:
        print(f"its {len(files)} package files may download; pending --request {seq} lists them")
    return 0
