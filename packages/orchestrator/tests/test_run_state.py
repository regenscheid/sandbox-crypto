# SPDX-License-Identifier: MIT
"""The run service's records in the control store (run-service spec RS-4, RS-5, RS-13)."""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sandbox_science.orchestrator import cli
from sandbox_science.orchestrator.control import ControlError, migrations, store_path
from sandbox_science.orchestrator.projects import ProjectStore, run_name
from sandbox_science.orchestrator.runstate import ChatMessage, RunState
from sandbox_science.testing import FakeClock

from .control_versions import at_version, before


def store(tmp_path: Path, clock: FakeClock | None = None) -> tuple[ProjectStore, RunState]:
    projects = ProjectStore(tmp_path)
    projects.create("p", "minimal", "sha256:" + "a" * 64)
    projects.open_session("p", "s", dedicated=False)
    if clock is None:
        return projects, RunState(projects.control)
    return projects, RunState(projects.control, clock=clock)


def test_a_message_is_queued_once_and_marked_delivered(tmp_path: Path) -> None:
    projects, state = store(tmp_path)
    first = state.post("p", "s", "m-1", "What is $x$?", author="user")
    assert isinstance(first, ChatMessage)  # no question waits for an answer
    assert state.post("p", "s", "m-1", "What is $x$?", author="user") == first
    with pytest.raises(ControlError) as conflict:
        state.post("p", "s", "m-1", "Something else", author="user")
    assert conflict.value.kind == "conflict"
    second = state.post("p", "s", "m-2", "And $y$?", author="user")
    assert [m.message_id for m in state.messages("p", "s", state="queued")] == ["m-1", "m-2"]
    assert state.messages("p", "s", after=first.number) == [second]
    state.deliver("p", "s", ["m-1"], "20261014T000000000000Z-run-1")
    (delivered, queued) = state.messages("p", "s")
    assert (delivered.state, delivered.run) == ("delivered", "20261014T000000000000Z-run-1")
    assert queued.state == "queued"
    projects.close()


@pytest.mark.parametrize("text", ["", "   ", "x" * 65537])
def test_a_blank_or_long_message_is_refused(tmp_path: Path, text: str) -> None:
    projects, state = store(tmp_path)
    with pytest.raises(ControlError) as refused:
        state.post("p", "s", "m-1", text, author="user")
    assert refused.value.kind == "invalid_request"
    projects.close()


def test_a_message_to_an_unknown_session_is_not_found(tmp_path: Path) -> None:
    projects, state = store(tmp_path)
    with pytest.raises(ControlError) as missing:
        state.post("p", "other", "m-1", "Hello", author="user")
    assert missing.value.kind == "not_found"
    projects.close()


def test_one_run_holds_a_session_until_its_lease_expires(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 10, 14, tzinfo=UTC))
    projects, state = store(tmp_path, clock)
    state.acquire("p", "s", "run-a", "holder-a")
    with pytest.raises(ControlError) as busy:
        state.acquire("p", "s", "run-b", "holder-b")
    assert (busy.value.kind, busy.value.details) == ("busy", {"run": "run-a"})
    lease = state.lease("p", "s")
    assert lease is not None
    assert lease.run == "run-a"
    clock.advance(59)
    state.renew("p", "s", "holder-a")
    clock.advance(59)
    with pytest.raises(ControlError):
        state.acquire("p", "s", "run-b", "holder-b")
    clock.advance(1)  # 60 s without a renewal: the holder died
    assert state.lease("p", "s") is None
    state.acquire("p", "s", "run-b", "holder-b")
    with pytest.raises(ControlError) as lost:
        state.renew("p", "s", "holder-a")
    assert lost.value.kind == "conflict"
    state.release("p", "s", "holder-a")  # not its lease any more: nothing happens
    assert state.lease("p", "s") is not None
    state.release("p", "s", "holder-b")
    assert state.lease("p", "s") is None
    projects.close()


def test_events_are_numbered_and_never_changed(tmp_path: Path) -> None:
    projects, state = store(tmp_path)
    assert state.append("p", "s", "run-1", "started", {"run_id": "run-1"}) == 1
    assert state.append("p", "s", "run-1", "model", {"turn": 1}) == 2
    assert state.append("p", "s", "run-2", "model", {"turn": 1}) == 1
    assert [e.seq for e in state.events("p", "s", "run-1", after=1)] == [2]
    assert not state.ended("p", "s", "run-1")
    state.append("p", "s", "run-1", "stopped", {"stopped": "answered"})
    assert state.ended("p", "s", "run-1")
    with pytest.raises(ControlError):
        state.append("p", "s", "run-1", "model", {"text": "x" * 70000})
    projects.close()
    with sqlite3.connect(store_path(tmp_path)) as db:
        for statement in ("UPDATE run_events SET data = '{}'", "DELETE FROM run_events"):
            with pytest.raises(sqlite3.IntegrityError, match="written once"):
                db.execute(statement)


def test_a_run_offers_delivers_and_writes_only_while_it_holds_the_session(
    tmp_path: Path,
) -> None:
    projects, state = store(tmp_path)
    state.post("p", "s", "m-1", "Hello.", author="user")
    for refused in (
        lambda: state.offer("p", "s", ["m-1"], "run-a"),
        lambda: state.deliver("p", "s", ["m-1"], "run-a", holding=True),
        lambda: state.append("p", "s", "run-a", "model", {"turn": 1}, holding=True),
    ):
        with pytest.raises(ControlError) as lost:
            refused()
        assert lost.value.kind == "conflict"
    assert not state.known("p", "s", "run-a")
    state.acquire("p", "s", "run-a", "holder-a")
    assert state.known("p", "s", "run-a")
    assert state.messages("p", "s")[0].offered is None
    state.offer("p", "s", ["m-1"], "run-a")
    # The run that saw it, named even while it is still queued, or once it is held.
    assert state.messages("p", "s")[0].offered == "run-a"
    assert state.append("p", "s", "run-a", "model", {"turn": 1}, holding=True) == 1
    state.deliver("p", "s", ["m-1"], "run-a", holding=True)
    assert [m.state for m in state.messages("p", "s")] == ["delivered"]
    state.release("p", "s", "holder-a")
    assert state.known("p", "s", "run-a")  # its events remain
    projects.close()


def test_held_and_refused_messages(tmp_path: Path) -> None:
    projects, state = store(tmp_path)
    for number in (1, 2, 3):
        state.post("p", "s", f"m-{number}", f"Message {number}.", author="user")
    state.hold("p", "s", ["m-1"])
    state.refuse("p", "s", ["m-2"], "budget")
    assert state.waiting() == [("p", "s")]
    assert [(m.state, m.reason) for m in state.messages("p", "s")] == [
        ("held", None),
        ("refused", "budget"),
        ("queued", None),
    ]
    assert state.resume("p", "s") == 1
    assert [m.message_id for m in state.messages("p", "s", state="queued")] == ["m-1", "m-3"]
    projects.close()


def test_a_projects_daily_cost_limit_is_an_optional_setting(tmp_path: Path) -> None:
    projects, state = store(tmp_path)
    now = datetime.now(UTC)
    assert state.cost_limit("p") is None  # none by default: nothing is kept
    assert not state.over_cost_limit("p", now)
    state.set_cost_limit("p", 2.5)
    assert state.cost_limit("p") == 2.5
    assert not state.over_cost_limit("p", now)  # the gateway priced nothing yet
    run = run_name(now, "priced")
    state.append("p", "s", run, "assistant", {"usage": {"input_tokens": 9, "cost": 2.5}})
    assert state.over_cost_limit("p", now)
    assert not state.over_cost_limit("p", now + timedelta(hours=25))  # out of the window
    state.set_cost_limit("p", None)
    assert (state.cost_limit("p"), state.over_cost_limit("p", now)) == (None, False)
    for wrong in (-1.0, 2e9):
        with pytest.raises(ControlError):
            state.set_cost_limit("p", wrong)
    with pytest.raises(ControlError):
        state.set_cost_limit("nope", 1)
    projects.close()


def test_dead_leases_and_the_services_heartbeat(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 10, 14, tzinfo=UTC))
    projects, state = store(tmp_path, clock)
    state.acquire("p", "s", "run-a", "holder-a")
    state.beat("service")
    assert state.dead() == []
    assert state.service_running()
    clock.advance(60)
    assert [lease.run for lease in state.dead()] == ["run-a"]
    assert not state.service_running()
    projects.close()


def test_the_cli_shows_sets_and_removes_the_cost_limit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store(tmp_path)[0].close()
    argv = ["project", "budget", "--state-dir", str(tmp_path), "--project", "p"]
    assert cli.main(argv) == 0
    assert capsys.readouterr().out == (
        "project p: no local cost limit (LiteLLM's budget enforces spending), in the "
        "gateway's currency; notices at: none; recorded cost: 0.00\n"
    )
    assert cli.main([*argv, "--daily-cost-limit", "12.5", "--notify-at", "5,50"]) == 0
    assert capsys.readouterr().out == (
        "project p: a local daily cost limit of 12.5, in the gateway's currency; "
        "notices at: 5, 50; recorded cost: 0.00\n"
    )
    assert cli.main([*argv, "--no-cost-limit", "--no-notify"]) == 0
    assert capsys.readouterr().out.startswith("project p: no local cost limit")
    assert cli.main([*argv, "--notify-at", "x"]) == 2
    assert "--notify-at takes amounts" in capsys.readouterr().err
    assert cli.main([*argv, "--daily-cost-limit", "-1"]) == 1
    assert "a daily cost limit is 0 to" in capsys.readouterr().err


def test_a_version_35_store_drops_its_token_budgets(tmp_path: Path) -> None:
    """The token budgets go with their table; the cost limits start empty: none is kept."""
    path = store_path(tmp_path)
    with at_version(35):
        projects = ProjectStore(tmp_path)
        projects.create("p", "minimal", "sha256:" + "a" * 64)
        projects.close()
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO project_budgets VALUES ('p', 5000, '2026-10-15T00:00:00+00:00')")
    migrated = ProjectStore(tmp_path)
    try:
        assert RunState(migrated.control).cost_limit("p") is None
    finally:
        migrated.close()
    with sqlite3.connect(path) as db:
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master")}
        assert db.execute("PRAGMA user_version").fetchone() == (migrations.VERSION,)
    assert "project_budgets" not in tables
    assert "project_cost_limits" in tables


def test_a_version_39_stores_reviewer_and_watcher_calls_get_no_cost(tmp_path: Path) -> None:
    """Version 40 keeps each reviewer and watcher call's cost (lab 40, B5); the calls made
    before it have none, and the project's cost counts nothing for them."""
    path = store_path(tmp_path)
    with at_version(39):
        projects = ProjectStore(tmp_path)
        projects.create("p", "minimal", "sha256:" + "a" * 64)
        projects.close()
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO review_calls(project,review_id,created,estimated_tokens) "
            "VALUES ('p','rev-1',1000,100)"
        )
        db.execute("INSERT INTO job_watcher_calls(project,requested_at) VALUES ('p',1000)")
    migrated = ProjectStore(tmp_path)
    try:
        assert RunState(migrated).model_cost("p") is None
    finally:
        migrated.close()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (migrations.VERSION,)
        assert db.execute("SELECT cost FROM review_calls").fetchall() == [(None,)]
        assert db.execute("SELECT cost FROM job_watcher_calls").fetchall() == [(None,)]
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE job_watcher_calls SET cost=-1")


def test_older_stores_role_calls_get_no_cost_source(tmp_path: Path) -> None:
    """Version 53 keeps where each reviewer, job watcher and import pass call's cost came
    from (lab 43, B2); the calls made before it have none, and their costs still count."""
    path = store_path(tmp_path)
    with at_version(before(migrations._cost_sources)):
        projects = ProjectStore(tmp_path)
        projects.create("p", "minimal", "sha256:" + "a" * 64)
        projects.close()
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO review_calls(project,review_id,created,estimated_tokens,cost) "
            "VALUES ('p','rev-1',1000,100,0.25)"
        )
        db.execute("INSERT INTO job_watcher_calls(project,requested_at) VALUES ('p',1000)")
        db.execute(
            "INSERT INTO skill_metadata_calls(project,created,snapshot,model,cost) "
            "VALUES ('p',1000,'s','m',0.5)"
        )
    migrated = ProjectStore(tmp_path)
    try:
        state = RunState(migrated)
        assert state.model_costs("p") == {"reviewer": 0.25, "metadata": 0.5}
        assert state.model_info_cost("p") is None
    finally:
        migrated.close()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (migrations.VERSION,)
        for table in ROLE_TABLES:
            assert db.execute(f"SELECT cost_source FROM {table}").fetchall() == [(None,)]
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE job_watcher_calls SET cost_source='estimated'")


ROLE_TABLES = ("review_calls", "job_watcher_calls", "skill_metadata_calls")
UNPRICED_CALL = {
    "review_calls": "INSERT INTO review_calls(project,review_id,created,estimated_tokens,"
    "input_tokens,output_tokens) VALUES ('p','rev-2',?,100,10,2)",
    "job_watcher_calls": "INSERT INTO job_watcher_calls(project,requested_at,input_tokens,"
    "output_tokens) VALUES ('p',?,10,2)",
    "skill_metadata_calls": "INSERT INTO skill_metadata_calls(project,created,snapshot,model,"
    "input_tokens,output_tokens) VALUES ('p',?,'s','m',10,2)",
}


def test_each_roles_unpriced_calls_count_and_model_info_costs_are_told_apart(
    tmp_path: Path,
) -> None:
    """Unpriced auxiliary calls remain visible without claiming the local cap was hit;
    the part priced from gateway model information remains distinct."""
    projects, state = store(tmp_path)
    now = datetime.now(UTC)
    hour_ago = now - timedelta(hours=1)
    try:
        name = run_name(now, "r-main")
        state.append("p", "s", name, "started", {"role": "main"})
        usage = {"input_tokens": 5, "output_tokens": 1, "cost": 0.5, "cost_source": "model_info"}
        state.append("p", "s", name, "assistant", {"turn": 1, "usage": usage})
        with state.control.write() as tx:
            tx.sql.execute(
                "INSERT INTO review_calls(project,review_id,created,estimated_tokens,"
                "input_tokens,output_tokens,cost,cost_source) "
                "VALUES ('p','rev-1',?,100,10,2,0.25,'model_info')",
                (now.timestamp(),),
            )
            tx.sql.execute(
                "INSERT INTO job_watcher_calls(project,requested_at,input_tokens,output_tokens,"
                "cost,cost_source) VALUES ('p',?,10,2,0.125,'gateway')",
                (now.timestamp(),),
            )
        assert state.model_cost("p") == 0.875
        assert state.model_info_cost("p") == 0.75
        assert state.model_info_cost("p", now + timedelta(hours=1)) is None
        state.set_cost_limit("p", 100)
        assert (state.unpriced_calls("p", hour_ago), state.over_cost_limit("p", now)) == (0, False)
        for table in ROLE_TABLES:
            with state.control.write() as tx:
                tx.sql.execute(UNPRICED_CALL[table], (now.timestamp(),))
            assert (state.unpriced_calls("p", hour_ago), state.over_cost_limit("p", now)) == (
                1,
                False,
            ), table
            # Out of the window, it no longer counts.
            assert state.unpriced_calls("p", now + timedelta(hours=1)) == 0
            with state.control.write() as tx:
                tx.sql.execute(f"DELETE FROM {table} WHERE cost IS NULL")
            assert not state.over_cost_limit("p", now)
    finally:
        projects.close()


def test_repeated_unknown_cost_warning_is_coalesced(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    projects, state = store(tmp_path)
    now = datetime.now(UTC)
    try:
        state.set_cost_limit("p", 100)
        with state.control.write() as tx:
            tx.sql.execute(UNPRICED_CALL["review_calls"], (now.timestamp(),))
        with caplog.at_level(logging.WARNING):
            for _ in range(120):
                assert state.cost_gate("p", now) == (100, False)
        warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 2
        assert "after 100 cost-gate checks" in warnings[1]
    finally:
        projects.close()


def test_an_unsaved_runs_cost_is_its_started_roles(tmp_path: Path) -> None:
    """A run without a record counts by the role its ``started`` event names (lab 40,
    B5): a delegated run that died is no main run's spending."""
    projects, state = store(tmp_path)
    try:
        now = datetime.now(UTC)
        for run, role, cost in (("r-main", "main", 0.5), ("r-child", "delegated", 0.25)):
            name = run_name(now, run)
            state.append("p", "s", name, "started", {"role": role})
            usage = {"model": "m", "input_tokens": 1, "output_tokens": 1, "cost": cost}
            state.append("p", "s", name, "assistant", {"turn": 1, "usage": usage})
        assert state.model_costs("p") == {"main": 0.5, "delegated": 0.25}
        assert list(state.model_costs("p")) == ["main", "delegated"]
        assert state.model_cost("p") == 0.75
        assert state.model_costs("p", now + timedelta(hours=1)) == {}
    finally:
        projects.close()


def test_a_store_from_before_model_profile_events_keeps_its_events_and_takes_them(
    tmp_path: Path,
) -> None:
    """Version 93: the run events table is made again with ``model_profile`` among its
    kinds (R13), its other rows, indexes and triggers as they were; an older model
    profile row, a notice with that source, takes the new kind."""
    path = store_path(tmp_path)

    def attached(db: sqlite3.Connection) -> list[tuple[str, str]]:
        return sorted(
            db.execute(
                "SELECT type,name FROM sqlite_master WHERE tbl_name='run_events' "
                "AND type IN ('index','trigger')"
            ).fetchall()
        )

    with at_version(before(migrations._model_profile_events)):
        projects, state = store(tmp_path)
        state.append("p", "s", "r", "started", {"run_id": "r"})
        state.append("p", "s", "r", "notice", {"source": "model_profile", "kind": "main"})
        state.append("p", "s", "r", "notice", {"source": "jobs", "ids": ["j1"]})
        projects.close()
        with sqlite3.connect(path) as db:
            kept = attached(db)
            views = db.execute("SELECT name FROM sqlite_master WHERE type='view'").fetchall()
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    "INSERT INTO run_events VALUES ('p','s','r',4,'2026-11-27T00:00:00+00:00',"
                    "'model_profile','{}')"
                )
    migrated = ProjectStore(tmp_path)
    try:
        state = RunState(migrated.control)
        state.append("p", "s", "r", "model_profile", {"source": "model_profile", "kind": "main"})
        assert [e.kind for e in state.events("p", "s", "r")] == [
            "started",
            "model_profile",
            "notice",
            "model_profile",
        ]
    finally:
        migrated.close()
    with sqlite3.connect(path) as db:
        assert attached(db) == kept
        assert db.execute("SELECT name FROM sqlite_master WHERE type='view'").fetchall() == views
        # Its rows are still never changed.
        with pytest.raises(sqlite3.DatabaseError):
            db.execute("UPDATE run_events SET at='x'")


def test_a_track_grant_is_written_only_for_a_newer_version(tmp_path: Path) -> None:
    """A task's track is granted again only at a newer version of its plan: a writer that
    read the plan before a later revision, a running task's fence or its parent's
    revision, never writes the older grant over the newer (the review of K4)."""
    from sandbox_science.orchestrator.delegation.records import Delegation, DelegationRecords

    projects, _ = store(tmp_path)
    try:
        records = DelegationRecords(projects.control)
        records.start(
            "p",
            "s",
            Delegation.model_validate(
                {
                    "delegation_id": "dlg-" + "0" * 24,
                    "parent": "20261128T100000000000Z-root",
                    "run": "20261128T100001000000Z-child",
                    "kind": "task",
                    "brief": {
                        "task": "Tabulate.",
                        "track": {"plan": {"plan_id": "plan-1", "version": 1}, "track_id": "t"},
                    },
                    "started_at": "2026-11-28T10:00:01+00:00",
                }
            ),
        )
        delegation = "dlg-" + "0" * 24
        records.grant_track("p", "s", delegation, ("plan-1", 3), "t")
        records.grant_track("p", "s", delegation, ("plan-1", 2), "t")  # read before v3
        assert records.track_grant("p", "s", delegation) == ("plan-1", 3, "t")
        records.grant_track("p", "s", delegation, ("plan-1", 3), "t")  # the same again
        assert records.track_grant("p", "s", delegation) == ("plan-1", 3, "t")
        with projects.control.read() as tx:
            (count,) = tx.sql.execute("SELECT count(*) FROM delegation_track_grants").fetchone()
        assert count == 1
        records.grant_track("p", "s", delegation, ("plan-1", 4), "t")
        assert records.track_grant("p", "s", delegation) == ("plan-1", 4, "t")
    finally:
        projects.close()


def test_a_track_grant_is_written_once(tmp_path: Path) -> None:
    """Version 94: a task's track grants are kept, the latest the one its runs take."""
    path = store_path(tmp_path)
    projects, _ = store(tmp_path)
    projects.close()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (migrations.VERSION,)
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("INSERT INTO delegation_track_grants VALUES ('dlg-1',1,'plan-1',2,'t','now')")
        for statement in (
            "UPDATE delegation_track_grants SET version=3",
            "DELETE FROM delegation_track_grants",
        ):
            with pytest.raises(sqlite3.DatabaseError, match="written once"):
                db.execute(statement)


def test_a_delegation_moves_to_another_tree_only_by_its_hand_over(tmp_path: Path) -> None:
    """Version 96: a delegation's parent, and its research work's root and parent, change
    only as the delegation's latest hand-over names them, which a later main run's
    take-over writes in the same transaction (PD-46); a hand-over is kept as written."""
    from sandbox_science.orchestrator.delegation.records import (
        Delegation,
        DelegationRecords,
        Ending,
    )

    first, task, second = (
        "20261128T100000000000Z-first",
        "20261128T100001000000Z-task",
        "20261128T110000000000Z-second",
    )
    path = store_path(tmp_path)
    projects, _ = store(tmp_path)
    delegation = "dlg-" + "1" * 24
    try:
        records = DelegationRecords(projects.control)
        records.start(
            "p",
            "s",
            Delegation(
                delegation_id=delegation,
                parent=first,
                run=task,
                kind="task",
                brief={"task": "Tabulate."},
                started_at=datetime(2026, 11, 28, 10, tzinfo=UTC),
            ),
        )
        records.end(
            "p",
            "s",
            delegation,
            Ending("returned", "answered", result={"status": "complete", "summary": "Done."}),
        )
        records.accept("p", "s", delegation, by=first, reason="parent")
    finally:
        projects.close()
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("INSERT OR REPLACE INTO research_sessions VALUES ('p','s',?,2)", (second,))
        db.execute(
            "INSERT INTO research_work VALUES ('p','s',?,?,?,?,'delegated',NULL,'completed',NULL)",
            (task, first, first, task),
        )
        moved = "UPDATE delegations SET parent=? WHERE delegation_id=?"
        rerooted = "UPDATE research_work SET root=?, parent=? WHERE work=?"
        with pytest.raises(sqlite3.DatabaseError, match="written once"):
            db.execute(moved, (second, delegation))
        with pytest.raises(sqlite3.DatabaseError, match="only by a hand-over"):
            db.execute(rerooted, (second, second, task))
        db.execute(
            "INSERT INTO delegation_handovers VALUES (?,1,'p','s',1,?,?,?,?,?,?,?)",
            (delegation, first, first, second, second, task, second, "2026-11-28T11:00:00+00:00"),
        )
        db.execute(moved, (second, delegation))
        db.execute(rerooted, (second, second, task))
        assert db.execute(
            "SELECT parent FROM delegations WHERE delegation_id=?", (delegation,)
        ).fetchone() == (second,)
        # Not back again without a hand-over that says so.
        with pytest.raises(sqlite3.DatabaseError, match="written once"):
            db.execute(moved, (first, delegation))
        for statement in (
            "UPDATE delegation_handovers SET result=2",
            "DELETE FROM delegation_handovers",
        ):
            with pytest.raises(sqlite3.DatabaseError, match="kept as written"):
                db.execute(statement)


def test_a_take_over_waits_for_a_tasks_own_tasks_and_a_depth_that_delegates(
    tmp_path: Path,
) -> None:
    """A task of an earlier tree whose own tasks are still open stays with that tree, its
    refusal naming them; once they are closed it can be taken over, unless the project's
    delegation depth is 0, where a main run takes no task over (PD-46 as built)."""
    from sandbox_science.orchestrator.delegation.records import (
        Delegation,
        DelegationRecords,
        Ending,
        handover_refusal,
    )

    first, task_run, own_run, second = (
        "20261128T100000000000Z-first",
        "20261128T100001000000Z-task",
        "20261128T100002000000Z-own",
        "20261128T110000000000Z-second",
    )
    task, own = "dlg-" + "2" * 24, "dlg-" + "3" * 24
    projects, _ = store(tmp_path)
    try:
        records = DelegationRecords(projects.control)
        records.configure("p", depth=2)
        for delegation_id, parent, run in ((task, first, task_run), (own, task_run, own_run)):
            records.start(
                "p",
                "s",
                Delegation(
                    delegation_id=delegation_id,
                    parent=parent,
                    run=run,
                    kind="task",
                    brief={"task": "Tabulate."},
                    started_at=datetime(2026, 11, 28, 10, tzinfo=UTC),
                ),
            )
        done = Ending("returned", "answered", result={"status": "complete", "summary": "Done."})
        records.end("p", "s", task, done)
        records.accept("p", "s", task, by=first, reason="parent")
        with projects.control.write() as tx:
            db = tx.sql
            db.execute("INSERT OR REPLACE INTO research_sessions VALUES ('p','s',?,2)", (second,))
            for work, root, parent, role, state in (
                (first, first, None, "main", "completed"),
                (task_run, first, first, "delegated", "completed"),
                (second, second, None, "main", "running"),
            ):
                db.execute(
                    "INSERT INTO research_work VALUES ('p','s',?,?,?,?,?,NULL,?,NULL)",
                    (work, root, parent, work, role, state),
                )
                db.execute(
                    "INSERT INTO research_attempts VALUES ('p','s',?,?,NULL,1,NULL)", (work, work)
                )
        with projects.control.read() as tx:
            refused = handover_refusal(tx.sql, "p", "s", task)
        assert refused is not None
        assert f"own tasks {own} are still open in its earlier tree" in refused[1], refused
        records.end("p", "s", own, done)
        records.accept("p", "s", own, by=task_run, reason="parent")
        with projects.control.read() as tx:
            assert handover_refusal(tx.sql, "p", "s", task) is None
        records.configure("p", depth=0)
        with projects.control.read() as tx:
            refused = handover_refusal(tx.sql, "p", "s", task)
        assert refused is not None
        assert "delegation depth is 0" in refused[1], refused
    finally:
        projects.close()


def test_a_works_latest_hand_over_is_the_last_written_whichever_delegation_names_it(
    tmp_path: Path,
) -> None:
    """Version 96: a research work's root and parent change only as its latest hand-over
    names them, latest by the order hand-overs were written: two delegations of one work
    (a Resume's continuation is a delegation of its own) number their hand-overs each from
    1, so the latest is not found by its number (the second re-check of K4)."""
    first, second, third, work = (
        "20261128T100000000000Z-first",
        "20261128T110000000000Z-second",
        "20261128T120000000000Z-third",
        "20261128T100001000000Z-task",
    )
    path = store_path(tmp_path)
    projects, _ = store(tmp_path)
    projects.close()
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute(
            "INSERT INTO research_work VALUES ('p','s',?,?,?,?,'delegated',NULL,'completed',NULL)",
            (work, second, second, work),
        )
        # The first delegation of the work handed over to the second tree, then the
        # second delegation, its continuation, to the third: both are hand-over 1.
        for delegation, earlier, later in (
            ("dlg-" + "4" * 24, first, second),
            ("dlg-" + "5" * 24, second, third),
        ):
            db.execute(
                "INSERT INTO delegation_handovers VALUES (?,1,'p','s',1,?,?,?,?,?,?,?)",
                (delegation, earlier, earlier, later, later, work, later, "2026-11-28T12:00:00"),
            )
        db.execute("UPDATE research_work SET root=?, parent=? WHERE work=?", (third, third, work))
        assert db.execute(
            "SELECT root, parent FROM research_work WHERE work=?", (work,)
        ).fetchone() == (third, third)


FIRST_ROOT, TASK_RUN, SECOND_ROOT = (
    "20261128T100000000000Z-first",
    "20261128T100001000000Z-task",
    "20261128T110000000000Z-second",
)


def earlier_task(
    tmp_path: Path, *, accepted: bool = True, environment_id: str | None = None
) -> tuple[ProjectStore, str]:
    """A session whose first tree delegated a task, which returned and, with ``accepted``,
    was accepted by its parent, and ended for good; its second tree's main run holds the
    session. The store and the task (PD-46 as built)."""
    from sandbox_science.orchestrator.delegation.records import (
        Delegation,
        DelegationRecords,
        Ending,
    )

    projects, state = store(tmp_path)
    records = DelegationRecords(projects.control)
    records.configure("p", depth=1)
    task = "dlg-" + "6" * 24
    records.start(
        "p",
        "s",
        Delegation(
            delegation_id=task,
            parent=FIRST_ROOT,
            run=TASK_RUN,
            kind="task",
            brief={"task": "Tabulate."},
            started_at=datetime(2026, 11, 28, 10, tzinfo=UTC),
            environment_id=environment_id,
        ),
    )
    records.end(
        "p",
        "s",
        task,
        Ending("returned", "answered", result={"status": "complete", "summary": "Done."}),
    )
    if accepted:
        records.accept("p", "s", task, by=FIRST_ROOT, reason="parent")
    with projects.control.write() as tx:
        db = tx.sql
        db.execute("INSERT OR REPLACE INTO research_sessions VALUES ('p','s',?,2)", (SECOND_ROOT,))
        for work, root, parent, role, status in (
            (FIRST_ROOT, FIRST_ROOT, None, "main", "completed"),
            (TASK_RUN, FIRST_ROOT, FIRST_ROOT, "delegated", "completed"),
            (SECOND_ROOT, SECOND_ROOT, None, "main", "running"),
        ):
            db.execute(
                "INSERT INTO research_work VALUES ('p','s',?,?,?,?,?,NULL,?,NULL)",
                (work, root, parent, work, role, status),
            )
            db.execute(
                "INSERT INTO research_attempts VALUES ('p','s',?,?,NULL,1,NULL)", (work, work)
            )
    state.acquire("p", "s", SECOND_ROOT, "holder")
    return projects, task


def test_two_take_overs_racing_hand_the_task_over_once(tmp_path: Path) -> None:
    """Two take-overs of one task, both planned before either is sent, as two calls in one
    reply are: the first hands it over and reopens it, in the message's own transaction;
    the second finds it this run's own running child and reaches it as a plain message,
    with no second hand-over or reopening (PD-46 as built)."""
    from sandbox_science.orchestrator.agent_messages import AgentMessageStore
    from sandbox_science.orchestrator.delegation.records import DelegationRecords, ReopenPlan

    projects, task = earlier_task(tmp_path)
    try:
        mailbox = AgentMessageStore(projects.control)
        plans = [
            ReopenPlan(f"20261128T11000{n}000000Z-again", 10, SECOND_ROOT, fenced=True)
            for n in (1, 2)
        ]
        first, second = (
            mailbox.deliver_child(
                "p", "s", SECOND_ROOT, None, task, text, operation, reopen=plan, take_over=True
            )
            for text, operation, plan in (
                ("Go on to a = 9..16.", "op-1", plans[0]),
                ("And check a = 17.", "op-2", plans[1]),
            )
        )
        assert first.reopened is not None
        assert (first.reopened.handed_over, first.reopened.handover) == (FIRST_ROOT, 1)
        assert second.reopened is None
        records = DelegationRecords(projects.control)
        kept = records.handovers("p", "s", task)
        assert [(h.from_parent, h.to_parent) for h in kept] == [(FIRST_ROOT, SECOND_ROOT)]
        found = records.get("p", "s", task)
        assert (found.parent, found.run, found.ended) == (SECOND_ROOT, plans[0].run, None)
        assert [m.message_id for m in mailbox.pending("p", "s", task)] == [
            first.message.message_id,
            second.message.message_id,
        ]
    finally:
        projects.close()


def test_a_take_over_racing_a_close_of_a_task_in_its_own_environment_takes_nothing(
    tmp_path: Path,
) -> None:
    """A take-over planned while the task awaited review in its own environment, which it
    would keep, sent after the platform's close accepted the task and released it: the
    message's transaction refuses it, saying to send it again, and nothing is handed over,
    reopened or sent (PD-46 as built)."""
    from sandbox_science.orchestrator.agent_messages import AgentMessageStore
    from sandbox_science.orchestrator.delegation.records import DelegationRecords, ReopenPlan

    projects, task = earlier_task(tmp_path, accepted=False, environment_id="p-child-1")
    try:
        mailbox = AgentMessageStore(projects.control)
        plan = ReopenPlan("20261128T110001000000Z-again", 10, SECOND_ROOT, fenced=True)
        records = DelegationRecords(projects.control)
        records.accept("p", "s", task, by="platform", reason="session_closed")
        with pytest.raises(ControlError, match="send the message again"):
            mailbox.deliver_child(
                "p", "s", SECOND_ROOT, None, task, "Go on.", "op-1", reopen=plan, take_over=True
            )
        assert records.handovers("p", "s", task) == []
        found = records.get("p", "s", task)
        assert (found.parent, found.review, found.run) == (FIRST_ROOT, "accepted", TASK_RUN)
        assert mailbox.pending("p", "s", task) == []
    finally:
        projects.close()


def test_a_take_over_racing_a_close_in_the_sessions_environment_takes_the_accepted_task(
    tmp_path: Path,
) -> None:
    """A take-over planned while the task awaited review in the session's environment,
    sent after the platform's close accepted it: the close and the take-over are each one
    transaction, so the take-over finds the task accepted, takes it over and reopens it
    from its acceptance, which stays its result's (PD-46 as built)."""
    from sandbox_science.orchestrator.agent_messages import AgentMessageStore
    from sandbox_science.orchestrator.delegation.records import DelegationRecords, ReopenPlan

    projects, task = earlier_task(tmp_path, accepted=False)
    try:
        mailbox = AgentMessageStore(projects.control)
        plan = ReopenPlan("20261128T110001000000Z-again", 10, SECOND_ROOT, fenced=True)
        records = DelegationRecords(projects.control)
        records.accept("p", "s", task, by="platform", reason="parent_ended")
        sent = mailbox.deliver_child(
            "p", "s", SECOND_ROOT, None, task, "Go on.", "op-1", reopen=plan, take_over=True
        )
        assert sent.reopened is not None
        assert (sent.reopened.accepted, sent.reopened.handed_over) == (True, FIRST_ROOT)
        found = records.get("p", "s", task)
        assert (found.parent, found.run) == (SECOND_ROOT, plan.run)
        assert [(r.number, r.review_reason) for r in records.reviews("p", "s", task)] == [
            (1, "parent_ended")
        ]
    finally:
        projects.close()


def test_discovery_lists_the_earlier_tasks_of_its_own_session_and_project_only(
    tmp_path: Path,
) -> None:
    """``delegation_status`` scope session lists the tasks the session's earlier trees
    delegated: none of another session's, nor of another project's session of the same
    name (PD-46 as built)."""
    from sandbox_science.orchestrator.delegation.records import (
        Delegation,
        DelegationRecords,
        Ending,
    )

    projects, task = earlier_task(tmp_path)
    try:
        records = DelegationRecords(projects.control)
        projects.open_session("p", "s2", dedicated=False)
        projects.create("q", "minimal", "sha256:" + "b" * 64)
        projects.open_session("q", "s", dedicated=False)
        others = {("p", "s2"): "dlg-" + "7" * 24, ("q", "s"): "dlg-" + "8" * 24}
        for number, ((project, session), delegation_id) in enumerate(others.items(), start=1):
            records.start(
                project,
                session,
                Delegation(
                    delegation_id=delegation_id,
                    parent=f"20261128T0900{number:02d}000000Z-other",
                    run=f"20261128T0901{number:02d}000000Z-other-task",
                    kind="task",
                    brief={"task": "Another table."},
                    started_at=datetime(2026, 11, 28, 9, tzinfo=UTC),
                ),
            )
            records.end(
                project,
                session,
                delegation_id,
                Ending("returned", "answered", result={"status": "complete", "summary": "Done."}),
            )
        listed, more = records.earlier_tasks("p", "s")
        assert ([d.delegation_id for d, _ in listed], more) == ([task], 0)
        for (project, session), delegation_id in others.items():
            found, _ = records.earlier_tasks(project, session)
            assert [d.delegation_id for d, _ in found] == [delegation_id], (project, session)
    finally:
        projects.close()
