# SPDX-License-Identifier: MIT
"""``resolve``: the one state machine the policy middleware and the MCP proxy share."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from sandbox_science.policy.approvals import (
    APPROVAL,
    DENIAL,
    ESCALATION,
    Approvals,
    Approved,
    Denied,
    RequestKey,
    TimedOut,
    Unrecorded,
    Waiting,
    prepare_answer,
    withdrawal_payload,
)

NOW = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
DIGEST = "sha256:" + "a" * 64
KEY = RequestKey.http("sb", DIGEST, "POST", "example.org", 443, "/items")
OTHER_PATH = RequestKey.http("sb", DIGEST, "POST", "example.org", 443, "/other")


@dataclass(frozen=True)
class Record:
    seq: int
    time: str
    kind: str
    payload: dict[str, object]

    def data(self) -> dict[str, object]:
        return json.loads(json.dumps(self.payload))


def request(seq: int, on_timeout: str = "deny", key: RequestKey = KEY) -> Record:
    payload: dict[str, object] = {
        "target": key.payload(),
        "escalation": {"timeout_seconds": 600, "on_timeout": on_timeout},
    }
    return Record(seq, NOW.isoformat(), ESCALATION, payload)


def answer(
    seq: int, request_seq: int, kind: str, scope: str = "request", **extra: object
) -> Record:
    payload = {"request_seq": request_seq, "scope": scope, "target": KEY.payload(), **extra}
    return Record(seq, NOW.isoformat(), kind, payload)


def test_without_a_record_the_request_is_unrecorded() -> None:
    assert Approvals().resolve(KEY, NOW) == Unrecorded()


def test_a_recorded_request_waits_then_times_out_by_its_terms() -> None:
    approvals = Approvals()
    approvals.load([request(1)])
    waiting = approvals.resolve(KEY, NOW + timedelta(seconds=599))
    assert isinstance(waiting, Waiting)
    assert waiting.request.seq == 1
    timed_out = approvals.resolve(KEY, NOW + timedelta(seconds=600))
    assert isinstance(timed_out, TimedOut)
    assert timed_out.request.on_timeout == "deny"
    alert = Approvals()
    alert.load([request(1, "alert")])
    resolved = alert.resolve(KEY, NOW + timedelta(hours=1))
    assert isinstance(resolved, TimedOut)
    assert resolved.request.on_timeout == "alert"


def test_the_newest_live_answer_decides() -> None:
    approvals = Approvals()
    approvals.load([request(1), answer(2, 1, APPROVAL), answer(3, 1, DENIAL)])
    denied = approvals.resolve(KEY, NOW)
    assert isinstance(denied, Denied)
    assert denied.answer.seq == 3
    approvals.load([answer(4, 1, APPROVAL, expires=(NOW + timedelta(hours=1)).isoformat())])
    approved = approvals.resolve(KEY, NOW)
    assert isinstance(approved, Approved)
    assert approved.answer.seq == 4
    # Once it expires, the earlier denial decides again.
    assert isinstance(approvals.resolve(KEY, NOW + timedelta(hours=2)), Denied)


def test_an_answer_covers_only_what_its_scope_covers() -> None:
    approvals = Approvals()
    approvals.load([request(1), answer(2, 1, APPROVAL)])
    assert isinstance(approvals.resolve(KEY, NOW), Approved)
    assert approvals.resolve(OTHER_PATH, NOW) == Unrecorded()
    approvals.load([answer(3, 1, APPROVAL, scope="host")])
    assert isinstance(approvals.resolve(OTHER_PATH, NOW), Approved)


def test_no_answer_covers_another_tool_of_a_server() -> None:
    """A grant of a class on a server is the workspace's (D97): the ledger has no scope
    that reaches another tool, which a later revision of the server may have added."""
    from sandbox_science.policy.approvals.keys import RequestKey, check_scope

    def key(tool: str, arguments: str = "a" * 64) -> RequestKey:
        return RequestKey.mcp("p1", "orch", "sha256:p", "papers", "tools/call", tool, arguments)

    asked = key("search")
    assert check_scope("mcp", "server") is not None
    assert not asked.covers(key("fetch", "b" * 64), "server")
    assert asked.covers(key("search", "b" * 64), "tool")
    assert not asked.covers(key("fetch"), "tool")
    assert check_scope("http", "server") is not None


def test_an_old_server_answer_record_is_skipped() -> None:
    mcp = RequestKey.mcp("p1", "orch", DIGEST, "papers", "tools/call", "fetch", "a" * 64)
    approvals = Approvals()
    old = Record(1, NOW.isoformat(), ESCALATION, {
        "target": mcp.payload(), "escalation": {"timeout_seconds": 600, "on_timeout": "deny"},
    })  # fmt: skip
    answered = Record(2, NOW.isoformat(), APPROVAL, {
        "request_seq": 1, "scope": "server", "target": mcp.payload(),
    })  # fmt: skip
    approvals.load([old, answered])
    assert isinstance(approvals.resolve(mcp, NOW), Waiting)


def test_an_http_key_holds_a_body_digest_that_old_records_lack() -> None:
    from sandbox_science.policy.approvals import body_digest

    assert body_digest(b"") == ""
    with_body = RequestKey.http(
        "sb", DIGEST, "POST", "example.org", 443, "/items", body_digest(b"x")
    )
    assert not KEY.covers(with_body, "request")  # another body
    assert KEY.covers(with_body, "host")  # a host answer covers any body
    old = {name: value for name, value in KEY.payload().items() if name != "body"}
    assert RequestKey.from_payload(old) == KEY  # recorded before body digests: no body


def test_an_expired_approval_asks_again() -> None:
    approvals = Approvals()
    later = NOW + timedelta(hours=2)
    approvals.load(
        [request(1), answer(2, 1, APPROVAL, expires=(NOW + timedelta(hours=1)).isoformat())]
    )
    assert isinstance(approvals.resolve(KEY, NOW), Approved)
    # Not the old request's timeout (which would deny it for good): unrecorded, so the
    # component records a new request for the user to answer.
    assert approvals.resolve(KEY, later) == Unrecorded()
    approvals.load([Record(3, later.isoformat(), ESCALATION, request(3).payload)])
    found = approvals.resolve(KEY, later)
    assert isinstance(found, Waiting)
    assert found.request.seq == 3


MCP_KEY = RequestKey.mcp("p1", "orch", DIGEST, "papers", "tools/call", "fetch", "a" * 64)


def mcp_call(**changed: str) -> dict[str, str | int]:
    """The fields a caller that relays a refusal knows: all but the caller and revision."""
    fields: dict[str, str | int] = {
        name: value
        for name, value in MCP_KEY.fields().items()
        if name not in ("caller", "policy_digest")
    }
    return {**fields, **changed}


def mcp_answer(seq: int, request_seq: int, kind: str, scope: str = "call") -> Record:
    payload = {"request_seq": request_seq, "scope": scope, "target": MCP_KEY.payload()}
    return Record(seq, NOW.isoformat(), kind, payload)


def test_a_waiting_request_is_confirmed_only_for_its_own_call() -> None:
    approvals = Approvals()
    approvals.load([request(1, key=MCP_KEY)])
    assert approvals.confirms(1, "approval_required", mcp_call(), NOW)
    assert not approvals.confirms(1, "approval_required", mcp_call(tool="search"), NOW)
    assert not approvals.confirms(1, "approval_required", mcp_call(arguments="b" * 64), NOW)
    assert not approvals.confirms(1, "approval_required", mcp_call(project_id="p2"), NOW)
    assert not approvals.confirms(1, "approval_required", mcp_call(server="web"), NOW)
    assert not approvals.confirms(2, "approval_required", mcp_call(), NOW)  # no such request
    assert not approvals.confirms(1, "approval_required", {"host": "example.org"}, NOW)
    assert not approvals.confirms(1, "approval_denied", mcp_call(), NOW)  # nobody denied it
    assert not approvals.confirms(1, "escalation_timed_out", mcp_call(), NOW)
    assert not approvals.confirms(1, "policy_denied", mcp_call(), NOW)


def test_an_answered_request_is_confirmed_as_it_stands() -> None:
    approvals = Approvals()
    approvals.load([request(1, key=MCP_KEY), mcp_answer(2, 1, APPROVAL)])
    # Approved after the refusal: the next try proceeds, so the wait it starts is short.
    assert approvals.confirms(1, "approval_required", mcp_call(), NOW)
    approvals.load([mcp_answer(3, 1, DENIAL)])
    assert not approvals.confirms(1, "approval_required", mcp_call(), NOW)
    assert approvals.confirms(1, "approval_denied", mcp_call(), NOW)
    assert not approvals.confirms(1, "approval_denied", mcp_call(arguments="b" * 64), NOW)


def test_a_denial_by_tool_is_confirmed_for_the_tool_with_other_arguments() -> None:
    approvals = Approvals()
    approvals.load([request(1, key=MCP_KEY), mcp_answer(2, 1, DENIAL, scope="tool")])
    assert approvals.confirms(1, "approval_denied", mcp_call(arguments="b" * 64), NOW)
    assert not approvals.confirms(1, "approval_denied", mcp_call(tool="search"), NOW)


def test_a_timed_out_request_is_confirmed_as_timed_out_only() -> None:
    approvals = Approvals()
    approvals.load([request(1, key=MCP_KEY)])
    later = NOW + timedelta(minutes=11)
    assert approvals.confirms(1, "escalation_timed_out", mcp_call(), later)
    assert not approvals.confirms(1, "escalation_timed_out", mcp_call(tool="search"), later)
    assert not approvals.confirms(1, "approval_required", mcp_call(), later)


GRANT = "grant-" + "1" * 20
READ = RequestKey.http("sb", DIGEST, "GET", "data.example.org", 443, "/a")
READ_ELSEWHERE = RequestKey.http("sb", DIGEST, "GET", "data.example.org", 443, "/b")


def granted(seq: int, request_seq: int, *grants: str, hours: float = 1) -> Record:
    """A host approval the workspace relayed from ``grants`` (D97)."""
    expires = (NOW + timedelta(hours=hours)).isoformat()
    payload = {
        "request_seq": request_seq, "scope": "host", "target": READ.payload(),
        "expires": expires, "grants": list(grants),
    }  # fmt: skip
    return Record(seq, NOW.isoformat(), APPROVAL, payload)


def withdrawn(seq: int, request_seq: int, at: datetime) -> Record:
    """The worker's withdrawal of an answered request whose grant the user revoked."""
    payload = withdrawal_payload(request_seq, READ, "grant revoked")
    return Record(seq, at.isoformat(), DENIAL, payload)


def test_a_superseded_request_takes_no_answer_and_names_its_successor() -> None:
    """CS-37: a request the worker withdrew for a later request of the same call, under
    another policy revision, says so to an answer, naming the request to answer instead."""
    approvals = Approvals()
    payload = withdrawal_payload(1, READ, "superseded by request 7", superseded_by=7)
    approvals.load([request(1, key=READ), Record(2, NOW.isoformat(), DENIAL, payload)])
    assert approvals.withdrawn(1)
    assert approvals.superseded_by(1) == 7
    with pytest.raises(ValueError, match="superseded by request 7") as refused:
        prepare_answer(approvals, 1, approve=True, scope="host", hours=1, now=NOW)
    assert "answer request 7" in str(refused.value)
    # A withdrawal for a revoked grant names no successor, as before.
    approvals.load([request(3, key=READ), withdrawn(4, 3, NOW)])
    assert approvals.superseded_by(3) is None


def test_a_withdrawal_ends_a_grants_answer_and_the_next_try_asks_again() -> None:
    approvals = Approvals()
    approvals.load([request(1, key=READ), granted(2, 1, GRANT)])
    assert isinstance(approvals.resolve(READ_ELSEWHERE, NOW), Approved)
    assert approvals.granted_by(GRANT, NOW) == [1]
    assert approvals.granted_by("grant-" + "2" * 20, NOW) == []
    later = NOW + timedelta(minutes=2)
    approvals.load([withdrawn(3, 1, later)])
    assert approvals.withdrawn(1)
    # Nothing covers the host now, and nothing is denied either: each try is a new
    # request, the user's or a grant's.
    assert approvals.resolve(READ, later) == Unrecorded()
    assert approvals.resolve(READ_ELSEWHERE, later) == Unrecorded()
    assert approvals.granted_by(GRANT, later) == []
    assert 1 not in [pending.seq for pending in approvals.unanswered()]
    # The withdrawn request takes no answer again: refused, and ignored if recorded.
    with pytest.raises(ValueError, match="withdrawn when its grant was revoked"):
        prepare_answer(approvals, 1, approve=True, scope="host", hours=1, now=later)
    approvals.load([granted(4, 1, GRANT, hours=5)])
    assert approvals.resolve(READ_ELSEWHERE, later) == Unrecorded()
    # A new request of the same key is answered as any other.
    approvals.load([request(5, key=READ), answer(6, 5, APPROVAL, scope="request")])
    assert approvals.pending(READ) is not None


def test_a_withdrawal_ends_only_its_own_requests_answers() -> None:
    other = RequestKey.http("sb", DIGEST, "GET", "data.example.org", 443, "/c")
    approvals = Approvals()
    approvals.load([request(1, key=READ), granted(2, 1, GRANT)])
    approvals.load([
        request(3, key=other),
        Record(4, NOW.isoformat(), APPROVAL, {
            "request_seq": 3, "scope": "request", "target": other.payload(),
            "expires": (NOW + timedelta(hours=1)).isoformat(),
        }),
    ])  # fmt: skip
    approvals.load([withdrawn(5, 1, NOW)])
    assert isinstance(approvals.resolve(other, NOW), Approved)  # the user's own answer
    assert approvals.resolve(READ, NOW) == Unrecorded()


def test_an_answer_names_the_grants_it_comes_from() -> None:
    approvals = Approvals()
    approvals.load([request(1, key=READ)])
    kind, payload = prepare_answer(
        approvals, 1, approve=True, scope="host", hours=1, now=NOW, grants=(GRANT,)
    )
    assert (kind, payload["grants"]) == (APPROVAL, [GRANT])
    _, plain = prepare_answer(approvals, 1, approve=True, scope="host", hours=1, now=NOW)
    assert "grants" not in plain  # an answer from no grant is recorded as it always was
    approvals.load([Record(2, NOW.isoformat(), kind, payload)])
    assert approvals.granted_by(GRANT, NOW) == [1]
    assert approvals.granted_by(GRANT, NOW + timedelta(hours=2)) == []  # expired
    with pytest.raises(ValueError, match="approved already"):  # a request ends one way
        prepare_answer(approvals, 1, approve=False, scope="host", hours=None, now=NOW)
