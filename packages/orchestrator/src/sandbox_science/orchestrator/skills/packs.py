# SPDX-License-Identifier: MIT
"""The skills in a pack's files, and the snapshot that keeps them (docs/specs/skills.md,
SK-3, SK-6; docs/SKILLS.md).

A skill is a directory directly under the skills' directory holding a ``SKILL.md`` whose
front matter is read strictly; one that fails is excluded with the reason. A snapshot is
named by a SHA-256 over its files' paths, executable bits and contents' SHA-256.
"""

from __future__ import annotations

import hashlib
import json
import math
import posixpath
import re
import time
import urllib.parse
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final, cast

import yaml
from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.rules_block.html_block import HTML_SEQUENCES, html_block
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token

from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.control.errors import UNAVAILABLE
from sandbox_science.orchestrator.documents.agent_text import (
    CHIPS,
    hidden_characters,
    hidden_count,
    is_hidden,
    newlines,
    visible,
)
from sandbox_science.orchestrator.documents.frontmatter import NoAliases

from .sources import Fetched, PackFile, Skipped

SKILL_FILE: Final = "SKILL.md"
MAX_BODY_BYTES: Final = 64 * 1024
MAX_FRONT_MATTER: Final = 16 * 1024
MAX_DESCRIPTION: Final = 1024
MAX_METADATA_BYTES: Final = 16 * 1024
SKILL_SECONDS: Final = 30.0
"""The processor time a pack's front matter may take to read. That of 4,096 ordinary
skills takes about 1 s, and that of one, 1 KiB made to be slow, a third of it."""
SHORT: Final = 300
"""A skill's short description, derived or the user's, at most."""
TOPIC: Final = 60
"""A topic's name, derived or the user's, at most."""
VARIABLE: Final = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
"""An environment variable a binding names."""
NAME: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
"""A skill's name, and a source's: lowercase letters, digits and inner hyphens."""
_FRONT: Final = re.compile(r"---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)(.*)", re.DOTALL)
_FORMAT: Final = "sandbox-skill-snapshot-1"


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body_sha256: str
    metadata: dict[str, object] = field(default_factory=dict[str, object])


@dataclass(frozen=True)
class Snapshot:
    """A pack's skills and files, as an import keeps them."""

    fetched: Fetched
    skills: tuple[Skill, ...]
    excluded: tuple[Skipped, ...]
    """Skill directories whose ``SKILL.md`` failed, and why."""
    sha256: str


def snapshot(fetched: Fetched) -> Snapshot:
    """A pack's skills, read within ``SKILL_SECONDS``, and its files."""
    limit = time.thread_time() + SKILL_SECONDS
    skills: list[Skill] = []
    excluded: list[Skipped] = []
    for file in fetched.files:
        directory, _, rest = file.path.rpartition("/")
        if rest != SKILL_FILE or "/" in directory:
            continue
        if not directory:
            excluded.append({"path": file.path, "reason": "a skill has a directory of its own"})
            continue
        if time.thread_time() > limit:
            took = f"reading the pack's front matter took over {SKILL_SECONDS:g} s"
            raise ControlError(UNAVAILABLE, took)
        found = read_skill(directory, file.content)
        if isinstance(found, Skill):
            skills.append(found)
        else:
            excluded.append({"path": file.path, "reason": found})
    return Snapshot(fetched, tuple(skills), tuple(excluded), snapshot_sha256(fetched.files))


class _RefusedError(Exception):
    """Why a skill's front matter is refused."""


class _Strict(NoAliases):
    """The safe loader without aliases, refusing merge keys and repeated keys."""

    def construct_mapping(self, node: Any, deep: bool = False) -> Any:
        keys: set[object] = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise _RefusedError("the front matter merges a mapping with <<")
            key: object = cast(Any, self).construct_object(key_node, deep=True)
            if not isinstance(key, str):
                raise _RefusedError("the front matter has a key that is not text")
            if key in keys:
                raise _RefusedError(f"the front matter repeats the key {key[:40]!r}")
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


def read_skill(directory: str, content: bytes) -> Skill | str:
    """The skill in a ``SKILL.md``, or why it is excluded. Text in the front matter
    holding a character a reader may not see is refused; its runs of white space become
    single spaces."""
    try:
        text = content.decode()
    except UnicodeDecodeError:
        return "SKILL.md is not UTF-8"
    found = _FRONT.match(text)
    if found is None:
        return "SKILL.md does not start with front matter between --- lines"
    front, body = found[1], found[2]
    if len(front) > MAX_FRONT_MATTER:
        return "the front matter is longer than 16 KiB"
    if len(body.encode()) > MAX_BODY_BYTES:
        return "the body is longer than 64 KiB"
    try:
        data: object = yaml.load(front, Loader=_Strict)  # noqa: S506 - a safe loader
        if not isinstance(data, dict):
            return "the front matter is not a mapping"
        fields = cast(dict[str, object], _clean(cast(object, data), "the front matter"))
    except _RefusedError as refused:
        return str(refused)
    except (yaml.YAMLError, RecursionError, ValueError, TypeError, OverflowError):
        return "the front matter is not valid YAML without aliases"
    name, description = fields.pop("name", None), fields.pop("description", None)
    if not isinstance(name, str) or not NAME.fullmatch(name):
        return "name is missing, or not lowercase letters, digits and hyphens (at most 64)"
    if name != directory:
        return f"name {name!r} is not its directory's name"
    if not isinstance(description, str) or not description:
        return "description is missing"
    if len(description) > MAX_DESCRIPTION:
        return "description is longer than 1,024 characters"
    if len(json.dumps(fields, allow_nan=False).encode()) > MAX_METADATA_BYTES:
        return "the other front matter fields are longer than 16 KiB"
    digest = hashlib.sha256(body.encode()).hexdigest()
    return Skill(name, description, digest, fields)


def _clean(value: object, where: str) -> object:
    """``value`` as JSON can keep it, its text checked and its white space collapsed."""
    if isinstance(value, str):
        hidden = hidden_characters(value)
        if hidden:
            raise _RefusedError(f"{where} holds {hidden[0][1]}, a character a reader may not see")
        return " ".join(value.split())
    if isinstance(value, float) and not math.isfinite(value):
        raise _RefusedError(f"{where} holds a number that is not finite")
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, list):
        return [_clean(item, where) for item in cast(list[object], value)]
    if isinstance(value, dict):
        cleaned: dict[str, object] = {}
        for key, item in cast(dict[object, object], value).items():
            if not isinstance(key, str):
                raise _RefusedError(f"{where} has a key that is not text")
            cleaned[cast(str, _clean(key, where))] = _clean(item, key[:40])
        return cleaned
    return _clean(str(value), where)


def body(text: str) -> str:
    """A ``SKILL.md``'s body, as its SHA-256 was taken: the text after its front matter."""
    found = _FRONT.match(text)
    return found[2] if found is not None else text


HIDDEN_SECONDS: Final = 2.0
"""The processor time the scan for a pack's hidden characters may take, as the check of
its links has (``LINK_SECONDS``). A pack of 32 MiB, the most one holds, takes about 0.1 s
of ordinary text, and 11 s of variation selectors, whose every place must be read to say
whether it selects an emoji."""


def served(text: str) -> str:
    """Pack text as a run is given it: line ends made line feeds, as kept text's are, then
    each hidden character, and each that can pass for other text, written as its code
    point (``visible``), so that none acts or passes unseen in the model's context."""
    return visible(newlines(text))


def hidden(files: tuple[PackFile, ...]) -> tuple[list[dict[str, Any]], list[str]]:
    """The text files with hidden characters, and how many each has, for the report; then
    the files not scanned, once the scan had taken ``HIDDEN_SECONDS``. A pack of 32 MiB of
    variation selectors, within every other limit, took 11 s of a worker thread."""
    limit = time.thread_time() + HIDDEN_SECONDS
    found: list[dict[str, Any]] = []
    unscanned: list[str] = []
    for file in files:
        try:
            text = file.content.decode()
        except UnicodeDecodeError:
            continue  # binary: read as such, never shown as text
        if time.thread_time() > limit:
            unscanned.append(file.path)
            continue
        if count := hidden_count(newlines(text)):  # a CR line end is no secret
            found.append({"path": file.path, "characters": count})
    return found, unscanned


_SCHEME: Final = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
"""A URI's scheme, as ``https:``, ``mailto:``, ``data:`` or ``tel:`` start one."""
_LINKED: Final = (".md", ".markdown", ".txt")
"""The files whose relative links the report checks: the Markdown a skill links from."""
LINK_SECONDS: Final = 2.0
"""The processor time the check of a pack's links may take. Markdown as people write it
takes about 0.2 s a MiB, and text made to be slow a hundred times that."""
_TAG: Final = r"</?[A-Za-z][A-Za-z0-9-]*(?:[\s/](?:\"[^\"]*\"|'[^']*'|[^<>\"'])*)?>"
"""One HTML tag, open or closing, read in one pass: each alternative of what follows the
name begins with a character of its own (a quote or neither quote), so the expression
never reads a character twice, where the package's own takes twice as long for each
attribute more. A quoted value may hold ``<`` and ``>``, as in ``<a title="a > b">``."""
_TAG_AT: Final = re.compile(_TAG)
_LETTER: Final = re.compile(r"[A-Za-z]")
_TAG_ALONE: Final = re.compile(_TAG + r"\s*")
"""A line that holds one tag alone, which opens a block of HTML up to the next empty line
and ends no paragraph (CommonMark's seventh kind, as in ``<example>``)."""


class _LateError(Exception):
    """The check of a pack's links has taken its time."""


def broken_links(files: tuple[PackFile, ...]) -> tuple[list[dict[str, Any]], list[str]]:
    """Each relative link or image in the pack's Markdown that names no file of the
    snapshot (SK-32), as written, with the file that has it; and the file the link would
    find if case did not count, since a loader that matches case finds no other. Then the
    files whose links were not checked, once the check had taken ``LINK_SECONDS``."""
    limit = time.thread_time() + LINK_SECONDS

    def late(*_: object) -> bool:
        if time.thread_time() > limit:
            raise _LateError
        return False

    paths = {file.path for file in files}
    ordered = sorted(paths)
    folded: dict[str, str] = {path.casefold(): path for path in ordered}
    found: list[dict[str, Any]] = []
    unchecked: list[str] = []
    parser = _link_parser(late)
    for file in files:
        if not file.path.lower().endswith(_LINKED):
            continue
        try:
            late()
            links = _targets(parser.parse(newlines(file.content.decode())))
        except UnicodeDecodeError:
            continue
        except _LateError:
            unchecked.append(file.path)
            continue
        for href in dict.fromkeys(links):
            target = urllib.parse.unquote(href.partition("#")[0].partition("?")[0])
            if not target or _SCHEME.match(href) or href.startswith(("#", "/")):
                continue  # a URI of any scheme names no file of the pack
            where = posixpath.normpath(posixpath.join(posixpath.dirname(file.path), target))
            at = bisect_left(ordered, f"{where}/")  # the folder's first file, if it is one
            if where in paths or (at < len(ordered) and ordered[at].startswith(f"{where}/")):
                continue
            item = {"path": file.path, "link": href[:200]}
            if (near := folded.get(where.casefold())) is not None:
                item["differs_by_case_from"] = near
            found.append(item)
    return found, unchecked


def _link_parser(late: Callable[..., bool]) -> MarkdownIt:
    """A CommonMark parser that asks ``late`` before each step. It reads HTML with
    expressions and searches that read the text once: the package's own expression for a
    tag can take twice as long for each attribute more, and nothing stops it. A comment,
    CDATA, a processing instruction, a declaration, a tag and a block of HTML hold no
    link, as in CommonMark."""
    parser = MarkdownIt("commonmark")
    alt = ["paragraph", "reference", "blockquote"]
    parser.block.ruler.at("html_block", _html_block, {"alt": alt})
    parser.block.ruler.before("code", "late", late, {"alt": [*alt, "list"]})
    parser.inline.ruler.at("html_inline", _Skipped().rule)
    parser.inline.ruler.before("text", "late", late)
    return parser


def _html_block(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """The package's rule, with ``_TAG_ALONE`` in place of the package's expression for a
    line that holds one tag alone, the one kind that cannot end a paragraph. A line the
    expression does not take, which the package's own would, is read as Markdown."""
    options = cast(dict[str, object], state.md.options)
    if state.is_code_block(start) or not options.get("html"):
        return False  # the package's own guards, which its rule applies after ours
    line = state.src[state.bMarks[start] + state.tShift[start] : state.eMarks[start]]
    if not line.startswith("<"):
        return False
    if any(ends and opening.search(line) for opening, _, ends in HTML_SEQUENCES):
        return html_block(state, start, end, silent)
    if silent or not _TAG_ALONE.fullmatch(line):
        return False  # asked whether it ends a paragraph, this kind of block does not
    at = start + 1
    while at < end and state.sCount[at] >= state.blkIndent:
        if not state.src[state.bMarks[at] + state.tShift[at] : state.eMarks[at]]:
            break  # the block ends before the empty line, as the package's rule ends it
        at += 1
    state.line = at
    token = state.push("html_block", "", 0)
    token.map = [start, at]
    token.content = state.getLines(start, at, state.blkIndent, True)
    return True


class _Skipped:
    """The HTML in a paragraph that the package's own rule leaves aside, skipped: a
    comment, CDATA, a processing instruction, a declaration and a tag, all of which hold
    no link, as in CommonMark.

    The package finds each with one expression whose tag alternative can take twice as
    long for each attribute more. These read a tag with ``_TAG_AT`` and find the others'
    ends with ``str.find``, which reads each character once. A text whose openings never
    end costs one pass over it for each kind, however many it holds: where a search finds
    no end there is none later either, so the next search stops where that one began.

    It leaves aside a little more than the package: a comment holding ``--``, which the
    package's expression refuses, ends at the first ``-->`` here, and a tag such as
    ``<a "x">`` is taken as one. Leaving more aside reports fewer links, never more.
    """

    _ENDS: Final = (("<!--", "-->"), ("<![CDATA[", "]]>"), ("<?", "?>"))

    def __init__(self) -> None:
        self._src = ""
        self._none: dict[str, int] = {}

    def rule(self, state: StateInline, silent: bool) -> bool:
        """Skip what starts at ``state.pos``, as the package's rule does, pushing no token
        of it: nothing a token of HTML holds is a link of the pack."""
        src, pos = state.src, state.pos
        options = cast(dict[str, object], state.md.options)
        if not src.startswith("<", pos) or not options.get("html"):
            return False  # the package's own guard, which its rule applies first too
        for opening, closing in self._ENDS:
            if src.startswith(opening, pos):
                return self._skip(state, len(opening), closing)
        if src.startswith("<!", pos) and _LETTER.match(src, pos + 2) is not None:
            return self._skip(state, 2, ">")  # a declaration, as ``<!DOCTYPE html>``
        if (found := _TAG_AT.match(src, pos)) is None:
            return False
        state.pos = found.end()
        return True

    def _skip(self, state: StateInline, after: int, closing: str) -> bool:
        """Skip from ``state.pos``, whose opening is ``after`` characters long, past the
        next ``closing``; nothing when the text holds none."""
        src, pos = state.src, state.pos
        if src is not self._src:
            self._src, self._none = src, {}
        none_from = self._none.get(closing)
        if none_from is not None and pos >= none_from:
            return False
        # Where the last search found no end, this one stops: only the text between them
        # can hold one, so the searches of a text together read it once. The stop keeps
        # the characters an end could straddle, and a failure records the lowest position
        # asked for. Neither can tell from this caller, which asks in order and only where
        # an opening begins; they are the bounds for one that does not.
        stop = None if none_from is None else none_from + len(closing) - 1
        end = src.find(closing, pos + after, stop)
        if end < 0:
            self._none[closing] = pos if none_from is None else min(none_from, pos)
            return False
        state.pos = end + len(closing)
        return True


def _targets(tokens: list[Token]) -> list[str]:
    """The link and image targets of parsed Markdown, outside code."""
    found: list[str] = []
    for token in tokens:
        for child in token.children or ():
            if child.type == "link_open" and isinstance(href := child.attrs.get("href"), str):
                found.append(href)
            elif child.type == "image" and isinstance(src := child.attrs.get("src"), str):
                found.append(src)
    return found


def plain_text(value: object) -> str:
    """Text the pass derives or the user sets, without control, hidden or look-alike
    characters, on one line."""
    if not isinstance(value, str):
        return ""
    kept = "".join(
        char
        for char in value
        if not is_hidden(char)
        and ord(char) not in CHIPS[2]
        and (char.isprintable() or char.isspace())
    )
    return " ".join(kept.split())


def topic_name(value: object) -> str:
    """A topic's name, without what could pass for the index's own notation: brackets,
    slashes, colons and a leading list mark."""
    text = re.sub(r"[\[\]()/:·]", " ", plain_text(value))
    return " ".join(text.split()).lstrip("-\u2013\u2014*\u2022 ").strip()


def snapshot_sha256(files: tuple[PackFile, ...]) -> str:
    listing = [_FORMAT]
    for file in sorted(files, key=lambda f: f.path):
        mode = "x" if file.executable else "-"
        listing.append(f"{file.path}\0{mode}\0{hashlib.sha256(file.content).hexdigest()}")
    return hashlib.sha256("\n".join(listing).encode()).hexdigest()
