# SPDX-License-Identifier: MIT
"""Connector sandboxes' connections to control, and the relays of attempts' MCP requests
to them (docs/specs/connector-sandboxes.md, CS-9 to CS-14).

Each project with connectors has a connector sandbox whose one process makes that
project's MCP requests (``confinement.connector``). It connects to control's connector
listener with the token its owner registered for the project (``ConnectorRegistration``):
the connection is the project. Control sends it only the requests the host's toolbox
admitted for attempts of that project, each naming a relay the hub gave the attempt on
that connection, never the attempt's capability or a project. The connector's callbacks
(``confirm_request``, ``report_mcp_listing``, ``publish_mcp_binary``) name a relay, and
the hub takes each only for a relay with a request in flight on that very connection; a
listing report naming none is a canary's or a check's, bound to the connection's project.

The registration holds the token's SHA-256, never the token, and its owner replaces it in
one step (a temporary file renamed over it). It is read again at the handshake and before
each new relay, a request waiting for a slot included. When its token changed, the
connection that presented the old one is superseded: it is sent no new relay,
and takes only the replies and callbacks of its relays in flight, until they end or
``RELAY_SECONDS`` pass, when the hub closes it. A superseded token opens no connection, so
a process that outlived its exec gets no relay (KRB-11); what it can still do with its
sandbox's credentials is bounded by its project's fence and middleware alone (CS-17).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import secrets
import stat
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Protocol, cast

from aiohttp import WSCloseCode, web
from pydantic import Field, JsonValue, ValidationError, model_validator

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.contracts.managed_connectors import LISTED, Reason, listed_apart
from sandbox_science.contracts.model import Contract, Identifier
from sandbox_science.orchestrator.connectors import CONNECTION, ConnectorError
from sandbox_science.orchestrator.continuity.records import Ownership
from sandbox_science.orchestrator.mcp_canaries import LIST_SECONDS, Listing
from sandbox_science.orchestrator.mcp_direct import HeldCall, RequestCheck

from .canaries import MARGIN
from .listings import WorkerListings, report
from .requests import confirm
from .transport import (
    CONTROL_HEADER,
    CONTROL_PROTOCOL,
    MAX_FRAME_BYTES,
    Capability,
    Channel,
    TransportError,
    serve_socket,
)
from .wire import (
    Attempt,
    BinaryResult,
    ConnectorHello,
    ConnectorReady,
    ListingReportRequest,
    McpAnswer,
    McpRequest,
    RequestConfirmation,
    RequestConfirmed,
    ToolListing,
    ToolsListed,
    payload,
    typed,
)

_log = logging.getLogger(__name__)

CONNECTOR_HEADER: Final = "X-Sandbox-Connector-Project"
"""The project a connection to control's connector listener says it is, beside its token."""
CONNECTOR_CALLS: Final = 8
"""Requests the hub sends one connector at once: with the client's 8 MiB bound on an
answer, a connector holds at most 64 MiB of answers (CS-14)."""
CONNECTOR_WAIT: Final = 120.0
"""How long a request waits for its project's connector to connect, or for one of its
slots, before it fails with nothing sent (CS-34)."""
RELAY_SECONDS: Final = 1800.0
"""How long the host waits for the answer to one relayed MCP request, a call's own bound
(``CALL_SECONDS``) and the publication of its binary results; a superseded connection is
kept for its relays in flight as long."""
HANDSHAKE_SECONDS: Final = 30.0
"""How long a connection that presented its project's token may take to make its
handshake before it is closed, so that it holds none of control's sockets for longer."""
CONNECTING_SECONDS: Final = 10.0
"""How long the connector listener keeps a connection that has made no request yet, or
none since its last, before it closes it: a slow or idle client holds no socket longer."""
RELEASE_SECONDS: Final = 5.0
"""How long the hub waits for a connector to take ``mcp_release``; it is a courtesy, since
the connector forgets the least recently used relay's client anyway."""
MAX_REGISTRATION_BYTES: Final = 64 * 1024
"""A registration file's bound: its token's digest and at most 64 server names."""
LOST: Final = {CONNECTION: "lost"}
"""A request sent on a connection that went before its answer: its effect is unknown."""
UNSENT: Final = {CONNECTION: "unsent"}
"""A request never sent, for want of a connected connector or of a free slot of one."""


type Observer = Callable[[str, tuple[str, ...], Mapping[str, Reason], str | None], object]
"""What control does with each changed registration it reads of a project: the servers its
connector holds, those left out by reason, and the policy revision compiled against
(``managed.approvals.Observations``, which records the operator's approvals, MC-43)."""


type Trouble = Callable[[str, str, str, tuple[str, ...]], object]
"""What control does with a call a live ``oauth`` connection's server refused (project,
server, ``insufficient_scope`` or ``unauthorized``, the scopes asked): records it on the
connection (``managed.connections.trouble``, MC-58), on a thread of its own."""
TROUBLE: Final = frozenset({"insufficient_scope", "unauthorized"})
TROUBLE_SECONDS: Final = 60.0
"""How often one server's refusal of one kind and scopes is recorded at most."""


class ConnectorRegistration(Contract):
    """The owner's registration of a project's connector (CS-10): its token's SHA-256 and
    the servers its connector holds. A project that gets no server is registered with none
    and no token, and no connection is ever accepted for it. Beside them, why the owner left
    out each other server the records assign to the project (``left_out``, MC-15), and the
    policy revision in force it compiled against (``policy``). A server awaiting its
    classification is in both: its connector holds it for listings only (MC-31), so the
    canaries and the user's check list it, and no run is offered it (``served``)."""

    token_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    servers: tuple[Identifier, ...] = Field(default=(), max_length=64)
    left_out: dict[Identifier, Reason] = Field(default_factory=dict[str, Reason], max_length=64)
    policy: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _token_with_servers(self) -> ConnectorRegistration:
        if (self.token_sha256 is None) != (not self.servers):
            raise ValueError("a registration has a token exactly when it has servers")
        listed_apart(self.servers, self.left_out)
        return self

    @property
    def served(self) -> tuple[str, ...]:
        """The servers its runs may be offered: those its connector holds, but for any held
        for listings only."""
        return tuple(server for server in self.servers if server not in self.left_out)

    @property
    def listed(self) -> frozenset[str]:
        """The servers its connector holds for listings only, awaiting their classification."""
        return frozenset(server for server, why in self.left_out.items() if why == LISTED)

    def presented(self, digest: bytes) -> bool:
        """Whether a connection that presented the token of SHA-256 ``digest`` holds this
        registration's token."""
        return self.token_sha256 is not None and hmac.compare_digest(
            bytes.fromhex(self.token_sha256), digest
        )


def read_registration(path: Path) -> ConnectorRegistration | None:
    """The registration in ``path``: a private regular file, or None when there is none
    or it is not one control can take, which refuses every connection of the project."""
    try:
        found = path.lstat()
        if not stat.S_ISREG(found.st_mode) or found.st_mode & 0o077:
            _log.warning("the connector registration %s is not a private regular file", path)
            return None
        if found.st_size > MAX_REGISTRATION_BYTES:
            _log.warning("the connector registration %s exceeds its bound", path)
            return None
        return ConnectorRegistration.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValidationError) as exc:
        _log.warning("the connector registration %s cannot be read: %s", path, exc)
        return None


class RelayTarget(Protocol):
    """What a relay's callbacks reach of the attempt: the requests the host confirmed for
    it, and the publication of a relayed call's binary items (``host.Prepared``); and what
    the hub tells it of its calls."""

    confirmed: dict[int, HeldCall]

    async def publish(self, value: JsonValue, *, source: str = "runtime") -> JsonValue: ...

    def sending(self) -> None:
        """The hub writes the frame of one of the attempt's ``tools/call`` requests now:
        the call may have begun from here on, and never before (CS-34)."""
        ...


@dataclass(eq=False)
class Relay:
    """One attempt's relay on one connector connection."""

    identity: str
    attempt: str
    """The attempt's capability on the runtime's channel, never sent to the connector."""
    owner: Ownership
    servers: tuple[str, ...]
    target: Callable[[], RelayTarget | None]
    """The attempt's state while it runs; None while it is prepared."""
    in_flight: int = 0
    calls: set[str] = field(default_factory=set[str])
    """The model's calls whose requests are in flight on this relay."""


@dataclass(eq=False)
class Link:
    """One connection of a project's connector."""

    project: str
    token: bytes
    """The SHA-256 of the token the connection presented: the one current at its start."""
    socket: web.WebSocketResponse
    channel: Channel | None = None
    servers: tuple[str, ...] = ()
    ready: bool = False
    superseded: bool = False
    relays: dict[str, Relay] = field(default_factory=dict[str, Relay])
    by_attempt: dict[str, str] = field(default_factory=dict[str, str])
    in_flight: int = 0
    idle: asyncio.Event = field(default_factory=asyncio.Event)
    slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(CONNECTOR_CALLS))
    """The requests the hub may send this connection at once (``ConnectorHub.calls``)."""
    since: datetime | None = None
    """When it made its handshake."""
    superseded_at: datetime | None = None
    settled: asyncio.Event = field(default_factory=asyncio.Event)
    """Set once it made its handshake, or ended."""

    @property
    def closed(self) -> bool:
        """Its channel or its socket is closed, or closing: nothing more goes out on it."""
        return self.channel is None or self.channel.closed or self.socket.closed


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


class ConnectorHub:
    """The connectors of the projects ``registrations`` names, each by the file its owner
    writes (CS-10), and the relays of attempts' requests to them."""

    def __init__(
        self,
        registrations: Mapping[str, Path],
        *,
        image_revision: str,
        requests: RequestCheck | None = None,
        listings: WorkerListings | None = None,
        clock: Clock = SYSTEM_CLOCK,
        wait: float = CONNECTOR_WAIT,
        calls: int = CONNECTOR_CALLS,
        drain: float = RELAY_SECONDS,
        observed: Observer | None = None,
        closed: Callable[[str], str | None] | None = None,
        trouble: Trouble | None = None,
    ) -> None:
        self._files = dict(registrations)
        self.observed = observed
        self.closed = closed
        """Why control relays no call of a server now, or None: an ``oauth`` server whose
        connection needs reconnecting past its token's expiry (MC-58)."""
        self.trouble = trouble
        self._troubled: dict[tuple[str, str, tuple[str, ...]], float] = {}
        self._paused: dict[str, float] = {}
        """Each server whose new requests wait, until when (monotonic): a quiet-moment
        rotation of its connection's token (MC-57)."""
        self._resumed: dict[str, asyncio.Event] = {}
        self._flight: dict[str, int] = {}
        """Each server's requests in flight at its projects' connectors."""
        """What control does with each changed registration it reads: records the
        operator's approvals it shows (MC-43); None records nothing."""
        self.image_revision = image_revision
        self.requests, self.listings = requests, listings
        self.clock, self.wait, self.calls, self.drain = clock, wait, calls, drain
        self._links: dict[str, list[Link]] = {project: [] for project in registrations}
        self._current: dict[str, Link] = {}
        self._changed: dict[str, asyncio.Event] = {p: asyncio.Event() for p in registrations}
        self._down: set[str] = set()
        """Projects whose wait ran out: their next waits end at once until one connects."""
        self._away: dict[str, datetime] = {project: clock.now() for project in registrations}
        """Since when each project with no current connection has had none."""
        self._tasks: set[asyncio.Task[None]] = set()
        self._closing = False
        self._seen: dict[str, ConnectorRegistration] = {}
        """Each project's last registration read: only a change of it is observed."""

    @property
    def projects(self) -> frozenset[str]:
        return frozenset(self._files)

    def registration(self, project: str) -> ConnectorRegistration | None:
        path = self._files.get(project)
        found = read_registration(path) if path is not None else None
        if found is not None and found != self._seen.get(project):
            self._seen[project] = found
            if self.observed is not None:
                # An approval is the operator's, never the app's: control records that it
                # saw one (MC-43), at its first read of the owner's new registration.
                self.observed(project, found.servers, found.left_out, found.policy)
        return found

    def listed(self, project: str) -> frozenset[str]:
        """The servers the project's last registration read held for listings only, kept
        while it has none (its connector down, or being replaced), so that no run started
        meanwhile is offered one (MC-31)."""
        last = self._seen.get(project)
        return last.listed if last is not None else frozenset()

    def current(self, project: str) -> Link | None:
        """The project's connection that takes new relays, once handshaken and current."""
        link = self._current.get(project)
        if link is None or link.closed or link.superseded:
            return None
        registration = self.registration(project)
        if registration is None or not registration.presented(link.token):
            self._supersede(link)
            return None
        return link

    async def accept(self, request: web.Request) -> web.StreamResponse:
        """The ``/connector`` WebSocket: a project's connector, by its token (CS-9)."""
        project = request.headers.get(CONNECTOR_HEADER, "")
        header = request.headers.get("Authorization", "")
        supplied = header.removeprefix("Bearer ") if header.startswith("Bearer ") else ""
        digest = _digest(supplied)
        registration = self.registration(project) if project in self._files else None
        if registration is None or not registration.presented(digest):
            raise _closing(web.HTTPNotFound())
        if self._shared(project, digest):
            # Two projects registered with one token: neither connection could be told apart.
            _log.warning("project %s's connector token is registered for another project", project)
            raise _closing(web.HTTPNotFound())
        if request.headers.get(CONTROL_HEADER) != str(CONTROL_PROTOCOL):
            raise _closing(web.HTTPUnprocessableEntity(text="control protocol mismatch"))
        if self._closing:
            raise _closing(web.HTTPServiceUnavailable(text="control service is stopping"))
        if any(
            link.token == digest and not link.superseded and not link.closed
            for link in self._links[project]
        ):
            raise _closing(
                web.HTTPConflict(text="a connector of this project already holds the token")
            )
        socket = web.WebSocketResponse(max_msg_size=MAX_FRAME_BYTES, heartbeat=15)
        link = Link(project, digest, socket, slots=asyncio.Semaphore(self.calls))
        link.idle.set()
        link.channel = Channel(
            socket.send_str, lambda kind, value: self._handle(link, kind, value), clock=self.clock
        )
        self._links[project].append(link)
        try:
            await socket.prepare(request)
            self._spawn(self._handshake_bound(link))
            await serve_socket(socket, link.channel)
        finally:
            self._ended(link)
        return socket

    async def _handshake_bound(self, link: Link) -> None:
        """Close a connection that makes no handshake within ``HANDSHAKE_SECONDS``."""
        if await wait_or_sleep(self.clock, link.settled, HANDSHAKE_SECONDS):
            return
        if not link.ready and not link.closed:
            _log.warning("project %s's connector made no handshake in time: closed", link.project)
            await link.socket.close(code=WSCloseCode.POLICY_VIOLATION, message=b"no handshake")

    def _shared(self, project: str, digest: bytes) -> bool:
        """Whether another project's registration names the token of SHA-256 ``digest``."""
        for other in self._files:
            if other == project:
                continue
            found = self.registration(other)
            if found is not None and found.presented(digest):
                return True
        return False

    def _ended(self, link: Link) -> None:
        link.settled.set()
        links = self._links[link.project]
        if link in links:
            links.remove(link)
        if self._current.get(link.project) is link:
            del self._current[link.project]
            self._away.setdefault(link.project, self.clock.now())
            self._changed[link.project].set()

    def fence(self, project: str) -> None:
        """The project's owner unregistered it or replaced its token: the runtime manager's
        unregister (``ConnectorCredentials.unregister``), or the host launcher's fence,
        which removes or replaces the registration itself. The registration is read now,
        and each of the project's connections that does not hold the token it names is
        superseded at once, so that it takes no new relay and closes as soon as its relays
        in flight end, at most ``drain`` seconds from now (CS-30), rather than when
        something next asks for the project's connection (a call, a canary, a check or a
        status). A quiet project's fenced connector so ends at once, and its owner's
        retirement of it with it; a connection the registration names is left as it is."""
        registration = self.registration(project)
        for link in list(self._links.get(project, ())):
            if registration is None or not registration.presented(link.token):
                self._supersede(link)

    def _supersede(self, link: Link) -> None:
        """Send the connection no new relay; close it once its relays in flight end, at
        most ``drain`` seconds from now."""
        if link.superseded:
            return
        link.superseded, link.superseded_at = True, self.clock.now()
        if self._current.get(link.project) is link:
            del self._current[link.project]
            self._away.setdefault(link.project, self.clock.now())
        _log.info("project %s's connector connection is superseded", link.project)
        self._spawn(self._drained(link))

    async def _drained(self, link: Link) -> None:
        await wait_or_sleep(self.clock, link.idle, self.drain)
        await link.socket.close(message=b"superseded")

    async def _handle(self, link: Link, kind: Capability, value: JsonValue) -> JsonValue:
        if kind is Capability.HANDSHAKE:
            return self._handshake(link, value)
        if not link.ready:
            raise TransportError("denied", "connector handshake required")
        if kind is Capability.REPORT_MCP_LISTING and _named(value) is None:
            # A canary's listing or a check's: the connection's own project and servers,
            # and the policy revision of the registration it holds the token of.
            if link.superseded:
                raise TransportError("denied", "this connector connection is superseded")
            asked = typed(ListingReportRequest, value)
            registration = self.registration(link.project)
            policy = (
                registration.policy
                if registration is not None and registration.presented(link.token)
                else None
            )
            return payload(
                await report(
                    self.listings,
                    asked,
                    project=link.project,
                    servers=link.servers,
                    reporter="connector",
                    policy=policy,
                )
            )
        if kind not in (
            Capability.CONFIRM_REQUEST,
            Capability.REPORT_MCP_LISTING,
            Capability.PUBLISH_MCP_BINARY,
        ):
            raise TransportError("denied", "a connector's channel carries no such capability")
        relay = self._relay_in_flight(link, value)
        if kind is Capability.CONFIRM_REQUEST:
            reply = await confirm(self.requests, relay.owner.project, value)
            target = relay.target()
            if typed(RequestConfirmed, reply).confirmed and target is not None:
                asked = typed(RequestConfirmation, value)
                target.confirmed[asked.request] = HeldCall(
                    relay.owner.project, asked.server, asked.method, asked.tool, asked.arguments
                )
            return reply
        if kind is Capability.PUBLISH_MCP_BINARY:
            asked = typed(BinaryResult, value)
            target = relay.target()
            if target is None or asked.call not in relay.calls:
                raise TransportError("denied", "no call of the relay is in flight")
            return await target.publish(value, source="connector")
        owner = relay.owner
        return payload(
            await report(
                self.listings,
                typed(ListingReportRequest, value),
                project=owner.project,
                servers=relay.servers,
                reporter="connector",
                session=owner.session,
                run=owner.run,
            )
        )

    def _handshake(self, link: Link, value: JsonValue) -> JsonValue:
        if link.ready:
            raise TransportError("conflict", "the connector already made its handshake")
        hello = typed(ConnectorHello, value)
        registration = self.registration(link.project)
        if registration is None or not registration.presented(link.token):
            raise TransportError("denied", "the connector's registration was superseded")
        if (
            hello.project != link.project
            or hello.image_revision != self.image_revision
            or set(hello.servers) != set(registration.servers)
        ):
            raise TransportError("conflict", "connector project, image or servers mismatch")
        link.servers, link.ready = tuple(sorted(registration.servers)), True
        link.since = self.clock.now()
        link.settled.set()
        previous = self._current.get(link.project)
        if previous is not None and previous is not link:
            self._supersede(previous)
        self._current[link.project] = link
        self._down.discard(link.project)
        self._away.pop(link.project, None)
        self._changed[link.project].set()
        _log.info("project %s's connector connected", link.project)
        return payload(ConnectorReady(project=link.project, servers=link.servers))

    def _relay_in_flight(self, link: Link, value: JsonValue) -> Relay:
        named = _named(value)
        relay = link.relays.get(named) if named is not None else None
        if relay is None or relay.in_flight == 0:
            raise TransportError("denied", "relay is absent, released or not in flight here")
        return relay

    async def connected(self, project: str) -> bool:
        """Whether ``project``'s connector is connected, waited for once within ``wait``, and
        not at all while a wait for it ran out and none connected since: what a run waits
        for before it lists its servers (CS-34)."""
        try:
            await self._link(project)
        except ConnectorError:
            return False
        return True

    def available(self, project: str) -> bool:
        """Whether ``project``'s connector is connected now."""
        return self.current(project) is not None

    async def list_tools(self, project: str, server: str) -> Listing:
        """One bounded listing of ``server``'s tools by ``project``'s connector, for a canary
        or the user's check: never a tool call, sent only on a connection that is current
        as it is sent, a wait for a slot of it included, and in no relay, so the
        connector's report of it is bound to its project and servers. Every failure is a
        status, as the runtime's (``RuntimeSource``)."""
        if self.closed is not None and self.closed(server) is not None:
            return Listing("unavailable", error_kind="reconnect_needed")
        deadline = self.clock.monotonic() + LIST_SECONDS
        while True:
            # A pause of the server's calls holds its listings too, as its token is rotated
            # (MC-57), and a listing that waited for a slot checks it again, as a call does.
            if not await self._quiet(server, deadline):
                return Listing("unavailable", error_kind="connector_unavailable")
            link = self.current(project)
            if link is None or link.channel is None:
                return Listing("unavailable", error_kind="connector_unavailable")
            if server not in link.servers:
                return Listing("unavailable", error_kind="undeclared_server")
            # A slot first, outside the listing's own bound: a connector busy with relays is
            # said to be so, not to be slow to list.
            if not await _acquire(self.clock, link.slots, LIST_SECONDS):
                return Listing("unavailable", error_kind="connector_busy")
            if self.current(project) is not link:
                # Fenced, superseded or gone as it waited: nothing goes out on a connection
                # that only drains (CS-30), and nothing was sent.
                link.slots.release()
                return Listing("unavailable", error_kind="connector_unavailable")
            if not self._is_paused(server):
                break
            link.slots.release()
        try:
            try:
                self._flight[server] = self._flight.get(server, 0) + 1
                async with asyncio.timeout(LIST_SECONDS + MARGIN):
                    value = await link.channel.request(
                        Capability.LIST_MCP_TOOLS, payload(ToolListing(server=server)), timeout=None
                    )
            finally:
                self._flight[server] -= 1
                link.slots.release()
            listed = typed(ToolsListed, value)
        except TimeoutError:
            return Listing("timeout", error_kind="timeout")
        except (ConnectionError, RuntimeError):
            # The write failed once the frame was being written, as a call's can.
            return Listing("unavailable", error_kind="connector_lost")
        except TransportError:
            return Listing(
                "unavailable", error_kind="connector_lost" if link.closed else "connector_refused"
            )
        except ValidationError:
            return Listing("unavailable", error_kind="malformed_listing")
        return Listing(listed.status, listed.tool_count, listed.digest, listed.error_kind)

    def status(self) -> dict[str, ProjectConnector]:
        """Each project's connector as control sees it now: its current connection, since
        when, or since when it has had none, and the superseded connections that still
        drain, with their relays' requests in flight (CS-20)."""
        found: dict[str, ProjectConnector] = {}
        for project in sorted(self._files):
            current = self.current(project)
            draining = tuple(
                Draining(since=link.superseded_at, requests=link.in_flight)
                for link in self._links[project]
                if link.superseded and not link.closed and link.superseded_at is not None
            )
            found[project] = ProjectConnector(
                connected=current is not None,
                since=current.since if current is not None else self._away.get(project),
                draining=draining,
            )
        return found

    async def _link(self, project: str, deadline: float | None = None) -> Link:
        """The project's current connection, waited for until ``deadline`` (``wait`` from
        now by default) once, and at once while a wait for it ran out and none connected
        since, or while control stops."""
        if project not in self._files:
            raise ConnectorError("connector_unavailable", "the project has no connector", UNSENT)
        if deadline is None:
            deadline = self.clock.monotonic() + self.wait
        while True:
            if self._closing:
                raise ConnectorError(
                    "connector_unavailable", "the control service is stopping; nothing was sent",
                    UNSENT,
                )  # fmt: skip
            link = self.current(project)
            if link is not None:
                return link
            remaining = deadline - self.clock.monotonic()
            if project in self._down or remaining <= 0:
                self._down.add(project)
                raise ConnectorError(
                    "connector_unavailable",
                    "the project's connector sandbox is not running; nothing was sent",
                    UNSENT,
                )
            changed = self._changed[project]
            changed.clear()
            await wait_or_sleep(self.clock, changed, remaining)

    def _relay(
        self,
        link: Link,
        attempt: str,
        owner: Ownership,
        target: Callable[[], RelayTarget | None],
    ) -> Relay:
        identity = link.by_attempt.get(attempt)
        if identity is not None:
            return link.relays[identity]
        identity = "relay-" + secrets.token_hex(24)
        relay = Relay(identity, attempt, owner, link.servers, target)
        link.relays[identity] = relay
        link.by_attempt[attempt] = identity
        return relay

    async def request(
        self,
        project: str,
        attempt: str,
        owner: Ownership,
        target: Callable[[], RelayTarget | None],
        *,
        server: str,
        method: str,
        params: Mapping[str, object],
        session: str,
        run: str | None,
        call: str | None,
    ) -> McpAnswer:
        """One MCP request of ``attempt`` (of ``owner.project``) on its project's
        connector, within one ``wait`` for a connector and a slot of it. Nothing is sent
        while no connector of the project is connected and current; a call has begun only
        once its frame is written, which the attempt hears just before
        (``RelayTarget.sending``); a request whose answer is lost once its frame was being
        written is ``connector_lost`` when the connection went, else, for a call,
        ``no_usable_answer``."""
        if owner.project != project:
            raise ConnectorError("denied", "the attempt is not this connector's project")
        if self.closed is not None and (why := self.closed(server)) is not None:
            raise ConnectorError("reconnect_needed", f"{why}; nothing was sent", UNSENT)
        deadline = self.clock.monotonic() + self.wait
        while True:
            if not await self._quiet(server, deadline):
                raise ConnectorError(
                    "connector_unavailable", "the server's calls are paused while its token "
                    "is rotated; nothing was sent", UNSENT,
                )  # fmt: skip
            link = await self._link(project, deadline)
            if not await _acquire(self.clock, link.slots, deadline - self.clock.monotonic()):
                raise ConnectorError(
                    "connector_unavailable", "the project's connector is busy; nothing was sent",
                    UNSENT,
                )  # fmt: skip
            # The registration is read again for each new relay, a request that waited for
            # a slot included: one whose connection went, or whose token was superseded,
            # meanwhile waits for the project's next connector instead (CS-10, CS-29); and
            # one whose server's calls were paused meanwhile waits for the pause's end.
            if self.current(project) is link and not self._is_paused(server):
                break
            link.slots.release()
        registration = self.registration(project)
        if registration is not None and server in registration.listed:
            # Held for listings only (MC-31): the canaries and the user's check list it, and
            # no run's request goes out, whatever the run was offered while it was down.
            link.slots.release()
            raise ConnectorError(
                LISTED, "the project's connector holds the server for listings only, awaiting "
                "its classification; nothing was sent",
            )  # fmt: skip
        if server not in link.servers or registration is None or server not in registration.served:
            link.slots.release()
            raise ConnectorError(
                "undeclared_server", "the project's connector serves no such server; nothing "
                "was sent",
            )  # fmt: skip
        relay = self._relay(link, attempt, owner, target)
        try:
            try:
                asked = McpRequest(
                    attempt=relay.identity,
                    call=call,
                    server=server,
                    method=cast(Any, method),
                    params=cast(dict[str, JsonValue], dict(params)),
                    session=session,
                    run=run,
                )
            except ValueError:
                raise ConnectorError("unavailable", "the MCP request cannot be relayed") from None
            relay.in_flight += 1
            link.in_flight += 1
            self._flight[server] = self._flight.get(server, 0) + 1
            link.idle.clear()
            if call is not None:
                relay.calls.add(call)
            assert link.channel is not None  # noqa: S101 - set before the link is current
            if method == "tools/call" and (sent := target()) is not None:
                # The call has begun only from here: the channel writes its frame at once.
                sent.sending()
            try:
                answered = await link.channel.request(
                    Capability.MCP_REQUEST, payload(asked), timeout=RELAY_SECONDS
                )
            except (ConnectionError, RuntimeError):
                # The write failed once the frame was being written: the transport may have
                # taken it before a wait to drain failed, so the connector may hold the
                # request and make it. The link was current, and so open, just before.
                raise ConnectorError(
                    "connector_lost",
                    "the connector's connection was lost as the request was sent"
                    + (": the call may have been made" if method == "tools/call" else ""),
                    LOST,
                ) from None
            except TransportError as error:
                if link.closed:
                    raise ConnectorError(
                        "connector_lost",
                        "the connector's connection was lost"
                        + (": the call may have been made" if method == "tools/call" else ""),
                        LOST,
                    ) from None
                if method == "tools/call" and error.kind not in ("denied", "invalid_request"):
                    raise ConnectorError(
                        "no_usable_answer", "the connector's answer was lost"
                    ) from None
                raise ConnectorError(
                    "unavailable", f"the connector did not make the request ({error.kind})"
                ) from None
            finally:
                relay.in_flight -= 1
                link.in_flight -= 1
                self._flight[server] -= 1
                if call is not None:
                    relay.calls.discard(call)
                if link.in_flight == 0:
                    link.idle.set()
        finally:
            link.slots.release()
        try:
            answer = typed(McpAnswer, answered)
        except ValidationError:
            # The connector answered, but not an answer: a call may have been made.
            kind = "no_usable_answer" if method == "tools/call" else "unavailable"
            raise ConnectorError(kind, "the connector's answer is malformed") from None
        if answer.failure is not None and answer.failure.kind in TROUBLE:
            self._troubled_by(project, server, answer.failure.kind, answer.failure.scopes)
        return answer

    def pause(self, server: str, seconds: float) -> int:
        """Hold the server's new requests, from every project's connector, for at most
        ``seconds`` from now, as a quiet-moment rotation of its connection's token asks
        (MC-57): they wait within their own bound (``wait``), and the pause ends at its
        time whatever happens to whoever asked it. The server's requests in flight now."""
        self._paused[server] = self.clock.monotonic() + seconds
        self._resumed.setdefault(server, asyncio.Event()).clear()
        return self._flight.get(server, 0)

    def resume(self, server: str) -> int:
        """End the server's pause: its waiting requests go on. Its requests in flight."""
        self._paused.pop(server, None)
        self._resumed.setdefault(server, asyncio.Event()).set()
        return self._flight.get(server, 0)

    def paused(self, server: str) -> bool:
        return self._is_paused(server)

    def _is_paused(self, server: str) -> bool:
        until = self._paused.get(server)
        if until is not None and until <= self.clock.monotonic():
            self.resume(server)
            return False
        return until is not None

    async def _quiet(self, server: str, deadline: float) -> bool:
        """Wait while the server's calls are paused, until ``deadline`` at most: whether
        they are not paused now."""
        while self._is_paused(server):
            until = min(self._paused[server], deadline)
            remaining = until - self.clock.monotonic()
            if remaining <= 0 and until >= deadline:
                return False
            await wait_or_sleep(
                self.clock, self._resumed.setdefault(server, asyncio.Event()), max(remaining, 0)
            )
        return True

    def _troubled_by(self, project: str, server: str, kind: str, scopes: tuple[str, ...]) -> None:
        """Have control record a refusal of a live connection's token (MC-58), at most once
        a ``TROUBLE_SECONDS`` for the same server, kind and scopes."""
        if self.trouble is None:
            return
        key = (server, kind, scopes)
        now = self.clock.monotonic()
        if now - self._troubled.get(key, -TROUBLE_SECONDS) < TROUBLE_SECONDS:
            return
        self._troubled[key] = now
        if len(self._troubled) > 1024:
            self._troubled = {key: now}
        self._spawn(_recorded(self.trouble, project, server, kind, scopes))

    def release(self, attempt: str) -> None:
        """Forget ``attempt``'s relays at once, so that no callback naming one is taken
        again, and tell each connector it may close their clients (``mcp_release``)."""
        for links in self._links.values():
            for link in list(links):
                identity = link.by_attempt.pop(attempt, None)
                if identity is None:
                    continue
                link.relays.pop(identity, None)
                if not link.closed:
                    self._spawn(self._released(link, identity))

    async def _released(self, link: Link, identity: str) -> None:
        # A courtesy, which the attempt's end does not wait for: the connector forgets the
        # least recently used client anyway.
        assert link.channel is not None  # noqa: S101 - a link that is not closed has one
        with contextlib.suppress(TransportError):
            await link.channel.request(
                Capability.MCP_RELEASE, payload(Attempt(attempt=identity)), timeout=RELEASE_SECONDS
            )

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def close(self) -> None:
        """Close every connector's connection, as control stops: their relays end with it,
        and each connector exits (CS-31, CS-35)."""
        self._closing = True
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        links = [link for found in self._links.values() for link in found]
        await asyncio.gather(
            *(
                link.socket.close(code=WSCloseCode.GOING_AWAY, message=b"control stopping")
                for link in links
            ),
            return_exceptions=True,
        )


@dataclass(frozen=True)
class ConnectorSource:
    """The canary runner's ``ListingSource`` for one project's connector: each listing
    asked of that connector now (``ConnectorHub.list_tools``), never waited for."""

    hub: ConnectorHub
    project: str

    async def list(self, server: str) -> Listing:
        return await self.hub.list_tools(self.project, server)


@dataclass(frozen=True, slots=True)
class Draining:
    """A superseded connection with requests still in flight (``ConnectorHub.status``)."""

    since: datetime
    requests: int


@dataclass(frozen=True, slots=True)
class ProjectConnector:
    """A project's connector as control sees it (``ConnectorHub.status``): whether one is
    connected and current, since when it is, or since when none has been, and the
    superseded connections that still drain."""

    connected: bool
    since: datetime | None
    draining: tuple[Draining, ...] = ()


async def _recorded(
    trouble: Trouble, project: str, server: str, kind: str, scopes: tuple[str, ...]
) -> None:
    try:
        await asyncio.to_thread(trouble, project, server, kind, scopes)
    except Exception:
        _log.exception("server %s's refusal of its token could not be recorded", server)


def _closing(refusal: web.HTTPException) -> web.HTTPException:
    """``refusal``, closing its connection once answered: a refused client keeps no socket
    of the listener's open for its next try."""
    refusal.force_close()
    return refusal


def _named(value: JsonValue) -> str | None:
    if not isinstance(value, dict):
        return None
    named = value.get("attempt")
    return named if isinstance(named, str) else None


async def _acquire(clock: Clock, slots: asyncio.Semaphore, seconds: float) -> bool:
    """Take one of ``slots`` within ``seconds`` of ``clock`` time: True when the caller
    holds one, which it releases. A slot is held only by a request that took it and has
    not ended, whatever ends the wait (CS-14): one taken as the wait runs out is the
    caller's, and when the caller is cancelled as it waits (a Stop, a listing's own bound),
    what the wait took or was granted goes back, and the cancel goes on, never taken for
    the wait running out."""
    if not slots.locked():
        await slots.acquire()  # at once: a free slot is taken without a wait
        return True
    task = asyncio.ensure_future(slots.acquire())
    done = asyncio.Event()
    task.add_done_callback(lambda _: done.set())
    try:
        await wait_or_sleep(clock, done, seconds)
    except BaseException:
        if not task.done():
            task.cancel()  # a slot granted to it but not yet taken goes back with it
        elif not task.cancelled():
            slots.release()
        raise
    if task.done():
        return not task.cancelled()
    task.cancel()  # its wait ran out: as above, a slot granted to it goes back
    return False
