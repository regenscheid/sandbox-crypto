# SPDX-License-Identifier: MIT
"""Network and package permission requests, listed and answered for the workspace (D97):
the worker's routes over the policy middleware's event store."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient

from sandbox_science.contracts import EnvironmentInfo, EnvironmentState
from sandbox_science.contracts.permission_requests import MAX_LISTED
from sandbox_science.contracts.worker import PROTOCOL_HEADER, PROTOCOL_VERSION
from sandbox_science.event_store import EventStore, StoreReader
from sandbox_science.policy.approvals import (
    KINDS,
    Approvals,
    RequestKey,
    body_digest,
    prepare_answer,
    request_lines,
    withdrawal_payload,
)
from sandbox_science.testing import FakeClock
from sandbox_science.worker import permissions as permissions_module
from sandbox_science.worker.app import create_app
from sandbox_science.worker.artifacts import Blobs
from sandbox_science.worker.backends import LocalBackend
from sandbox_science.worker.environments import Environments
from sandbox_science.worker.manager import ExecutionManager
from sandbox_science.worker.permission_requests import PermissionDesk
from sandbox_science.worker.permissions import Permissions
from sandbox_science.worker.settings import ClientSettings, LocalBackendSettings, token_digest
from sandbox_science.worker.store import Store

POOL = "test-secret-permissions-pool-token-0000"
TOKENS = {name: f"test-secret-permissions-{name}-0000" for name in ("workspace", "harness")}
DIGEST = "sha256:" + "b" * 64
NOW = datetime(2026, 10, 24, 12, 0, tzinfo=UTC)
ClientFactory = Callable[..., Awaitable[TestClient[Any, Any]]]


def environment(env: str, project: str, sandbox: str) -> EnvironmentInfo:
    return EnvironmentInfo(
        environment_id=env, project_id=project, profile="minimal", image="img", sandbox=env,
        sandbox_id=sandbox, policy=DIGEST, state=EnvironmentState.READY, created_at=NOW,
        updated_at=NOW,
    )  # fmt: skip


def escalate(store: EventStore, key: RequestKey, **extra: object) -> int:
    payload = {
        "target": key.payload(),
        "escalation": {"timeout_seconds": 1800, "on_timeout": "deny"},
        "rule": "writes",
        **extra,
    }
    return store.append("escalation", "policy-middleware", payload).seq


def headers(name: str | None = None) -> dict[str, str]:
    token = POOL if name is None else TOKENS[name]
    return {"Authorization": f"Bearer {token}", PROTOCOL_HEADER: str(PROTOCOL_VERSION)}


@pytest_asyncio.fixture
async def api(
    aiohttp_client: ClientFactory, tmp_path: Path
) -> AsyncIterator[tuple[TestClient[Any, Any], EventStore, Permissions]]:
    store = Store(tmp_path / "worker.sqlite3")
    manager = ExecutionManager(
        store, LocalBackend(LocalBackendSettings(), tmp_path), Blobs(tmp_path / "artifacts"),
        pool_id="test", max_artifact_size=1024, state_dir=tmp_path,
    )  # fmt: skip
    events = tmp_path / "events.db"
    sink = EventStore(events, timeout=5)
    permissions = Permissions(events)
    owned = [environment("env1", "p1", "sbx-1"), environment("env2", "p2", "sbx-2")]
    environments = cast(
        Environments,
        SimpleNamespace(
            deleted=[], required_deleted=[], required_deleting=[], confirmed_deleted=[],
            reusing=[], records=SimpleNamespace(listed=lambda _projects: owned),
        ),
    )  # fmt: skip
    desk = PermissionDesk(permissions, lambda: owned, FakeClock(NOW))
    clients = [
        ClientSettings(
            name=name, token_sha256=token_digest(token), projects=("p1",),
            operator=name == "workspace",
        )
        for name, token in TOKENS.items()
    ]  # fmt: skip
    client = await aiohttp_client(
        create_app(manager, POOL, environments, clients, permission_desk=desk)
    )
    try:
        yield client, sink, permissions
    finally:
        permissions.close()
        sink.close()
        store.close()


async def test_a_projects_network_and_package_requests_are_listed_with_their_cards(
    api: tuple[TestClient[Any, Any], EventStore, Permissions],
) -> None:
    client, sink, _ = api
    post = RequestKey.http("sbx-1", DIGEST, "POST", "api.example.org", 443, "/send", "a" * 64)
    summary = {
        "method": "POST", "host": "api.example.org", "port": 443, "path": "/send",
        "size": 12, "content_type": "application/json", "fields": {"to": "x@example.org"},
    }  # fmt: skip
    first = escalate(sink, post, caller_kind="code", summary=summary, max_grant="once")
    cache = RequestKey.http("sbx-1", DIGEST, "GET", "cache.local", 8090, "/pypi/f/x.whl")
    package = {"ecosystem": "pypi", "name": "fpylll", "channel": None}
    second = escalate(sink, cache, caller_kind="code", package=package)
    files = RequestKey.packages("sbx-1", DIGEST, "op-1", ["/conda/c/x.conda"])
    third = escalate(
        sink, files, files=[{"path": "/conda/c/x.conda", "ecosystem": "conda", "channel": "c"}],
        valid_until="2030-01-01T00:00:00+00:00", session_id="s-1", caller_kind="agent",
        purpose="the agent's words", asked="Conda: x",
    )  # fmt: skip
    escalate(sink, RequestKey.http("sbx-2", DIGEST, "GET", "other.org", 443, "/"))  # p2's
    refs = "/lab/none.git/info/refs"
    push = escalate(
        sink, RequestKey.http("sbx-1", DIGEST, "GET", "git.org", 443, refs), caller_kind="code",
        summary={"method": "GET", "host": "git.org", "port": 443, "path": refs, "size": 0,
                 "git_service": "receive-pack"},
    )  # fmt: skip
    listed = await client.get("/v1/permission-requests?project=p1", headers=headers("workspace"))
    assert listed.status == 200, await listed.text()
    body = await listed.json()
    requests = body["requests"]
    assert [item["seq"] for item in requests] == [first, second, third, push]
    assert body["truncated"] == 0
    network, download, install, git = requests
    assert (git["http"]["git_service"], network["http"]["git_service"]) == ("receive-pack", None)
    assert (network["kind"], network["caller_kind"], network["max_grant"]) == (
        "network", "code", "once",
    )  # fmt: skip
    assert network["http"]["fields"] == {"to": "x@example.org"}
    assert network["session_id"] is None
    assert (download["kind"], download["packages"]["package"]) == ("packages", "fpylll")
    assert download["packages"]["sources"] == [{"ecosystem": "pypi", "channel": None}]
    assert (install["kind"], install["session_id"], install["caller_kind"]) == (
        "packages", "s-1", "agent",
    )  # fmt: skip
    assert install["packages"]["sources"] == [{"ecosystem": "conda", "channel": "c"}]
    assert install["max_grant"] == "project"
    # Another project's requests are not this client's to list.
    other = await client.get("/v1/permission-requests?project=p2", headers=headers("workspace"))
    assert other.status == 403


async def test_only_an_operator_client_lists_or_answers(
    api: tuple[TestClient[Any, Any], EventStore, Permissions],
) -> None:
    client, sink, _ = api
    seq = escalate(sink, RequestKey.http("sbx-1", DIGEST, "GET", "data.org", 443, "/a"))
    # The run service's token never answers its own sandbox's requests.
    listed = await client.get("/v1/permission-requests?project=p1", headers=headers("harness"))
    assert listed.status == 403
    answered = await client.post(
        f"/v1/permission-requests/{seq}/answer",
        json={"approve": True, "scope": "host"},
        headers=headers("harness"),
    )
    assert answered.status == 403


async def test_an_answer_is_recorded_for_the_middleware_and_bounded_by_kind(
    api: tuple[TestClient[Any, Any], EventStore, Permissions],
) -> None:
    client, sink, permissions = api
    key = RequestKey.http("sbx-1", DIGEST, "GET", "data.org", 443, "/a", body_digest(b""))
    seq = escalate(sink, key)
    cache = RequestKey.http("sbx-1", DIGEST, "GET", "cache.local", 8090, "/pypi/f/x.whl")
    download = escalate(sink, cache, package={"ecosystem": "pypi", "name": "x"})
    foreign = escalate(sink, RequestKey.http("sbx-2", DIGEST, "GET", "o.org", 443, "/"))
    path = "/v1/permission-requests/{}/answer"
    refused = await client.post(
        path.format(download), json={"approve": True, "scope": "host"}, headers=headers()
    )
    assert refused.status == 409  # a host answer would cover the whole package cache
    missing = await client.post(
        path.format(foreign), json={"approve": True, "scope": "host"}, headers=headers("workspace")
    )
    assert missing.status == 404  # another project's request is not found
    bad = await client.post(
        path.format(seq), json={"approve": True, "scope": "server"}, headers=headers("workspace")
    )
    assert bad.status == 400
    answered = await client.post(
        path.format(seq),
        json={"approve": True, "scope": "host", "hours": 1},
        headers=headers("workspace"),
    )
    assert answered.status == 201, await answered.text()
    body = await answered.json()
    assert (body["seq"], body["kind"]) == (seq, "approval")
    with StoreReader(sink.path) as reader:
        records = list(reader.records(kinds=KINDS))
    assert (records[-1].kind, records[-1].source) == ("approval", "workspace")
    approvals = Approvals()
    approvals.load(records)
    other_path = RequestKey.http("sbx-1", DIGEST, "GET", "data.org", 443, "/b")
    assert approvals.answer(other_path, NOW) is not None  # the middleware lets it through
    listed = await client.get("/v1/permission-requests?project=p1", headers=headers("workspace"))
    assert seq not in [item["seq"] for item in (await listed.json())["requests"]]
    del permissions


GRANT = "grant-" + "d" * 20


async def test_revoking_a_grant_withdraws_its_live_answers_and_nothing_else(
    api: tuple[TestClient[Any, Any], EventStore, Permissions],
) -> None:
    client, sink, _ = api
    key = RequestKey.http("sbx-1", DIGEST, "GET", "data.org", 443, "/a", body_digest(b""))
    granted = escalate(sink, key)
    once = escalate(sink, RequestKey.http("sbx-1", DIGEST, "GET", "data.org", 443, "/once"))
    other_grant = escalate(sink, RequestKey.http("sbx-1", DIGEST, "GET", "o.org", 443, "/"))
    path = "/v1/permission-requests/{}/answer"
    for seq, body in (
        (granted, {"approve": True, "scope": "host", "hours": 1, "grants": [GRANT]}),
        (once, {"approve": True, "scope": "request", "hours": 1}),
        (other_grant, {"approve": True, "scope": "host", "hours": 1,
                       "grants": ["grant-" + "e" * 20]}),
    ):  # fmt: skip
        answered = await client.post(path.format(seq), json=body, headers=headers("workspace"))
        assert answered.status == 201, await answered.text()
    bad = await client.post(
        path.format(once), json={"approve": True, "scope": "host", "grants": ["mine"]},
        headers=headers("workspace"),
    )  # fmt: skip
    assert bad.status == 400  # not a grant's id
    withdraw = {"project_id": "p1", "grant": GRANT}
    refused = await client.post(
        "/v1/permission-grants/withdraw", json=withdraw, headers=headers("harness")
    )
    assert refused.status == 403  # an operator client's only
    foreign = await client.post(
        "/v1/permission-grants/withdraw", json={**withdraw, "project_id": "p2"},
        headers=headers("workspace"),
    )  # fmt: skip
    assert foreign.status == 403
    done = await client.post(
        "/v1/permission-grants/withdraw", json=withdraw, headers=headers("workspace")
    )
    assert done.status == 200, await done.text()
    assert (await done.json())["requests"] == [granted]
    again = await client.post(
        "/v1/permission-grants/withdraw", json=withdraw, headers=headers("workspace")
    )
    assert (await again.json())["requests"] == []  # nothing more to withdraw
    with StoreReader(sink.path) as reader:
        records = list(reader.records(kinds=KINDS))
    assert (records[-1].kind, records[-1].source) == ("denial", "worker")
    approvals = Approvals()
    approvals.load(records)
    now = NOW  # the desk's clock, which the answers' expiry counts from
    elsewhere = RequestKey.http("sbx-1", DIGEST, "GET", "data.org", 443, "/b")
    assert approvals.answer(elsewhere, now) is None  # the middleware asks again
    assert approvals.answer(RequestKey.http("sbx-1", DIGEST, "GET", "data.org", 443, "/once"), now)
    assert approvals.answer(RequestKey.http("sbx-1", DIGEST, "GET", "o.org", 443, "/x"), now)
    late = await client.post(
        path.format(granted), json={"approve": True, "scope": "host", "hours": 1},
        headers=headers("workspace"),
    )  # fmt: skip
    assert late.status == 409  # a withdrawn request takes no answer again


async def test_an_answer_and_a_withdrawal_keep_the_user_who_gave_them(
    api: tuple[TestClient[Any, Any], EventStore, Permissions],
) -> None:
    """Protocol 21: the answer's ``by`` and the withdrawal's are stored with the record,
    and the middleware's ``pending --request`` names them; an answer without one names
    nobody."""
    client, sink, _ = api
    alice = {"kind": "user", "user": "authentik:alice", "sub": "sub-alice"}
    granted = escalate(sink, RequestKey.http("sbx-1", DIGEST, "GET", "data.org", 443, "/a"))
    denied = escalate(sink, RequestKey.http("sbx-1", DIGEST, "POST", "data.org", 443, "/b"))
    relayed = escalate(sink, RequestKey.http("sbx-1", DIGEST, "GET", "data.org", 443, "/c"))
    path = "/v1/permission-requests/{}/answer"
    for seq, body in (
        (granted, {"approve": True, "scope": "host", "hours": 1, "grants": [GRANT], "by": alice}),
        (denied, {"approve": False, "scope": "request", "by": {"user": "user"}}),
        (relayed, {"approve": True, "scope": "request", "hours": 1, "grants": [GRANT]}),
    ):  # fmt: skip
        answered = await client.post(path.format(seq), json=body, headers=headers("workspace"))
        assert answered.status == 201, await answered.text()
    nobody = await client.post(
        path.format(denied), json={"approve": False, "scope": "request", "by": {"user": ""}},
        headers=headers("workspace"),
    )  # fmt: skip
    assert nobody.status == 400  # a user is named, or no one is
    bob = {"kind": "user", "user": "authentik:bob", "sub": "sub-bob"}
    withdraw = {"project_id": "p1", "grant": GRANT, "by": bob}
    done = await client.post(
        "/v1/permission-grants/withdraw", json=withdraw, headers=headers("workspace")
    )
    assert done.status == 200, await done.text()
    with StoreReader(sink.path) as reader:
        records = list(reader.records(kinds=KINDS))
    by = {
        (record.kind, record.data()["request_seq"], record.data().get("withdrawn") is True):
        record.data().get("by")
        for record in records
        if record.kind != "escalation"
    }  # fmt: skip
    assert by == {
        ("approval", granted, False): alice,
        ("denial", denied, False): {"kind": "user", "user": "user"},
        ("approval", relayed, False): None,
        ("denial", granted, True): bob,
        ("denial", relayed, True): bob,
    }
    approvals = Approvals()
    approvals.load(records)
    denial = approvals.answer_to(denied)
    assert denial is not None
    assert denial.by is not None
    assert (denial.by.user, denial.by.sub) == ("user", None)
    shown = request_lines(approvals, granted)
    assert shown is not None
    assert shown[1].strip() == "withdrawn: its grant was revoked by authentik:bob"


ARGS = "c" * 64
LONG = {"timeout_seconds": 10**9, "on_timeout": "deny"}
"""Terms that keep a request waiting whatever the test clock says."""


def held_call(sink: EventStore, project: str = "p1", tool: str = "send", **extra: object) -> int:
    """An MCP call the middleware holds (D98), recorded as the middleware records one."""
    key = RequestKey.mcp(project, "agent-runtime", DIGEST, "papers", "tools/call", tool, ARGS)
    return escalate(
        sink, key, escalation=LONG, project=project, caller="agent-runtime", session="s-1",
        run="main-1", server="papers", method="tools/call", tool=tool, effect="communicate",
        max_grant="session", caller_kind="agent", summary={"recipient": "a@example.org"},
    )  # fmt: skip


async def test_a_held_direct_mcp_call_is_listed_and_answered_for_its_call(
    api: tuple[TestClient[Any, Any], EventStore, Permissions],
) -> None:
    client, sink, _ = api
    seq = held_call(sink)
    held_call(sink, project="p2")  # another project's
    listed = await client.get("/v1/permission-requests?project=p1", headers=headers("workspace"))
    (item,) = (await listed.json())["requests"]
    assert (item["seq"], item["kind"], item["environment_id"]) == (seq, "mcp", None)
    assert (item["session_id"], item["caller_kind"], item["max_grant"]) == (
        "s-1",
        "agent",
        "session",
    )
    assert item["run"] == "main-1"  # the run the middleware recorded (DA-4)
    assert item["mcp"] == {
        "server": "papers", "method": "tools/call", "tool": "send", "effect": "communicate",
        "summary": {"recipient": "a@example.org"},
    }  # fmt: skip
    path = f"/v1/permission-requests/{seq}/answer"
    wrong = await client.post(
        path, json={"approve": True, "scope": "host"}, headers=headers("workspace")
    )
    assert wrong.status == 409  # a call is answered for itself only
    answered = await client.post(
        path, json={"approve": True, "scope": "call", "hours": 0.25}, headers=headers("workspace")
    )
    assert answered.status == 201, await answered.text()
    with StoreReader(sink.path) as reader:
        approvals = Approvals()
        approvals.load(list(reader.records(kinds=KINDS)))
    key = RequestKey.mcp("p1", "agent-runtime", DIGEST, "papers", "tools/call", "send", ARGS)
    found = approvals.answer(key, NOW)
    assert found is not None
    assert found.kind == "approval"


async def test_a_refusal_is_confirmed_only_for_its_own_call_and_project(
    api: tuple[TestClient[Any, Any], EventStore, Permissions],
) -> None:
    client, sink, _ = api
    seq = held_call(sink)
    network = escalate(sink, RequestKey.http("sbx-1", DIGEST, "GET", "data.org", 443, "/a"))
    call = {
        "reason": "approval_required", "project_id": "p1", "server": "papers",
        "method": "tools/call", "tool": "send", "arguments": ARGS,
    }  # fmt: skip

    async def confirmed(number: int, body: Mapping[str, object], who: str = "harness") -> object:
        response = await client.post(
            f"/v1/permission-requests/{number}/confirm", json=body, headers=headers(who)
        )
        assert response.status == 200, await response.text()
        return (await response.json())["confirmed"]

    # The run service's own token may ask, for its projects; the answer is yes or no.
    assert await confirmed(seq, call) is True
    assert await confirmed(seq, {**call, "arguments": "d" * 64}) is False  # another call's
    assert await confirmed(seq, {**call, "tool": "other"}) is False
    assert await confirmed(seq, {**call, "reason": "approval_denied"}) is False  # not so
    assert await confirmed(network, call) is False  # not an MCP request
    assert await confirmed(999, call) is False  # none
    other = await client.post(
        f"/v1/permission-requests/{seq}/confirm",
        json={**call, "project_id": "p2"},
        headers=headers("harness"),
    )
    assert other.status == 403  # not this client's project
    malformed = await client.post(
        f"/v1/permission-requests/{seq}/confirm",
        json={**call, "arguments": "not-a-digest"},
        headers=headers("harness"),
    )
    assert malformed.status == 400


def hold(store: EventStore, key: RequestKey, caller: str, timeout: int = 30 * 86400) -> int:
    payload = {
        "target": key.payload(),
        "escalation": {"timeout_seconds": timeout, "on_timeout": "deny"},
        "rule": "detect.same-url",
        "reason": "101 calls to a.org within 600 s",
        "caller_kind": caller,
        "policy": {"name": "p", "digest": DIGEST},
        "max_grant": "once",
        "hold": {
            "rule": "same-url", "count": 101, "threshold": 100, "window_seconds": 600,
            "host": "a.org", "requests": [{"method": "GET", "host": "a.org", "target": "/x"}],
        },
    }  # fmt: skip
    return store.append("escalation", "policy-middleware", payload).seq


async def test_holds_of_a_sessions_calls_are_listed_and_cleared_or_stopped(
    api: tuple[TestClient[Any, Any], EventStore, Permissions],
) -> None:
    # D103: research code's hold is its sandbox's, whose environment names the project;
    # the agent's is its session's, which its key names.
    client, sink, _ = api
    stamp = "2026-10-24T12:00:00.000000+00:00"
    code = hold(sink, RequestKey.hold("", "sbx-1", "", "same-url", stamp), "code")
    agent = hold(sink, RequestKey.hold("p1", "sbx-a", "s-1", "same-url", stamp), "agent")
    hold(sink, RequestKey.hold("", "sbx-2", "", "same-url", stamp), "code")  # p2's
    hold(sink, RequestKey.hold("p2", "sbx-b", "s-9", "same-url", stamp), "agent")  # p2's
    listed = await client.get("/v1/permission-requests?project=p1", headers=headers("workspace"))
    requests = (await listed.json())["requests"]
    assert [(item["seq"], item["kind"]) for item in requests] == [(code, "hold"), (agent, "hold")]
    first, second = requests
    assert (first["session_id"], first["caller_kind"], second["session_id"]) == (
        None, "code", "s-1",
    )  # fmt: skip
    assert first["hold"]["requests"] == [{"method": "GET", "host": "a.org", "target": "/x"}]
    assert (first["max_grant"], first["timed_out"], first["rule"]) == (
        "once", False, "detect.same-url",
    )  # fmt: skip
    path = "/v1/permission-requests/{}/answer"
    wrong = await client.post(
        path.format(code), json={"approve": True, "scope": "host"}, headers=headers("workspace")
    )
    assert wrong.status == 409
    for seq, approve in ((code, True), (agent, False)):
        answered = await client.post(
            path.format(seq),
            json={"approve": approve, "scope": "session"},
            headers=headers("workspace"),
        )
        assert answered.status == 201, await answered.text()
    with StoreReader(sink.path) as reader:
        answers = [r.kind for r in reader.records(kinds=KINDS) if r.kind != "escalation"]
    assert answers == ["approval", "denial"]
    left = await client.get("/v1/permission-requests?project=p1", headers=headers("workspace"))
    assert (await left.json())["requests"] == []


def test_requests_that_timed_out_leave_the_listing_to_those_that_wait(tmp_path: Path) -> None:
    # Nothing answers a request that timed out: 256 of them must not crowd out a new one,
    # nor a hold, which waits until it is answered whatever its record's timeout says.
    later = NOW + timedelta(minutes=10)
    events = tmp_path / "events.db"
    short = {"timeout_seconds": 60, "on_timeout": "deny"}
    with EventStore(events, timeout=5, clock=lambda: NOW) as sink:
        for i in range(256):
            key = RequestKey.http("sbx-1", DIGEST, "POST", "data.org", 443, f"/t{i}", ARGS)
            escalate(sink, key, escalation=short)
        new = escalate(
            sink, RequestKey.http("sbx-1", DIGEST, "POST", "data.org", 443, "/new", ARGS),
            escalation=LONG,
        )  # fmt: skip
        stamp = "2026-10-24T12:00:00.000000+00:00"
        held = hold(sink, RequestKey.hold("p1", "sbx-a", "s-1", "same-url", stamp), "agent", 60)
        permissions = Permissions(events)
        try:
            desk = PermissionDesk(
                permissions, lambda: [environment("env1", "p1", "sbx-1")], FakeClock(later)
            )
            listing = desk.listing("p1", later)
            assert [(item.seq, item.kind) for item in listing.requests] == [
                (held, "hold"), (new, "network"),
            ]  # fmt: skip
            assert listing.truncated == 0
            assert not any(item.timed_out for item in listing.requests)
            # More than one listing carries: holds and the oldest are listed, and the rest
            # are counted.
            waiting = [new]
            for i in range(256):
                key = RequestKey.http("sbx-1", DIGEST, "POST", "w.org", 443, f"/w{i}", ARGS)
                waiting.append(escalate(sink, key, escalation=LONG))
            listing = desk.listing("p1", later)
            assert len(listing.requests) == MAX_LISTED
            assert [item.seq for item in listing.requests] == [held, *waiting[: MAX_LISTED - 1]]
            assert listing.truncated == 2
        finally:
            permissions.close()


def revised_call(
    sink: EventStore,
    policy: str,
    *,
    project: str = "p1",
    tool: str = "send",
    arguments: str = ARGS,
    caller: str = "agent-runtime",
) -> int:
    """``held_call``'s call, held under the policy revision ``policy``."""
    key = RequestKey.mcp(project, caller, policy, "papers", "tools/call", tool, arguments)
    return escalate(
        sink, key, escalation=LONG, project=project, caller=caller, session="s-1",
        run="main-1", server="papers", method="tools/call", tool=tool, effect="communicate",
        max_grant="session", caller_kind="agent", summary={"recipient": "a@example.org"},
    )  # fmt: skip


async def test_a_held_calls_request_is_superseded_only_by_its_later_request_under_a_new_revision(
    api: tuple[TestClient[Any, Any], EventStore, Permissions],
) -> None:
    """CS-37: a held call's retry under another policy revision is a new request; the run
    service has the worker withdraw the one the call waited on, and only that: both
    unanswered MCP requests of its project, of the same call, the new one later."""
    client, sink, permissions = api
    revised = "sha256:" + "e" * 64
    old = held_call(sink)
    new = revised_call(sink, revised)
    elsewhere = revised_call(sink, revised, tool="other")  # another call
    same = revised_call(sink, DIGEST)  # the same revision: a retry of the same request
    theirs = held_call(sink, project="p2")
    caller = revised_call(sink, revised, caller="orchestrator")

    async def supersede(seq: int, by: int, project: str = "p1") -> tuple[int, Any]:
        response = await client.post(
            f"/v1/permission-requests/{seq}/supersede",
            json={"project_id": project, "by": by},
            headers=headers("harness"),
        )
        return response.status, await response.json()

    for seq, by in (
        (old, elsewhere),  # another call's request
        (old, same),  # under the same revision
        (old, caller),  # another caller's
        (new, old),  # the later one, superseded by the earlier
    ):
        status, body = await supersede(seq, by)
        assert status == 409, (seq, by, body)
    assert (await supersede(old, theirs))[0] == 404  # another project's request
    assert (await supersede(old, 9999))[0] == 404  # no such request
    assert (await supersede(theirs, theirs, "p2"))[0] == 403  # not this client's project
    status, body = await supersede(old, new)
    assert (status, body) == (200, {"seq": old, "by": new})
    assert permissions.withdrawn(old)
    assert not permissions.withdrawn(new)
    listed = await client.get("/v1/permission-requests?project=p1", headers=headers("workspace"))
    seqs = [item["seq"] for item in (await listed.json())["requests"]]
    assert old not in seqs
    assert new in seqs
    # A withdrawn or answered request is superseded no more.
    assert (await supersede(old, new))[0] == 409
    answered = revised_call(sink, "sha256:" + "f" * 64)
    response = await client.post(
        f"/v1/permission-requests/{new}/answer",
        json={"approve": True, "scope": "call"},
        headers=headers("workspace"),
    )
    assert response.status == 201, await response.text()
    assert (await supersede(new, answered))[0] == 409


async def test_an_answer_and_a_supersession_of_one_request_never_both_land(
    api: tuple[TestClient[Any, Any], EventStore, Permissions], monkeypatch: pytest.MonkeyPatch
) -> None:
    """CS-37: a supersession's check that both requests are unanswered, and its withdrawal,
    are one step under the lock answers take. An answer that comes during it waits for it,
    and is refused, naming the request the call now waits on; one that came first stands,
    and the supersession is refused."""
    client, sink, permissions = api
    revised = "sha256:" + "e" * 64
    old, new = held_call(sink), revised_call(sink, revised)
    inside, release = threading.Event(), threading.Event()
    payload = withdrawal_payload

    def held_back(*args: Any, **options: Any) -> dict[str, object]:
        # Between the supersession's check and its withdrawal's append.
        inside.set()
        assert release.wait(10)
        return payload(*args, **options)

    monkeypatch.setattr(permissions_module, "withdrawal_payload", held_back)
    superseding = asyncio.ensure_future(
        client.post(
            f"/v1/permission-requests/{old}/supersede",
            json={"project_id": "p1", "by": new},
            headers=headers("harness"),
        )
    )
    assert await asyncio.to_thread(inside.wait, 10)
    answering = asyncio.ensure_future(
        client.post(
            f"/v1/permission-requests/{old}/answer",
            json={"approve": True, "scope": "call"},
            headers=headers("workspace"),
        )
    )
    await asyncio.sleep(0.3)
    assert not answering.done()  # it waits for the supersession's step
    release.set()
    assert (await superseding).status == 200
    refused = await answering
    assert refused.status == 409
    assert f"superseded by request {new}" in await refused.text()
    with StoreReader(sink.path) as reader:
        approvals = [r for r in reader.records(kinds=KINDS) if r.kind == "approval"]
    assert approvals == []
    # The other order: the answer stands, and the supersession is refused.
    monkeypatch.setattr(permissions_module, "withdrawal_payload", payload)
    later = revised_call(sink, "sha256:" + "f" * 64)
    answered = await client.post(
        f"/v1/permission-requests/{new}/answer",
        json={"approve": True, "scope": "call"},
        headers=headers("workspace"),
    )
    assert answered.status == 201, await answered.text()
    response = await client.post(
        f"/v1/permission-requests/{new}/supersede",
        json={"project_id": "p1", "by": later},
        headers=headers("harness"),
    )
    assert response.status == 409
    assert not permissions.withdrawn(new)


@pytest.mark.parametrize("answered_first", [False, True], ids=["refused-first", "answered-first"])
def test_a_request_ends_one_way_whichever_of_an_answer_and_a_refusal_comes_first(
    tmp_path: Path, answered_first: bool
) -> None:
    """D99, on the store: the user's answer and the parent's refusal of one held call are
    each refused once the other landed, and a second answer is refused too; the request
    keeps the one end that came first."""
    events = tmp_path / "events.db"
    with EventStore(events, timeout=5, clock=lambda: NOW) as sink:
        seq = held_call(sink)
        other = held_call(sink, tool="other")
        permissions = Permissions(events)
        try:
            if answered_first:
                permissions.answer_request(seq, approve=True, scope="call", hours=None, now=NOW)
                with pytest.raises(ValueError, match="approved already"):
                    permissions.refuse(seq, NOW)
            else:
                permissions.refuse(seq, NOW)
                with pytest.raises(ValueError, match="denied already"):
                    permissions.answer_request(seq, approve=True, scope="call", hours=None, now=NOW)
            permissions.answer_request(other, approve=False, scope="call", hours=None, now=NOW)
            with pytest.raises(ValueError, match="denied already"):
                permissions.answer_request(other, approve=True, scope="call", hours=None, now=NOW)
        finally:
            permissions.close()
    with StoreReader(events) as reader:
        answers = [
            (record.kind, record.data()["request_seq"])
            for record in reader.records(kinds=KINDS)
            if record.kind != "escalation"
        ]
    assert answers == [("approval" if answered_first else "denial", seq), ("denial", other)]


@pytest.mark.parametrize("ending", ["answer", "refusal", "supersession"])
def test_an_answer_the_command_line_stores_while_the_worker_decides_refuses_the_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    """A request ends one way only whoever writes its ending: the worker's check that a
    request has not ended and its record are one store transaction, not only one lock of
    its own, which the middleware's command line, another process, does not take. An
    operator's answer stored after the worker read the store refuses the worker's answer,
    refusal or supersession, and the request keeps the operator's."""
    events = tmp_path / "events.db"
    with EventStore(events, timeout=5, clock=lambda: NOW) as sink:
        seq = held_call(sink)
        later = revised_call(sink, "sha256:" + "e" * 64)
        permissions = Permissions(events)
        replaced = "withdrawal_payload" if ending == "supersession" else "prepare_answer"
        original = getattr(permissions_module, replaced)
        operator: list[int] = []

        def operator_answers_first(*args: Any, **options: Any) -> Any:
            if not operator:  # after the worker read the store, before it appends
                approvals = Approvals()
                with StoreReader(events) as reader:
                    approvals.load(list(reader.records(kinds=KINDS)))
                kind, payload = prepare_answer(
                    approvals, seq, approve=True, scope=None, hours=None, now=NOW
                )
                operator.append(sink.append(kind, "operator", payload).seq)
            return original(*args, **options)

        endings: dict[str, Callable[[], object]] = {
            "answer": lambda: permissions.answer_request(
                seq, approve=False, scope="call", hours=None, now=NOW
            ),
            "refusal": lambda: permissions.refuse(seq, NOW),
            "supersession": lambda: permissions.supersede(seq, later, NOW),
        }
        monkeypatch.setattr(permissions_module, replaced, operator_answers_first)
        try:
            with pytest.raises(ValueError, match=r"approved already|answered or withdrawn"):
                endings[ending]()
        finally:
            permissions.close()
    with StoreReader(events) as reader:
        ends = [
            (record.seq, record.source)
            for record in reader.records(kinds=KINDS)
            if record.kind != "escalation"
        ]
    assert ends == [(operator[0], "operator")]


async def test_the_harness_refuses_a_held_call_for_its_projects_until_it_is_answered(
    api: tuple[TestClient[Any, Any], EventStore, Permissions],
) -> None:
    """D99: the run service has the worker deny a child's held call its parent withdrew,
    for its own projects, while nobody has answered it."""
    client, sink, _ = api
    seq, later, theirs = (
        held_call(sink),
        held_call(sink, tool="later"),
        held_call(sink, project="p2"),
    )

    async def refuse(number: int, project: str = "p1") -> int:
        response = await client.post(
            f"/v1/permission-requests/{number}/refuse",
            json={"project_id": project},
            headers=headers("harness"),
        )
        return response.status

    assert await refuse(seq) == 200
    assert await refuse(seq) == 409  # it ended: denied already
    answered = await client.post(
        f"/v1/permission-requests/{seq}/answer",
        json={"approve": True, "scope": "call"},
        headers=headers("workspace"),
    )
    assert answered.status == 409
    assert "denied already" in await answered.text()
    assert await refuse(theirs) == 404  # another project's
    assert await refuse(theirs, "p2") == 403  # not this client's project
    approved = await client.post(
        f"/v1/permission-requests/{later}/answer",
        json={"approve": True, "scope": "call"},
        headers=headers("workspace"),
    )
    assert approved.status == 201
    assert await refuse(later) == 409  # the user answered first
