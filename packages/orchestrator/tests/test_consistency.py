# SPDX-License-Identifier: MIT
"""Pinned review evidence, explicit grants and durable finding/window boundaries."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from sandbox_science.orchestrator.consistency import store as storage
from sandbox_science.orchestrator.consistency.controller import AUTHOR_SPECS
from sandbox_science.orchestrator.consistency.findings import Findings
from sandbox_science.orchestrator.consistency.models import ReviewConfig, ReviewType
from sandbox_science.orchestrator.consistency.runner import ReviewerRunner
from sandbox_science.orchestrator.consistency.store import ReviewStore
from sandbox_science.orchestrator.documents import (
    USER,
    Author,
    DocumentError,
    DocumentStore,
    store_path,
)
from sandbox_science.orchestrator.harness import save
from sandbox_science.orchestrator.projects import ProjectStore

from .scripted import ScriptedModel

MAIN = Author(kind="agent", session_id="s", run_id="author-1", role="main", model="scripted")


@pytest.fixture
def store(tmp_path: Path):
    projects = ProjectStore(tmp_path)
    projects.create("p", "minimal", "sha256:" + "a" * 64)
    projects.open_session("p", "s", dedicated=False)
    projects.open_session("p", "other", dedicated=False)
    documents = DocumentStore(store_path(tmp_path))
    now = [1000.0]
    reviews = ReviewStore(documents, clock=lambda: now[0])
    yield reviews, documents, now
    documents.close()


def claim(store: ReviewStore, content: str = "The check gave 16.", key: str = "m1") -> int:
    return store.observe(
        "p",
        "s",
        key,
        "transcript",
        {"run": "author-1", "message": 1},
        {"role": "assistant", "content": content},
    )


def dispatch(store: ReviewStore, kind: ReviewType = "terminal") -> str:
    review = store.dispatch("p", "s", kind, author_run="author-1", owner="owner", alias="reviewer")
    assert review is not None
    return review


def anchor(
    store: ReviewStore, review: str, kind: str = "transcript", revision: int | None = None
) -> dict[str, Any]:
    """The last item of ``kind`` the review holds; for a document, of ``revision`` if one
    is named."""
    return {
        "evidence": next(
            i["evidence"]
            for i in reversed(store.manifest("p", "s", review)["evidence"])
            if i["kind"] == kind and revision in (None, i["locator"].get("revision"))
        )
    }


def raise_finding(store: ReviewStore, review: str, **overrides: Any) -> dict[str, Any]:
    return Findings(store).create(
        "p",
        "s",
        review,
        "owner",
        {
            "severity": "fail",
            "category": "contradicting_value",
            "statement": "The output records 15, not 16.",
            "anchors": overrides["anchors"] if "anchors" in overrides else [anchor(store, review)],
            "operation_id": "finding-1",
            **overrides,
        },
    )


def reviewed_document(
    reviews: ReviewStore, text: str = "The count is 16.\n", name: str = "claimed"
) -> tuple[str, str, list[dict[str, Any]]]:
    """r1 of a document the main agent wrote, held by a new terminal review with the
    session's claim, if one was made: the document, the review, and the anchors of a
    finding on both. A fix of that finding names a later revision (``revise``), CR-42."""
    doc = reviews.documents.create(
        "p", name=name, title="N", text=text, author=MAIN, session_id="s"
    ).document_id
    reviews.ingest_documents("p", "s")
    review = dispatch(reviews)
    held = {i["kind"] for i in reviews.manifest("p", "s", review, limit=20)["evidence"]}
    anchors = [anchor(reviews, review, "document")]
    if "transcript" in held:
        anchors.append(anchor(reviews, review))
    return doc, review, anchors


def revise(
    reviews: ReviewStore, doc: str, text: str = "The count is 15.\n", revision: int = 2
) -> list[list[Any]]:
    """The user's ``revision`` of ``doc``, as a fix's ``revisions`` names it."""
    reviews.documents.edit_source(
        "p",
        doc,
        base=revision - 1,
        text=text,
        author=USER,
        reason="Correct the count",
        operation_id=f"revise-{doc}-{revision}",
    )
    return [[doc, revision]]


def read_confirmation(reviews: ReviewStore, review: str) -> None:
    after = 0
    while True:
        page = reviews.manifest("p", "s", review, after=after, limit=20)
        for item in page["evidence"]:
            reviews.read_evidence("p", "s", review, item["evidence"], owner="owner")
        if page["next_after"] is None:
            break
        after = page["next_after"]


@pytest.mark.parametrize("later_review", [False, True])
def test_reflag_escalates_current_assessment_and_notice_without_downgrading(
    store, later_review: bool
) -> None:
    from sandbox_science.orchestrator.consistency.notices import FindingNotices

    reviews, _, _ = store
    claim(reviews)
    review = dispatch(reviews)
    warning = raise_finding(
        reviews,
        review,
        severity="warn",
        statement="The count might need qualification.",
        remedy="Check the qualification.",
    )
    if later_review:
        reviews.finish("p", "s", review, "owner", "findings", "One warning.")
        review = dispatch(reviews)
    failure = raise_finding(
        reviews,
        review,
        severity="fail",
        statement="The pinned output contradicts this count.",
        remedy="Correct the durable count.",
        operation_id="escalation",
    )
    assert failure["finding_id"] == warning["finding_id"]
    current = Findings(reviews).get("p", "s", failure["finding_id"])
    assert current["severity"] == "fail"
    assert current["statement"] == "The pinned output contradicts this count."
    assert current["remedy"] == "Correct the durable count."
    assert current["review_id"] == review
    assert current["history"][0]["payload"]["assessment"]["severity"] == "warn"
    assert current["history"][-1]["payload"]["previous_assessment"]["severity"] == "warn"
    assert current["history"][-1]["payload"]["assessment"]["severity"] == "fail"
    notices = FindingNotices(reviews)
    batch = notices.pending("p", "s", "author-1", set())
    assert len(batch) == 1
    assert batch[0]["severity"] == "fail"
    assert batch[0]["statement"] == current["statement"]
    assert notices.counts("p", "s") == {"fail:open": 1}
    raise_finding(
        reviews,
        review,
        severity="note",
        statement="A weaker later observation.",
        remedy="A weaker remedy.",
        operation_id="no-downgrade",
    )
    retained = Findings(reviews).get("p", "s", failure["finding_id"])
    assert retained["severity"] == "fail"
    assert retained["statement"] == current["statement"]
    assert retained["remedy"] == current["remedy"]
    assert retained["history"][-1]["payload"]["assessment"]["severity"] == "note"


def test_an_agents_own_fix_is_not_offered_back_to_it(store) -> None:
    """Lab 40: a response left a finding open at a new revision, and that revision was
    offered to the session's runs as a new notice, so the agent that wrote it read the
    finding and answered it again, seven times, until its run ran out of turns. A fix
    leaves the finding open with its re-check queued, and is not offered back; the user's
    reopening is still offered."""
    from sandbox_science.orchestrator.consistency.notices import FindingNotices

    reviews, _, _ = store
    claim(reviews)
    doc, review, anchors = reviewed_document(reviews)
    finding = raise_finding(reviews, review, anchors=anchors)
    reviews.finish("p", "s", review, "owner", "findings", "One contradiction.")
    notices = FindingNotices(reviews)
    assert [n["revision"] for n in notices.pending("p", "s", "author-1", set())] == [1]
    fixed = Findings(reviews).respond(
        "p",
        "s",
        {
            "finding": finding["finding_id"],
            "expected": 1,
            "action": "fix",
            "explanation": "The note now records 15.",
            "revisions": revise(reviews, doc),
            "operation_id": "fix",
        },
        MAIN,
    )
    assert (fixed["status"], fixed["revision"]) == ("open", 2)
    assert notices.pending("p", "s", "author-1", set()) == []
    assert notices.pending("p", "s", "author-2", set()) == []
    Findings(reviews).respond(
        "p",
        "s",
        {
            "finding": finding["finding_id"],
            "expected": 2,
            "action": "set",
            "status": "open",
            "explanation": "The user wants the author to look again.",
            "operation_id": "user-reopen",
        },
        USER,
    )
    assert [n["revision"] for n in notices.pending("p", "s", "author-2", set())] == [3]


def test_document_snapshot_reads_exact_revision_after_head_changes(store) -> None:
    reviews, documents, _ = store
    doc = documents.create(
        "p", name="notes", title="N", text="# Count\n\nThere are 16.\n", author=MAIN, session_id="s"
    ).document_id
    reviews.ingest_documents("p", "s")
    review = dispatch(reviews)
    pinned = anchor(reviews, review, "document")
    documents.edit_source(
        "p",
        doc,
        base=1,
        text="# Count\n\nThere are 15.\n",
        author=USER,
        reason="Correct count",
        operation_id="correct",
    )
    read = reviews.read_evidence("p", "s", review, pinned["evidence"], owner="owner")
    assert "16" in read["text"]
    assert "15" not in read["text"]
    with documents.control.read() as tx:
        db = tx.sql
        assert (
            db.execute("SELECT count(*) FROM review_reads WHERE review_id=?", (review,)).fetchone()[
                0
            ]
            == 1
        )
    reviews.ingest_documents("p", "s")
    reviews.finish("p", "s", review, "owner", "passed", "Checked the pinned count.")
    next_review = dispatch(reviews)
    assert (
        reviews.run("p", "s", next_review)["start_seq"]
        == reviews.run("p", "s", review)["end_seq"] + 1
    )


def agent_documents(documents: DocumentStore, count: int) -> None:
    for n in range(count):
        documents.create(
            "p", name=f"d{n}", title="D", text=f"Value {n}.\n", author=MAIN, session_id="s"
        )


def feed(reviews: ReviewStore) -> list[str]:
    with reviews.documents.control.read() as tx:
        rows = tx.sql.execute("SELECT source_key FROM review_feed ORDER BY seq").fetchall()
    return [row[0] for row in rows]


def test_a_document_page_and_its_cursor_commit_together(store, monkeypatch) -> None:
    reviews, documents, _ = store
    agent_documents(documents, 3)
    recorded = reviews.record_observation
    calls: list[str] = []

    def failing_third(*args: Any, **kwargs: Any) -> int:
        calls.append(args[3])
        if len(calls) == 3:
            raise RuntimeError("the store fails on the third observation")
        return recorded(*args, **kwargs)

    monkeypatch.setattr(reviews, "record_observation", failing_third)
    with pytest.raises(RuntimeError, match="third observation"):
        reviews.ingest_documents("p", "s")
    assert feed(reviews) == []  # neither the first two observations nor the cursor
    monkeypatch.undo()
    result = reviews.ingest_documents("p", "s")
    assert result["complete"]
    assert len(feed(reviews)) == 3


def test_a_document_ingest_checks_its_scope_once(store, monkeypatch) -> None:
    reviews, documents, _ = store
    agent_documents(documents, 5)
    scope = reviews.scope
    checks: list[tuple[str, str]] = []

    def counted(project: str, session: str) -> None:
        checks.append((project, session))
        scope(project, session)

    monkeypatch.setattr(reviews, "scope", counted)
    assert reviews.ingest_documents("p", "s", drain=True)["complete"]
    assert checks == [("p", "s")]
    assert len(feed(reviews)) == 5


def test_oversized_finding_group_stays_explicitly_omitted(store, monkeypatch) -> None:
    reviews, _, _ = store
    claim(reviews)
    original = dispatch(reviews)
    raised = raise_finding(reviews, original, statement="The current count is wrong. " * 100)
    reviews.finish("p", "s", original, "owner", "findings", "One large retained finding.")
    monkeypatch.setattr(storage, "MAX_ITEM_BYTES", 512)
    next_review = dispatch(reviews)
    assert not reviews.run("p", "s", next_review)["coverage_complete"]
    assert reviews.manifest("p", "s", next_review)["evidence"] == []
    assert Findings(reviews).get("p", "s", raised["finding_id"])["status"] == "open"


@pytest.mark.parametrize("action", ["fix", "dismiss"])
def test_stale_generic_reflag_preserves_pending_response_head(store, action: str) -> None:
    reviews, _, _ = store
    claim(reviews)
    doc, original, anchors = reviewed_document(reviews)
    raised = raise_finding(
        reviews, original, severity="warn", statement="Check this count.", anchors=anchors
    )
    response = Findings(reviews).respond(
        "p",
        "s",
        {
            "finding": raised["finding_id"],
            "expected": 1,
            "action": action,
            "explanation": "This exact response must survive the old review.",
            "revisions": revise(reviews, doc) if action == "fix" else [],
            "operation_id": "concurrent-response",
        },
        # The author's dismissal awaits the next review's decision, so its snapshot holds it.
        USER if action == "fix" else MAIN,
    )
    targets = reviews.confirmation_targets("p", "s")
    result = raise_finding(
        reviews,
        original,
        severity="fail",
        statement="Repeated stale assessment.",
        anchors=anchors,
        operation_id="stale-reflag",
    )
    assert result["outcome"] == "response_pending"
    assert result["revision"] == response["revision"]
    assert raise_finding(
        reviews,
        original,
        severity="fail",
        statement="Repeated stale assessment.",
        anchors=anchors,
        operation_id="stale-reflag",
    )["replayed"]
    current = Findings(reviews).get("p", "s", raised["finding_id"])
    assert current["revision"] == response["revision"]
    assert current["severity"] == "warn"
    assert current["history"][-1]["payload"]["action"] == action
    assert reviews.confirmation_targets("p", "s") == targets
    reviews.finish("p", "s", original, "owner", "findings", "The response remains pending.")
    next_review = dispatch(reviews, "confirmation" if action == "fix" else "terminal")
    copied = next(
        item
        for item in reviews.manifest("p", "s", next_review)["evidence"]
        if item["kind"] == "finding"
    )
    payload = reviews.evidence("p", "s", next_review, copied["evidence"])["payload"]
    assert payload["revision"] == response["revision"]
    assert payload["response"]["payload"]["action"] == action


def test_unadmitted_confirmation_group_falls_back_to_author_feed(store, monkeypatch) -> None:
    reviews, _, _ = store
    claim(reviews)
    doc, original, anchors = reviewed_document(reviews)
    raised = raise_finding(
        reviews, original, statement="The count is wrong. " * 100, anchors=anchors
    )
    reviews.finish("p", "s", original, "owner", "findings", "One large retained finding.")
    response = Findings(reviews).respond(
        "p",
        "s",
        {
            "finding": raised["finding_id"],
            "expected": 1,
            "action": "fix",
            "explanation": "Claim the exact changed revision.",
            "revisions": revise(reviews, doc),
            "operation_id": "claim-large-fix",
        },
        USER,
    )
    head = claim(reviews, "The final author answer.", "final-answer")
    monkeypatch.setattr(storage, "MAX_ITEM_BYTES", 512)
    fallback = dispatch(reviews, "confirmation")
    record = reviews.run("p", "s", fallback)
    assert record["kind"] == "terminal"
    assert record["end_seq"] == head
    assert not record["coverage_complete"]
    reviews.finish("p", "s", fallback, "owner", "inconclusive", "Fix evidence did not fit.")
    assert not reviews.progress("p", "s")["remaining"]
    # The re-check that did not fit stays queued, its try recorded as one the snapshot's
    # bounds ended, so that a re-check that never fits runs out its tries (CR-42 as amended).
    tried = Findings(reviews).get("p", "s", raised["finding_id"])
    assert tried["latest_recheck"]["limit"] == "snapshot"
    assert reviews.confirmation_targets("p", "s") == [
        (raised["finding_id"], response["revision"] + 1)
    ]


@pytest.mark.asyncio
async def test_reviewer_has_no_execution_or_editing_tools(store) -> None:
    reviews, documents, _ = store
    claim(reviews)
    review = dispatch(reviews)
    evidence = anchor(reviews, review)["evidence"]
    denied = ["shell", "python", "document_patch", "web_fetch", "delegate", "permission_decide"]
    model = ScriptedModel.from_json(
        [
            {
                "tool_calls": [
                    {"name": n, "arguments": {"script": "touch should-not-exist"}} for n in denied
                ]
            },
            {"tool_calls": [{"name": "review_read", "arguments": {"evidence": evidence}}]},
            {
                "tool_calls": [
                    {
                        "name": "review_checked",
                        "arguments": {
                            "statement": "The transcript is present.",
                            "evidence": [evidence],
                        },
                    }
                ]
            },
            {
                "text": json.dumps(
                    {
                        "outcome": "passed",
                        "summary": "No inconsistency in the checked transcript.",
                        "cap_reached": False,
                    }
                )
            },
        ]
    )
    await ReviewerRunner(reviews, "p", "s", review, "owner", model).run()
    assert reviews.run("p", "s", review)["state"] == "passed"
    with documents.control.read() as tx:
        db = tx.sql
        records = [
            json.loads(r[0])
            for r in db.execute(
                "SELECT payload FROM review_records WHERE kind='tool' AND review_id=?", (review,)
            )
        ]
    assert [r["tool"] for r in records if r["result"].get("error") == "tool_not_granted"] == denied
    assert not (documents.path.parent / "should-not-exist").exists()


@pytest.mark.asyncio
async def test_a_reviewers_summary_and_checked_statements_hold_no_hidden_text(store) -> None:
    """Threat model, A3: the review list shows the summary and the record its checked
    statements; a refusal names the character, and the reviewer writes it again."""
    reviews, documents, _ = store
    claim(reviews)
    review = dispatch(reviews)
    evidence = anchor(reviews, review)["evidence"]
    hidden = "The transcript " + chr(0x202E) + "is present."

    def checked(statement: str) -> dict[str, object]:
        return {
            "tool_calls": [
                {
                    "name": "review_checked",
                    "arguments": {"statement": statement, "evidence": [evidence]},
                }
            ]
        }

    def finish(summary: str) -> dict[str, object]:
        return {"text": json.dumps({"outcome": "passed", "summary": summary, "cap_reached": False})}

    model = ScriptedModel.from_json(
        [
            {"tool_calls": [{"name": "review_read", "arguments": {"evidence": evidence}}]},
            checked(hidden),
            checked("The transcript is present.\r\nNothing else."),
            finish("No inconsistency" + chr(0x200B) + "."),
            finish("No inconsistency\r\nin the checked transcript."),
        ]
    )
    await ReviewerRunner(reviews, "p", "s", review, "owner", model).run()
    run = reviews.run("p", "s", review)
    assert (run["state"], run["summary"]) == (
        "passed",
        "No inconsistency\nin the checked transcript.",
    )
    with documents.control.read() as tx:
        records = [
            (kind, json.loads(payload))
            for kind, payload in tx.sql.execute(
                "SELECT kind,payload FROM review_records WHERE review_id=? ORDER BY rowid",
                (review,),
            )
        ]
    refused = [p["result"] for k, p in records if k == "tool" and "error" in p["result"]]
    assert refused[0]["message"].startswith("the statement holds U+202E")
    statements = [p["checked"]["statement"] for k, p in records if k == "checked"]
    assert statements == ["The transcript is present.\nNothing else."]
    retry = [m for m in model.requests[-1] if m["role"] == "user"][-1]["content"]
    assert retry.startswith("Your final output was refused: the summary holds U+200B")


def test_value_finding_has_pinned_document_and_log_anchors(store) -> None:
    reviews, documents, _ = store
    doc = documents.create(
        "p", name="count", title="N", text="There are 16.\n", author=MAIN, session_id="s"
    ).document_id
    reviews.ingest_documents("p", "s")
    reviews.observe(
        "p",
        "s",
        "exe-1",
        "execution",
        {"execution": "exe-1", "attempt": "attempt-1"},
        {"stdout": "nonzero_ok = 15\n", "stderr": ""},
        effects=True,
    )
    review = dispatch(reviews)
    a = anchor(reviews, review, "document")
    a["block"] = documents.mapped("p", doc, 1).block_ids[0]
    log = {
        **anchor(reviews, review, "execution"),
        "stream": "stdout",
        "first_line": 1,
        "last_line": 1,
    }
    finding = raise_finding(reviews, review, anchors=[a, log])
    assert finding["status"] == "open"
    saved = Findings(reviews).get("p", "s", finding["finding_id"])
    assert saved["anchors"][0]["locator"]["revision"] == 1
    assert saved["anchors"][1]["locator"]["attempt"] == "attempt-1"
    with pytest.raises(DocumentError, match="outside the pinned"):
        raise_finding(reviews, review, anchors=[{**log, "last_line": 2}], operation_id="bad-log")


def test_a_malformed_response_says_where_and_the_tool_gives_the_shapes(store) -> None:
    """In lab 38 the main agent cited evidence by document and block, and was told only
    'invalid finding response', twice. The refusal now names the field, and the tool's
    schema gives the shapes of evidence anchors and changed revisions."""
    reviews, _, _ = store
    claim(reviews)
    review = dispatch(reviews)
    finding = raise_finding(reviews, review)
    reviews.finish("p", "s", review, "owner", "findings", "One contradiction.")
    response = {
        "finding": finding["finding_id"],
        "expected": 1,
        "action": "dismiss",
        "explanation": "The document now quotes the page.",
        "evidence": [{"document": "doc-1", "revision": 2, "block": "b2"}],
        "operation_id": "respond",
    }
    with pytest.raises(DocumentError, match=r"invalid finding response: evidence\.0\.evidence"):
        Findings(reviews).respond("p", "s", response, MAIN)
    (spec,) = [s for s in AUTHOR_SPECS if s.name == "review_respond"]
    properties = spec.parameters["properties"]
    assert properties["evidence"]["items"]["required"] == ["evidence"]
    assert {"block", "math", "first_line", "last_line"} <= set(
        properties["evidence"]["items"]["properties"]
    )
    pair = properties["revisions"]["items"]
    assert (pair["minItems"], pair["maxItems"]) == (2, 2)


def test_fix_requires_main_or_user_and_confirmation_grant(store) -> None:
    reviews, _, _ = store
    claim(reviews)
    doc, review, anchors = reviewed_document(reviews)
    finding = raise_finding(reviews, review, anchors=anchors)
    reviews.finish("p", "s", review, "owner", "findings", "One contradiction.")
    response = {
        "finding": finding["finding_id"],
        "expected": 1,
        "action": "fix",
        "explanation": "Corrected the count.",
        "revisions": revise(reviews, doc, "The recorded count is 15.\n"),
        "operation_id": "respond",
    }
    delegated = MAIN.model_copy(update={"role": "delegated"})
    with pytest.raises(DocumentError, match="only the user"):
        Findings(reviews).respond("p", "s", response, delegated)
    with pytest.raises(DocumentError, match="cannot set a finding's status"):
        Findings(reviews).respond("p", "s", {**response, "action": "set", "status": "fixed"}, MAIN)
    result = Findings(reviews).respond("p", "s", response, MAIN)
    assert result["status"] == "open"
    assert Findings(reviews).get("p", "s", finding["finding_id"])["recheck"]["cause"] == "fix"
    assert Findings(reviews).respond("p", "s", response, MAIN)["replayed"]
    confirm = dispatch(reviews, "confirmation")
    finding_evidence = next(
        i for i in reviews.manifest("p", "s", confirm)["evidence"] if i["kind"] == "finding"
    )
    pinned = reviews.evidence("p", "s", confirm, finding_evidence["evidence"])
    assert pinned["payload"]["response"]["payload"]["explanation"] == "Corrected the count."
    read_confirmation(reviews, confirm)
    result = Findings(reviews).decide(
        "p",
        "s",
        confirm,
        "owner",
        {
            "finding": finding["finding_id"],
            "expected": 2,
            "decision": "resolved",
            "explanation": "The pinned revision now agrees.",
            "anchors": [anchor(reviews, confirm, "document", revision=2)],
            "operation_id": "confirm",
        },
    )
    assert result["status"] == "fixed"
    assert [
        h["status"] for h in Findings(reviews).get("p", "s", finding["finding_id"])["history"]
    ] == ["open", "open", "fixed"]


def test_missing_evidence_is_open_and_never_a_fail_notice(store) -> None:
    """A finding on missing evidence is open, says so in its first history record, and
    never interrupts the author (CR-6 as CR-47 maps ``inconclusive``)."""
    reviews, documents, _ = store
    claim(reviews)
    review = dispatch(reviews)
    finding = raise_finding(reviews, review, assessment="missing_evidence")
    assert finding["status"] == "open"
    first = Findings(reviews).get("p", "s", finding["finding_id"])["history"][0]
    assert first["payload"]["missing_evidence"] is True
    with documents.control.read() as tx:
        db = tx.sql
        assert db.execute("SELECT count(*) FROM review_notices").fetchone()[0] == 0


def test_finding_and_reported_caps_remain_capped_at_finish(store) -> None:
    reviews, _, _ = store
    reviews.configure("p", "s", ReviewConfig(max_findings=1))
    claim(reviews)
    review = dispatch(reviews)
    raise_finding(reviews, review)
    assert raise_finding(reviews, review, operation_id="over-cap")["cap_reached"]
    reviews.finish("p", "s", review, "owner", "findings", "A finding was retained.")
    assert reviews.run("p", "s", review)["state"] == "capped"
    assert reviews.run("p", "s", review)["cap_reached"]
    # The cap bounds what a review reports, not what its verdict covers: its window is
    # not reviewed again (CR-19, CR-31 as amended).
    assert reviews.progress("p", "s")["watermark"] == 1
    assert reviews.run("p", "s", review)["coverage"]["through"] == 1
    claim(reviews, "A later claim.", "m2")
    another = dispatch(reviews)
    reviews.finish("p", "s", another, "owner", "passed", "Bound reached.", cap_reached=True)
    assert reviews.run("p", "s", another)["state"] == "capped"
    assert reviews.progress("p", "s")["watermark"] == 2


def test_failed_and_dropped_windows_retry_without_skipping_new_work(store) -> None:
    reviews, _documents, now = store
    first = claim(reviews)
    review = dispatch(reviews)
    claim(reviews, "Later claim", "m2")
    reviews.finish("p", "s", review, "owner", "failed", "Reviewer unavailable.")
    retry = dispatch(reviews)
    assert reviews.run("p", "s", retry)["end_seq"] == first
    now[0] += 121
    assert reviews.recover("p", "s") == 1
    assert reviews.run("p", "s", retry)["state"] == "dropped"
    third = dispatch(reviews)
    reviews.finish("p", "s", third, "owner", "failed", "Third failure.")
    listed = reviews.listing("p", "s")
    assert listed["unreviewed"] == []
    assert reviews.progress("p", "s")["watermark"] == 0
    assert reviews.progress("p", "s")["retry_end"] == first
    assert not reviews.due("p", "s")
    now[0] += 300
    next_review = dispatch(reviews)
    assert reviews.run("p", "s", next_review)["start_seq"] == 1
    assert reviews.manifest("p", "s", next_review)["evidence"][0]["locator"]["run"] == "author-1"


def test_checkpoint_interval_and_one_running_review_merge_window(store) -> None:
    reviews, _, now = store
    reviews.observe("p", "s", "d1", "document", {}, {"value": 1}, characters=2000)
    assert reviews.due("p", "s")
    first = dispatch(reviews, "checkpoint")
    now[0] += 30
    reviews.observe("p", "s", "d2", "document", {}, {"value": 2}, characters=1000)
    now[0] += 20
    reviews.observe("p", "s", "d3", "document", {}, {"value": 3}, characters=1000)
    assert not reviews.due("p", "s")
    assert (
        reviews.dispatch(
            "p", "s", "checkpoint", author_run="author-1", owner="other", alias="reviewer"
        )
        is None
    )
    now[0] += 10
    reviews.finish("p", "s", first, "owner", "passed", "Checked.")
    assert not reviews.due("p", "s")
    now[0] += 60
    assert reviews.due("p", "s")
    second = dispatch(reviews, "checkpoint")
    assert reviews.run("p", "s", second)["start_seq"] == reviews.run("p", "s", first)["end_seq"] + 1
    assert len(reviews.manifest("p", "s", second)["evidence"]) == 3


def test_snapshot_byte_prefix_keeps_overflow_for_next_window(store, monkeypatch) -> None:
    reviews, _, _ = store
    monkeypatch.setattr(storage, "MAX_SNAPSHOT_BYTES", 2000)
    for i in range(6):
        claim(reviews, "x" * 900, f"m{i}")
    covered = []
    for _ in range(6):
        review = dispatch(reviews)
        run = reviews.run("p", "s", review)
        covered.append((run["start_seq"], run["end_seq"]))
        reviews.finish("p", "s", review, "owner", "inconclusive", "Bounded prefix checked.")
    assert covered == [(n, n) for n in range(1, 7)]


@pytest.mark.parametrize("bad", [{}, [], True, 1.5, "x" * 100000])
def test_malformed_scope_cursors_are_refused(store, bad: Any) -> None:
    reviews, _, _ = store
    claim(reviews)
    review = dispatch(reviews)
    for fn in (
        lambda: reviews.manifest("p", "s", review, after=bad),
        lambda: reviews.listing("p", "s", after=bad),
        lambda: reviews.evidence("p", "s", review, bad),
        lambda: Findings(reviews).listing("p", "s", after=bad),
    ):
        with pytest.raises(DocumentError):
            fn()


def test_concurrent_budget_reservations_and_usage_are_idempotent(store) -> None:
    reviews, _documents, _ = store
    reviews.configure("p", "s", ReviewConfig(calls_per_hour=1))
    claim(reviews)
    review = dispatch(reviews)
    with ThreadPoolExecutor(max_workers=10) as executor:
        reserved = list(
            executor.map(
                lambda _: reviews.reserve_call("p", "s", review, 100, owner="owner"), range(20)
            )
        )
    assert len([r for r in reserved if r is not None]) == 1
    call = next(r for r in reserved if r is not None)
    reviews.call_usage(
        "p", "s", review, call, model="resolved", input_tokens=2, output_tokens=3, owner="owner"
    )
    reviews.call_usage(
        "p", "s", review, call, model="resolved", input_tokens=2, output_tokens=3, owner="owner"
    )
    assert reviews.run("p", "s", review)["input_tokens"] == 2
    assert reviews.run("p", "s", review)["output_tokens"] == 3


def test_a_recheck_queues_only_when_the_anchored_block_changes_and_never_fixes(store) -> None:
    """A replaced revision no longer supersedes a finding: a change to another block
    queues nothing, and a change to the anchored block queues the finding's re-check,
    leaving it open and never fixed (CR-28 as decided, CR-42)."""
    reviews, documents, _ = store
    doc = documents.create(
        "p",
        name="notes",
        title="N",
        text="# Count\n\nThere are 16.\n\nOther text.\n",
        author=MAIN,
        session_id="s",
    ).document_id
    reviews.ingest_documents("p", "s")
    review = dispatch(reviews)
    block = documents.mapped("p", doc, 1).block_ids[1]
    finding = raise_finding(
        reviews, review, anchors=[{**anchor(reviews, review, "document"), "block": block}]
    )
    documents.edit_source(
        "p",
        doc,
        base=1,
        text="# Count\n\nThere are 16.\n\nNew unrelated text.\n",
        author=USER,
        reason="Other block",
        operation_id="unrelated",
    )
    assert Findings(reviews).queue_rechecks("p", "s") == 0
    unchanged = Findings(reviews).get("p", "s", finding["finding_id"])
    assert (unchanged["status"], unchanged["recheck"]) == ("open", None)
    documents.edit_source(
        "p",
        doc,
        base=2,
        text="# Count\n\nThere are 15.\n\nNew unrelated text.\n",
        author=USER,
        reason="Changed anchored block",
        operation_id="change",
    )
    assert Findings(reviews).queue_rechecks("p", "s") == 1
    final = Findings(reviews).get("p", "s", finding["finding_id"])
    assert final["status"] == "open"
    assert final["recheck"]["cause"] == "revision"
    assert [place["document"]["revision"] for place in final["recheck"]["places"]] == [3]
    assert all(h["status"] != "fixed" for h in final["history"])


def test_confirmation_retains_original_and_response_evidence_with_exact_ids(store) -> None:
    """A fix that cites a later revision another review pinned keeps that evidence's ID in
    the confirmation, beside the finding's original evidence (CR-42)."""
    reviews, documents, _ = store
    claim(reviews)
    reviews.observe(
        "p",
        "s",
        "original-output",
        "execution",
        {"execution": "exe-original"},
        {"stdout": "nonzero_ok = 15\n", "stderr": ""},
        effects=True,
    )
    doc, original, anchors = reviewed_document(reviews, "The claim says 16 nonzero.\n")
    log = anchor(reviews, original, "execution")
    finding = raise_finding(reviews, original, anchors=[log, *anchors])
    reviews.finish("p", "s", original, "owner", "findings", "Original output disagrees.")
    # The main agent's revision enters the author feed, and the next review pins it.
    documents.patch(
        "p", doc, base=1, reason="Use the checked count.", author=MAIN, operation_id="r2",
        operations=[
            {"op": "replace", "block": documents.mapped("p", doc, 1).block_ids[0],
             "markdown": "checked = 15"}
        ],
    )  # fmt: skip
    reviews.ingest_documents("p", "s")
    response_review = dispatch(reviews)
    changed = anchor(reviews, response_review, "document", revision=2)
    reviews.finish("p", "s", response_review, "owner", "passed", "Pinned response revision.")
    Findings(reviews).respond(
        "p",
        "s",
        {
            "finding": finding["finding_id"],
            "expected": 1,
            "action": "fix",
            "explanation": "Updated the claim using this output.",
            "evidence": [changed],
            "operation_id": "fix-output",
        },
        MAIN,
    )
    confirmation = dispatch(reviews, "confirmation")
    manifest = reviews.manifest("p", "s", confirmation, limit=20)["evidence"]
    ids = [item["evidence"] for item in manifest]
    assert ids.count(log["evidence"]) == ids.count(changed["evidence"]) == 1
    assert (
        "nonzero_ok = 15"
        in reviews.read_evidence("p", "s", confirmation, log["evidence"], owner="owner")["text"]
    )
    assert (
        "checked = 15"
        in reviews.read_evidence("p", "s", confirmation, changed["evidence"], owner="owner")["text"]
    )
    foreign = reviews.dispatch(
        "p", "other", "terminal", author_run="other", owner="other", alias="r"
    )
    assert foreign is not None
    with pytest.raises(DocumentError, match="outside this snapshot"):
        reviews.evidence("p", "other", foreign, log["evidence"])


def test_a_recheck_snapshot_retains_old_and_user_replacement_revision(store) -> None:
    """A user's later revision queues the finding's re-check, and the next snapshot holds
    both the reviewed revision and its replacement (CR-42)."""
    reviews, documents, _ = store
    doc = documents.create(
        "p", name="replace", title="N", text="There are 16.\n", author=MAIN, session_id="s"
    ).document_id
    reviews.ingest_documents("p", "s")
    original = dispatch(reviews)
    old = anchor(reviews, original, "document")
    finding = raise_finding(reviews, original, anchors=[old])
    reviews.finish("p", "s", original, "owner", "findings", "Count finding.")
    documents.edit_source(
        "p",
        doc,
        base=1,
        text="There are 15.\n",
        author=USER,
        reason="New count",
        operation_id="user-replacement",
    )
    assert Findings(reviews).queue_rechecks("p", "s") == 1
    current = dispatch(reviews)
    evidence = reviews.manifest("p", "s", current, limit=20)["evidence"]
    replacement = next(
        item for item in evidence if item["kind"] == "document" and item["locator"]["revision"] == 2
    )
    assert "15" in reviews.read_evidence("p", "s", current, replacement["evidence"])["text"]
    assert "16" in reviews.read_evidence("p", "s", current, old["evidence"])["text"]
    queued = Findings(reviews).get("p", "s", finding["finding_id"])
    assert (queued["status"], queued["recheck"]["places"][0]["document"]["revision"]) == (
        "open",
        2,
    )


def context_for(store: ReviewStore):
    from sandbox_science.contracts import ExecutionContext

    project = ProjectStore(store.documents.path.parent).get("p")
    return ExecutionContext(
        project_id="p", session_id="s", environment_id=project.sessions["s"].environment_id
    )


def test_confirmation_does_not_clear_or_replace_failed_author_window(store) -> None:
    reviews, _, _ = store
    claim(reviews)
    doc, initial, anchors = reviewed_document(reviews)
    finding = raise_finding(reviews, initial, anchors=anchors)
    reviews.finish("p", "s", initial, "owner", "findings", "Original finding.")
    second = claim(reviews, "Second claim", "m2")
    failed = dispatch(reviews)
    reviews.finish("p", "s", failed, "owner", "failed", "Window must retry exactly.")
    Findings(reviews).respond(
        "p",
        "s",
        {
            "finding": finding["finding_id"],
            "expected": 1,
            "action": "fix",
            "explanation": "Changed the evidence.",
            "revisions": revise(reviews, doc),
            "operation_id": "new-fix",
        },
        MAIN,
    )
    claim(reviews, "Later claim", "m3")
    for _ in range(3):
        confirmation = dispatch(reviews, "confirmation")
        reviews.finish("p", "s", confirmation, "owner", "failed", "Confirmation unavailable.")
        assert reviews.progress("p", "s")["retry_end"] == second
    assert (
        reviews.dispatch("p", "s", "confirmation", author_run="author-1", owner="owner", alias="r")
        is None
    )
    retry = dispatch(reviews)
    assert reviews.run("p", "s", retry)["end_seq"] == second


def test_confirmation_with_an_omitted_exact_target_stays_incomplete(store, monkeypatch) -> None:
    reviews, _documents, _ = store
    doc, initial, anchors = reviewed_document(reviews)
    findings = [
        raise_finding(reviews, initial, category=category, operation_id=category, anchors=anchors)
        for category in ("contradicting_value", "method")
    ]
    reviews.finish("p", "s", initial, "owner", "findings", "Two distinct pinned findings.")
    fixed = revise(reviews, doc)
    for finding in findings:
        Findings(reviews).respond(
            "p",
            "s",
            {
                "finding": finding["finding_id"],
                "expected": 1,
                "action": "fix",
                "explanation": "The pinned claim was corrected.",
                "revisions": fixed,
                "operation_id": finding["finding_id"],
            },
            MAIN,
        )
    # One finding plus its reviewed and fixed revisions fits; the second finding cannot.
    monkeypatch.setattr(storage, "MAX_SNAPSHOT_ITEMS", 3)
    confirmation = dispatch(reviews, "confirmation")
    assert reviews.run("p", "s", confirmation)["kind"] == "confirmation"
    assert not reviews.run("p", "s", confirmation)["coverage_complete"]
    manifest = reviews.manifest("p", "s", confirmation)["evidence"]
    assert sum(item["kind"] == "finding" for item in manifest) == 1
    with reviews.documents.control.read() as tx:
        db = tx.sql
        assert (
            db.execute(
                "SELECT count(*) FROM review_confirmation_targets WHERE review_id=?",
                (confirmation,),
            ).fetchone()[0]
            == 1
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("original_complete", "checked"), [(True, True), (False, True), (True, False)]
)
async def test_confirmation_coverage_is_independent_of_failed_author_window(
    store, original_complete: bool, checked: bool
) -> None:
    """A confirmation's coverage is that of the finding's evidence and its fix's later
    revision, not of the failed author window it leaves to retry."""
    reviews, documents, _ = store
    reviews.observe(
        "p",
        "s",
        "original",
        "execution",
        {"execution": "original"},
        {"stdout": "count = 15\n", "stderr": ""},
        complete=original_complete,
        effects=True,
    )
    doc, initial, anchors = reviewed_document(reviews)
    original = anchor(reviews, initial, "execution")
    finding = raise_finding(reviews, initial, anchors=[original, *anchors])
    reviews.finish("p", "s", initial, "owner", "findings", "Original count finding.")
    assert claim(reviews, "Later author work", "pending-work") == 3
    failed = dispatch(reviews)
    reviews.finish("p", "s", failed, "owner", "failed", "Unavailable main-window reviewer.")
    response = Findings(reviews).respond(
        "p",
        "s",
        {
            "finding": finding["finding_id"],
            "expected": 1,
            "action": "fix",
            "explanation": "The corrected claim agrees with the pinned original output.",
            "revisions": revise(reviews, doc),
            "operation_id": "claim-count-fix",
        },
        MAIN,
    )
    confirmation = dispatch(reviews, "confirmation")
    record = reviews.run("p", "s", confirmation)
    assert bool(record["coverage_complete"]) == original_complete
    items = reviews.manifest("p", "s", confirmation, limit=20)["evidence"]
    ids = [item["evidence"] for item in items]
    assert all(a["evidence"] in ids for a in (original, *anchors))
    fixed = anchor(reviews, confirmation, "document", revision=2)
    decisions = [
        {
            "name": "review_decide",
            "arguments": {
                "finding": finding["finding_id"],
                "expected": response["revision"],
                "decision": "resolved",
                "explanation": "The pinned original output agrees with the corrected revision.",
                "anchors": [fixed],
                "operation_id": "confirm-count-fix",
            },
        }
    ]
    if checked:
        decisions.insert(
            0,
            {
                "name": "review_checked",
                "arguments": {
                    "statement": "The corrected count agrees with the pinned output.",
                    "evidence": ids,
                },
            },
        )
    model = ScriptedModel.from_json(
        [
            {"tool_calls": [{"name": "review_manifest", "arguments": {}}]},
            {
                "tool_calls": [
                    {"name": "review_read", "arguments": {"evidence": item}} for item in ids
                ]
            },
            {"tool_calls": decisions},
            {
                "text": json.dumps(
                    {
                        "outcome": "passed",
                        "summary": "The exact claimed count correction was checked.",
                        "cap_reached": False,
                    }
                )
            },
        ]
    )
    await ReviewerRunner(reviews, "p", "s", confirmation, "owner", model).run()
    # A window read whole passes though an item was cut short; its coverage stays
    # incomplete (CR-49).
    assert reviews.run("p", "s", confirmation)["state"] == ("passed" if checked else "inconclusive")
    assert Findings(reviews).get("p", "s", finding["finding_id"])["status"] == "fixed"
    with documents.control.read() as tx:
        db = tx.sql
        assert tuple(
            db.execute(
                "SELECT watermark,retry_end,failures FROM review_windows "
                "WHERE project='p' AND session='s'"
            ).fetchone()
        ) == (2, 3, 1)
    retry = dispatch(reviews)
    assert reviews.run("p", "s", retry)["start_seq"] == 3
    assert reviews.run("p", "s", retry)["end_seq"] == 3


@pytest.mark.asyncio
async def test_cancelled_terminal_wait_requeues_consumed_user_input(store) -> None:
    import asyncio
    import contextlib

    from sandbox_science.orchestrator.consistency.controller import ReviewController

    reviews, _, _ = store
    queue: asyncio.Queue[str] = asyncio.Queue()
    queue.put_nowait("Preserve this new user turn")
    controller = ReviewController(
        reviews, context_for(reviews), run_id="author-1", model=None, alias=None, messages=queue
    )

    async def block() -> None:
        await asyncio.Event().wait()

    blocker = asyncio.create_task(block())
    waiter = asyncio.create_task(controller._wait(blocker))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert queue.get_nowait() == "Preserve this new user turn"
    blocker.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await blocker


@pytest.mark.asyncio
async def test_terminal_drains_prior_document_events_and_classifies_neutral_answer(store) -> None:
    from sandbox_science.orchestrator.consistency.controller import ReviewController

    reviews, documents, _ = store
    with documents.control.write() as tx:
        db = tx.sql
        db.executemany(
            "INSERT INTO control_events(time,kind,producer,project,session,subject_type,"
            "subject_id,payload) VALUES('2026-01-01T00:00:00+00:00','document.read','test','p',"
            "'other','document','unrelated','{}')",
            [() for _ in range(250)],
        )
    documents.create(
        "p", name="terminal", title="N", text="A report.\n", author=MAIN, session_id="s"
    )
    # A configured alias whose model is unavailable: each window fails (CR-F10).
    controller = ReviewController(
        reviews, context_for(reviews), run_id="author-1", model=None, alias="reviewer"
    )
    summary = await controller.terminal([], "Here is the report.")
    assert summary["classifier"]["effects"]
    assert summary["classifier"]["document_ingestion"]["complete"]
    assert summary["outcome"] == "failed"
    assert summary["pending"]


@pytest.mark.asyncio
async def test_with_no_reviewer_configured_reviews_are_off_and_say_so_once(store) -> None:
    """Lab 43's B6: with no reviewer alias, every safe point recorded a failed review.
    With no reviewer configured, reviews are off (CR-35 as amended): none is dispatched
    or failed, and the session's review list says so, recorded once, until a review is
    dispatched again."""
    from sandbox_science.orchestrator.consistency.controller import REVIEWS_OFF, ReviewController

    reviews, documents, _ = store
    documents.create(
        "p", name="terminal", title="N", text="A report.\n", author=MAIN, session_id="s"
    )
    for run in ("author-1", "author-2"):
        controller = ReviewController(
            reviews, context_for(reviews), run_id=run, model=None, alias=None
        )
        reviews.request("p", "s")  # a review is due at each safe point
        await controller.safe_point([])
        await controller.safe_point([])
        summary = await controller.terminal([], "The report is done.")
        assert summary["off"] == REVIEWS_OFF
        assert "outcome" not in summary
        assert not summary.get("pending")
    listed = reviews.listing("p", "s")
    assert listed["reviews"] == []
    assert listed["off"]["reason"] == REVIEWS_OFF
    with documents.control.read() as tx:
        said = reviews.review_log.recent(tx.sql, "p", "s", "review.off", 10)
    assert len(said) == 1
    # A review dispatched later, with a reviewer, ends it; off again, it says so again.
    dispatch(reviews)
    assert reviews.listing("p", "s")["off"] is None
    assert reviews.off("p", "s", REVIEWS_OFF)
    assert not reviews.off("p", "s", REVIEWS_OFF)


@pytest.mark.asyncio
async def test_final_provider_usage_over_budget_is_capped(store) -> None:
    """An operator's optional review token budget still caps (D102: none by default)."""
    reviews, _, _ = store
    reviews.defaults = ReviewConfig(token_budget=400000)
    claim(reviews)
    review = dispatch(reviews)
    evidence = anchor(reviews, review)["evidence"]
    from sandbox_science.orchestrator.model import ModelTurn

    from .scripted import ToolCall

    class Overspend:
        calls = 0

        async def complete(self, messages, tools):
            self.calls += 1
            if self.calls == 1:
                return ModelTurn(
                    None,
                    (
                        ToolCall(
                            "check",
                            "review_checked",
                            json.dumps({"statement": "Checked", "evidence": [evidence]}),
                        ),
                    ),
                )
            return ModelTurn(
                json.dumps({"outcome": "passed", "summary": "Checked", "cap_reached": False}),
                input_tokens=400000,
                output_tokens=100,
            )

    await ReviewerRunner(reviews, "p", "s", review, "owner", Overspend()).run()
    assert reviews.run("p", "s", review)["state"] == "capped"


@pytest.mark.asyncio
async def test_a_review_has_no_token_stop_by_default(store) -> None:
    """D102: the reviewer's calls are accounted under its role; only the gateway's
    budget stops their spending."""
    reviews, _, _ = store
    claim(reviews)
    review = dispatch(reviews)
    evidence = anchor(reviews, review)["evidence"]
    from sandbox_science.orchestrator.model import ModelTurn

    from .scripted import ToolCall

    class Overspend:
        calls = 0

        async def complete(self, messages, tools):
            self.calls += 1
            if self.calls == 1:
                return ModelTurn(
                    None,
                    (
                        ToolCall(
                            "check",
                            "review_checked",
                            json.dumps({"statement": "Checked", "evidence": [evidence]}),
                        ),
                    ),
                )
            return ModelTurn(
                json.dumps({"outcome": "passed", "summary": "Checked", "cap_reached": False}),
                input_tokens=4_000_000,
                output_tokens=100,
            )

    await ReviewerRunner(reviews, "p", "s", review, "owner", Overspend()).run()
    run = reviews.run("p", "s", review)
    assert run["state"] == "passed"
    assert run["input_tokens"] >= 4_000_000


@pytest.mark.asyncio
async def test_warn_checkpoint_delivers_counts_without_statement(store) -> None:
    from sandbox_science.orchestrator.consistency.controller import ReviewController
    from sandbox_science.orchestrator.loop import run_task
    from sandbox_science.orchestrator.tools import Toolbox
    from sandbox_science.orchestrator.worker_client import WorkerClient

    reviews, _, _ = store
    claim(reviews)
    prior = dispatch(reviews)
    raise_finding(
        reviews, prior, severity="warn", statement="Private warning body must not be injected."
    )
    reviews.finish("p", "s", prior, "owner", "findings", "Warning.")
    reviews.configure("p", "s", ReviewConfig(enabled=False))
    model = ScriptedModel.from_json([{"text": "A conversational answer."}])
    controller = ReviewController(
        reviews, context_for(reviews), run_id="next", model=None, alias=None
    )
    async with WorkerClient("http://127.0.0.1:1", "synthetic-token") as client:
        transcript = await run_task(
            model,
            Toolbox(client, context_for(reviews), reviews=controller),
            "Continue",
            run_id="next",
            max_turns=1,
        )
    sent = json.dumps(model.requests[0])
    assert "warn:open" in sent
    assert "Private warning body" not in sent
    assert sorted(transcript.delivered_ids("reviews")) == []


@pytest.mark.asyncio
async def test_late_final_turn_notice_remains_pending_for_next_run(store) -> None:
    from sandbox_science.orchestrator.consistency.controller import ReviewController
    from sandbox_science.orchestrator.consistency.notices import FindingNotices
    from sandbox_science.orchestrator.loop import run_task
    from sandbox_science.orchestrator.model import ModelTurn
    from sandbox_science.orchestrator.tools import Toolbox
    from sandbox_science.orchestrator.worker_client import WorkerClient

    reviews, _, _ = store

    class Late:
        async def complete(self, messages, tools):
            review = dispatch(reviews)
            raise_finding(reviews, review)
            reviews.finish("p", "s", review, "owner", "findings", "Late finding.")
            return ModelTurn("Here is the answer.")

    controller = ReviewController(
        reviews, context_for(reviews), run_id="late", model=None, alias=None
    )
    async with WorkerClient("http://127.0.0.1:1", "synthetic-token") as client:
        transcript = await run_task(
            Late(),
            Toolbox(client, context_for(reviews), reviews=controller),
            "Continue",
            run_id="late",
            max_turns=1,
        )
    assert sorted(transcript.delivered_ids("reviews")) == []
    assert FindingNotices(reviews).pending("p", "s", "next", set())


@pytest.mark.asyncio
async def test_persistent_owner_keeps_review_running_when_new_input_arrives(store) -> None:
    import asyncio

    from sandbox_science.orchestrator.consistency.controller import ReviewController
    from sandbox_science.orchestrator.loop import run_task
    from sandbox_science.orchestrator.model import ModelTurn
    from sandbox_science.orchestrator.tools import Toolbox
    from sandbox_science.orchestrator.worker_client import WorkerClient

    reviews, _, _ = store
    entered, release = asyncio.Event(), asyncio.Event()

    class Blocking:
        async def complete(self, messages, tools):
            entered.set()
            await release.wait()
            return ModelTurn(
                json.dumps(
                    {
                        "outcome": "inconclusive",
                        "summary": "No pinned check completed.",
                        "cap_reached": False,
                    }
                )
            )

    queue: asyncio.Queue[str] = asyncio.Queue()
    controller = ReviewController(
        reviews,
        context_for(reviews),
        run_id="new-input",
        model=Blocking(),
        alias="isolated-reviewer",
        messages=queue,
        persistent=True,
    )
    async with WorkerClient("http://127.0.0.1:1", "synthetic-token") as client:
        task = asyncio.create_task(
            run_task(
                ScriptedModel.from_json([{"text": "Done."}]),
                Toolbox(client, context_for(reviews), reviews=controller),
                "Finish",
                run_id="new-input",
            )
        )
        await entered.wait()
        queue.put_nowait("Start the next user turn now.")
        transcript = await asyncio.wait_for(task, 2)
        assert transcript.stopped == "user_message"
        assert transcript.summaries["reviews"]["user_message"] == "Start the next user turn now."
        assert controller.task is not None
        assert not controller.task.done()
        assert reviews.run("p", "s", controller.review_ids[-1])["state"] == "running"
        release.set()
        await controller.task
        await controller.close()


@pytest.mark.asyncio
async def test_finding_notice_acknowledgement_requires_saved_successful_model_turn(
    store, monkeypatch
) -> None:
    import argparse
    from datetime import UTC, datetime

    from sandbox_science.contracts import ErrorKind
    from sandbox_science.orchestrator.consistency.controller import ReviewController, Reviews
    from sandbox_science.orchestrator.consistency.notices import FindingNotices
    from sandbox_science.orchestrator.loop import run_task
    from sandbox_science.orchestrator.projects import ProjectError
    from sandbox_science.orchestrator.tools import Toolbox
    from sandbox_science.orchestrator.worker_client import WorkerClient

    reviews, documents, _ = store
    claim(reviews)
    review = dispatch(reviews)
    raise_finding(reviews, review)
    reviews.finish("p", "s", review, "owner", "findings", "A finding.")
    reviews.configure("p", "s", ReviewConfig(enabled=False))
    # The finding was raised on the run's own work: it is offered to the run (CR-21).
    controller = ReviewController(
        reviews, context_for(reviews), run_id="author-1", model=None, alias=None
    )
    hooks = [Reviews(controller)]
    async with WorkerClient("http://127.0.0.1:1", "synthetic-token") as client:
        transcript = await run_task(
            ScriptedModel.from_json([{"text": "Read the finding."}]),
            Toolbox(client, context_for(reviews), reviews=controller),
            "Continue",
            run_id="author-1",
            max_turns=1,
            hooks=hooks,
        )
    assert sorted(transcript.delivered_ids("reviews"))
    now = datetime.now(UTC)
    fields = {
        "run_id": "author-1",
        "context": context_for(reviews).model_dump(mode="json"),
        "task": "Continue",
        "started_at": now,
        "ended_at": now,
        "stopped": transcript.stopped,
        "final_text": transcript.final_text,
        "messages": transcript.context.messages,
        "tools": transcript.tool_records,
        "delivered": {"reviews": sorted(transcript.delivered_ids("reviews"))},
        "summaries": transcript.summaries,
    }
    args = argparse.Namespace(state_dir=documents.path.parent, transcript=None)
    original = ProjectStore.save_run

    def failed_save(self, record):
        raise ProjectError(ErrorKind.INTERNAL, "Synthetic save failure")

    monkeypatch.setattr(ProjectStore, "save_run", failed_save)
    assert (
        await save(
            fields,
            0,
            hooks,
            projects=ProjectStore(args.state_dir),
            transcript=args.transcript,
            error=print,
        )
        == 1
    )
    with documents.control.read() as tx:
        db = tx.sql
        assert db.execute("SELECT delivered_run FROM review_notices").fetchone()[0] is None
    monkeypatch.setattr(ProjectStore, "save_run", original)
    assert (
        await save(
            fields,
            0,
            hooks,
            projects=ProjectStore(args.state_dir),
            transcript=args.transcript,
            error=print,
        )
        == 0
    )
    assert ProjectStore(documents.path.parent).run(
        "p", "s", ProjectStore(documents.path.parent).runs("p", "s")[0].name
    ).delivered["reviews"] == sorted(transcript.delivered_ids("reviews"))
    assert FindingNotices(reviews).pending("p", "s", "next", set()) == []


def test_a_recheck_requires_nonempty_reads_and_unresolved_hands_on_to_a_successor(
    store,
) -> None:
    """A re-check decides only after reading the pinned evidence in full. Each
    ``unresolved`` answer supersedes the finding with a successor on the new revision,
    open, with the same category and severity, which the author may fix in turn (CR-42,
    CR-44); the bound no longer comes from rejected fixes."""
    reviews, _, _ = store
    claim(reviews)
    doc, original, anchors = reviewed_document(reviews, "Says 16.\n")
    target = raise_finding(reviews, original, anchors=anchors)["finding_id"]
    reviews.finish("p", "s", original, "owner", "findings", "One contradiction.")
    chain = [target]
    for number in (2, 3):
        fixed = revise(reviews, doc, f"Still says 16, attempt {number}.\n", number)
        expected = Findings(reviews).get("p", "s", target)["revision"]
        response = Findings(reviews).respond(
            "p",
            "s",
            {
                "finding": target,
                "expected": expected,
                "action": "fix",
                "explanation": "Claiming this exact revision fixed it.",
                "revisions": fixed,
                "operation_id": f"fix-{number}",
            },
            MAIN,
        )
        assert response["status"] == "open"
        confirmation = dispatch(reviews, "confirmation")
        new = next(
            {"evidence": item["evidence"]}
            for item in reviews.manifest("p", "s", confirmation, limit=20)["evidence"]
            if item["kind"] == "document" and item["locator"].get("revision") == number
        )
        decision = {
            "finding": target,
            "expected": response["revision"],
            "decision": "unresolved",
            "explanation": "The revision still contradicts the original output.",
            "anchors": [new],
            "operation_id": f"unresolved-{number}",
        }
        for item in reviews.manifest("p", "s", confirmation, limit=20)["evidence"]:
            reviews.read_evidence(
                "p", "s", confirmation, item["evidence"], start=1000000, owner="owner"
            )
        with pytest.raises(DocumentError, match="read the pinned"):
            Findings(reviews).decide("p", "s", confirmation, "owner", decision)
        for item in reviews.manifest("p", "s", confirmation, limit=20)["evidence"]:
            reviews.read_evidence("p", "s", confirmation, item["evidence"], count=1, owner="owner")
        with pytest.raises(DocumentError, match="read the pinned"):
            Findings(reviews).decide("p", "s", confirmation, "owner", decision)
        read_confirmation(reviews, confirmation)
        ended = Findings(reviews).decide("p", "s", confirmation, "owner", decision)
        reviews.finish("p", "s", confirmation, "owner", "findings", "The fix did not resolve it.")
        assert ended["status"] == "superseded"
        replaced = Findings(reviews).get("p", "s", target)
        successor = Findings(reviews).get("p", "s", ended["successor"])
        assert replaced["superseded_by"] == successor["finding_id"]
        assert replaced["latest_recheck"]["answer"] == "unresolved"
        assert (successor["status"], successor["supersedes"], successor["at_bound"]) == (
            "open",
            target,
            False,
        )
        assert (successor["severity"], successor["category"]) == ("fail", "contradicting_value")
        assert successor["anchors"][0]["locator"]["revision"] == number
        target = successor["finding_id"]
        chain.append(target)
    assert [Findings(reviews).get("p", "s", f)["status"] for f in chain] == [
        "superseded",
        "superseded",
        "open",
    ]


_SEP = r"[\s\"'+]+"
"""Between SQL words: whitespace, or the quotes and plus of a string split over lines."""
FINDING_WRITES = re.compile(
    rf"\b(INSERT({_SEP}OR{_SEP}\w+)?{_SEP}INTO|REPLACE{_SEP}INTO|UPDATE|DELETE{_SEP}FROM)"
    rf"{_SEP}(main\.)?review_findings\b",
    re.IGNORECASE,
)


def test_only_the_findings_module_writes_findings() -> None:
    """One module writes ``review_findings``: the math checks go through ``Findings``,
    and the control store step that maps the earlier statuses is the one other writer.
    Every Python module and SQL file of the orchestrator counts."""
    root = Path(storage.__file__).resolve().parents[1]
    writers = sorted(
        str(path.relative_to(root))
        for pattern in ("*.py", "*.sql")
        for path in root.rglob(pattern)
        if FINDING_WRITES.search(path.read_text())
    )
    assert writers == ["consistency/findings.py", "control/migrations.py"]


@pytest.mark.parametrize(
    "source",
    [
        '"UPDATE review_findings SET status=?"',
        '"INSERT INTO review_findings VALUES(?)"',
        '"INSERT OR REPLACE INTO review_findings VALUES(?)"',
        '"INSERT OR IGNORE INTO review_findings VALUES(?)"',
        '"REPLACE INTO review_findings VALUES(?)"',
        '"DELETE FROM review_findings WHERE finding_id=?"',
        '"update review_findings set status=?"',
        '"INSERT " "INTO review_findings VALUES(?)"',
        '"INSERT INTO "\n    "review_findings(finding_id) VALUES(?)"',
        '"UPDATE " + "review_findings SET status=?"',
        '"UPDATE main.review_findings SET status=?"',
        "CREATE TRIGGER t AFTER INSERT ON x BEGIN DELETE FROM review_findings; END;",
    ],
)
def test_the_writer_guard_sees_each_form_of_write(source: str) -> None:
    assert FINDING_WRITES.search(source)


@pytest.mark.parametrize(
    "source",
    [
        '"SELECT * FROM review_findings"',
        '"UPDATE review_findings_other SET x=?"',
        "CREATE TABLE review_findings (finding_id TEXT)",
        "CREATE TRIGGER t BEFORE UPDATE ON review_findings BEGIN SELECT 1; END;",
    ],
)
def test_the_writer_guard_ignores_reads_and_definitions(source: str) -> None:
    assert FINDING_WRITES.search(source) is None
