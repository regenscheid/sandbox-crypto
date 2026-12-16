# SPDX-License-Identifier: MIT
"""The managed records and their operations (docs/specs/managed-connectors-and-skills.md,
MC-1 to MC-4, MC-8, MC-15, MC-43 to MC-45, MC-50's CLI-pinned packs; fixture F1's API
part): revisions and conflicts, tombstones, bounds, owners, detach, events, undo,
disable and removal, the states the records alone tell, and the store's migration."""

from __future__ import annotations

import io
import json
import logging
import sqlite3
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from pydantic import ValidationError

from sandbox_science.orchestrator.control import ControlError, ControlStore, migrations
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.documents import USER
from sandbox_science.orchestrator.managed import (
    Actor,
    Assignment,
    Behind,
    Credential,
    ManagedRecords,
    Project,
    Server,
    Source,
)
from sandbox_science.orchestrator.managed.records import MAX_SERVERS, Kind
from sandbox_science.orchestrator.projects import ProjectStore
from sandbox_science.orchestrator.skills import SkillStore, from_archive, snapshot

from .control_versions import at_version

ADMIN = Actor(way="app", name="alice", sub="sub-alice", admin=True)
MEMBER = Actor(way="app", name="bob", sub="sub-bob")
OPERATOR = Actor(way="cli", name="andy")
SITE = Actor(way="file", name="site", digest="0" * 64)
ACCESS = Server(
    url="https://research-mcp.example/mcp",
    auth="headers",
    headers={
        "CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID",
        "CF-Access-Client-Secret": "CF_ACCESS_CLIENT_SECRET",
    },
    about="Cryptography research servers",
)


@pytest.fixture
def records(tmp_path: Path) -> Iterator[ManagedRecords]:
    control = ControlStore(store_path(tmp_path))
    yield ManagedRecords(control)
    control.close()


ADOPTED = ACCESS.model_copy(update={"provider": "research-access"})
"""``ACCESS`` adopting the operator's provider, whose credential the operator registers."""


def _assigned(records: ManagedRecords, actor: Actor = ADMIN, server: Server = ACCESS) -> None:
    records.add(actor, "server", "papers", server)
    records.add(actor, "project", "crypto", Project())
    records.add(actor, "assignment", "crypto/papers", Assignment())


def test_an_admins_server_is_stored_assigned_to_no_project_with_its_event(records):
    """F1 (the API): the admin's server is stored, in no project, and its event names the
    user, their ``sub`` and the way; a member's is refused as policy denies, which the
    workspace answers 403, and the refusal is an event too."""
    made = records.add(ADMIN, "server", "papers", ACCESS)
    assert (made.revision, made.owner, made.status) == (1, "interactive", "active")
    assert records.records("assignment") == []
    (added,) = records.events()
    assert (added.operation, added.kind, added.name, added.outcome) == (
        "add",
        "server",
        "papers",
        "done",
    )
    assert (added.actor.name, added.actor.sub, added.actor.way) == ("alice", "sub-alice", "app")
    with pytest.raises(ControlError) as refused:
        records.add(MEMBER, "server", "other", ACCESS)
    assert refused.value.kind == "policy_denied"
    latest = records.events(limit=1)[0]
    assert (latest.outcome, latest.actor.name, latest.name) == ("refused", "bob", "other")
    assert [record.name for record in records.records()] == ["papers"]


def test_a_change_names_the_revision_it_read_and_a_stale_one_changes_nothing(records):
    """MC-3."""
    records.add(OPERATOR, "server", "papers", ACCESS)
    changed = records.change(
        OPERATOR, "server", "papers", ACCESS.model_copy(update={"about": "Papers"}), expected=1
    )
    assert changed.revision == 2
    with pytest.raises(ControlError) as stale:
        records.change(OPERATOR, "server", "papers", ACCESS, expected=1)
    assert stale.value.kind == "conflict"
    assert records.record("server", "papers").body == changed.body
    with pytest.raises(ControlError) as twice:
        records.add(OPERATOR, "server", "papers", ACCESS, expected=2)
    assert twice.value.kind == "conflict"


def test_a_removed_record_is_a_tombstone_whose_name_can_be_used_again(records):
    records.add(
        OPERATOR, "source", "crypto-analysis", Source(kind="git", origin="https://git.example/a")
    )
    gone = records.remove(OPERATOR, "source", "crypto-analysis", expected=1)
    assert (gone.status, gone.revision, gone.state) == ("removed", 2, "removed")
    assert records.records() == []
    assert [r.name for r in records.records(removed=True)] == ["crypto-analysis"]
    again = records.add(
        OPERATOR, "source", "crypto-analysis", Source(kind="git", origin="https://git.example/b"),
        expected=2,
    )  # fmt: skip
    assert (again.revision, again.status) == (3, "active")
    with records.control.write() as tx, pytest.raises(sqlite3.IntegrityError, match="tombstone"):
        tx.sql.execute("DELETE FROM managed_records")


def test_names_are_checked_as_their_kind_names_them(records):
    named: list[tuple[Kind, str]] = [
        ("server", "Papers"),  # a policy server name is lowercase
        ("project", "a" * 64),  # a label value is at most 63 characters
        ("assignment", "crypto"),
        ("source", "builtin"),
    ]
    for kind, name in named:
        with pytest.raises(ControlError) as refused:
            records.add(OPERATOR, kind, name, Project())
        assert refused.value.kind == "invalid_request"


def test_a_deployment_has_at_most_64_servers(records):
    """MC-4."""
    for number in range(MAX_SERVERS):
        records.add(OPERATOR, "server", f"server-{number}", Server())
    with pytest.raises(ControlError, match="at most 64"):
        records.add(OPERATOR, "server", "one-more", Server())
    records.remove(OPERATOR, "server", "server-0", expected=1)
    records.add(OPERATOR, "server", "one-more", Server())


def test_an_assignment_needs_its_project_and_server(records):
    records.add(OPERATOR, "server", "papers", ACCESS)
    with pytest.raises(ControlError, match="no project crypto"):
        records.add(OPERATOR, "assignment", "crypto/papers", Assignment())
    records.add(OPERATOR, "project", "crypto", Project())
    records.add(OPERATOR, "assignment", "crypto/papers", Assignment())


def test_a_files_record_is_read_only_to_the_app_and_the_cli_until_detached(records):
    """MC-8: refused as a conflict naming the label (409); detach, logged, makes it
    interactive, after which the app may change it and the file may not."""
    records.add(SITE, "server", "papers", ACCESS)
    for actor in (ADMIN, OPERATOR):
        with pytest.raises(ControlError) as refused:
            records.disable(actor, "papers", expected=1)
        assert refused.value.kind == "conflict"
        assert "owned by the file site" in refused.value.message
    detached = records.detach(OPERATOR, "server", "papers", expected=1)
    assert (detached.owner, detached.detached_from) == ("interactive", "site")
    assert records.events(limit=1)[0].detail["owner"] == ["file:site", "interactive"]
    records.disable(ADMIN, "papers", expected=2)
    with pytest.raises(ControlError, match="adopt"):
        records.restore(SITE, "papers", expected=3)


def test_events_hold_what_changed_and_no_route_changes_them(records):
    """MC-43: the actor, the way, the revisions before and after and what changed; the
    store refuses an update or a deletion of an event."""
    records.add(OPERATOR, "server", "papers", ACCESS)
    records.change(
        OPERATOR, "server", "papers", ACCESS.model_copy(update={"about": "Papers"}), expected=1
    )
    changed = records.events(kind="server", name="papers", limit=1)[0]
    assert (changed.before, changed.after, changed.actor.shown) == (1, 2, "cli:andy")
    assert changed.detail["changes"] == {"about": ["Cryptography research servers", "Papers"]}
    with records.control.write() as tx:
        for statement in (
            "UPDATE managed_events SET outcome='refused'",
            "DELETE FROM managed_events",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="kept as written"):
                tx.sql.execute(statement)


def test_undo_makes_the_inverse_of_a_records_latest_change(records):
    """MC-44: an unassign for an assign, a restore for a disable, the fields back for a
    change; a removal has none, nor a change that is no longer the latest."""
    _assigned(records)
    assigned = records.events(limit=1)[0]
    undone = records.undo(ADMIN, assigned.event)
    assert (undone.status, undone.revision) == ("removed", 2)
    assert records.events(limit=1)[0].detail["undoes"] == assigned.event
    records.disable(ADMIN, "papers", expected=1)
    restored = records.undo(ADMIN, records.events(limit=1)[0].event)
    assert restored.status == "active"
    records.change(
        ADMIN, "server", "papers", ACCESS.model_copy(update={"index": False}), expected=3
    )
    change = records.events(limit=1)[0]
    assert records.undo(ADMIN, change.event).body == ACCESS
    with pytest.raises(ControlError, match="latest change"):
        records.undo(ADMIN, change.event)
    records.remove(ADMIN, "server", "papers", expected=5)
    with pytest.raises(ControlError, match="has no undo"):
        records.undo(ADMIN, records.events(limit=1)[0].event)
    with pytest.raises(ControlError) as member:
        records.undo(MEMBER, assigned.event)
    assert member.value.kind == "policy_denied"


def test_a_removal_that_went_with_anothers_has_no_undo(records):
    """MC-44, review of M6 (P3): a server's removal has no undo, and neither has the removal
    of an assignment or a credential that went with it, for anyone: once a server of that
    name is made again, that undo would put the old assignment on another server."""
    _assigned(records, OPERATOR)
    records.remove(OPERATOR, "server", "papers", expected=1)
    (went,) = [e for e in records.events(kind="assignment") if e.operation == "remove"]
    assert went.detail["with"] == "server/papers"
    other = Server(url="https://other.example/mcp", about="Another")
    records.add(OPERATOR, "server", "papers", other, expected=2)
    for actor in (OPERATOR, ADMIN):
        with pytest.raises(ControlError, match="went with the removal of server/papers") as no:
            records.undo(actor, went.event)
        assert no.value.kind == "invalid_request"
    assert records.record("assignment", "crypto/papers").status == "removed"


def test_the_apps_undo_makes_nothing_its_routes_refuse_it(tmp_path, records):
    """Review of M6 (P7): the app sets no server's adopted provider and no server behind a
    portal (MC-50), and writes no archive source (MC-34); so its undo of a change of these
    is refused, and the operator's CLI undoes it."""
    portal = Server(url="https://portal.example/mcp", behind={"alpha": Behind(about="first")})
    records.add(OPERATOR, "server", "portal", portal)
    corrected = portal.model_copy(update={"behind": {"alpha": Behind(about="second")}})
    records.change(OPERATOR, "server", "portal", corrected, expected=1)
    behind = records.events(limit=1)[0]
    with pytest.raises(ControlError, match="servers behind it") as refused:
        records.undo(ADMIN, behind.event)
    assert refused.value.kind == "policy_denied"
    found = records.record("server", "portal").body
    assert isinstance(found, Server)
    assert found.behind["alpha"].about == "second"
    records.change(
        OPERATOR, "server", "portal", corrected.model_copy(update={"provider": "portal-own"}),
        expected=2,
    )  # fmt: skip
    with pytest.raises(ControlError, match="adopted provider"):
        records.undo(ADMIN, records.events(limit=1)[0].event)
    pack = str(_pack(tmp_path))
    records.add(OPERATOR, "source", "pack", Source(kind="archive", origin=pack))
    records.change(
        OPERATOR, "source", "pack", Source(kind="archive", origin=pack, model_pass=True),
        expected=1,
    )  # fmt: skip
    archive = records.events(limit=1)[0]
    with pytest.raises(ControlError, match="archive source"):
        records.undo(ADMIN, archive.event)
    undone = records.undo(OPERATOR, archive.event).body
    assert isinstance(undone, Source)
    assert not undone.model_pass
    assert records.undo(OPERATOR, records.events(kind="server", limit=1)[0].event).revision == 4


def test_disable_keeps_the_assignments_and_restore_gives_them_back(records):
    """MC-45: a disabled server is unassigned from every project as each assignment's
    state; its records stay, and restore assigns it again."""
    _assigned(records, OPERATOR, ADOPTED)
    records.add(SITE, "credential", "papers", Credential(keys=ACCESS.keys(), state="external"))
    records.disable(ADMIN, "papers", expected=1)
    assert records.record("assignment", "crypto/papers").state == "disabled"
    records.restore(ADMIN, "papers", expected=2)
    assert records.record("assignment", "crypto/papers").state == "unknown"


def test_removing_a_server_removes_its_assignments_and_credential_with_it(records):
    _assigned(records, OPERATOR, ADOPTED)
    records.add(OPERATOR, "credential", "papers", Credential(keys=ACCESS.keys(), state="external"))
    records.remove(OPERATOR, "server", "papers", expected=1)
    assert records.records() == [records.record("project", "crypto")]
    removed = records.events(limit=3)
    assert [(e.kind, e.name) for e in removed] == [
        ("server", "papers"),
        ("credential", "papers"),
        ("assignment", "crypto/papers"),
    ]
    assert removed[1].detail["with"] == "server/papers"


def test_removing_a_server_is_refused_when_a_file_owns_one_of_its_assignments(records):
    records.add(OPERATOR, "server", "papers", ACCESS)
    records.add(OPERATOR, "project", "crypto", Project())
    records.add(SITE, "assignment", "crypto/papers", Assignment())
    with pytest.raises(ControlError, match="owned by the file site"):
        records.remove(OPERATOR, "server", "papers", expected=1)
    assert records.record("server", "papers").status == "active"


def test_a_source_a_project_pins_cannot_be_removed(tmp_path, records):
    """MC-45: refused, naming the projects."""
    projects = ProjectStore(tmp_path)
    projects.create("crypto", "minimal", "sha256:" + "a" * 64)
    skills = SkillStore(records.control)
    skills.add("crypto-analysis", snapshot(from_archive(_pack(tmp_path))), USER)
    skills.pin("crypto", "crypto-analysis", USER)
    records.add(OPERATOR, "source", "crypto-analysis", Source(kind="archive", origin="pack.zip"))
    with pytest.raises(ControlError, match="pinned in crypto"):
        records.remove(OPERATOR, "source", "crypto-analysis", expected=1)
    projects.close()


def test_states_say_what_the_records_alone_tell(records):
    """MC-15: a server without an applied or external credential awaits one, an oauth
    server its connection; what needs the owners' report is unknown until lane M2."""
    _assigned(records)
    assert records.record("server", "papers").state == "awaiting_credential"
    assert records.record("assignment", "crypto/papers").state == "awaiting_credential"
    # The operator's provider, adopted, holds the operator's value (external).
    records.change(OPERATOR, "server", "papers", ADOPTED, expected=1)
    records.add(OPERATOR, "credential", "papers", Credential(keys=ACCESS.keys(), state="external"))
    assert records.record("assignment", "crypto/papers").state == "unknown"
    records.add(ADMIN, "server", "portal", Server(auth="oauth"))
    assert records.record("server", "portal").state == "awaiting_connection"
    assert records.record("project", "crypto").state == "unknown"


def test_a_credential_names_its_servers_keys_and_never_a_value(records):
    """MC-1, MC-22: key names, a state and what its write was sealed for; the operations
    that write records take only ``external``, a sealed one coming with its envelope
    (``credentials.set_sealed``, lane M3)."""
    records.add(OPERATOR, "server", "papers", ACCESS)
    with pytest.raises(ControlError, match="holds"):
        records.add(OPERATOR, "credential", "papers", Credential(keys=("OTHER",), state="external"))
    sealed = Credential(
        keys=ACCESS.keys(), state="pending", write="0" * 32, sealed_to="0" * 64, digest="0" * 64
    )
    with pytest.raises(ControlError, match="sealed envelope"):
        records.add(OPERATOR, "credential", "papers", sealed)
    with pytest.raises(ValueError, match="sealed credential names"):
        Credential(keys=ACCESS.keys(), state="pending")
    with pytest.raises(ValueError, match="extra"):
        Credential.model_validate({"keys": ["A"], "state": "external", "value": "test-secret-1"})


def test_a_store_from_version_99_gains_the_records_with_its_imported_sources(tmp_path):
    """The migration (MC-50, "CLI-pinned packs"): each source with imports becomes an
    interactive source record from its latest import; the built-in skills do not."""
    path = store_path(tmp_path)
    with at_version(99):
        older = ControlStore(path)
        SkillStore(older).add("crypto-analysis", snapshot(from_archive(_pack(tmp_path))), USER)
        older.close()
    control = ControlStore(path)
    try:
        records = ManagedRecords(control)
        (source,) = records.records()
        assert (source.kind, source.name, source.owner, source.revision) == (
            "source", "crypto-analysis", "interactive", 1,
        )  # fmt: skip
        assert source.body == Source(kind="archive", origin="pack.zip")
        (made,) = records.events()
        assert (made.actor.way, made.operation) == ("migration", "add")
        with control.read() as tx:
            assert tx.sql.execute("PRAGMA user_version").fetchone() == (migrations.VERSION,)
    finally:
        control.close()


def test_the_stored_rows_hold_exactly_their_columns_and_a_credential_its_key_names(
    tmp_path, records
):
    """MC-1, MC-22: no column but the record's own and the event's, and a credential's body
    is its key names, its state and its sealed write's metadata, the envelope kept apart
    (``managed_envelopes``, version 102)."""
    records.add(OPERATOR, "server", "papers", ADOPTED)
    records.add(OPERATOR, "credential", "papers", Credential(keys=ACCESS.keys(), state="external"))
    with records.control.read() as tx:
        columns = {
            table: [row[1] for row in tx.sql.execute(f"PRAGMA table_info({table})")]
            for table in ("managed_records", "managed_events")
        }
        (body,) = tx.sql.execute(
            "SELECT body FROM managed_records WHERE kind='credential'"
        ).fetchone()
    assert columns == {
        "managed_records": [
            "kind", "name", "revision", "owner", "status", "body", "detached_from", "changed",
        ],
        "managed_events": [
            "event_id", "at", "actor", "way", "operation", "kind", "name", "before", "after",
            "outcome", "detail",
        ],
    }  # fmt: skip
    assert json.loads(body) == {
        "keys": ["CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET"],
        "state": "external",
        **dict.fromkeys(
            ("write", "sealed_to", "digest", "set_by", "set_at", "applied_at", "provider",
             "revision", "reason"),
        ),
        "inherited": False,
    }  # fmt: skip


def test_a_url_carrying_a_credential_is_refused_without_saying_it_again(records):
    """MC-1: no record holds a secret value, so a git origin or a server URL with a user
    name or password is refused, as a skill import leaves them out; an SSH login stays."""
    secret = "ghp_test-secret-0123456789"
    for origin in (
        f"https://x-access-token:{secret}@github.com/o/r.git",
        f"https://{secret}@github.com/o/r.git",
        f"ssh://git:{secret}@github.com/o/r.git",
    ):
        with pytest.raises(ValidationError, match="user name or password") as refused:
            Source(kind="git", origin=origin)
        assert secret not in refused.value.errors()[0]["msg"]
    with pytest.raises(ValueError, match="user name or password"):
        Server(url=f"https://user:{secret}@mcp.example/mcp")
    assert Source(kind="git", origin="ssh://git@github.com/o/r.git").origin.startswith("ssh://git@")
    assert Source(kind="git", origin="git@github.com:o/r.git").origin == "git@github.com:o/r.git"


def test_a_url_with_a_credential_in_its_query_is_refused_and_other_queries_pass():
    """MC-1: a token, key or signature in a URL's query is a credential the record would
    keep and log, so it is refused, by the parameter's words and not parts of them."""
    secret = "test-secret-0123456789"
    for query in (
        f"api_key={secret}", f"accessToken={secret}", f"X-Amz-Signature={secret}",
        f"apikey={secret}", f"a=1&client_secret={secret}", "token=",
    ):  # fmt: skip
        with pytest.raises(ValidationError, match="in its query is refused") as refused:
            Server(url=f"https://mcp.example/mcp?{query}")
        assert secret not in refused.value.errors()[0]["msg"]
        with pytest.raises(ValidationError, match="in its query is refused"):
            Source(kind="git", origin=f"https://git.example/o/r.git?{query}")
    for query in ("author=a", "ref=main&encode=utf-8", "design=x", "q=monkey"):
        assert Server(url=f"https://mcp.example/mcp?{query}").url


def test_no_operation_is_made_as_the_store_migration(records):
    """Only the control store's migration writes as itself: a record made that way would
    stay a file's to take without --adopt (MC-50)."""
    migration = Actor(way="migration", name="control")
    with pytest.raises(ControlError) as refused:
        records.add(migration, "server", "papers", Server())
    assert refused.value.kind == "policy_denied"
    assert records.records() == []
    assert records.events(limit=1)[0].outcome == "refused"


def test_a_refusal_repeating_a_very_long_name_keeps_its_event_bounded(records):
    """A refusal's reason can repeat what it was given; its event keeps the reason bounded,
    so the refusal is the operation's and no SQLite error escapes."""
    with pytest.raises(ControlError) as refused:
        records.add(OPERATOR, "server", "x" * 300_000, Server())
    assert refused.value.kind == "invalid_request"
    (made,) = records.events(limit=1)
    assert made.outcome == "refused"
    assert len(str(made.detail["reason"])) <= 2001


def test_a_body_too_large_for_the_store_is_refused_as_an_invalid_request(records):
    """A body the store's check would refuse is refused by the operation, with its event,
    not by SQLite (``\U0001f600`` is 12 bytes of JSON)."""
    huge = Server(
        about="\U0001f600" * 200,
        behind={f"b{n}": Behind(about="\U0001f600" * 200) for n in range(32)},
    )
    with pytest.raises(ControlError) as refused:
        records.add(OPERATOR, "server", "papers", huge)
    assert (refused.value.kind, "at most 65536 bytes" in refused.value.message) == (
        "invalid_request", True,
    )  # fmt: skip
    assert records.events(limit=1)[0].outcome == "refused"
    assert records.records() == []


def test_a_refusal_bounds_the_name_and_kind_it_was_given_and_logs_them_quoted(records, caplog):
    """A refused change's event keeps its name bounded and an unknown kind as none, and
    its log line quotes the name, so a newline in it forges no other line."""
    caplog.set_level(logging.INFO, logger="sandbox_science.orchestrator.managed")
    forged = "x\nmanaged change: done add server evil 0->1 by alice (app)"
    with pytest.raises(ControlError):
        records.add(MEMBER, "server", forged, Server())
    with pytest.raises(ControlError):
        records.add(OPERATOR, "server", "", Server())
    with pytest.raises(ControlError):
        records.add(OPERATOR, cast(Kind, "bogus"), "x" * 300, Server())
    events = records.events(limit=3)
    assert [(e.kind, e.name, e.outcome) for e in events] == [
        (None, "x" * 200, "refused"),
        ("server", "-", "refused"),
        ("server", forged, "refused"),
    ]
    lines = [record.getMessage() for record in caplog.records]
    assert not any(line.startswith("managed change: done") for line in lines)
    assert any(repr(forged) in line for line in lines)


def test_a_replacing_insert_cannot_rewrite_an_event_or_a_records_revision(records):
    """MC-3, MC-43: ``INSERT OR REPLACE`` deletes the row it replaces without the delete
    trigger, so the inserts' own triggers refuse it."""
    records.add(OPERATOR, "server", "papers", ACCESS)
    records.change(OPERATOR, "server", "papers", Server(), expected=1)
    (first,) = [e.event for e in records.events()][-1:]
    with records.control.write() as tx:
        with pytest.raises(sqlite3.IntegrityError, match="kept as written"):
            tx.sql.execute(
                "INSERT OR REPLACE INTO managed_events(event_id,at,actor,way,operation,kind,"
                "name,before,after,outcome,detail) VALUES(?,'x','{}','cli','add','server',"
                "'forged',0,1,'done','{}')",
                (first,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="one revision at a time"):
            tx.sql.execute(
                "INSERT OR REPLACE INTO managed_records VALUES('server','papers',1,"
                "'interactive','active','{}',NULL,'x')"
            )
    assert records.record("server", "papers").revision == 2
    assert [e.name for e in records.events()] == ["papers", "papers"]


def test_a_status_change_is_in_its_events_detail(records):
    records.add(OPERATOR, "server", "papers", ACCESS)
    records.disable(OPERATOR, "papers", expected=1)
    assert records.events(limit=1)[0].detail["status"] == ["active", "disabled"]


def _pack(tmp_path: Path) -> Path:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "skills/reading/SKILL.md", "---\nname: reading\ndescription: Read a paper.\n---\nBody\n"
        )
    path = tmp_path / "pack.zip"
    path.write_bytes(buffer.getvalue())
    return path


def test_a_servers_headers_are_never_two_in_one_case():
    """Re-check of M2, L-b: header names are one name whatever their case, so a server, and
    the answer control gives the owners, refuse two that differ in case alone: the connector
    would otherwise send both, or one in the other's place."""
    from sandbox_science.contracts.managed_connectors import ConnectorServer

    twice = {"Authorization": "CF_ACCESS_CLIENT_SECRET", "authorization": "TOKEN"}
    with pytest.raises(ValidationError, match="differ only in case"):
        Server(auth="headers", headers=twice)
    with pytest.raises(ValidationError, match="differ only in case"):
        ConnectorServer(headers=twice)
    two = {"X-Id": "PAPERS_ID", "X-Secret": "PAPERS_SECRET"}
    assert Server(auth="headers", headers=two).headers == two
    assert ConnectorServer(headers=two).headers == two
