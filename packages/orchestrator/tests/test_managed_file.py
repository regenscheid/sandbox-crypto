# SPDX-License-Identifier: MIT
"""A declarative file of managed records, its dry run and its apply, and the three ways
of making a change (docs/specs/managed-connectors-and-skills.md, MC-5, MC-8, MC-9, MC-11;
fixtures F2 and F3)."""

from __future__ import annotations

import io
import json
import sqlite3
import threading
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from aiohttp import web

from sandbox_science.orchestrator import cli
from sandbox_science.orchestrator.confinement import server
from sandbox_science.orchestrator.control import ControlError, ControlStore, migrations
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.documents import USER
from sandbox_science.orchestrator.managed import (
    Actor,
    Assignment,
    ManagedRecords,
    Plan,
    Project,
    Server,
    Source,
    apply,
    load,
    plan,
)
from sandbox_science.orchestrator.managed.declared import apply_at_start
from sandbox_science.orchestrator.skills import SkillStore, from_archive, snapshot

from .control_versions import at_version

OPERATOR = Actor(way="cli", name="andy")
ADMIN = Actor(way="app", name="alice", admin=True)
ACCESS = """
[servers.crypto-research-mcp]
url = "https://research-mcp.example/mcp"
revision = "2025-11-25"
auth = "headers"
headers.CF-Access-Client-Id = "CF_ACCESS_CLIENT_ID"
headers.CF-Access-Client-Secret = "CF_ACCESS_CLIENT_SECRET"
provider = "crypto-research-mcp"
credential = "external"
about = "Cryptography research servers"
"""
PAPERS = """
[servers.papers]
url = "https://papers.example/mcp"
auth = "bearer"
headers = { Authorization = "PAPERS_TOKEN" }
scheme = "Bearer"
"""
PROJECT = """
[projects.crypto]
connectors = true
servers = ["crypto-research-mcp"]

[sources.crypto-analysis]
git = "https://git.example/crypto-analysis-skills"
ref = "main"
"""


@pytest.fixture
def records(tmp_path: Path) -> Iterator[ManagedRecords]:
    control = ControlStore(store_path(tmp_path / "state"))
    yield ManagedRecords(control)
    control.close()


def _file(tmp_path: Path, *parts: str, label: str = "atlas-test") -> Path:
    path = tmp_path / f"{label}.toml"
    path.write_text(f'label = "{label}"\n' + "".join(parts))
    return path


def _apply(records: ManagedRecords, path: Path, adopt: frozenset[str] = frozenset()) -> Plan:
    found, digest = load(path)
    return apply(records, found, digest, by="cli:andy", adopt=adopt)


def _actions(made: Plan) -> dict[str, str]:
    return {f"{step.kind}/{step.name}": step.action for step in made.steps}


def test_a_dry_run_changes_nothing_an_apply_adds_and_a_second_changes_nothing(tmp_path, records):
    """F3: a file listing two servers, one applied already."""
    _apply(records, _file(tmp_path, ACCESS))
    path = _file(tmp_path, ACCESS, PAPERS)
    found, digest = load(path)
    before = records.events()
    dry = plan(records, found, digest)
    assert _actions(dry) == {
        "server/crypto-research-mcp": "unchanged",
        "credential/crypto-research-mcp": "unchanged",
        "server/papers": "add",
    }
    assert records.events() == before
    made = apply(records, found, digest, by="cli:andy", expected=dry.digest)
    assert made.applied
    assert _actions(made) == _actions(dry)
    assert records.record("server", "papers").owner == "file:atlas-test"
    again = _apply(records, path)
    assert set(_actions(again).values()) == {"unchanged"}
    assert [e.operation for e in records.events(limit=2)] == ["apply", "apply"]
    assert [r.revision for r in records.records()] == [1, 1, 1]


def test_a_record_the_file_drops_is_removed_and_never_an_interactive_one(tmp_path, records):
    """F3, MC-8: dropping a server removes it at the next apply, shown first by the dry
    run, with its credential and assignments; an interactive record is left alone."""
    records.add(OPERATOR, "server", "mine", Server())
    _apply(records, _file(tmp_path, ACCESS, PAPERS, PROJECT))
    path = _file(tmp_path, PAPERS, "[projects.crypto]\nservers = []\n")
    found, digest = load(path)
    assert _actions(plan(records, found, digest)) == {
        "server/papers": "unchanged",
        "project/crypto": "unchanged",
        "assignment/crypto/crypto-research-mcp": "remove",
        "credential/crypto-research-mcp": "remove",
        "server/crypto-research-mcp": "remove",
        "source/crypto-analysis": "remove",
    }
    apply(records, found, digest, by="cli:andy")
    assert [(r.kind, r.name) for r in records.records()] == [
        ("project", "crypto"),
        ("server", "mine"),
        ("server", "papers"),
    ]


def test_an_apply_is_refused_when_the_records_changed_since_its_dry_run(tmp_path, records):
    path = _file(tmp_path, ACCESS)
    found, digest = load(path)
    dry = plan(records, found, digest)
    records.add(OPERATOR, "server", "other", Server())
    _apply(records, _file(tmp_path, ACCESS, label="other-file"))
    with pytest.raises(ControlError, match="changed since the dry run"):
        apply(records, found, digest, by="cli:andy", expected=dry.digest)
    refused = records.events(limit=1)[0]
    assert (refused.operation, refused.outcome) == ("apply", "refused")


def test_a_name_an_interactive_record_has_is_refused_unless_adopted(tmp_path, records):
    """MC-8: refused naming it and --adopt, with nothing applied; adopted, it is the
    file's."""
    records.add(OPERATOR, "server", "papers", Server())
    path = _file(tmp_path, ACCESS, PAPERS)
    with pytest.raises(ControlError, match="--adopt papers"):
        _apply(records, path)
    assert records.records() == [records.record("server", "papers")]
    made = _apply(records, path, adopt=frozenset({"papers"}))
    assert _actions(made)["server/papers"] == "adopt"
    adopted = records.record("server", "papers")
    assert (adopted.owner, cast(Server, adopted.body).auth) == ("file:atlas-test", "bearer")


def test_an_apply_never_changes_another_files_records(tmp_path, records):
    _apply(records, _file(tmp_path, PAPERS, label="site"))
    with pytest.raises(ControlError, match="owned by file:site"):
        _apply(records, _file(tmp_path, PAPERS))
    assert records.record("server", "papers").owner == "file:site"


def test_a_detached_record_is_diverged_then_gone_and_adopt_takes_it_back(tmp_path, records):
    """MC-8: a later apply reports the detached record as diverged and leaves it alone;
    removed from the app, the apply reports it gone rather than making it again."""
    path = _file(tmp_path, PAPERS)
    _apply(records, path)
    records.detach(ADMIN, "server", "papers", expected=1)
    records.change(ADMIN, "server", "papers", Server(auth="none", about="mine now"), expected=2)
    assert _actions(_apply(records, path)) == {"server/papers": "diverged"}
    assert cast(Server, records.record("server", "papers").body).about == "mine now"
    records.remove(ADMIN, "server", "papers", expected=3)
    assert _actions(_apply(records, path)) == {"server/papers": "gone"}
    assert records.records() == []
    _apply(records, path, adopt=frozenset({"papers"}))
    assert records.record("server", "papers").owner == "file:atlas-test"


def test_a_file_holds_no_credential_value(tmp_path, records):
    """MC-9: a key the form lacks, as a value would be, is refused; a credential file is
    sealed to the registrar's key on the operator's machine, so without a key recorded its
    step is refused, and nothing is applied (test_managed_credentials seals one)."""
    with pytest.raises(ControlError, match="Extra inputs"):
        load(_file(tmp_path, PAPERS, 'value = "test-secret-1"\n'))
    with pytest.raises(ControlError, match="external or read from a file"):
        load(_file(tmp_path, PAPERS, 'credential = "external"\ncredential_file = "a.env"\n'))
    path = _file(tmp_path, PAPERS, 'credential_file = "secure/papers.env"\n')
    found, digest = load(path)
    (refused,) = [step for step in plan(records, found, digest).steps if step.action == "refused"]
    assert (refused.kind, refused.name) == ("credential", "papers")
    assert "not recorded" in (refused.reason or "")
    with pytest.raises(ControlError, match="not recorded"):
        apply(records, found, digest, by="cli:andy")
    assert records.records() == []


def test_a_files_project_names_only_the_files_servers(tmp_path):
    with pytest.raises(ControlError, match="names no server of the file"):
        load(_file(tmp_path, PAPERS, '[projects.crypto]\nservers = ["papers", "other"]\n'))


def test_a_files_pins_name_a_fetched_revision_by_its_full_hash(tmp_path):
    """MC-11: a pin names a fetched revision by its full hash, a commit's or a SHA-256
    (MC-41's tests apply them): a file is applied again and again, so a prefix, which a
    later fetch could match as well, is refused; never the built-in skills'."""
    for revision in ("main", "4089e99415f3", "4089e99415f3" + "0" * 27):
        with pytest.raises(ControlError, match="pins"):
            load(
                _file(tmp_path, f'[projects.crypto]\npins = {{ crypto-analysis = "{revision}" }}\n')
            )
    load(_file(tmp_path, '[projects.crypto]\npins = { crypto-analysis = "' + "a" * 40 + '" }\n'))
    with pytest.raises(ControlError, match="built-in"):
        load(_file(tmp_path, '[projects.crypto]\npins = { builtin = "' + "a" * 40 + '" }\n'))


def test_an_archive_is_named_against_the_files_directory(tmp_path, records):
    _apply(records, _file(tmp_path, '[sources.local]\narchive = "packs/local.zip"\n'))
    origin = cast(Source, records.record("source", "local").body).origin
    assert origin == str(tmp_path.absolute() / "packs/local.zip")


def test_the_three_ways_make_one_record_shape_with_the_same_events_but_the_way(tmp_path):
    """F2: a server added by the app, the CLI and a file reads back the same, with the
    same states and events but their way; the file's is owned by its label and is
    read-only to the app and the CLI until detached."""
    found: dict[str, tuple[object, ...]] = {}
    for way in ("app", "cli", "file"):
        state = tmp_path / way
        if way == "app":
            control = ControlStore(store_path(state))
            ManagedRecords(control).add(
                ADMIN, "server", "papers", Server(url="https://papers.example/mcp")
            )
            control.close()
        elif way == "cli":
            argv = ["managed", "server", "add", "papers", "--state-dir", str(state)]
            assert cli.main([*argv, "--url", "https://papers.example/mcp"]) == 0
        else:
            path = _file(tmp_path, '[servers.papers]\nurl = "https://papers.example/mcp"\n')
            control = ControlStore(store_path(state))
            _apply(ManagedRecords(control), path)
            control.close()
        control = ControlStore(store_path(state))
        records = ManagedRecords(control)
        (record,) = records.records()
        added = records.events(kind="server")[0]
        found[way] = (
            record.model_dump(exclude={"owner", "changed"}),
            (added.operation, added.before, added.after, added.detail),
            added.actor.way,
        )
        if way == "file":
            assert record.owner == "file:atlas-test"
            for actor in (ADMIN, Actor(way="cli", name="andy")):
                with pytest.raises(ControlError, match="detach it first"):
                    records.disable(actor, "papers", expected=1)
            records.detach(ADMIN, "server", "papers", expected=1)
            records.disable(ADMIN, "papers", expected=2)
        control.close()
    assert found["app"][:2] == found["cli"][:2] == found["file"][:2]
    assert [found[way][2] for way in ("app", "cli", "file")] == ["app", "cli", "file"]


def test_control_applies_its_file_at_start_and_a_refusal_lets_it_start(tmp_path, caplog):
    """MC-50: control's apply at each start; nothing reads the records yet, so a refused
    file is logged and control goes on."""
    state = tmp_path / "state"
    path = _file(tmp_path, ACCESS, label="site")
    made = apply_at_start(state, path)
    assert made is not None
    assert made.applied
    assert apply_at_start(state, path) is not None
    control = ControlStore(store_path(state))
    records = ManagedRecords(control)
    assert {r.owner for r in records.records()} == {"file:site"}
    records.detach(Actor(way="cli", name="andy"), "server", "crypto-research-mcp", expected=1)
    records.add(Actor(way="cli", name="andy"), "project", "crypto", Project())
    control.close()
    other = _file(tmp_path, "[projects.crypto]\n", label="site")
    assert apply_at_start(state, other) is None
    (refusal,) = [r for r in caplog.records if "was not applied" in r.getMessage()]
    assert refusal.levelname == "ERROR"  # loud: the connectors follow the records as they stand
    assert "loses its connector" in refusal.getMessage()
    assert json.dumps([r.message for r in caplog.records])


def test_a_file_takes_the_sources_the_store_migration_made_of_its_imports(tmp_path):
    """MC-50: a store at version 99 whose imports ``up`` made upgrades, and ``up`` then
    applies the file ``launcher`` naming the same pack; the migration's record is the
    file's to take, but not once something else changed it."""
    path = store_path(tmp_path / "state")
    with at_version(99):
        older = ControlStore(path)
        for name in ("ss", "other"):
            SkillStore(older).add(name, snapshot(from_archive(_pack(tmp_path))), USER)
        older.close()
    control = ControlStore(path)
    records = ManagedRecords(control)
    try:
        records.change(
            OPERATOR, "source", "other", Source(kind="git", origin="https://git.example/o"),
            expected=1,
        )  # fmt: skip
        launcher = _file(
            tmp_path, ACCESS, '[sources.ss]\ngit = "https://git.example/ss.git"\n',
            label="launcher",
        )  # fmt: skip
        made = _apply(records, launcher)
        step = {f"{s.kind}/{s.name}": s for s in made.steps}["source/ss"]
        assert (step.action, step.reason) == ("adopt", "made by the control store's migration")
        taken = records.record("source", "ss")
        assert (taken.owner, cast(Source, taken.body).origin) == (
            "file:launcher", "https://git.example/ss.git",
        )  # fmt: skip
        assert records.record("server", "crypto-research-mcp").owner == "file:launcher"
        assert set(_actions(_apply(records, launcher)).values()) == {"unchanged"}
        other = _file(tmp_path, '[sources.other]\ngit = "https://git.example/o"\n', label="x")
        with pytest.raises(ControlError, match="--adopt other"):
            _apply(records, other)
    finally:
        control.close()


def test_only_the_generated_files_take_a_migrated_record_they_would_change(tmp_path):
    """MC-50: a pack the owner imported before the upgrade is a migrated record too, so a
    file of another label that would change it must adopt it, and is told so; the
    launcher's and the site's files, written from the same configuration, take it."""
    path = store_path(tmp_path / "state")
    with at_version(99):
        older = ControlStore(path)
        SkillStore(older).add("ss", snapshot(from_archive(_pack(tmp_path))), USER)
        older.close()
    control = ControlStore(path)
    records = ManagedRecords(control)
    try:
        elsewhere = '[sources.ss]\ngit = "https://git.example/elsewhere.git"\n'
        found, digest = load(_file(tmp_path, elsewhere, label="mine"))
        (step,) = plan(records, found, digest).steps
        assert (step.action, step.reason) == (
            "refused", "an interactive record has this name: --adopt ss to take it",
        )  # fmt: skip
        assert records.record("source", "ss").owner == "interactive"
        site = _apply(records, _file(tmp_path, elsewhere, label="site"))
        assert _actions(site) == {"source/ss": "adopt"}
        assert records.record("source", "ss").owner == "file:site"
    finally:
        control.close()


def test_the_dry_run_refuses_what_the_apply_would_and_changes_nothing(tmp_path, records):
    """The dry run makes the steps in a transaction it rolls back, so the operations'
    checks refuse there as in the apply: a credential whose keys no longer match its
    detached server, and a dropped server whose assignment another owner holds."""
    first = (
        '[servers.papers]\nauth = "headers"\nprovider = "papers-access"\n'
        'credential = "external"\nheaders.X-A = "A"\n'
    )
    _apply(records, _file(tmp_path, first, PAPERS.replace("papers", "notes")))
    records.detach(OPERATOR, "server", "papers", expected=1)
    records.add(OPERATOR, "project", "crypto", Project())
    records.add(OPERATOR, "assignment", "crypto/notes", Assignment())
    before = records.events()
    found, digest = load(_file(tmp_path, first.replace('"A"', '"B"').replace("X-A", "X-B")))
    dry = plan(records, found, digest)
    refused = {f"{s.kind}/{s.name}": s.reason for s in dry.steps if s.action == "refused"}
    assert set(refused) == {"credential/papers", "server/notes"}
    assert "credential holds ('A',)" in (refused["credential/papers"] or "")
    assert "assignment crypto/notes is not the file's" in (refused["server/notes"] or "")
    assert records.events() == before
    with pytest.raises(ControlError, match="cannot be applied"):
        apply(records, found, digest, by="cli:andy", expected=dry.digest)
    assert records.record("server", "notes").status == "active"


def test_adopting_a_disabled_server_keeps_it_disabled_and_says_so(tmp_path, records):
    records.add(OPERATOR, "server", "papers", Server())
    records.disable(OPERATOR, "papers", expected=1)
    path = _file(tmp_path, "[servers.papers]\n")
    found, digest = load(path)
    (step,) = plan(records, found, digest, frozenset({"papers"})).steps
    assert (step.action, "stays disabled" in (step.reason or "")) == ("adopt", True)
    _apply(records, path, adopt=frozenset({"papers"}))
    adopted = records.record("server", "papers")
    assert (adopted.owner, adopted.status) == ("file:atlas-test", "disabled")


def test_a_file_naming_a_credential_in_a_url_is_refused_without_saying_it_again(tmp_path):
    secret = "ghp_test-secret-0123456789"
    path = _file(
        tmp_path, f'[sources.ss]\ngit = "https://x-access-token:{secret}@github.com/o/r"\n'
    )
    with pytest.raises(ControlError, match="user name or password") as refused:
        load(path)
    assert secret not in refused.value.message


def test_control_logs_a_file_the_store_would_refuse_and_starts(tmp_path, caplog):
    """A body over the store's bound is refused as a request, never an exception of
    SQLite's that would stop control at its start."""
    behind = "".join(
        f'[servers.papers.behind.b{n}]\nabout = "{chr(0x1F600) * 200}"\n' for n in range(32)
    )
    path = _file(tmp_path, f'[servers.papers]\nabout = "{chr(0x1F600) * 200}"\n', behind)
    assert apply_at_start(tmp_path / "state", path) is None
    assert "at most 65536 bytes" in caplog.text


def test_control_main_applies_its_managed_file_before_it_serves(tmp_path, monkeypatch):
    """MC-50: ``sandbox-science-control --settings`` applies ``managed_file`` at its start."""
    served: list[object] = []
    monkeypatch.setattr(web, "run_app", lambda app, **_: served.append(app))
    monkeypatch.setattr(server, "configure_logging", lambda *_: None)
    for name in ("worker.token", "runtime.token"):
        (tmp_path / name).write_text("test-secret-token\n")
        (tmp_path / name).chmod(0o600)
    settings = {
        "state_dir": str(tmp_path / "state"),
        "worker": "http://127.0.0.1:9",
        "worker_token_file": str(tmp_path / "worker.token"),
        "runtime_token_file": str(tmp_path / "runtime.token"),
        "generation": "runtime-test",
        "projects": ["crypto"],
        "main": "main",
        "image_revision": "a" * 40,
        "managed_file": str(_file(tmp_path, PAPERS, label="site")),
    }
    (tmp_path / "control.json").write_text(json.dumps(settings))
    monkeypatch.setattr(
        "sys.argv", ["sandbox-science-control", "--settings", str(tmp_path / "control.json")]
    )
    server.main()
    assert len(served) == 1
    control = ControlStore(store_path(tmp_path / "state"))
    try:
        assert ManagedRecords(control).record("server", "papers").owner == "file:site"
    finally:
        control.close()


def test_control_main_waits_for_its_store_before_it_applies_its_file(tmp_path, monkeypatch):
    """At an upgrade the workspace may be migrating the store when control starts: control
    waits for it first, so that its file is not skipped for a held store."""
    order: list[str] = []
    monkeypatch.setattr(server, "wait_for_store", lambda state_dir: order.append("wait"))
    monkeypatch.setattr(server, "apply_at_start", lambda *_: order.append("apply"))
    monkeypatch.setattr(web, "run_app", lambda app, **_: order.append("serve"))
    monkeypatch.setattr(server, "configure_logging", lambda *_: None)
    for name in ("worker.token", "runtime.token"):
        (tmp_path / name).write_text("test-secret-token\n")
        (tmp_path / name).chmod(0o600)
    settings = {
        "state_dir": str(tmp_path / "state"),
        "worker": "http://127.0.0.1:9",
        "worker_token_file": str(tmp_path / "worker.token"),
        "runtime_token_file": str(tmp_path / "runtime.token"),
        "generation": "runtime-test",
        "projects": ["crypto"],
        "main": "main",
        "image_revision": "a" * 40,
        "managed_file": str(_file(tmp_path, PAPERS, label="site")),
    }
    (tmp_path / "control.json").write_text(json.dumps(settings))
    monkeypatch.setattr(
        "sys.argv", ["sandbox-science-control", "--settings", str(tmp_path / "control.json")]
    )
    server.main()
    assert order == ["wait", "apply", "serve"]


def _held_store(state: Path) -> sqlite3.Connection:
    """The store, made, with another connection holding its write lock, as another
    process's migration holds it; the caller commits and closes it."""
    made = ControlStore(store_path(state))
    made.initialize()
    made.close()
    holder = sqlite3.connect(store_path(state), isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    return holder


def _release(holder: sqlite3.Connection) -> None:
    holder.execute("COMMIT")
    holder.close()


def test_control_waits_for_a_store_another_process_holds_then_applies_its_file(tmp_path, caplog):
    state = tmp_path / "state"
    holder = _held_store(state)
    release = threading.Timer(1.0, _release, (holder,))
    release.start()
    started = time.monotonic()
    server.wait_for_store(state, 60, timeout=0.2)
    release.join()
    assert time.monotonic() - started >= 0.9
    assert "is held by another process" in caplog.text
    made = apply_at_start(state, _file(tmp_path, PAPERS, label="site"))
    assert made is not None
    assert made.applied


def test_a_store_still_held_is_logged_and_left_to_its_next_use(tmp_path, caplog):
    """A store held past the patience is logged, not raised: the managed file's apply and
    control's own opens meet it next, each as it always has."""
    state = tmp_path / "state"
    holder = _held_store(state)
    started = time.monotonic()
    try:
        server.wait_for_store(state, 0.5, timeout=0.2)
        assert time.monotonic() - started >= 0.5
    finally:
        _release(holder)
    (line,) = [r for r in caplog.records if "did not open at the start" in r.getMessage()]
    assert line.levelname == "ERROR"
    assert "held the control store" in line.getMessage()
    made = apply_at_start(state, _file(tmp_path, PAPERS, label="site"))
    assert made is not None
    assert made.applied


def test_a_store_that_fails_to_open_is_logged_and_control_goes_on(tmp_path, caplog, monkeypatch):
    """A migration SQLite refuses (a full disk) is logged, as the managed file's apply logs
    it, rather than ending control before it listens."""

    def full(db: sqlite3.Connection, path: Path) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(migrations, "migrate", full)
    server.wait_for_store(tmp_path / "state", 60, timeout=0.2)
    (line,) = [r for r in caplog.records if "did not open at the start" in r.getMessage()]
    assert line.levelname == "ERROR"
    assert "database or disk is full" in line.getMessage()


def _pack(tmp_path: Path) -> Path:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "skills/reading/SKILL.md", "---\nname: reading\ndescription: Read a paper.\n---\nBody\n"
        )
    path = tmp_path / "pack.zip"
    path.write_bytes(buffer.getvalue())
    return path


def test_a_files_record_that_no_longer_reads_is_mended_by_its_apply_or_detached(tmp_path, records):
    """Re-check of M2, N1: the file's next apply writes its record over one that no longer
    parses, rather than finding it unchanged or refusing the whole apply; the operator may
    detach such a record of a file's, to remove or change it."""
    from .managed_support import unparsed

    path = _file(tmp_path, ACCESS, PAPERS)
    _apply(records, path)
    broken = json.dumps({"auth": "headers", "headers": {"CF-Access-Client-Id": "cf_id"}})
    unparsed(tmp_path / "state", "server", "crypto-research-mcp", broken)
    assert records.record("server", "crypto-research-mcp").state == "unreadable"
    made = _apply(records, path)
    assert _actions(made)["server/crypto-research-mcp"] == "change"
    assert _actions(made)["server/papers"] == "unchanged"
    mended = records.record("server", "crypto-research-mcp")
    assert (mended.state, mended.revision) == ("unknown", 2)  # served as control finds it
    unparsed(tmp_path / "state", "server", "papers", json.dumps({"auth": "sideways"}))
    detached = records.detach(OPERATOR, "server", "papers", expected=1)
    assert (detached.owner, detached.detached_from) == ("interactive", "atlas-test")
    records.remove(OPERATOR, "server", "papers", expected=2)
    assert [r.name for r in records.records("server")] == ["crypto-research-mcp"]
