# SPDX-License-Identifier: MIT
"""The workspace's routes for the managed connectors and skills (docs/specs/managed-
connectors-and-skills.md, MC-42, MC-46 to MC-48; fixture F1's API part): every user reads
the records, their states and events; every write is an admin's, made with an actor built
from the session, at the revision it read, refused for a file's record until detached; no
answer holds a credential's value or envelope."""

from __future__ import annotations

import contextlib
import json
import logging
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient

from sandbox_science.contracts import sealing
from sandbox_science.orchestrator.control import ControlStore
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.documents import USER
from sandbox_science.orchestrator.managed import (
    Actor,
    Assignment,
    Behind,
    Credential,
    ManagedFile,
    ManagedRecords,
    Project,
    Server,
    Source,
    apply,
    fetches,
    pins,
)
from sandbox_science.orchestrator.managed.credentials import pending, record_key
from sandbox_science.orchestrator.projects import ProjectStore
from sandbox_science.orchestrator.skills import SkillStore, from_archive, snapshot
from sandbox_science.workspace.app import SESSION_COOKIE, SESSIONS, create_app
from sandbox_science.workspace.identity import Identity

from .authentik_support import ADMINS, USERS, Authentik, as_user
from .route_support import (
    ClientFactory,
    ServerFactory,
    error_of,
    fake_control,
    log_in,
    origin,
    workspace,
)

OPERATOR = Actor(way="cli", name="andy")
VALUE = "test-secret-managed-route-value-0123456789"
NOTES = {
    "url": "https://notes.example.test/mcp",
    "auth": "bearer",
    "headers": {"Authorization": "NOTES_TOKEN"},
    "scheme": "Bearer",
    "about": "Notes",
}
Json = dict[str, Any]


@pytest.fixture
def records(state_dir: Path) -> Iterator[ManagedRecords]:
    control = ControlStore(store_path(state_dir))
    yield ManagedRecords(control)
    control.close()


class Users:
    """The workspace with login through Authentik, and its two users' headers: a member's
    and, with an admin group, an admin's."""

    def __init__(self, client: TestClient[Any, Any], authentik: Authentik) -> None:
        self.client = client
        here = origin(client)
        self.member = {**as_user(authentik.token("bob")), **here}
        self.admin = {**as_user(authentik.token("carol", (USERS, ADMINS))), **here}

    async def post(self, path: str, body: object, headers: dict[str, str]) -> Any:
        return await self.client.post(f"/api/v0/managed{path}", json=body, headers=headers)

    async def read(self, path: str = "", headers: dict[str, str] | None = None) -> Json:
        response = await self.client.get(f"/api/v0/managed{path}", headers=headers or self.member)
        assert response.status == 200, await response.text()
        return await response.json()


async def users(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    *,
    admin_group: bool = True,
    **options: Any,
) -> Users:
    authentik = Authentik()
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        login=False,
        forward_auth=authentik.verifier(ADMINS if admin_group else None),
        **options,
    )
    return Users(client, authentik)


def server_of(found: Json, name: str) -> Json:
    (server,) = [item for item in found["servers"] if item["name"] == name]
    return server


async def test_an_admins_server_is_stored_with_its_event_and_a_members_refused(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """F1: the admin's server is stored, assigned to no project, with an event naming the
    user and the way ``app``; the member's is 403 and leaves nothing, not even an event."""
    them = await users(aiohttp_client, state_dir, static_dir)
    body = {"expected": 0, "server": NOTES}
    refused = await them.post("/servers/notes/add", body, them.member)
    await error_of(refused, 403, "policy_denied")
    assert records.records() == []
    assert records.events() == []
    made = await them.post("/servers/notes/add", body, them.admin)
    assert made.status == 200, await made.text()
    answer = await made.json()
    assert (answer["kind"], answer["name"], answer["meta"]["revision"]) == ("server", "notes", 1)
    assert answer["meta"]["state"] == "awaiting_credential"
    (event,) = records.events()
    assert (event.operation, event.actor.way, event.actor.name) == ("add", "app", "authentik:carol")
    assert event.actor.admin
    assert event.actor.sub == "sub-carol"
    shown = server_of(await them.read(), "notes")
    assert shown["assignments"] == []
    assert shown["credential"] is None
    assert (shown["provider"], shown["adopted"], shown["host"]) == (
        "ss-mcp-notes",
        False,
        "notes.example.test",
    )
    # The member reads it all, read-only (MC-42).
    assert (await them.read("/events"))["events"][0]["actor"] == "authentik:carol"


WRITES: list[tuple[str, Json]] = [
    ("/servers/notes/add", {"expected": 0, "server": NOTES}),
    ("/servers/papers/change", {"expected": 1, "server": {"about": "Papers"}}),
    ("/servers/papers/disable", {"expected": 1}),
    ("/servers/papers/restore", {"expected": 1}),
    ("/servers/papers/remove", {"expected": 1}),
    ("/servers/papers/credential/withdraw", {"expected": 1}),
    ("/projects/p1/add", {"expected": 0}),
    ("/projects/p1/remove", {"expected": 1}),
    ("/projects/p1/servers/papers/assign", {"expected": 0}),
    ("/projects/p1/servers/papers/unassign", {"expected": 1}),
    ("/projects/p1/sources/pack/pin", {}),
    ("/projects/p1/sources/pack/unpin", {}),
    ("/sources/pack/add", {"expected": 0, "source": {"git": "https://example.org/pack.git"}}),
    ("/sources/pack/change", {"expected": 1, "source": {"git": "https://example.org/b.git"}}),
    ("/sources/pack/remove", {"expected": 1}),
    ("/sources/pack/fetch", {}),
    ("/sources/pack/cancel", {}),
    ("/detach", {"kind": "server", "name": "papers", "expected": 1}),
    ("/events/1/undo", {}),
]


@pytest.mark.parametrize(("path", "body"), WRITES, ids=[path for path, _ in WRITES])
async def test_every_write_is_an_admins(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    records: ManagedRecords,
    path: str,
    body: Json,
) -> None:
    """MC-42: each write is refused 403 to a member before anything is read or written,
    whatever its body; the records and their events are as they were."""
    records.add(OPERATOR, "server", "papers", Server(auth="none"))
    before = (records.records(removed=True), records.events())
    them = await users(aiohttp_client, state_dir, static_dir)
    await error_of(await them.post(path, body, them.member), 403, "policy_denied")
    await error_of(await them.post(path, "not even JSON", them.member), 403, "policy_denied")
    assert (records.records(removed=True), records.events()) == before


async def test_a_write_from_another_origin_or_without_a_session_is_refused(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """A page on another site cannot act through an admin's browser: the guard takes a
    write only with the server's own ``Origin``, and only with a session."""
    them = await users(aiohttp_client, state_dir, static_dir)
    body = {"expected": 0, "server": NOTES}
    for headers in (
        {**them.admin, "Origin": "https://evil.example"},
        {key: value for key, value in them.admin.items() if key != "Origin"},
    ):
        refused = await them.post("/servers/notes/add", body, headers)
        assert refused.status == 403
        assert "another origin" in await refused.text()
    unauthenticated = await them.post("/servers/notes/add", body, origin(them.client))
    assert unauthenticated.status == 401
    assert records.records() == []


async def test_a_stale_revision_is_a_conflict_that_changes_nothing(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """MC-3: two editors who read one revision do not overwrite each other."""
    them = await users(aiohttp_client, state_dir, static_dir)
    assert (await them.post("/servers/notes/add", {"expected": 0, "server": NOTES}, them.admin)).ok
    first = {"expected": 1, "server": {**NOTES, "about": "First"}}
    assert (await them.post("/servers/notes/change", first, them.admin)).ok
    second = {"expected": 1, "server": {**NOTES, "about": "Second"}}
    conflict = await them.post("/servers/notes/change", second, them.admin)
    error = await error_of(conflict, 409, "conflict")
    assert "revision 2, not 1" in error["message"]
    # The revision it is at, by which the page tells a record that moved (review of M6).
    assert error["details"] == {"revision": 2}
    found = records.record("server", "notes")
    assert isinstance(found.body, Server)
    assert (found.revision, found.body.about) == (2, "First")


async def test_a_files_record_is_read_only_until_detached(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """F2, MC-8: a file's record is shown with its label and its last apply's digest, and
    refused to the app (409, naming the label) until an admin detaches it."""
    declared = ManagedFile.model_validate(
        {"label": "atlas-test", "servers": {"papers": {"url": "https://papers.example.test/mcp"}}}
    )
    apply(records, declared, "d" * 64, by="cli:andy")
    them = await users(aiohttp_client, state_dir, static_dir)
    shown = server_of(await them.read(), "papers")
    assert shown["meta"]["owner"] == "file:atlas-test"
    assert shown["meta"]["applied"] == "d" * 64
    change = {"expected": 1, "server": {"url": "https://papers.example.test/mcp", "about": "x"}}
    refused = await error_of(
        await them.post("/servers/papers/change", change, them.admin), 409, "conflict"
    )
    assert "atlas-test" in refused["message"]
    detach = {"kind": "server", "name": "papers", "expected": 1}
    detached = await them.post("/detach", detach, them.admin)
    assert detached.status == 200, await detached.text()
    assert (await detached.json())["meta"]["owner"] == "interactive"
    change["expected"] = 2
    assert (await them.post("/servers/papers/change", change, them.admin)).status == 200
    found = records.record("server", "papers")
    assert (found.owner, found.detached_from) == ("interactive", "atlas-test")
    assert [e.operation for e in records.events(kind="server", name="papers")][:2] == [
        "change",
        "detach",
    ]


async def test_a_credentials_withdrawal_needs_an_admin_group(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """A note M3 left for this lane: without an admin group every user is an admin
    (D104), so the app withdraws no credential, as it sets none; with one, an admin's
    withdrawal says it is no revocation (MC-23)."""
    key = sealing.generate("research/atlas-test")
    record_key(state_dir, sealing.public(key))
    records.add(OPERATOR, "server", "notes", Server.model_validate(NOTES))
    envelope = sealing.seal(sealing.public(key), bound(key), {"NOTES_TOKEN": VALUE})
    from sandbox_science.orchestrator.managed.credentials import set_sealed

    set_sealed(records, OPERATOR, "notes", envelope, expected=0)
    none = await users(aiohttp_client, state_dir, static_dir, admin_group=False)
    refused = await none.post("/servers/notes/credential/withdraw", {"expected": 1}, none.admin)
    error = await error_of(refused, 403, "policy_denied")
    assert "needs an admin group" in error["message"]
    overview = await none.read()
    assert (overview["admin_group"], overview["app_credentials"]) == (None, False)
    them = await users(aiohttp_client, state_dir, static_dir)
    member = await them.post("/servers/notes/credential/withdraw", {"expected": 1}, them.member)
    await error_of(member, 403, "policy_denied")
    withdrawn = await them.post("/servers/notes/credential/withdraw", {"expected": 1}, them.admin)
    assert withdrawn.status == 200, await withdrawn.text()
    answer = await withdrawn.json()
    assert answer["meta"]["status"] == "removed"
    assert "not a revocation" in answer["note"]
    assert pending(records).pending == ()
    assert (await them.read())["removed"]["credential"] == {"notes": 2}


def bound(key: sealing.RegistrarKey) -> sealing.Bound:
    return sealing.Bound(
        deployment=key.deployment,
        server="notes",
        write=sealing.new_write(),
        provider="ss-mcp-notes",
        headers={"Authorization": "NOTES_TOKEN"},
        scheme="Bearer",
    )


async def test_no_answer_or_log_line_holds_a_value_or_an_envelope(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    records: ManagedRecords,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MC-22: a credential shows its key names, state, who set it and when; neither the
    overview, the events, a server's answer nor a log line holds the value or the
    envelope."""
    caplog.set_level(logging.DEBUG)
    key = sealing.generate("research/atlas-test")
    record_key(state_dir, sealing.public(key))
    them = await users(aiohttp_client, state_dir, static_dir)
    assert (await them.post("/servers/notes/add", {"expected": 0, "server": NOTES}, them.admin)).ok
    envelope = sealing.seal(sealing.public(key), bound(key), {"NOTES_TOKEN": VALUE})
    url = "/api/v0/managed/servers/notes/credential"
    body = {"expected": 0, "envelope": envelope.model_dump(mode="json")}
    stored = await them.client.post(url, json=body, headers=them.admin)
    assert stored.status == 200, await stored.text()
    answers = [await stored.text()]
    for path in ("", "/events", "/events?kind=credential&name=notes"):
        answers.append(json.dumps(await them.read(path)))
    for answer in [*answers, "\n".join(record.getMessage() for record in caplog.records)]:
        assert VALUE not in answer
        assert envelope.sealed not in answer
        assert envelope.nonce not in answer
        assert envelope.ephemeral not in answer
    credential = server_of(await them.read(), "notes")["credential"]
    assert credential["keys"] == ["NOTES_TOKEN"]
    assert (credential["state"], credential["set_by"]) == ("pending", "authentik:carol")
    assert credential["sealed_to"] == sealing.public(key).id
    assert (await them.read())["sealing_key"] is True


async def test_the_overview_gives_controls_reasons_and_approvals(
    aiohttp_client: ClientFactory,
    aiohttp_server: ServerFactory,
    state_dir: Path,
    static_dir: Path,
    records: ManagedRecords,
) -> None:
    """MC-15, MC-16, MC-46: each assignment in its state for its project as control's
    status gives it, with the reason and what approves it; the slots' bound; a project's
    connector; and which projects are connector projects."""
    records.add(OPERATOR, "server", "papers", Server(url="https://papers.example.test/mcp"))
    records.add(OPERATOR, "project", "p1", Project())
    records.add(OPERATOR, "assignment", "p1/papers", Assignment())
    entry = {"mcp.servers.papers": {"url": "https://papers.example.test/mcp"}}
    command = "sandbox-science-worker policy add --project p1 P.yaml"
    status = {
        "max": 8,
        "projects": {
            "p1": {
                "connector": {"connected": True, "since": "2026-12-15T10:00:00Z", "draining": []},
                "servers": {
                    "papers": {
                        "state": "not_in_policy",
                        "reason": "awaiting_policy",
                        "approval": {"entry": entry, "compared": "sha256:" + "a" * 64,
                                     "command": command},
                    }
                },
            }
        },
    }  # fmt: skip
    _, checks = await fake_control(aiohttp_server, status)
    them = await users(aiohttp_client, state_dir, static_dir, mcp_checks=checks)
    found = await them.read()
    assert found["max"] == 8
    assert found["status_unavailable"] is None
    (assigned,) = server_of(found, "papers")["assignments"]
    assert assigned["project"] == "p1"
    assert assigned["control"]["reason"] == "awaiting_policy"
    assert assigned["control"]["approval"] == {
        "entry": entry,
        "compared": "sha256:" + "a" * 64,
        "command": command,
    }
    by_project = {item["project"]: item for item in found["projects"]}
    assert by_project["p1"]["connector_project"]["revision"] == 1
    assert by_project["p1"]["connector"]["connected"] is True
    assert by_project["p1"]["open_sessions"] == 2  # a and c; b is closed
    assert by_project["p2"]["connector_project"] is None
    assert by_project["p2"]["known"]
    # Without control's status the records' own states stand, and the page says why.
    plain = await users(aiohttp_client, state_dir, static_dir)
    alone = await plain.read()
    assert alone["status_unavailable"]
    assert server_of(alone, "papers")["assignments"][0]["control"] is None


async def test_events_are_filtered_paged_and_a_latest_change_undone(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """MC-43, MC-44: the events, newest first, by record, way and actor, a page at a time;
    undo is offered beside a record's latest change that has one, and reverses it as a new
    change of the admin's."""
    records.add(OPERATOR, "server", "papers", Server())
    them = await users(aiohttp_client, state_dir, static_dir)
    assert (await them.post("/projects/p1/add", {"expected": 0}, them.admin)).ok
    assigned = await them.post("/projects/p1/servers/papers/assign", {"expected": 0}, them.admin)
    assert assigned.status == 200, await assigned.text()
    events = (await them.read("/events"))["events"]
    assert [(e["operation"], e["kind"], e["undo"]) for e in events] == [
        ("add", "assignment", True),
        ("add", "project", True),
        ("add", "server", False),
    ]
    cli = (await them.read("/events?actor=cli:andy"))["events"]
    assert [e["name"] for e in cli] == ["papers"]
    assert [e["way"] for e in (await them.read("/events?way=app"))["events"]] == ["app", "app"]
    page = await them.read("/events?limit=1")
    assert len(page["events"]) == 1
    assert page["next_before"] == page["events"][0]["event"]
    rest = await them.read(f"/events?limit=5&before={page['next_before']}")
    assert [e["kind"] for e in rest["events"]] == ["project", "server"]
    assert rest["next_before"] is None
    for wrong in ("?kind=nope", "?way=browser", "?limit=0", "?before=x", "?other=1"):
        response = await them.client.get(f"/api/v0/managed/events{wrong}", headers=them.member)
        await error_of(response, 400, "invalid_request")
    undone = await them.post(f"/events/{events[0]['event']}/undo", {}, them.admin)
    assert undone.status == 200, await undone.text()
    assert (await undone.json())["meta"]["status"] == "removed"
    latest = (await them.read("/events"))["events"][0]
    assert (latest["operation"], latest["detail"]["undoes"]) == ("remove", events[0]["event"])
    # An event that is no longer its record's latest change is undone no more.
    again = await them.post(f"/events/{events[0]['event']}/undo", {}, them.admin)
    await error_of(again, 409, "conflict")
    # The assignment made again names the tombstone's revision, which the overview gives.
    removed = (await them.read())["removed"]["assignment"]["p1/papers"]
    remade = await them.post(
        "/projects/p1/servers/papers/assign", {"expected": removed}, them.admin
    )
    assert remade.status == 200, await remade.text()


def _archive(tmp_path: Path, *names: str) -> Path:
    path = tmp_path / f"pack-{'-'.join(names)}.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(
                f"{name}/SKILL.md",
                f"---\nname: {name}\ndescription: The {name} skill.\n---\nBody.\n",
            )
        archive.writestr("LICENSE", "MIT License\n")
    return path


async def test_a_source_is_fetched_cancelled_pinned_and_unpinned_by_an_admin(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    records: ManagedRecords,
    tmp_path: Path,
) -> None:
    """MC-38, MC-41, MC-42, MC-48: an admin adds a git source, asks a fetch (one open at a
    time) and cancels it; pins a fetched revision in a project, which shows the skills it
    adds, and unpins it."""
    them = await users(aiohttp_client, state_dir, static_dir)
    source = {"git": "https://example.org/owner/pack.git", "ref": "main"}
    added = await them.post("/sources/pack/add", {"expected": 0, "source": source}, them.admin)
    assert added.status == 200, await added.text()
    asked = await them.post("/sources/pack/fetch", {}, them.admin)
    assert asked.status == 200, await asked.text()
    assert (await asked.json())["state"] == "asked"
    await error_of(await them.post("/sources/pack/fetch", {}, them.admin), 409, "conflict")
    cancelled = await them.post("/sources/pack/cancel", {}, them.admin)
    assert (await cancelled.json())["state"] == "failed"
    shown = (await them.read())["sources"][0]
    assert (shown["name"], shown["host"], shown["ref"]) == ("pack", "example.org", "main")
    assert [item["state"] for item in shown["fetches"]] == ["failed"]
    assert "cancelled by authentik:carol" in shown["fetches"][0]["detail"]["reason"]
    # A fetched revision, as a fetch's import keeps it.
    with contextlib.closing(ControlStore(store_path(state_dir))) as control:
        made, _ = SkillStore(control).add(
            "pack", snapshot(from_archive(_archive(tmp_path, "alpha", "beta"))), USER
        )
    (fetched,) = (await them.read())["sources"][0]["revisions"]
    assert (fetched["import_id"], fetched["skills"]) == (made.import_id, 2)
    assert fetched["license"] == {"file": "LICENSE", "line": "MIT License"}
    report = await them.read(f"/sources/pack/revisions/{made.import_id}")
    assert report["report"]["skills"] == ["alpha", "beta"]
    missing = await them.client.get(
        "/api/v0/managed/sources/pack/revisions/999", headers=them.member
    )
    await error_of(missing, 404, "not_found")
    pinned = await them.post("/projects/p1/sources/pack/pin", {}, them.admin)
    assert pinned.status == 200, await pinned.text()
    assert (await pinned.json())["import_id"] == made.import_id
    (held,) = (await them.read())["sources"][0]["pins"]
    assert (held["project"], held["owner"], held["import_id"]) == (
        "p1",
        "interactive",
        made.import_id,
    )
    await error_of(
        await them.post("/projects/nope/sources/pack/pin", {}, them.admin), 404, "not_found"
    )
    unpinned = await them.post("/projects/p1/sources/pack/unpin", {}, them.admin)
    assert unpinned.status == 200, await unpinned.text()
    assert (await unpinned.json())["changes"]["removed"] == ["alpha", "beta"]
    assert (await them.read())["sources"][0]["pins"] == []
    assert [e.operation for e in records.events(kind="source", name="pack")][:2] == ["unpin", "pin"]
    with contextlib.closing(ControlStore(store_path(state_dir))) as control:
        # The built-in skills, pinned first as a run's start pins them, stay.
        assert pins.owners(ManagedRecords(control), "p1") == {"builtin": "interactive"}


async def test_a_name_no_record_could_have_is_refused_before_any_event(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    them = await users(aiohttp_client, state_dir, static_dir)
    for path in (
        "/servers/Not_A_Name/add",
        "/projects/-p/add",
        "/sources/builtin/fetch",
        "/sources/UP/add",
        "/events/0/undo",
    ):
        response = await them.post(path, {"expected": 0}, them.admin)
        await error_of(response, 400, "invalid_request")
    # A detach's name is the body's, refused alike (review of M6).
    for kind, name in (("server", "Not_A_Name"), ("assignment", "p1"), ("source", "builtin")):
        body = {"kind": kind, "name": name, "expected": 1}
        await error_of(await them.post("/detach", body, them.admin), 400, "invalid_request")
    assert records.events() == []


async def test_a_body_that_does_not_read_names_the_field_never_what_it_held(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """MC-22: a credential typed into the wrong field, such as the URL's password or its
    query, is refused without being said again."""
    them = await users(aiohttp_client, state_dir, static_dir)
    for url in (
        f"https://carol:{VALUE}@notes.example.test/mcp",
        f"https://notes.example.test/mcp?api_key={VALUE}",
    ):
        body = {"expected": 0, "server": {**NOTES, "url": url}}
        error = await error_of(
            await them.post("/servers/notes/add", body, them.admin), 400, "invalid_request"
        )
        assert VALUE not in error["message"]
        assert "url" in error["message"]
    extra = {"expected": 0, "server": {**NOTES, "provider": "operators-own"}}
    error = await error_of(
        await them.post("/servers/notes/add", extra, them.admin), 400, "invalid_request"
    )
    assert "provider" in error["message"]
    # A dictionary's key, and a field the body made up, are input too (review of M6, P2):
    # a value pasted as a header's name is never said again.
    pasted = "test-secret pasted as a header name"
    for server in (
        {**NOTES, "headers": {pasted: "NOTES_TOKEN"}},
        {**NOTES, "headers": {"Authorization": pasted}},
        {**NOTES, pasted: "x"},
    ):
        body = {"expected": 0, "server": server}
        answer = await them.post("/servers/notes/add", body, them.admin)
        error = await error_of(answer, 400, "invalid_request")
        assert pasted not in error["message"]
        assert error["message"].startswith("invalid server: ")
    assert records.records() == []


async def test_undo_makes_nothing_the_routes_refuse(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """MC-44, review of M6 (P3, P4, P7): undo is neither offered nor made for the removal
    of an assignment that went with its server's, which would put it on a server made
    again under that name; for a connector project the deployment has not; or for a
    change of the servers behind a portal, which are the operator's. A removal of a
    known project's connector is undone."""
    them = await users(aiohttp_client, state_dir, static_dir)
    for path, body in (
        ("/servers/notes/add", {"expected": 0, "server": NOTES}),
        ("/projects/p1/add", {"expected": 0}),
        ("/projects/p1/servers/notes/assign", {"expected": 0}),
        ("/servers/notes/remove", {"expected": 1}),
    ):
        made = await them.post(path, body, them.admin)
        assert made.status == 200, await made.text()
    listed = (await them.read("/events"))["events"]
    went = next(e for e in listed if e["kind"] == "assignment" and e["operation"] == "remove")
    assert went["detail"]["with"] == "server/notes"
    assert went["undo"] is False
    other = {"url": "https://other.example.test/mcp", "auth": "none", "about": "Another"}
    again = await them.post("/servers/notes/add", {"expected": 2, "server": other}, them.admin)
    assert again.status == 200, await again.text()
    refused = await them.post(f"/events/{went['event']}/undo", {}, them.admin)
    assert "went with the removal" in (await error_of(refused, 400, "invalid_request"))["message"]
    assert records.record("assignment", "p1/notes").status == "removed"
    records.add(OPERATOR, "project", "ghost", Project())
    assert (await them.post("/projects/ghost/remove", {"expected": 1}, them.admin)).ok
    assert (await them.post("/projects/p1/remove", {"expected": 1}, them.admin)).ok
    listed = (await them.read("/events"))["events"]
    ghost, known = (
        next(e for e in listed if e["name"] == name and e["operation"] == "remove")
        for name in ("ghost", "p1")
    )
    assert (ghost["undo"], known["undo"]) == (False, True)
    gone = await them.post(f"/events/{ghost['event']}/undo", {}, them.admin)
    await error_of(gone, 404, "not_found")
    assert records.record("project", "ghost").status == "removed"
    undone = await them.post(f"/events/{known['event']}/undo", {}, them.admin)
    assert undone.status == 200, await undone.text()
    portal = Server(url="https://portal.example.test/mcp", behind={"alpha": Behind(about="first")})
    records.add(OPERATOR, "server", "portal", portal)
    second = portal.model_copy(update={"behind": {"alpha": Behind(about="second")}})
    records.change(OPERATOR, "server", "portal", second, expected=1)
    (latest, *_) = (await them.read("/events?kind=server&name=portal"))["events"]
    assert latest["undo"] is False
    behind = await them.post(f"/events/{latest['event']}/undo", {}, them.admin)
    await error_of(behind, 403, "policy_denied")
    found = records.record("server", "portal").body
    assert isinstance(found, Server)
    assert found.behind["alpha"].about == "second"


async def test_the_app_pins_a_managed_sources_revision_alone(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    records: ManagedRecords,
    tmp_path: Path,
) -> None:
    """MC-41, review of M6 (P8): the app pins a revision of a source the records hold and
    have not removed, so that every pin it makes is one the Settings page shows; a pack
    the CLI imported under a name no record holds is the CLI's to pin."""
    them = await users(aiohttp_client, state_dir, static_dir)
    skills = SkillStore(records.control)
    skills.add("pack", snapshot(from_archive(_archive(tmp_path, "alpha"))), USER)
    unmanaged = await them.post("/projects/p1/sources/pack/pin", {}, them.admin)
    await error_of(unmanaged, 404, "not_found")
    records.add(OPERATOR, "source", "pack", Source(kind="git", origin="https://example.org/p.git"))
    records.remove(OPERATOR, "source", "pack", expected=1)
    removed = await them.post("/projects/p1/sources/pack/pin", {}, them.admin)
    assert "no managed source pack" in (await error_of(removed, 404, "not_found"))["message"]
    assert "pack" not in [pin.source for pin in skills.pins("p1")]


async def test_a_fetched_revision_says_where_it_came_from(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    records: ManagedRecords,
    tmp_path: Path,
) -> None:
    """Review of M6 (P9): each fetched revision names the origin and ref it was fetched
    from, and says when that is not the source's origin now, so that one fetched before
    the origin changed does not pass for one of the new origin; and a source's host is
    one a fetch owner fetches from, https's or SSH's alone (MC-35)."""
    them = await users(aiohttp_client, state_dir, static_dir)
    skills = SkillStore(records.control)
    first = _archive(tmp_path, "alpha")
    records.add(OPERATOR, "source", "pack", Source(kind="archive", origin=str(first)))
    skills.add("pack", snapshot(from_archive(first)), USER)
    (shown,) = (await them.read())["sources"][0]["revisions"]
    assert (shown["origin"], shown["ref"], shown["other_origin"]) == (first.name, None, False)
    second = _archive(tmp_path, "beta")
    moved = Source(kind="archive", origin=str(second))
    records.change(OPERATOR, "source", "pack", moved, expected=1)
    skills.add("pack", snapshot(from_archive(second)), USER)
    revisions = (await them.read())["sources"][0]["revisions"]
    assert [(item["origin"], item["other_origin"]) for item in revisions] == [
        (second.name, False),
        (first.name, True),
    ]
    for at, (origin_, host) in enumerate(
        (
            ("https://example.org/o/p.git", "example.org"),
            ("git@example.org:o/p.git", "example.org"),
            ("http://example.org/o/p.git", None),
            ("git://example.org/o/p.git", None),
        )
    ):
        name = f"git{at}"
        source = {"expected": 0, "source": {"git": origin_}}
        assert (await them.post(f"/sources/{name}/add", source, them.admin)).ok
        (found,) = [item for item in (await them.read())["sources"] if item["name"] == name]
        assert found["host"] == host, origin_


async def test_a_project_of_another_deployment_gets_no_connector_here(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """MC-27: a connector project, an assignment and a pin are of the deployment's
    projects; a record that names another may still be removed."""
    records.add(OPERATOR, "server", "papers", Server())
    records.add(OPERATOR, "project", "elsewhere", Project())
    them = await users(aiohttp_client, state_dir, static_dir)
    await error_of(
        await them.post("/projects/nope/add", {"expected": 0}, them.admin), 404, "not_found"
    )
    assign = await them.post("/projects/nope/servers/papers/assign", {"expected": 0}, them.admin)
    await error_of(assign, 404, "not_found")
    listed = {item["project"]: item for item in (await them.read())["projects"]}
    assert listed["elsewhere"]["known"] is False
    removed = await them.post("/projects/elsewhere/remove", {"expected": 1}, them.admin)
    assert removed.status == 200, await removed.text()


async def test_a_change_keeps_the_operators_provider_and_servers_behind(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """MC-50: a server's adopted provider, and the servers behind a portal, are the
    operator's; the app's change keeps them, and no credential of an adopted provider is
    the app's to set."""
    body = Server.model_validate(
        {
            "url": "https://portal.example.test/mcp",
            "auth": "headers",
            "headers": {"CF-Access-Client-Id": "CLIENT_ID"},
            "provider": "crypto-portal",
            "behind": {"papers": {"about": "Papers", "index": True}},
        }
    )
    records.add(OPERATOR, "server", "portal", body)
    records.add(OPERATOR, "credential", "portal", Credential(keys=("CLIENT_ID",), state="external"))
    them = await users(aiohttp_client, state_dir, static_dir)
    form = {
        "url": "https://portal.example.test/mcp",
        "auth": "headers",
        "headers": {"CF-Access-Client-Id": "CLIENT_ID"},
        "about": "The portal",
    }
    changed = await them.post("/servers/portal/change", {"expected": 1, "server": form}, them.admin)
    assert changed.status == 200, await changed.text()
    found = records.record("server", "portal").body
    assert isinstance(found, Server)
    assert (found.provider, found.about, list(found.behind)) == (
        "crypto-portal",
        "The portal",
        ["papers"],
    )
    shown = server_of(await them.read(), "portal")
    assert (shown["provider"], shown["adopted"]) == ("crypto-portal", True)
    assert shown["credential"]["state"] == "external"


@pytest.mark.parametrize(("path", "body"), WRITES, ids=[path for path, _ in WRITES])
async def test_without_an_admin_group_no_authentik_user_changes_the_records(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    records: ManagedRecords,
    path: str,
    body: Json,
) -> None:
    """D104 as amended for MC-42 (review of M6, P1): without an admin group every user
    Authentik admits is an admin, so each managed write is refused them, saying why and
    what to do, before anything is read or written."""
    records.add(OPERATOR, "server", "papers", Server(auth="none"))
    before = (records.records(removed=True), records.events())
    them = await users(aiohttp_client, state_dir, static_dir, admin_group=False)
    refused = await error_of(await them.post(path, body, them.member), 403, "policy_denied")
    assert "needs an admin group" in refused["message"]
    assert (records.records(removed=True), records.events()) == before


async def test_without_an_admin_group_the_login_link_alone_changes_the_records(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """Review of M6, P1 and P1b: without an admin group, an Authentik user removes no
    server, so takes no credential with it and has no provider deleted; the operator's
    login link, which no Authentik token passes for, whatever its username, keeps
    changing the records, as a host without Authentik needs."""
    key = sealing.generate("research/atlas-test")
    record_key(state_dir, sealing.public(key))
    records.add(OPERATOR, "server", "notes", Server.model_validate(NOTES))
    envelope = sealing.seal(sealing.public(key), bound(key), {"NOTES_TOKEN": VALUE})
    from sandbox_science.orchestrator.managed.credentials import set_sealed

    set_sealed(records, OPERATOR, "notes", envelope, expected=0)
    authentik = Authentik()
    client = await workspace(
        aiohttp_client, state_dir, static_dir, login=False, forward_auth=authentik.verifier()
    )
    here = origin(client)
    for user in ("bob", "user"):
        headers = {**as_user(authentik.token(user)), **here}
        removed = await client.post(
            "/api/v0/managed/servers/notes/remove", json={"expected": 1}, headers=headers
        )
        await error_of(removed, 403, "policy_denied")
    assert records.record("credential", "notes").status == "active"
    assert pending(records).removed == ()
    await log_in(client)
    made = await client.post(
        "/api/v0/managed/sources/pack/add",
        json={"expected": 0, "source": {"git": "https://example.org/p.git"}},
        headers=here,
    )
    assert made.status == 200, await made.text()
    event = records.events(limit=1)[0]
    assert (event.actor.way, event.actor.name, event.actor.admin) == ("app", "user", True)
    # A credential is still not the app's to set or withdraw without an admin group (M3).
    withdrawn = await client.post(
        "/api/v0/managed/servers/notes/credential/withdraw", json={"expected": 1}, headers=here
    )
    await error_of(withdrawn, 403, "policy_denied")


async def test_the_events_read_for_any_session_whatever_its_name(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """Review of M6: whether undo is offered needs no actor of the reader's, so a session
    named as no record could name an author (one opened before forward auth refused such
    names) reads the events as every user does, never a 500."""
    records.add(OPERATOR, "server", "papers", Server())
    client = await workspace(
        aiohttp_client, state_dir, static_dir, login=False, forward_auth=Authentik().verifier()
    )
    assert client.app is not None
    unnamed = Identity("bob\u00a0jones", "forward", True, token=b"t", sub="sub-bob")
    session = client.app[SESSIONS].open(unnamed)
    cookie = {"Cookie": f"{SESSION_COOKIE}-{client.port}={session}"}
    answer = await client.get("/api/v0/managed/events", headers=cookie)
    assert answer.status == 200, await answer.text()
    assert [item["name"] for item in (await answer.json())["events"]] == ["papers"]


async def test_a_credential_sealed_for_a_server_changed_since_is_refused_at_once(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """Review of M6: the page sends the server's revision its envelope was sealed for; a
    server changed meanwhile, its scheme here, is a 409 naming the revision it is at, and
    nothing is pending for the registrar, rather than a setting that fails there."""
    key = sealing.generate("research/atlas-test")
    record_key(state_dir, sealing.public(key))
    records.add(OPERATOR, "server", "notes", Server.model_validate(NOTES))
    envelope = sealing.seal(sealing.public(key), bound(key), {"NOTES_TOKEN": VALUE})
    moved = Server.model_validate({**NOTES, "scheme": "Token"})
    records.change(OPERATOR, "server", "notes", moved, expected=1)
    them = await users(aiohttp_client, state_dir, static_dir)
    body = {"expected": 0, "envelope": envelope.model_dump(mode="json"), "server_revision": 1}
    url = "/api/v0/managed/servers/notes/credential"
    refused = await them.client.post(url, json=body, headers=them.admin)
    error = await error_of(refused, 409, "conflict")
    assert error["details"] == {"revision": 2}
    assert VALUE not in error["message"]
    assert pending(records).pending == ()
    again = {**body, "envelope": _sealed_now(key, "Token").model_dump(mode="json")}
    made = await them.client.post(url, json={**again, "server_revision": 2}, headers=them.admin)
    assert made.status == 200, await made.text()


def _sealed_now(key: sealing.RegistrarKey, scheme: str) -> sealing.Envelope:
    found = bound(key).model_copy(update={"scheme": scheme, "write": sealing.new_write()})
    return sealing.seal(sealing.public(key), found, {"NOTES_TOKEN": VALUE})


async def test_the_overview_names_a_host_only_of_the_origins_the_deployment_fetches(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """Review of M6: in Kubernetes the runtime manager's fetch sandboxes fetch https
    origins alone (serve's --source-schemes https), so an SSH origin's source has no host
    there, and the page asks the operator to list none; a host fetches both."""
    records.add(
        OPERATOR, "source", "ssh-pack", Source(kind="git", origin="git@example.org:o/p.git")
    )
    records.add(OPERATOR, "source", "web-pack", Source(kind="git", origin="https://example.org/p"))
    authentik = Authentik()
    for schemes, hosts in (
        (("https",), {"ssh-pack": None, "web-pack": "example.org"}),
        (("https", "ssh"), {"ssh-pack": "example.org", "web-pack": "example.org"}),
    ):
        client = await aiohttp_client(
            create_app(
                ProjectStore(state_dir, readonly=True),
                static_dir,
                login_token="test-secret-login-token-0123456789abcdef",
                source_schemes=schemes,
                forward_auth=authentik.verifier(ADMINS),
            )
        )
        here = {**as_user(authentik.token("bob")), **origin(client)}
        found = await (await client.get("/api/v0/managed", headers=here)).json()
        assert found["source_schemes"] == list(schemes)
        assert {item["name"]: item["host"] for item in found["sources"]} == hosts
    with pytest.raises(ValueError, match="https or SSH"):
        create_app(
            ProjectStore(state_dir, readonly=True),
            static_dir,
            login_token="test-secret-login-token-0123456789abcdef",
            source_schemes=("git",),
        )


async def test_the_import_passes_usage_is_the_deployments(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    records: ManagedRecords,
    tmp_path: Path,
) -> None:
    """MC-39: what the fetches' import passes took belongs to no project; the page shows
    it, and each fetch's pass."""
    them = await users(aiohttp_client, state_dir, static_dir)
    source = {"git": "https://example.org/owner/pack.git", "model_pass": True}
    added = await them.post("/sources/pack/add", {"expected": 0, "source": source}, them.admin)
    assert added.status == 200, await added.text()
    asked = await (await them.post("/sources/pack/fetch", {}, them.admin)).json()

    async def passed(skills: SkillStore, snap: object) -> dict[str, object]:
        return {"derived": {"alias": "metadata", "cost": 0.25}}

    await fetches.complete(
        records, asked["fetch"], from_archive(_archive(tmp_path, "alpha")), runner=passed
    )
    found = await them.read()
    assert found["pass_cost"] == 0.25
    assert found["pass_tokens"] > 0
    (done,) = found["sources"][0]["fetches"]
    assert done["state"] == "done"
    assert done["detail"]["pass"]["derived"]["cost"] == 0.25


async def test_each_write_does_what_its_route_names(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, records: ManagedRecords
) -> None:
    """Each route's verb is the operation it makes: disable disables, restore restores and
    remove removes, as the CLI's verbs of the same names."""
    them = await users(aiohttp_client, state_dir, static_dir)
    assert (await them.post("/servers/notes/add", {"expected": 0, "server": NOTES}, them.admin)).ok
    statuses = []
    for revision, verb in enumerate(("disable", "restore", "remove"), start=1):
        made = await them.post(f"/servers/notes/{verb}", {"expected": revision}, them.admin)
        assert made.status == 200, await made.text()
        statuses.append((await made.json())["meta"]["status"])
    assert statuses == ["disabled", "active", "removed"]
    assert [e.operation for e in records.events(kind="server", name="notes")] == [
        "remove",
        "restore",
        "disable",
        "add",
    ]
