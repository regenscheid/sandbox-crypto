# SPDX-License-Identifier: MIT
"""Long confined runs: the overhead savings leave every model request and its stored
capture as they were, and the platform's own time before a call stays bounded at a long
transcript and flat over a long run of realistic answers."""

from __future__ import annotations

import json
import re
import statistics
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Final, cast
from unittest.mock import ANY

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from pydantic import JsonValue

from sandbox_science.orchestrator.confinement import host as host_module
from sandbox_science.orchestrator.confinement import runtime_loop
from sandbox_science.orchestrator.confinement.transport import Capability
from sandbox_science.orchestrator.context.agent import AgentContext
from sandbox_science.orchestrator.context.history import capture as capture_module
from sandbox_science.orchestrator.harness import Settings
from sandbox_science.orchestrator.hooks import TurnHook, overrides
from sandbox_science.orchestrator.model import AssistantMessage, Message
from sandbox_science.orchestrator.projects import ModelUsage, ProjectStore, RunRecord
from sandbox_science.orchestrator.resource_hooks import Resources
from sandbox_science.orchestrator.worker_client import dump

from . import loop_harness
from . import test_run_service as run_service_tests
from .loop_harness import PROJECT, Gateway, Harness, Reply, call
from .test_confinement_hold import active_plan
from .test_confinement_loop import confined

pytestmark = pytest.mark.slow

type Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
type Relay = Callable[[Capability, JsonValue], Awaitable[JsonValue]]
PER_TOKEN: Final = 3.5
"""The characters per token the scripted gateway reports, about a real model's."""
REASONING: Final = 2_000
"""The characters of encrypted reasoning a realistic answer carries, which its replay
keeps; with the instructions and tools its response repeats, an answer of about 90 KB as
the gateway sends it, as the cluster's main runs' were (about 108 KB)."""


@dataclass
class Recorded(Gateway):
    """The scripted gateway, keeping each request's body as it arrived, by its path."""

    bodies: dict[str, list[bytes]] = field(default_factory=dict[str, list[bytes]])


@asynccontextmanager
async def scripted_gateway() -> AsyncIterator[Recorded]:
    """``loop_harness.gateway``, reporting tokens as a real model would, taking a request
    of a long transcript (aiohttp's default limit is 1 MiB) and keeping every request's
    body whole."""
    found = Recorded(per_token=PER_TOKEN)
    app = web.Application(client_max_size=64 << 20)

    def kept(path: str, handler: Handler) -> Handler:
        async def keep(request: web.Request) -> web.StreamResponse:
            found.bodies.setdefault(path, []).append(await request.read())
            return await handler(request)

        return keep

    for path, handler in (
        ("/chat/completions", found.handle),
        ("/responses", found.respond),
        ("/messages", found.message),
        ("/embeddings", found.embeddings),
    ):
        app.router.add_post(path, kept(path, handler))
    app.router.add_get("/models", found.models)
    app.router.add_get("/model/info", found.model_info)
    async with TestServer(app) as server:
        found.url = str(server.make_url("/")).rstrip("/")
        yield found


@asynccontextmanager
async def environment(tmp_path: Path) -> AsyncIterator[Harness]:
    """A harness of its own, with its worker and gateway, in ``tmp_path``."""
    tmp_path.mkdir()
    # The fixtures' own functions, outside pytest: a test may need two harnesses.
    worker = asynccontextmanager(cast(Any, loop_harness.worker).__wrapped__)
    harness = cast(Any, loop_harness.harness).__wrapped__
    async with worker(tmp_path) as running, scripted_gateway() as gateway:
        yield await harness(tmp_path, running, gateway)


@pytest_asyncio.fixture
async def long_harness(tmp_path: Path) -> AsyncIterator[Harness]:
    async with environment(tmp_path / "run") as found:
        yield found


def folding(monkeypatch: pytest.MonkeyPatch, **settings: Any) -> None:
    """The run service's settings with these fields, such as MAIN's fold ceiling
    (``Settings.ceiling``), rather than the defaults a test should not depend on."""
    monkeypatch.setattr(run_service_tests, "Settings", partial(Settings, **settings))


def script(turns: int, chars: int) -> list[Reply]:
    """A run of ``turns`` shell calls, each printing ``chars`` characters, then an answer."""
    calls = [
        Reply(calls=[call("shell", script=f"python3 -c \"print('turn {n} ' + 'x' * {chars})\"")])
        for n in range(turns)
    ]
    return [*calls, Reply("Done.")]


_VARYING: Final = re.compile(
    r"msg-[0-9a-f]{16}|run-[0-9a-f]{24}|\d{8}T\d{6}\d*Z|"
    r"(?:exe|att|cap|art|ev|kernel|krn|plan)-[0-9a-f]{16,48}|"
    r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:\+00:00|Z)?|"
    r"\\?\"(?:duration_ms|elapsed_ms|wall_ms|elapsed_seconds)\\?\":\s*[0-9.]+"
)


def normalized(bodies: dict[str, list[bytes]]) -> Iterator[str]:
    """Each request's whole body (messages, tools and every other field), by path, as
    text, every run-specific identifier, time and duration named by its first
    appearance in the run, so that two runs of one script compare equal exactly when
    their requests have the same shape and text."""
    names: dict[str, str] = {}

    def name(found: re.Match[str]) -> str:
        return names.setdefault(found.group(0), f"<{len(names)}>")

    for path, kept in sorted(bodies.items()):
        for body in kept:
            yield path + " " + _VARYING.sub(name, body.decode())


def captures_of(harness: Harness) -> list[str]:
    """Each main call's stored capture (docs/specs/context-inspector.md), in the order of the
    calls: why it was left out, or each part's metadata and text, normalized as the
    requests are."""
    names: dict[str, str] = {}

    def name(found: re.Match[str]) -> str:
        return names.setdefault(found.group(0), f"<{len(names)}>")

    store = ProjectStore(harness.state)
    try:
        with store.control.read() as tx:
            calls = tx.sql.execute(
                "SELECT m.identity,c.omitted FROM research_model_calls m JOIN context_captures c "
                "USING(project,session,run,identity) WHERE m.kind='main' ORDER BY m.rowid"
            ).fetchall()
            found: list[str] = []
            for identity, omitted in calls:
                parts = tx.sql.execute(
                    "SELECT p.metadata,b.text FROM context_parts p JOIN context_bodies b "
                    "ON b.project=p.project AND b.sha256=p.sha256 WHERE p.identity=? "
                    "ORDER BY p.ordinal",
                    (identity,),
                ).fetchall()
                found.append(_VARYING.sub(name, json.dumps([omitted, parts])))
    finally:
        store.close()
    return found


async def whole_answers(kind: Capability, value: JsonValue, host: Relay) -> JsonValue:
    """The host's reply to the runtime as it was before the runtime kept its answers in
    their replay form: the answer as the gateway sent it."""
    reply = await host(kind, value)
    sent = cast(dict[str, Any], value)
    if kind is Capability.LOG_APPEND and sent["kind"] == "assistant":
        cast(dict[str, Any], reply)["message"]["native_b64"] = sent["reply"]["native_b64"]
    return reply


async def requests_of(
    harness: Harness,
    tmp_path: Path,
    turns: int,
    chars: int,
    *,
    planned: bool = False,
    realistic: bool = False,
    before: bool = False,
) -> tuple[list[str], list[str], list[RunRecord]]:
    """The run's requests, stored captures and records; ``planned``, with an active plan,
    whose run opens with a bare answer the plan carries it past; ``realistic``, its
    answers through the Responses API as a real gateway sends them (``Gateway.echoed``),
    its calls reading a file (``reading``); ``before``, with the host's replies as they
    were before the savings."""
    found = reading(turns, chars) if realistic else script(turns, chars)
    if planned:
        found = [Reply("Status: step one is next."), *found]
    if realistic:
        harness.gateway.echoed, harness.gateway.reasoning = True, REASONING
    records = await confined(
        harness,
        tmp_path,
        *found,
        max_turns=turns + 5,
        prepare=active_plan if planned else None,
        to_host=whole_answers if before else None,
        api="responses" if realistic else "chat",
    )
    return list(normalized(cast(Recorded, harness.gateway).bodies)), captures_of(harness), records


def recounted(context: AgentContext) -> int:
    """``AgentContext.size`` as it was: the whole view counted afresh."""
    return 2 + sum(len(dump(m)) + 2 for m in context.working()) + context.tools_chars


def replayed_afresh(context: AgentContext) -> list[Message]:
    """``AgentContext.sent`` as it was: the stored history read a message at a time and
    each answer replayed at every call."""
    return [m.replay() if isinstance(m, AssistantMessage) else m for m in context.working()]


def every_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    """The arrangement before the savings: every hook asked for every method; the
    conversation's size counted afresh at each use; its view read from the stored history
    and replayed at each call, and each call's capture sent whole; the loop's state
    carrying the system message, and a fold's reply its rebuilt view, every time (the
    runtime keeping each answer whole is ``whole_answers``)."""
    monkeypatch.setattr(host_module, "overrides", lambda hook, name: True)
    monkeypatch.setattr(AgentContext, "size", property(recounted))
    monkeypatch.setattr(AgentContext, "sent", property(replayed_afresh))
    monkeypatch.setattr(capture_module, "carried", lambda captured: set[str]())
    monkeypatch.setattr(runtime_loop, "state", partial(runtime_loop.state, system=True))
    unsent = property(lambda self: None, lambda self, sent: None)
    monkeypatch.setattr(host_module.Prepared, "rebuilt_sent", unsent, raising=False)


FOLDED: Final = {"ceiling": 120_000, "chunk": 10_000, "context_mode": "skeleton"}
"""Skeleton-only folds, made in the loop's own time, at the same turns in both runs."""


@pytest.mark.parametrize(
    ("turns", "chars", "settings", "planned", "realistic"),
    [
        pytest.param(40, 6_000, {}, False, False, id="unfolded"),
        # An active plan carries the run past its first, bare, answer (``goes_on``).
        pytest.param(20, 2_000, {}, True, False, id="went-on"),
        pytest.param(60, 8_000, FOLDED, False, False, id="folded"),
        # Answers as a real gateway sends them, through the Responses API: each the whole
        # response object, which repeats the request's instructions and tools.
        pytest.param(40, 6_000, {}, False, True, id="realistic"),
        pytest.param(60, 8_000, FOLDED, False, True, id="realistic-folded"),
    ],
)
async def test_a_long_confined_runs_requests_are_the_same_with_and_without_the_savings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    turns: int,
    chars: int,
    settings: dict[str, Any],
    planned: bool,
    realistic: bool,
) -> None:
    """The prompt cache needs each request's prefix byte for byte: counting the view's
    size once, leaving out the round trips of hooks that do nothing, keeping the view as
    it is sent with each answer in its replay form, sending each capture part, the system
    message and a rebuilt view once, change no request of a run, its tools and every
    other field included, nor the capture stored for it, nor, in a run that folds, where
    its folds fall."""
    folding(monkeypatch, **settings)
    asked: list[str] = []
    answer = host_module.Prepared.call

    async def counted(self: host_module.Prepared, kind: Any, value: Any) -> Any:
        asked.append(kind.value)
        return await answer(self, kind, value)

    monkeypatch.setattr(host_module.Prepared, "call", counted)
    options: dict[str, Any] = {"planned": planned, "realistic": realistic}
    async with environment(tmp_path / "now") as harness:
        now, stored, records = await requests_of(harness, tmp_path / "now", turns, chars, **options)
    trips, asked[:] = len(asked), []
    with monkeypatch.context() as before:
        every_round_trip(before)
        async with environment(tmp_path / "before") as harness:
            then, kept, _ = await requests_of(
                harness, tmp_path / "before", turns, chars, before=True, **options
            )
    folds = cast(dict[str, Any], records[-1].summaries["folds"])["folds_total"]
    assert (folds > 0) == bool(settings), folds
    # Each turn's hooks took fewer round trips across the boundary.
    assert trips < len(asked) // 2, (trips, len(asked))
    assert len(now) == len(then) == turns + 1 + planned
    if planned:
        assert records[-1].summaries["plans"] == {"went_on": 1, "states": [ANY]}
    for index, (ours, theirs) in enumerate(zip(now, then, strict=True)):
        assert ours == theirs, f"request {index} differs"
    assert len(stored) == len(kept) == len(now)
    for index, (ours, theirs) in enumerate(zip(stored, kept, strict=True)):
        assert ours == theirs, f"the capture of request {index} differs"


PRECALL_BOUND_MS: Final = 600
"""The most the platform's own time before a call (``prepared_ms``) may take, in the
median, once a confined run's transcript passes ``LONG_TOKENS``: about five times what
it takes on a developer's machine (about 110 ms), for a loaded CI runner."""
LONG_TOKENS: Final = 300_000


async def test_the_platforms_time_before_a_call_stays_bounded_at_a_long_transcript(
    long_harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A benchmark: past 300,000 tokens of transcript, the loop's work before each call
    (its hooks, the fold's check and the call's intent) stays within its bound, as each
    call's usage records it."""
    folding(monkeypatch, ceiling=1_000_000)  # no fold before the transcript is long
    records = await confined(long_harness, tmp_path, *script(95, 12_000), max_turns=100)
    kept = records[-1].usage
    assert kept is not None
    usage = [u for u in kept if (u.input_tokens or 0) >= LONG_TOKENS]
    prepared = [u.prepared_ms for u in usage if u.prepared_ms is not None]
    recorded = [u.recorded_ms for u in usage if u.recorded_ms is not None]
    assert len(recorded) == len(prepared)  # each after a turn of tool calls
    assert len(prepared) >= 5, [u.input_tokens for u in kept][-5:]
    assert statistics.median(prepared) < PRECALL_BOUND_MS, prepared


SLOPE_BOUND_MS: Final = 0.25
"""The most the platform's time before a call (``prepared_ms``) may grow for each answer a
confined run has stored, over a long run of realistic answers: the median of its last
calls' less that of its first, for each answer between them. The view read again from
the stored history for every call made it about 0.5 ms an answer on a developer's
machine, and on the cluster about 12 ms; kept as it is sent, about 0.02 ms."""
LONG_RUN: Final = 320
"""The answers of the long run: more than 300, as the cluster's runs reach."""
LONG_RUN_SECONDS: Final = 900
"""The long run's own time limit, past the suite's 300 s: it takes about 230 s alone on two
CPUs, and about 420 s on a machine whose load is 44. Its timeout ends the test's process
(``method="thread"``), as CI's does, so that an xdist worker stuck in it cannot hang the
session: xdist reports the worker crashed, and goes on."""
_EDGE: Final = 70
"""The calls of the run's first and last stretches whose medians the slope compares, the
first stretch after the run's first 20."""


def reading(turns: int, chars: int) -> list[Reply]:
    """A run that writes a file, then reads ``chars`` characters of it in ``turns - 1``
    calls, each at another offset, so that no two calls are the same, then answers."""
    text = "".join(f"line {i:05d} " + "y" * 60 + "\n" for i in range(600))
    reads = [
        Reply(calls=[call("read_file", path="data.txt", offset=(n * 97) % 38_000, length=chars)])
        for n in range(turns - 1)
    ]
    return [
        Reply(calls=[call("write_file", path="data.txt", content=text)]),
        *reads,
        Reply("Done."),
    ]


def journal(harness: Harness) -> list[ModelUsage]:
    """Each answered main call's usage, as the session's usage journal keeps it, in order:
    a long run's record leaves it in its stored history."""
    store = ProjectStore(harness.state)
    try:
        with store.control.read() as tx:
            rows = tx.sql.execute(
                "SELECT usage FROM archive_model_usage WHERE project=? AND role='main' "
                "ORDER BY run, ordinal",
                (PROJECT,),
            ).fetchall()
    finally:
        store.close()
    return [ModelUsage.model_validate_json(row[0]) for row in rows]


@pytest.mark.timeout(LONG_RUN_SECONDS, method="thread")
async def test_the_platforms_time_before_a_call_stays_flat_over_a_long_run_of_realistic_answers(
    long_harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A benchmark: over more than 300 answers as a real gateway sends them, each the whole
    response object (about 90 KB, the request's instructions and tools repeated), in a
    project whose daily cost limit the gate reads before each call, the loop's work
    before each call stays within its bound past ``LONG_TOKENS`` and does not grow with
    the answers the run has stored (``SLOPE_BOUND_MS``). The table it prints is the
    pre-call time at 50, 150 and 300 answers."""
    folding(monkeypatch, ceiling=10_000_000)  # no fold: the view is the whole history
    long_harness.gateway.echoed, long_harness.gateway.reasoning = True, REASONING

    def limited(service: Any) -> None:
        service.runs.set_cost_limit(PROJECT, 1_000.0)  # far over what the run spends

    await confined(
        long_harness,
        tmp_path,
        *reading(LONG_RUN, 2_000),
        max_turns=LONG_RUN + 5,
        prepare=limited,
        api="responses",
    )
    usage = journal(long_harness)
    prepared = [u.prepared_ms or 0 for u in usage]
    assert len(usage) == LONG_RUN + 1, len(usage)
    assert None not in [u.prepared_ms for u in usage]
    at = {n: statistics.median(prepared[n - 10 : n + 10]) for n in (50, 150, 300)}
    first = statistics.median(prepared[20 : 20 + _EDGE])
    last = statistics.median(prepared[-_EDGE:])
    slope = (last - first) / (len(prepared) - _EDGE // 2 - (20 + _EDGE // 2))
    print("pre-call ms at 50, 150, 300 answers:", at, f"slope {slope:.3f} ms per answer")
    assert slope < SLOPE_BOUND_MS, (at, slope)
    late = [u.prepared_ms or 0 for u in usage if (u.input_tokens or 0) >= LONG_TOKENS]
    assert len(late) >= 5, [u.input_tokens for u in usage][-5:]
    assert statistics.median(late) < PRECALL_BOUND_MS, late


async def test_a_confined_tool_call_needs_no_hook_to_carry_the_loops_state(
    long_harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host checks a tool call's intent against the answers it committed itself,
    not against loop state a hook's request happened to bring: with no folder, no hook
    that limits turns and none that observes a returned model call, so that no request
    carries the loop's state between the answer and its call, the call runs and the
    run answers."""
    without = {"model_returned", "turn_limit"}
    monkeypatch.setattr(
        host_module, "overrides", lambda hook, name: name not in without and overrides(hook, name)
    )
    monkeypatch.setattr(Resources, "turn_limit", TurnHook.turn_limit)
    run = host_module.HostLoops.run

    async def unfolded(self: host_module.HostLoops, *args: Any, **options: Any) -> Any:
        return await run(self, *args, **{**options, "folds": None})

    monkeypatch.setattr(host_module.HostLoops, "run", unfolded)
    records = await confined(long_harness, tmp_path, *script(1, 10))
    assert (records[-1].stopped, records[-1].final_text) == ("answered", "Done.")
    assert len(records[-1].tools) == 1
    assert "error" not in records[-1].tools[0]
