# SPDX-License-Identifier: MIT
"""Cited identifiers (docs/specs/consistency-review.md, CR-51).

Before the model reviews a snapshot, the platform reads the identifiers of outside works
that its ledger entries and document blocks cite, and, in a run's final review, the ones
its final answer cites: ePrint reports, DOIs and arXiv IDs. Each is looked for in what the
project has seen: the result of a tool that brings in outside text, the research sandbox's
output, or the user's own words. The ones no source returned become a ``warn`` finding of
the review, anchored where they are cited, which does not say that the work does not
exist: the check compares identifiers, and needs no model. Once each identifier one of its
findings names was returned by a source, or no document or ledger entry cites it any
longer, the check marks that finding fixed.

Where a rule must choose, it stays silent: a false alarm teaches the reader to pass over
the check, and a missed case only leaves things as they were.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from typing import Final, NamedTuple, cast
from urllib.parse import unquote

from sandbox_science.orchestrator import jsontext
from sandbox_science.orchestrator.context.history.archive import Archive, Held
from sandbox_science.orchestrator.context.history.descriptors import ledger_key
from sandbox_science.orchestrator.context.history.reads import Register
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.documents.errors import DocumentError
from sandbox_science.orchestrator.ledger import Ledger
from sandbox_science.orchestrator.ledger.provenance import EPRINT_FIRST, users_words
from sandbox_science.orchestrator.messages import failed
from sandbox_science.orchestrator.notices import unframed
from sandbox_science.orchestrator.papers import paper_id
from sandbox_science.orchestrator.question_tool import ASK_USER
from sandbox_science.orchestrator.skills import SkillStore

from .findings import Findings
from .store import Json, ReviewStore, digest, dump, is_final, stored_json

PREFIX: Final = "The platform's check of cited identifiers (CR-51): "

REMEDY: Final = (
    "Look up each identifier by itself, as 2023/1487, 10.1007/\u2026 or arXiv:2301.01234, with "
    "a source tool that takes one, or the work by its title when that finds nothing: a search "
    "seldom finds a number. Once a source has returned them all, the platform marks this "
    "finding fixed. Or correct the identifier, or take the citation out."
)

ACTOR: Final = "platform:reference"
"""Who marks this check's findings fixed, in their history (CR-40)."""

MAX_FINDINGS: Final = 3
"""The most findings the check records in one review, which leaves the reviewer room."""

MAX_NAMED: Final = 8
"""The most identifiers a finding's statement names; it counts the rest."""

MAX_ANCHORS: Final = 8
"""The most anchors a finding has (``FindingInput``)."""

MAX_WORKS: Final = 200
"""The most works looked up in one review: a whole bibliography."""

HITS: Final = 50
"""The most texts one look for a work goes through: past them it has decided nothing."""

MAX_CHARACTERS: Final = 8 * 1024 * 1024
"""The most characters of archived text one review reads."""

UNDECIDED: Final = ""
"""Where a work was seen when the check cannot tell, as when a bound ended the look for it:
it is not reported, and a finding that names it stays open."""

SANDBOX: Final = frozenset(
    {"shell", "python", "sage", "read_file", "list_files", "glob", "grep"}
    | {"start_job", "list_jobs", "job_status", "wait_jobs", "cancel_job"}
)
"""The research sandbox's tools, whose output can be what an agent's own scripts and
files print back."""

_USER: Final = ("user", "task", "comment")
"""The kinds of archived message that hold the user's words."""

CODE: Final = {"shell": "script", "python": "code", "sage": "code", "start_job": "script"}
"""The sandbox's tools that run code, each with the argument that holds it."""

OUTSIDE: Final = frozenset({"pdf_info", "pdf_pages", "pdf_search", "skills"})
"""The harness's own tools that bring in outside text. A connector's tools bring in outside
text too; every other tool of the harness shows agents their own records and files, or
gives them the user's answer (``ask_user``)."""

_ESCAPED: Final = re.compile(r"\\+([^\w\s]|[nrt_])")
_BREAKS: Final = {"n": "\n", "r": "\n", "t": "\t"}
_HYPHENS: Final = str.maketrans("\u2010\u2011\u2012\u2212", "----")
_RANGE: Final = re.compile(r"(?<=\d)\u2013(?=\d)")


def _plain(text: str) -> str:
    """``text`` without the escapes of JSON and Markdown (``\\n``, ``\\"``, ``4\\_16``),
    however deep, and with typographic hyphens plain. A result is archived as JSON, where
    a line begins ``\\nRFC 8439``; one that was cut is no JSON any more."""
    text = _ESCAPED.sub(lambda found: _BREAKS.get(found[1], found[1]), text)
    return _RANGE.sub("-", text.translate(_HYPHENS))


@dataclass(frozen=True, slots=True)
class Work:
    """An outside work, by its identifier."""

    key: str
    """One key for the work, however it is written (``papers.paper_id``)."""
    label: str
    """How a finding names it."""


_NAMES: Final = {"eprint": "ePrint ", "doi": "DOI ", "arxiv": "arXiv "}


def _work(scheme: str, value: str) -> Work:
    """The work ``value`` names in ``scheme``, one of the ledger's."""
    key = paper_id(scheme, value) or f"{scheme}:{value}"
    normal = value if scheme == "doi" else key.partition(":")[2]
    return Work(key, _NAMES[scheme] + normal)


_EPRINT: Final = re.compile(
    r"(?i)(?:\be-?print\W{0,4}(?:archive\W{0,3})?(?:(?:report|paper)s?\W{0,3})?"
    r"|\beprint\.iacr\.org/|\bia\.cr/)(\d{4})/(\d{1,5})(?!\d|/\d|\.\d)"
)
_SAYS_EPRINT: Final = re.compile(r"(?i)e-?print|\biacr\b")
_BARE: Final = re.compile(r"(?<![\w/.$=+-])(?<!= )(\d{4})/(\d{3,4})(?!\w|/\d|\.\d)")
_ARXIV: Final = re.compile(
    r"(?i)\barxiv(?:\.org/(?:abs|pdf|html)/|\W{0,4})"
    r"(\d{4}\.\d{4,5}|[a-z]+(?:-[a-z]+)?(?:\.[a-z]{2})?/\d{7})(?:v\d+)?(?!\d|\.\d)"
)
_DOI: Final = re.compile(r"(?i)(?<![\d.])10\.\d{4,9}/[-.()/:\w]+", re.ASCII)
_DECIMAL: Final = re.compile(r"\d{1,4}(?:\.\d+)?")
_STANDARDS: Final = ("10.6028/", "10.17487/")
"""The DOIs of NIST publications and RFCs. Standards are not checked: they are the works an
expert names from memory, and rightly (13 of 13 in a report on ML-KEM and TLS)."""


def _doi(written: str) -> str:
    """A DOI as matched, without the bracket that closes one before it, the punctuation
    that ends its sentence, or the ``.pdf`` of its address."""
    depth = 0
    for index, character in enumerate(written):
        depth += (character == "(") - (character == ")")
        if depth < 0:
            written = written[:index]
            break
    return re.sub(r"(?i)\.pdf$", "", written.rstrip("._-:/("))


_WRAP: Final = re.compile(r"(?<![\s\\]) ?\n[ \t]*(?=[^\s>|#*+-])(?!\d+[.)]\s)")
"""A line break inside a paragraph: one that begins no list item, table row, heading, quote
or paragraph, and is no hard break."""


def cited(text: str) -> list[Work]:
    """The outside works an agent's ``text`` cites, each once, in order. A bare
    ``2023/1487`` is an ePrint report only in a paragraph, list item or table row that also
    says ePrint or IACR, since elsewhere it is a fraction, and a bare ``2301.01234`` is no
    arXiv ID, since it is a decimal; a year and the next (``2010/2011``) are a season."""
    works: dict[str, Work] = {}
    # What was wrapped after a hyphen, as a DOI may be, goes on without a space.
    text = _WRAP.sub(lambda at: " " if at.string[at.start() - 1] != "-" else "", _plain(text))
    for line in text.splitlines():
        found: dict[int, Work] = {}
        reports = [*_EPRINT.finditer(line)]
        if _SAYS_EPRINT.search(line) is not None:
            reports += _BARE.finditer(line)
        for match in reports:
            year, number = int(match[1]), int(match[2])
            if EPRINT_FIRST <= year <= date.today().year + 1 and number not in (0, year + 1):
                found[match.start(1)] = _work("eprint", f"{year}/{number}")
        for match in _ARXIV.finditer(line):
            # ``math.NT/0309285`` is ``math/0309285``, whose subject class sources leave out.
            value = re.sub(r"(?i)\.[a-z]{2}(?=/)", "", match[1])
            found[match.start(1)] = _work("arxiv", value)
        for match in _DOI.finditer(line):
            value = _doi(match[0])
            suffix = value.partition("/")[2]
            # The DOI of an arXiv paper holds its identifier, which names it;
            # ``10.1234/20.5678`` is as likely two decimals.
            if (
                suffix
                and not _DECIMAL.fullmatch(suffix)
                and not value.startswith(_STANDARDS)
                and found.keys().isdisjoint(range(*match.span()))
            ):
                found[match.start()] = _work("doi", value)
        for at in sorted(found):
            works.setdefault(found[at].key, found[at])
    return list(works.values())


_LINE: Final = r"\[p\d+:\d+\](?:\s*\[[-\d., ]*\])?"
"""What ``pdf_pages`` puts before a line: its citation, and its box."""
_WRAPPED: Final = rf"(?:[ \t]*\n\s*(?:{_LINE}\s*)?)?"
"""Where an identifier is broken over two lines of a PDF, after its own punctuation."""
_LONG: Final = re.compile(r"\d{5,}")


class _Forms(NamedTuple):
    """How a source writes a work, in lower case."""

    pattern: re.Pattern[str]
    """What is this work and no other: ``2023/148`` is inside ``2023/1487`` too."""
    texts: tuple[str, ...]
    """What to look for: one of these, or of ``beside``, is in each way of writing it."""
    beside: Mapping[str, tuple[str, ...]] = {}
    """What is too common to look for alone, by what the same text holds as well."""

    def every(self) -> Iterator[str]:
        yield from self.texts
        for texts in self.beside.values():
            yield from texts


@lru_cache(maxsize=1024)
def _written(work: Work) -> _Forms:
    """How a source writes ``work``."""
    scheme, _, value = work.key.partition(":")
    if scheme == "eprint":
        return _report(*value.split("/"))
    if scheme == "arxiv":
        archive, slash, number = value.rpartition("/")
        # ``math/0309285`` is ``math.NT/0309285`` as well, with its subject class.
        named = rf"{re.escape(archive)}(?:\.[a-z]{{2}})?/" if slash else ""
        ends = r"(?:v\d+)?(?!\d|\.\d)"
        pattern = rf"(?<!\d)(?<!\d\.){named}{re.escape(number)}{ends}"
        return _Forms(re.compile(pattern), (number,))
    # A DOI is looked for by the last of its longest numbers, which no line break splits,
    # or, without a long one, by two texts, one of which any one break leaves whole.
    suffix = value.partition("/")[2]
    if numbers := _LONG.findall(suffix):
        texts = (max(reversed(numbers), key=len),)
    else:
        breaks = [at.end() for at in re.finditer(r"[-./_()]", value)]
        cut = max(at for at in breaks if len(value) - at >= 5)
        late = min((at for at in breaks if at > cut), default=0)
        # Never its registrant's prefix alone, which all of a publisher's papers have.
        texts = value[cut:], *([value[:late]] if late > len(value) - len(suffix) else [])
    wrapped = re.sub(r"\\[-.)]|[/_]", lambda at: at[0] + _WRAPPED, re.escape(value))
    ends = r"(?!\w|[-_(:]\w|\.(?!(?:pdf|html?|xml|full)\b)\w)"
    return _Forms(re.compile(rf"(?<![\d.]){wrapped}{ends}"), texts)


def _report(year: str, padded: str) -> _Forms:
    """How a source writes an ePrint report: ``2022/214``, or as DBLP has it, an article
    whose journal's volume is the year and whose page is the number. A bibliography has that
    as ``ePrint Arch. 2022: 214``, ``ePrint Arch., page 214, 2022``, ``ePrint Arch. p. 214
    (2022)``, ``ePrint Arch. 2022 (2022), 214`` or ``ePrint Arch. (2022) 214``, and BibTeX and
    JSON in fields."""
    short = padded.lstrip("0")
    numbers = tuple(dict.fromkeys((padded, short)))
    # What stands between the journal, the year and the page.
    gap = (
        rf"(?:[^\w\n]|_|\n(?!\n)|{_LINE}"
        rf"|\b(?:pp?|pages?|vol(?:ume)?|year|no|number|{year})\b){{0,60}}?"
    )
    # Not the next entry's ``[24]``, nor a call's ``2023/9999`` that the answer repeats.
    page = rf"(?<![\d/\[])0*{short}(?!\d)"
    journal = rf"\b(?:eprint|arch(?:ive)?)\b{gap}(?:{page}{gap}\b{year}\b|\b{year}\b{gap}{page})"
    numbered = rf"(?<!\d){year}/{_WRAPPED}0*{short}(?!\d)"
    pages = [f"{year}{by}{number}" for by in (":", ": ", ", ") for number in numbers]
    pages += [f"{short}, {year}", f"{short} ({year})", f"({year}), {short}"]
    pages += [f"page {short},", f"p. {short},", f"({year}), p. {short}", f"] p. {short}"]
    # The year before the page, as Elsevier's styles and the chemists' have it.
    pages += [f"({year}) {number}" for number in numbers]
    pages += [f"{year} , {number}" for number in numbers]  # a space the PDF left before it
    pages += [f"{{{short}}}", f'"{short}"', f'\\"{short}\\"']
    pages += [f"] {number}" for number in numbers]  # at the start of a PDF's line
    return _Forms(
        re.compile(f"{numbered}|{journal}"),
        tuple(f"{year}/{number}" for number in numbers),
        {"eprint": tuple(pages)},
    )


def places(text: str, work: Work) -> list[tuple[int, int]]:
    """Where ``text``, plain and in lower case, holds ``work``: each place's start and end,
    in order. Only what is around a text to look for is matched, so that a long listing is
    searched, not parsed."""
    forms = _written(work)
    found: set[tuple[int, int]] = set()
    for wanted in forms.every():
        reach = len(work.key) + 200
        at = text.find(wanted)
        while at >= 0:
            end = at + 2 * reach
            for match in forms.pattern.finditer(text, max(0, at - reach), end):
                if match.end() < end:  # else the text goes on, and the next round has it
                    found.add(match.span())
            at = text.find(wanted, at + reach)
    return sorted(found)


def _files(work: Work) -> tuple[str, ...]:
    """What a file of an ePrint report is called by its number, which has no slash there:
    ``2022-214.pdf``. None for another work."""
    scheme, _, value = work.key.partition(":")
    return tuple(value.replace("/", by) + ".pdf" for by in "-_") if scheme == "eprint" else ()


_MEMBERS: Final = re.compile(r'"(?:query|missing|not_?found)"\s*:\s*(?:"[^"]*"|\[[^\[\]]*\])')
"""The members of a JSON answer that repeat what was asked, or list what is not there."""
_NONE_BEFORE: Final = re.compile(
    r"(?:\bno\s+(?:(?:such|matching)\s+)?(?:paper|work|publication|record|result|match|document"
    r"|entry|article|hit)\w*|\b(?:not|cannot|unable\s+to|failed\s+to)\s+(?:find|fetch|resolve"
    r"|retrieve))"
    r"(?:\s+(?:an?|the|paper|found|matches|for|with|has|id|identifier|doi|number))*\s+\S{0,60}$"
)
_NONE_AFTER: Final = re.compile(
    r"""['")\]:,| (-]{0,5}(?:(?:is|was)\s+not\s+(?:held|found|known|catalogued)\b"""
    r"|not\s+found\b|does\s+not\s+exist\b|null\b"
    r"|\"?(?:found|exists|success|ok)\"\s*:\s*false\b"
    r"|\"?(?:error|status|message|detail)\"\s*:\s*\""
    r"(?:no\s+(?:such\s+)?(?:paper|record|result|match)|(?:\w+\s+)?not[\s_]found)\b)"
    r"|:[ \t]*0[ \t]*(?:$|\n)"
)
_NONE_LISTED: Final = re.compile(r"[ \t*-]*(?:not found|missing)\b[^:\n]{0,40}:")
"""What says that a server has no such work: before the identifier (``No paper with id``),
after it (``2023/9999 is not held``, ``"id": "2023/9999", "found": false``), or at the start
of the line that lists it (``Not found: …``)."""
_YEAR: Final = r"(?<![\w./-])(?:19|20)\d\d(?![\w/]|\.\d)"
_PAGES: Final = r"\bphysical pages? \d"
_DATED: Final = re.compile(rf"{_YEAR}|{_PAGES}", re.ASCII)
"""What an answer about a paper has, in whatever words: a year, a page's copyright's
included, or the pages of the paper's text. Enough for the check to be unsure of it."""
_RECORD: Final = re.compile(rf"(?<!\u00a9 )(?<!\(c\) )(?<!copyright ){_YEAR}|{_PAGES}", re.ASCII)
"""What a server's answer about a paper has and its refusal has not: the same, except that
a page's copyright year is no paper's record. Only this says that an answer brought one."""
_LABELLED: Final = re.compile(
    r"(?:\b\w*(?:id|identifier|doi|eprint|arxiv|number|report|paper|url|link)\W{0,4}:"
    r"|\||(?:^|\n)[ \t]*(?:[-*+]|\d+[.)]))[ \t*]*$"
)
"""What stands before an identifier a record shows in quotes (``- **ID:** `2022/214` ``):
its name, the border of its cell, or the mark of its list item."""
_ADDRESSES: Final = ("url", "urls", "uri")
"""The arguments of a connector's tool that name an address to fetch."""
_ONE: Final = re.compile(r"(?i)\w*(?:id|identifier|doi)")
"""The arguments that name one paper, which a tool answers with that paper or with none."""
_UNFETCHED: Final = re.compile(r"\"status_?code\"\s*:\s*[45]\d\d")
"""What a connector says of an address where nothing is."""
_FETCHES: Final = re.compile(r"\b(?:curl|wget|requests|urllib\w*|urlopen|httpx|aiohttp)\b")
_URL: Final = re.compile(r"https?://[^\s'\"<>]*[^\s'\"<>.,;:&|)\]}]")
_ARCHIVES: Final = re.compile(
    r"\b(?:eprint\.iacr|doi|arxiv|crossref|openalex|semanticscholar|dblp|datacite)\.org\b"
    r"|\bia\.cr\b"
)


def _brought(text: str, work: Work) -> bool | None:
    """Whether an answer or output brings ``work`` in: a line of it, or an object of its
    JSON, holds the work, and does not say that there is none. None when none holds it."""
    denied: dict[int, bool] = {}
    line = read = 0
    for start, end in places(text, work):
        line = max(text.rfind(begins, read, start) for begins in "\n{}") + 1 or line
        read = end
        if line not in denied:
            denied[line] = _NONE_LISTED.match(text, line, start) is not None
        denied[line] = (
            denied[line]
            or _NONE_BEFORE.search(text, max(line, start - 200), start) is not None
            or _NONE_AFTER.match(text, end) is not None
        )
    return not all(denied.values()) if denied else None


def _answered(text: str, sent: Sequence[tuple[str, str]], work: Work) -> bool | None:
    """Whether the answer to a call that ``sent`` the work itself, in arguments each by its
    name and value, brings it back: a server that has none repeats what it was asked, in
    quotes, in its ``query``, or in the address it did not find. None when the check cannot
    tell: an answer that neither refuses in words the check knows nor has a paper's record;
    a record without the identifier, for a call that asked for one paper, since the server
    may file it under another; one that shows the identifier in quotes as its own; and the
    page of a search that does not refuse, which repeats what it was asked in a way of its
    own."""
    one = fetched = searched = False
    shown = text
    for name, value in sent:
        one = one or _ONE.fullmatch(name) is not None
        if name in _ADDRESSES:
            fetched = True
            searched = searched or bool(places(value.partition("?")[2], work))
            text, shown = text.replace(value, " "), shown.replace(value, " ")
        for said in {value, *(value[start:end] for start, end in places(value, work))}:
            quoted = re.escape(said)
            # A JSON answer holds what it found in double quotes too, as a member's name or
            # its value.
            echo = re.compile(
                rf"['`\u2018\u201c]{quoted}['`\u2019\u201d]"
                rf"|(?<!\":)(?<!\": )(?<!\" : )(?<!\[)(?<!\",)(?<!\", )\"{quoted}\"(?!\s*:)"
            )
            text = echo.sub(" ", text)
            shown = echo.sub(_unlabelled, shown)
    text = _MEMBERS.sub(" ", text)
    if fetched and _UNFETCHED.search(text) is not None:
        return False
    brought, record = _brought(text, work), _RECORD.search(text) is not None
    # To be unsure a page's copyright year is enough; to say the work was brought back it
    # is not, so a refusal with one in its footer is no sighting.
    dated = record or _DATED.search(text) is not None
    if brought is False or (brought is None and not fetched and not (one and dated)):
        return None if dated and _brought(_MEMBERS.sub(" ", shown), work) else False
    return True if record and (brought or fetched) and not searched else None


def _unlabelled(echo: re.Match[str]) -> str:
    """A quoted identifier as it is where a record shows it, and nothing elsewhere."""
    before = echo.string[max(0, echo.start() - 40) : echo.start()]
    return echo[0] if _LABELLED.search(before) is not None else " "


def _values(value: object, name: str = "") -> Iterator[tuple[str, str]]:
    """Each text and number a JSON value holds, with the name nearest above it."""
    if isinstance(value, dict):
        for key, inner in cast(Json, value).items():
            yield from _values(inner, key)
    elif isinstance(value, list):
        for inner in cast(list[object], value):
            yield from _values(inner, name)
    elif value is not None:
        yield name, str(value)


def _object(text: str) -> Json:
    """A JSON object's members; none for any other text."""
    try:
        found: object = jsontext.loads(text)
    except ValueError:
        return {}
    return cast(Json, found) if isinstance(found, dict) else {}


def _arguments(sent: object) -> Iterator[tuple[str, str]]:
    """The name and value of each argument of a call, from the JSON it ``sent``: plain and
    in lower case, an address without its percent-escapes."""
    for name, value in _values(_object(str(sent or ""))):
        yield name, _plain(unquote(value) if name in _ADDRESSES else value).lower()


def _result(text: str) -> str:
    """What a tool returned: without the notices that rode on it, a delegation's outcome
    or a job's output among them (``loop.attach_notices``), and the line before a
    connector's result."""
    if text.startswith('{"tool_result":'):
        inner: object = _object(text).get("tool_result")
        text = inner if isinstance(inner, str) else text
    return unframed(text)


@lru_cache(maxsize=1)
def _records() -> frozenset[str]:
    """The harness's own tools that are no source (``OUTSIDE``)."""
    from sandbox_science.orchestrator.tools import HARNESS_TOOL_NAMES  # it imports this package

    return HARNESS_TOOL_NAMES - OUTSIDE


class Sightings:
    """Where the project has seen outside works, each looked for once a review."""

    def __init__(self, store: ReviewStore, project: str) -> None:
        self.documents, self.project = store.documents, project
        self.archive = Archive(store.documents.control)
        self.register = Register(store.documents.control)
        self.found: dict[str, str | None] = {}
        self.missed: dict[str, str] = {}
        """For a work a call asked for and did not get back, by its key: the message with
        the latest such answer."""
        self.texts: dict[object, str] = {}
        """What was read so far (``_once``)."""
        self.characters = 0
        self.given: tuple[list[tuple[str, str, str]], str | None] | None = None
        """What the user gave the project, and when its archive begins (``_kept``)."""
        self.current: list[str] | None = None
        """What the project's documents and ledger entries say now (``still_cited``)."""

    def seen(self, work: Work) -> str | None:
        """Where a source returned ``work`` in this project, in words; ``UNDECIDED`` when
        the check cannot tell; None when nothing did."""
        if work.key not in self.found:
            if len(self.found) >= MAX_WORKS:
                return UNDECIDED
            self.found[work.key] = self._look(work)
        return self.found[work.key]

    def _look(self, work: Work) -> str | None:
        filed = self.register.filed(self.project, *ledger_key(*work.key.split(":", 1)))
        if filed is not None:
            return f"{filed[0]}, a result of {filed[1]}, which has it under another identifier"
        forms = _written(work)
        outside = self.archive.holding(
            self.project,
            forms.texts,
            beside=forms.beside,
            kinds=("tool_result",),
            without=_records(),
            limit=HITS,
        )
        unsure = False
        for held in outside:
            returned = self._returned(held, work)
            if returned:
                return f"{held.message_id}, a result of {held.source}"
            unsure = unsure or returned is None
        # Once an agent has written the identifier, its own scripts and files can print it
        # back, and the user can ask about it: only what came before counts.
        files = _files(work)
        inside = self.archive.holding(
            self.project,
            (*forms.texts, *files),
            beside=forms.beside,
            kinds=("assistant", *_USER, "tool_result"),
            tools=SANDBOX | {ASK_USER},
            limit=HITS,
        )
        wrote = None
        for held in inside:
            text = self._text(held)
            attached = held.kind in _USER and any(name in text for name in files)
            if not attached and not places(text, work):
                continue
            if held.kind == "assistant":
                wrote = wrote or held.created
                unsure = unsure or self._asked(held, work)
            elif wrote is None and held.source in SANDBOX:
                return f"{held.message_id}, an output of {held.source}"
            elif wrote is None:
                return f"{held.message_id}, the user's words"
        kept = self._kept(work, wrote)
        if kept is not None:
            return kept
        full = HITS in (len(outside), len(inside)) or self.characters >= MAX_CHARACTERS
        return UNDECIDED if unsure or full else None

    def _once(self, key: object, read: Callable[[], str]) -> str:
        """What ``read`` gives, plain and in lower case, read once for its ``key``. Empty
        once ``MAX_CHARACTERS`` are read."""
        if key not in self.texts:
            if self.characters >= MAX_CHARACTERS:
                return ""
            text = read()
            self.characters += len(text)
            self.texts[key] = _plain(text).lower()
        return self.texts[key]

    def _text(self, held: Held) -> str:
        """What an archived text says: the user's own words in a message or an answer of
        theirs, an agent's message with its calls, or a tool's result, a failed or refused
        call's none."""

        def read() -> str:
            if held.kind in _USER:
                with self.documents.control.read() as tx:
                    return "\n".join(users_words(tx.sql, self.project, held.message_id))
            text = self.archive.held(held).text
            if held.kind == "tool_result":
                text = "" if failed(text) else _result(text)
            if held.source == ASK_USER:  # its options are the agent's words
                text = str(_object(text).get("text") or "")
            return text

        return self._once(held.doc, read)

    def _returned(self, held: Held, work: Work) -> bool | None:
        """Whether the result of a tool brings ``work`` in from outside; None when the check
        cannot tell. An answer that only repeats what its call sent does not; what a tool
        brought up itself always does."""
        text = self._text(held)
        if not places(text, work):
            return False
        sent = self._sent(held, work)
        returned = not sent or _answered(text, sent, work)
        if returned is False:
            self.missed[work.key] = held.message_id
        return returned

    def _sent(self, held: Held, work: Work) -> list[tuple[str, str]]:
        """The arguments of the call ``held`` answers that name ``work``."""
        try:
            record = self.archive.tool_record(self.project, held.message_id)
        except (ControlError, ValueError):
            return []  # a result from before calls were recorded
        values = _arguments(record.get("arguments"))
        return [(name, value) for name, value in values if places(value, work)]

    def _asked(self, held: Held, work: Work) -> bool:
        """Whether a call in an agent's message ``held`` asks for ``work`` and leaves the
        check unable to tell: a script that fetches its address, which shows what it was
        written to show, or a source that answers with a paper's record and does not repeat
        the identifier, as a list of the papers that cite it may not."""
        for call in self.archive.held(held).tool_calls:
            function = cast(Json, call.get("function") or {})
            name, sent = str(function.get("name")), str(function.get("arguments") or "")
            if name in CODE:
                script = _plain(str(_object(sent).get(CODE[name]) or "")).lower()
                if _FETCHES.search(script) is not None and places(script, work):
                    urls = _URL.findall(script)
                    if _ARCHIVES.search(script) or any(places(url, work) for url in urls):
                        return True
            elif name not in _records() and any(
                places(value, work) for _, value in _arguments(sent)
            ):
                answer = self._answer(held, str(call.get("id")))
                if _DATED.search(answer) is not None and not places(answer, work):
                    return True
        return False

    def _answer(self, held: Held, call: str) -> str:
        """The result of a ``call`` in an agent's message, as ``_text`` has it."""

        def read() -> str:
            with self.documents.control.read() as tx:
                row = tx.sql.execute(
                    "SELECT content FROM archive_messages WHERE project=? AND session=? AND run=? "
                    "AND position>? AND call_id=? ORDER BY position LIMIT 1",
                    (self.project, held.session, held.run, held.position, call),
                ).fetchone()
            return "" if row is None or failed(str(row[0])) else _result(str(row[0]))

        return self._once((held.doc, call), read)

    def _kept(self, work: Work, wrote: str | None) -> str | None:
        """Where the project keeps ``work`` among what the user wrote or gave it: the memory
        they accepted, a skill every run starts with, or, from before an agent first
        ``wrote`` the identifier, a comment on a document or the revision of a document or
        ledger entry of theirs that brought it in, which no revision before held. In a
        project older than its archive, a revision from before the archive begins too,
        whoever wrote it."""
        if self.given is None:
            self.given = self._gave(), self._begins()
        given, begins = self.given
        until = wrote or "9999"
        for where, text, created in given:
            if created < until and places(text, work):
                return where
        forms = tuple(_written(work).every())
        if work.key.startswith("doi:"):
            # Whole: the papers of a proceedings volume have its number in common.
            doi = work.key.removeprefix("doi:")
            forms = doi, doi.replace("_", "\\_")
        with self.documents.control.read() as tx:
            for form in forms:
                for those, what in ((_DOCUMENTS, "document"), (_ENTRIES, "ledger entry")):
                    for text, name, number, before in tx.sql.execute(
                        those + _SAID,
                        {
                            "project": self.project,
                            "form": f"%{form}%",
                            "whole": f"*{form}[^0-9a-z]*",
                            "begins": begins,
                            "until": until,
                        },
                    ):
                        if places(_plain(text).lower(), work):
                            why = "is older than the archive" if before else "the user wrote"
                            return f"revision {number} of {what} {name}, which {why}"
        return None

    def still_cited(self, work: Work) -> bool:
        """Whether a document or a ledger entry of the project holds ``work`` now."""
        if self.current is None:
            with self.documents.control.read() as tx:
                self.current = [
                    _plain(text).lower()
                    for those in (_DOCUMENTS, _ENTRIES)
                    for (text,) in tx.sql.execute(
                        f"{those}SELECT text FROM said WHERE head",  # noqa: S608 - fixed SQL
                        {"project": self.project},
                    )
                ]
        return any(places(text, work) for text in self.current)

    def _gave(self) -> list[tuple[str, str, str]]:
        """The short texts the user wrote or gave the project, each with what it is and, for
        a comment, when it was written; what they gave the project is no answer to an agent,
        and has no time."""
        with self.documents.control.read() as tx:
            comments = tx.sql.execute(_COMMENTS, (self.project,)).fetchall()
            memory = tx.sql.execute(_MEMORY, (self.project,)).fetchall()
        texts = [
            ("a comment of the user's", str(text), datetime.fromtimestamp(at, UTC).isoformat())
            for text, at in comments
        ]
        accepted = "the project memory, which the user accepted"
        texts += [(accepted, str(text), "") for (text,) in memory]
        skills = SkillStore.of(self.documents)
        loaded = skills.effective(self.project)
        texts += [
            (
                f"the skill {entry.qualified}, which every run starts with",
                skills.served_body(entry),
                "",
            )
            for entry in loaded.entries
            if entry.qualified in loaded.always
        ]
        return [(where, _plain(text).lower(), created) for where, text, created in texts]

    def _begins(self) -> str | None:
        """When the project's first archived message was kept, while the archive lacks runs
        that ran before it existed (``Archive.coverage``); None when it lacks none. An
        archive with no message at all begins after everything the project keeps."""
        if "runs_not_archived" not in self.archive.coverage(self.project):
            return None
        with self.documents.control.read() as tx:
            (first,) = tx.sql.execute(
                "SELECT min(created) FROM archive_messages WHERE project=?", (self.project,)
            ).fetchone()
        return "9999" if first is None else str(first)


_COMMENTS: Final = (
    "SELECT e.body,e.created_at FROM annotation_entries e "
    "JOIN annotation_threads t USING(thread_id) "
    "JOIN documents d USING(document_id) WHERE d.project_id=? "
    "AND json_extract(e.author,'$.kind')='user'"
)
_MEMORY: Final = (
    "SELECT v.text FROM memory_entries e JOIN memory_versions v ON v.project=e.project "
    "AND v.entry_id=e.entry_id AND v.revision=e.head WHERE e.project=? AND e.removed=0"
)
_SAID: Final = (
    "SELECT r.text,r.id,r.number,r.created<:begins FROM said r WHERE (r.created<:begins OR "
    "r.author IN ('user','import') AND r.created<:until) AND r.text LIKE :form "
    "AND (r.created<:begins OR NOT EXISTS("
    "SELECT 1 FROM said p WHERE p.id=r.id AND p.number<r.number AND p.text LIKE :form "
    # ``2023/1487`` before it is another work than ``2023/148``.
    "AND lower(p.text)||' ' GLOB :whole)) LIMIT 20"
)
"""The revisions that hold a text: the user's that brought it in, written or imported, and
those from before the archive begins; and whether each is one of the latter."""
_DOCUMENTS: Final = (
    "WITH said AS NOT MATERIALIZED (SELECT r.document_id AS id,r.number,"
    "json_extract(r.author,'$.kind') AS author,r.created_at AS created,r.text,"
    "r.number=d.head AND d.deleted=0 AS head "
    "FROM revisions r JOIN documents d USING(document_id) WHERE d.project_id=:project) "
)
"""The revisions of the project's documents; ``head`` are those they stand at."""
_ENTRIES: Final = (
    "WITH said AS NOT MATERIALIZED (SELECT v.entry_id AS id,v.revision AS number,"
    "json_extract(v.author,'$.kind') AS author,v.created,"
    "coalesce(t.body,'')||' '||v.fields AS text,v.revision=e.head AS head "
    "FROM ledger_revisions v JOIN ledger_entries e USING(entry_id) LEFT JOIN text_revisions t "
    "ON t.subject_type='statement' AND t.subject_id=v.entry_id AND t.revision=v.statement "
    "WHERE e.project=:project) "
)
"""The same of its ledger entries."""


@dataclass(frozen=True, slots=True)
class _Place:
    """Where a review's items cite outside works: its final answer, a document, or a ledger
    entry, at the latest revision the review holds."""

    kind: str
    """``transcript``, ``document`` or ``ledger``, as the review's evidence has it."""
    id: str
    name: str
    """A document's name, or a ledger entry's handle."""
    revision: int
    cites: list[tuple[Json, Work]]
    """Each work cited, with the anchor of where."""

    def anchors(self, works: Set[str]) -> list[str]:
        """The anchors, as JSON, of where it cites ``works``, by their keys."""
        cites = (dump(anchor) for anchor, work in self.cites if work.key in works)
        return list(dict.fromkeys(cites))

    def first(self, works: Set[str]) -> list[str]:
        """The same, of each work the first alone."""
        found: dict[str, str] = {}
        for anchor, work in self.cites:
            if work.key in works:
                found.setdefault(work.key, dump(anchor))
        return list(found.values())


class _Cited(NamedTuple):
    """The works of a place that no source returned, by their keys."""

    place: _Place
    works: dict[str, Work]


def cited_identifiers(
    store: ReviewStore, project: str, session: str, review: str, owner: str
) -> tuple[list[Json], list[str]]:
    """Record the findings on the outside works that the review's own items cite and no
    source returned in this project (CR-51), as many as ``MAX_FINDINGS``: one for the final
    answer, each document and each ledger entry that is the first to cite one of them. And
    mark fixed each finding of the check's own in the session that is settled since
    (``_close``). The findings recorded, each its ID and statement, and the IDs of those
    marked fixed."""
    sightings = Sightings(store, project)
    # One reported before stays so while its finding is open, and once it was dismissed.
    known = {key for own in _own(store, project, ("open", "dismissed")) for key in own.works}
    unseen: list[_Cited] = []
    for place in _citing(store, project, session, review):
        works = {
            work.key: work
            for _, work in place.cites
            if work.key not in known and sightings.seen(work) is None
        }
        if works and (now := _newer(store, project, place)) is not None:
            works = {key: work for key, work in works.items() if places(now, work)}
        if works:
            unseen.append(_Cited(place, works))
    # Last, so that no bound leaves out a new citation for one that has its finding.
    fixed = _close(store, project, session, sightings)
    # A work is a finding's once, at the first place that cites it.
    raised: list[_Cited] = []
    taken: set[str] = set()
    for place, works in unseen:
        if first := {key: work for key, work in works.items() if key not in taken}:
            taken |= first.keys()
            raised.append(_Cited(place, first))
    recorded: list[Json] = []
    for number, (place, works) in enumerate(raised[:MAX_FINDINGS], 1):
        # The last finding is about the works of the places that have none of their own too:
        # it stays open until they are settled as well.
        rest = raised[MAX_FINDINGS:] if number == MAX_FINDINGS else []
        too = [
            (other, shared)
            for other, cites in unseen
            if other is not place and (shared := works.keys() & cites.keys())
        ]
        citing: list[tuple[_Place, Set[str]]] = [
            (place, works.keys()),
            *((other, left.keys()) for other, left in rest),
            *too,
        ]
        # Where a place first cites each work comes before where it cites it again.
        where = [at for other, keys in citing for at in other.first(keys)]
        where += [at for other, keys in citing for at in other.anchors(keys)]
        anchors = [stored_json(at) for at in dict.fromkeys(where)][:MAX_ANCHORS]
        statement = _statement(place, works, too, rest, sightings.missed)
        raw = {
            "severity": "warn",
            "category": "reference",
            "statement": statement,
            "anchors": anchors,
            "remedy": REMEDY,
            "operation_id": "cited-" + digest(dump([sorted(works), anchors]))[:24],
        }
        about = [*works.values(), *(work for _, left in rest for work in left.values())]
        named = {work.key: work.label for work in about}
        try:
            made = Findings(store).create(project, session, review, owner, raw, identifiers=named)
        except DocumentError:
            continue
        if made.get("cap_reached"):
            break
        recorded.append({"finding": made.get("finding_id"), "statement": statement})
    return recorded, fixed


def _citing(store: ReviewStore, project: str, session: str, review: str) -> list[_Place]:
    """Where the review's own items cite outside works: in a run's final review its final
    answer first, then each document and ledger entry at the latest revision the review
    holds, since a citation in one before it may be corrected."""
    run = store.run(project, session, review)
    final = is_final(run) and run["kind"] != "confirmation"
    with store.documents.control.read() as tx:
        rows = tx.sql.execute(
            "SELECT evidence_id,kind,locator,payload FROM review_evidence WHERE review_id=? "
            "AND kind IN ('ledger','document','transcript') ORDER BY ordinal",
            (review,),
        ).fetchall()
    latest: dict[tuple[str, str], tuple[int, str, Json, Json]] = {}
    for evidence, kind, raw_locator, raw_payload in rows:
        locator, payload = stored_json(raw_locator), stored_json(raw_payload)
        if kind == "transcript":
            # The answer is the newest message of the agent's.
            name = "answer"
            number = cast(Json, locator.get("archive") or {}).get("position", 0)
            if not final or payload.get("role") != "assistant":
                continue
        else:
            name = locator.get("document" if kind == "document" else "entry")
            number = locator.get("revision")
        if not isinstance(name, str) or not isinstance(number, int):
            continue  # an item of the ledger's flags
        if (kind, name) not in latest or number > latest[kind, name][0]:
            latest[kind, name] = (number, evidence, locator, payload)
    found: list[_Place] = []
    for (kind, name), (number, evidence, locator, payload) in latest.items():
        anchor: Json = {"evidence": evidence}
        if kind == "transcript":
            cites = [(anchor, work) for work in cited(_said(payload))]
        elif kind == "document":
            cites = [
                ({**anchor, "block": block}, work)
                for block, text in _blocks(store, project, name, number)
                for work in cited(text)
            ]
        else:
            cites = [
                ({**anchor, "field": field}, work)
                for field, text in (
                    ("statement", str(payload.get("statement") or "")),
                    ("fields", _fields(payload.get("fields"))),
                )
                for work in cited(text)
            ]
        if cites:
            handle = str(locator.get("handle"))
            if kind == "document":
                handle = store.documents.document(project, name).name
            found.append(_Place(kind, name, handle, number, cites))
    return sorted(found, key=lambda place: place.kind != "transcript")


def _said(payload: Json) -> str:
    """The text of a transcript item's message, which the item holds as JSON; the item's own
    content when it was cut short."""
    content = str(payload.get("content") or "")
    said: object = _object(content).get("content")
    return said if isinstance(said, str) else content


def _fields(fields: object) -> str:
    """A ledger entry's fields, a paragraph each after the name it is under, so that
    ``{"eprint": "2023/1487"}`` says ePrint beside its number."""
    return "\n\n".join(f"{name}: {value}" for name, value in _values(fields))


def _blocks(
    store: ReviewStore, project: str, document: str, revision: int
) -> Iterator[tuple[str, str]]:
    """The blocks of a document revision that hold text of their own, each with its ID: not
    a list or a quote beside the blocks in it, and of a theorem-like one its title."""
    try:
        mapped = store.documents.mapped(project, document, revision)
    except DocumentError:
        return
    for index, block in enumerate(mapped.parsed.blocks):
        if not block.children:
            yield mapped.block_ids[index], block.text
        elif block.kind == "container":
            yield mapped.block_ids[index], block.text.partition("\n")[0]


def _newer(store: ReviewStore, project: str, place: _Place) -> str | None:
    """What a document or ledger entry says now, plain and in lower case, when it has a
    later revision than the one reviewed; None otherwise."""
    try:
        if place.kind == "document":
            current = store.documents.revision(project, place.id)
            number, text = current.info.number, current.text
        elif place.kind == "ledger":
            entry = Ledger(store.documents).entry(project, place.id)
            number, text = entry.revision, f"{entry.statement}\n{_fields(entry.fields)}"
        else:
            return None
    except DocumentError:
        return None
    return _plain(text).lower() if number > place.revision else None


def _statement(
    place: _Place,
    works: Mapping[str, Work],
    too: Sequence[tuple[_Place, Set[str]]],
    rest: Sequence[_Cited],
    missed: Mapping[str, str],
) -> str:
    """The finding's statement: that this is the platform's own check, which identifiers no
    source returned and where, the other places that cite them ``too``, the lookups that did
    not return them, and the ``rest``, which have no finding of their own. It does not say
    that a work does not exist, and suggests no near match: in a project that has listed a
    year's papers, some number one digit away has nearly always been seen."""
    where, several = _where(place, works.keys())
    one = len(works) == 1
    said = [
        f"{PREFIX}{where[0].upper()}{where[1:]} {'cite' if several else 'cites'} "
        f"{_listed([work.label for work in works.values()])}, which no source returned in this "
        "project.",
        f"Whether {'the work exists' if one else 'the works exist'} the check cannot tell: it "
        "compares identifiers, and one written from memory often names another work, or none.",
    ]
    if too:
        others = _listed([_where(other, shared)[0] for other, shared in too], "; ")
        said.append(f"{'Cited' if one else 'Some or all are cited'} too in {others}.")
    if asked := [f"{works[key].label} in {missed[key]}" for key in works if key in missed]:
        said.append(f"Looked up, and not returned: {_listed(asked)}.")
    if rest:
        left = [
            f"{work.label} in {_where(other, {key})[0]}"
            for other, cites in rest
            for key, work in cites.items()
        ]
        said.append(
            "Other entries or documents of the review cite works that no source returned "
            f"either, which have no finding of their own: {_listed(left, '; ')}."
        )
    return " ".join(said)


def _where(place: _Place, works: Set[str]) -> tuple[str, bool]:
    """Where ``place`` cites ``works``, in words, and whether that is a plural: ``C-1's
    statement``, ``blocks b3, b6 of document report``."""
    if place.kind == "transcript":
        return "the run's final answer", False
    anchors = [stored_json(at) for at in place.anchors(works)]
    if place.kind == "ledger":
        fields = [str(anchor["field"]) for anchor in anchors]
        return f"{place.name}'s {' and '.join(fields)}", "fields" in fields
    blocks = [str(anchor["block"]) for anchor in anchors]
    several = len(blocks) > 1
    return f"block{'s' if several else ''} {_listed(blocks)} of document {place.name}", several


def _listed(names: Sequence[str], by: str = ", ") -> str:
    """The first ``MAX_NAMED`` of ``names``, and how many more there are."""
    rest = len(names) - MAX_NAMED
    return by.join(names[:MAX_NAMED]) + (f"{by}and {rest} more" if rest > 0 else "")


class _Own(NamedTuple):
    """A finding of this check."""

    finding: str
    works: dict[str, str]
    """The works it is about, by key and label (``Findings.create``)."""
    answered: bool
    """Whether it is about an answer, which nobody can correct."""


def _own(
    store: ReviewStore, project: str, statuses: Sequence[str], session: str | None = None
) -> list[_Own]:
    """This check's own findings in the project, or in ``session``, of ``statuses``, and the
    successors re-checks left of them, oldest first."""
    with store.documents.control.read() as tx:
        rows = tx.sql.execute(
            "SELECT f.finding_id,json_extract(t.payload,'$.identifiers'),EXISTS("
            "SELECT 1 FROM json_each(f.anchors) WHERE json_extract(value,'$.locator.archive') "
            "IS NOT NULL) FROM review_findings f "
            "JOIN review_transitions t ON t.finding_id=f.finding_id AND t.revision=1 "
            "WHERE f.project=? AND (? IS NULL OR f.session=?) AND f.category='reference' "
            "AND f.status IN (SELECT value FROM json_each(?)) "
            "AND json_extract(t.payload,'$.identifiers') IS NOT NULL ORDER BY f.rowid",
            (project, session, session, dump(list(statuses))),
        ).fetchall()
    return [_Own(finding, json.loads(works), bool(answer)) for finding, works, answer in rows]


def _close(store: ReviewStore, project: str, session: str, sightings: Sightings) -> list[str]:
    """Mark fixed each open finding of this check in the session whose works are all settled,
    saying how (CR-41, CR-51), and take it out of the re-checks' queue; the findings marked.
    A work is settled once a source returned it, or once no document or ledger entry of the
    project cites it any longer, even if an answer does, which may say what was corrected;
    not the latter for a finding about an answer, which stays as it was given."""
    closing: dict[str, str] = {}
    for finding, works, answered in _own(store, project, ("open",), session):
        seen = {label: sightings.seen(Work(key, label)) for key, label in works.items()}
        gone = [
            label
            for key, label in works.items()
            if not (seen[label] or answered or sightings.still_cited(Work(key, label)))
        ]
        if all(where or label in gone for label, where in seen.items()):
            shown = [f"{label} in {where}" for label, where in seen.items() if where]
            said = [f"No longer in a document or ledger entry: {_listed(gone)}."] if gone else []
            said += [f"Seen since: {_listed(shown, '; ')}."] if shown else []
            closing[finding] = " ".join(said)
    if not closing:
        return []
    records, closed = Findings(store), list[str]()
    with store.documents.control.write() as tx:
        for finding, reason in closing.items():
            found = records.load(tx.sql, project, session, finding)
            if found["status"] == "open":
                records.transition(
                    tx.sql,
                    found,
                    "fixed",
                    ACTOR,
                    reason,
                    {"action": "cited_identifiers_settled"},
                    columns={"recheck": None},
                )
                closed.append(finding)
    return closed
