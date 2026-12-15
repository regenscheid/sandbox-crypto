# SPDX-License-Identifier: MIT
"""Figure findings and the chat notice (docs/specs/figures.md, FG-22, FG-F2, FG-F5,
FG-F17; consistency review CR-17 and CR-36 to CR-38 as amended): a figure an agent saved
in a document or a ledger statement that the check rejects is a ``figure`` finding for
its session, decided by the check of the next revision and handed over at the closing
with the math findings; a figure in an agent's chat message makes no finding, and the run
is told at its closing in one notice. The checker is a stand-in."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest

from sandbox_science.orchestrator import figurechecks, mathchecks
from sandbox_science.orchestrator.artifacts import ArtifactInventory
from sandbox_science.orchestrator.consistency.findings import Findings
from sandbox_science.orchestrator.consistency.notices import FindingNotices
from sandbox_science.orchestrator.consistency.store import ReviewStore
from sandbox_science.orchestrator.context.history import body
from sandbox_science.orchestrator.control import ControlStore, migrations
from sandbox_science.orchestrator.documents import (
    USER,
    DocumentError,
    DocumentStore,
    store_path,
)
from sandbox_science.orchestrator.figurefindings import FigureNotices
from sandbox_science.orchestrator.hooks import RunView
from sandbox_science.orchestrator.mathchecks.controller import MathChecks, MathController
from sandbox_science.orchestrator.notices import CHAT_FIGURES, FIGURES
from sandbox_science.orchestrator.runstate import RunState

from .control_versions import at_version
from .ledger_support import AnchoredLedger as Ledger
from .loop_harness import PRIOR, PROJECT, SESSION, Harness, Reply
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker
from .test_artifact_inventory import record
from .test_figure_checks import AGENT, CSV, IN_S, Checker, chart, checks
from .test_figure_checks import documents as documents  # the fixture

KEYS = ("finding", "session", "severity", "category", "status", "reflags", "at_bound",
        "anchors", "statement", "origin")  # fmt: skip


def findings(store: DocumentStore) -> list[dict[str, Any]]:
    with store.control.read() as tx:
        rows = tx.sql.execute(
            "SELECT finding_id,session,severity,category,status,reflags,at_bound,anchors,"
            "statement,origin FROM review_findings ORDER BY rowid"
        ).fetchall()
    return [dict(zip(KEYS, row, strict=True)) | {"anchors": json.loads(row[7])} for row in rows]


def actions(store: DocumentStore, finding: str) -> list[tuple[str, str, str]]:
    with store.control.read() as tx:
        return tx.sql.execute(
            "SELECT status,actor,json_extract(payload,'$.action') FROM review_transitions "
            "WHERE finding_id=? ORDER BY revision",
            (finding,),
        ).fetchall()


def replace(store: DocumentStore, document: str, block: str, markdown: str, author=AGENT) -> None:
    base = store.document("p", document).head
    store.patch("p", document, base=base, author=author, operation_id=f"o{base}", reason="r",
                operations=[{"op": "replace", "block": block, "markdown": markdown}])  # fmt: skip


def broken(store: DocumentStore, text: str = "") -> tuple[str, str]:
    """A document of the agent's with a chart whose field its data lack; its ID and the
    chart's block."""
    record(ArtifactInventory(store), "op1", CSV, source=IN_S, path="data/t.csv")
    made = store.create("p", name="n", title="T", text=f"# T\n\n{chart('msec')}\n{text}",
                        author=AGENT, session_id="s")  # fmt: skip
    return made.document_id, store.mapped("p", made.document_id).block_ids[1]


async def test_a_rejected_figure_goes_back_to_its_author_until_the_check_accepts_it(
    documents: DocumentStore,
) -> None:
    """FG-F5 for a chart, FG-F2: the agent's broken chart and unresolved reference are one
    ``figure`` finding each, ``warn``, for its session, anchored to the block; the user's
    make none. The patch's revision makes the chart's fixed, as the figure check's."""
    document, block = broken(documents, "\n![Draft](plots/draft.svg)\n")
    documents.create("p", name="u", title="U", text=f"# U\n\n{chart('msec')}\n", author=USER)
    await checks(documents, Checker()).drain()
    found, unresolved = findings(documents)
    assert {k: found[k] for k in ("session", "severity", "category", "status", "origin")} == {
        "session": "s", "severity": "warn", "category": "figure", "status": "open",
        "origin": "figure",
    }  # fmt: skip
    (anchor,) = found["anchors"]
    assert {k: anchor[k] for k in ("block", "figure", "complete")} == {
        "block": block, "figure": "chart:0", "complete": True
    }  # fmt: skip
    assert (anchor["locator"]["document"], anchor["locator"]["revision"]) == (document, 1)
    assert "line 1: no msec" in found["statement"]
    assert (unresolved["anchors"][0]["figure"], unresolved["anchors"][0]["path"]) == (
        "file:0",
        "plots/draft.svg",
    )
    assert "no recorded file at that path" in unresolved["statement"]
    # The finding as the card reads it: the figure check's, with the figure it is of.
    card = Findings(ReviewStore(documents)).get("p", "s", found["finding"])
    assert card["source"]["kind"] == "figure"
    assert (card["source"]["place"], card["source"]["figure"]) == (block, "chart:0")
    notices = FigureNotices(ReviewStore(documents))
    offered = notices.pending("p", "s", "run-x", set())
    assert {(n["origin"], n["finding"]) for n in offered} == {
        ("figure", found["finding"]),
        ("figure", unresolved["finding"]),
    }

    notices.release("p", "s", "run-x")
    replace(documents, document, block, chart())
    await checks(documents, Checker()).drain()
    assert findings(documents)[0]["status"] == "fixed"
    assert actions(documents, found["finding"])[-1] == (
        "fixed", "platform:figure", "mechanical_accept"
    )  # fmt: skip
    assert [n["finding"] for n in notices.pending("p", "s", "run-y", set())] == [
        unresolved["finding"]
    ]


async def test_a_figure_still_failing_is_reflagged_to_its_bound_and_one_gone_is_fixed(
    documents: DocumentStore,
) -> None:
    """CR-38: two patches in a row that leave it failing re-flag it, then put it at its
    bound, not offered again; an unavailable check decides nothing; removing the figure
    makes it fixed, as removed."""
    document, block = broken(documents, "\nEnd.\n")
    figures = checks(documents, Checker())
    await figures.drain()
    replace(documents, document, block, chart("yy"))
    await figures.drain()
    assert [(f["status"], f["reflags"], f["at_bound"]) for f in findings(documents)] == [
        ("open", 1, 0)
    ]
    replace(documents, document, block, chart("xx"))
    await figures.drain()
    (found,) = findings(documents)
    assert (found["status"], found["reflags"], found["at_bound"]) == ("open", 2, 1)
    assert FigureNotices(ReviewStore(documents)).pending("p", "s", "run-z", set()) == []
    # An unavailable check (no checker) raises and decides nothing.
    replace(documents, document, block, chart("ww"))
    await checks(documents, None).drain()
    assert findings(documents)[0]["status"] == "open"
    replace(documents, document, block, "No chart now.")
    await figures.drain()
    (found,) = findings(documents)
    assert found["status"] == "fixed"
    assert actions(documents, found["finding"])[-1][1:] == ("platform:figure", "mechanical_removal")


async def test_a_statements_figures_and_unresolved_references_make_findings(
    documents: DocumentStore,
) -> None:
    """The figures of a ledger statement the agent wrote are anchored to the entry's
    statement, which lists them with its other findings."""
    record(ArtifactInventory(documents), "op1", CSV, source=IN_S, path="data/t.csv")
    statement = f"Time grows:\n\n{chart('msec')}\n\n![Plot](plots/missing.svg)"
    claim = {"type": "claim", "origin": "project", "title": "Quadratic",
             "statement": statement, "fields": {"kind": "observation"}}  # fmt: skip
    ledger = Ledger(documents)
    made = ledger.change("p", {"operation_id": "c1", "reason": "Recorded.", "changes": [claim]},
                         AGENT)  # fmt: skip
    await checks(documents, Checker()).drain()
    found = findings(documents)
    entry = made.entries[0].entry_id
    assert sorted(f["anchors"][0]["figure"] for f in found) == ["chart:0", "file:0"]
    for each in found:
        locator = each["anchors"][0]["locator"]
        assert (locator["entry"], locator["field"], locator["revision"]) == (entry, "statement", 1)
        assert "the statement of ledger entry C-" in each["statement"]
    assert {f.finding_id for f in ledger.entry("p", entry).findings} == {
        f["finding"] for f in found
    }


async def test_only_the_check_and_the_user_decide_a_figure_finding(
    documents: DocumentStore,
) -> None:
    """The agent cannot answer a figure finding: it patches the figure. The user may
    dismiss it, and a later check that only refreshes it keeps the user's decision."""
    document, _ = broken(documents)
    await checks(documents, Checker()).drain()
    (found,) = findings(documents)
    reviews = Findings(ReviewStore(documents))
    # No review counts it, offers it as a review finding or would re-check it.
    assert FindingNotices(ReviewStore(documents)).counts("p", "s") == {}
    assert ReviewStore(documents).finding_states("p", "s") == {}
    assert FindingNotices(ReviewStore(documents)).pending("p", "s", "run-r", set()) == []
    response = {"finding": found["finding"], "expected": 1, "action": "dismiss",
                "explanation": "It draws.", "operation_id": "r1"}  # fmt: skip
    with pytest.raises(DocumentError, match="patch the figure source"):
        reviews.respond("p", "s", response, AGENT)
    reviews.respond("p", "s", {**response, "operation_id": "r2"}, USER)
    assert findings(documents)[0]["status"] == "dismissed"
    # Another block changes and another checker fails the chart anew: its own block is
    # unchanged, so the check refreshes the finding and the user's decision stands.
    title = documents.mapped("p", document).block_ids[0]
    replace(documents, document, title, "# Timing")
    await checks(documents, Later()).drain()
    (found,) = findings(documents)
    assert (found["status"], found["reflags"]) == ("dismissed", 0)
    assert actions(documents, found["finding"])[-1][2] == "mechanical_dependency_refresh"


class Later(Checker):
    """The stand-in checker, of another version."""

    def version(self) -> str:
        return "fake-2"


async def test_a_block_the_user_took_over_keeps_its_finding_but_is_not_offered(
    documents: DocumentStore,
) -> None:
    """As for math: the user's failing edit of the block raises nothing new and offers
    the finding to no agent; its history stays."""
    document, block = broken(documents)
    await checks(documents, Checker()).drain()
    replace(documents, document, block, chart("zz"), author=USER)
    await checks(documents, Checker()).drain()
    (found,) = findings(documents)
    assert (found["status"], found["reflags"]) == ("open", 0)
    assert FigureNotices(ReviewStore(documents)).pending("p", "s", "run-u", set()) == []
    card = Findings(ReviewStore(documents)).get("p", "s", found["finding"])
    assert card["source"]["excluded"]


@dataclass
class View:
    can_respond: bool = True

    def delivered_ids(self, source: str) -> frozenset[str]:
        return frozenset()


def controller(store: DocumentStore, run: str, figures: Any, events: Any = None) -> MathController:
    return MathController(ReviewStore(store), "p", "s", run, figures=figures, events=events)


async def test_the_closing_hands_figure_findings_over_beside_the_math(
    documents: DocumentStore,
) -> None:
    """CR-37: the math checks' hook checks the project's saved figures at the closing and
    hands their findings over as notices of their own; a saved run that left one open puts
    it at its bound."""
    broken(documents)
    hook = MathChecks(controller(documents, "run-1", checks(documents, Checker())))
    async with hook.lease():
        closing = await hook.closing(cast(RunView, View()), "Done.")
    assert closing.action == "respond"
    (notice,) = closing.notices
    assert (notice.source, notice.framing) == ("figure", FIGURES.text)
    (found,) = findings(documents)
    assert notice.ids == (f"{found['finding']}-r1",)
    # A closing that cannot respond hands nothing over and leaves the checks alone.
    later = MathChecks(controller(documents, "run-2", checks(documents, Checker())))
    assert (await later.closing(cast(RunView, View(can_respond=False)), "Done.")).notices == ()

    notices = FigureNotices(ReviewStore(documents))
    assert notices.pending("p", "s", "run-1", set()) != []  # its lease ended with its run
    notices.bound("p", "s", "run-1", set(notice.ids))
    notices.acknowledge("p", "s", "run-1", list(notice.ids))
    (found,) = findings(documents)
    assert (found["status"], found["at_bound"]) == ("open", 1)
    assert actions(documents, found["finding"])[-1][2] == "ignored_figure_notice"


async def test_a_chat_messages_failed_figures_are_told_at_the_closing_without_a_finding(
    documents: DocumentStore,
) -> None:
    """FG-F17, FG-22: the run's chat message holds a chart whose field its data lack, a
    good chart and a reference that does not resolve; at the closing it is told, in one
    notice, of the two that failed, and no finding is made. A later closing tells it of
    its new messages only."""
    record(ArtifactInventory(documents), "op1", CSV, source=IN_S, path="data/t.csv")
    events = RunState(documents.control)
    said = f"Here:\n\n{chart('msec')}\n\n{chart()}\n\n![Plot](plots/missing.svg)\n"
    events.append("p", "s", "r-1", "assistant", {"turn": 1, "text": said})
    events.append("p", "s", "r-1", "assistant", {"turn": 2, "text": "No figure here."})
    # A call's arguments are no chat message, whatever they hold.
    calling = {"turn": 3, "text": None, "tool_calls": [{"arguments": chart("qq")}]}
    events.append("p", "s", "r-1", "assistant", calling)
    checker = Checker()
    hook = MathChecks(
        controller(documents, "run-1", checks(documents, checker),
                   partial(events.answers, "p", "s", "r-1"))
    )  # fmt: skip
    async with hook.lease():
        closing = await hook.closing(cast(RunView, View()), "Done.")
        assert closing.action == "respond"
        (notice,) = closing.notices
        assert (notice.source, notice.framing) == ("chat-figures", CHAT_FIGURES.text)
        assert notice.ids == ("m1-chart-0", "m1-file-0")
        failed = cast(list[dict[str, Any]], notice.payload)
        assert [(f["message"], f["turn"], f["figure"]) for f in failed] == [
            (1, 1, "chart:0"),
            (1, 1, "file:0"),
        ]
        assert failed[0]["errors"] == [
            {"kind": "field", "message": "no msec", "line": 1, "column": 60}
        ]
        assert failed[1]["path"] == "plots/missing.svg"
        assert len(checker.seen) == 2  # both charts, with their pinned data
        assert findings(documents) == []

        events.append("p", "s", "r-1", "assistant", {"turn": 4, "text": chart("zz")})
        again = await hook.closing(cast(RunView, View()), "Done again.")
        (notice,) = again.notices
        assert notice.ids == ("m4-chart-0",)
    assert findings(documents) == []


async def test_a_store_before_figure_findings_keeps_its_findings(tmp_path: Path) -> None:
    """Version 99: ``review_findings`` is made again with a third origin; its rows stay,
    and a figure finding must be the figure check's alone."""
    path = tmp_path / "control.sqlite3"
    before = migrations.BASELINE + migrations.MIGRATIONS.index(migrations._figure_findings) - 1
    with at_version(before):
        older = ControlStore(path)
        older.initialize()
        older.close()
    db = sqlite3.connect(path)
    try:
        db.execute(
            "INSERT INTO review_findings(finding_id,project,session,review_id,severity,"
            "category,statement,anchors,remedy,status,revision,reflags,dedupe,supersedes,"
            "created,origin) VALUES('finding-1','p','s','review-1','warn','method','S','[]',"
            "NULL,'open',1,0,'d',NULL,1.0,'review')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO review_findings(finding_id,project,session,severity,category,"
                "statement,anchors,status,revision,dedupe,created,origin) VALUES("
                "'finding-2','p','s','warn','figure','S','[]','open',0,'d',1.0,'figure')"
            )
        db.commit()
    finally:
        db.close()
    store = ControlStore(path)
    try:
        with store.write() as tx:
            db = tx.sql
            assert db.execute("SELECT finding_id,origin FROM review_findings").fetchall() == [
                ("finding-1", "review")
            ]
            db.execute(
                "INSERT INTO review_findings(finding_id,project,session,severity,category,"
                "statement,anchors,status,revision,dedupe,created,origin) VALUES("
                "'finding-2','p','s','warn','figure','S','[]','open',0,'d',1.0,'figure')"
            )
            for refused in (
                # A review's finding of the category, or a figure finding of another one.
                "('finding-3','p','s','review-1','warn','figure','review')",
                "('finding-4','p','s',NULL,'fail','figure','figure')",
                "('finding-5','p','s',NULL,'warn','math','figure')",
            ):
                with pytest.raises(sqlite3.IntegrityError):
                    db.execute(
                        "INSERT INTO review_findings(finding_id,project,session,review_id,"
                        "severity,category,origin,statement,anchors,status,revision,dedupe,"
                        f"created) VALUES{refused[:-1]},'S','[]','open',0,'d',1.0)"
                    )
    finally:
        store.close()


async def test_a_runs_closing_hands_over_its_figures_and_bounds_them_once_saved(
    harness: Harness,
) -> None:
    """End to end, through ``run`` with no figure checker: an earlier run's document and
    this run's own answer each refer to a file that is not recorded. The answer's closing
    drains the project's figures and hands over the document's ``figure`` finding and, in
    a notice of its own, the answer's failed figure, in one response round; the run's
    saved record names both as delivered, and the finding its answer left open is at its
    bound, while the chat's figure made none."""
    documents = DocumentStore(store_path(harness.state))
    mathchecks.subscribe(documents)  # as every process that saves documents does
    figurechecks.subscribe(documents)
    try:
        documents.create(PROJECT, name="plots", title="Plots", text="![Draft](plots/draft.svg)\n",
                         author=PRIOR, session_id=SESSION)  # fmt: skip
    finally:
        documents.close()
    record = await harness.run(
        "run-1", [Reply("Here: ![Plot](plots/missing.svg)"), Reply("Noted, I will redraw it.")]
    )
    first, second = harness.gateway.main
    added = [body(str(m["content"])) for m in second[len(first) + 1 :] if m["role"] == "user"]
    assert [text[:40] for text in added] == [FIGURES.text[:40], CHAT_FIGURES.text[:40]]
    assert "plots/draft.svg" in added[0]
    assert "plots/missing.svg" in added[1]
    (chat,) = record.delivered["chat-figures"]
    assert re.fullmatch(r"m[0-9]+-file-0", chat)
    assert (record.stopped, record.final_text) == ("answered", "Noted, I will redraw it.")
    assert harness.findings() == {"figure": "open at bound"}
    store = DocumentStore(store_path(harness.state))
    try:
        ((finding, revision),) = [
            (f["finding_id"], f["revision"])
            for f in Findings(ReviewStore(store)).listing(PROJECT, SESSION)["findings"]
        ]
    finally:
        store.close()
    # Offered at its first revision; at its bound since the run's record was saved.
    assert (record.delivered["figure"], revision) == ([f"{finding}-r1"], 2)
