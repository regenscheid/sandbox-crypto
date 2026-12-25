# SPDX-License-Identifier: MIT
"""The sessions' archive (docs/specs/context-management.md, CM-3 to CM-7, CM-4a, CM-33).

Every message a run adds to its conversation is kept here whole, as the run adds it,
and is never changed or removed: tasks, the user's messages, the comments, notices and
delegation outcomes the platform delivers, the model's answers with their tool calls,
and tool results. Each has an ID, ``msg-`` and 16 hexadecimal digits, unique in the
project, and a position in its session that only grows; a session's runs, delegated
runs included, share one sequence. The archive keeps each message's content as the run
added it. A message the platform writes is sent with a header line naming its ID and
kind, such as ``[msg-5f0c2e9a41d7b386 · tool result · sage]``, and with a backslash
before each line of its content that looks like one (``escape``): ``Archived.chat``
renders that, the same each time, so that what a model call was sent can be rebuilt.
A tool result whose call named its purpose (its ``purpose_note``) keeps the purpose,
and its header names it, quoted as the agent's: ``[msg-… · tool result · sage ·
purpose: "…"]``. A result archived before purposes has none, so its header renders as
it was sent.
Changing ``header`` or ``escape`` changes how earlier messages render, which the prompt
cache and Claude's thinking bind to, so either needs a new scheme rather than an edit.
A model's answer keeps its content as the model wrote it, beside the gateway's native
answer, the model and the gateway's version.

Two FTS5 indexes cover each message's text and each file saved behind a sample, kept up
to 1 MiB: one by words (``unicode61``, ranked by BM25), one by trigrams, which finds
substrings. They are contentless: they hold no copy of the text, and SQLite cannot
rebuild them from themselves. Rebuilding one means deleting its rows (``'delete-all'``)
and inserting each document of ``archive_docs`` again under its ``doc``: a saved file's
``text``, or for a message the ``Entry.searched`` of its row. ``search`` ranks the
texts that hold every word of a query by BM25, those that also hold the whole query
first; then those that hold the whole query inside longer words, newest first; and,
when those are fewer than asked for, those that hold any of its words. ``holding`` asks
the trigram index alone for the texts that hold a substring, oldest first, unranked, and
``held`` reads one. ``coverage`` says what a scope's indexes hold. The retrievals' own
calls and results are kept but not indexed: they copy what the indexes cover.

The session view reads the archive with ``messages`` and ``message``: an ``Archived``
message is its ``entry`` as the run added it, with its ID, its position, its run, its
parent run (for a delegated run's) and its time, and ``chat()`` is the message as it was
sent.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import unicodedata
from collections.abc import Iterator, Mapping, Sequence, Set
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC
from typing import Any, Final, Literal, cast

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.orchestrator.control import ControlError, ControlStore, Tx
from sandbox_science.orchestrator.control.errors import INVALID_REQUEST, NOT_FOUND
from sandbox_science.orchestrator.documents.store import DocumentStore
from sandbox_science.orchestrator.messages import MESSAGES, thoughts
from sandbox_science.orchestrator.model import AssistantMessage
from sandbox_science.orchestrator.purpose import PurposeError
from sandbox_science.orchestrator.purpose import check as check_purpose

from .limits import METADATA_BYTES, WorkingMemoryLimitError
from .operations import (
    CHUNK_BYTES,
    READ_BYTES,
    RecordChunk,
    RecordPage,
    ToolJournal,
    ToolRecord,
    save_record,
)
from .operations import PAGE as RECORD_PAGE
from .reads import Read, encoded
from .receipts import save_receipts
from .usage import AnsweredUsage, save_usage

Json = dict[str, Any]
Role = Literal["user", "assistant", "tool"]

LABELS: Final = {
    "task": "task",
    "user": "user message",
    "comment": "comment",
    "notice": "notice",
    "platform": "platform message",
    "outcome": "delegation outcome",
    "tool_result": "tool result",
    "state_block": "state block",
    "fold": "fold record",
    "spill": "spill record",
}
"""Each kind of message the platform writes, as its header names it."""
KINDS: Final = (*LABELS, "assistant")
PAGE: Final = 200
"""The most messages ``messages`` returns at once."""
KEPT_BYTES: Final = 1024 * 1024
"""The largest saved file the archive keeps and the indexes cover (CM-7)."""
CANDIDATES: Final = 200
"""The best hits of each way of matching that a search ranks."""
COUNTED: Final = 1000
"""Hits counted past this are reported as this many."""
SNIPPET: Final = 400
SEARCH: Final = "history_search"
READ: Final = "history_read"
UNINDEXED: Final = frozenset({SEARCH, READ})
"""The retrievals, whose calls and results the archive keeps and the indexes leave out:
they would answer each search with the searches made before it."""

HEADER: Final = re.compile(r"\[(msg-[0-9a-f]{16}) · [^\]\n]*\]\n")
_LOOKALIKE: Final = re.compile(r"\[\s*msg\s*-", re.IGNORECASE)
"""A header as a reader may take it: ``[``, ``msg`` and a dash, with any spaces between
them."""
_FIRST: Final = re.compile(r"[^\W_]")
"""A line's first letter or digit."""
_UNSAFE: Final = re.compile(r"[^A-Za-z0-9_.:-]")
_PLACE: Final = ("project", "message_id", "session", "position", "run", "parent", "created")
_FIELDS: Final = (
    "role",
    "kind",
    "content",
    "source",
    "refs",
    "call_id",
    "tool_calls",
    "files",
    "model",
    "gateway_version",
    "native_format",
    "native",
    "alias",
    "prefix",
    "adapter_state",
    "purpose",
)
_COLUMNS: Final = ", ".join((*_PLACE, *_FIELDS))
_TERM: Final = re.compile(r'"([^"]*)"|(\S+)')
_JOINED: Final = (
    "JOIN archive_docs d ON d.doc = {0}.rowid JOIN archive_messages m "
    "ON m.project = d.project AND m.message_id = d.message_id WHERE {0} MATCH ? AND "
)
_INDEXES: Final = ("archive_words", "archive_trigrams")


def header(
    message_id: str, kind: str, source: str | None = None, purpose: str | None = None
) -> str:
    """The first line of a message the platform writes (CM-4a): its ID, its kind and,
    for a notice or a tool result, its source or tool; for a tool result whose call
    named its purpose, the purpose, quoted and labelled as the agent's. A purpose holds
    no ``[``, ``]``, ``"`` or line break (``purpose.check``), so it cannot close the
    header or start a line."""
    parts = [message_id, LABELS[kind]]
    if source and kind in ("notice", "tool_result"):
        parts.append(_UNSAFE.sub("_", source)[:64])
    if purpose is not None and kind == "tool_result":
        parts.append(f'purpose: "{purpose}"')
    return "[" + " · ".join(parts) + "]\n"


def escape(text: str) -> str:
    """``text`` with a backslash before each line that begins like a header, so that
    only the platform's headers read as headers (CM-4a). A line looks like one when, read
    as compatibility characters (NFKC: a fullwidth bracket is a bracket) without invisible
    formatting characters, and with any dash taken for a hyphen, it begins with ``[msg-``
    after punctuation, spaces or quote markers, however many, in any case and with any
    spaces inside. Every line break Python knows ends a line. Known limits: a combining
    mark on a letter of ``msg``, or a letter from another script that looks like one,
    such as a Cyrillic em, is not caught."""
    return "".join(
        f"\\{line}" if _header_like(line) else line for line in text.splitlines(keepends=True)
    )


def _header_like(line: str) -> bool:
    # What comes before the first letter or digit, however long, counts only from its
    # last bracket on, so no run of spaces or punctuation can push a header out of view.
    first = _FIRST.search(line)
    start = len(line) if first is None else first.start()
    lead = _shown(line[:start])
    bracket = lead.rfind("[")
    if bracket < 0:
        return False
    return _LOOKALIKE.match(lead[bracket:] + _shown(line[start : start + 256])) is not None


def _shown(text: str) -> str:
    """``text`` as a reader sees it: compatibility characters (NFKC), without invisible
    formatting characters, and any dash a hyphen."""
    return "".join(
        "-" if char == "\u2212" or unicodedata.category(char) == "Pd" else char
        for char in unicodedata.normalize("NFKC", text)
        if unicodedata.category(char) != "Cf"
    )


def body(content: str) -> str:
    """A message's content after its header, for a reader that parses what follows."""
    found = HEADER.match(content)
    return content if found is None else content[found.end() :]


@dataclass(frozen=True)
class Entry:
    """A message as a run adds it, and as the archive keeps it: the content as the run
    added it, without the header it is sent with."""

    role: Role
    kind: str
    content: str | None
    source: str | None = None
    """A notice's source, or the tool a result answers."""
    refs: tuple[str, ...] = ()
    """The IDs a notice delivers, such as the user's chat message or a delegation."""
    call_id: str | None = None
    tool_calls: tuple[Json, ...] = ()
    """An answer's tool calls, as sent."""
    files: Json | None = None
    """What a tool result links to (CM-6): its saved files and recorded revisions."""
    model: str | None = None
    gateway_version: str | None = None
    native_format: str | None = None
    native: bytes | None = None
    """The gateway's answer, as it sent it (CM-5)."""
    alias: str | None = None
    """The alias an answer was asked on (CM-42)."""
    prefix: str | None = None
    """The digest of what the model was given for an answer (``model.prefix_digest``)."""
    adapter_state: Json | None = None
    """What the adapter that made an answer keeps of its call (``ModelTurn``)."""
    purpose: str | None = None
    """A tool result's call's purpose, as the model wrote it, when it named a valid one
    (docs/specs/tools.md, Purpose 4): agent text, which its header quotes."""
    saved: Mapping[str, str] = field(default_factory=dict[str, str], compare=False)
    """The texts of the files saved behind a tool result's sample, by path, as the run
    gives them to the archive; ``Archive.files`` reads them back."""

    @property
    def text(self) -> str:
        """Its whole text: its content, then an answer's tool calls, one JSON object a
        line."""
        return self._text(frozenset())

    @property
    def searched(self) -> str | None:
        """The text the indexes cover: ``text``, less the retrievals' calls and results
        and the state blocks and fold records, which copy what the indexes cover, and
        with the text of a Claude answer's thinking blocks that it does not hold, its
        reasoning summaries (CM-38)."""
        if self.kind in ("state_block", "fold", "spill") or (
            self.kind == "tool_result" and self.source in UNINDEXED
        ):
            return None
        text = self._text(UNINDEXED)
        if self.native_format == MESSAGES and self.native is not None:
            text = "\n".join([text, *(t for t in thoughts(self.native) if t not in text)])
        return text

    def _text(self, left_out: frozenset[str]) -> str:
        calls = [
            json.dumps(
                {
                    "tool_call": call.get("id"),
                    "name": cast(Json, call.get("function") or {}).get("name"),
                    "arguments": cast(Json, call.get("function") or {}).get("arguments"),
                },
                ensure_ascii=False,
            )
            for call in self.tool_calls
            if cast(Json, call.get("function") or {}).get("name") not in left_out
        ]
        return "\n".join([*([self.content] if self.content else []), *calls])


@dataclass(frozen=True)
class SavedFile:
    """A file saved behind a sample (Shell 5), as the archive keeps it, with the artifact
    revision its call recorded it as (RA-27), if it did."""

    path: str
    size: int
    text: str | None
    left_out: str | None
    """Why the archive keeps no text of it."""
    artifact_id: str | None
    revision: int | None


@dataclass(frozen=True)
class Hit:
    message: Archived
    path: str | None
    """The saved file the hit is in; ``None`` for the message itself."""
    match: str
    """``query`` (every word and the whole query), ``words`` (every word), ``substring``
    (the whole query, inside longer words) or ``any word``."""
    score: float | None
    """Its BM25 relevance, for a hit by words."""
    snippet: str


@dataclass(frozen=True)
class Found:
    hits: list[Hit]
    matched: dict[str, int]
    """How many texts of the scope each way of matching that ran found, up to
    ``COUNTED``: ``all_words``, ``whole_query`` and ``any_word``."""


@dataclass(frozen=True)
class Held:
    """A text ``Archive.holding`` found, by its place: a message, or a file saved behind
    one."""

    doc: int
    """The text's own number, which only grows: of two texts, the later was added later."""
    message_id: str
    session: str
    position: int
    run: str
    kind: str
    source: str | None
    """A notice's source, or the tool a result answers."""
    created: str


@dataclass(frozen=True)
class Archived:
    """A message in the archive: its place, and the message itself."""

    project: str
    message_id: str
    session: str
    position: int
    run: str
    parent: str | None
    """For a delegated run's message, its parent run."""
    created: str
    entry: Entry

    def chat(self) -> Json:
        """The message as it was sent, in the chat format the harness uses: a platform
        message with its header and its look-alikes escaped; an answer as the model
        wrote it, carrying what it came from (``AssistantMessage``), so that the adapter
        that made it can send it back as it did during the run."""
        entry = self.entry
        if entry.role == "assistant":
            return AssistantMessage(
                entry.content,
                [dict(call) for call in entry.tool_calls],
                native=entry.native,
                native_format=entry.native_format,
                alias=entry.alias,
                model=entry.model,
                gateway_version=entry.gateway_version,
                prefix=entry.prefix,
                adapter_state=entry.adapter_state,
            )
        content = header(self.message_id, entry.kind, entry.source, entry.purpose) + escape(
            entry.content or ""
        )
        message: Json = {"role": entry.role, "content": content}
        if entry.call_id is not None:
            message["tool_call_id"] = entry.call_id
        return message


_CHAIN_SCOPE = (
    "(? IS NULL OR run=? OR (?=1 AND EXISTS ("
    "SELECT 1 FROM research_attempts candidate JOIN research_attempts chosen "
    "ON chosen.project=candidate.project AND chosen.session=candidate.session "
    "AND chosen.work=candidate.work WHERE candidate.project=archive_messages.project "
    "AND candidate.session=archive_messages.session AND candidate.run=archive_messages.run "
    "AND chosen.run=? AND candidate.epoch<=chosen.epoch)))"
)


# octet_length reads the record's byte-size metadata without fetching TEXT/BLOB
# bodies. Older supported SQLite uses Blob lengths on a short-lived read connection:
# CPython retains a weakref for every closed Blob until its connection is closed.
_OCTET_LENGTH = sqlite3.sqlite_version_info >= (3, 43, 0)


def _payload_size(db: sqlite3.Connection, project: str, message: str) -> int | None:
    if _OCTET_LENGTH:
        row = db.execute(
            "SELECT "  # noqa: S608 - fixed archive field names
            + "+".join(f"coalesce(octet_length({name}),0)" for name in _FIELDS)
            + " FROM archive_messages WHERE project=? AND message_id=?",
            (project, message),
        ).fetchone()
        return None if row is None else int(row[0])
    meta = db.execute(
        "SELECT rowid,"  # noqa: S608 - fixed archive field names
        + ",".join(f"typeof({name})" for name in _FIELDS)
        + " FROM archive_messages WHERE project=? AND message_id=?",
        (project, message),
    ).fetchone()
    if meta is None:
        return None
    total = 0
    for name, kind in zip(_FIELDS, meta[1:], strict=True):
        if kind != "null":
            with db.blobopen("archive_messages", name, meta[0], readonly=True) as blob:
                total += len(blob)
    return total


class Archive:
    """The sessions' archive in one control store, which its owner closes."""

    def __init__(
        self,
        store: ControlStore | DocumentStore,
        *,
        clock: Clock = SYSTEM_CLOCK,
        chain: bool = False,
    ) -> None:
        """``store``: the control store, or a document store, whose control store it
        reads, as the workspace holds one."""
        self.control = store if isinstance(store, ControlStore) else store.control
        self.clock = clock
        self.chain = chain  # opt-in for delegated views; evidence reads remain exact-attempt

    def append(
        self,
        project: str,
        session: str,
        run: str,
        entry: Entry,
        *,
        parent: str | None = None,
        reads: Sequence[Read] = (),
        tool_record: ToolRecord | None = None,
        model_usage: AnsweredUsage | None = None,
        consumed: Mapping[str, Set[str]] | None = None,
        transaction: Tx | None = None,
    ) -> Archived:
        """Keep a message ``run`` adds to its conversation, and index it, with the sources
        a tool result read (the read register, CM-12), in one change; the message as
        archived."""
        if entry.kind not in KINDS or (entry.kind == "assistant") != (entry.role == "assistant"):
            raise ControlError(INVALID_REQUEST, f"no {entry.role} message is of kind {entry.kind}")
        if tool_record is not None and (entry.kind != "tool_result" or entry.role != "tool"):
            raise ControlError(INVALID_REQUEST, "a tool record must accompany a tool result")
        if model_usage is not None and entry.kind != "assistant":
            raise ControlError(INVALID_REQUEST, "model usage must accompany an assistant response")
        if entry.purpose is not None:
            if entry.kind != "tool_result":
                raise ControlError(INVALID_REQUEST, "only a tool result names a purpose")
            try:
                check_purpose(entry.purpose)
            except PurposeError as error:
                raise ControlError(INVALID_REQUEST, error.message) from None
        created = self.clock.now().astimezone(UTC).isoformat()
        # Trusted repositories may join an already-authorized write so their durable
        # decision and visible archive entry commit together; external input cannot set Tx.
        if transaction is not None and not transaction.sql.in_transaction:
            raise ValueError("archive transaction is not active")
        with self.control.write() if transaction is None else nullcontext(transaction) as tx:
            db = tx.sql
            (last,) = db.execute(
                "SELECT coalesce(max(position), 0) FROM archive_messages "
                "WHERE project = ? AND session = ?",
                (project, session),
            ).fetchone()
            message_id = "msg-" + secrets.token_hex(8)
            while db.execute(
                "SELECT 1 FROM archive_messages WHERE project = ? AND message_id = ?",
                (project, message_id),
            ).fetchone():
                message_id = "msg-" + secrets.token_hex(8)
            archived = Archived(project, message_id, session, last + 1, run, parent, created, entry)
            try:
                db.execute(
                    f"INSERT INTO archive_messages ({_COLUMNS}) "  # noqa: S608 - its own names
                    f"VALUES ({', '.join('?' * (len(_PLACE) + len(_FIELDS)))})",
                    _row(archived),
                )
            except sqlite3.IntegrityError as error:
                raise ControlError(INVALID_REQUEST, f"the message is refused: {error}") from None
            if tool_record is not None:
                save_record(db, project, session, run, message_id, tool_record)
            if model_usage is not None:
                save_usage(db, project, message_id, model_usage)
                if consumed is not None:
                    save_receipts(db, (project, session, run), message_id, consumed)
            from .inspector_index import append as index_original

            index_original(
                db,
                project,
                message_id,
                entry.content,
                json.dumps(entry.tool_calls) if entry.tool_calls else None,
            )
            _document(db, project, message_id, entry.searched)
            for read in reads:
                _read(db, project, session, message_id, entry.source or "", read)
            recorded = {
                link.get("path"): link
                for link in cast(list[Json], (entry.files or {}).get("recorded") or [])
            }
            for path, text in entry.saved.items():
                link = recorded.get(path) or {}
                artifact, revision = link.get("artifact_id"), link.get("revision")
                size, left = len(text.encode()), None
                if size > KEPT_BYTES:
                    left = "larger than 1 MiB, so not kept: " + (
                        f"read artifact {artifact} at revision {revision}"
                        if artifact is not None
                        else "its call recorded no artifact revision of it"
                    )
                _document(
                    db,
                    project,
                    message_id,
                    text if left is None else None,
                    path=path,
                    size=size,
                    left=left,
                    artifact=artifact,
                    revision=revision,
                )
        return archived

    def message(self, project: str, message_id: str, *, max_bytes: int | None = None) -> Archived:
        """A message of the project, checked before loading any bounded payload."""
        reader = (
            self.control.isolated_read
            if max_bytes is not None and not _OCTET_LENGTH
            else self.control.read
        )
        with reader() as tx:
            if max_bytes is not None:
                total = _payload_size(tx.sql, project, message_id)
                if total is not None and total > max_bytes:
                    raise WorkingMemoryLimitError(
                        "one archived message exceeds the working read limit; "
                        "its original remains in stored evidence"
                    )
            row = tx.sql.execute(
                f"SELECT {_COLUMNS} FROM archive_messages "  # noqa: S608 - its own names
                "WHERE project = ? AND message_id = ?",
                (project, message_id),
            ).fetchone()
        if row is None:
            raise ControlError(NOT_FOUND, f"the project's archive has no message {message_id}")
        return _archived(row)

    def message_info(self, project: str, message_id: str) -> dict[str, object]:
        """A message's place and labels without loading any of its body fields."""
        with self.control.read() as tx:
            row = tx.sql.execute(
                "SELECT session,position,run,parent,created,role,kind,source,call_id,model,"
                "purpose FROM archive_messages WHERE project=? AND message_id=?",
                (project, message_id),
            ).fetchone()
        if row is None:
            raise ControlError(NOT_FOUND, f"the project's archive has no message {message_id}")
        keys = (
            "session",
            "position",
            "run",
            "parent",
            "created",
            "role",
            "kind",
            "source",
            "call_id",
            "model",
            "purpose",
        )
        return {"message_id": message_id, **dict(zip(keys, row, strict=True))}

    def range_message(
        self, project: str, info: Mapping[str, object], *, max_bytes: int = 64 * 1024
    ) -> Archived:
        """Only a range item's visible text fields, without native/model payloads."""
        message_id = str(info["message_id"])
        content = self.message_field_chunk(project, message_id, "content", limit=CHUNK_BYTES)
        calls = self.message_field_chunk(project, message_id, "tool_calls", limit=CHUNK_BYTES)
        if content.total + calls.total > max_bytes:
            raise WorkingMemoryLimitError("range item needs a separate message read")

        def whole(field: Literal["content", "tool_calls"], first: RecordChunk) -> str:
            size = first.total
            if not size:
                return ""
            pieces = [
                first.data,
                *(
                    self.message_field_chunk(
                        project, message_id, field, offset=offset, limit=CHUNK_BYTES
                    ).data
                    for offset in range(CHUNK_BYTES, size, CHUNK_BYTES)
                ),
            ]
            return b"".join(pieces).decode("utf-8")

        body = whole("content", content)
        raw_calls = whole("tool_calls", calls)
        return Archived(
            project,
            message_id,
            str(info["session"]),
            cast(int, info["position"]),
            str(info["run"]),
            cast(str | None, info["parent"]),
            str(info["created"]),
            Entry(
                cast(Role, info["role"]),
                str(info["kind"]),
                body,
                source=cast(str | None, info["source"]),
                call_id=cast(str | None, info["call_id"]),
                tool_calls=tuple(json.loads(raw_calls or "[]")),
                model=cast(str | None, info["model"]),
                purpose=cast(str | None, info.get("purpose")),
            ),
        )

    def message_field_chunk(
        self,
        project: str,
        message_id: str,
        field: Literal["content", "tool_calls"],
        *,
        offset: int = 0,
        limit: int = CHUNK_BYTES,
    ) -> RecordChunk:
        """Exact bytes of a large original text field, scoped before opening its blob."""
        if field not in ("content", "tool_calls") or offset < 0 or not 1 <= limit <= CHUNK_BYTES:
            raise ControlError(INVALID_REQUEST, "invalid message byte page")
        with self.control.isolated_read() as tx:
            row = tx.sql.execute(
                f"SELECT rowid,typeof({field}) FROM archive_messages "  # noqa: S608
                "WHERE project=? AND message_id=?",
                (project, message_id),
            ).fetchone()
            if row is None:
                raise ControlError(NOT_FOUND, "no archived message in this project")
            if row[1] == "null":
                if offset:
                    raise ControlError(INVALID_REQUEST, "message offset exceeds field size")
                return RecordChunk(0, 0, b"")
            with tx.sql.blobopen("archive_messages", field, row[0], readonly=True) as blob:
                total = len(blob)
                if offset > total:
                    raise ControlError(INVALID_REQUEST, "message offset exceeds field size")
                blob.seek(offset)
                return RecordChunk(offset, total, blob.read(min(limit, total - offset)))

    def payload_bytes(self, project: str, message_id: str) -> int:
        """Stored variable byte size, without loading payloads or retaining Blob handles."""
        reader = self.control.read if _OCTET_LENGTH else self.control.isolated_read
        with reader() as tx:
            total = _payload_size(tx.sql, project, message_id)
        return 0 if total is None else total

    def tool_record(self, project: str, message_id: str, *, max_bytes: int = READ_BYTES) -> Json:
        """Full structured evidence behind one tool message, bounded before loading."""
        return ToolJournal(self.control).record(project, message_id, max_bytes=max_bytes)

    def tool_record_chunk(
        self, project: str, message_id: str, *, offset: int = 0, limit: int = CHUNK_BYTES
    ) -> RecordChunk:
        """Exact stored bytes of one tool record, in pages independent of its size."""
        return ToolJournal(self.control).record_chunk(
            project, message_id, offset=offset, limit=limit
        )

    def tool_records(
        self, project: str, session: str, run: str, *, after: int = 0, limit: int = RECORD_PAGE
    ) -> RecordPage:
        """Page tool evidence references, even when a final run record was never saved."""
        return ToolJournal(self.control).records(project, session, run, after=after, limit=limit)

    def messages(
        self,
        project: str,
        session: str,
        *,
        start: int = 1,
        end: int | None = None,
        run: str | None = None,
        runs: Sequence[str] | None = None,
        limit: int = PAGE,
        kinds: Sequence[str] = (),
        main_only: bool = False,
        source: str | None = None,
        max_bytes: int = METADATA_BYTES,
    ) -> list[Archived]:
        """The session's messages from position ``start`` to ``end``, in order, at most
        ``limit`` of them; with ``run``, that run's alone; with ``source``, those of that
        tool or notice source alone. Kind/parent/source filters apply before loading
        payloads, including native provider messages."""
        if run is not None and runs is not None:
            raise ValueError("choose one run scope")
        kinds_sql = f" AND kind IN ({','.join('?' for _ in kinds)})" if kinds else ""
        runs_sql = " AND run IN (SELECT value FROM json_each(?))" if runs is not None else ""
        kinds_sql += " AND source = ?" if source is not None else ""
        with self.control.read() as tx:
            rows = tx.sql.execute(
                "SELECT message_id FROM archive_messages "  # noqa: S608 - fixed kind placeholders
                "WHERE project = ? AND session = ? AND position >= ? "
                "AND (? IS NULL OR position <= ?) AND " + _CHAIN_SCOPE + " "
                "AND (? = 0 OR parent IS NULL) "
                + runs_sql
                + kinds_sql
                + " ORDER BY position LIMIT ?",
                (
                    project,
                    session,
                    start,
                    end,
                    end,
                    run,
                    run,
                    self.chain,
                    run,
                    main_only,
                    *((json.dumps(runs),) if runs is not None else ()),
                    *kinds,
                    *((source,) if source is not None else ()),
                    max(1, min(limit, PAGE)),
                ),
            ).fetchall()
        found: list[Archived] = []
        remaining = max_bytes
        for (identifier,) in rows:
            message = self.message(project, identifier, max_bytes=remaining)
            remaining -= self.payload_bytes(project, identifier) + 1024
            if remaining < 0:
                raise WorkingMemoryLimitError("archive page exceeds the bounded read limit")
            found.append(message)
        return found

    def began(self, project: str, session: str, run: str) -> bool:
        """Whether ``run`` kept a message of its loop's own here: its loop began, and what
        it did is in its archive, as its task is. The view's blocks, a state block, spill
        or fold record, are not its loop's: its preparation archives them before the loop
        begins, as a reopened task's view of its earlier work."""
        with self.control.read() as tx:
            found = tx.sql.execute(
                "SELECT 1 FROM archive_messages WHERE project = ? AND session = ? AND run = ? "
                "AND kind NOT IN ('state_block','spill','fold') LIMIT 1",
                (project, session, run),
            ).fetchone()
        return found is not None

    def message_infos(
        self,
        project: str,
        session: str,
        *,
        start: int,
        end: int,
        runs: Sequence[str] | None = None,
        messages: Set[str] = frozenset(),
        limit: int = PAGE,
    ) -> list[dict[str, object]]:
        """Bounded range of message labels, including messages too large to load whole:
        of ``runs`` when given, and the ``messages`` named besides them."""
        with self.control.read() as tx:
            rows = tx.sql.execute(
                "SELECT message_id,session,position,run,parent,created,role,kind,source,"
                "call_id,model,purpose "
                "FROM archive_messages WHERE project=? AND session=? AND position>=? "
                "AND position<=? AND (? IS NULL OR run IN (SELECT value FROM json_each(?)) "
                "OR message_id IN (SELECT value FROM json_each(?))) "
                "ORDER BY position LIMIT ?",
                (
                    project,
                    session,
                    start,
                    end,
                    json.dumps(runs) if runs is not None else None,
                    json.dumps(runs) if runs is not None else None,
                    json.dumps(sorted(messages)),
                    max(1, min(limit, PAGE)),
                ),
            ).fetchall()
        keys = (
            "message_id",
            "session",
            "position",
            "run",
            "parent",
            "created",
            "role",
            "kind",
            "source",
            "call_id",
            "model",
            "purpose",
        )
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def descendant_runs(self, project: str, session: str, parent: str) -> tuple[str, ...]:
        """The caller's run and its descendants, from durable delegation edges."""
        with self.control.read() as tx:
            rows = tx.sql.execute(
                "WITH RECURSIVE tree(run) AS (VALUES (?) UNION "
                "SELECT d.run FROM delegations d JOIN tree t ON d.parent=t.run "
                "WHERE d.project_id=? AND d.session_id=?) SELECT run FROM tree",
                (parent, project, session),
            ).fetchall()
        return tuple(name for (name,) in rows)

    def scan(
        self,
        project: str,
        session: str,
        *,
        run: str | None = None,
        start: int = 1,
        end: int | None = None,
        kinds: Sequence[str] = (),
        main_only: bool = False,
        source: str | None = None,
        max_message_bytes: int = METADATA_BYTES,
    ) -> Iterator[Archived]:
        """Scan scoped evidence one payload at a time, without a held read transaction."""
        while page := self.messages(
            project,
            session,
            run=run,
            start=start,
            end=end,
            kinds=kinds,
            main_only=main_only,
            source=source,
            limit=1,
            max_bytes=max_message_bytes,
        ):
            row = page[0]
            start = row.position + 1
            yield row

    def view_scope(
        self,
        project: str,
        session: str,
        *,
        run: str | None,
        end: int,
        candidates: Sequence[str] | None = None,
    ) -> tuple[tuple[str, ...], int | None]:
        """Run identities and first folded position, without reading message bodies."""
        args = (project, session, run, run, self.chain, run, run)
        with self.control.read() as tx:
            names = tx.sql.execute(
                "SELECT DISTINCT run FROM archive_messages WHERE "  # noqa: S608 - fixed scope SQL
                "project=? AND session=? AND " + _CHAIN_SCOPE + " "
                "AND (? IS NOT NULL OR parent IS NULL) "
                "AND kind NOT IN ('state_block','spill') "
                "AND (? IS NULL OR run IN (SELECT value FROM json_each(?))) ORDER BY run",
                (
                    *args,
                    json.dumps(candidates) if candidates is not None else None,
                    json.dumps(candidates) if candidates is not None else None,
                ),
            ).fetchall()
            first = tx.sql.execute(
                "SELECT min(position) FROM archive_messages WHERE "  # noqa: S608 - fixed scope SQL
                "project=? AND session=? AND " + _CHAIN_SCOPE + " "
                "AND (? IS NOT NULL OR parent IS NULL) "
                "AND position<=? AND kind NOT IN ('state_block','spill','fold')",
                (*args, end),
            ).fetchone()[0]
        return tuple(name for (name,) in names), first

    def files(
        self,
        project: str,
        message_id: str,
        *,
        offset: int = 0,
        limit: int = PAGE,
        include_text: bool = True,
    ) -> list[SavedFile]:
        """A bounded page of files saved behind a tool result's sample."""
        if offset < 0 or not 1 <= limit <= PAGE:
            raise ControlError(INVALID_REQUEST, "invalid saved-file page")
        query = (
            "SELECT path,size,text,left_out,artifact_id,revision FROM archive_docs "
            "WHERE project=? AND message_id=? AND path IS NOT NULL "
            "ORDER BY doc LIMIT ? OFFSET ?"
            if include_text
            else "SELECT path,size,NULL,left_out,artifact_id,revision FROM archive_docs "
            "WHERE project=? AND message_id=? AND path IS NOT NULL "
            "ORDER BY doc LIMIT ? OFFSET ?"
        )
        with self.control.read() as tx:
            rows = tx.sql.execute(
                query,
                (project, message_id, limit, offset),
            ).fetchall()
        return [SavedFile(*row) for row in rows]

    def file(self, project: str, message_id: str, path: str) -> SavedFile | None:
        """One saved file, without loading any sibling file's text."""
        with self.control.read() as tx:
            row = tx.sql.execute(
                "SELECT path,size,text,left_out,artifact_id,revision FROM archive_docs "
                "WHERE project=? AND message_id=? AND path=? LIMIT 1",
                (project, message_id, path),
            ).fetchone()
        return SavedFile(*row) if row is not None else None

    def search(
        self,
        project: str,
        query: str,
        *,
        session: str | None = None,
        run: str | None = None,
        runs: Sequence[str] | None = None,
        start: int | None = None,
        end: int | None = None,
        kind: str | None = None,
        limit: int = 10,
    ) -> Found:
        """The best hits for ``query`` among the project's messages and saved files, in
        ``session`` and ``run`` if given (CM-33): the texts that hold every word and
        quoted phrase, ranked by BM25, those that also hold the whole query, case aside,
        first; then the texts that hold the whole query inside longer words, such as
        part of a hash, newest first; and, when those are fewer than ``limit``, the texts
        that hold any of its words, by BM25."""
        terms, exact, needles = _query(query)
        if not terms and exact is None:
            raise ControlError(
                INVALID_REQUEST, "give a word, a quoted phrase or at least 3 characters"
            )
        where, args = _scope(project, session, run, start, end, kind, runs)
        ranked: list[tuple[int, str, float | None]] = []
        matched: dict[str, int] = {}
        reader = self.control.read if _OCTET_LENGTH else self.control.isolated_read
        with reader() as tx:
            db = tx.sql
            try:
                if terms:
                    scored = _ranked(db, " ".join(terms), where, args)
                    held: set[int] = set()
                    if exact is not None:
                        held = {
                            doc
                            for (doc,) in db.execute(
                                "SELECT rowid FROM archive_trigrams WHERE archive_trigrams "
                                "MATCH ? AND rowid IN (SELECT value FROM json_each(?))",
                                (exact, json.dumps([doc for doc, _ in scored])),
                            )
                        }
                    ranked += [(doc, "query", score) for doc, score in scored if doc in held]
                    ranked += [(doc, "words", score) for doc, score in scored if doc not in held]
                    matched["all_words"] = _count(db, "archive_words", " ".join(terms), where, args)
                if exact is not None:
                    seen = {doc for doc, _, _ in ranked}
                    inside = db.execute(
                        "SELECT d.doc FROM archive_trigrams "  # noqa: S608 - its own names
                        + _JOINED.format("archive_trigrams")
                        + f"{where} ORDER BY d.doc DESC LIMIT ?",
                        (exact, *args, CANDIDATES),
                    ).fetchall()
                    ranked += [(doc, "substring", None) for (doc,) in inside if doc not in seen]
                    matched["whole_query"] = _count(db, "archive_trigrams", exact, where, args)
                if len(terms) > 1 and len(ranked) < limit:
                    seen = {doc for doc, _, _ in ranked}
                    some = _ranked(db, " OR ".join(terms), where, args)
                    ranked += [(doc, "any word", score) for doc, score in some if doc not in seen]
                    matched["any_word"] = _count(
                        db, "archive_words", " OR ".join(terms), where, args
                    )
            except sqlite3.OperationalError as error:
                raise ControlError(
                    INVALID_REQUEST, f"the query cannot be searched ({error})"
                ) from None
            hits = [_hit(db, doc, how, score, needles) for doc, how, score in ranked[:limit]]
        return Found(hits, matched)

    def holding(
        self,
        project: str,
        texts: Sequence[str],
        *,
        beside: Mapping[str, Sequence[str]] = {},
        kinds: Sequence[str],
        tools: Set[str] | None = None,
        without: Set[str] = frozenset(),
        limit: int = CANDIDATES,
    ) -> list[Held]:
        """The project's indexed texts that hold one of ``texts``, or both a key of
        ``beside`` and one of its texts, each of at least 3 characters, in messages of
        ``kinds``: the oldest first, at most ``limit`` of them and never more than
        ``CANDIDATES``. Of tools' results, those of ``tools`` alone, when given, and none of
        the tools ``without`` names. The trigram index finds a substring wherever it is, so
        a text may hold it inside a longer one (``2023/148`` inside ``2023/1487``): ``held``
        reads the text, which tells."""
        wanted = [_phrase(text) for text in texts]
        for other, those in beside.items():
            wanted.append(f"({_phrase(other)} AND ({' OR '.join(map(_phrase, those))}))")
        if not wanted:
            raise ControlError(INVALID_REQUEST, "a substring search needs a text")
        named = "SELECT value FROM json_each(?)"
        among = f"m.source IN ({named}) AND " if tools is not None else ""
        with self.control.read() as tx:
            rows = tx.sql.execute(
                "SELECT d.doc, d.message_id, m.session, m.position, m.run, m.kind, m.source, "
                "m.created "
                "FROM archive_trigrams "
                + _JOINED.format("archive_trigrams")
                + f"m.project = ? AND m.kind IN ({named}) AND (m.kind != 'tool_result' OR "
                f"{among}coalesce(m.source, '') NOT IN ({named})) "
                # The index's own order: a text that many hold ends the search early.
                "ORDER BY archive_trigrams.rowid LIMIT ?",
                (
                    " OR ".join(wanted),
                    project,
                    json.dumps(list(kinds)),
                    *((json.dumps(sorted(tools)),) if tools is not None else ()),
                    json.dumps(sorted(without)),
                    max(1, min(limit, CANDIDATES)),
                ),
            ).fetchall()
        return [Held(*row) for row in rows]

    def held(self, found: Held) -> Entry:
        """A text ``holding`` found, as an entry: the message's content and calls, without
        the model's payloads beside them, or the saved file's text as the content."""
        with self.control.read() as tx:
            role, content, calls = tx.sql.execute(
                "SELECT m.role, CASE WHEN d.path IS NULL THEN m.content ELSE d.text END, "
                "CASE WHEN d.path IS NULL THEN m.tool_calls END FROM archive_docs d "
                "JOIN archive_messages m ON m.project = d.project "
                "AND m.message_id = d.message_id WHERE d.doc = ?",
                (found.doc,),
            ).fetchone()
        return Entry(
            role,
            found.kind,
            content,
            source=found.source,
            tool_calls=tuple(json.loads(calls or "[]")),
        )

    def coverage(
        self,
        project: str,
        *,
        session: str | None = None,
        run: str | None = None,
        runs: Sequence[str] | None = None,
    ) -> Json:
        """What the indexes cover in a scope (CM-7): its messages and their positions, the
        saved files indexed and those left out with why, and the runs whose messages the
        archive lacks, having run before it existed."""
        where, args = _scope(project, session, run, None, None, None, runs)
        docs = (
            "FROM archive_docs d JOIN archive_messages m ON m.project = d.project "
            f"AND m.message_id = d.message_id WHERE {where} AND d.path IS NOT NULL"
        )
        with self.control.read() as tx:
            db = tx.sql
            count, first, last = db.execute(
                "SELECT count(*), min(position), max(position) "  # noqa: S608
                f"FROM archive_messages m WHERE {where}",
                args,
            ).fetchone()
            indexed, left = db.execute(
                "SELECT count(*) FILTER (WHERE d.left_out IS NULL), "
                f"count(*) FILTER (WHERE d.left_out IS NOT NULL) {docs}",
                args,
            ).fetchone()
            shown = db.execute(
                f"SELECT d.message_id, d.path, d.left_out {docs} "
                "AND d.left_out IS NOT NULL ORDER BY d.doc DESC LIMIT 10",
                args,
            ).fetchall()
            earlier = 0
            if run is None and runs is None:
                (earlier,) = db.execute(
                    "SELECT count(*) FROM runs r WHERE r.project_id = ? AND (? IS NULL OR "
                    "r.session_id = ?) AND NOT EXISTS (SELECT 1 FROM archive_messages a "
                    "WHERE a.project = r.project_id AND a.session = r.session_id "
                    "AND a.run = r.name)",
                    (project, session, session),
                ).fetchone()
        found: Json = {"messages": count, "files_indexed": indexed}
        if session is not None and count:
            found["positions"] = [first, last]
        if left:
            found["files_left_out"] = left
            found["left_out"] = [
                {"message_id": message, "path": path, "reason": reason}
                for message, path, reason in shown
            ]
        if earlier:
            found["runs_not_archived"] = earlier
        return found


def _scope(
    project: str,
    session: str | None,
    run: str | None,
    start: int | None,
    end: int | None,
    kind: str | None,
    runs: Sequence[str] | None = None,
) -> tuple[str, list[object]]:
    if run is not None and runs is not None:
        raise ValueError("choose one run scope")
    clauses, args = ["m.project = ?"], [cast(object, project)]
    for clause, value in (
        ("m.session = ?", session),
        ("m.run = ?", run),
        ("m.position >= ?", start),
        ("m.position <= ?", end),
        ("m.kind = ?", kind),
    ):
        if value is not None:
            clauses.append(clause)
            args.append(value)
    if runs is not None:
        clauses.append("m.run IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(runs))
    return " AND ".join(clauses), args


def _query(query: str) -> tuple[list[str], str | None, list[str]]:
    """``query``'s words and quoted phrases as FTS5 strings; the whole query, quotes
    aside, as one for the trigram index, when it has at least 3 characters; and the
    texts a snippet centers on, the whole query first."""
    found = [
        " ".join((phrase or word).split())
        for phrase, word in cast(list[tuple[str, str]], _TERM.findall(query))
    ]
    found = [term for term in found if any(c.isalnum() for c in term)]
    whole = " ".join(query.replace('"', " ").split())
    exact = f'"{whole}"' if len(whole) >= 3 else None
    return ['"' + term.replace('"', '""') + '"' for term in found], exact, [whole, *found]


def _phrase(text: str) -> str:
    """``text`` as an FTS5 string for the trigram index."""
    text = " ".join(text.split())
    if len(text) < 3:
        raise ControlError(INVALID_REQUEST, "a substring search needs 3 characters")
    return '"' + text.replace('"', '""') + '"'


def _ranked(
    db: sqlite3.Connection, match: str, where: str, args: list[object]
) -> list[tuple[int, float]]:
    """The scope's best texts by words for an FTS5 ``match``, by BM25."""
    return db.execute(
        "SELECT d.doc, -bm25(archive_words) FROM archive_words "  # noqa: S608 - its own
        + _JOINED.format("archive_words")
        + f"{where} ORDER BY bm25(archive_words) LIMIT ?",
        (match, *args, CANDIDATES),
    ).fetchall()


def _count(db: sqlite3.Connection, table: str, match: str, where: str, args: list[object]) -> int:
    (found,) = db.execute(
        f"SELECT count(*) FROM (SELECT d.doc FROM {table} "  # noqa: S608 - its own names
        + _JOINED.format(table)
        + f"{where} LIMIT ?)",
        (match, *args, COUNTED),
    ).fetchone()
    return found


def _hit(
    db: sqlite3.Connection, doc: int, match: str, score: float | None, needles: Sequence[str]
) -> Hit:
    project, message_id, path, text = db.execute(
        "SELECT project, message_id, path, text FROM archive_docs WHERE doc = ?", (doc,)
    ).fetchone()
    size = _payload_size(db, project, message_id)
    if size is None:
        raise ControlError(NOT_FOUND, "search hit's immutable message disappeared")
    if size > METADATA_BYTES:
        row = db.execute(
            "SELECT session,position,run,parent,created,role,kind,source,call_id,model,"
            "purpose FROM archive_messages WHERE project=? AND message_id=?",
            (project, message_id),
        ).fetchone()
        if row is None:
            raise ControlError(NOT_FOUND, "search hit's immutable message disappeared")
        session, position, run, parent, created, role, kind, source, call_id, model, purpose = row
        metadata = Archived(
            project,
            message_id,
            session,
            position,
            run,
            parent,
            created,
            Entry(role, kind, None, source=source, call_id=call_id, model=model, purpose=purpose),
        )
        snippet = (
            _snippet(text, needles)
            if path is not None and text is not None
            else "Large indexed message; read by ID with history_read byte pages."
        )
        return Hit(metadata, path, match, None if score is None else round(score, 3), snippet)
    row = db.execute(
        f"SELECT {_COLUMNS} FROM archive_messages "  # noqa: S608 - its own names
        "WHERE project = ? AND message_id = ?",
        (project, message_id),
    ).fetchone()
    message = _archived(row)
    found = message.entry.text if path is None else text or ""
    rounded = None if score is None else round(score, 3)
    snippet = _snippet(found, needles)
    # Search returns metadata plus a bounded snippet, never each hit's original body.
    from dataclasses import replace  # payload evidence remains in its immutable archive row

    metadata = replace(
        message,
        entry=replace(
            message.entry,
            content=None,
            native=None,
            native_format=None,
            tool_calls=(),
            adapter_state=None,
        ),
    )
    return Hit(metadata, path, match, rounded, snippet)


def _snippet(text: str, needles: Sequence[str]) -> str:
    """About ``SNIPPET`` characters of ``text`` around the first needle it holds."""
    folded, at = text.lower(), 0
    for needle in needles:
        if (found := folded.find(needle.lower())) >= 0:
            at = found
            break
    start = max(0, min(at - SNIPPET // 4, len(text) - SNIPPET))
    part = text[start : start + SNIPPET]
    return ("\u2026" if start else "") + part + ("\u2026" if start + SNIPPET < len(text) else "")


def _document(
    db: sqlite3.Connection,
    project: str,
    message_id: str,
    text: str | None,
    *,
    path: str | None = None,
    size: int | None = None,
    left: str | None = None,
    artifact: str | None = None,
    revision: int | None = None,
) -> None:
    """One text the indexes cover: a message's, whose text stays in its row, or a saved
    file's, kept here with its artifact revision; or a file left out, with why, which
    they do not cover."""
    doc = db.execute(
        "INSERT INTO archive_docs (project, message_id, path, size, text, left_out, "
        "artifact_id, revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            project,
            message_id,
            path,
            size,
            text if path is not None else None,
            left,
            artifact,
            revision,
        ),
    ).lastrowid
    if text is not None:
        for table in _INDEXES:
            db.execute(
                f"INSERT INTO {table} (rowid, body) VALUES (?, ?)",  # noqa: S608 - its own
                (doc, text),
            )


def _read(
    db: sqlite3.Connection, project: str, session: str, message_id: str, tool: str, read: Read
) -> None:
    """Keep one read. A web page's continuation names its document, which the fetch that
    began it named: it counts for that page."""
    kind, source, label = read.kind, read.source, read.label
    if kind == "web" and source.startswith("document:"):
        found = db.execute(
            "SELECT source, label FROM source_reads WHERE project = ? AND session = ? AND "
            "kind = 'web' AND source NOT LIKE 'document:%' AND "
            "json_extract(detail, '$.document') = ? ORDER BY rowid DESC LIMIT 1",
            (project, session, source.removeprefix("document:")),
        ).fetchone()
        if found is not None:
            source, label = found
    db.execute(
        "INSERT INTO source_reads (project, session, message_id, tool, kind, source, label, "
        "extent, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (project, session, message_id, (tool or "unknown")[:256], kind, source[:1024],
         label[:4096] if label else None, read.extent, encoded(read)),
    )  # fmt: skip


def _row(archived: Archived) -> tuple[object, ...]:
    entry = archived.entry
    encoded: dict[str, object] = {
        "refs": json.dumps(list(entry.refs)),
        "tool_calls": json.dumps(list(entry.tool_calls)) if entry.tool_calls else None,
        "files": json.dumps(entry.files) if entry.files is not None else None,
        "adapter_state": (
            json.dumps(entry.adapter_state) if entry.adapter_state is not None else None
        ),
    }
    return (
        *(getattr(archived, name) for name in _PLACE),
        *(encoded[name] if name in encoded else getattr(entry, name) for name in _FIELDS),
    )


def _archived(row: Sequence[Any]) -> Archived:
    fields = dict(zip(_FIELDS, row[len(_PLACE) :], strict=True))
    fields["refs"] = tuple(json.loads(fields["refs"]))
    fields["tool_calls"] = tuple(json.loads(fields["tool_calls"] or "[]"))
    fields["files"] = json.loads(fields["files"]) if fields["files"] is not None else None
    state = fields["adapter_state"]
    fields["adapter_state"] = json.loads(state) if state is not None else None
    return Archived(*row[: len(_PLACE)], entry=Entry(**fields))
