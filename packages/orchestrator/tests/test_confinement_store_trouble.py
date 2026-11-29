# SPDX-License-Identifier: MIT
"""A busy control store does not end the confined runtime (run-service spec RS-3b).

The runtime's poll of control's queue is the run service's look. Control answers a poll
its store's trouble failed ``unavailable``, counts it in the health it serves, and closes
its service as a ``persistence`` loss when the runtime ends while its looks fail so; the
runtime polls again after such an answer. Control handles one poll at a time, and a poll
behind a hung one is answered ``unavailable`` once it has waited as long as the runtime
waits for an answer. The store's trouble is made by the dead-lease read each look makes
(``RunState.dead``, which nothing but a look reads).
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import sqlite3
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from pydantic import JsonValue

from sandbox_science.orchestrator.confinement import selection as selection_module
from sandbox_science.orchestrator.confinement.runtime import serve
from sandbox_science.orchestrator.confinement.selection import BEHIND, STORE_BUSY
from sandbox_science.orchestrator.confinement.server import create_app
from sandbox_science.orchestrator.confinement.transport import (
    CONTROL_HEADER,
    CONTROL_PROTOCOL,
    Capability,
    Reply,
    Request,
    TransportError,
)
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.control.errors import BUSY, UNAVAILABLE
from sandbox_science.orchestrator.runstate import DeadLease, RunState
from sandbox_science.orchestrator.service import RunService
from sandbox_science.testing import eventually

from .test_confinement_control import TOKEN
from .test_confinement_tls import runtime_settings, settings, worker_ready


class Store:
    """The control store as each look meets it: in trouble, with ``error``'s exception,
    while ``failing``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, error: Callable[[], Exception]) -> None:
        self.failing = False
        real = RunState.dead

        def dead(state: RunState) -> list[DeadLease]:
            if self.failing:
                raise error()
            return real(state)

        monkeypatch.setattr(RunState, "dead", dead)


class Runtime:
    """The runtime's end of control's socket, as the test plays it."""

    def __init__(self, socket: aiohttp.ClientWebSocketResponse) -> None:
        self.socket, self.identities = socket, itertools.count(1)
        self.replies: dict[int, Reply] = {}

    async def send(self, kind: Capability, value: JsonValue) -> int:
        """Send a request without waiting for its answer: its identity."""
        identity = next(self.identities)
        request = Request(id=identity, capability=kind, payload=value)
        await self.socket.send_str(request.model_dump_json())
        return identity

    async def reply(self, identity: int) -> Reply:
        """The answer to request ``identity``, past the progress frames and the answers of
        others, which are kept for their own turn."""
        while identity not in self.replies:
            frame = await self.socket.receive(timeout=30)
            data = json.loads(frame.data)
            if data.get("kind") == "reply":
                self.replies[int(data["id"])] = Reply.model_validate(data)
        return self.replies.pop(identity)

    async def ask(self, kind: Capability, value: JsonValue) -> Reply:
        return await self.reply(await self.send(kind, value))


@contextlib.asynccontextmanager
async def control(tmp_path: Path) -> AsyncIterator[tuple[TestClient[Any, Any], Runtime]]:
    """Control, with a runtime connected and its handshake made, as the test asks."""
    worker = web.Application()
    worker.router.add_get("/v1/ready", worker_ready)
    async with TestServer(worker) as backend:
        app = create_app(settings(tmp_path, str(backend.make_url(""))))
        async with TestClient(TestServer(app)) as client:
            headers = {"Authorization": "Bearer " + TOKEN, CONTROL_HEADER: str(CONTROL_PROTOCOL)}
            async with client.ws_connect("/control", headers=headers) as socket:
                runtime = Runtime(socket)
                hello = await runtime.ask(Capability.HANDSHAKE, {"image_revision": "a" * 40})
                assert hello.error is None, hello
                yield client, runtime


async def looks(client: TestClient[Any, Any]) -> dict[str, Any]:
    """The run service's looks, as control's health says them."""
    found: dict[str, Any] = await (await client.get("/health")).json()
    return found.get("run_service") or {}


@pytest.mark.parametrize(
    ("error", "answer", "store"),
    [
        (lambda: ControlError(BUSY, "another change held the store"), "unavailable", True),
        (lambda: sqlite3.OperationalError("database is locked"), "unavailable", True),
        (lambda: ControlError(UNAVAILABLE, "not a store this version uses"), "unavailable", True),
        (lambda: RuntimeError("synthetic: a look's own failure"), "internal", False),
    ],
    ids=["busy", "locked", "unavailable", "another-failure"],
)
async def test_a_poll_the_store_fails_is_answered_unavailable_and_counted_as_a_look(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Callable[[], Exception],
    answer: str,
    store: bool,
) -> None:
    """A poll that the store's trouble failed (busy, locked, unavailable) is answered
    ``unavailable``, after which the runtime polls again; another failure is answered
    ``internal``, as before. Either is a failed look in control's health, which a poll
    that goes through ends."""
    trouble = Store(monkeypatch, error)
    async with control(tmp_path) as (client, runtime):
        assert await looks(client) == {"looks": "ok"}
        trouble.failing = True
        failed = await runtime.ask(Capability.QUEUE, None)
        assert failed.error == answer, failed
        if store:
            assert failed.message == STORE_BUSY
        found = await looks(client)
        assert (found["looks"], found["failures"], found["store"]) == ("failing", 1, store)
        trouble.failing = False
        through = await runtime.ask(Capability.QUEUE, None)
        assert through.error is None, through
        assert await looks(client) == {"looks": "ok"}


@pytest.mark.parametrize(
    ("failure", "lost"),
    [("locked", "persistence"), ("another-failure", "bridge_loss"), (None, "bridge_loss")],
)
async def test_a_runtime_gone_while_looks_fail_on_the_store_leaves_a_persistence_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None, lost: str
) -> None:
    """A runtime whose connection ends while control's looks fail on the store's trouble
    has ended for it, after its bound (RS-3b): control closes the service as a loss of the
    store (``persistence``). Otherwise the loss is the bridge's, as before. Automatic
    recovery retries either (D100)."""
    closed: list[str | None] = []
    original = RunService.close

    async def close(service: RunService) -> None:
        closed.append(service.lost)
        await original(service)

    monkeypatch.setattr(RunService, "close", close)
    error: Callable[[], Exception] = (
        (lambda: sqlite3.OperationalError("database is locked"))
        if failure == "locked"
        else (lambda: RuntimeError("synthetic: a look's own failure"))
    )
    trouble = Store(monkeypatch, error)
    async with control(tmp_path) as (_, runtime):
        if failure is not None:
            trouble.failing = True
            assert (await runtime.ask(Capability.QUEUE, None)).error is not None
        await runtime.socket.close()  # the runtime has gone
        await eventually(lambda: closed, describe="the service's close")
        assert closed == [lost]


async def test_a_runtime_polls_again_while_the_store_is_busy_and_does_not_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runtime and control end to end: while the store is locked, each poll fails,
    control's health says so, and the runtime polls again instead of ending, which ended
    every run it held; once the store is back, a poll goes through."""
    trouble = Store(monkeypatch, lambda: sqlite3.OperationalError("database is locked"))
    worker = web.Application()
    worker.router.add_get("/v1/ready", worker_ready)
    async with TestServer(worker) as backend:
        server = TestServer(create_app(settings(tmp_path, str(backend.make_url("")))))
        await server.start_server()
        url = str(server.make_url("/control"))
        runtime = asyncio.create_task(serve(runtime_settings(tmp_path, url, None)))
        try:
            async with aiohttp.ClientSession() as client:
                base = str(server.make_url("/"))

                async def health() -> dict[str, Any]:
                    async with client.get(base + "health") as response:
                        return await response.json()

                async def service() -> dict[str, Any]:
                    return (await health()).get("run_service") or {}

                async def ready() -> bool:
                    return runtime.done() or bool((await health())["runtime_ready"])

                await eventually(ready, timeout=30, interval=0.05, describe="the runtime")
                trouble.failing = True

                async def failed_twice() -> bool:
                    return runtime.done() or (await service()).get("failures", 0) >= 2

                await eventually(failed_twice, timeout=60, interval=0.05, describe="two polls")
                assert not runtime.done(), runtime  # the failed polls did not end it
                found = await service()
                assert (found["looks"], found["store"]) == ("failing", True)
                trouble.failing = False

                async def through() -> bool:
                    return runtime.done() or await service() == {"looks": "ok"}

                await eventually(through, timeout=60, interval=0.05, describe="a poll through")
                assert not runtime.done(), runtime
                assert (await health())["runtime_connected"]
        finally:
            await server.close()
            ending = await asyncio.wait_for(asyncio.gather(runtime, return_exceptions=True), 30)
        # It ends as the connection ends, as before.
        (error,) = ending
        assert isinstance(error, TransportError), error
        assert "control connection" in str(error)


class Looking:
    """Each look the queue's handling makes (``RunService.maintenance_tick``), as it enters
    and leaves; the first held until ``release`` while ``hold``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.log: list[tuple[str, int]] = []
        self.hold, self.release = False, asyncio.Event()
        real, numbers = RunService.maintenance_tick, itertools.count(1)

        async def tick(service: RunService) -> None:
            number = next(numbers)
            self.log.append(("enter", number))
            try:
                if number == 1 and self.hold:
                    await self.release.wait()
                await real(service)
            finally:
                self.log.append(("exit", number))

        monkeypatch.setattr(RunService, "maintenance_tick", tick)


def waiting(caplog: pytest.LogCaptureFixture) -> bool:
    """Whether a poll has waited at control for the one before it."""
    return any("waits for the one before it" in r.getMessage() for r in caplog.records)


async def test_two_polls_sent_together_are_handled_one_after_the_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """RS-3b: control handles one poll at a time for the runtime's connection. A poll the
    runtime made again, its wait for the answer having run out, waits for the one still
    handled instead of making its look beside it."""
    looking = Looking(monkeypatch)
    looking.hold = True
    with caplog.at_level(logging.INFO, logger=selection_module.__name__):
        async with control(tmp_path) as (_, runtime):
            try:
                first = await runtime.send(Capability.QUEUE, None)
                await eventually(lambda: ("enter", 1) in looking.log, describe="the first look")
                second = await runtime.send(Capability.QUEUE, None)
                await eventually(
                    lambda: ("enter", 2) in looking.log or waiting(caplog),
                    describe="the second poll at control",
                )
            finally:
                looking.release.set()
            assert (await runtime.reply(first)).error is None
            assert (await runtime.reply(second)).error is None
    assert looking.log == [("enter", 1), ("exit", 1), ("enter", 2), ("exit", 2)]


async def test_a_poll_behind_a_hung_one_is_answered_unavailable_once_its_wait_runs_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RS-3b: a poll waits for its turn at most as long as the runtime waits for an answer
    (shortened here). Behind a handler that hangs it is then answered ``unavailable``, and
    makes no look; the runtime polls again, and its 600 s bound ends it as before. Once the
    hung one ends, the next poll has its turn."""
    monkeypatch.setattr(selection_module, "POLL_WAIT", 0.3)  # read as the connection begins
    looking = Looking(monkeypatch)
    looking.hold = True
    async with control(tmp_path) as (_, runtime):
        try:
            first = await runtime.send(Capability.QUEUE, None)
            await eventually(lambda: ("enter", 1) in looking.log, describe="the first look")
            behind = await runtime.ask(Capability.QUEUE, None)
            assert (behind.error, behind.message) == ("unavailable", BEHIND), behind
            assert looking.log == [("enter", 1)]  # the hung look keeps its turn; no other look
        finally:
            looking.release.set()
        assert (await runtime.reply(first)).error is None
        through = await runtime.ask(Capability.QUEUE, None)
        assert through.error is None, through
    assert looking.log == [("enter", 1), ("exit", 1), ("enter", 2), ("exit", 2)]
