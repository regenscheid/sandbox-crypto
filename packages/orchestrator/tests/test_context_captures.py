# SPDX-License-Identifier: MIT
"""Actual dispatch evidence survives failure without duplicating repeated bodies."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from typing import Any

import pytest
from pydantic import JsonValue

from sandbox_science.orchestrator.confinement.paid import PaidModel
from sandbox_science.orchestrator.confinement.transport import Capability, Channel, TransportError
from sandbox_science.orchestrator.confinement.wire import ModelIntent, WireMessage
from sandbox_science.orchestrator.context.history.capture import (
    UNHELD,
    CapturedPart,
    CapturedRequest,
    ContextMessage,
    Origin,
    carried,
    prompt_pins,
    request,
)
from sandbox_science.orchestrator.context.history.captured import CapturedContexts
from sandbox_science.orchestrator.continuity.models import IntentModel, ModelIntents
from sandbox_science.orchestrator.continuity.records import WorkRecords
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.model import (
    AssistantMessage,
    GatewayBudgetError,
    Message,
    ModelTurn,
    ScriptedModel,
    ToolSpec,
)
from sandbox_science.orchestrator.prompts import Section, assemble

from .test_tool_journal import RUN
from .test_tool_journal import projects as projects


async def test_capture_precedes_dispatch_and_survives_model_failure_and_reopen(projects):
    owner = WorkRecords(projects.control).admit("p", "s", RUN)
    contexts = CapturedContexts(projects.control)
    messages = [{"role": "user", "content": "Original \u03b1 reference 937"}]

    class Fails:
        async def complete(
            self, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> ModelTurn:
            calls = contexts.calls("p", "s", RUN).calls
            assert len(calls) == 1
            assert calls[0].captured
            part = contexts.text("p", "s", RUN, calls[0].identity, 0)
            assert json.loads(part.text) == messages[0]
            raise RuntimeError("synthetic failure after dispatch admission")

    with pytest.raises(RuntimeError, match="synthetic failure"):
        await IntentModel(Fails(), ModelIntents(projects.control), owner, "fixture").complete(
            messages, []
        )
    projects.control.close()
    call = contexts.calls("p", "s", RUN).calls[0]
    assert contexts.text("p", "s", RUN, call.identity, 0).text == json.dumps(
        messages[0], ensure_ascii=False, separators=(",", ":")
    )
    assert ModelIntents(projects.control).pending("p", "s", RUN) == (call.identity,)


async def test_exact_system_sections_view_origins_and_tools_are_ordered_and_reused(projects):
    sections = [Section("system", "v1", "system \u03b1"), Section("skills", "v2", "skills body")]
    tools = [ToolSpec("example", "description", {"type": "object"})]
    system, pins = assemble("main", sections, tools)
    folded = ContextMessage({"role": "user", "content": "fold summary"}, Origin(kind="fold_region"))
    stubbed = ContextMessage(
        {"role": "tool", "content": "stub"}, Origin(kind="stub", message="msg-123", position=3)
    )
    wire = WireMessage.of(stubbed)
    decoded = wire.message()
    assert isinstance(decoded, ContextMessage)
    assert decoded.origin == stubbed.origin
    native = AssistantMessage("Visible", native=b"opaque-provider-payload")
    messages = [{"role": "system", "content": system}, folded, stubbed, native]
    owner = WorkRecords(projects.control).admit("p", "s", RUN)
    model = IntentModel(
        ScriptedModel([ModelTurn("one"), ModelTurn("two")]),
        ModelIntents(projects.control),
        owner,
        "fixture",
    )
    with prompt_pins(pins):
        one = await model.complete(messages, tools)
        two = await model.complete(messages, tools)
    assert one.intent_id is not None
    assert two.intent_id is not None
    contexts = CapturedContexts(projects.control)
    parts = contexts.parts("p", "s", RUN, one.intent_id).parts
    assert [part.section or part.kind for part in parts] == [
        "system",
        "skills",
        "fold_region",
        "stub",
        "message",
        "tool_schemas",
    ]
    assert parts[3].origin == stubbed.origin
    assert parts[4].native_omitted
    assert [part.sha256 for part in parts] == [
        part.sha256 for part in contexts.parts("p", "s", RUN, two.intent_id).parts
    ]
    with projects.control.read() as tx:
        assert tx.sql.execute("SELECT count(*) FROM context_bodies").fetchone() == (6,)
        assert tx.sql.execute("SELECT count(*) FROM context_parts").fetchone() == (12,)
    assert "opaque-provider" not in contexts.text("p", "s", RUN, one.intent_id, 4).text
    with prompt_pins(pins):
        changed = request([{"role": "system", "content": system + "changed"}], tools)
    assert changed.parts[0].kind == "message"
    assert changed.parts[0].section is None


async def test_confined_paid_model_submits_capture_before_contacting_model():
    seen: list[ModelIntent] = []

    async def host_handle(kind: Capability, value: JsonValue) -> JsonValue:
        assert kind == Capability.MODEL_INTENT
        item = ModelIntent.model_validate(value)
        assert item.captured is not None
        seen.append(item)
        return {"identity": "model-fixture"}

    async def runtime_handle(kind: Capability, value: JsonValue) -> JsonValue:
        raise AssertionError("no reverse capability expected")

    class Model:
        async def complete(
            self, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> ModelTurn:
            assert len(seen) == 1
            assert seen[0].captured is not None
            assert json.loads(seen[0].captured.parts[0].text) == messages[0]
            return ModelTurn("Done")

    host = Channel(lambda frame: runtime.receive(frame), host_handle)
    runtime = Channel(lambda frame: host.receive(frame), runtime_handle)
    try:
        result = await PaidModel(
            runtime, Model(), "cap-" + "a" * 48, "fixture", "delegated"
        ).complete([{"role": "user", "content": "child request"}], [])
    finally:
        await host.close()
        await runtime.close()
    assert result.intent_id == "model-fixture"
    assert seen[0].role == "delegated"


def test_capture_is_immutable_and_refused_owner_leaves_no_capture(projects):
    works = WorkRecords(projects.control)
    owner = works.admit("p", "s", RUN)
    intents = ModelIntents(projects.control)
    captured = request([{"role": "user", "content": "a" * 40000}], [])
    identity = intents.begin(owner, kind="main", alias="fixture", captured=captured)
    with pytest.raises(sqlite3.IntegrityError), projects.control.write() as tx:
        tx.sql.execute("UPDATE context_bodies SET text='changed'")
    contexts = CapturedContexts(projects.control)
    first = contexts.text("p", "s", RUN, identity, 0)
    assert first.next_offset is not None
    second = contexts.text("p", "s", RUN, identity, 0, offset=first.next_offset)
    assert len(first.text) == len(second.text) == 16384
    assert first.sha256 == second.sha256
    assert contexts.parts("p", "other", RUN, identity).parts == ()
    assert contexts.calls("p", "other", RUN).calls == ()
    works.interrupt("p", "s", RUN)
    with pytest.raises(ControlError):
        intents.begin(owner, kind="main", alias="fixture", captured=request([], []))
    assert len(contexts.calls("p", "s", RUN).calls) == 1


def test_captured_text_chunks_preserve_unicode_and_nul_and_refuse_middle_byte(projects):
    from sandbox_science.orchestrator.documents import DocumentError

    owner = WorkRecords(projects.control).admit("p", "s", RUN)
    original = "\u03b1" * 10000 + "\x00tail"
    system, pins = assemble("main", [Section("system", "v1", original)], [])
    with prompt_pins(pins):
        captured = request([{"role": "system", "content": system}], [])
    identity = ModelIntents(projects.control).begin(
        owner, kind="main", alias="fixture", captured=captured
    )
    reader = CapturedContexts(projects.control)
    first = reader.text("p", "s", RUN, identity, 0, limit=16383)
    assert first.next_offset is not None
    second = reader.text("p", "s", RUN, identity, 0, offset=first.next_offset)
    assert first.text + second.text == original
    assert first.next_offset == 16382
    assert second.next_offset is None
    assert second.total == len(original.encode())
    with pytest.raises(DocumentError):
        reader.text("p", "s", RUN, identity, 0, offset=1)


@pytest.mark.parametrize("text", ["x" * (9 * 1024 * 1024), "\x00" * (2 * 1024 * 1024)])
async def test_oversized_diagnostic_does_not_stop_a_valid_dispatch(projects, text):
    owner = WorkRecords(projects.control).admit("p", "s", RUN)
    messages = [{"role": "user", "content": text}]
    model = ScriptedModel([ModelTurn("Still dispatched")])
    reply = await IntentModel(model, ModelIntents(projects.control), owner, "fixture").complete(
        messages, []
    )
    assert reply.text == "Still dispatched"
    contexts = CapturedContexts(projects.control)
    call = contexts.calls("p", "s", RUN).calls[0]
    assert not call.captured
    assert call.omitted is not None
    assert "8 MiB" in call.omitted
    assert contexts.parts("p", "s", RUN, call.identity).parts == ()
    projects.control.close()
    assert contexts.calls("p", "s", RUN).calls[0].omitted == call.omitted


def test_too_small_unicode_chunk_is_refused_instead_of_stalling_cursor(projects):
    from sandbox_science.orchestrator.context.history.capture import CapturedPart, CapturedRequest
    from sandbox_science.orchestrator.documents import DocumentError

    owner = WorkRecords(projects.control).admit("p", "s", RUN)
    value = CapturedRequest(
        parts=(CapturedPart(role="system", kind="system_section", text="\u03b1"),)
    )
    identity = ModelIntents(projects.control).begin(
        owner, kind="main", alias="fixture", captured=value
    )
    with pytest.raises(DocumentError, match="too small"):
        CapturedContexts(projects.control).text("p", "s", RUN, identity, 0, limit=1)


def test_large_capture_pages_do_not_materialize_the_full_sqlite_value(projects, monkeypatch):
    from sandbox_science.orchestrator.context.history.capture import CapturedPart, CapturedRequest

    original = "x" * (2 * 1024 * 1024) + "tail-witness"
    owner = WorkRecords(projects.control).admit("p", "s", RUN)
    identity = ModelIntents(projects.control).begin(
        owner,
        kind="main",
        alias="fixture",
        captured=CapturedRequest(parts=(CapturedPart(role="user", kind="message", text=original),)),
    )
    projects.control.close()
    connect = sqlite3.connect

    def bounded_values(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 256 * 1024)
        return db

    monkeypatch.setattr(sqlite3, "connect", bounded_values)
    contexts = CapturedContexts(projects.control)
    first = contexts.text("p", "s", RUN, identity, 0)
    assert first.text == "x" * 16384
    assert first.next_offset == 16384
    tail = contexts.text("p", "s", RUN, identity, 0, offset=2 * 1024 * 1024)
    assert tail.text == "tail-witness"
    assert tail.next_offset is None
    assert tail.total == len(original)
    assert tail.sha256 == first.sha256


def stored(projects, identity: str) -> tuple[object, list[tuple[str, str]]]:
    """A capture as the host keeps it: why it was left out, and each part's digest and
    metadata, in order."""
    with projects.control.read() as tx:
        (omitted,) = tx.sql.execute(
            "SELECT omitted FROM context_captures WHERE identity=?", (identity,)
        ).fetchone()
        parts = tx.sql.execute(
            "SELECT sha256,metadata FROM context_parts WHERE identity=? ORDER BY ordinal",
            (identity,),
        ).fetchall()
    return omitted, [(digest, metadata) for digest, metadata in parts]


async def test_a_part_carried_once_is_named_by_its_digest_and_kept_as_the_same_rows(projects):
    """A request carries each part's text once a run: a later one names the parts an
    earlier admitted one carried whole by their digests, and the host keeps the same
    rows for it as for the request carried whole."""
    owner = WorkRecords(projects.control).admit("p", "s", RUN)
    sent: list[CapturedRequest] = []

    class Seen(ModelIntents):
        def begin(self, *args: Any, captured: CapturedRequest | None = None, **kwargs: Any) -> str:
            assert captured is not None
            sent.append(captured)
            return super().begin(*args, captured=captured, **kwargs)

    intents = Seen(projects.control)
    tools = [ToolSpec("example", "description", {"type": "object"})]
    first = [{"role": "system", "content": "system"}, {"role": "user", "content": "a" * 500}]
    second = [*first, AssistantMessage("an answer"), {"role": "tool", "content": "result"}]
    model = IntentModel(
        ScriptedModel([ModelTurn("one"), ModelTurn("two")]), intents, owner, "fixture"
    )
    await model.complete(first, tools)
    reply = await model.complete(second, tools)
    assert reply.intent_id is not None
    assert [part.sha256 is not None for part in sent[0].parts] == [False] * 3
    assert [(part.sha256 is not None, part.text == "") for part in sent[1].parts] == [
        (True, True), (True, True), (False, False), (False, False), (True, True)
    ]  # fmt: skip
    whole = ModelIntents(projects.control).begin(
        owner, kind="main", alias="fixture", captured=request(second, tools)
    )
    assert stored(projects, reply.intent_id) == stored(projects, whole)
    assert stored(projects, whole)[0] is None


def test_a_part_naming_a_body_no_capture_holds_leaves_the_capture_without_parts(projects):
    """The dispatch is admitted all the same, with the receipt that says why; the bodies
    that capture carried whole are kept, so later captures that name them resolve."""
    owner = WorkRecords(projects.control).admit("p", "s", RUN)
    held = CapturedPart(role="user", kind="message", text="held")
    fresh = CapturedPart(role="user", kind="message", text="fresh")
    unheld = CapturedPart(role="user", kind="message", text="", sha256="0" * 64)
    intents = ModelIntents(projects.control)

    def begin(*parts: CapturedPart) -> str:
        return intents.begin(
            owner, kind="main", alias="fixture", captured=CapturedRequest(parts=parts)
        )

    first = begin(held)
    named = held.model_copy(update={"text": "", "sha256": stored(projects, first)[1][0][0]})
    assert stored(projects, begin(named, unheld, fresh)) == (UNHELD, [])
    renamed = fresh.model_copy(
        update={"text": "", "sha256": next(iter(carried(CapturedRequest(parts=(fresh,)))))}
    )
    assert stored(projects, begin(named, renamed)) == stored(projects, begin(held, fresh))
    with pytest.raises(ValueError, match="carries no text"):
        CapturedPart(role="user", kind="message", text="both", sha256="0" * 64)


async def test_the_runtime_carries_a_part_whole_once_its_intent_is_admitted():
    """The confined model names by digest only the parts an admitted intent carried: an
    intent the host refused carried nothing, and the next carries its parts whole."""
    seen: list[ModelIntent] = []
    refuse = [False, True, False]

    async def host_handle(kind: Capability, value: JsonValue) -> JsonValue:
        item = ModelIntent.model_validate(value)
        assert item.captured is not None
        seen.append(item)
        if refuse[len(seen) - 1]:
            raise TransportError("denied", "model_budget: the fixture's limit")
        return {"identity": f"model-fixture{len(seen)}"}

    async def runtime_handle(kind: Capability, value: JsonValue) -> JsonValue:
        raise AssertionError("no reverse capability expected")

    host = Channel(lambda frame: runtime.receive(frame), host_handle)
    runtime = Channel(lambda frame: host.receive(frame), runtime_handle)
    model = PaidModel(
        runtime, ScriptedModel([ModelTurn("Done")] * 2), "cap-" + "a" * 48, "fixture", "main"
    )
    one = [{"role": "user", "content": "first"}]
    two = [*one, {"role": "user", "content": "second"}]
    try:
        await model.complete(one, [])
        with pytest.raises(GatewayBudgetError):
            await model.complete(two, [])
        await model.complete(two, [])
    finally:
        await host.close()
        await runtime.close()

    def named(item: ModelIntent) -> list[bool]:
        assert item.captured is not None
        return [part.sha256 is not None for part in item.captured.parts]

    assert [named(item) for item in seen] == [
        [False, False], [True, False, True], [True, False, True]
    ]  # fmt: skip
