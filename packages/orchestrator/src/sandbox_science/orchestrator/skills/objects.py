# SPDX-License-Identifier: MIT
"""A fetch sandbox's result, checked against the commit it names before anything of it
is kept (docs/specs/managed-connectors-and-skills.md, MC-36, MC-37).

The fetch sandbox runs git against a server, so what it answers is untrusted. Its result
is one header line of JSON (the result's ``version``, the repository's object ``format``,
``sha1`` or ``sha256``, the ``commit`` the ref resolved to, the repository's
``default_branch`` when no ref was asked, and an annotated ``tag`` object's ID when the
ref named one), then objects as ``git cat-file --batch`` writes them: ``<id> <type>
<size>``, a line feed, the content and a line feed. Each object's ID is computed here
from its type and content, never taken on the sandbox's word, and each must chain to the
commit: the commit's tree, the trees under it and the blobs they name. An object that
does not chain, or that is not what its ID says, refuses the whole result. A blob a tree
names that the result leaves out is a file over 1 MiB, left out as an import from git
leaves one the server filtered; a tree it leaves out under the pack's directory refuses
the result. The pack is then chosen and checked as ``from_git`` chooses it, and git is
never run here on a fetched object.

The ref is resolved on the sandbox's word: a branch or a tag could name another commit
than the server's, and the import records which commit it was. A full commit hash given
as the ref is checked. A SHA-1 repository's objects are checked with plain SHA-1, without
the collision detection git's own SHA-1 has, so they rely on second preimages being out
of reach.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable
from typing import Annotated, Final, Literal, Protocol

from pydantic import StringConstraints, ValidationError

from sandbox_science.contracts.model import Contract
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.control.errors import INVALID_REQUEST

from .sources import (
    MAX_FILE_BYTES,
    MAX_FILES,
    Fetched,
    PackFile,
    TreeEntry,
    license_line,
    select,
    shown_origin,
)

_log = logging.getLogger(__name__)
MAX_RESULT: Final = 48 * 1024 * 1024
"""A fetch's result, at most, as the runtime manager reads it from the sandbox."""
MAX_OBJECTS: Final = 4 * MAX_FILES + 2
WITHHELD: Final = "left out by the fetch: over 1 MiB, or withheld by its sandbox"
"""Why a file the commit's tree names is not in the pack when its blob is not sent."""
_MODE_BYTES: Final = 7
"""A tree entry's mode, at most: git writes six octal digits, ``40000`` five."""
_OCTAL: Final = re.compile(rb"[0-7]{1,7}")
_NAME_BYTES: Final = 255
_PATH_CHARS: Final = 16 * 1024 * 1024
"""Characters of the paths a walk builds, at most: 4,096 files' paths of 1,024 bytes each,
four times over, and far beyond any pack's."""
MAX_DEPTH: Final = 64
"""Folders deep a pack's tree may be: deeper ones refuse the result."""
_HEADER_BYTES: Final = 4096
_TYPES: Final = frozenset({b"commit", b"tree", b"blob", b"tag"})


class _Digest(Protocol):
    def hexdigest(self) -> str: ...


_HASHES: Final[dict[str, tuple[Callable[[bytes], _Digest], int]]] = {
    "sha1": (hashlib.sha1, 20),
    "sha256": (hashlib.sha256, 32),
}
_FULL: Final = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}", re.IGNORECASE)
"""A full commit hash, as git reads one in either case."""
Hex = Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]


class _Header(Contract):
    version: Literal[1]
    format: Literal["sha1", "sha256"]
    commit: Hex
    default_branch: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._/-]{1,200}$")] | None
    tag: Hex | None = None


def verified(
    result: bytes, *, origin: str, ref: str | None, root: str | None
) -> tuple[Fetched, tuple[str, ...]]:
    """The pack in a fetch sandbox's ``result``, once every object chains to its commit,
    and the objects that carry a signature (``commit``, ``tag``), which are recorded and
    never required. Raises ControlError (``invalid_request``) for a result that does not
    check, naming why and nothing of its content; any other failure in reading it is
    such a refusal too, never an error of control's."""
    try:
        return _verified(result, origin=origin, ref=ref, root=root)
    except ControlError:
        raise
    except Exception as error:  # untrusted input: whatever fails, refuses it
        # Said, so that a fault of control's own reading stays seen: its kind, and where
        # it was at debug.
        _log.warning("a fetch result could not be read: %s", type(error).__name__)
        _log.debug("the failure reading a fetch result", exc_info=True)
        raise _refused(f"it cannot be read ({type(error).__name__})") from None


def _verified(
    result: bytes, *, origin: str, ref: str | None, root: str | None
) -> tuple[Fetched, tuple[str, ...]]:
    if len(result) > MAX_RESULT:
        raise _refused(f"the result is over {MAX_RESULT} bytes")
    line, _, rest = result.partition(b"\n")
    try:
        header = _Header.model_validate_json(line[:_HEADER_BYTES])
    except ValidationError:
        raise _refused("its header is not a fetch result's") from None
    digest, width = _HASHES[header.format]
    if len(header.commit) != 2 * width:
        raise _refused(f"its commit is not a {header.format} object ID")
    objects = _objects(rest, digest)
    used = {header.commit}
    kind, commit = objects.get(header.commit, ("", b""))
    if kind != "commit":
        raise _refused("it lacks the commit it names")
    if ref is not None and _FULL.fullmatch(ref) and ref.lower() != header.commit:
        raise _refused(f"it names commit {header.commit}, not {ref}, which was asked")
    heads, _, _ = commit.partition(b"\n\n")
    tree = re.match(rb"tree ([0-9a-f]+)\n", heads)
    if tree is None:
        raise _refused("its commit names no tree")
    signed = ["commit"] if re.search(rb"^gpgsig(?:-sha256)? ", heads, re.MULTILINE) else []
    if header.tag is not None:
        used.add(header.tag)
        kind, tag = objects.get(header.tag, ("", b""))
        if kind != "tag" or not tag.startswith(f"object {header.commit}\n".encode()):
            raise _refused("its tag is not the commit's")
        signed += ["tag"] if b"\n-----BEGIN " in tag else []
    walked = _Walk(objects, width, used)
    walked.walk(tree[1].decode())
    entries = walked.entries
    if stray := set(objects) - used:
        raise _refused(f"{len(stray)} of its objects do not chain to the commit")
    chosen, skipped, top, warnings = select(entries, root)
    if any(
        not path or not top or top.startswith(f"{path}/") or f"{path}/".startswith(f"{top}/")
        for path in walked.missing
    ):
        raise _refused("it lacks a tree of the pack's directory")
    under = f"{top}/" if top else ""
    # A blob a tree names that the result leaves out: over 1 MiB, or withheld (L3).
    skipped = tuple(
        {**item, "reason": WITHHELD} if under + item["path"] in walked.absent else item
        for item in skipped
    )
    files = tuple(PackFile(e.path, e.read(), e.kind == "executable") for e in chosen)
    tops = [(e.path, e.read()) for e in entries if "/" not in e.path and e.kind == "file"]
    fetched = Fetched(
        "git", shown_origin(origin), top, files, skipped, ref, header.commit,
        header.default_branch if ref is None else None, None, warnings,
        license_line(files, tops if top else ()),
    )  # fmt: skip
    return fetched, tuple(signed)


def _refused(why: str) -> ControlError:
    return ControlError(INVALID_REQUEST, f"the fetch result does not check: {why}")


def _objects(rest: bytes, digest: Callable[[bytes], _Digest]) -> dict[str, tuple[str, bytes]]:
    """Each object by the ID its type and content give, once that is the ID it is sent
    under: an object that is not what its ID says refuses the result."""
    found: dict[str, tuple[str, bytes]] = {}
    at = 0
    while at < len(rest):
        end = rest.find(b"\n", at, at + 200)
        parts = rest[at:end].split(b" ") if end >= 0 else []
        if len(parts) != 3 or not parts[2].isdigit() or parts[1] not in _TYPES:
            raise _refused("an object's line is not ID, type and size")
        size = int(parts[2])
        content = rest[end + 1 : end + 1 + size]
        if len(content) != size or rest[end + 1 + size : end + 2 + size] != b"\n":
            raise _refused("an object is cut short")
        kind = parts[1].decode()
        named = digest(f"{kind} {size}\0".encode() + content).hexdigest()
        if parts[0].decode(errors="replace") != named:
            raise _refused(f"object {named} is sent under another ID")
        found[named] = (kind, content)
        if len(found) > MAX_OBJECTS:
            raise _refused(f"it has over {MAX_OBJECTS} objects")
        at = end + 2 + size
    return found


class _Walk:
    """The entries under the commit's tree, with their paths from its top: blobs with their
    content, others by kind; a tree the result leaves out goes in ``missing``, and a blob it
    leaves out in ``absent``. Every entry visited counts toward one bound, trees and every
    revisit of a tree shared by several paths included, so that a few objects of the right
    IDs naming each other twice at each level cannot make the walk exponential."""

    def __init__(self, objects: dict[str, tuple[str, bytes]], width: int, used: set[str]) -> None:
        self.objects, self.width, self.used = objects, width, used
        self.entries: list[TreeEntry] = []
        self.missing: list[str] = []
        self.absent: set[str] = set()
        self.visited = 0
        self.path_chars = 0

    def walk(self, tree: str, prefix: str = "", depth: int = 0) -> None:
        if depth > MAX_DEPTH:
            raise _refused(f"its tree is over {MAX_DEPTH} folders deep")
        self.used.add(tree)
        kind, content = self.objects.get(tree, ("", b""))
        if kind != "tree":
            if kind:
                raise _refused(f"{prefix or 'the top'} is not a tree")
            self.missing.append(prefix.rstrip("/"))
            return
        at, width = 0, self.width
        while at < len(content):
            # Within bounds before anything is sliced or decoded: a mode of git's at most 7
            # bytes, and a name of at most 255, as a path's part may be (``_plain``).
            space = content.find(b" ", at, at + _MODE_BYTES + 1)
            nul = content.find(b"\0", space + 1, space + 2 + _NAME_BYTES) if space >= 0 else -1
            if space < 0:
                raise _refused(f"a tree's entry has a mode over {_MODE_BYTES} bytes")
            if nul < 0:
                raise _refused(f"a tree's entry has a name over {_NAME_BYTES} bytes")
            if nul + 1 + width > len(content):
                raise _refused("a tree's entry cannot be read")
            mode = content[at:space]
            if not _OCTAL.fullmatch(mode):
                # As git's own reading: octal digits alone, no sign, space or underscore.
                raise _refused("a tree's entry has a mode git does not read")
            name = content[space + 1 : nul].decode(errors="replace")
            oid = content[nul + 1 : nul + 1 + width].hex()
            at = nul + 1 + width
            if not name or "/" in name:
                raise _refused("a tree's entry has a name git does not write")
            self.visited += 1
            if self.visited > 4 * MAX_FILES:
                raise _refused("the pack's tree is too large to list")
            path = prefix + name
            # Every path below a folder repeats its name: a budget of what the walk builds.
            self.path_chars += len(path) + 1
            if self.path_chars > _PATH_CHARS:
                raise _refused("its paths are too long to list")
            kind = _kind(mode)
            if kind == "tree":
                self.walk(oid, f"{path}/", depth + 1)
                continue
            blob = self.objects.get(oid) if kind in ("file", "executable") else None
            if blob is not None:
                self.used.add(oid)
                if blob[0] != "blob":
                    raise _refused(f"{path[:200]} is not a blob")
            elif kind in ("file", "executable"):
                self.absent.add(path)
            size = len(blob[1]) if blob is not None else MAX_FILE_BYTES + 1
            data = blob[1] if blob is not None else b""
            self.entries.append(TreeEntry(path, kind, size, lambda data=data: data))


def _kind(mode: bytes) -> str:
    """An entry's kind by its mode, canonicalised as git reads one: any regular file's
    mode is a file's, executable when its owner may run it (``100664`` is ``100644``), and
    a zero-padded ``040000`` is a tree's."""
    value = int(mode, 8)  # octal digits alone (``_OCTAL``), which the walk checked
    return {
        0o040000: "tree",
        0o100000: "executable" if value & 0o100 else "file",
        0o120000: "symbolic link",
        0o160000: "submodule",
    }.get(value & 0o170000, "special file")
