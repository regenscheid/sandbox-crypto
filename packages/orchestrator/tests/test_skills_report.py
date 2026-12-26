# SPDX-License-Identifier: MIT
"""What an import's report says of a pack's text (docs/specs/skills.md, SK-32): the links
that name no file, those in comments and blocks of HTML left aside, and the files left
unchecked. And what a pack made to be slow costs: time in proportion to its text, within
the checks' limits, and none of it in the store's write.

The packs are written here, under the MIT License.
"""

from __future__ import annotations

import itertools
import math
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

import pytest
from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline

from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.documents import USER
from sandbox_science.orchestrator.documents.agent_text import hidden_characters
from sandbox_science.orchestrator.skills import (
    Fetched,
    PackFile,
    SkillStore,
    Snapshot,
    packs,
    snapshot,
    store,
)
from sandbox_science.orchestrator.skills.packs import _Skipped, broken_links, hidden
from sandbox_science.testing import assert_linear

SKILL = "---\nname: alpha\ndescription: Says the marker.\n---\n"
ATTRIBUTE = " a=b\u00a0c"
"""One the parser package's expression for a tag reads in two ways."""
QUOTED = " a=\"b>c\" d='e<f'"
"""Attributes whose quoted values hold the characters that end a tag."""


def _files(files: dict[str, str]) -> tuple[PackFile, ...]:
    return tuple(PackFile(path, text.encode()) for path, text in files.items())


def _snapshot(files: dict[str, str], warnings: tuple[str, ...] = ()) -> Snapshot:
    fetched = Fetched("git", "/pack", "", _files(files), (), None, "a" * 40, warnings=warnings)
    return snapshot(fetched)


def _report(state: Path, files: dict[str, str], warnings: tuple[str, ...] = ()) -> dict[str, Any]:
    """The report of an import of ``files``; ``warnings``, the fetch's own."""
    control = ControlStore(store_path(state))
    try:
        made, _ = SkillStore(control).add("ss", _snapshot(files, warnings), USER)
        return made.report
    finally:
        control.close()


@pytest.mark.parametrize(
    ("opening", "unit", "closing", "size"),
    [
        pytest.param("x <a", ATTRIBUTE, ")", 65_536, id="tag"),
        pytest.param("<a", ATTRIBUTE, ")", 65_536, id="tag-alone-unclosed"),
        pytest.param("<a", ATTRIBUTE, ">", 65_536, id="tag-alone"),
        pytest.param("x <a", QUOTED, ")", 65_536, id="quoted-attributes"),
        pytest.param("<a", QUOTED, ">", 65_536, id="quoted-attributes-alone"),
        pytest.param("x ", "<!--", ")", 262_144, id="open-comments"),
        pytest.param("x ", "<![CDATA[", ")", 262_144, id="open-cdata"),
        pytest.param("x ", "<?", ")", 262_144, id="open-processing"),
        pytest.param("x ", "<!A", ")", 262_144, id="open-declarations"),
        pytest.param("x <!-- ", "a ", " -->", 262_144, id="one-long-comment"),
        pytest.param("", "<!-- x\n\n", ")", 65_536, id="open-blocks"),
        pytest.param("", "[", ")", 65_536, id="brackets"),
        pytest.param("[a](", "../", ")", 65_536, id="long-target"),
    ],
)
def test_the_links_are_read_in_time_linear_in_the_text(
    monkeypatch: pytest.MonkeyPatch, opening: str, unit: str, closing: str, size: int
) -> None:
    """A tag of 24 such attributes, 148 characters, took 3.5 s, and each one more twice
    that; the check's time limit cannot stop an expression. A tag is read by an expression
    of this file's own, which reads it once, and a comment, CDATA, a processing
    instruction and a declaration by searches that read the text once in all, however
    many of them never end."""
    monkeypatch.setattr(packs, "LINK_SECONDS", math.inf)

    def check(text: str) -> object:
        return broken_links(_files({"a/SKILL.md": text}))

    assert_linear(check, unit, opening, closing, size=size)


def test_a_deep_path_costs_no_more_than_its_length() -> None:
    """The names of all the folders above each file took a gigabyte for the deepest pack."""
    assert_linear(lambda path: broken_links(_files({path: "[x](y.md)"})), "a/", "", "x.md")


@pytest.mark.parametrize("char", ["\0", "\ufe0f"])
def test_hidden_characters_are_counted_in_time_linear_in_the_text(
    monkeypatch: pytest.MonkeyPatch, char: str
) -> None:
    monkeypatch.setattr(packs, "HIDDEN_SECONDS", math.inf)
    assert_linear(lambda text: hidden(_files({"a/SKILL.md": text})), char)


def test_a_scan_for_hidden_characters_past_its_time_says_which_files_it_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pack of 32 MiB of variation selectors, within every other limit, took 11 s of a
    worker thread: every one of them must be read to say whether it selects an emoji. On a
    clock that moves on by a second each time it is read: what was scanned before the
    limit is reported, and the warning names the next file and counts the rest."""
    files = {"alpha/SKILL.md": SKILL + "\u200b"}
    files |= {f"alpha/{name}.md": "\u200b" for name in ("a", "b", "c")}
    reads = itertools.count()
    monkeypatch.setattr(packs, "LINK_SECONDS", math.inf)  # the links are checked throughout
    monkeypatch.setattr(time, "thread_time", lambda: next(reads))
    report = _report(tmp_path / "state", files)
    assert [item["path"] for item in report["hidden_characters"]] == [
        "alpha/SKILL.md",
        "alpha/a.md",
    ]
    assert report["warnings"] == [
        "looking for hidden characters stopped after 2 s: those of alpha/b.md and 1 more "
        "are not scanned"
    ]


@pytest.mark.parametrize(
    ("text", "characters"),
    [
        ("See ⚠️ the note.\n", 0),
        ("Step 1️⃣ first.\n", 0),
        ("Done \U0001f600️.\n", 0),
        ("Warned ⚠️️ twice.\n", 1),
        ("Keyed 1️ first.\n", 1),
        ("run​it\n", 1),
        ("a‮b‏c\n", 2),
    ],
)
def test_the_hidden_characters_of_a_pack_are_counted_as_they_are_marked(
    text: str, characters: int
) -> None:
    """The report counts a file's hidden characters without their positions, which the
    32 MiB a pack may hold would build one tuple each for; the count must still be the
    characters ``hidden_characters`` marks, whose cases the browser shares
    (``hidden.fixtures.json``). The variation selector is the one character whose place
    decides: after an emoji, or in a keycap, it asks for the colour form and is text a
    pack may hold, so counting it would report an ordinary pack for a warning sign."""
    found, unscanned = hidden(_files({"alpha/SKILL.md": SKILL + text}))
    assert not unscanned
    assert len(hidden_characters(SKILL + text)) == characters
    assert found == ([{"path": "alpha/SKILL.md", "characters": characters}] if characters else [])


@pytest.mark.parametrize(
    ("text", "links"),
    [
        ("<!-- [x](gone.md) -->\n", []),
        ("<!--\n[x](gone.md)\n\n[y](gone.md)\n-->\n[z](z.md)\n", ["z.md"]),
        ("One <!-- [x](gone.md) --> two <!-- [y](gone.md)\nand more --> [z](z.md)\n", ["z.md"]),
        ("One <!-- [x](x.md), which nothing ends\n", ["x.md"]),
        ("<details>\n<summary>S</summary>\n[x](gone.md)\n</details>\n", []),
        ("<details>\n\n[x](x.md)\n\n</details>\n", ["x.md"]),
        ('<a href="gone.md">[x](x.md)</a>\n', ["x.md"]),
        ("`<!--` [x](x.md) `-->`\n", ["x.md"]),
        # A quoted attribute value may hold the characters that end a tag, and a comment
        # in a paragraph may be of any length (both were reported as broken links).
        ('<example note="a > b">\n[x](gone.md)\n</example>\n', []),
        ('<a title="a<b">\n[x](gone.md)\n</a>\n', []),
        ("<a href='x>y'>\n[x](gone.md)\n</a>\n", []),
        ('<img src="a" alt="b>c">\n[x](gone.md)\n', []),
        ('Text <a title="[y](gone.md)">w</a> and [z](z.md)\n', ["z.md"]),
        ("Note <!-- " + "." * 5000 + " [x](gone.md) --> and [z](z.md)\n", ["z.md"]),
        # CDATA, a processing instruction and a declaration hold no link either.
        ("Note <![CDATA[ [x](gone.md) ]]> and [z](z.md)\n", ["z.md"]),
        ("Note <? [x](gone.md) ?> and [z](z.md)\n", ["z.md"]),
        ("Note <!A [x](gone.md) > and [z](z.md)\n", ["z.md"]),
        ("Note <![CDATA[ [x](x.md), which nothing ends\n", ["x.md"]),
        ("Note <? [x](x.md), which nothing ends\n", ["x.md"]),
        ("Note <!A [x](x.md), which nothing ends\n", ["x.md"]),
        # A tag alone on its line opens a block of its own, which ends at an empty line.
        ("<example>\n[x](gone.md)\n</example>\n", []),
        ("<picture>\n[x](gone.md)\n</picture>\n", []),
        ("<b>\n[x](gone.md)\n</b>\n", []),
        ("<example data-k='v'>\n[x](gone.md)\n</example>\n", []),
        ("<example>\n[x](gone.md)\n\n[y](y.md)\n", ["y.md"]),
        ("<not a tag>\n[x](x.md)\n", []),  # a tag named not, with two attributes
        ("Text\n<example>\n[x](x.md)\n", ["x.md"]),  # it ends no paragraph
        ("<9bad>\n[x](x.md)\n", ["x.md"]),  # a tag's name starts with a letter
        ("<a=b>\n[x](x.md)\n", ["x.md"]),  # white space comes before an attribute
        ("<example> and more\n[x](x.md)\n", ["x.md"]),
        ("    <example>\n    [x](x.md)\n", []),  # an indented code block holds no link
        # The self-closing spelling of a tag alone on its line opens that block too, and
        # `<example/>` is what a pack writes over its example links. A `/` may follow the
        # name at once, where the package's own expression ends the tag; inline, such a
        # tag is skipped with what it holds, so the link beneath it is still reported.
        ("<example/>\n[x](gone.md)\n", []),
        ("<example/>\n[x](gone.md)\n</example>\n", []),
        ("<br/>\n[x](gone.md)\n", []),
        ("<picture/>\n[x](gone.md)\n\n[y](y.md)\n", ["y.md"]),
        ("Text one<br/>\n[x](x.md)\n", ["x.md"]),
        ('Text <a/ title="[y](gone.md)">w</a> and [z](z.md)\n', ["z.md"]),
    ],
)
def test_links_in_comments_and_blocks_of_html_are_not_reported(text: str, links: list[str]) -> None:
    """As CommonMark reads them, a block that a tag alone on its line opens among them
    (docs/SKILLS.md, docs/specs/skills.md, SK-32)."""
    found, unchecked = broken_links(_files({"alpha/SKILL.md": SKILL + text}))
    assert ([item["link"] for item in found], unchecked) == (links, [])


@pytest.mark.parametrize(
    ("source", "first", "second", "skipped_to"),
    [
        # Where a search for an end fails, the next one stops: the end an earlier opening
        # finds may still reach the position that found none, including the end that
        # overlaps the one character the failing search began after.
        ("<!--  --> <!--", 10, 0, 9),
        ("<!--x--><!--", 8, 0, 8),
        ("<!A><!B", 4, 0, 4),
        ("<![CDATA[x]]><![CDATA[", 13, 0, 13),
        ("<?x?><?", 5, 0, 5),
    ],
)
def test_an_opening_with_no_end_does_not_hide_an_earlier_ones(
    source: str, first: int, second: int, skipped_to: int
) -> None:
    """``_Skipped`` remembers where a search found no end so that the searches of one text
    read it once in all, however many openings never end. The memo must answer for a
    position before that one from the text, not from the memo: markdown-it's inline pass
    reads a source forwards, but ``parse_link_label`` looks ahead and positions do come
    back down, and a later markdown-it that reused one source across inline tokens would
    make this ordering ordinary. Driven here in that order, since no text makes the
    parser take it."""
    skipped = _Skipped()
    state = StateInline(source, MarkdownIt("commonmark"), {}, [])
    state.pos = first
    assert not skipped.rule(state, False)  # nothing ends this one: the memo records it
    assert state.pos == first
    state.pos = second
    assert skipped.rule(state, False), "the earlier opening's end is past the memo"
    assert state.pos == skipped_to
    state.pos = first  # and the memo still holds for the position that recorded it
    assert not skipped.rule(state, False)


@pytest.mark.parametrize("source", ["<!-->", "<!--->", "<?>", "<![CDATA[]>"])
def test_an_opening_is_never_its_own_end(source: str) -> None:
    """The search for an end begins after the opening, so a text whose only closing lies
    inside it has none: `<!-->` is a comment that nothing ends, and the rule skips
    nothing, leaving the text to be read as Markdown, as the package's rule leaves it."""
    skipped = _Skipped()
    state = StateInline(source, MarkdownIt("commonmark"), {}, [])
    assert not skipped.rule(state, False)
    assert state.pos == 0


_HTML: Final = (
    "",
    "Text here.",
    "[x](gone.md)",
    "![i](img.png)",
    "<example>",
    "</example>",
    '<example note="a > b">',
    "<a href='x>y'>",
    '<img src="a" alt="b>c">',
    "<9bad>",
    "<b>",
    "Note <!-- a comment --> more",
    "Note <!-- " + "." * 2000 + " [x](gone.md) -->",
    "Note <!-- never ends",
    "Note <![CDATA[ [x](gone.md) ]]>",
    "Note <? [x](gone.md) ?>",
    "Note <!A [x](gone.md) >",
    'Text <span title="a>b">[x](gone.md)</span>',
    'Text <a title="[y](gone.md)">w</a>',
    "<!--",
    "-->",
    "    <example>",
    "`<!--` [x](x.md) `-->`",
    "<details>",
    "</details>",
    # A tag whose quoted value never closes, which these rules read to the next quote of
    # the text and the package does not read as a tag at all: the one shape that leaves a
    # target aside, which both pages name, and which no line above holds.
    '<a ">',
    "<a 'x>",
)
"""Lines of HTML and links, combined into the texts of the differential check below."""


def _package_links(text: str) -> list[str]:
    """The relative link and image targets the parser package's own CommonMark parser
    finds, in order, each once: what the report would hold were nothing left aside."""
    found: list[str] = []
    for token in MarkdownIt("commonmark").parse(text):
        for child in token.children or ():
            target = child.attrs.get("href" if child.type == "link_open" else "src")
            if child.type in ("link_open", "image") and isinstance(target, str):
                found.append(target)
    return list(dict.fromkeys(found))


def test_the_import_reports_no_link_the_parser_package_leaves_aside() -> None:
    """The import reads HTML with rules of its own, so that no expression of the package's
    can take twice as long for each attribute more. They must leave more aside than the
    package, never less: a link reported where the package finds none is a broken link
    reported of a pack that has none (docs/SKILLS.md, docs/specs/skills.md, SK-32).

    What they leave aside and the package does not is one shape, the tag whose quoted
    value never closes, which these rules read to the next quote of the text: the two
    lines of ``_HTML`` that hold one are the only ones under which a target is left aside,
    which is asserted here rather than counted, since the count is of this alphabet alone.
    Of the 19,683 texts of three such lines, 19 left a target aside when this was written.
    """
    reported: dict[str, tuple[list[str], list[str]]] = {}
    for combination in itertools.product(_HTML, repeat=3):
        text = "\n".join(combination) + "\n"
        # No file of the pack but SKILL.md, so every relative link found is reported.
        found, unchecked = broken_links(_files({"alpha/SKILL.md": SKILL + text}))
        assert not unchecked
        links = [item["link"] for item in found]
        if (package := _package_links(SKILL + text)) != links:
            reported[text] = (package, links)
    extra = {text: both for text, both in reported.items() if set(both[1]) - set(both[0])}
    assert not extra, f"{len(extra)} texts hold a link the package leaves aside, as {extra}"
    open_quote = ('<a ">', "<a 'x>")
    elsewhere = {
        text: both
        for text, both in reported.items()
        if not any(line in open_quote for line in text.split("\n"))
    }
    assert not elsewhere, f"{len(elsewhere)} texts leave a target aside without one, as {elsewhere}"


def test_a_link_to_a_folder_of_the_pack_is_not_broken() -> None:
    links = ["../alpha", "ref", "ref/deep/", "ref/de", "re", "ref/deep/n.md/x", "..", "ref-b"]
    text = " ".join(f"[x]({link})" for link in links)
    files = {"alpha/SKILL.md": text, "alpha/ref/deep/n.md": "", "alpha/ref-b.md": ""}
    found, _ = broken_links(_files(files))
    assert [item["link"] for item in found] == ["ref/de", "re", "ref/deep/n.md/x", "..", "ref-b"]


@pytest.mark.parametrize(
    "slow",
    [
        pytest.param("a *b* " * 1000, id="inline-text"),
        pytest.param("---\n" * 3000, id="blocks"),
        pytest.param('[a]: /x "' + "t\n" * 3000 + '"\n', id="a-references-title"),
    ],
    # Each kind of text reaches the limit by a different step of the parser, so that the
    # move to markdown-it-py 4.4.0 cannot quietly leave one of them unchecked: blocks with
    # no inline text need the check between blocks, and a reference's title needs the
    # check in the rules that may end a paragraph, a reference and a quote.
)
def test_a_check_of_links_past_its_time_says_which_files_it_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slow: str
) -> None:
    """On a clock that moves on by a millisecond each time it is read, which the parser
    does before each of its steps: what was checked before the slow file is reported, and
    the warning names that file and counts the rest, beside the import's own warnings."""
    files = {"alpha/SKILL.md": SKILL + "[x](gone.md)\n", "alpha/slow.md": slow}
    files |= {"alpha/z.md": "[y](gone.md)\n", "alpha/z.py": "pass\n"}
    reads = itertools.count()
    monkeypatch.setattr(time, "thread_time", lambda: next(reads) / 1000)
    report = _report(tmp_path / "state", files, warnings=("alpha/A.md differs only by case",))
    assert report["broken_links"] == [{"path": "alpha/SKILL.md", "link": "gone.md"}]
    assert report["warnings"] == [
        "checking links stopped after 2 s: those of alpha/slow.md and 1 more are not checked",
        "alpha/A.md differs only by case",
    ]


def test_an_ordinary_packs_links_are_all_checked(tmp_path: Path) -> None:
    files = {f"alpha/{i:03d}.md": "[x](000.md) and words. " * 100 for i in range(200)}
    report = _report(tmp_path / "state", {"alpha/SKILL.md": SKILL, **files})
    assert not {"broken_links", "warnings"} & report.keys()


@pytest.mark.parametrize("name", ["broken_links", "hidden"])
def test_a_packs_text_is_read_before_the_import_takes_the_stores_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Every other use of the store waits for a write to end, control's event loop too:
    another process's write goes through while the text is read."""
    path = store_path(tmp_path / "state")
    ControlStore(path).close()
    other = ControlStore(path, timeout=0)
    check: Callable[[tuple[PackFile, ...]], Any] = getattr(packs, name)

    def reading(files: tuple[PackFile, ...]) -> Any:
        with other.write():  # refused at once, were the import's write open
            return check(files)

    monkeypatch.setattr(store, name, reading)
    try:
        report = _report(tmp_path / "state", {"alpha/SKILL.md": SKILL + "[x](gone.md)\u200b\n"})
    finally:
        other.close()
    assert (len(report["broken_links"]), len(report["hidden_characters"])) == (1, 1)


def test_an_import_that_adds_nothing_does_not_read_the_packs_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`managed fetch` of a revision imported before, which `up` asks for at every poll of
    every configured pack, says `"unchanged": true` and keeps nothing: reading the pack
    again would spend the link budget on a report that is thrown away."""
    control = ControlStore(store_path(tmp_path / "state"))
    try:
        skills = SkillStore(control)
        made = _snapshot({"alpha/SKILL.md": SKILL + "[x](gone.md)​\n"})
        first, unchanged = skills.add("ss", made, USER)
        assert not unchanged
        assert (len(first.report["broken_links"]), len(first.report["hidden_characters"])) == (1, 1)
        for name in ("broken_links", "hidden"):
            monkeypatch.setattr(store, name, _refuse(name))
        again, unchanged = skills.add("ss", made, USER)
        assert (again.import_id, unchanged) == (first.import_id, True)
    finally:
        control.close()


def _refuse(name: str) -> Callable[[tuple[PackFile, ...]], Any]:
    def refusing(files: tuple[PackFile, ...]) -> Any:
        raise AssertionError(f"{name} read the pack's text again")

    return refusing


def test_an_import_kept_after_another_writers_reads_the_packs_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The latest import is read before the write, so another writer can make one between
    the two: the import is then kept after all, and its report must still say what the
    pack's text holds. Here the other import is made while the latest is being read."""
    control = ControlStore(store_path(tmp_path / "state"))
    try:
        skills = SkillStore(control)
        made = _snapshot({"alpha/SKILL.md": SKILL + "[x](gone.md)​\n"})
        first, _ = skills.add("ss", made, USER)
        other = _snapshot({"alpha/SKILL.md": SKILL, "alpha/b.md": "other\n"})
        real = store._same
        calls = itertools.count()

        def racing(latest: Any, snapshot: Snapshot) -> bool:
            if next(calls):
                return bool(real(latest, snapshot))
            # The first ask is the one before the write, which decides whether to read the
            # pack: another writer's import lands between it and the write.
            SkillStore(control).add("ss", other, USER)
            return True

        monkeypatch.setattr(store, "_same", racing)
        again, unchanged = skills.add("ss", made, USER)
    finally:
        control.close()
    assert not unchanged
    assert again.import_id > first.import_id
    assert (len(again.report["broken_links"]), len(again.report["hidden_characters"])) == (1, 1)


def test_a_pack_whose_front_matter_takes_too_long_to_read_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(packs, "SKILL_SECONDS", -1.0)
    with pytest.raises(ControlError, match="front matter took over"):
        _snapshot({"alpha/SKILL.md": SKILL})
