# SPDX-License-Identifier: MIT
"""The chat routes through HTTP: messages to a session and a run's events (RS-4, RS-15)."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sandbox_science.contracts import EnvironmentState, ExecutionContext
from sandbox_science.orchestrator.context.history import Archive, Entry
from sandbox_science.orchestrator.context.history.usage import AnsweredUsage
from sandbox_science.orchestrator.continuity.records import WorkRecords
from sandbox_science.orchestrator.documents import USER, DocumentStore, store_path
from sandbox_science.orchestrator.documents.annotations import Annotations
from sandbox_science.orchestrator.projects import ModelUsage, ProjectStore
from sandbox_science.orchestrator.questions import Questions
from sandbox_science.orchestrator.runstate import RunState
from sandbox_science.testing import FakeClock
from sandbox_science.workspace.context import TIMEOUTS

from .route_support import (
    ClientFactory,
    FakeWorker,
    ServerFactory,
    assert_security_headers,
    environment_of,
    error_of,
    fake_worker,
    origin,
    refusing_port,
    workspace,
)

SESSION = "/api/v0/projects/p1/sessions/a"
ROOT = "20261215T000000000000Z-root"


def runs(state_dir: Path) -> RunState:
    return RunState(ProjectStore(state_dir).control)


async def test_a_message_is_queued_once(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    client = await workspace(aiohttp_client, state_dir, static_dir)
    body = {"message_id": "m-1", "text": "What is $p$?"}
    first = await client.post(SESSION + "/messages", json=body, headers=origin(client))
    assert first.status == 200
    assert first.headers["Cache-Control"] == "no-store"
    assert_security_headers(first.headers)
    answer = await first.json()
    assert answer["message"]["state"] == "queued"
    assert answer["message"]["author"] == "user"
    assert answer["run"] is None
    again = await client.post(SESSION + "/messages", json=body, headers=origin(client))
    assert (await again.json())["message"] == answer["message"]
    other = {"message_id": "m-1", "text": "Something else"}
    await error_of(
        await client.post(SESSION + "/messages", json=other, headers=origin(client)),
        409,
        "conflict",
    )
    listed = await (await client.get(SESSION + "/messages")).json()
    assert [m["message_id"] for m in listed["messages"]] == ["m-1"]
    after = await client.get(SESSION + "/messages", params={"after": answer["message"]["number"]})
    assert (await after.json())["messages"] == []


async def test_a_message_names_the_run_that_holds_the_session(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    runs(state_dir).acquire("p1", "a", "run-x", "holder")
    client = await workspace(aiohttp_client, state_dir, static_dir)
    response = await client.post(
        SESSION + "/messages", json={"message_id": "m-1", "text": "Hi"}, headers=origin(client)
    )
    assert (await response.json())["run"]["run"] == "run-x"


async def test_bad_messages_are_refused(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    client = await workspace(aiohttp_client, state_dir, static_dir)
    bodies: list[Any] = [
        {"message_id": "m-1"},
        {"message_id": "m-1", "text": "x", "run": "r"},
        {"message_id": "../m", "text": "x"},
        {"message_id": "m-1", "text": 7},
        {"message_id": "m-1", "text": "   "},
        ["m-1", "x"],
    ]
    for body in bodies:
        response = await client.post(SESSION + "/messages", json=body, headers=origin(client))
        await error_of(response, 400, "invalid_request")
    unknown = "/api/v0/projects/p1/sessions/nope/messages"
    response = await client.post(
        unknown, json={"message_id": "m-1", "text": "x"}, headers=origin(client)
    )
    await error_of(response, 404, "not_found")
    await error_of(await client.get(SESSION + "/messages?after=-1"), 400, "invalid_request")


async def test_a_message_needs_the_login_and_the_page_origin(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    body = {"message_id": "m-1", "text": "Hi"}
    client = await workspace(aiohttp_client, state_dir, static_dir)
    assert (await client.post(SESSION + "/messages", json=body)).status == 403
    anonymous = await workspace(aiohttp_client, state_dir, static_dir, login=False)
    response = await anonymous.post(SESSION + "/messages", json=body, headers=origin(anonymous))
    assert response.status == 401
    assert runs(state_dir).messages("p1", "a") == []


async def test_a_runs_events_are_read_by_cursor_with_its_state(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    state = runs(state_dir)
    state.acquire("p1", "a", "run-x", "holder")
    for turn in (1, 2, 3):
        state.append("p1", "a", "run-x", "model", {"turn": turn})
    client = await workspace(aiohttp_client, state_dir, static_dir)
    events = SESSION + "/runs/run-x/events"
    page = await (await client.get(events, params={"after": "1", "limit": "1"})).json()
    assert page["state"] == "active"
    assert [(e["seq"], e["kind"], e["data"]) for e in page["events"]] == [(2, "model", {"turn": 2})]
    state.release("p1", "a", "holder")
    assert (await (await client.get(events)).json())["state"] == "interrupted"
    state.append("p1", "a", "run-x", "stopped", {"stopped": "answered"})
    assert (await (await client.get(events)).json())["state"] == "ended"
    refused = await client.get(events, params={"limit": "500"})
    message = (await error_of(refused, 400, "invalid_request"))["message"]
    # The refusal says the largest limit the route accepts, and how to read on.
    assert "from 0 to 200, got '500'; 200 is the most events one read returns" in message
    assert "after" in message


async def test_the_events_of_an_unknown_run_are_not_found(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    client = await workspace(aiohttp_client, state_dir, static_dir)
    await error_of(await client.get(SESSION + "/runs/no-such-run/events"), 404, "not_found")


async def test_resume_and_cancel_are_written_for_the_service(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    state = runs(state_dir)
    state.post("p1", "a", "m-1", "Held.", author="user")
    state.hold("p1", "a", ["m-1"])
    client = await workspace(aiohttp_client, state_dir, static_dir)
    listed = await (await client.get(SESSION + "/messages")).json()
    assert listed["service"] is False
    state.beat("a-service")
    assert (await (await client.get(SESSION + "/messages")).json())["service"] is True
    resumed = await client.post(SESSION + "/resume", json={}, headers=origin(client))
    assert await resumed.json() == {"requested": True, "resumed": 1, "resume_request": None}
    assert [m.state for m in state.messages("p1", "a")] == ["queued"]
    cancel = SESSION + "/runs/run-x/cancel"
    answered = await client.post(cancel, json={}, headers=origin(client))
    assert await answered.json() == {"requested": True, "resumed": 0, "resume_request": None}
    assert state.cancelled("p1", "a", "run-x")
    await error_of(
        await client.post(cancel, json={"now": True}, headers=origin(client)),
        400,
        "invalid_request",
    )
    assert (await client.post(cancel, json={})).status == 403  # not from the page


async def test_stop_ends_the_sessions_research_and_any_pending_retry(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """Stop always stops retries (D100, the owner's decision of 2026-12-15): the run that
    holds the session, a queued Resume and the tree it would continue."""
    store = ProjectStore(state_dir)
    try:
        works = WorkRecords(store.control)
        works.admit("p1", "a", ROOT)
        works.interrupt("p1", "a", ROOT)
        request = works.request("p1", "a")
        state = RunState(store.control)
        state.acquire("p1", "a", "run-x", "a-service")
    finally:
        store.close()
    client = await workspace(aiohttp_client, state_dir, static_dir)
    assert (await client.post(SESSION + "/stop", json={})).status == 403  # not from the page
    await error_of(
        await client.post(SESSION + "/stop", json={"now": True}, headers=origin(client)),
        400,
        "invalid_request",
    )
    answered = await client.post(SESSION + "/stop", json={}, headers=origin(client))
    assert await answered.json() == {"cancelled": "run-x", "resumes": 1, "stopped": 1, "held": 0}
    store = ProjectStore(state_dir)
    try:
        works = WorkRecords(store.control)
        assert works.get("p1", "a", ROOT).state == "stopped"
        assert works.queued() == []
        assert RunState(store.control).cancelled("p1", "a", "run-x")
        with store.control.read() as tx:
            assert tx.sql.execute(
                "SELECT status FROM research_resumes WHERE request=?", (request,)
            ).fetchone() == ("blocked",)
    finally:
        store.close()
    await error_of(
        await client.post(
            "/api/v0/projects/p1/sessions/none/stop", json={}, headers=origin(client)
        ),
        404,
        "not_found",
    )


async def test_after_stop_held_messages_go_only_where_the_user_sends_them(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """RS-11 and the owner's decision of 2026-12-15, through the page's routes: after Stop,
    a new message leaves the stopped run's messages held. The user sends one again, as
    fresh input, or discards it, one message at a time; the session's Resume, with no
    unfinished research to continue, queues the rest."""
    store = ProjectStore(state_dir)
    try:
        WorkRecords(store.control).admit("p1", "a", ROOT)
        state = RunState(store.control)
        for message_id in ("m-1", "m-2", "m-3"):
            state.post("p1", "a", message_id, f"Text of {message_id}.", author="user")
        state.acquire("p1", "a", ROOT, "a-service")
        state.offer("p1", "a", ["m-1", "m-2", "m-3"], ROOT)
    finally:
        store.close()
    client = await workspace(aiohttp_client, state_dir, static_dir)
    stopped = await client.post(SESSION + "/stop", json={}, headers=origin(client))
    assert (await stopped.json())["held"] == 3
    runs(state_dir).release("p1", "a", "a-service")  # the stopped run ends
    fresh = {"message_id": "m-4", "text": "A fresh question."}
    assert (await client.post(SESSION + "/messages", json=fresh, headers=origin(client))).ok
    listed = (await (await client.get(SESSION + "/messages")).json())["messages"]
    assert [(m["message_id"], m["state"], m["reason"], m["release"]) for m in listed] == [
        ("m-1", "held", "user_stop", "send_again"),
        ("m-2", "held", "user_stop", "send_again"),
        ("m-3", "held", "user_stop", "send_again"),
        ("m-4", "queued", None, None),
    ]
    resend = SESSION + "/messages/m-1/resend"
    assert (await client.post(resend, json={})).status == 403  # not from the page
    await error_of(
        await client.post(resend, json={"now": True}, headers=origin(client)),
        400,
        "invalid_request",
    )
    for _ in range(2):  # asked again, the answer is the same
        resent = await (await client.post(resend, json={}, headers=origin(client))).json()
        message = resent["message"]
        assert (message["state"], message["reason"], message["offered"]) == (
            "queued",
            "sent_again",
            None,
        )
    discard = SESSION + "/messages/m-2/discard"
    dropped = await (await client.post(discard, json={}, headers=origin(client))).json()
    assert (dropped["message"]["state"], dropped["message"]["reason"]) == ("refused", "discarded")
    await error_of(
        await client.post(SESSION + "/messages/m-4/resend", json={}, headers=origin(client)),
        409,
        "conflict",
    )
    await error_of(
        await client.post(SESSION + "/messages/m-9/discard", json={}, headers=origin(client)),
        404,
        "not_found",
    )
    resumed = await client.post(SESSION + "/resume", json={}, headers=origin(client))
    assert await resumed.json() == {"requested": True, "resumed": 1, "resume_request": None}
    assert [m.state for m in runs(state_dir).messages("p1", "a")] == [
        "queued",
        "refused",
        "queued",
        "queued",
    ]


async def test_a_held_message_its_researchs_resume_sends_is_not_sent_again(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """What unfinished research was offered, the session's Resume sends, by continuing that
    research: Send again and Discard refuse it, so that it is not answered twice."""
    store = ProjectStore(state_dir)
    try:
        works = WorkRecords(store.control)
        works.admit("p1", "a", ROOT)
        state = RunState(store.control)
        state.post("p1", "a", "m-1", "The original question.", author="user")
        state.acquire("p1", "a", ROOT, "a-service")
        state.offer("p1", "a", ["m-1"], ROOT)
        state.release("p1", "a", "a-service")
        works.interrupt_run("p1", "a", ROOT)  # its process died: the work waits for Resume
        state.hold("p1", "a", ["m-1"])
    finally:
        store.close()
    client = await workspace(aiohttp_client, state_dir, static_dir)
    (listed,) = (await (await client.get(SESSION + "/messages")).json())["messages"]
    assert (listed["state"], listed["release"]) == ("held", "tree_resume")
    for action in ("resend", "discard"):
        refused = await error_of(
            await client.post(SESSION + f"/messages/m-1/{action}", json={}, headers=origin(client)),
            409,
            "conflict",
        )
        assert refused["details"] == {"reason": "tree_resume"}
    resumed = await client.post(SESSION + "/resume", json={}, headers=origin(client))
    assert (await resumed.json())["resume_request"] is not None


async def test_held_work_requests_are_listed_and_settled_as_held_messages_are(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """RS-6b, RS-12 and the owner's decision of 2026-12-15, through the page's routes: the
    work requests a stopped run was offered are listed with the session's messages, held
    for the user, who sends each again or discards it."""
    documents = DocumentStore(store_path(state_dir))
    store = ProjectStore(state_dir)
    try:
        documents.create("p1", name="notes", title="Notes", text="A result.\n", author=USER)
        annotations = Annotations(documents)
        requests = [
            str(
                annotations.change(
                    "p1",
                    "notes",
                    {
                        "action": "create",
                        "anchor": {"revision": 1, "block": "b1"},
                        "body": f"Explain {number}.",
                        "addressed_to": "a",
                        "operation_id": f"op-{number}",
                    },
                    USER,
                )["request_id"]
            )
            for number in (1, 2)
        ]
        WorkRecords(store.control).admit("p1", "a", ROOT)
        RunState(store.control).acquire("p1", "a", ROOT, "a-service")
        assert len(annotations.pending("p1", "a", ROOT.partition("-")[2], seen=set())) == 2
        annotations.release("p1", "a", ROOT.partition("-")[2])
    finally:
        documents.close()
        store.close()
    client = await workspace(aiohttp_client, state_dir, static_dir)
    assert (await client.post(SESSION + "/stop", json={}, headers=origin(client))).ok
    runs(state_dir).release("p1", "a", "a-service")  # the stopped run ends
    listing = await (await client.get(SESSION + "/messages")).json()
    assert [
        (r["request_id"], r["text"], r["reason"], r["release"]) for r in listing["requests"]
    ] == [
        (requests[0], "Explain 1.", "user_stop", "send_again"),
        (requests[1], "Explain 2.", "user_stop", "send_again"),
    ]
    resend = SESSION + f"/requests/{requests[0]}/resend"
    assert (await client.post(resend, json={})).status == 403  # not from the page
    await error_of(
        await client.post(resend, json={"now": True}, headers=origin(client)),
        400,
        "invalid_request",
    )
    for _ in range(2):  # asked again, the answer is the same
        resent = await client.post(resend, json={}, headers=origin(client))
        assert await resent.json() == {"request_id": requests[0], "action": "resend"}
    discard = SESSION + f"/requests/{requests[1]}/discard"
    dropped = await client.post(discard, json={}, headers=origin(client))
    assert await dropped.json() == {"request_id": requests[1], "action": "discard"}
    assert (await (await client.get(SESSION + "/messages")).json())["requests"] == []
    await error_of(
        await client.post(SESSION + "/requests/req-none/resend", json={}, headers=origin(client)),
        404,
        "not_found",
    )


async def test_the_listing_reads_held_input_a_response_consumed_as_answered(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """L4 of the fourth round's review: reading the chat writes nothing. A held message a
    model response consumed is listed with no release, which the chat shows as answered,
    even while another process holds the store's write lock; the run service's looks
    deliver it (``RunService.consumed_tick``)."""
    store = ProjectStore(state_dir)
    try:
        WorkRecords(store.control).admit("p1", "a", ROOT)
        state = RunState(store.control)
        state.post("p1", "a", "m-1", "The original question.", author="user")
        state.acquire("p1", "a", ROOT, "a-service")
        state.offer("p1", "a", ["m-1"], ROOT)
        Archive(store.control).append(
            "p1",
            "a",
            ROOT,
            Entry("assistant", "assistant", "Answered."),
            model_usage=AnsweredUsage(
                ordinal=1, observed_at=datetime.now(UTC), usage=ModelUsage(cost=0)
            ),
            consumed={"messages": {"m-1"}},
        )
        state.release("p1", "a", "a-service")
        state.hold("p1", "a", ["m-1"])
    finally:
        store.close()
    client = await workspace(aiohttp_client, state_dir, static_dir)
    writer = sqlite3.connect(store_path(state_dir), isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")  # another process writes, and holds the lock
        response = await client.get(SESSION + "/messages")
        assert response.status == 200
        (listed,) = (await response.json())["messages"]
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    assert (listed["state"], listed["release"]) == ("held", None)
    assert [m.state for m in runs(state_dir).messages("p1", "a")] == ["held"]  # unwritten


async def test_stopping_one_research_through_its_route(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """M1 of the fourth round's review, through the page's route: Stop this research stops
    that research alone, holding the queued input its runs were offered; refused while a
    run of it holds the session, and for research the session does not have."""
    older, newer = ROOT, "20261215T000001000000Z-newer"
    store = ProjectStore(state_dir)
    try:
        works, state = WorkRecords(store.control), RunState(store.control)
        for root in (older, newer):
            works.admit("p1", "a", root)
            state.acquire("p1", "a", root, f"holder-{root}")
            state.release("p1", "a", f"holder-{root}")
            works.interrupt_run("p1", "a", root)
        state.post("p1", "a", "m-1", "The original question.", author="user")
        state.acquire("p1", "a", older, "holder-again")
        state.offer("p1", "a", ["m-1"], older)
        state.release("p1", "a", "holder-again")
    finally:
        store.close()
    client = await workspace(aiohttp_client, state_dir, static_dir)
    stop = SESSION + f"/research/{older}/stop"
    assert (await client.post(stop, json={})).status == 403  # not from the page
    await error_of(
        await client.post(stop, json={"all": True}, headers=origin(client)), 400, "invalid_request"
    )
    await error_of(
        await client.post(
            SESSION + "/research/20261215T000009000000Z-none/stop", json={}, headers=origin(client)
        ),
        404,
        "not_found",
    )
    stopped = await (await client.post(stop, json={}, headers=origin(client))).json()
    assert stopped == {"cancelled": None, "resumes": 0, "stopped": 1, "held": 1}
    found = ProjectStore(state_dir)
    try:
        works = WorkRecords(found.control)
        assert (works.get("p1", "a", older).state, works.get("p1", "a", newer).state) == (
            "stopped",
            "paused",
        )
    finally:
        found.close()
    (held,) = runs(state_dir).messages("p1", "a")
    assert (held.state, held.reason) == ("held", "user_stop")
    live = runs(state_dir)
    live.acquire("p1", "a", newer, "holder-live")  # a run of the newer research
    refused = await error_of(
        await client.post(SESSION + f"/research/{newer}/stop", json={}, headers=origin(client)),
        409,
        "conflict",
    )
    assert refused["details"] == {"reason": "running"}


async def test_a_waiting_message_says_what_the_worker_is_making(
    aiohttp_client: ClientFactory, aiohttp_server: ServerFactory, state_dir: Path, static_dir: Path
) -> None:
    # The first run of a project waits for its sandbox: no lease, no events, only a queued
    # message, until the worker has made it. The listing says what the worker records.
    state = runs(state_dir)
    state.beat("a-service")
    state.post("p1", "a", "m-1", "What is $p$?", author="user")
    worker = FakeWorker()
    worker.environment = EnvironmentState.CREATING
    client = await workspace(
        aiohttp_client, state_dir, static_dir, worker_url=await fake_worker(aiohttp_server, worker)
    )
    listed = await (await client.get(SESSION + "/messages")).json()
    assert listed["environment"] == "creating"
    assert [m["state"] for m in listed["messages"]] == ["queued"]
    # Only the worker's record is read, for the session's own environment: nothing starts.
    environment = environment_of(state_dir, "p1", "a")
    assert worker.calls == [("GET", f"/v1/environments/{environment}", {})]
    worker.environment = EnvironmentState.READY
    listed = await (await client.get(SESSION + "/messages")).json()
    assert listed["environment"] == "ready"


async def test_the_environment_is_asked_only_while_a_message_waits_for_a_run(
    aiohttp_client: ClientFactory, aiohttp_server: ServerFactory, state_dir: Path, static_dir: Path
) -> None:
    state = runs(state_dir)
    worker = FakeWorker()
    worker.environment = EnvironmentState.CREATING
    client = await workspace(
        aiohttp_client, state_dir, static_dir, worker_url=await fake_worker(aiohttp_server, worker)
    )

    async def asked() -> tuple[object, int]:
        before = len(worker.calls)
        listed = await (await client.get(SESSION + "/messages")).json()
        return listed["environment"], len(worker.calls) - before

    assert await asked() == (None, 0)  # nothing waits
    state.post("p1", "a", "m-1", "Hi", author="user")
    assert await asked() == (None, 0)  # no run service will start it
    state.beat("a-service")
    assert await asked() == ("creating", 1)
    state.acquire("p1", "a", "run-x", "holder")
    assert await asked() == (None, 0)  # a run holds the session: it has its events
    state.release("p1", "a", "holder")
    assert await asked() == ("creating", 1)
    state.deliver("p1", "a", ["m-1"], "run-x")
    state.post("p1", "a", "m-2", "Again", author="user")
    state.hold("p1", "a", ["m-2"])
    assert await asked() == (None, 0)  # delivered and held messages wait for no run


async def test_a_worker_that_does_not_say_leaves_the_state_unknown(
    aiohttp_client: ClientFactory, aiohttp_server: ServerFactory, state_dir: Path, static_dir: Path
) -> None:
    # The chat reads this at every poll, so the worker's trouble never becomes the chat's.
    state = runs(state_dir)
    state.beat("a-service")
    state.post("p1", "a", "m-1", "Hi", author="user")

    async def listed(client: Any) -> dict[str, Any]:
        response = await client.get(SESSION + "/messages")
        assert response.status == 200
        return await response.json()

    absent = FakeWorker()  # knows no such environment: not made yet
    client = await workspace(
        aiohttp_client, state_dir, static_dir, worker_url=await fake_worker(aiohttp_server, absent)
    )
    assert (await listed(client))["environment"] is None
    assert len(absent.calls) == 1

    refusing = FakeWorker()
    refusing.refusal = (503, "unavailable")
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        worker_url=await fake_worker(aiohttp_server, refusing),
    )
    assert (await listed(client))["environment"] is None

    with refusing_port() as url:
        client = await workspace(aiohttp_client, state_dir, static_dir, worker_url=url)
        assert (await listed(client))["environment"] is None

    slow = FakeWorker()
    slow.environment = EnvironmentState.CREATING
    slow.environment_delay = 5.0
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        worker_url=await fake_worker(aiohttp_server, slow),
        timeouts=replace(TIMEOUTS, environment=0.05),
    )
    answer = await listed(client)
    assert answer["environment"] is None
    assert [m["message_id"] for m in answer["messages"]] == ["m-1"]

    client = await workspace(aiohttp_client, state_dir, static_dir)  # no worker configured
    assert (await listed(client))["environment"] is None


# Questions to the user (PD-23 to PD-26).

CURVES = [{"label": "Ed25519", "detail": "The common choice"}, {"label": "Ed448"}]


def ask(state_dir: Path, run: str = "run-x", operation: str = "op-1") -> str:
    store = ProjectStore(state_dir)
    try:
        context = ExecutionContext(
            project_id="p1", session_id="a", environment_id=environment_of(state_dir, "p1", "a")
        )
        asked = Questions(store.control).ask(
            context, run, "call-1", operation, "Which curve?", CURVES
        )
        return asked.question_id
    finally:
        store.close()


async def test_the_sessions_questions_are_listed_and_answered(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    runs(state_dir).acquire("p1", "a", "run-x", "holder")
    first, second = ask(state_dir), ask(state_dir, operation="op-2")
    client = await workspace(aiohttp_client, state_dir, static_dir)
    listing = await client.get(SESSION + "/questions")
    assert listing.headers["Cache-Control"] == "no-store"
    listed = await listing.json()
    assert listed["run"]["run"] == "run-x"
    assert [q["question_id"] for q in listed["questions"]] == [first, second]
    shown = listed["questions"][0]
    assert (shown["text"], shown["state"], shown["run"]) == ("Which curve?", "open", "run-x")
    assert shown["options"] == [
        {"label": "Ed25519", "detail": "The common choice", "recommended": False},
        {"label": "Ed448", "detail": None, "recommended": False},
    ]
    url = SESSION + f"/questions/{first}/answer"
    body = {"kind": "picked", "picked": ["Ed448"]}
    answered = await client.post(url, json=body, headers=origin(client))
    assert answered.status == 200
    question = (await answered.json())["question"]
    assert (question["state"], question["answer"]) == (
        "answered",
        {"kind": "picked", "picked": ["Ed448"], "text": None},
    )
    again = await client.post(url, json=body, headers=origin(client))
    assert (await again.json())["question"] == question  # a retry
    await error_of(
        await client.post(url, json={"kind": "decide"}, headers=origin(client)), 409, "conflict"
    )
    open_only = await (await client.get(SESSION + "/questions?state=open")).json()
    assert [q["question_id"] for q in open_only["questions"]] == [second]
    # A message the page sent showing no question is refused, and nothing is written.
    unaware = {"message_id": "m-0", "text": "Hello."}
    refused = await error_of(
        await client.post(SESSION + "/messages", json=unaware, headers=origin(client)),
        409,
        "conflict",
    )
    assert refused["details"] == {"reason": "question_changed", "question": second}
    # A message answers the open one left, in the user's own words.
    message = {"message_id": "m-1", "text": "Ed25519 here.", "question_id": second}
    response = await client.post(SESSION + "/messages", json=message, headers=origin(client))
    written = await response.json()
    assert written["message"] is None
    assert written["question"]["question_id"] == second
    assert written["question"]["answer"] == {"kind": "free", "picked": [], "text": "Ed25519 here."}
    assert written["question"]["message"] == "m-1"
    assert (await (await client.get(SESSION + "/messages")).json())["messages"] == []


async def test_bad_answers_are_refused(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    question = ask(state_dir)
    client = await workspace(aiohttp_client, state_dir, static_dir)
    url = SESSION + f"/questions/{question}/answer"
    bodies: list[Any] = [
        {"kind": "maybe"},
        {"kind": "picked", "picked": ["P-256"]},
        {"kind": "picked", "picked": "Ed448"},
        {"kind": "free", "text": 7},
        {"kind": "free", "text": "  "},
        {"kind": "decide", "why": "no"},
        ["decide"],
    ]
    for body in bodies:
        response = await client.post(url, json=body, headers=origin(client))
        await error_of(response, 400, "invalid_request")
    missing = SESSION + "/questions/qst-" + "0" * 24 + "/answer"
    response = await client.post(missing, json={"kind": "decide"}, headers=origin(client))
    await error_of(response, 404, "not_found")
    # No run holds the session: the answer would be lost, and the words can go as a message.
    ended = await error_of(
        await client.post(url, json={"kind": "decide"}, headers=origin(client)), 409, "conflict"
    )
    assert ended["details"] == {"reason": "run_ended", "run": "run-x"}
    assert "send it as a chat message" in ended["message"]
    message = {"message_id": "m-1", "text": "Ed448."}
    response = await client.post(SESSION + "/messages", json=message, headers=origin(client))
    assert (await response.json())["message"]["state"] == "queued"
    other = "/api/v0/projects/p1/sessions/nope/questions"
    await error_of(await client.get(other), 404, "not_found")
    await error_of(await client.get(SESSION + "/questions?state=closed"), 400, "invalid_request")
    for message in (
        {"message_id": "m-2", "text": "x", "question_id": "../q"},
        {"message_id": "m-2", "text": "x", "question_id": 7},
        {"message_id": "m-2", "text": "x", "question_id": None, "run": "r"},
    ):
        response = await client.post(SESSION + "/messages", json=message, headers=origin(client))
        await error_of(response, 400, "invalid_request")
    assert (await client.post(url, json={"kind": "decide"})).status == 403  # not from the page
    store = ProjectStore(state_dir)
    try:
        assert Questions(store.control).get("p1", "a", question).state == "open"
    finally:
        store.close()


async def test_questions_need_the_login_and_stay_in_their_session(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    runs(state_dir).acquire("p1", "a", "run-x", "holder")
    question = ask(state_dir)
    store = ProjectStore(state_dir)
    try:
        store.open_session("p1", "b", dedicated=False)
    finally:
        store.close()
    anonymous = await workspace(aiohttp_client, state_dir, static_dir, login=False)
    assert (await anonymous.get(SESSION + "/questions")).status == 401
    url = SESSION + f"/questions/{question}/answer"
    response = await anonymous.post(url, json={"kind": "decide"}, headers=origin(anonymous))
    assert response.status == 401
    client = await workspace(aiohttp_client, state_dir, static_dir)
    other = "/api/v0/projects/p1/sessions/b"
    assert (await (await client.get(other + "/questions")).json())["questions"] == []
    response = await client.post(
        other + f"/questions/{question}/answer", json={"kind": "decide"}, headers=origin(client)
    )
    await error_of(response, 404, "not_found")
    # A message to the other session is an ordinary one: the question is not its.
    message = {"message_id": "m-1", "text": "Hi"}
    written = await client.post(other + "/messages", json=message, headers=origin(client))
    assert (await written.json())["message"]["state"] == "queued"
    store = ProjectStore(state_dir)
    try:
        assert Questions(store.control).get("p1", "a", question).state == "open"
    finally:
        store.close()


async def test_a_lease_that_expired_holds_no_session_in_the_listing(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """The page names the question a message answers from the listing's run: once the
    lease expires, there is none, as the server routes no message to that run."""
    past = FakeClock(datetime.now(UTC) - timedelta(minutes=5))
    RunState(ProjectStore(state_dir).control, clock=past).acquire("p1", "a", "run-x", "h")
    ask(state_dir)
    client = await workspace(aiohttp_client, state_dir, static_dir)
    listed = await (await client.get(SESSION + "/questions?state=open")).json()
    assert listed["run"] is None
    assert len(listed["questions"]) == 1
