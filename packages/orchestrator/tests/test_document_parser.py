# SPDX-License-Identifier: MIT
"""The server's Markdown parser: the shared cases, positions, front matter and limits.

The shared cases are the files the browser's tests read too
(``web/workspace/src/lib/*.fixtures.json``), so both parsers are held to the same
blocks and math spans in CI (LD-5, LD-9; LD-F2).
"""

from __future__ import annotations

import itertools
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

import pytest
import yaml as pyyaml
from markdown_it.token import Token

from sandbox_science.orchestrator.documents import blocks
from sandbox_science.orchestrator.documents.blocks import (
    MAX_BLOCKS,
    MAX_DEPTH,
    MAX_TEXT_BYTES,
    Budget,
    parse,
)
from sandbox_science.orchestrator.documents.errors import DocumentError
from sandbox_science.orchestrator.documents.frontmatter import MAX_FRONT_MATTER, read_front_matter
from sandbox_science.orchestrator.documents.parser import MAX_BLOCK_LINES, tokens

LIB = Path(__file__).resolve().parents[3] / "web" / "workspace" / "src" / "lib"
MATH = {"math_inline", "math_inline_double", "math_block", "math_block_label"}


def _cases(name: str) -> list[dict[str, Any]]:
    return json.loads((LIB / name).read_text())["cases"]


def _math(found: list[Token]) -> Iterator[Token]:
    for token in found:
        if token.type in MATH:
            yield token
        if token.children:
            yield from _math(token.children)


@pytest.mark.parametrize("case", _cases("dollarmath.fixtures.json"), ids=lambda case: case["name"])
def test_ld_f2_the_dollar_cases(case: dict[str, Any]) -> None:
    found = [[token.type, token.content, token.info] for token in _math(tokens(case["markdown"]))]
    assert found == case["math"]


@pytest.mark.parametrize(
    "case", _cases("mathdelimiters.fixtures.json"), ids=lambda case: case["name"]
)
def test_ld_f2_latex_delimiters(case: dict[str, Any]) -> None:
    found = [
        [token.type, token.content, token.markup, token.meta.get("close", token.markup)]
        for token in _math(tokens(case["markdown"]))
    ]
    assert found == case["math"]


@pytest.mark.parametrize("case", _cases("documents.fixtures.json"), ids=lambda case: case["name"])
def test_ld_f2_blocks_and_spans(case: dict[str, Any]) -> None:
    parsed = parse(case["markdown"])
    blocks = [[block.kind, block.depth, *block.lines] for block in parsed.blocks]
    assert blocks == case["blocks"]
    assert [[span.block, span.kind, span.tex] for span in parsed.spans] == case["math"]


@pytest.mark.parametrize("case", _cases("tables.fixtures.json"), ids=lambda case: case["name"])
def test_unicode_tables_and_exact_math_positions(case: dict[str, Any]) -> None:
    parsed = parse(case["markdown"])
    assert [[block.kind, block.depth, *block.lines] for block in parsed.blocks] == case["blocks"]
    assert [[span.block, span.kind, span.tex] for span in parsed.spans] == case["math"]
    assert [
        [span.open_start, span.tex_start, span.tex_end, span.close_end] for span in parsed.spans
    ] == case["positions"]
    for span in parsed.spans:
        assert span.open_start is not None
        assert span.close_end is not None
        assert (
            case["markdown"][span.open_start : span.close_end].replace("\\|", "|") == span.written
        )


def _written(parts: list[Any]) -> str:
    """A limit case's text: strings, and lists of parts that end with how often they repeat."""
    return "".join(
        part if isinstance(part, str) else _written(part[:-1]) * part[-1] for part in parts
    )


@pytest.mark.parametrize("case", _cases("limits.fixtures.json"), ids=lambda case: case["name"])
def test_texts_at_the_browsers_limits(case: dict[str, Any]) -> None:
    # Every reference is a link here, past the browser's limit too: the blocks are the same,
    # but a formula in its label is none here. A table fills in cells up to a limit of its
    # own, so the blocks can differ (LD-9).
    parsed = parse(_written(case["text"]))
    blocks = [[block.kind, block.depth, *block.lines] for block in parsed.blocks]
    assert blocks == case.get("server", case.get("blocks"))
    formulas = [[span.block, span.kind, span.tex] for span in parsed.spans]
    assert formulas == case.get("math", {"server": []})["server"]
    found = [
        kind
        for block in parsed.blocks
        for inline in block.inlines
        for _, _, kind in inline.excluded
    ]
    # A link leaves out two ranges, its opening bracket and all after its text.
    assert found.count("link") // 2 + found.count("image") == case["links"]["server"]


@pytest.mark.parametrize("last", [">", "> ", "\t>", "  >"])
@pytest.mark.parametrize("ends", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_a_text_may_end_in_an_empty_line_of_a_quote(last: str, ends: str) -> None:
    """In a chat message or a comment too, which have no containers but have tables."""
    text = f"> | $a$ |{ends}> | --- |{ends}{last}"
    for documents in (True, False):
        found, ended = (parse(end, documents=documents) for end in (text, text + "\n"))
        # The parse reads the text with its line breaks made line feeds, as the parser
        # package does before it reads anything.
        assert (found.text, found.blocks, found.spans) == (
            text.replace("\r\n", "\n"),
            ended.blocks,
            ended.spans,
        )


@pytest.mark.parametrize("last", [">", "> ", "\t>", "  >"])
def test_a_text_whose_lines_end_in_carriage_returns_alone_parses(last: str) -> None:
    """A comment's body keeps the line ends it was sent, where a document's text has line
    feeds made for it first, and the parser reads a lone carriage return as a line end
    too: a comment ending in an empty line of a quote raised an IndexError."""
    text = f"> | $a$ |\r> | --- |\r{last}"
    for documents in (True, False):
        parsed = parse(text, documents=documents)
        assert [block.kind for block in parsed.blocks] == ["quote", "table"]
        assert [span.tex for span in parsed.spans] == ["a"]


_LINES: Final = (
    "a\r- b",
    "# H\r> q",
    "Note.\r\rMore.",
    "a\r```\rx\r```",
    "a\r| b |\r| - |",
    "> q $x$\r> >",
    "> ::: lemma\r> >",
    "> | $a$ |\r> | --- |\r> >",
    "> | a |\r> | - |\r>",
    "- one\r  - two $y$\r- three",
    "::: lemma\rIn it.\r:::\r\rAfter.",
    "$$\rx = 1\r$$\r\r\\(z\\) too.",
)
"""Texts whose lines end in lone carriage returns, as a comment's body may: each block
after the first began on a line the builder's table of line starts did not hold."""


@pytest.mark.parametrize("text", _LINES, ids=range(len(_LINES)))
@pytest.mark.parametrize("documents", [True, False], ids=["documents", "comments"])
def test_the_three_kinds_of_line_end_are_read_alike(text: str, documents: bool) -> None:
    """A lone carriage return and a carriage return with a line feed are line ends to the
    parser package, which makes them line feeds before it reads anything. So the same text
    in all three has the same blocks, with the same text, and the same formulas: eight of
    these twelve raised an ``IndexError``, which a client is answered as an internal
    error, and the carriage-return-and-line-feed forms cut each block's text one character
    short for every line end before it."""
    feeds = parse(text.replace("\r", "\n"), documents=documents)
    for kind in ("\r", "\r\n"):
        found = parse(text.replace("\r", kind), documents=documents)
        assert [(block.kind, block.text) for block in found.blocks] == [
            (block.kind, block.text) for block in feeds.blocks
        ]
        assert [span.tex for span in found.spans] == [span.tex for span in feeds.spans]


@pytest.mark.parametrize("documents", [True, False], ids=["documents", "comments"])
def test_a_parse_past_its_processor_time_refuses_the_change(
    monkeypatch: pytest.MonkeyPatch, documents: bool
) -> None:
    """On a clock that moves on by a millisecond each time it is read, which the parser
    does before each of its steps: a text whose parse passes the change's processor time
    is refused, and refused as the request's own fault, since a text cannot be parsed in
    part. 1 MiB of `[`, the most a revision holds, took 35.9 s to parse, and 71.6 s saved."""
    reads = itertools.count()
    monkeypatch.setattr(time, "thread_time", lambda: next(reads) / 1000)
    monkeypatch.setattr(blocks, "PARSE_SECONDS", 0.005)
    with pytest.raises(DocumentError, match=r"more than 0\.005 seconds of processor time"):
        parse("# H\n\nA paragraph with $x$ in it, and a [link](a.md).\n", documents=documents)


def test_the_parses_of_one_change_share_its_processor_time() -> None:
    """A change parses the text again after each operation, and normalization parses it
    again to check its conversions, so each parse of a change takes from one budget, as
    the characters they read do."""
    spent = Budget(deadline=time.thread_time() - 1.0)
    with pytest.raises(DocumentError, match="seconds of processor time"):
        parse("A paragraph.\n", budget=spent)
    assert parse("A paragraph.\n", budget=Budget()).blocks[0].text == "A paragraph."


def test_the_shared_cases_cover_the_profile() -> None:
    # LD-F2 lists what the cases must cover; the names say where.
    names = " ".join(case["name"] for case in _cases("documents.fixtures.json"))
    for construct in (
        "not math",
        "escaped dollars",
        "inside a paragraph",
        "never closes",
        "front matter",
        "nested containers",
        "labelled equation",
        "raw HTML",
        "no-break space",
    ):
        assert construct in names


def test_the_line_limit_is_the_browsers() -> None:
    inside = "x\n" * (MAX_BLOCK_LINES - 1)
    assert [token.type for token in _math(tokens(f"$$\n{inside}$$"))] == ["math_block"]
    longer = "x\n" * MAX_BLOCK_LINES
    assert [token.type for token in _math(tokens(f"$$\n{longer}$$"))] == ["math_inline_double"]
    assert [token.type for token in _math(tokens(f"\\[\n{longer}\\]"))] == ["math_inline_double"]


def test_raw_html_is_text() -> None:
    # html is off: no html_block or html_inline token, whatever the text holds.
    found = tokens("<script>alert(1)</script>\n\n<b>bold</b> and <i>$x$</i>\n")
    types = {token.type for token in found} | {
        child.type for token in found for child in token.children or []
    }
    assert not types & {"html_block", "html_inline"}


def test_links_only_to_http_https_and_mailto() -> None:
    # As the browser has it, so that a relative link's text parses alike on both sides.
    parsed = parse("[a](javascript:alert(1)) [b](https://x.org) [c](notes$y$.md)\n")
    assert [span.tex for span in parsed.spans] == ["y"]
    links = [
        child.attrs.get("href")
        for token in tokens("[a](javascript:x) [b](https://x.org) [m](mailto:a@b.c)")
        for child in token.children or []
        if child.type == "link_open"
    ]
    assert links == ["https://x.org", "mailto:a@b.c"]


SOURCES = [
    "Let $p = 17$ and $a \\in \\F_p^\\times$.",
    "- one $a$\n- two\n  > quoted $x^2$\n  > across $y\n  > = 1$ lines\n",
    "> > deep $z$\n> > more\n",
    "| $a$ | b \\| c | $x \\| y$ |\n| - | - | - |\n| 1 | $2$ | $\\alpha$ |\n",
    "# Heading $h$ ##\n\nSetext $s$\n===\n",
    "1. \\(x\\) and \\[y\\]\n2. \\begin{align} a &= b \\end{align}\n",
    "-\tTab $t$\n\n  \tmore $u$\n",
    "::: lemma\n$$\nE = mc^2\n$$ (energy)\n:::\n",
    "> \\[\n> w\n> \\]\n",
    "Emoji 😀 then $\\mathbb{F}_{17}$ and \u00a0 $𝑥$.\n",  # noqa: RUF001 - a math letter
]


def _without_prefixes(
    source: str, block_lines: tuple[int, int], firsts: tuple[int, ...]
) -> set[int]:
    """The offsets of the markers and indentation before a block's own text on its lines."""
    starts = [0, *(index + 1 for index, character in enumerate(source) if character == "\n")]
    hidden: set[int] = set()
    for line, first in zip(range(*block_lines), firsts, strict=True):
        hidden.update(range(starts[line], first))
    return hidden


@pytest.mark.parametrize("source", SOURCES)
def test_each_span_knows_its_place_in_the_text(source: str) -> None:
    """Every formula's TeX, and its delimiters, sit where the span says."""
    parsed = parse(source)
    assert parsed.spans
    for span in parsed.spans:
        assert span.open_start is not None
        assert span.tex_start is not None
        assert span.tex_end is not None
        assert span.close_end is not None
        written = source[span.open_start : span.close_end]
        assert written.startswith(span.open)
        assert written.endswith(span.close)
        block = parsed.blocks[span.block]
        # The TeX in the text holds the markers of the lines it crosses, and a table's
        # escaped pipes; without them it is the span's TeX.
        hidden = _without_prefixes(source, block.lines, block.firsts)
        own = "".join(
            source[offset] for offset in range(span.tex_start, span.tex_end) if offset not in hidden
        )
        if block.kind == "table":
            own = own.replace("\\|", "|")
        assert own == span.tex, (span, source[span.tex_start : span.tex_end])


def test_blocks_know_their_own_text() -> None:
    source = "- item one\n- item two\n  > quoted $x$\n  > more\n\n::: lemma\nBody.\n:::\n"
    parsed = parse(source)
    by_kind = [
        (block.kind, block.prefix, block.continuation, block.text) for block in parsed.blocks
    ]
    assert ("paragraph", "- ", "  ", "item one") in by_kind
    assert ("quote", "  ", "  ", "> quoted $x$\n> more") in by_kind
    assert ("paragraph", "  > ", "  > ", "quoted $x$\nmore") in by_kind
    assert ("container", "", "", "::: lemma\nBody.\n:::") in by_kind
    for block in parsed.blocks:
        hidden = _without_prefixes(source, block.lines, block.firsts)
        own = "".join(
            source[offset] for offset in range(block.start, block.end) if offset not in hidden
        )
        assert own == block.text


def test_front_matter_gives_the_title_and_macros() -> None:
    parsed = parse(
        "---\ntitle: Fermat\nmacros:\n  \\F: \\mathbb{F}\n  Z: \\mathbb{Z}\n---\nText.\n"
    )
    assert parsed.front_matter is not None
    assert parsed.front_matter.title == "Fermat"
    assert parsed.front_matter.macros == {"\\F": "\\mathbb{F}", "\\Z": "\\mathbb{Z}"}
    assert parsed.front_matter.problems == ()


@pytest.mark.parametrize(
    ("yaml", "problem"),
    [
        ("a: &x [1]\nb: *x", "aliases are not allowed"),
        ("- a\n- b", "not a mapping"),
        ("title: [1, 2]", "title is not text"),
        ("macros: [1]", "macros is not a mapping"),
        ("macros:\n  '\\a b': x", "is not a name"),
        ("title: 'open", "not YAML"),
        ('title: !!int ""', "a value cannot be read as int"),
        ("macros:\n  F: !!bool maybe", "a value cannot be read as bool"),
        ("title: !!timestamp soon", "a value cannot be read as timestamp"),
        pytest.param("title: 1" + ":59" * 200 + ".5", "cannot be read as float", id="float"),
        pytest.param("title: 0x" + "f" * 4000, "not YAML", id="hexadecimal"),
        # The scanner raises before any value is made: an OverflowError on Python 3.12.
        pytest.param('title: "\\UFFFFFFFF"', "not YAML", id="escape-past-a-c-int"),
        ("[" * 200 + "]" * 200, ""),
    ],
)
def test_front_matter_that_is_not_a_title_and_macros_is_reported(yaml: str, problem: str) -> None:
    found = read_front_matter(yaml)
    assert found.problems
    assert problem in " ".join(found.problems)
    assert found.macros == {}


@pytest.mark.parametrize("raised", [OverflowError, ValueError, RecursionError])
def test_front_matter_whose_loader_raises_is_reported_on_every_version(
    monkeypatch: pytest.MonkeyPatch, raised: type[BaseException]
) -> None:
    """PyYAML's scanner raises on its own, before any value is made, and what it raises
    depends on the interpreter: for an escape past a C int (``"\\UFFFFFFFF"``) an
    ``OverflowError`` on Python 3.12 and a ``ValueError`` on 3.13 and 3.14. The case above
    therefore guards the ``OverflowError`` on 3.12 alone, which a pull request does not
    run, so this one makes the loader raise each on whatever version runs it. Unreported,
    it is raised out of saving a document, which the workspace answers as an internal
    error."""

    def raising(*_: object, **__: object) -> object:
        raise raised("from the loader")

    monkeypatch.setattr(pyyaml, "load", raising)
    found = read_front_matter("title: T\n")
    assert found.problems == ("the front matter is not YAML: from the loader",)


def test_front_matter_only_at_the_start_of_the_text() -> None:
    # The plugin also took a first list item's line, counting its dashes after the marker.
    for text in ("- 1--2 range $x$\n- next $y$\n---\n", "> ---\n> title: q\n> ---\n"):
        parsed = parse(text)
        assert parsed.front_matter is None
        assert "front_matter" not in [block.kind for block in parsed.blocks]


def test_code_spans_are_markdown_it_15s() -> None:
    def code(text: str) -> list[str]:
        return [
            child.content
            for token in tokens(text)
            for child in token.children or []
            if child.type == "code_inline"
        ]

    # A link label that does not close no longer hides the code span before it.
    assert code("See [the note `$p$` and the `stray tick") == ["$p$"]
    assert code("a `` b ` c `` d and ``` e") == ["b ` c"]
    assert code("[a `b](c` d)") == ["b](c"]
    assert code("`  `") == ["  "]


def test_link_addresses_and_images_are_not_text() -> None:
    text = 'A [link $x$](https://example.org/$a "t $b") and ![i $c$](https://example.org/i.png).'
    parsed = parse(text)
    (inline,) = parsed.blocks[0].inlines
    found = [(inline.content[low:high], kind) for low, high, kind in inline.excluded]
    assert found == [
        ("[", "link"),
        ("$x$", "math_inline"),
        ('](https://example.org/$a "t $b")', "link"),
        ("![i $c$](https://example.org/i.png)", "image"),
    ]
    assert [span.tex for span in parsed.spans] == ["x"]


def test_macros_that_could_expand_without_bound_are_left_out() -> None:
    # KaTeX expands macros as it renders: a few short ones that use one another can expand
    # into a great many characters, and freeze the page.
    yaml = "\n".join(
        [
            "macros:",
            "  \\F: \\mathbb{F}",
            "  \\Fp: \\F_p",
            "  \\abs: \\left|#1\\right|",
            "  \\hash: '##1 #1'",
            "  \\defines: \\def\\x{1}",
            "  \\sq: '#1 \\cdot #1'",
            "  \\link: '\\href{#1}'",
            "  \\loop: \\loop x",
            "  \\ping: \\pong",
            "  \\pong: \\ping",
            "  \\wide: " + "x" * 900,
            "  \\wider: \\wide\\wide\\wide",
        ]
    )
    found = read_front_matter(yaml)
    assert found.macros == {
        "\\F": "\\mathbb{F}",
        "\\Fp": "\\F_p",
        "\\abs": "\\left|#1\\right|",
        "\\hash": "##1 #1",
        "\\wide": "x" * 900,
    }
    assert found.problems == (
        "macro \\defines defines another (\\def): it is left out",
        "macro \\sq uses #1 more than once: it is left out",
        "macro \\link uses \\href, which is off here: it is left out",
        "macro \\loop expands into itself: it is left out",
        "macro \\ping expands into itself: it is left out",
        "macro \\pong expands into itself: it is left out",
        "macro \\wider expands to more than 2000 characters: it is left out",
    )


def test_front_matter_is_limited_in_size() -> None:
    found = read_front_matter("title: " + "x" * MAX_FRONT_MATTER)
    assert found.title is None
    assert "not read" in found.problems[0]


def test_text_over_the_size_limit_is_refused() -> None:
    with pytest.raises(DocumentError, match="bytes"):
        parse("é" * (MAX_TEXT_BYTES // 2 + 1))


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("a\x00b", "NUL"),
        ("a\ud800b", "surrogate"),
        (">" * (MAX_DEPTH + 2) + " deep", "nested"),
        ("".join("  " * depth + "- a\n" for depth in range(MAX_DEPTH)), "nested"),
        ("x\n\n" * (MAX_BLOCKS + 1), "blocks"),
    ],
)
def test_text_the_parser_must_not_take_is_refused(text: str, message: str) -> None:
    with pytest.raises(DocumentError, match=message) as raised:
        parse(text)
    assert raised.value.kind == "invalid_request"


def test_nesting_within_the_limit_parses() -> None:
    parsed = parse(">" * (MAX_DEPTH - 2) + " deep $x$")
    assert max(block.depth for block in parsed.blocks) == MAX_DEPTH - 2
    assert [span.tex for span in parsed.spans] == ["x"]


def test_texts_that_took_long_before_parse_quickly() -> None:
    # Every unclosed $$ used to look to the end of the text; a long list nests deeply.
    import time

    started = time.monotonic()
    parse("$$\n" + "a\n" * 20000)
    parse("$$ x\n" * 5000)
    parse("\\[ x\n" * 5000)
    assert time.monotonic() - started < 10


def test_texts_that_took_long_to_check_and_to_carry_over_are_quick() -> None:
    # Found by review: each took from seconds to minutes.
    import time

    from sandbox_science.orchestrator.documents.checks import warnings
    from sandbox_science.orchestrator.documents.engine import written
    from sandbox_science.orchestrator.documents.identity import Allocator, carry, compare, fresh
    from sandbox_science.orchestrator.documents.normalize import normalize

    started = time.monotonic()
    stray = fresh(parse("`a`$ " * 40000), Allocator(0, 0))
    assert warnings(stray, [0]) == []
    equal = fresh(parse("$x$ " * 15000), Allocator(0, 0))
    again = carry(equal, parse("$y$ " + "$x$ " * 15000), Allocator(1, 15000))
    assert compare(equal, again).spans["m1"] == "kept"
    paragraphs = fresh(parse("Same.\n\n" * 5000), Allocator(0, 0))
    carried = carry(paragraphs, parse("Other.\n\n" + "Same.\n\n" * 5000), Allocator(5000, 0))
    assert carried.block_ids[1:] == paragraphs.block_ids
    long = fresh(parse("ab" * 5000 + "\n"), Allocator(0, 0))
    changed = carry(long, parse("ab" * 2500 + "c" + "ab" * 2500 + "\n"), Allocator(1, 0))
    assert written(long, changed, compare(long, changed)) == 1
    assert normalize(parse("a \\(\\) " * 50000)).text == "a  " * 50000
    assert time.monotonic() - started < 20
