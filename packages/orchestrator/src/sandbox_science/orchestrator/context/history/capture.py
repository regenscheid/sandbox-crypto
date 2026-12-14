# SPDX-License-Identifier: MIT
"""Capture the actual adapter-input conversation, never reconstructed provider state.

Prompt pins and view labels are observations from the harness. They do not grant
access or become model text. CAS bodies are shared across dispatches within a project.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Generator, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Final, Literal

from pydantic import Field, model_validator

from sandbox_science.contracts import Contract
from sandbox_science.contracts.model import Sha256
from sandbox_science.orchestrator.model import AssistantMessage, Message, ToolSpec
from sandbox_science.orchestrator.prompts import PromptPins, schema_json

MAX_CAPTURE_BYTES = 8 * 1024 * 1024
UNHELD: Final = (
    "A captured part names a body the host does not hold; model dispatch proceeds "
    "without a text capture."
)
"""A capture saved without its parts: one named a body by a digest nothing stored."""
_QUERIED: Final = 500
"""The digests one query looks up, well under SQLite's limit on bound parameters."""
_SIZED: Final = {"parts": {"__all__": {"sha256"}}}
"""What a capture's size leaves out: each part's digest, which a part carried whole has
none of, so that the bound is the same for a part whatever form it travels in."""

_PINS: ContextVar[PromptPins | None] = ContextVar("capture_prompt_pins", default=None)


class Origin(Contract):
    kind: str = Field(max_length=64)
    message: str | None = Field(default=None, max_length=128)
    position: int | None = Field(default=None, ge=0)


class ContextMessage(dict[str, object]):
    """An ordinary visible message with harness provenance outside its JSON keys."""

    def __init__(self, message: Message, origin: Origin) -> None:
        super().__init__(message)
        self.origin = origin


@contextmanager
def prompt_pins(pins: PromptPins | None) -> Generator[None]:
    token = _PINS.set(pins)
    try:
        yield
    finally:
        _PINS.reset(token)


class CapturedPart(Contract):
    kind: str = Field(max_length=64)
    role: str = Field(max_length=32)
    format: Literal["text", "json"] = "json"
    text: str
    origin: Origin | None = None
    section: str | None = Field(default=None, max_length=128)
    version: str | None = Field(default=None, max_length=128)
    native_omitted: bool = False
    sha256: Sha256 | None = None
    """In place of ``text``, which is then empty, the SHA-256 of the text of a part an
    earlier admitted request of the attempt carried whole: the host keeps every part's
    text by its digest (``save``), so a request sends each part's text once."""

    @model_validator(mode="after")
    def named(self) -> CapturedPart:
        if self.sha256 is not None and self.text:
            raise ValueError("a part named by its digest carries no text")
        return self


class CapturedRequest(Contract):
    parts: tuple[CapturedPart, ...] = Field(default=(), max_length=65536)
    omitted: str | None = Field(default=None, max_length=256)

    @model_validator(mode="after")
    def bounded(self) -> CapturedRequest:
        if self.omitted is not None and self.parts:
            raise ValueError("an omitted capture cannot contain partial request text")
        if len(self.model_dump_json(exclude=_SIZED).encode()) > MAX_CAPTURE_BYTES:
            raise ValueError("serialized capture exceeds 8 MiB")
        return self


@dataclass(frozen=True, slots=True)
class _Part:
    """One part of a request's capture, made once: whole, named by its text's digest
    alone, the digest, and its serialized size as the capture's bound counts it."""

    whole: CapturedPart
    named: CapturedPart
    sha256: str
    size: int

    @classmethod
    def of(cls, part: CapturedPart) -> _Part:
        digest = hashlib.sha256(part.text.encode("utf-8")).hexdigest()
        return cls(
            part,
            part.model_copy(update={"text": "", "sha256": digest}),
            digest,
            len(part.model_dump_json(exclude={"sha256"}).encode()),
        )


class Parts:
    """The capture's parts of each message of a stored history's last request, by the
    message and what else they are made from: a stored message never changes, so its
    parts are made once, and the next request, which sends the same messages and those
    added since, reuses them (``AgentContext.complete``). Only the last request's are
    kept, which holds them to the view's size."""

    def __init__(self) -> None:
        self._kept: dict[int, tuple[tuple[object, ...], tuple[_Part, ...]]] = {}
        self._used: dict[int, tuple[tuple[object, ...], tuple[_Part, ...]]] = {}

    def of(
        self, key: tuple[object, ...], make: Callable[[], tuple[_Part, ...]]
    ) -> tuple[_Part, ...]:
        """The parts of ``key``'s first object, made from the objects of ``key`` (kept,
        so their identities stay theirs), unless the last request made them already."""
        found = self._kept.get(id(key[0]))
        if (
            found is None
            or len(found[0]) != len(key)
            or any(kept is not given for kept, given in zip(found[0], key, strict=True))
        ):
            found = (key, make())
        self._used[id(key[0])] = found
        return found[1]

    def done(self) -> None:
        """The request is captured: its parts are kept for the next, and only they."""
        self._kept, self._used = self._used, {}


_PARTS: ContextVar[Parts | None] = ContextVar("capture_parts", default=None)


@contextmanager
def reusing(parts: Parts | None) -> Generator[None]:
    """Requests made within capture their messages through ``parts``: a stored history's
    owner passes its own, which only it uses."""
    token = _PARTS.set(parts)
    try:
        yield
    finally:
        _PARTS.reset(token)


def _sections(message: Message, pins: PromptPins | None) -> list[CapturedPart] | None:
    """The system message as its pinned sections, when the byte boundaries AND every
    digest match it; otherwise ``None``."""
    content = message.get("content")
    if message.get("role") != "system" or not isinstance(content, str) or not pins:
        return None
    sections: list[CapturedPart] = []
    raw, start = content.encode("utf-8"), 0
    for pin in pins.sections:
        end = start + pin.bytes
        section = raw[start:end]
        if hashlib.sha256(section).hexdigest() != pin.sha256 or (
            end < len(raw) and raw[end : end + 2] != b"\n\n"
        ):
            break
        sections.append(
            CapturedPart(
                kind="system_section",
                role="system",
                format="text",
                text=section.decode("utf-8"),
                section=pin.id,
                version=pin.version,
            )
        )
        start = end + 2
    if (
        len(sections) == len(pins.sections)
        and start == len(raw) + 2
        and set(message) == {"role", "content"}
    ):
        return sections
    return None


def _message_parts(number: int, message: Message, pins: PromptPins | None) -> tuple[_Part, ...]:
    sections = _sections(message, pins) if number == 0 else None
    if sections is not None:
        return tuple(_Part.of(section) for section in sections)
    part = CapturedPart(
        kind=message.origin.kind if isinstance(message, ContextMessage) else "message",
        role=str(message.get("role", "unknown")),
        text=json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
        origin=message.origin if isinstance(message, ContextMessage) else None,
        native_omitted=isinstance(message, AssistantMessage) and message.native is not None,
    )
    return (_Part.of(part),)


def _tool_parts(tools: Sequence[ToolSpec]) -> tuple[_Part, ...]:
    text = schema_json(tools).decode()
    return (_Part.of(CapturedPart(kind="tool_schemas", role="tools", text=text)),)


def request(
    messages: Sequence[Message],
    tools: Sequence[ToolSpec],
    *,
    carried: AbstractSet[str] = frozenset(),
) -> CapturedRequest:
    """Freeze precisely the visible messages and offered schemas before dispatch.

    System sections are split only when the byte boundaries AND every digest match
    the actual system message. Otherwise its complete JSON is kept without attribution.
    A part whose text's digest is in ``carried``, as an earlier admitted request of the
    attempt carried it whole, is named by its digest alone (``CapturedPart.sha256``).
    """
    pins, reused = _PINS.get(), _PARTS.get()
    made: list[_Part] = []
    for number, message in enumerate(messages):
        parts = partial(_message_parts, number, message, pins)
        if reused is None:
            made.extend(parts())
        else:
            made.extend(reused.of((message, pins) if number == 0 else (message,), parts))
    schemas = partial(_tool_parts, tools)
    made.extend(schemas() if reused is None else reused.of((tools,), schemas))
    if reused is not None:
        reused.done()
    # The diagnostic must not prevent a valid model dispatch, nor exceed the
    # confined channel's 24-MiB frame once JSON strings are escaped again.
    size = 32 + sum(part.size + 1 for part in made)
    if size > MAX_CAPTURE_BYTES - 1024 or len(made) > 65536:
        return CapturedRequest(
            omitted="Visible request exceeds the 8 MiB serialized diagnostic capture limit; "
            "model dispatch proceeds without a text capture."
        )
    return CapturedRequest(
        parts=tuple(part.named if part.sha256 in carried else part.whole for part in made)
    )


def carried(value: CapturedRequest) -> set[str]:
    """The digests of the parts ``value`` carries whole: once its intent is admitted, the
    host holds their text, and the attempt's later requests name them by digest."""
    return {
        hashlib.sha256(part.text.encode("utf-8")).hexdigest()
        for part in value.parts
        if part.sha256 is None
    }


def save(
    db: sqlite3.Connection, scope: tuple[str, str, str], identity: str, value: CapturedRequest
) -> None:
    """Join the admitted intent's transaction: no capture can outlive a refused intent.

    A part named by its digest is the body this project's captures already hold under
    it; if one names a body none holds, the capture is kept without parts (``UNHELD``)
    and the dispatch goes on, as for a capture too large to keep. The bodies a capture
    carries whole are kept either way, as its sender counts on (``carried``)."""
    project, session, run = scope
    digested = [
        (part, part.sha256 or hashlib.sha256(part.text.encode("utf-8")).hexdigest())
        for part in value.parts
    ]
    for part, digest in digested:
        if part.sha256 is None:
            db.execute(
                "INSERT OR IGNORE INTO context_bodies VALUES (?,?,?,?)",
                (project, digest, part.text, len(part.text.encode("utf-8"))),
            )
    named = sorted({digest for part, digest in digested if part.sha256 is not None})
    held = 0
    for start in range(0, len(named), _QUERIED):
        chunk = named[start : start + _QUERIED]
        held += db.execute(
            f"SELECT count(*) FROM context_bodies WHERE project=? AND sha256 IN "  # noqa: S608
            f"({','.join('?' * len(chunk))})",
            (project, *chunk),
        ).fetchone()[0]
    omitted = value.omitted
    if held != len(named):
        digested, omitted = [], UNHELD
    db.execute(
        "INSERT INTO context_captures VALUES(?,?,?,?,?)",
        (project, session, run, identity, omitted),
    )
    for ordinal, (part, digest) in enumerate(digested):
        db.execute(
            "INSERT INTO context_parts VALUES (?,?,?,?,?,?,?)",
            (
                project,
                session,
                run,
                identity,
                ordinal,
                digest,
                part.model_dump_json(exclude={"text", "sha256"}),
            ),
        )
