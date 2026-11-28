# SPDX-License-Identifier: MIT
"""Scheduled MCP canaries, run from the trusted side (D103, docs/MCP-CONNECTORS.md).

A canary is one bounded ``tools/list`` per configured MCP server, made every
``interval`` through the same path as the workspace's explicit availability check: the
agent runtime's own client, asked by the control service (``list_mcp_tools``), since no
trusted service can reach a server (D98). It initializes and lists, and never calls a
tool; it never retries within a run (a run is one listing per server, at most
``MAX_PAGES`` pages within ``LIST_SECONDS``, each request within ``REQUEST_SECONDS``).

Each result is a row of the control store's ``mcp_canaries`` (status, tool count and
listing digest when listed, elapsed milliseconds, error kind otherwise), and one log
record, ``event: mcp_canary``. When a server's status moves from ``listed`` to anything
else, or back, a second record, ``event: mcp_canary_changed``, says so; a server's first
result that is not ``listed`` counts as a change too, from no earlier result, so a server
down from the start is noticed. The runner prunes each server's rows to
``RETENTION_DAYS`` and ``RETENTION_ROWS`` after each run, every server's.

The control service's runner asks the agent runtime to list through its own direct client
(``confinement.canaries.RuntimeSource``, the ``list_mcp_tools`` request). The MCP proxy,
through which the canaries listed before, retired on 2026-10-26. On connector sandboxes
(docs/specs/connector-sandboxes.md) it asks each project's connector, for the servers that
connector serves (``confinement.canaries.ConnectorSource``), and each result names its
project: each project's canaries are its own, as are its changes and its pruning.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, Protocol, cast

import aiohttp

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.clock import wait_or_sleep

from .connectors import ConnectorError
from .control import ControlError, ControlStore, Tx

_log = logging.getLogger(__name__)

ListingStatus = Literal["listed", "unavailable", "denied", "timeout"]
LIST_SECONDS: Final = 15.0
"""The bound on one server's whole listing, every page included."""
REQUEST_SECONDS: Final = 10.0
"""The bound on one request to a server."""
MAX_PAGES: Final = 32
"""Pages one listing may take; a longer one is ``unavailable``."""
INTERVAL: Final = 900.0
"""Seconds between canary runs by default: 15 minutes."""
RETENTION_DAYS: Final = 30
RETENTION_ROWS: Final = 10_000
"""Rows kept per server, besides the age bound."""
MAX_PRUNED_SERVERS: Final = 256
"""Servers whose rows one pruning bounds by count."""
SESSION: Final = "mcp-canary"
"""The session name the canary's requests carry, which the policy middleware records."""
EVENT: Final = "mcp_canary"
CHANGED: Final = "mcp_canary_changed"
_KIND: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")


class ListingClient(Protocol):
    """What a listing needs of a client: ``DirectClient.request``."""

    async def request(
        self,
        server: str,
        method: str,
        params: Mapping[str, object],
        *,
        session: str,
        run: str | None = None,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class Listing:
    """One bounded listing's outcome. ``tool_count`` and ``digest`` are set exactly when
    it is ``listed``; ``error_kind`` exactly when it is not."""

    status: ListingStatus
    tool_count: int | None = None
    digest: str | None = None
    error_kind: str | None = None


def _canonical(tool: object) -> bytes:
    return json.dumps(tool, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


async def list_tools(
    client: ListingClient,
    server: str,
    *,
    session: str,
    seconds: float = LIST_SECONDS,
    pages: int = MAX_PAGES,
) -> Listing:
    """List ``server``'s tools through ``client``: ``tools/list`` only, page by page, within
    ``seconds`` and ``pages``. The digest is SHA-256 over each tool's canonical JSON, one
    per line, in the order listed. Every failure is a status, never an exception: a
    policy refusal is ``denied``, the bound is ``timeout``, anything else ``unavailable``."""
    digest = hashlib.sha256()
    count = 0
    try:
        async with asyncio.timeout(seconds):
            cursor: str | None = None
            seen: set[str] = set()
            for _ in range(pages):
                result = await client.request(
                    server,
                    "tools/list",
                    {} if cursor is None else {"cursor": cursor},
                    session=session,
                )
                tools = result.get("tools")
                if not isinstance(tools, list):
                    return Listing("unavailable", error_kind="malformed_listing")
                for tool in cast("list[object]", tools):
                    digest.update(_canonical(tool) + b"\n")
                count += len(cast("list[object]", tools))
                following = result.get("nextCursor")
                if following is None:
                    return Listing("listed", tool_count=count, digest=digest.hexdigest())
                if not isinstance(following, str) or following in seen:
                    return Listing("unavailable", error_kind="cursor_loop")
                seen.add(following)
                cursor = following
            return Listing("unavailable", error_kind="too_many_pages")
    except TimeoutError:
        return Listing("timeout", error_kind="timeout")
    except ConnectorError as error:
        kind = error.kind if _KIND.fullmatch(error.kind) else "connector_error"
        return Listing(
            "denied" if error.kind == "policy_denied" else "unavailable", error_kind=kind
        )
    except (aiohttp.ClientError, ValueError):
        return Listing("unavailable", error_kind="client_error")


class ListingSource(Protocol):
    """Where the runner's listings come from: the agent runtime
    (``confinement.canaries.RuntimeSource``), or a test's fake."""

    async def list(self, server: str) -> Listing: ...


@dataclass(frozen=True, slots=True)
class CanaryResult:
    """One row of ``mcp_canaries``."""

    server: str
    at: datetime
    status: ListingStatus
    tool_count: int | None
    digest: str | None
    elapsed_ms: int
    error_kind: str | None
    project: str | None = None
    """The project whose connector listed, on connector sandboxes; none on the direct path,
    whose canaries list for its one project."""


def stamp(moment: datetime) -> str:
    """``moment`` as the table keeps it: UTC, to the millisecond, ``Z`` at the end."""
    utc = moment.astimezone(UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def _parsed(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


_COLUMNS: Final = "server, at, status, tool_count, digest, elapsed_ms, error_kind, project"


def _row(row: tuple[Any, ...]) -> CanaryResult:
    server, at, status, tool_count, digest, elapsed_ms, error_kind, project = row
    return CanaryResult(
        server, _parsed(at), status, tool_count, digest, elapsed_ms, error_kind, project
    )


def _latest(tx: Tx, server: str) -> CanaryResult | None:
    """``server``'s newest result, whichever project's."""
    row = tx.sql.execute(
        f"SELECT {_COLUMNS} FROM mcp_canaries WHERE server = ? ORDER BY canary_id DESC LIMIT 1",  # noqa: S608 - fixed columns
        (server,),
    ).fetchone()
    return None if row is None else _row(row)


def _latest_of(tx: Tx, project: str | None, server: str) -> CanaryResult | None:
    """``server``'s newest result of ``project``, or of the direct path for None."""
    row = tx.sql.execute(
        f"SELECT {_COLUMNS} FROM mcp_canaries WHERE project IS ? AND server = ? "  # noqa: S608 - fixed columns
        "ORDER BY canary_id DESC LIMIT 1",
        (project, server),
    ).fetchone()
    return None if row is None else _row(row)


class HasControl(Protocol):
    """A repository holder whose control store the canaries share: a ``ProjectStore`` or a
    ``DocumentStore``."""

    @property
    def control(self) -> ControlStore: ...


class CanaryStore:
    """The canaries' rows in the control store."""

    def __init__(
        self,
        control: ControlStore,
        *,
        retention: timedelta = timedelta(days=RETENTION_DAYS),
        rows: int = RETENTION_ROWS,
    ) -> None:
        self.control, self.retention, self.rows = control, retention, rows

    @classmethod
    def of(cls, holder: HasControl) -> CanaryStore:
        """The canaries of ``holder``'s control store, read-only when it is."""
        return cls(holder.control)

    def record(self, result: CanaryResult) -> CanaryResult | None:
        """Add ``result``; the server's result before it of the same project, if there was
        one."""
        with self.control.write() as tx:
            previous = _latest_of(tx, result.project, result.server)
            tx.sql.execute(
                f"INSERT INTO mcp_canaries ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",  # noqa: S608 - fixed columns
                (
                    result.server,
                    stamp(result.at),
                    result.status,
                    result.tool_count,
                    result.digest,
                    result.elapsed_ms,
                    result.error_kind,
                    result.project,
                ),
            )
        return previous

    def prune(self, now: datetime) -> int:
        """Drop every server's rows older than the retention, and each server's rows past
        the newest ``rows``, in one change: servers no longer configured too. At most
        ``MAX_PRUNED_SERVERS`` servers are bounded by count in one call (the age bound
        covers all); the runner calls it once a run. The number of rows dropped."""
        with self.control.write() as tx:
            dropped = tx.sql.execute(
                "DELETE FROM mcp_canaries WHERE at < ?", (stamp(now - self.retention),)
            ).rowcount
            servers = list(
                tx.sql.execute(
                    "SELECT project, server FROM mcp_canaries GROUP BY project, server "
                    "HAVING count(*) > ? LIMIT ?",
                    (self.rows, MAX_PRUNED_SERVERS),
                )
            )
            for project, server in servers:
                # Each project's results of the server are bounded apart (none: the direct
                # path's).
                dropped += tx.sql.execute(
                    "DELETE FROM mcp_canaries WHERE project IS ? AND server = ? AND canary_id "
                    "<= (SELECT canary_id FROM mcp_canaries WHERE project IS ? AND server = ? "
                    "ORDER BY canary_id DESC LIMIT 1 OFFSET ?)",
                    (project, server, project, server, self.rows),
                ).rowcount
        return dropped

    def latest(self, servers: Iterable[str]) -> dict[str, CanaryResult]:
        """Each server's newest result, whichever project's, for those that have one."""
        if self.control.missing:
            return {}
        with self.control.read() as tx:
            found = {server: _latest(tx, server) for server in dict.fromkeys(servers)}
        return {server: result for server, result in found.items() if result is not None}

    def latest_of(self, project: str | None, servers: Iterable[str]) -> dict[str, CanaryResult]:
        """Each server's newest result of ``project`` (none: the direct path's), for those
        that have one."""
        if self.control.missing:
            return {}
        with self.control.read() as tx:
            found = {server: _latest_of(tx, project, server) for server in dict.fromkeys(servers)}
        return {server: result for server, result in found.items() if result is not None}

    def history(self, server: str) -> list[CanaryResult]:
        """A server's kept results, every project's, oldest first (for tests and
        inspection)."""
        with self.control.read() as tx:
            rows = tx.sql.execute(
                f"SELECT {_COLUMNS} FROM mcp_canaries WHERE server = ? ORDER BY canary_id",  # noqa: S608 - fixed columns
                (server,),
            ).fetchall()
        return [_row(row) for row in rows]


def changed(previous: CanaryResult | None, result: CanaryResult) -> bool:
    """Whether ``result`` moves its server into or out of ``listed``. With no earlier
    result, only a first result that is not ``listed`` is a change."""
    was = True if previous is None else previous.status == "listed"
    return was != (result.status == "listed")


class CanaryRunner:
    """Runs the canaries every ``interval`` seconds until asked to stop: those of
    ``project``'s connector, or of the direct path for None."""

    def __init__(
        self,
        store: CanaryStore,
        source: ListingSource,
        servers: Sequence[str],
        *,
        interval: float = INTERVAL,
        clock: Clock = SYSTEM_CLOCK,
        project: str | None = None,
    ) -> None:
        if not servers:
            raise ValueError("canaries need at least one server")
        if not interval > 0:
            raise ValueError("the canary interval is positive")
        self.store, self.source, self.servers = store, source, tuple(dict.fromkeys(servers))
        self.interval, self.clock, self.project = interval, clock, project

    async def run_once(self) -> list[CanaryResult]:
        """One listing per server, one after another; each result recorded and logged."""
        done: list[CanaryResult] = []
        for server in self.servers:
            started = self.clock.monotonic()
            try:
                listing = await self.source.list(server)
            except Exception:
                # A source fails into a status; anything else is a fault worth its trace.
                _log.exception("the canary of %s failed", server)
                listing = Listing("unavailable", error_kind="internal_error")
            elapsed = max(0, round((self.clock.monotonic() - started) * 1000))
            result = CanaryResult(
                server=server,
                at=self.clock.now(),
                status=listing.status,
                tool_count=listing.tool_count,
                digest=listing.digest,
                elapsed_ms=min(elapsed, 86_400_000),
                error_kind=listing.error_kind,
                project=self.project,
            )
            try:
                previous = await asyncio.to_thread(self.store.record, result)
            except ControlError as error:
                # Unrecorded, the change from the last result is unknown: only the result
                # itself is logged.
                _log.error("could not record the canary of %s: %s", server, error)
                _logged(result)
            else:
                _logged(result, previous, compare=True)
            done.append(result)
        try:
            await asyncio.to_thread(self.store.prune, self.clock.now())
        except ControlError as error:
            _log.error("could not prune the canaries' results: %s", error)
        return done

    async def run(self, stop: asyncio.Event) -> None:
        """Run at once, then every ``interval``, until ``stop`` is set."""
        while not stop.is_set():
            await self.run_once()
            if await wait_or_sleep(self.clock, stop, self.interval):
                return


def _logged(
    result: CanaryResult, previous: CanaryResult | None = None, *, compare: bool = False
) -> None:
    listed = result.status == "listed"
    named = result.server if result.project is None else f"{result.project}/{result.server}"
    project = {} if result.project is None else {"project": result.project}
    _log.log(
        logging.INFO if listed else logging.WARNING,
        "canary %s: %s in %d ms",
        named,
        result.status,
        result.elapsed_ms,
        extra={
            "event": EVENT,
            "server": result.server,
            **project,
            "status": result.status,
            "tool_count": result.tool_count,
            "elapsed_ms": result.elapsed_ms,
            "error_kind": result.error_kind,
        },
    )
    if compare and changed(previous, result):
        before = None if previous is None else previous.status
        _log.log(
            logging.INFO if listed else logging.WARNING,
            "canary %s changed from %s to %s",
            named,
            before or "no earlier result",
            result.status,
            extra={
                "event": CHANGED,
                "server": result.server,
                **project,
                "status": result.status,
                "previous": before,
            },
        )
