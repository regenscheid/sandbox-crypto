# SPDX-License-Identifier: MIT
"""Cited identifiers (docs/specs/consistency-review.md, CR-51): before the model reviews a
snapshot, the platform looks for each outside work its items cite in what a source returned
in the project, and records a finding for one that none did. An invented or transposed
ePrint number is the commonest way a model's literature summary goes wrong, and a reader
who trusts it cannot see it; a false alarm teaches that reader to pass over the check.

The archive's messages are in the shapes the harness writes: a call in the agent's message,
its result as the toolbox returns it, and its record. The servers' answers are those the
owner's servers gave on 2026-12-24, shortened; ``some-server`` is made up."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, cast

import pytest

from sandbox_science.orchestrator.consistency import identifiers
from sandbox_science.orchestrator.consistency.findings import Findings
from sandbox_science.orchestrator.consistency.identifiers import (
    MAX_ANCHORS,
    MAX_FINDINGS,
    MAX_NAMED,
    OUTSIDE,
    PREFIX,
    SANDBOX,
    UNDECIDED,
    Sightings,
    cited,
    cited_identifiers,
)
from sandbox_science.orchestrator.consistency.ledger import ingest_ledger
from sandbox_science.orchestrator.consistency.runner import ReviewerRunner
from sandbox_science.orchestrator.consistency.store import ReviewStore
from sandbox_science.orchestrator.context.history import Archive, Entry
from sandbox_science.orchestrator.context.history.operations import ToolRecord
from sandbox_science.orchestrator.context.history.reads import Read, reads_of
from sandbox_science.orchestrator.documents import USER, Author
from sandbox_science.orchestrator.documents.annotations import Annotations
from sandbox_science.orchestrator.hooks import Notice
from sandbox_science.orchestrator.loop import attach_notices
from sandbox_science.orchestrator.memory import ProjectMemory
from sandbox_science.orchestrator.model import ScriptedModel
from sandbox_science.orchestrator.notices import CONNECTOR_RESULT, DELEGATIONS_ATTACHED
from sandbox_science.orchestrator.skills import SkillStore, snapshot
from sandbox_science.orchestrator.skills.sources import Fetched, PackFile
from sandbox_science.orchestrator.tool_entry import ToolOutcome
from sandbox_science.orchestrator.tools import HARNESS_TOOL_NAMES
from sandbox_science.orchestrator.worker_client import dump
from sandbox_science.testing import FakeClock

from .ledger_support import AnchoredLedger as Ledger
from .loop_harness import PROJECT, Harness, Reply, call
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker
from .test_consistency import MAIN, read_confirmation
from .test_consistency import store as store

Json = dict[str, Any]

MISSING = "2023/9999"
"""An ePrint report that does not exist."""
NO_DOI = "10.1007/978-3-031-99999-9_99"
"""A DOI that does not exist."""
RAINBOW = "2022/214"
RAINBOW_DOI = "10.1007/978-3-031-15979-4_16"
"""Beullens, Breaking Rainbow Takes a Weekend on a Laptop: its report and its paper."""
DENIED = f"No paper with id '{MISSING}'. Expected format: 2024/1234"
"""``get_eprint``'s answer for a report that does not exist."""


def connector(text: str) -> str:
    """A connector's result as the toolbox gives it to the model."""
    return CONNECTOR_RESULT.text + text


def ran(stdout: str, *, stderr: str = "", exit_code: int = 0) -> str:
    """A shell call's result."""
    said: Json = {"state": "failed" if exit_code else "succeeded", "exit_code": exit_code}
    said |= {"stdout": stdout} if stdout else {}
    said |= {"stderr": stderr} if stderr else {}
    return dump({**said, "attempt_id": "attempt-1"})


def cell(stdout: str) -> str:
    """A kernel cell's result."""
    return dump({"state": "succeeded", "stdout": stdout, "attempt_id": "attempt-1"})


def opened(path: str, content: str) -> str:
    """A ``read_file`` result."""
    return dump(
        {"path": path, "size": len(content.encode()), "sha256": "a" * 64, "content": content}
    )


class Project:
    """A project as its runs leave it: the archive of their messages, each later than the
    one before, and the session's review feed."""

    def __init__(self, reviews: ReviewStore) -> None:
        self.reviews, self.documents = reviews, reviews.documents
        self.ledger = Ledger(reviews.documents)
        self.findings = Findings(reviews)
        self.clock = FakeClock()
        self.archive = Archive(reviews.documents.control, clock=self.clock)
        self.latest: list[str] = []
        """The findings the latest check recorded."""
        self.fixed: list[str] = []
        """The findings it marked fixed."""
        self.count = 0

    def number(self) -> int:
        self.count += 1
        return self.count

    def said(self, text: str) -> str:
        """An answer of the agent's."""
        return self.append(Entry("assistant", "assistant", text))

    def wrote(self, text: str) -> str:
        """A chat message of the user's."""
        return self.append(Entry("user", "user", text))

    def called(self, tool: str, arguments: Json, result: str) -> str:
        """A call the agent made, and its result; the result's message."""
        call_id, text = f"call-{self.number()}", json.dumps(arguments)
        made = {"id": call_id, "type": "function", "function": {"name": tool, "arguments": text}}
        self.append(Entry("assistant", "assistant", None, tool_calls=(made,)))
        record: Json = {"tool": tool, "arguments": text}
        if tool not in HARNESS_TOOL_NAMES:
            record["connector"] = tool.partition("_")[0]
        if '"error":' in result[:40]:
            record["error"] = "tool_error"
        return self.append(
            Entry("tool", "tool_result", result, source=tool, call_id=call_id),
            ToolRecord(record),
            reads=reads_of(tool, text, record, result),
        )

    def looked_up(self, report: str = RAINBOW) -> str:
        """A lookup of an ePrint report that the server holds, as it answers one."""
        answer = f"[{report}] A Paper\nAuthors: A. Author\nDate: 2022-02-25 (posted)"
        return self.called("e-print-mcp_get_eprint", {"paper_id": report}, connector(answer))

    def append(
        self,
        entry: Entry,
        record: ToolRecord | None = None,
        *,
        reads: Sequence[Read] = (),
        parent: str | None = None,
    ) -> str:
        """Keep a message in the archive, with the sources it read; a delegated run's with
        ``parent``. Its ID."""
        self.clock.advance(60)
        run = "author-1" if parent is None else "child-1"
        return self.archive.append(
            "p", "s", run, entry, parent=parent, reads=reads, tool_record=record
        ).message_id

    def briefed(self, text: str) -> str:
        """The task of a delegated run, the brief its parent agent wrote."""
        return self.append(Entry("user", "task", text), parent="author-1")

    def cites(self, statement: str, author: Author = MAIN) -> None:
        """A claim the agent, or the user, recorded, C-1 the first."""
        claim = {"type": "claim", "origin": "project", "title": "A claim", "statement": statement}
        self.changes(claim, author)

    def changes(self, change: Json, author: Author) -> None:
        """A change of the project's ledger."""
        operation = f"op-{self.number()}"
        mutation = {"operation_id": operation, "reason": "Recorded.", "changes": [change]}
        self.ledger.change("p", mutation, author)

    def report(self, *paragraphs: str) -> None:
        """A document the agent wrote, of ``paragraphs`` (blocks b2, b3, …) under a heading."""
        self.documents.create(
            "p",
            name="report",
            title="Report",
            text="\n\n".join(("# Report", *paragraphs)) + "\n",
            author=MAIN,
            session_id="s",
        )

    def revise(self, *paragraphs: str, author: Author = MAIN) -> None:
        """The report's next revision, of ``paragraphs``: the agent's a patch of those that
        changed, the user's an edit of its source."""
        head = self.documents.document("p", self.document).head
        change: Json = {"base": head, "author": author, "reason": "Revise it."}
        change["operation_id"] = f"op-{self.number()}"
        if author.kind == "user":
            text = "\n\n".join(("# Report", *paragraphs)) + "\n"
            made = self.documents.edit_source("p", self.document, text=text, **change)
        else:
            mapped = self.documents.mapped("p", self.document, head)
            top = [
                (block_id, block.text)
                for block_id, block in zip(mapped.block_ids, mapped.parsed.blocks, strict=True)
                if block.parent is None
            ][1:]
            operations: list[Json] = [
                {"op": "replace", "block": block, "markdown": paragraph}
                for (block, before), paragraph in zip(top, paragraphs, strict=False)
                if paragraph != before
            ]
            added = "\n\n".join(paragraphs[len(top) :])
            operations += [{"op": "insert", "markdown": added, "at": "end"}] if added else []
            made = self.documents.patch("p", self.document, operations=operations, **change)
        assert made.outcome == "applied", made

    @property
    def document(self) -> str:
        """The report's ID."""
        return self.documents.document("p", "report", "s").document_id

    def answered(self, text: str) -> None:
        """The run's answer, as its conversation is observed."""
        number = self.number()
        message = {"role": "assistant", "content": text}
        said = json.dumps(message)
        self.reviews.observe(
            "p",
            "s",
            f"message:{number}",
            "transcript",
            {"run": "author-1", "archive": {"id": f"msg-{number:016x}", "position": number}},
            {"role": "assistant", "content": said, "truncated": False},
        )

    def dispatch(self, kind: Any = "terminal", *, final: bool = False) -> str:
        """A review of the session's work since the last."""
        self.reviews.ingest_documents("p", "s")
        ingest_ledger(self.reviews, "p", "s")
        self.findings.queue_rechecks("p", "s")
        review = self.reviews.dispatch(
            "p", "s", kind, author_run="author-1", owner="owner", alias="reviewer", final=final
        )
        assert review is not None
        return review

    def check(self, *, final: bool = False) -> list[str]:
        """What the check says of the session's new work, in a review of it that then ends."""
        review = self.dispatch(final=final)
        found, self.fixed = cited_identifiers(self.reviews, "p", "s", review, "owner")
        self.reviews.finish("p", "s", review, "owner", "passed", "Read it all.")
        self.latest = [str(each["finding"]) for each in found]
        return [str(each["statement"]) for each in found]

    def finding(self, finding: str) -> Json:
        return self.findings.get("p", "s", finding)

    def reported(self) -> list[str]:
        """The project's findings that are open, as they read."""
        listed = cast("list[Json]", self.findings.listing("p", "s", statuses=("open",))["findings"])
        return [each["statement"] for each in listed]


@pytest.fixture
def project(store: tuple[ReviewStore, Any, Any]) -> Project:
    return Project(store[0])


# How a citation is read.


@pytest.mark.parametrize(
    ("key", "forms"),
    [
        (
            "eprint:2023/1487",
            [
                "ePrint 2023/1487",
                "IACR ePrint 2023/1487",
                "Cryptology ePrint Archive, Report 2023/1487",
                "Cryptology ePrint Archive, Paper 2023/1487.",
                "https://eprint.iacr.org/2023/1487.pdf",
                "ia.cr/2023/1487",
                "eprint/2023/1487",
                "the ePrint report (2023/1487)",
                "IACR 2023/1487",
                "[ePrint 2023/1487](https://eprint.iacr.org/2023/1487)",
                "| Beullens | ePrint | 2023/1487 |",
                "note = {Cryptology ePrint Archive},\n  number = {2023/1487}",
                "Smith and Jones. Cryptology ePrint\n  Archive, Report 2023/1487",
            ],
        ),
        ("eprint:2010/005", ["ePrint 2010/5", "https://eprint.iacr.org/2010/005"]),
        (
            f"doi:{RAINBOW_DOI}",
            [
                f"doi:{RAINBOW_DOI}.",
                f"(https://doi.org/{RAINBOW_DOI}).",
                f"[{RAINBOW_DOI}](https://doi.org/{RAINBOW_DOI})",
                f"[doi:{RAINBOW_DOI}](https://doi.org/{RAINBOW_DOI})",
                f"**doi:{RAINBOW_DOI}**, *doi:{RAINBOW_DOI}* and `{RAINBOW_DOI}`",
                f"_{RAINBOW_DOI}_",
                RAINBOW_DOI.replace("_", r"\_"),
                rf"\href{{https://doi.org/{RAINBOW_DOI}}}{{Beullens}}",
                f"|Rainbow|{RAINBOW_DOI}|",
                f"{RAINBOW_DOI}—the attack",
                f"{RAINBOW_DOI}[^1]; {RAINBOW_DOI}?nosfx=y; {RAINBOW_DOI}#Sec3",
                f"https://link.springer.com/content/pdf/{RAINBOW_DOI}.pdf",
                f"doi = {{{RAINBOW_DOI}}},",
                RAINBOW_DOI.replace("031-", "031-\n"),
            ],
        ),
        (
            "doi:10.1016/0022-0000(84)90070-9",
            ["(10.1016/0022-0000(84)90070-9)", "10.1016/0022-0000(84)90070-9."],
        ),
        (
            "arxiv:2301.01234",
            [
                "arXiv:2301.01234v2",
                "Smith et al., arXiv:2301.01234. We use it",
                "https://arxiv.org/pdf/2301.01234v3.pdf",
                "arXiv preprint arXiv:2301.01234.",
                "https://doi.org/10.48550/arXiv.2301.01234",
            ],
        ),
        ("arxiv:quant-ph/9508027", ["arXiv:quant-ph/9508027"]),
        ("arxiv:math/0309285", ["arXiv:math/0309285", "arXiv:math.NT/0309285v1"]),
    ],
)
def test_a_citation_is_read_however_it_is_written(key: str, forms: list[str]) -> None:
    """CR-51: the forms people, Markdown, LaTeX and BibTeX write these identifiers in, over
    two lines too, each one work and named once."""
    for form in forms:
        assert [work.key for work in cited(form)] == [key], form


def test_a_look_alike_is_no_citation() -> None:
    """CR-51: a date, a fraction, a decimal, a version, a hash, a series, a venue; and a
    fraction in another paragraph, item, row or line than the word ePrint."""
    for quiet in (
        "the ratio 2023/1487",
        "on 2023/12 we ran it, and on 2023/12/24",
        "the ePrint snapshot of 2023/12/24",
        "3/4 of the keys",
        "the ePrint said 2023/14 and 2023/148700",
        "ePrint 2024/0000, once it is out",
        "ePrint data for q/n = 2003/1024",
        "the ePrint of winter term 2010/2011",
        "On the ePrint.\n\nThe ratio is 2003/1024.",
        "- on the ePrint\n- q/n is 2003/1024",
        "1. On the ePrint\n2. The ratio 2003/1024",
        "| ePrint | none |\n| ratio | 2003/1024 |",
        "Source: the ePrint  \nRatio: 2003/1024",
        "version 2.1.0, build 8439",
        "the constant 2301.01234",
        "it took 10.1234/20.5678 s",
        "hash 9f2c3ad4 and table 203",
        "TCHES 2023/1, pp. 473-503",
        f"sha256 {hashlib.sha256(b'x').hexdigest()}",
    ):
        assert cited(quiet) == [], quiet


def test_a_standard_is_not_checked() -> None:
    """CR-51: NIST publications and RFCs are the works an expert names from memory, and
    rightly; by their DOIs too."""
    for standard in (
        "SP 800-56A Rev. 3",
        "FIPS 203 (https://doi.org/10.6028/NIST.FIPS.203)",
        "NISTIR 8413",
        "RFC 8439, https://doi.org/10.17487/RFC8439",
    ):
        assert cited(standard) == [], standard


def test_an_entrys_field_says_the_scheme_of_its_value(project: Project) -> None:
    """CR-51: ``{"eprint": "2023/9999"}`` cites a report, and a ratio in another field of an
    entry that names a report does not."""
    fields: Json = {"identifiers": {"eprint": MISSING}, "published": "2023"}
    reference = {"type": "reference", "title": "A paper", "statement": "A paper."}
    project.changes({**reference, "fields": fields}, MAIN)
    said = {"source": f"doi:{NO_DOI}, ePrint 2023/9990", "q_over_n": "2003/1024"}
    result = {"type": "result", "origin": "project", "title": "A bound", "statement": "2^53."}
    project.changes({**result, "fields": {"conditions": said}}, MAIN)
    said_of = project.check()
    assert f"REF-1's fields cite ePrint {MISSING}, which" in said_of[0]
    assert f"R-1's fields cite DOI {NO_DOI}, ePrint 2023/9990, which" in said_of[1]


# What the finding says.


def test_an_identifier_no_source_returned_is_a_warn_finding(project: Project) -> None:
    """CR-51: the finding says it is the platform's own check, what it means and where, and
    what to do. It neither says that the work does not exist nor names a near match."""
    listed = f"[{RAINBOW}] Breaking Rainbow\n\n[2023/999] A near number"
    project.called("e-print-mcp_search_eprint", {"query": "rainbow"}, connector(listed))
    project.report("Nothing cited.", f"The gap follows ePrint {MISSING}.", f"And doi:{NO_DOI}.")
    (statement,) = project.check()
    assert statement.startswith(PREFIX)
    assert (
        f"Blocks b3, b4 of document report cite ePrint {MISSING}, DOI {NO_DOI}, which no source "
        "returned" in statement
    )
    assert "the check cannot tell" in statement
    assert "2023/999," not in statement
    assert "exist" not in statement.replace("Whether the works exist", "")
    found = project.finding(project.latest[0])
    assert (found["severity"], found["category"], found["status"]) == ("warn", "reference", "open")
    assert [anchor["block"] for anchor in found["anchors"]] == ["b3", "b4"]
    assert "Look up each identifier by itself" in found["remedy"]


def test_one_finding_names_eight_identifiers_and_counts_the_rest(project: Project) -> None:
    """CR-51: at most 8 identifiers are named and 8 blocks anchored, but the finding is
    about all of them: none is reported again, and it closes only once all were seen."""
    numbers = [f"2023/{number}" for number in range(9980, 9990)]
    project.report(*(f"- ePrint {number}" for number in numbers))
    (statement,) = project.check()
    assert statement.count("ePrint 2023/") == MAX_NAMED
    assert "2023/9987, and 2 more, which no source" in statement
    (finding,) = project.latest
    assert len(project.finding(finding)["anchors"]) == MAX_ANCHORS
    project.revise(*(f"- ePrint {number}" for number in numbers), "One more paragraph.")
    assert project.check() == []
    for seen, status in ((numbers[:8], "open"), (numbers[8:], "fixed")):
        for number in seen:
            project.looked_up(number)
        project.cites("Nothing cited.")
        assert project.check() == []
        assert project.finding(finding)["status"] == status


def test_each_identifier_has_its_first_block_among_the_anchors(project: Project) -> None:
    """CR-51: a citation that many blocks repeat leaves room for one that a later block
    makes."""
    repeated = [f"Bound {number} is from ePrint {MISSING}." for number in range(MAX_ANCHORS + 1)]
    project.report(*repeated, f"The last is from doi:{NO_DOI}.")
    assert len(project.check()) == 1
    blocks = [anchor["block"] for anchor in project.finding(project.latest[0])["anchors"]]
    assert blocks == ["b2", "b11", "b3", "b4", "b5", "b6", "b7", "b8"]


def test_a_work_cited_in_several_places_has_one_finding_that_names_them(project: Project) -> None:
    """CR-51: the answer, the document and the claim of a run commonly cite one paper. The
    finding on the first of them says where else it is cited, after the sentence that the
    check cannot tell, which a row that shows the start of it must not lose; and it is
    anchored there too, so that each of these places shows it."""
    project.report(f"By ePrint {MISSING}.", "An end.", f"Again, by ePrint {MISSING}.")
    project.cites(f"The bound is from ePrint {MISSING} and ePrint 2023/9990.")
    project.answered(f"The bound is that of ePrint {MISSING}.")
    message = project.called("e-print-mcp_get_eprint", {"paper_id": MISSING}, connector(DENIED))
    first, second = project.check(final=True)
    assert f"The run's final answer cites ePrint {MISSING}, which no source returned" in first
    assert first.endswith(
        "names another work, or none. Cited too in C-1's statement; blocks b2, b4 of document "
        f"report. Looked up, and not returned: ePrint {MISSING} in {message}."
    )
    anchors = project.finding(project.latest[0])["anchors"]
    where = [anchor.get("block") or anchor.get("field") for anchor in anchors]
    assert where == [None, "statement", "b2", "b4"]
    assert "C-1's statement cites ePrint 2023/9990, which" in second
    assert "too in" not in second


def test_a_review_records_three_findings_and_the_last_is_about_the_rest(project: Project) -> None:
    """CR-51: what has no finding of its own is named in the last, with where it is cited,
    and the last is anchored there too and stays open until that was seen as well, so that
    nothing is left out in silence."""
    for number in range(9990, 9995):
        project.cites(f"The bound is from ePrint 2023/{number}.")
    said = project.check()
    assert len(said) == MAX_FINDINGS
    rest = "ePrint 2023/9993 in C-4's statement; ePrint 2023/9994 in C-5's statement."
    assert said[-1].endswith(f"no finding of their own: {rest}")
    assert not any("of their own" in statement for statement in said[:-1])
    last = project.latest[-1]
    anchors = project.finding(last)["anchors"]
    assert [anchor["locator"]["handle"] for anchor in anchors] == ["C-3", "C-4", "C-5"]
    for seen, fixed in (("2023/9992", []), ("2023/9993", []), ("2023/9994", [last])):
        project.looked_up(seen)
        project.cites("Again, from ePrint 2023/9994.")
        assert project.check() == []
        assert project.fixed == fixed


# What counts as seen: outside text.


@pytest.mark.parametrize(
    ("tool", "arguments", "answer", "cites"),
    [
        (
            "e-print-mcp_get_eprint",
            {"paper_id": RAINBOW},
            f"[{RAINBOW}] Breaking Rainbow Takes a Weekend on a Laptop\nAuthors: Ward Beullens\n"
            f"Date: 2022-02-25\nArchive page: https://eprint.iacr.org/{RAINBOW}",
            f"ePrint {RAINBOW}",
        ),
        (
            "e-print-mcp_eprint_fulltext",
            {"paper_id": "2021/1234"},
            "[2021/1234] No Paper Is Not Found Here\nPhysical pages 1-1 of 20.\n\n## Page 1",
            "ePrint 2021/1234",
        ),
        (
            "library-mcp_paper_status",
            {"identifier": RAINBOW},
            f"# Breaking Rainbow\n2022; author: Beullens, Ward\nidentifiers: eprint: {RAINBOW}; "
            f'doi: {RAINBOW_DOI}\nNext: read_paper("{RAINBOW}")',
            f"ePrint {RAINBOW}",
        ),
        (
            "library-mcp_find_papers",
            {"query": f"Breaking Rainbow {RAINBOW}", "brief": True},
            f"115 paper(s) for 'Breaking Rainbow {RAINBOW}':\n1. Breaking Rainbow (2022-02-25, "
            f"Beullens) · eprint/{RAINBOW} · not held · eprint, paper-search",
            f"ePrint {RAINBOW}",
        ),
        (
            "library-mcp_read_paper",
            {"identifier": f"eprint/{RAINBOW}"},
            f"eprint/{RAINBOW} — Breaking Rainbow (2022)\nno text held (holdings: known)\n"
            "Not held; fetching now through the free routes — read again in a minute.",
            f"ePrint {RAINBOW}",
        ),
        (
            "paper-search-mcp_papers_by_ids",
            {"identifiers": [RAINBOW, MISSING]},
            json.dumps(
                {
                    "found": [{"identifier": RAINBOW, "paper": {"title": "UOV", "year": 2022}}],
                    "missing": [MISSING],
                    "notes": [],
                }
            ),
            f"ePrint {RAINBOW}",
        ),
        (
            "paper-search-mcp_paper_details",
            {"identifier": RAINBOW_DOI},
            f"Breaking Rainbow (2022)\nDOI {RAINBOW_DOI} · cited by 0",
            f"doi:{RAINBOW_DOI}",
        ),
        (
            "paper-search-mcp_arxiv_search",
            {"query": "test generation"},
            "arXiv results for 'test generation' — 1 total matches\n\n1. AmbieGen\n"
            "   Link: http://arxiv.org/abs/2301.01234v1",
            "https://doi.org/10.48550/arXiv.2301.01234",
        ),
        (
            "library-mcp_read_paper",
            {"identifier": "2022/975"},
            "doi:10.1007/978-3-031-30589-4_15 \u2014 An Efficient Key Recovery Attack on SIDH "
            "(2023)\nquality rendition by converter:mirror, 26 pages, revision b55da7915d81\n"
            "Physical pages 1-1 of 26.",
            "ePrint 2022/975",
        ),
        (
            "web-fetch-mcp_web_fetch",
            {"url": f"https://doi.org/{RAINBOW_DOI}"},
            f"[http] https://doi.org/{RAINBOW_DOI} (HTTP 200)\n\nBreaking Rainbow, 2022\n"
            "404 Not Found is a status code",
            f"doi:{RAINBOW_DOI}",
        ),
        (
            "pdf_pages",
            {"path": "papers/uov.pdf", "pages": "20"},
            "papers/uov.pdf (sha256 " + "a" * 64 + ")\n--- page 20 (printed 20) ---\n"
            "[p20:31] 5. Beullens, W.: Breaking Rainbow. https://doi.org/10.1007/978-3-031-\n"
            "[p20:32] 15979-4_16",
            f"doi:{RAINBOW_DOI}",
        ),
        (
            "skills",
            {"action": "load", "names": ["lattices"]},
            f"pack/lattices at 1a2b, body SHA-256 {'a' * 64}\n<skill-x>\nSee ePrint {RAINBOW}.\n"
            "</skill-x>",
            f"ePrint {RAINBOW}",
        ),
        ("some-server_a_tool", {"q": "rainbow"}, f"It cites {RAINBOW}.", f"ePrint {RAINBOW}"),
        (
            "some-server_batch",
            {"ids": [RAINBOW]},
            json.dumps({RAINBOW: {"title": "Breaking Rainbow", "year": 2022}}),
            f"ePrint {RAINBOW}",
        ),
        (
            "some-server_batch",
            {"ids": [MISSING, RAINBOW]},
            f'[{{"id":"{MISSING}","error":"no paper found"}},{{"id":"{RAINBOW}","year":2022}}]',
            f"ePrint {RAINBOW}",
        ),
        (
            "some-server_lookup",
            {"q": RAINBOW_DOI},
            json.dumps({"doi": RAINBOW_DOI, "isOpenAccess": False, "year": 2022}),
            f"doi:{RAINBOW_DOI}",
        ),
    ],
)
def test_a_result_that_brings_the_work_in_is_a_sighting(
    project: Project, tool: str, arguments: Json, answer: str, cites: str
) -> None:
    """CR-51 (a): a tool that brings in outside text, asked for the work or not, in the
    ways the servers and a PDF's broken lines write it, and under the identifier the library
    files it by. It ends a finding the check made before."""
    project.cites(f"The result is from {cites}.")
    assert len(project.check()) == 1
    (finding,) = project.latest
    own = tool in HARNESS_TOOL_NAMES
    message = project.called(tool, arguments, answer if own else connector(answer))
    project.cites("Nothing cited.")
    assert project.check() == []
    assert project.fixed == [finding]
    assert f"{message}, a result of {tool}" in project.finding(finding)["history"][-1]["reason"]


@pytest.mark.parametrize(
    ("tool", "arguments", "answer"),
    [
        ("some-server_lookup", {"id": RAINBOW}, "Unrecognised: 2022/214"),
        ("some-server_lookup", {"id": RAINBOW}, "2022/214 n'existe pas."),
        ("some-server_lookup", {"id": RAINBOW}, "2022/214: withdrawn by the authors."),
        ("some-server_lookup", {"id": RAINBOW}, "eprint/2022/214 is queued; ask again later."),
        ("some-server_citing", {"id": RAINBOW}, "No paper cites 2022/214."),
        ("some-server_batch", {"ids": [RAINBOW]}, '{"2022/214": {"title": "Rainbow"}}'),
        (
            "paper-search-mcp_paper_citations",
            {"identifier": RAINBOW},
            "Papers citing W4312438667 (page 1)\n\n1. On UOV (2023)\n   DOI 10.1000/1234567",
        ),
        (
            "library-mcp_read_paper",
            {"identifier": f"ePrint {RAINBOW}"},
            f"doi:{RAINBOW_DOI} \u2014 Breaking Rainbow (2022)\nPhysical pages 1-1 of 28.\n\n"
            f'Next: read_paper("ePrint {RAINBOW}", start_page=2, page_count=1).',
        ),
        ("some-server_lookup", {"paperId": RAINBOW}, f"'{RAINBOW}': Breaking Rainbow (2022)"),
        (
            "web-fetch-mcp_web_fetch",
            {"url": f"https://arxiv.org/search/?query={RAINBOW}&searchtype=all"},
            "[Search v0.5.6 released 2020-02-24]\n\nSorry, your query for all: "
            f"{RAINBOW} produced no results.",
        ),
        (
            "web-fetch-mcp_web_fetch",
            {"url": f"https://eprint.iacr.org/search?q={RAINBOW.replace('/', '%2F')}"},
            f"Search the archive, 2026\n\nYou searched for {RAINBOW}.",
        ),
        (
            "web-fetch-mcp_web_fetch",
            {"url": f"https://eprint.iacr.org/{RAINBOW}"},
            f"[http] https://eprint.iacr.org/{RAINBOW}\n\nNo such page.\n\u00a9 2026 The archive",
        ),
        (
            "some-server_lookup",
            {"paper_id": RAINBOW},
            f"Results for '{RAINBOW}': Breaking Rainbow, by Ward Beullens.\n\u00a9 2026 IACR",
        ),
        ("some-server_find", {"q": RAINBOW}, f"- **ID:** `{RAINBOW}`\n- Breaking Rainbow, 2022"),
        ("some-server_find", {"q": RAINBOW}, f"1. `{RAINBOW}` Breaking Rainbow (2022)"),
        ("some-server_find", {"q": RAINBOW}, f"| `{RAINBOW}` | Breaking Rainbow | 2022 |"),
        ("some-server_find", {"q": RAINBOW}, f"[{{'id': '{RAINBOW}', 'year': 2022}}]"),
    ],
)
def test_an_answer_that_does_not_tell_decides_nothing(
    project: Project, tool: str, arguments: Json, answer: str
) -> None:
    """CR-51 (a): one that neither refuses in words the check knows nor has a paper's
    record, which a page's copyright is not; one that has a record and does not bring the
    identifier back, as when the library files the paper under another, or shows it in the
    quotes a refusal puts around what it was asked; and the page of a search. It ends no
    finding, and makes none."""
    project.cites(f"The attack is ePrint {RAINBOW}.")
    assert len(project.check()) == 1
    (finding,) = project.latest
    project.called(tool, arguments, connector(answer))
    project.cites("Nothing cited.")
    assert project.check() == []
    assert project.fixed == []
    set_fixed(project, finding)
    project.cites(f"Again, ePrint {RAINBOW}.")
    assert project.check() == []


@pytest.mark.parametrize(
    ("tool", "arguments", "answer", "cites"),
    [
        ("e-print-mcp_get_eprint", {"paper_id": MISSING}, DENIED, f"ePrint {MISSING}"),
        (
            "e-print-mcp_search_eprint",
            {"query": MISSING},
            f"0 result(s) for '{MISSING}'\n\nNo matching papers.",
            f"ePrint {MISSING}",
        ),
        (
            "e-print-mcp_search_eprint",
            {"query": f"Rainbow {MISSING}"},
            f"2 result(s) for 'Rainbow {MISSING}'\n\n[2018/947] On the security of Rainbow",
            f"ePrint {MISSING}",
        ),
        (
            "e-print-mcp_eprint_fulltext",
            {"paper_id": MISSING, "fetch": False},
            f"{MISSING} is not held, and fetch=false. Find available formats on the archive "
            f"page: https://eprint.iacr.org/{MISSING}",
            f"ePrint {MISSING}",
        ),
        (
            "library-mcp_paper_status",
            {"identifier": MISSING},
            f"No paper eprint:{MISSING} is catalogued and no index knows it. find_papers(words "
            "of its title) finds it by title; paper_status and fetch_paper look an identifier "
            "up in the indexes.",
            f"ePrint {MISSING}",
        ),
        (
            "library-mcp_find_papers",
            {"query": MISSING},
            f"17 paper(s) for '{MISSING}', showing 1\u20132 in the library:\n\n1. Multiple-Valued "
            "Plaintext-Checking\n   doi:10.46586/tches.v2023.i3.473-503 · cited 73",
            f"ePrint {MISSING}",
        ),
        (
            "paper-search-mcp_papers_by_ids",
            {"identifiers": [RAINBOW, MISSING]},
            json.dumps(
                {
                    "found": [{"identifier": RAINBOW, "paper": {"year": 2022}}],
                    "missing": [*(f"10.1000/{n}" for n in range(3000000, 3000040)), MISSING],
                    "notes": [],
                }
            ),
            f"ePrint {MISSING}",
        ),
        (
            "paper-search-mcp_papers_by_ids",
            {"identifiers": [RAINBOW, NO_DOI, MISSING], "format": "text"},
            f"1 of 3 found\n- {RAINBOW}: UOV (2022)\nNot found: {NO_DOI}, {MISSING}",
            f"ePrint {MISSING}",
        ),
        (
            "paper-search-mcp_crossref_search",
            {"query": NO_DOI},
            f"Crossref results for '{NO_DOI}' — 7645425 total matches\n\n1. A paper",
            f"doi:{NO_DOI}",
        ),
        (
            "paper-search-mcp_paper_copies",
            {"identifier": NO_DOI},
            f"Copies of {NO_DOI}: 0\n(none listed by any source)",
            f"doi:{NO_DOI}",
        ),
        (
            "paper-search-mcp_arxiv_search",
            {"query": "2301.99999"},
            "arXiv results for '2301.99999' — 0 total matches\n\nNo results.",
            "arXiv:2301.99999",
        ),
        (
            "web-fetch-mcp_web_fetch",
            {"url": f"https://eprint.iacr.org/{MISSING}"},
            f"[http] https://eprint.iacr.org/{MISSING}\n\n(c) 2026. No results for {MISSING}.",
            f"ePrint {MISSING}",
        ),
        (
            "web-fetch-mcp_web_fetch",
            {"url": f"https://eprint.iacr.org/search?q={MISSING.replace('/', '%2F')}"},
            f"Search the archive, 2026\n\nNo results for {MISSING}.",
            f"ePrint {MISSING}",
        ),
        (
            "firecrawl-mcp_firecrawl_scrape",
            {"url": f"https://eprint.iacr.org/{MISSING}"},
            json.dumps(
                {
                    "markdown": "Page not found",
                    "metadata": {
                        "sourceURL": f"https://eprint.iacr.org/{MISSING}",
                        "statusCode": 404,
                    },
                }
            ),
            f"ePrint {MISSING}",
        ),
        (
            "pdf_search",
            {"path": "papers/rainbow.pdf", "query": MISSING},
            f"0 hits for '{MISSING}' in papers/rainbow.pdf (sha256 {'a' * 64})",
            f"ePrint {MISSING}",
        ),
    ],
)
def test_an_answer_that_only_repeats_the_lookup_is_no_sighting(
    project: Project, tool: str, arguments: Json, answer: str, cites: str
) -> None:
    """CR-51 (a): each is a successful answer to a lookup of a work that does not exist. The
    finding names the lookup, so that nobody has to repeat it; and its own remedy, a lookup,
    does not close it when the answer is this."""
    project.cites(f"The bound is from {cites}.")
    assert len(project.check()) == 1
    (finding,) = project.latest
    own = tool in HARNESS_TOOL_NAMES
    message = project.called(tool, arguments, answer if own else connector(answer))
    project.cites("Nothing cited.")
    assert project.check() == []
    assert project.finding(finding)["status"] == "open"
    set_fixed(project, finding)
    project.cites(f"Again, the bound of {cites}.")
    (statement,) = project.check()
    assert f"Looked up, and not returned: {cited(cites)[0].label} in {message}." in statement


@pytest.mark.parametrize(
    "answer",
    [
        "Could not find 2023/9999.",
        "Failed to resolve the identifier 2023/9999",
        "No matching publication found for 2023/9999.",
        "2023/9999: not found",
        "The paper 2023/9999 does not exist.",
        "* Missing: 2022/214, 2023/9999",
        '{"results": {"2023/9999": null}}',
        '{"papers": [], "not_found": ["2023/9999"]}',
        '{"id": "2023/9999", "found": false, "at": "2026-12-24"}',
        '{"id": "2023/9999", "error": "paper not found", "at": "2026-12-24"}',
        "- 2022/214: Rainbow (2022)\n- 2023/9999 (not found)",
        "| 2023/9999 | not found | 2026-12-24 |",
    ],
)
def test_a_server_that_has_no_such_work_is_no_sighting(project: Project, answer: str) -> None:
    """CR-51 (a): other servers have other words for it, and may give the time of day."""
    project.called("some-server_lookup", {"id": MISSING}, connector(answer))
    project.cites(f"The bound is from ePrint {MISSING}.")
    assert len(project.check()) == 1


def set_fixed(project: Project, finding: str, status: str = "fixed", author: Author = USER) -> None:
    """The user's word on a finding, or the agent's dismissal of it."""
    dismisses = status == "dismissed"
    project.findings.respond(
        "p",
        "s",
        {
            "finding": finding,
            "expected": project.finding(finding)["revision"],
            "action": "dismiss" if dismisses else "set",
            "explanation": "I looked at it myself.",
            **({} if dismisses else {"status": status}),
            "operation_id": f"respond-{finding[-8:]}-{status}",
        },
        author,
    )


ARCH = "IACR Cryptol. ePrint Arch."
WRITTEN = {
    # As the styles of BibTeX print DBLP's entries, read with ``pdf_pages``.
    "ePrint 2020/1343": f"[p1:2] {ARCH} , 2020:1343,\n[p1:3] 2020.",
    "ePrint 2022/214": f"[p2:8] {ARCH} p. 214 (2022)",
    "ePrint 2022/975": "[p2:4] on SIDH. IACR\n[p2:5] Cryptol. ePrint Arch. , page 975, 2022.",
    "ePrint 2023/331": f"[p2:2] , Raccoon , {ARCH}\n[p2:3] (2023), 331.",
    "ePrint 2022/1703": f"[p2:1] , A paper , {ARCH},\n[p2:2] (2022), p. 1703.",
    "ePrint 2009/317": f"[p1:8] {ARCH} 2009 (2009), 317. https://eprint.iacr.org/\n[p1:9] 2009/317",
    "ePrint 2006/451": f"[p1:3] and MAC algorithms, {ARCH} 2006 (2006) 451.",
    "ePrint 2022/1329": f"[p2:2] theory and practice, {ARCH} (2022) 1329.",
    "ePrint 2010/019": f"[p1:5] On AES. {ARCH} 2010 , 2010 , 19.",
    "ePrint 2015/095": "[p1:20] https://eprint.iacr.org/2015/\n[p1:21] 095.",
    "ePrint 2022/1026": f"journal = {{{ARCH}}},\n  pages = {{1026}},\n  year = {{2022}},",
    "ePrint 2023/736": json.dumps({"name": ARCH, "pages": "736", "volume": "2023"}),
    "ePrint 2010/5": "https://eprint.iacr.org/2010/005.pdf",
    f"doi:{RAINBOW_DOI}": "| CRYPTO | https://doi.org/10.1007/978-3-031-15979-4\\_16 |",
    "doi:10.13154/tosc.v2018.i1.126-159": "[p10:6] 10.13154/tosc.v2018.i1.\n[p10:7] 126-159",
    "doi:10.1007/978-981-99-8739-9_4": "[p9:1] 10.1007/978-981-99-8739-\n[p9:2] 9_4",
    "doi:10.1016/0022-314X(83)90002-1": "[p9:3] 10.1016/0022-314X(83)\n[p9:4] 90002-1",
    "arXiv:2301.01234": "arXiv:2301.01234v3 [cs.CR] 3 Jan 2023",
    "arXiv:cs.CR/0505061": "arXiv:cs/0505061v2 [cs.CR] 24 May 2005",
    "arXiv:math/0309285": "arXiv:math.NT/0309285",
}
"""Works as a document cites them, each as a source writes it."""


@pytest.mark.parametrize("work", WRITTEN)
def test_a_work_is_found_in_the_way_a_source_writes_it(project: Project, work: str) -> None:
    """CR-51: bibliographies, title pages and addresses do not write what a document does,
    and a PDF breaks it over two lines."""
    listed = connector(f"On lattices, 2021.\n{WRITTEN[work]}\n[p10:9] [25] Another, 2022.")
    project.called("library-mcp_read_paper", {"identifier": "doi:10.1/x"}, listed)
    project.report(f"We cite {work}.")
    assert project.check() == []


@pytest.mark.parametrize(
    ("arguments", "answer"),
    [
        # What the library says of a search: how many papers there are of each year.
        ({"query": "sieve"}, "In the set, of ePrint Archive: 2026: 10 (Dec 1) \u00b7 2025: 6"),
        ({"query": "sieve"}, f"[23] {ARCH} , page 91, 2025.\n[24] Smith. {ARCH} , 2025:7, 2025."),
        ({"query": "sieve"}, f"[1] {ARCH} , page 610, 2025.\n[2] {ARCH} , page 1006, 2025."),
        ({"query": "sieve"}, f"[9] J. Crypt., page 24, 2019.\n[23] {ARCH} , 2025.\n[24] Roe."),
        (
            {"query": "ePrint Archive 2025/6"},
            "1 paper for '2025/6' of ePrint Archive:\n\n[2025/91] A paper, 2025",
        ),
    ],
)
def test_numbers_beside_the_word_eprint_are_not_all_reports(
    project: Project, arguments: Json, answer: str
) -> None:
    """CR-51: a count of a year's papers, a bibliography's own numbers, a longer number, and
    what the call asked for."""
    project.called("library-mcp_search_library", arguments, connector(answer))
    project.report("We cite ePrint 2025/006 and ePrint 2025/024.")
    (statement,) = project.check()
    assert "cites ePrint 2025/006, ePrint 2025/024, which" in statement


def test_a_work_inside_a_longer_identifier_is_not_found(project: Project) -> None:
    """CR-51: the index finds ``2023/148`` in ``2023/1487``; the text around it tells."""
    near = {
        "ePrint 2023/148": "ePrint 2023/1487",
        "ePrint 2010/5": "2010/050 and 2010/500",
        f"doi:{RAINBOW_DOI}": f"{RAINBOW_DOI}7 and {RAINBOW_DOI}-2",
        "doi:10.1007/978-981-99-8739-9_4": "10.1007/978-981-99-8739-9_41 and 978-981-99-8739-9_4",
        "arXiv:2301.0123": "arXiv:2301.01234",
        "arXiv:math/0309285": "arXiv:math-ph/0309285 and arXiv:math/0309285123",
    }
    project.called("some-server_b", {"q": "x"}, connector("\n".join(near.values())))
    project.report(*(f"We cite {work}." for work in near))
    (statement,) = project.check()
    assert all(cited(work)[0].label in statement for work in near)


def held_texts(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The archived texts read from now on, by their numbers."""
    read: list[int] = []
    held = Archive.held

    def counted(self: Archive, found: Any) -> Entry:
        read.append(found.doc)
        return held(self, found)

    monkeypatch.setattr(Archive, "held", counted)
    return read


def test_a_whole_bibliography_is_looked_up(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR-51: the one invented report of a survey is found wherever it stands in the list,
    and the listing that holds the others is read once, not once for each."""
    numbers = [f"{year}/{number}" for year in range(2015, 2025) for number in range(700, 710)]
    listing = "\n".join(f"{number}  A paper on lattices" for number in numbers)
    made = {"id": "call-1", "type": "function"}
    made |= {"function": {"name": "shell", "arguments": '{"script": "cat listing.txt"}'}}
    project.append(Entry("assistant", "assistant", None, tool_calls=(made,)))
    sample, saved = ran(listing[:200]), {"call-output/e1/stdout.txt": listing}
    project.append(
        Entry("tool", "tool_result", sample, source="shell", call_id="call-1", saved=saved)
    )
    read = held_texts(monkeypatch)
    project.report("\n".join(f"- ePrint {n}." for n in (*numbers[:85], MISSING, *numbers[85:])))
    (statement,) = project.check()
    assert f"cites ePrint {MISSING}, which" in statement
    assert len(read) == len(set(read))


def test_an_identifier_a_tool_brought_up_itself_counts(project: Project) -> None:
    """CR-51 (a): what stands around it matters only for one the call itself sent."""
    project.called(
        "library-mcp_find_papers",
        {"query": "breaking rainbow"},
        connector(f"1. Breaking Rainbow\nNo newer version of eprint/{MISSING} is not held."),
    )
    project.cites(f"The bound is from ePrint {MISSING}.")
    assert project.check() == []


def test_a_failed_or_refused_call_is_no_sighting(project: Project) -> None:
    """CR-51 (a): its result is the platform's record of it, with a notice on it or not."""
    for kind, message in (("tool_error", f"no {MISSING}"), ("approval_denied", f"for {MISSING}")):
        error = dump({"error": {"kind": kind, "message": message}})
        project.called("web-fetch-mcp_web_fetch", {"q": "x"}, error)
        project.called("some-server_b", {"q": "x"}, dump({"tool_result": error, "job_notices": []}))
    project.cites(f"The bound is from ePrint {MISSING}.")
    assert len(project.check()) == 1


def test_a_notice_that_rode_on_a_result_is_not_its_answer(project: Project) -> None:
    """CR-51: a finished child's outcome comes in the message of whichever result is next.
    The child's words are no source's; the result beside them, escaped in JSON, still is."""

    def riding(text: str) -> str:
        outcome = ToolOutcome(text)
        summary = f"The best attack is ePrint {MISSING} (Smith and Jones)."
        payload = [{"delegation_id": "dlg-1", "summary_head": summary}]
        notice = Notice("delegations", ("dlg-1",), DELEGATIONS_ATTACHED.text, payload)
        transcript = SimpleNamespace(identities=lambda _source: set[str](), notified=None)
        attach_notices(cast(Any, transcript), outcome, 20_000, [notice])
        assert MISSING in outcome.text
        return outcome.text

    page = f"papers/uov.pdf (sha256 {'a' * 64})\n[p3:1] doi:{RAINBOW_DOI}\n[p3:2] on UOV"
    project.called("pdf_pages", {"path": "papers/uov.pdf", "pages": "3"}, riding(page))
    listed = connector(f'[{RAINBOW}] "Breaking Rainbow"')
    project.called("library-mcp_search_library", {"query": "uov"}, riding(listed))
    project.cites(f"ePrint {MISSING} improves on ePrint {RAINBOW} and doi:{RAINBOW_DOI}.")
    (statement,) = project.check()
    assert f"cites ePrint {MISSING}, which" in statement


def test_later_records_do_not_hide_the_result_that_found_a_paper(project: Project) -> None:
    """CR-51: the more a project works with a paper, the more its records and files repeat
    it; none of them pushes the search that found it out of reach."""
    project.looked_up()
    for number in range(identifiers.HITS + 5):
        project.called("document_read", {"document": "report"}, f"b2: ePrint {RAINBOW}")
        project.called("shell", {"script": f"tail -{number} refs.md"}, ran(f"ePrint {RAINBOW}"))
    project.cites(f"The attack is ePrint {RAINBOW}.")
    assert project.check() == []


# What counts as seen: the research sandbox.


def test_a_file_an_agent_only_read_is_a_sighting(project: Project) -> None:
    """CR-51 (b): a paper list the user attached, read before any agent wrote what it holds,
    each identifier at the start or the end of a line of a JSON result."""
    papers = [f"ePrint {RAINBOW}", f"doi:{RAINBOW_DOI}", "arXiv:2301.01234"]
    bib = f"@inproceedings{{Beu22,\n  doi = {{{RAINBOW_DOI}}},\n}}\n"
    project.called("read_file", {"path": "refs.bib"}, opened("refs.bib", bib))
    lines = f"{RAINBOW}\n{NO_DOI}\n2301.01234 test generation\n"
    project.called("read_file", {"path": "papers.txt"}, opened("papers.txt", lines))
    project.cites(f"We use {', '.join(papers)} and doi:{NO_DOI}.")
    assert project.check() == []


def test_the_sandbox_printing_back_what_an_agent_wrote_is_no_sighting(project: Project) -> None:
    """CR-51 (b): once an agent has written an identifier, as a link too, its own scripts and
    files can print it back."""
    link = f"[ePrint {MISSING}](https://eprint.iacr.org/{MISSING})"
    project.called("write_file", {"path": "refs.md", "content": link}, dump({"written": "refs.md"}))
    project.called("shell", {"script": "cat refs.md"}, ran(link))
    project.called("read_file", {"path": "refs.md"}, opened("refs.md", link))
    printed = f"print('https://eprint.iacr.org/{MISSING}')"
    project.called("python", {"code": printed}, cell(f"https://eprint.iacr.org/{MISSING}\n"))
    project.cites(f"The bound is from ePrint {MISSING}.")
    assert len(project.check()) == 1


async def test_a_run_of_the_harness_leaves_what_the_check_reads(harness: Harness) -> None:
    """CR-51 (b): the archive as a real run leaves it, its calls and results in the
    harness's own form. A file that held a paper list before any agent wrote one of its
    identifiers, a script that printed back what it was given, and a fetch."""
    listing = r"printf 'Papers\narXiv:%d.%s\nePrint %d/%d\n' 2301 01234 2022 214 > papers.txt"
    fetch = "curl() { echo '<title>A paper</title>'; }; curl -s https://eprint.iacr.org/2020/1343"
    await harness.run(
        "run-1",
        [
            Reply("I list them.", calls=[call("shell", script=listing)]),
            Reply("I read them.", calls=[call("read_file", path="papers.txt")]),
            Reply("I recall one.", calls=[call("shell", script=f"echo ePrint {MISSING}")]),
            Reply("And another.", calls=[call("shell", script=fetch)]),
            Reply("Done."),
        ],
    )
    documents = harness.documents()
    sightings = Sightings(ReviewStore(documents), PROJECT)
    works = cited(f"arXiv:2301.01234, ePrint {RAINBOW}, ePrint {MISSING} and ePrint 2020/1343")
    arxiv, rainbow, missing, fetched = map(sightings.seen, works)
    documents.close()
    assert arxiv == rainbow
    assert rainbow is not None
    assert rainbow.endswith(", an output of read_file")
    assert missing is None
    assert fetched == UNDECIDED


@pytest.mark.parametrize(
    ("tool", "code"),
    [
        ("shell", f"curl -s https://eprint.iacr.org/{MISSING} | grep '<title>'"),
        ("shell", f"wget -q https://eprint.iacr.org/{MISSING}.pdf -O r.pdf"),
        (
            "python",
            f"import requests\nfor n in ['{RAINBOW}', '{MISSING}']:\n"
            "    print(requests.get(f'https://eprint.iacr.org/{n}').status_code)",
        ),
        ("start_job", f"for n in {MISSING}; do curl -sO https://eprint.iacr.org/$n.pdf; done"),
        (
            "python",
            f"import requests\nfor n in ['{MISSING}']:\n"
            "    print(requests.get('https://api.openalex.org/works', {'search': n}).json())",
        ),
    ],
)
def test_a_script_that_fetches_the_works_address_decides_nothing(
    project: Project, tool: str, code: str
) -> None:
    """CR-51 (b): what it shows is as it was written to: the work is neither reported, nor
    taken as seen."""
    argument = "code" if tool == "python" else "script"
    project.called(tool, {argument: code}, ran(""))
    project.cites(f"The bound is from ePrint {MISSING}.")
    assert project.check() == []
    assert Sightings(project.reviews, "p").seen(cited(f"ePrint {MISSING}")[0]) == UNDECIDED


def test_a_script_that_fetches_something_else_changes_nothing(project: Project) -> None:
    """CR-51 (b): one that only writes the address, and one that fetches another."""
    written = f"cat > refs.md <<EOF\nhttps://eprint.iacr.org/{MISSING}\nEOF"
    project.called("shell", {"script": written}, ran(""))
    project.called("shell", {"script": f"curl -s https://eprint.iacr.org/{RAINBOW}"}, ran(""))
    project.cites(f"The attack is ePrint {MISSING}.")
    assert len(project.check()) == 1


def test_the_platforms_own_records_are_no_sighting(project: Project) -> None:
    """CR-51: the harness's record tools, a delegated run's own result and an outcome's
    notice among them, show agents their own text back."""
    project.said(f"The bound is that of ePrint {MISSING}.")
    for tool in ("ledger_read", "document_read", "submit_result", "find_artifacts", "publish"):
        project.called(tool, {"entry": "REF-1"}, f"the bound of ePrint {MISSING}")
    project.append(Entry("user", "outcome", f"It is ePrint {MISSING}.", source="delegations"))
    project.briefed(f"Check the bound of ePrint {MISSING} and report.")
    project.cites(f"The bound is from ePrint {MISSING}.")
    assert len(project.check()) == 1


def test_the_harness_has_the_tools_the_check_names() -> None:
    """A tool renamed or added is a record until it is named: only a connector's is a source
    without being named."""
    assert SANDBOX | OUTSIDE <= HARNESS_TOOL_NAMES
    assert not SANDBOX & OUTSIDE


# What counts as seen: the user's own words.


def commented(project: Project, body: str) -> None:
    """A comment of the user's on the report, addressed to no session, which the agent reads
    with a record tool."""
    Annotations(project.documents).change(
        "p",
        project.document,
        {
            "action": "create",
            "anchor": {"revision": 1, "block": "b2"},
            "body": body,
            "operation_id": "comment",
        },
        USER,
    )
    project.called("document_comments", {"document": "report"}, dump({"body": body}))


@pytest.mark.parametrize(
    "said",
    [
        "Start from ePrint 2022/214, which I read last week.",
        "I was looking at ePrint 2022/214, none of whose bounds is tight.",
        "No result beats ePrint 2022/214.",
        "Missing: ePrint 2022/214. I could not find ePrint 2022/214 in your summary.",
        '{"filename": "Beullens 2022-214.pdf", "path": "uploads/Beullens 2022-214.pdf"}',
    ],
)
def test_a_message_of_the_users_is_a_sighting(project: Project, said: str) -> None:
    """CR-51 (c): their own words, whatever they say of the work but that there is none, and
    the name of a file they attached."""
    project.wrote(said)
    project.cites(f"We build on ePrint {RAINBOW}.")
    assert project.check() == []


def test_a_file_named_after_a_report_is_no_sighting_of_an_agents(project: Project) -> None:
    """CR-51 (c): an agent, or a script of its own, may have given the file that name."""
    project.called("list_files", {"path": "papers"}, "papers/2023-9999.pdf")
    page = f"papers/2023-9999.pdf (sha256 {'a' * 64})\n[p1:1] On UOV, 2023"
    project.called("pdf_pages", {"path": "papers/2023-9999.pdf", "pages": "1"}, page)
    project.cites(f"We build on ePrint {MISSING}.")
    assert len(project.check()) == 1


def test_an_answer_in_the_users_own_words_is_a_sighting(project: Project) -> None:
    """CR-51 (c): an option the user picked is the agent's."""
    question = {"question": "Which one?", "options": [{"label": f"ePrint {MISSING}"}]}
    picked = {"question_id": "q-1", "answer": "picked", "picked": [f"ePrint {MISSING}"]}
    project.called("ask_user", question, json.dumps(picked))
    own = {"question_id": "q-2", "answer": "own_words", "text": f"Use doi:{NO_DOI} instead."}
    project.called("ask_user", {"question": "Which other?"}, json.dumps(own))
    project.cites(f"We build on doi:{NO_DOI} and ePrint {MISSING}.")
    (statement,) = project.check()
    assert f"cites ePrint {MISSING}, which" in statement


def test_a_comment_of_the_users_is_a_sighting(project: Project) -> None:
    """CR-51 (c): one the agent read with ``document_comments``, a record tool."""
    project.report("The bound of the attack.")
    commented(project, f"ePrint {RAINBOW} has a better bound than this.")
    project.cites(f"The bound is from ePrint {RAINBOW}.")
    assert project.check() == []


@pytest.mark.parametrize("said", ["Is {} real?", "I checked: {} does not exist.", "{}?!"])
def test_what_the_user_says_of_an_agents_citation_vouches_for_nothing(
    project: Project, said: str
) -> None:
    """CR-51 (c): a question about an invented citation, in the chat, an answer, a comment
    or a revision of theirs, neither hides it nor closes its finding."""
    asked = said.format(f"ePrint {MISSING}")
    project.said(f"The bound is from ePrint {MISSING}.")
    project.report(f"The bound is from ePrint {MISSING}.")
    project.wrote(asked)
    assert len(project.check()) == 1
    commented(project, asked)
    own = {"question_id": "q-1", "answer": "own_words", "text": asked}
    project.called("ask_user", {"question": "Anything else?"}, json.dumps(own))
    project.cites(asked, USER)
    project.cites("Nothing cited.")
    project.check()
    assert len(project.reported()) == 1


def test_a_comment_that_came_before_the_agents_citation_vouches_for_it(project: Project) -> None:
    """CR-51 (c): the agent wrote the identifier because the user had."""
    project.clock.advance(100 * 365 * 24 * 3600)  # past the comment's own time
    project.report("The bound of the attack.")
    commented(project, f"ePrint {RAINBOW} has a better bound than this.")
    project.said(f"I will use ePrint {RAINBOW}.")
    project.cites(f"The bound is from ePrint {RAINBOW}.")
    assert project.check() == []


def test_the_memory_the_user_accepted_and_a_skill_every_run_gets_count(project: Project) -> None:
    """CR-51: neither is in a message of the archive: both are in the system message."""
    ProjectMemory(project.documents).change(
        "p",
        {"operation_id": "u1", "action": "add", "text": f"Our baseline is ePrint {RAINBOW}."},
        USER,
    )
    body = f"---\nname: uov\ndescription: UOV.\n---\nSee doi:{RAINBOW_DOI}.\n"
    files = (PackFile("uov/SKILL.md", body.encode()),)
    digest = hashlib.sha256(body.encode()).hexdigest()
    skills = SkillStore.of(project.documents)
    skills.add(
        "pack",
        snapshot(Fetched("archive", "pack.tar", "", files, (), archive_sha256=digest)),
        USER,
    )
    skills.pin("p", "pack", USER)
    project.cites(f"We build on ePrint {RAINBOW}.")
    project.cites(f"See doi:{RAINBOW_DOI}.")
    (statement,) = project.check()  # pinned, but no run starts with it
    assert f"DOI {RAINBOW_DOI}" in statement
    (finding,) = project.latest
    skills.set_settings("p", USER, 0, always=("pack/uov",), excluded=())
    project.cites("Nothing cited.")
    assert project.check() == []
    assert project.fixed == [finding]


def test_a_revision_of_the_users_vouches_for_what_it_brought_in(project: Project) -> None:
    """CR-51 (c): a citation the user wrote into a document or an entry is theirs, beside
    one of the same proceedings too, and an agent's later revision carries it on."""
    volume = "10.1007/978-3-031-15979-4"
    found = connector(f"DOI {volume}_12")
    project.called("paper-search-mcp_paper_details", {"identifier": f"{volume}_12"}, found)
    project.report(f"The bound of doi:{volume}_12.")
    added = f"By doi:{volume}_12, ePrint {RAINBOW}, doi:{volume}_13 and doi:{volume}\\_14."
    project.revise(added, author=USER)
    project.revise(added, "It is tight.")
    project.cites("The bound is tight.")
    said = f"The bound is tight by doi:{RAINBOW_DOI}."
    project.changes({"entry": "C-1", "expected": 1, "statement": said}, USER)
    project.changes({"entry": "C-1", "expected": 2, "title": "The tight bound"}, MAIN)
    assert project.check() == []
    seen = Sightings(project.reviews, "p").seen(cited(f"ePrint {RAINBOW}")[0])
    assert seen == f"revision 2 of document {project.document}, which the user wrote"


def test_a_number_the_user_corrected_to_the_start_of_the_agents_is_theirs(
    project: Project,
) -> None:
    """CR-51 (c): a revision that held ``2023/1487`` did not hold ``2023/148``."""
    project.report("See ePrint 2023/1487.", "An end.")
    project.revise("See ePrint 2023/148.", "An end.", author=USER)
    project.revise("See ePrint 2023/148.", "Another end.")
    assert project.check() == []


def test_an_edit_of_the_users_elsewhere_vouches_for_nothing(project: Project) -> None:
    """CR-51 (c): a revision holds the whole text, the agent's invented citation in it. A
    typo the user corrects, before the first review or after it, neither hides it nor
    closes its finding."""
    project.cites(f"By ePrint {MISSING}.")
    project.changes({"entry": "C-1", "expected": 1, "title": "The bound"}, USER)
    project.report(f"The attack is doi:{NO_DOI}.", "Teh end.")
    project.revise(f"The attack is doi:{NO_DOI}.", "The end.", author=USER)
    said = project.check()
    assert len(said) == 2
    project.revise(f"The attack is doi:{NO_DOI}.", "The end.", "One more paragraph.")
    assert project.check() == []
    assert len(project.reported()) == 2


# Which citations are checked, and how often.


def test_a_citation_in_a_list_or_a_table_is_read_once(project: Project) -> None:
    """CR-51: in the item that holds it, not in the list and the item too; and an item that
    says ePrint makes no report of a ratio in another."""
    project.looked_up()
    project.report(
        f"- Beullens. ePrint {RAINBOW}.\n- Smith. ePrint {MISSING}.\n- Parameters: 2003/1024.",
        f"| Source | Number |\n| --- | --- |\n| ePrint | {RAINBOW} |\n| ratio | 2004/1024 |",
        f"::: theorem Beullens (doi:{NO_DOI})\nThe bound holds.\n:::",
    )
    (statement,) = project.check()
    blocks = [anchor["block"] for anchor in project.finding(project.latest[0])["anchors"]]
    cites = f"of document report cite ePrint {MISSING}, DOI {NO_DOI}, which"
    assert f"Blocks {', '.join(blocks)} {cites}" in statement
    mapped = project.documents.mapped("p", project.document)
    kinds = [mapped.parsed.blocks[mapped.block_ids.index(block)].kind for block in blocks]
    assert kinds == ["paragraph", "container"]


def test_only_what_the_newest_revision_cites_is_reported(project: Project) -> None:
    """CR-51: a review holds every revision since the last, and earlier ones as context. A
    number mistyped in one and corrected in the next is no finding, a document has one, and
    a corrected number never comes back."""
    project.looked_up()
    project.report("The attack is ePrint 2022/241.")
    project.revise(f"The attack is ePrint {RAINBOW}.")
    project.cites("The attack is ePrint 2022/241.")
    corrected = {"entry": "C-1", "expected": 1, "statement": f"The attack is ePrint {RAINBOW}."}
    project.changes(corrected, MAIN)
    assert project.check() == []
    project.revise(f"The attack is ePrint {RAINBOW}.", "See ePrint 2023/9990.")
    project.revise(f"The attack is ePrint {RAINBOW}.", "See ePrint 2023/9990 and 2023/9991.")
    (statement,) = project.check()
    assert "cites ePrint 2023/9990, ePrint 2023/9991, which" in statement
    project.revise(f"The attack is ePrint {RAINBOW}.", "See the paper.")
    set_fixed(project, project.latest[0])
    for number in range(1, 4):
        project.revise(f"The attack is ePrint {RAINBOW}.", "See the paper.", *["More."] * number)
        assert project.check() == []


def test_a_citation_the_user_corrected_since_is_not_reported(project: Project) -> None:
    """CR-51: the user's own revisions are not reviewed, but the text they left is what
    counts."""
    project.report(f"The attack is ePrint {MISSING}.")
    project.cites(f"The attack is ePrint {MISSING}.")
    review = project.dispatch()
    project.revise("The attack is Beullens'.", author=USER)
    project.changes({"entry": "C-1", "expected": 1, "statement": "It is Beullens'."}, USER)
    assert cited_identifiers(project.reviews, "p", "s", review, "owner") == ([], [])


@pytest.mark.parametrize(
    ("status", "author", "again"),
    [
        ("open", USER, 0),
        ("dismissed", MAIN, 0),
        ("dismissed", USER, 0),
        ("fixed", USER, 1),
        ("stale", USER, 1),
    ],
)
def test_an_identifier_is_not_reported_twice(
    project: Project, status: str, author: Author, again: int
) -> None:
    """CR-51: not while its finding is open, whatever else changes and wherever it is cited,
    nor once the agent or the user dismissed it; after any other end it may be."""
    project.report(f"The bound is from ePrint {MISSING}.", "An end.")
    assert len(project.check()) == 1
    if status != "open":
        set_fixed(project, project.latest[0], status, author)
    project.revise(f"The bound is from ePrint {MISSING}.", "Another end.")
    project.cites(f"The bound is from ePrint {MISSING}.")
    assert len(project.check()) == again


def test_the_check_marks_its_finding_fixed_once_every_identifier_was_seen(
    project: Project,
) -> None:
    """CR-51, CR-41: the check's own pass, recorded as the platform's, saying which message
    shows it; a re-check that waited is no longer queued."""
    project.report(f"The bound is from ePrint {RAINBOW} and doi:{NO_DOI}.")
    assert len(project.check()) == 1
    (finding,) = project.latest
    fields = ("status", "recheck")
    message = project.looked_up()
    project.revise(f"The bound is that of ePrint {RAINBOW} and doi:{NO_DOI}.")
    project.check()
    found = project.finding(finding)
    assert found["status"] == "open"  # one of the two is not enough
    assert found["recheck"] is not None
    details = connector(f"A Paper (2023)\nDOI {NO_DOI} · cited by 0")
    project.called("paper-search-mcp_paper_details", {"identifier": NO_DOI}, details)
    project.cites("Nothing cited.")
    assert project.check() == []
    found = project.finding(finding)
    assert [found[field] for field in fields] == ["fixed", None]
    assert project.fixed == [finding]
    last = found["history"][-1]
    assert (last["actor"], last["actor_kind"]) == ("platform:reference", "platform")
    assert f"ePrint {RAINBOW} in {message}, a result of e-print-mcp_get_eprint" in last["reason"]


@pytest.mark.parametrize("deleted", [False, True])
def test_a_work_that_nothing_cites_any_longer_is_settled(project: Project, deleted: bool) -> None:
    """CR-51: the remedy's ways may be mixed: one identifier looked up, the other taken
    out, or the document with it. Moved to another entry, the citation still stands."""
    project.report(f"By ePrint {RAINBOW}.", f"By ePrint {MISSING}.")
    assert len(project.check()) == 1
    (finding,) = project.latest
    message = project.looked_up()
    project.cites(f"The bound is from ePrint {MISSING}.")
    if deleted:
        project.documents.delete("p", project.document, author=USER, reason="Not needed.")
    else:
        project.revise(f"By ePrint {RAINBOW}.", "By Beullens.")
    assert project.check() == []
    assert project.fixed == []
    project.changes({"entry": "C-1", "expected": 1, "statement": "It is Beullens' bound."}, MAIN)
    assert project.check() == []
    assert project.fixed == [finding]
    assert project.finding(finding)["history"][-1]["reason"] == (
        f"No longer in a document or ledger entry: ePrint {MISSING}. Seen since: ePrint {RAINBOW} "
        f"in {message}, a result of e-print-mcp_get_eprint."
    )


def test_an_answer_that_says_what_was_corrected_is_not_reported(project: Project) -> None:
    """CR-51: nor does it keep the finding on what was corrected open."""
    project.cites(f"By ePrint {MISSING}.")
    assert len(project.check()) == 1
    (finding,) = project.latest
    project.changes({"entry": "C-1", "expected": 1, "statement": "By Beullens."}, MAIN)
    project.answered(f"C-1 no longer cites ePrint {MISSING}, which no server has.")
    assert project.check(final=True) == []
    assert project.fixed == [finding]


def test_a_finding_on_an_answer_ends_only_when_its_works_are_seen(project: Project) -> None:
    """CR-51: the answer stays as it was given, whether or not anything else cites them."""
    project.cites(f"By ePrint {MISSING}.")
    project.answered(f"It is from ePrint {MISSING}.")
    assert len(project.check(final=True)) == 1
    (finding,) = project.latest
    project.changes({"entry": "C-1", "expected": 1, "statement": "By Beullens."}, MAIN)
    assert project.check() == []
    assert project.fixed == []
    project.looked_up(MISSING)
    project.cites("Nothing cited.")
    assert project.check() == []
    assert project.fixed == [finding]


def test_a_review_closes_every_finding_it_can(project: Project) -> None:
    """CR-51: those that stay open, however many, keep none after them from closing."""
    numbers = [f"2023/{number}" for number in range(9900, 9912)]
    for number in numbers:
        project.cites(f"The bound is from ePrint {number}.")
        assert len(project.check()) == 1
    (last,) = project.latest
    project.looked_up(numbers[-1])
    project.cites("Nothing cited.")
    project.check()
    assert project.finding(last)["status"] == "fixed"
    assert len(project.reported()) == len(numbers) - 1


@pytest.mark.parametrize("replaces", [False, True])
def test_a_reviewers_finding_on_the_same_block_is_another(project: Project, replaces: bool) -> None:
    """CR-51: a reviewer that records a ``reference`` finding of its own there neither
    rewrites the check's nor keeps it from closing; and the check never closes the
    reviewer's, though it takes the place of its own."""
    project.report(f"Theorem 4 of ePrint {RAINBOW} states the bound.")
    review = project.dispatch()
    ((checked,), _) = cited_identifiers(project.reviews, "p", "s", review, "owner")
    anchors = [
        {"evidence": anchor["evidence"], "block": "b2"}
        for anchor in project.finding(checked["finding"])["anchors"]
    ]
    raised = project.findings.create(
        "p",
        "s",
        review,
        "owner",
        {
            "severity": "warn",
            "category": "reference",
            "statement": "Theorem 4 states 2^89, not 2^98.",
            "anchors": anchors,
            "operation_id": "reviewer-1",
            **({"supersedes": checked["finding"]} if replaces else {}),
        },
    )
    project.reviews.finish("p", "s", review, "owner", "findings", "Two findings.")
    assert raised["finding_id"] != checked["finding"]
    # The works say whose finding it is, wherever the workspace reads it: the check's
    # statement is no reviewer's words, however long its history grows.
    assert project.finding(checked["finding"])["identifiers"] == {
        f"eprint:{RAINBOW}": f"ePrint {RAINBOW}"
    }
    assert project.finding(raised["finding_id"])["identifiers"] is None
    project.looked_up()
    project.cites("Nothing cited.")
    project.check()
    status = project.finding(checked["finding"])["status"]
    assert status == ("superseded" if replaces else "fixed")
    assert project.finding(raised["finding_id"])["status"] == "open"


def test_what_a_recheck_puts_in_its_place_is_about_the_same_works(project: Project) -> None:
    """CR-51: a rewording that keeps the citation is re-checked, and the reviewer, who can
    only see that it is still there, leaves a successor. The identifier is not reported
    beside it, and the successor closes as the finding would have; the reviewer's own
    finding on the same block, of the same review, is another and does not."""
    project.report(f"The bound is from ePrint {RAINBOW}.")
    assert len(project.check()) == 1
    (finding,) = project.latest
    project.revise(f"The bound is that of ePrint {RAINBOW}.")
    review = project.dispatch("confirmation")
    assert cited_identifiers(project.reviews, "p", "s", review, "owner") == ([], [])
    read_confirmation(project.reviews, review)
    new = next(
        item["evidence"]
        for item in project.reviews.manifest("p", "s", review, limit=20)["evidence"]
        if item["kind"] == "document" and item["locator"].get("revision") == 2
    )
    decided = project.findings.decide(
        "p",
        "s",
        review,
        "owner",
        {
            "finding": finding,
            "expected": project.finding(finding)["revision"],
            "decision": "unresolved",
            "explanation": "The new revision cites the same report.",
            "anchors": [{"evidence": new, "block": "b2"}],
            "operation_id": "decide-1",
        },
    )
    raised = project.findings.create(
        "p",
        "s",
        review,
        "owner",
        {
            "severity": "warn",
            "category": "reference",
            "statement": "The report's bound is 2^89, not 2^98.",
            "anchors": [{"evidence": new, "block": "b2"}],
            "operation_id": "reviewer-1",
        },
    )
    project.reviews.finish("p", "s", review, "owner", "findings", "It is still there.")
    project.revise(f"The bound is that of ePrint {RAINBOW}.", "One more paragraph.")
    assert project.check() == []
    project.looked_up()
    project.cites("Nothing cited.")
    project.check()
    assert project.fixed == [decided["successor"]]
    assert project.finding(raised["finding_id"])["status"] == "open"


def test_the_final_answer_is_checked_in_the_runs_final_review(project: Project) -> None:
    """CR-51: the run's other messages are not, nor is the answer in any other review. One
    longer than a review item holds is cut, and is read as its JSON."""
    project.answered(f"Working on it; see ePrint {MISSING}.")
    assert project.check() == []
    project.cites(f"We follow doi:{NO_DOI}.")
    project.answered(f"The bound is that of the paper.\nePrint {MISSING} has it.")
    said = project.check(final=True)
    assert f"The run's final answer cites ePrint {MISSING}, which" in said[0]
    assert len(said) == 2


def test_an_answer_too_long_for_its_item_is_read_as_far_as_it_goes(project: Project) -> None:
    text = json.dumps({"role": "assistant", "content": f"See:\n{MISSING} on ePrint\n" + "a" * 90})
    project.reviews.observe(
        "p",
        "s",
        "message:1",
        "transcript",
        {"run": "author-1", "archive": {"id": "msg-" + "0" * 16, "position": 1}},
        {"role": "assistant", "content": text[:60] + "\n… evidence omitted …\n", "truncated": True},
    )
    (statement,) = project.check(final=True)
    assert f"The run's final answer cites ePrint {MISSING}, which" in statement


# Bounds, and projects older than their archive.


@pytest.mark.parametrize("bound", ["MAX_WORKS", "HITS", "MAX_CHARACTERS"])
def test_a_look_that_a_bound_ended_decides_nothing(
    project: Project, monkeypatch: pytest.MonkeyPatch, bound: str
) -> None:
    """CR-51: past a bound the check says nothing, and closes nothing."""
    project.cites(f"The bound is from ePrint {MISSING}.")
    assert len(project.check()) == 1
    (finding,) = project.latest
    for number in range(3):
        project.called(
            "some-server_b", {"q": f"ePrint {MISSING}"}, connector(f"'ePrint {MISSING}'")
        )
        project.said(f"Attempt {number} at ePrint {MISSING} and ePrint 2023/9990.")
    monkeypatch.setattr(identifiers, bound, {"MAX_WORKS": 0, "HITS": 3, "MAX_CHARACTERS": 9}[bound])
    project.cites("The bound is from ePrint 2023/9990.")
    assert project.check() == []
    assert project.finding(finding)["status"] == "open"


def test_new_citations_are_looked_up_before_the_open_findings_works(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR-51: a bound leaves out what has its finding already."""
    project.cites(f"The bound is from ePrint {MISSING}.")
    assert len(project.check()) == 1
    monkeypatch.setattr(identifiers, "MAX_WORKS", 1)
    project.cites("The bound is from ePrint 2023/9990.")
    (statement,) = project.check()
    assert "cites ePrint 2023/9990, which" in statement


def test_an_answer_about_many_works_is_read_once(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR-51: a batch that names none of what it was asked for is no more text for each."""
    numbers = [f"2023/{number}" for number in range(9980, 9990)]
    answer = "None of these is held. " + "Papers of 2022. " * 100
    project.called("some-server_batch", {"ids": numbers}, connector(answer))
    monkeypatch.setattr(identifiers, "MAX_CHARACTERS", 3 * len(answer))
    seen = Sightings(project.reviews, "p")
    assert {seen.seen(work) for number in numbers for work in cited(f"ePrint {number}")} == {
        UNDECIDED
    }
    assert len(answer) < seen.characters < 2 * len(answer)


def test_a_review_reads_no_more_text_than_its_bound(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number in range(9990, 9994):
        project.called("shell", {"script": f"tail -{number} papers"}, ran(f"ePrint 2023/{number}"))
    read = held_texts(monkeypatch)
    monkeypatch.setattr(identifiers, "MAX_CHARACTERS", 9)
    project.cites("We cite ePrint 2023/9990, 2023/9991, 2023/9992 and 2023/9993.")
    assert project.check() == []
    assert len(read) == 1


def test_a_project_older_than_its_archive_reads_its_own_records(project: Project) -> None:
    """CR-51 (d): while the archive lacks runs that ran before it, what a document or an
    entry held before its first message is taken as seen; what came later is not."""
    with project.documents.control.write() as tx:
        # A run of the session that the archive holds no message of: it ran before it.
        tx.sql.execute(
            "INSERT INTO runs(project_id,session_id,name,run_id,started_at,record) "
            "VALUES('p','s','20260101T000000000Z-author-0','author-0',"
            "'2026-01-01T00:00:00+00:00','{}')"
        )
    project.report(f"From ePrint {RAINBOW}, read before the archive.")
    project.clock.advance(100 * 365 * 24 * 3600)  # the archive's first message is later
    project.said("I go on.")
    project.revise(f"From ePrint {RAINBOW}, read before the archive.", "An end.")
    assert project.check() == []
    seen = Sightings(project.reviews, "p").seen(cited(f"ePrint {RAINBOW}")[0])
    assert seen == f"revision 1 of document {project.document}, which is older than the archive"


def test_a_revision_later_than_the_archive_is_no_sighting(project: Project) -> None:
    """CR-51 (d): nor is any revision of a project whose archive lacks nothing."""
    project.report(f"From ePrint {MISSING}.")
    project.clock.advance(100 * 365 * 24 * 3600)
    project.said("I go on.")
    assert len(project.check()) == 1


# In the review.


async def test_the_reviewer_is_told_of_the_findings_and_of_those_marked_fixed(
    project: Project,
) -> None:
    """CR-51: the check runs before the model, which is told what it recorded, with the
    copied numbers, and what it closed, so that it decides neither."""
    project.report(f"The bound is from ePrint {RAINBOW}.")
    assert len(project.check()) == 1
    (closed,) = project.latest
    project.looked_up()
    project.revise(f"The bound is that of ePrint {RAINBOW} and ePrint {MISSING}.")
    review = project.dispatch()
    finished = {"outcome": "findings", "summary": "The platform found a bare citation."}
    model = ScriptedModel.from_json([{"text": json.dumps(finished)}])
    await ReviewerRunner(project.reviews, "p", "s", review, "owner", model).run()
    opening = json.loads(model.requests[0][1]["content"])
    (told,) = opening["platform_findings"]["findings"]
    assert f"cites ePrint {MISSING}, which" in told["statement"]
    assert "identifiers it cites" in opening["platform_findings"]["about"]
    assert opening["platform_fixed"]["findings"] == [closed]
    assert project.reviews.run("p", "s", review)["state"] == "findings"


async def test_a_recheck_of_a_finding_the_check_marked_fixed_can_pass(project: Project) -> None:
    """CR-51: the author looked the work up and reworded the citation, which queued the
    finding's re-check. The check settles it before the reviewer does, so the review sent
    to answer it is not left inconclusive for want of its answer."""
    project.report(f"The bound is from ePrint {RAINBOW}.")
    assert len(project.check()) == 1
    (finding,) = project.latest
    project.looked_up()
    project.revise(f"The bound is that of ePrint {RAINBOW}.")
    review = project.dispatch("confirmation")
    opening = await passes(project, review)
    assert opening["platform_fixed"]["findings"] == [finding]
    assert project.reviews.run("p", "s", review)["state"] == "passed"


async def passes(project: Project, review: str) -> Json:
    """Run a review whose reviewer checks an item and finds nothing; its opening message."""
    evidence = project.reviews.manifest("p", "s", review)["evidence"][0]["evidence"]
    checked = {"statement": "It reads as it should.", "evidence": [evidence]}
    checked |= {"purpose_note": "Record what was checked."}
    turns = [
        {"tool_calls": [{"name": "review_checked", "arguments": checked}]},
        {"text": json.dumps({"outcome": "passed", "summary": "Read it all."})},
    ]
    model = ScriptedModel.from_json(turns)
    await ReviewerRunner(project.reviews, "p", "s", review, "owner", model).run()
    return json.loads(model.requests[0][1]["content"])


async def test_a_failure_in_the_check_leaves_the_review_running(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR-51: the review goes on to its verdict, with nothing of the check's."""

    def broken(*_: object, **__: object) -> list[object]:
        raise RuntimeError("the index is unavailable")

    monkeypatch.setattr(Archive, "holding", broken)
    project.cites(f"The bound is from ePrint {MISSING}.")
    review = project.dispatch()
    assert "platform_findings" not in await passes(project, review)
    assert project.reviews.run("p", "s", review)["state"] == "passed"
