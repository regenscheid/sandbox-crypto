# SPDX-License-Identifier: MIT
"""Golden snapshots of ``ReviewStore.dispatch`` (B-06): for author work, a confirmation
that fits and one that does not, the snapshot's items, grants, coverage flag and
confirmation key, with identifiers made deterministic. The digests were taken from the
code before B-06 split ``dispatch``, and again for each rubric since, which is all that
changed: ``sandbox-consistency-2`` asked the reviewer to compare an entry's numbers with the
artifacts it pins (B6), ``sandbox-consistency-3`` to check quotes (CR-4),
``sandbox-consistency-4`` to find the record of each action the author narrates, with
the window's actions item and each document revision's changed blocks,
``sandbox-consistency-5`` to weigh a delegated run's outcome against its output, with the
author snapshot's terminal review now listing the run's earlier document revision as
context (lab 42's B5), ``sandbox-consistency-6`` to take earlier runs' actions as
context, ``sandbox-consistency-7`` to know that a rejected rebuttal with evidence is a
challenge, ``sandbox-consistency-8`` to suggest the handle of a ledger entry an answer
relies on without naming it, ``sandbox-consistency-9`` to check cryptographic claims
from their form, ``sandbox-consistency-10`` to finish within its budget, with the
manifest marking the window's new items and the run record naming what a review covered,
``sandbox-consistency-11`` to read a library text as a quote's source, and
``sandbox-consistency-12`` to name a statement of the user's request the evidence contradicts;
a change to any of them changes what a reviewer sees. The finding
lifecycle (CR-40 to CR-47) changed them once more without a rubric: a copied finding
carries its queued re-check and the author's dismissal, a fix leaves it ``open``, and the
run record counts the dismissals the review rejected. A fix now names something later than
what its finding reviewed (CR-42), so the confirmation's finding reviews a document's
first revision and its fix names the second, which the snapshots hold. The final review's
setting (CR-48) changed them once more, by the configuration digest the run records, and
``sandbox-consistency-13`` again, with the user's request pinned in every snapshot, and
``sandbox-consistency-14``, and ``sandbox-consistency-15``, with the user's answers to the
agent's questions as the user's instructions, and ``sandbox-consistency-16``, with files
recorded by their hash and an answer that finishes short of what was asked, and
``sandbox-consistency-17``, with a file kept by its hash no sign of a missing file and an
account's ``settled_by``: each by the rubric version the run records, the snapshots alike."""

from __future__ import annotations

import hashlib
import itertools
import json
import secrets
from typing import Any

import pytest

from sandbox_science.orchestrator.consistency import store as storage
from sandbox_science.orchestrator.consistency.findings import Findings
from sandbox_science.orchestrator.consistency.models import ReviewConfig
from sandbox_science.orchestrator.consistency.store import ReviewStore

from .test_consistency import (
    MAIN,
    anchor,
    claim,
    dispatch,
    raise_finding,
    reviewed_document,
    revise,
)
from .test_consistency import store as store

GOLDEN = {
    # Author and fallback windows now include recent prior evidence for boundary checks.
    "author": "715250e0bdf03064968bf50dc20fdf2feaca0b6c2c363234426839015f053717",
    "confirmation": "a628c770c354f7023a7fa303e647185e432306492f3901c7b396ffd59cacc0de",
    "fallback": "4994fc41e7800225a663ba502a80aa5a0753eee87a7c9593b0094fb286e83eeb",
}


@pytest.fixture(autouse=True)
def limits_the_digests_were_taken_with(store: Any) -> None:
    """The review limits before lab 38 raised the defaults, which the run records hold:
    what the snapshots pin is unchanged."""
    reviews, _, _ = store
    reviews.defaults = ReviewConfig(
        max_turns=12,
        time_seconds=120,
        max_input_chars=150000,
        token_budget=64000,
        calls_per_hour=60,
    )


@pytest.fixture(autouse=True)
def deterministic_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    counter = itertools.count(1)
    monkeypatch.setattr(secrets, "token_hex", lambda n: f"{next(counter):0{2 * n}x}")


def snapshot(reviews: ReviewStore, review: str) -> Any:
    """The review's run record and every item and grant it pins, without times."""
    run = reviews.run("p", "s", review)
    for key in ("created", "ended", "lease_until"):
        run.pop(key, None)
    items = []
    after = 0
    while True:
        page = reviews.manifest("p", "s", review, after=after, limit=20)
        items.extend(
            {**item, "payload": reviews.evidence("p", "s", review, item["evidence"])["payload"]}
            for item in page["evidence"]
        )
        if page["next_after"] is None:
            break
        after = page["next_after"]
    return {"run": run, "items": items}


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def fixed_finding(reviews: ReviewStore, **overrides: Any) -> tuple[str, int]:
    """A finding on a document revision and the session's claim, whose fix names the
    document's later revision, which queues its re-check."""
    claim(reviews)
    doc, original, anchors = reviewed_document(reviews, "There are 16.\n", "fix")
    raised = raise_finding(reviews, original, anchors=anchors, **overrides)
    reviews.finish("p", "s", original, "owner", "findings", "The count is wrong.")
    response = Findings(reviews).respond(
        "p",
        "s",
        {
            "finding": raised["finding_id"],
            "expected": 1,
            "action": "fix",
            "explanation": "Corrected the count in the document.",
            "revisions": revise(reviews, doc, "There are 15.\n"),
            "operation_id": "fix",
        },
        MAIN,
    )
    return raised["finding_id"], response["revision"]


def test_author_work_snapshot(store) -> None:
    reviews, documents, _ = store
    claim(reviews)
    documents.create(
        "p", name="notes", title="N", text="There are 16.\n", author=MAIN, session_id="s"
    )
    reviews.ingest_documents("p", "s")
    first = dispatch(reviews)
    raise_finding(reviews, first, anchors=[anchor(reviews, first, "document")])
    reviews.finish("p", "s", first, "owner", "findings", "One finding.")
    claim(reviews, "The final count is 16.", "final")
    second = dispatch(reviews)
    found = snapshot(reviews, second)
    assert found["run"]["kind"] == "terminal"
    assert found["run"]["coverage_complete"]
    assert fingerprint(found) == GOLDEN["author"], fingerprint(found)


def test_a_confirmation_that_fits(store) -> None:
    reviews, _, _ = store
    fixed_finding(reviews)
    confirmation = dispatch(reviews, "confirmation")
    found = snapshot(reviews, confirmation)
    assert found["run"]["kind"] == "confirmation"
    assert found["run"]["confirmation_key"] is not None
    assert fingerprint(found) == GOLDEN["confirmation"], fingerprint(found)


def test_a_confirmation_that_does_not_fit_falls_back_to_terminal(
    store, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviews, _, _ = store
    fixed_finding(reviews, statement="The count is wrong. " * 100)
    claim(reviews, "The final author answer.", "final-answer")
    monkeypatch.setattr(storage, "MAX_ITEM_BYTES", 512)
    fallback = dispatch(reviews, "confirmation")
    found = snapshot(reviews, fallback)
    assert found["run"]["kind"] == "terminal"
    assert not found["run"]["coverage_complete"]
    assert found["run"]["confirmation_key"] is None
    assert fingerprint(found) == GOLDEN["fallback"], fingerprint(found)


@pytest.mark.parametrize("change", ["disable", "reconfigure", "none"])
def test_a_fallback_reads_the_configuration_again(
    store, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """When a confirmation falls back to author work, it plans that work with the
    configuration as it is then: disabled meanwhile, it dispatches nothing; reconfigured,
    the review records the new configuration."""
    reviews, documents, _ = store
    fixed_finding(reviews, statement="The count is wrong. " * 100)
    claim(reviews, "The final author answer.", "final-answer")
    monkeypatch.setattr(storage, "MAX_ITEM_BYTES", 512)
    revision = type(documents).revision
    calls = [0]

    def changing(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls[0] += 1
        if calls[0] == 1:  # while the confirmation is planned
            if change == "disable":
                reviews.configure("p", "s", ReviewConfig(enabled=False))
            elif change == "reconfigure":
                reviews.configure("p", "s", ReviewConfig(min_interval_seconds=7))
        return revision(self, *args, **kwargs)

    monkeypatch.setattr(type(documents), "revision", changing)
    review = reviews.dispatch(
        "p", "s", "confirmation", author_run="author-1", owner="owner", alias="reviewer"
    )
    if change == "disable":
        assert review is None
        return
    assert review is not None
    run = reviews.run("p", "s", review)
    assert run["kind"] == "terminal"
    assert run["config_revision"] == reviews.config("p")[1]
    assert run["config"]["min_interval_seconds"] == (7 if change == "reconfigure" else 120)
