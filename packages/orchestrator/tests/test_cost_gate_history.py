# SPDX-License-Identifier: MIT
"""The local cost gate's reading of a project's spend (D102, RS-6a) over a realistic
history. A legacy auxiliary row whose charge an observed canonical call holds is left
out of the spend (``materializations.fallback``); those rows are found once for the
query, where they were searched again for each row in the window, which read the
project's observations for every review call of a long run's day. The rows and the
gate's answer are the row-by-row search's, which ``reference`` keeps as it was; the
query's plan, as SQLite gives it, has each table's search run once (``paid_searches``)."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from sandbox_science.orchestrator import runstate
from sandbox_science.orchestrator.continuity import materializations
from sandbox_science.orchestrator.continuity.materializations import Table, link
from sandbox_science.orchestrator.continuity.records import WorkRecords, authority
from sandbox_science.orchestrator.projects import ModelUsage, ProjectStore, RunRecord, run_name
from sandbox_science.orchestrator.runstate import WINDOW, RunState

from .test_model_usage_journal import START, append_usage
from .test_tool_journal import CONTEXT, RUN

KINDS: dict[Table, str] = {
    "review_calls": "reviewer",
    "job_watcher_calls": "watcher",
    "skill_metadata_calls": "skills",
    "skill_embedding_calls": "embedding",
}
SHARES: dict[Table, tuple[int, int]] = {
    "review_calls": (70, 6),
    "job_watcher_calls": (12, 4),
    "skill_metadata_calls": (6, 2),
    "skill_embedding_calls": (6, 3),
}
"""Each legacy table's rows in a project: copies of observed calls, linked to them, and
copies an older consumer kept without a link; reviews most, as a long run's day has."""
UNOBSERVED = 2
"""Each legacy table's copies in a project linked to a call never observed, whose charge
is the copy's still, as a link an older consumer recorded may be; and beside them one
link that names no row."""
HOURS = 30
"""The history's span, longer than the gate's window."""
BOUNDED_CALLS = 40
"""The calls of a run whose calls passed its record's inline bound: its record keeps
``usage: []`` beside the count its stored history keeps, and the usage journal has every
call (``stored_history.collections.usage``)."""


def reference(table: Table, alias: str) -> str:
    """``materializations.fallback`` as it was, which took no parameter: it reads the
    project bound for the new fragment and ignores it, and searches row by row."""
    return (
        "(? IS NOT NULL AND NOT EXISTS (SELECT 1 FROM research_observations paid "
        "JOIN research_model_calls canonical ON canonical.project=paid.project "
        "AND canonical.session=paid.session "
        "AND canonical.run=json_extract(paid.detail,'$.run') AND canonical.identity=paid.identity "
        f"WHERE paid.project={alias}.project AND paid.kind='model_materialization' "
        f"AND json_extract(paid.detail,'$.table')='{table}' "
        f"AND json_extract(paid.detail,'$.row')={alias}.rowid AND canonical.usage IS NOT NULL))"
    )


@pytest.fixture
def projects(tmp_path: Path) -> Iterator[ProjectStore]:
    store = ProjectStore(tmp_path)
    for project in ("p", "q"):
        store.create(project, "minimal", "sha256:" + "a" * 64)
        store.open_session(project, "s", dedicated=False)
    yield store
    store.close()


def legacy_row(
    sql: sqlite3.Connection, table: Table, project: str, at: datetime, cost: float | None
) -> int:
    """A legacy consumer's row of ``table``, as each writes it."""
    when = at.timestamp()
    if table == "review_calls":
        cursor = sql.execute(
            "INSERT INTO review_calls(project,review_id,created,estimated_tokens,input_tokens,"
            "output_tokens,cost,cost_source) VALUES(?,'review',?,10,10,2,?,'gateway')",
            (project, when, cost),
        )
    elif table == "job_watcher_calls":
        cursor = sql.execute(
            "INSERT INTO job_watcher_calls(project,requested_at,input_tokens,output_tokens,"
            "cost,cost_source) VALUES(?,?,10,2,?,'gateway')",
            (project, when, cost),
        )
    elif table == "skill_metadata_calls":
        cursor = sql.execute(
            "INSERT INTO skill_metadata_calls(project,created,snapshot,model,input_tokens,"
            "output_tokens,cost,cost_source) VALUES(?,?,'s','m',10,2,?,'gateway')",
            (project, when, cost),
        )
    else:
        cursor = sql.execute(
            "INSERT INTO skill_embedding_calls VALUES(?,?,'m',1,?)", (project, when, cost)
        )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def unobserved(sql: sqlite3.Connection, table: Table, project: str, serial: int) -> None:
    """A copy linked to a call with no observed usage, and an observed call's link that
    names no row."""
    at = START + timedelta(hours=serial % HOURS)
    row = legacy_row(sql, table, project, at, round(0.002 * serial, 6))
    for number, (detail, usage) in enumerate(
        (
            ({"run": RUN, "table": table, "row": row}, None),
            ({"run": RUN, "table": table}, json.dumps({"cost": 0.5})),
        )
    ):
        identity = f"model-{serial:020x}{number:04x}"
        sql.execute(
            "INSERT INTO research_model_calls VALUES (?,?,?,?,?,?,?,?)",
            (project, "s", RUN, identity, KINDS[table], "fixture", at.timestamp(), usage),
        )
        sql.execute(
            "INSERT INTO research_observations VALUES (?,?,?,?,?,?,?)",
            (
                project,
                "s",
                RUN,
                materializations.KIND,
                identity,
                at.timestamp(),
                json.dumps(detail),
            ),
        )


def past_its_bound(projects: ProjectStore) -> None:
    """A run of project ``p`` whose calls passed its record's inline bound: its calls,
    each priced differently, are in the usage journal over a day of the history, and its
    record keeps an empty usage beside the count its stored history keeps."""
    started = START + timedelta(hours=2)
    name = run_name(started, "run-bounded")
    for ordinal in range(1, BOUNDED_CALLS + 1):
        used = ModelUsage(input_tokens=10, output_tokens=2, cost=0.0003 * ordinal)
        append_usage(
            projects, ordinal, used, when=started + timedelta(minutes=20 * ordinal), run=name
        )
    projects.save_run(
        RunRecord(
            run_id="run-bounded",
            context=CONTEXT,
            task="Compute",
            started_at=started,
            ended_at=started + timedelta(hours=14),
            stopped="answered",
            messages=[],
            tools=[],
            usage=[],
            stored_history={
                "collections": {"usage": BOUNDED_CALLS, "messages": 2 * BOUNDED_CALLS},
                "format": "run-history-v1",
                "project": "p",
                "session": "s",
                "run": name,
            },
        )
    )


def history(projects: ProjectStore) -> None:
    """Two projects' auxiliary spend over ``HOURS``: each observed call, as its consumer
    copies it into its legacy table and links the copy to it, unlinked copies of an older
    consumer's, and copies linked to calls never observed; some calls unpriced, some free,
    their costs all different."""
    serial = 0
    for project in ("p", "q"):
        owner = WorkRecords(projects.control).admit(project, "s", RUN)
        with authority(owner), projects.control.write() as tx:
            for table, (linked, unlinked) in SHARES.items():
                for n in range(linked + unlinked):
                    serial += 1
                    at = START + timedelta(hours=HOURS * n / (linked + unlinked))
                    cost = None if n % 9 == 4 else 0.0 if n % 11 == 5 else round(0.001 * serial, 6)
                    row = legacy_row(tx.sql, table, project, at, cost)
                    if n >= linked:
                        continue
                    identity = f"model-{serial:024x}"
                    usage = {"cost": cost, "input_tokens": 10, "output_tokens": 2}
                    tx.sql.execute(
                        "INSERT INTO research_model_calls VALUES (?,?,?,?,?,?,?,?)",
                        (
                            project,
                            "s",
                            RUN,
                            identity,
                            KINDS[table],
                            "fixture",
                            at.timestamp(),
                            json.dumps(usage),
                        ),
                    )
                    link(tx.sql, table, row, identity)
                for _ in range(UNOBSERVED):
                    serial += 1
                    unobserved(tx.sql, table, project, serial)
    past_its_bound(projects)


def spend(state: RunState, since: datetime | None) -> tuple[object, ...]:
    """What the project's readers of its spend say since ``since``: its usage by session,
    run and role, its costs by role, and its unpriced calls."""
    return (
        Counter(state.usage_rows("p", since=since)),
        state.model_costs("p", since),
        state.unpriced_calls("p", since or START - timedelta(days=1)),
    )


@pytest.mark.parametrize("hours", [None, 0, 6, 20, HOURS])
def test_the_spend_read_once_is_the_spend_read_row_by_row(
    projects: ProjectStore, monkeypatch: pytest.MonkeyPatch, hours: int | None
) -> None:
    history(projects)
    state = RunState(projects.control)
    since = None if hours is None else START + timedelta(hours=hours)
    found = spend(state, since)
    with monkeypatch.context() as before:
        before.setattr(materializations, "fallback", reference)
        assert found == spend(state, since)
    # A copy linked to an observed call is that call's, counted once; any other is its own,
    # and an observed call whose link names no row is counted as itself. A record past its
    # inline bound counts its journal's calls, and nothing for its empty usage.
    calls = sum(row[5] for row in state.usage_rows("p"))
    legacy = sum(linked + unlinked + 2 * UNOBSERVED for linked, unlinked in SHARES.values())
    assert calls == legacy + BOUNDED_CALLS


@pytest.mark.parametrize("limit", [0.05, 0.5, 5.0])
def test_the_gate_answers_as_the_row_by_row_search_did(
    projects: ProjectStore, monkeypatch: pytest.MonkeyPatch, limit: float
) -> None:
    history(projects)
    state = RunState(projects.control)
    state.set_cost_limit("p", limit)
    for hours in range(0, HOURS + WINDOW // timedelta(hours=1) + 1, 7):
        now = START + timedelta(hours=hours)
        answer = state.cost_gate("p", now), state.unpriced_calls("p", now - WINDOW)
        with monkeypatch.context() as before:
            before.setattr(materializations, "fallback", reference)
            assert answer == (state.cost_gate("p", now), state.unpriced_calls("p", now - WINDOW))


def paid_searches(projects: ProjectStore, since: datetime | None) -> list[str]:
    """How the gate's usage query runs each search of the observations that hold a
    legacy row's charge (``paid``, the fallbacks'): the subquery steps of its plan, as
    ``EXPLAIN QUERY PLAN`` names them, whose own steps read those observations."""
    query, values = runstate._run_usage("p", since)
    with projects.control.read() as tx:
        steps = [
            (int(row[0]), int(row[1]), str(row[3]))
            for row in tx.sql.execute(f"EXPLAIN QUERY PLAN {query}", values)
        ]
    below: defaultdict[int, list[int]] = defaultdict(list)
    for step, parent, _ in steps:
        below[parent].append(step)
    detail = {step: text for step, _, text in steps}

    def reads_paid(step: int) -> bool:
        return any(
            re.match(r"(SEARCH|SCAN) paid\b", detail[child]) or reads_paid(child)
            for child in below[step]
        )

    return [text for step, _, text in steps if "SUBQUERY" in text and reads_paid(step)]


@pytest.mark.parametrize("hours", [None, 6])
def test_each_fallback_searches_the_observations_once_for_the_query(
    projects: ProjectStore, monkeypatch: pytest.MonkeyPatch, hours: int | None
) -> None:
    """Each of the four legacy tables' fallbacks searches the project's observations once
    for the query (a ``LIST SUBQUERY``), never again for each of its rows (a ``CORRELATED
    SCALAR SUBQUERY``), as the row-by-row search did, which the plan shows too."""
    history(projects)
    since = None if hours is None else START + timedelta(hours=hours)
    found = paid_searches(projects, since)
    assert len(found) == len(KINDS), found
    assert all(re.fullmatch(r"LIST SUBQUERY \d+", text) for text in found), found
    with monkeypatch.context() as before:
        before.setattr(materializations, "fallback", reference)
        row_by_row = paid_searches(projects, since)
    assert len(row_by_row) == len(KINDS), row_by_row
    assert all(text.startswith("CORRELATED SCALAR SUBQUERY") for text in row_by_row), row_by_row
