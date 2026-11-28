# SPDX-License-Identifier: MIT
"""MCP connectors for the agent: one run's connector tools, admitted by the host and made
by the confined runtime's own client (D98, ``confinement.connector_calls``, D-08).

The agent runtime's client reaches each declared server through OpenShell's proxy, whose
native ``protocol: mcp`` rules and the policy middleware decide each request for the
project; the client, the provider's placeholders and the compiled endpoints are in the
runtime's sandbox (``mcp_direct``). The MCP proxy that stood there before retired on
2026-10-26 (docs/MCP-CONNECTORS.md). ``Connectors`` takes any ``McpClient``.

``Connectors`` are one run's connector tools (the decisions of 2026-10-14):

- listed at the run's start from each configured server, within a deadline, a failed
  listing tried again twice, a second and then two seconds later (a timeout is not), under
  the names the server lists, which for a portal such as crypto-research-mcp carry its
  prefix. A name a model cannot call, one another server's tool has, or one the harness
  gives its own tools (whether this run has them or not) is left out and logged, and
  so is a server's tool past the per-server cap;
- offered as an index (lab 39, B5): every tool's name and one-line purpose, grouped by
  the server behind it, with the operator's word on what each server is for, in the
  description of the harness's ``mcp_tools`` tool, which loads named tools into the
  run's tools for the rest of the run. Every schema at every call cost about 17,000
  tokens for crypto-research-mcp's 72 tools. A query lists the tools that match it well,
  with their purposes, and loads none: loading a query's best matches loaded ten
  unrelated schemas for a search that had no match (lab 40, B4);
- a server whose listing still failed is unavailable, not empty: the index says so, with
  the reason, the first ``mcp_tools`` call lists it once more, and the run's record and
  its ``started`` event keep it (lab 41, B4: one failed listing left a run without
  connectors, and nothing said so);
- each with the effect class ``effect``, so the plan fence applies. Each listed tool
  also has the D96 class the host gives it (``ToolClassSource``, DA-7), never one the
  listing says: the host digests each listed tool as the pins do (``tool_digest``) and asks
  the worker for the class the project's classification in force gives that name with
  that pin, with whether a call of it asks a person first. A drifted, unpinned or
  unclassified tool, and every tool when the worker does not answer, has none. The tool
  keeps it, each call's record names it with its reach
  (``delegation.effects.connector_reach``), and a delegated run's fence reads it, asking
  again before each call it decides (``classed``), so a revision accepted during a run
  applies from its next call (D99);
- offered to main and delegated runs alike (DA-3, DA-7), through one client: every
  request names the session in ``Sandbox-Science-Session`` and the run that made it in
  ``Sandbox-Science-Run`` (DA-4), which the policy middleware records as attribution
  only. A delegated check is offered only the tools classed ``read`` (DA-1, PD-33), and a
  task only those its brief's narrowing and every one above it admit (DA-6,
  ``delegation.narrowing``): a server none of them names is not listed;
- what a server says about a tool is untrusted. Its description loses control and
  invisible characters, is bounded and is framed as the server's. Its input schema is
  rebuilt from structural keywords only, with no text but property names and bounded
  enum values; a schema that does not fit falls back to an empty object schema;
- a refusal comes back as the tool's error with its reason. ``approval_required``
  says the call waits for the user's answer in the workspace, and the agent calls again
  later, with the same arguments, which the client sends in one order;
- a call sent whose answer cannot be read is ``no_usable_answer``, or ``connector_lost``
  when its project's connector sandbox lost its connection with the call in flight
  (docs/specs/connector-sandboxes.md, CS-34): the server may have done the work, so the
  harness leaves its intent pending for reconciliation. Whether a connection was lost, or
  a request not sent for want of one, is control's hub's word alone (``CONNECTION`` in the
  error's data), never a kind a connector or a server names;
- a result whose brackets nest deeper than ``MAX_NESTING`` is ``result_too_nested``, and
  its text is neither shown nor kept: the archive's readers parse what it keeps
  (``jsontext``);
- with a ``BinarySink`` (``mcp_binaries``), each image, audio block or blob of a result
  is withheld (``policy.mcp_answers``) and kept as an artifact, and the model sees the
  sink's note naming it instead; the toolbox bounds the text as it bounds any tool result;
- what a server returns is untrusted too: a result's text, and a tool error's, loses the
  characters a description loses (``clean``), the call's record counting them
  (``hidden_removed``), and a result's text follows the platform's line that frames it as
  the server's data, not instructions (``notices.CONNECTOR_RESULT``), which the readers of
  kept results take off (``notices.unframed``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final, Protocol, cast

from sandbox_science.policy.mcp_answers import binary_contents, withhold_binary
from sandbox_science.policy.mcp_wire import tool_digest

from . import jsontext
from .delegation.effects import EFFECT_CLASSES, connector_reach
from .delegation.narrowing import Narrowing
from .documents.agent_text import hidden_characters
from .effects import UnknownEffectError
from .mcp_binaries import BinarySink
from .model import ToolSpec
from .notices import CONNECTOR_RESULT
from .purpose import offered
from .worker_client import dump

_log = logging.getLogger(__name__)

PROTOCOL: Final = "2025-11-25"
"""The MCP revision the client speaks to servers."""
SESSION_HEADER: Final = "Sandbox-Science-Session"
"""Names the session whose agent made a call, which the policy middleware records
(docs/MCP-CONNECTORS.md)."""
RUN_HEADER: Final = "Sandbox-Science-Run"
"""Names the run whose agent made a call (DA-4): a main run's or a delegated run's name, as
its record is kept. The middleware records it; it is never part of a key."""
MAX_ANSWER_BYTES: Final = 8 * 1024 * 1024
MAX_DESCRIPTION: Final = 4000
"""Characters of a tool's description a run keeps: the longest a portal server writes
(the library's find_papers, 3,943 characters, with its vocabularies at the end) fits."""
MAX_SCHEMA_BYTES: Final = 16 * 1024
MAX_VALUE_TEXT: Final = 1024
"""Characters of enum and const text one tool's schema keeps."""
PURPOSE_CHARS: Final = 60
"""Characters of a tool's one-line purpose in the index."""
MAX_LOAD: Final = 16
"""Tools one ``mcp_tools`` call loads by name."""
MAX_MATCHES: Final = 8
"""Tools one ``mcp_tools`` query lists."""
_COMMON: Final = frozenset(
    {"a", "an", "and", "by", "for", "in", "mcp", "of", "on", "or", "the", "to", "tool", "tools"}
)
"""Words a query says without saying what it wants."""
MAX_ABOUT: Final = 200
"""Characters of the operator's word on what a server is for."""
MAX_INDEX_CHARS: Final = 16_000
"""Characters of the index's tool lines; past them, tools are found with a query."""
MAX_GROUPS: Final = 32
"""Servers behind one configured server that the index names."""
MAX_LOADED_CHARS: Final = 100_000
"""Characters of descriptions and schemas a run loads: past them, a load is refused,
and the run goes on with the tools it has rather than ending at its context limit."""
MAX_QUERY: Final = 200
"""Characters of an ``mcp_tools`` query."""
MAX_PAGES: Final = 50
MAX_TOOLS_PER_SERVER: Final = 128
MAX_TOOLS: Final = 256
MAX_SPEC_BYTES: Final = 512 * 1024
"""All connector tools' descriptions and schemas together, as the model gets them."""
LIST_SECONDS: Final = 15.0
"""How long listing one server's tools may take at a run's start."""
LIST_ATTEMPTS: Final = 3
"""Listings of a server at a run's start, while each fails at once."""
LIST_BACKOFF: Final = 1.0
"""Seconds before the second listing of a server; each later one waits twice as long."""
MAX_FAILURE: Final = 300
"""Characters of the reason a server's listing failed."""
CALL_SECONDS: Final = 330.0
"""How long one call may take, from start to end."""
MAX_NESTING: Final = 200
"""How deep a result's brackets may nest, outside its strings, for its text to be kept."""
NAME: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
"""A tool name a model can call, and that a run's records can hold."""


class ConnectorError(Exception):
    """A request was refused, or the server could not be reached; ``kind`` is its reason."""

    def __init__(self, kind: str, message: str, data: Mapping[str, object] | None = None) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind, self.message, self.data = kind, message, dict(data or {})


CONNECTION: Final = "connection"
"""The key of ``ConnectorError.data`` that control's hub alone sets: ``lost`` for a request
sent on a connector connection that went before its answer came, its effect unknown, and
``unsent`` for one never sent, for want of a connected connector or a free slot of one. A
kind a connector, a server or the middleware names never says either (CS-34)."""


def connection_lost(error: ConnectorError) -> bool:
    """Whether the hub sent ``error``'s request on a connection that went before its
    answer: its effect is unknown, and a read may be sent once more."""
    return error.data.get(CONNECTION) == "lost"


def connection_unreached(error: ConnectorError) -> bool:
    """Whether the hub found the project's connector not connected for ``error``'s request,
    or lost it: a listing of it is tried again once the connector is back."""
    return error.data.get(CONNECTION) in ("lost", "unsent")


def encode_message(message: Mapping[str, object]) -> bytes:
    """A message with its keys sorted, so the same arguments are the same request: a call
    approved for the operator matches it when it comes again. A message JSON cannot hold
    is never sent (``not_sent``)."""
    try:
        return json.dumps(message, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError) as exc:
        raise ConnectorError(
            "not_sent", f"the arguments cannot be sent as JSON ({type(exc).__name__})"
        ) from None


def clean(text: str) -> str:
    """``text`` a server wrote without any character a person may not see, stripped
    rather than refused: controls but line breaks and tabs, format, private-use and
    unassigned characters, line and paragraph separators, and every Default_Ignorable
    code point (``agent_text.hidden_characters``, threat model A3)."""
    return cleaned(text)[0]


def cleaned(text: str) -> tuple[str, int]:
    """``text`` as ``clean`` makes it, and how many characters that removed."""
    hidden = {index for index, _ in hidden_characters(text)}
    if not hidden:
        return text, 0
    kept = "".join(char for index, char in enumerate(text) if index not in hidden)
    return kept, len(hidden)


@dataclass(frozen=True)
class ConnectorTool:
    """A tool of a configured server, as offered to the model."""

    server: str
    spec: ToolSpec
    purpose: str = ""
    """The first line of what the server says it does, bounded: the index shows it."""
    effect_class: str | None = None
    """The tool's D96 class as the host took it (``ToolClassSource``), or None: no class,
    which the fence treats as outward."""
    escalates: bool = False
    """The policy escalates a call of it by name, as the host took it; False otherwise. A
    delegated run's fence lets such a call through, to be held for the user, under a draft
    plan (D99)."""
    digest: str = ""
    """The listed tool's digest as the pins compute it (``mcp_wire.tool_digest``); empty
    for a tool that cannot be digested, which never has a class."""
    confirmed: bool = False
    """Whether the trusted side answered for its class (a class, or none); False while it
    could not be asked, so it is asked again at the next call."""

    @property
    def group(self) -> str:
        """The index's key for the server the tool is under: behind a portal, the
        configured server and the server the tool's name starts with, a prefix with a
        hyphen (``crypto-research-mcp/e-print-mcp``); otherwise the configured server.
        A server chooses its tools' names, so the key always says which configured
        server it was."""
        head, separator, _ = self.spec.name.partition("_")
        return f"{self.server}/{head}" if separator and "-" in head else self.server

    @property
    def cost(self) -> int:
        """Characters of its description and schema, as the listing's bound counts them."""
        return len(self.spec.description) + len(json.dumps(self.spec.parameters))

    @property
    def sha256(self) -> str:
        """The SHA-256 of the spec the model is given, with the ``purpose_note`` every
        tool is offered with (Purpose 1), which the run's record keeps."""
        given = offered(self.spec)
        spec = {
            "name": given.name,
            "description": given.description,
            "parameters": given.parameters,
        }
        return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()


def heading(key: str) -> str:
    """How the index names a server: ``e-print-mcp (via crypto-research-mcp)``."""
    server, _, behind = key.partition("/")
    return f"{behind} (via {server})" if behind else server


def _tools(count: int) -> str:
    return f"{count} tool{'' if count == 1 else 's'}"


def purpose(description: object) -> str:
    """A server's description of a tool cut to its first sentence or line, cleaned and
    bounded, for the index."""
    if not isinstance(description, str):
        return ""
    text = " ".join(clean(description).split())
    for end in (". ", "; ", " - "):
        if end in text:
            text = text[: text.index(end) + (1 if end == ". " else 0)]
            break
    return text if len(text) <= PURPOSE_CHARS else text[: PURPOSE_CHARS - 1].rstrip() + "…"


@dataclass(frozen=True, slots=True)
class TrustedClass:
    """A listed tool's class as the trusted side gives it: the D96 class and whether a call
    of it by name asks a person first."""

    effect: str
    escalates: bool = False


class ToolClassSource(Protocol):
    """Where the host takes listed tools' classes from: the project's classification in
    force, on the trusted side (``confinement.listings.WorkerToolClasses``, DA-7)."""

    async def classes(
        self, asked: Mapping[str, Mapping[str, str]], *, session: str
    ) -> Mapping[str, Mapping[str, TrustedClass]]:
        """For each server ``asked`` names (with its tools, name to digest) that the trusted
        side answered, the class of each tool that has one, for a call in ``session``; a
        tool left out has none, and a server left out was not answered. Never raises for an
        unanswered question: it answers nothing."""
        ...


class McpClient(Protocol):
    """What ``Connectors`` asks of its client: one that reaches declared servers through
    OpenShell (``mcp_direct``), or, on the host, the relay to the runtime's
    (``confinement.connector_calls``). A refusal is a ``ConnectorError`` whose kind is its
    reason, and a held call's names its permission request in ``data["request"]``. Its
    listings' word on a tool's class is never taken (``ToolClassSource``)."""

    async def request(
        self,
        server: str,
        method: str,
        params: Mapping[str, object],
        *,
        session: str,
        run: str | None = None,
    ) -> dict[str, Any]:
        """``method``'s result from ``server``; ``session`` names the asking session and
        ``run`` the run that asks (DA-4)."""
        ...


class Connectors:
    """One run's connector tools, from the configured ``servers`` (see the module)."""

    def __init__(
        self,
        client: McpClient,
        servers: Sequence[str],
        *,
        session: str,
        run: str | None = None,
        reads_only: bool = False,
        list_seconds: float = LIST_SECONDS,
        about: Mapping[str, str] | None = None,
        shown: Sequence[str] | None = None,
        disabled: Callable[[], frozenset[str]] | None = None,
        on_approval: Callable[[dict[str, object] | None], Awaitable[None]] | None = None,
        binaries: BinarySink | None = None,
        narrowing: Narrowing | None = None,
        classes: ToolClassSource | None = None,
        on_supersede: Callable[[int, int], Awaitable[None]] | None = None,
        available: Callable[[], bool] | None = None,
    ) -> None:
        self.narrowing = narrowing
        """A delegated task's narrowing (DA-6): only the tools every level admits are
        offered, and a server no level names is not listed."""
        self.client, self.session = client, session
        self.servers = tuple(
            server
            for server in dict.fromkeys(servers)
            if narrowing is None or narrowing.admits_server(server)
        )
        self.run = run
        """The run whose calls these are, named on every request (DA-4)."""
        self.classes = classes
        """Where the listed tools' classes come from; without it, none has a class."""
        self.reads_only = reads_only
        """Offer only the tools classed ``read``, and call only those still classed so: a
        delegated check's (DA-1)."""
        self.disabled = disabled
        self.on_approval = on_approval
        self.binaries = binaries
        """Keeps a result's binary items (as artifacts) and words the note that replaces
        each; without it, they are not shown and not kept."""
        """Hears that a call waits for the user's answer to its permission request, and
        that the wait ended (``None``). With it, a call that needs approval waits in place,
        retried as it was made, until the request is answered or times out; without it,
        the call fails at once and the agent is told to call it again later."""
        """The servers the project's user turned off, read again before each call, so a
        server turned off during a run takes no more of its calls."""
        self.list_seconds = list_seconds
        self.tools: dict[str, ConnectorTool] = {}
        self.about = {
            name: " ".join(clean(text).split())[:MAX_ABOUT] for name, text in (about or {}).items()
        }
        """The operator's word on what each server is for, by its index key: a configured
        server's name, or ``SERVER/BEHIND`` for one behind it (``ConnectorTool.group``)."""
        self.shown = None if shown is None else frozenset(shown)
        """The servers, by index key, whose tools the index lists one by one; ``None``
        lists every server's. The others' tools are found with a query."""
        self.counts: dict[str, int] = {}
        """How many tools each configured server offers."""
        self.refused: set[str] = set()
        """Names more than one configured server listed: none of them is offered."""
        self.loaded: list[str] = []
        """The tools loaded into the run, in order."""
        self.loaded_chars = 0
        self.failed: dict[str, str] = {}
        """The configured servers whose listing failed, with why: unavailable, not empty."""
        self.relisted: list[str] = []
        """The servers a later listing reached, after the run's start."""
        self.calls: dict[str, dict[str, dict[str, int]]] = {}
        """The run's calls by server and tool, each counted by outcome: ``ok``, the
        error kind its record names, or ``unknown`` for one whose effect is unknown."""
        self.taken: set[str] = set()
        self.retried: set[str] = set()
        """The servers whose own one more try in the run was made."""
        self.narrowed: set[str] = set()
        """Listed tools the narrowing leaves out: loading one is ``not_permitted``."""
        self.on_supersede = on_supersede
        """Has the worker withdraw a held call's request when its retry is refused naming a
        later one, the request it then waits on (docs/specs/connector-sandboxes.md, CS-37)."""
        self.available = available
        """Whether the project's connector is connected now, on connector sandboxes: a
        server its absence left unlisted is listed again once it is (CS-34)."""
        self.unreached: set[str] = set()
        """Failed servers whose listing found the project's connector not connected."""
        self.relisted_at: float | None = None

    @property
    def specs(self) -> list[ToolSpec]:
        return [tool.spec for tool in self.tools.values()]

    async def load(self, taken: Iterable[str] = ()) -> None:
        """List each server's tools. A server that cannot be listed in time offers none,
        and the run goes on without it; ``taken`` names tools the harness keeps."""
        self.taken = set(taken)
        listings: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for server in self.servers:
            listed = await self._listed(server, LIST_ATTEMPTS)
            if listed is not None:
                listings[server] = self._kept(server, listed, self.taken)
        self._register(listings, *await self._classes_of(listings))

    async def relist(self) -> list[str]:
        """List once more each server whose listing failed: once in the run for a failure of
        the server's own, each server its own try, and, for one its project's connector was
        not connected for (CS-34), whenever it is connected now, at most once every
        ``RELIST_SECONDS``, which leaves it its own try should its connector then answer
        for it with a failure. The servers that answered now, whose tools join the index."""
        due = [
            server
            for server in self.failed
            if server not in self.unreached and server not in self.retried
        ]
        self.retried.update(due)
        waiting = [server for server in self.failed if server in self.unreached]
        now = asyncio.get_running_loop().time()
        if (
            waiting
            and self.available is not None
            and self.available()
            and (self.relisted_at is None or now - self.relisted_at >= RELIST_SECONDS)
        ):
            self.relisted_at = now
            due.extend(waiting)
        if not due:
            return []
        listings: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for server in due:
            listed = await self._listed(server, 1)
            if listed is not None:
                listings[server] = self._kept(server, listed, self.taken | set(self.tools))
        self._register(listings, *await self._classes_of(listings))
        self.relisted.extend(listings)
        return list(listings)

    async def _listed(self, server: str, attempts: int) -> list[dict[str, Any]] | None:
        """``server``'s tools, listed up to ``attempts`` times while a listing fails at
        once, waiting longer each time; ``None``, with the reason kept, when none worked."""
        delay = LIST_BACKOFF
        for attempt in range(1, attempts + 1):
            try:
                async with asyncio.timeout(self.list_seconds):
                    listed = await self._list(server)
            except ConnectorError as error:
                failure = f"{error.kind}: {error.message}"
                if connection_unreached(error):
                    # The project's connector is not connected: asking again now finds it
                    # no more connected; it is listed again once it is (CS-34).
                    self.unreached.add(server)
                else:
                    # The connector answered, for the server: a failure of its own, which the
                    # relisting of an absent connector's servers no longer waits on.
                    self.unreached.discard(server)
                    if attempt < attempts:
                        _log.info(
                            "listing MCP server %s failed (%s): trying again", server, failure
                        )
                        await asyncio.sleep(delay)
                        delay *= 2
                        continue
            except TimeoutError:
                failure = f"no listing in {self.list_seconds:g} s"
            else:
                self.failed.pop(server, None)
                self.unreached.discard(server)
                return listed
            self.failed[server] = " ".join(clean(failure).split())[:MAX_FAILURE]
            _log.warning("the tools of MCP server %s are not offered: %s", server, failure)
            return None
        return None

    def _kept(
        self, server: str, listed: list[dict[str, Any]], names: set[str]
    ) -> list[tuple[str, dict[str, Any]]]:
        kept: list[tuple[str, dict[str, Any]]] = []
        seen: set[str] = set()
        for tool in listed:
            name = tool.get("name")
            if not isinstance(name, str) or not NAME.fullmatch(name) or name in names | seen:
                _log.warning("MCP server %s's tool %r is not offered: its name", server, name)
                continue
            seen.add(name)
            kept.append((name, tool))
        return kept

    async def _classes_of(
        self, listings: Mapping[str, list[tuple[str, dict[str, Any]]]]
    ) -> tuple[dict[str, dict[str, TrustedClass]], set[str]]:
        """The class the host takes for each listed tool that has one, by server, asked of
        every server at once, and the servers the trusted side answered for."""
        asked = {
            server: {name: digest for name, tool in kept if (digest := _digest(server, name, tool))}
            for server, kept in listings.items()
        }
        return await self._classes(asked)

    async def _classes(
        self, asked: Mapping[str, Mapping[str, str]]
    ) -> tuple[dict[str, dict[str, TrustedClass]], set[str]]:
        if self.classes is None:
            return {}, set()
        answered = await self.classes.classes(
            {server: tools for server, tools in asked.items() if tools}, session=self.session
        )
        # Only the servers and tools asked about, each a class of the closed set. A server
        # with nothing to ask (none of its tools digests) is answered: none has a class.
        found = {
            server: {
                name: taken
                for name, taken in answered[server].items()
                if name in asked[server] and taken.effect in EFFECT_CLASSES
            }
            for server in asked
            if server in answered
        }
        return found, {*found, *(server for server, tools in asked.items() if not tools)}

    async def classed(self, name: str) -> ConnectorTool | None:
        """The connector tool ``name`` with its class as the host takes it now, asked again
        of the trusted side, so a classification or policy revision, or a grant, since the
        listing applies; None for a tool that is not a connector's. A delegated run's fence
        asks before each call it decides (D99, DA-7), and a check's call asks itself."""
        tool = self.tools.get(name)
        if tool is None or self.classes is None:
            return tool
        if not tool.digest:
            found, answered = {}, {tool.server}
        else:
            found, answered = await self._classes({tool.server: {name: tool.digest}})
        taken = found.get(tool.server, {}).get(name)
        now = replace(
            tool,
            effect_class=taken.effect if taken is not None else None,
            escalates=taken.escalates if taken is not None else False,
            confirmed=tool.server in answered,
        )
        if self.tools.get(name) is tool:
            self.tools[name] = now
        return now

    def _register(
        self,
        listings: dict[str, list[tuple[str, dict[str, Any]]]],
        classes: Mapping[str, Mapping[str, TrustedClass]],
        answered: set[str],
    ) -> None:
        """Offer the listed servers' tools, within the caps, each with the class the host
        took for it (``classes``, by server), if any; the trusted side did not answer for
        the servers not ``answered``, whose tools are asked again at their calls."""
        # A name two configured servers list is neither's: one could stand in for the
        # other's tool, whichever was listed first.
        owners = Counter(name for kept in listings.values() for name, _ in kept)
        size = sum(tool.cost for tool in self.tools.values())
        for server, kept in listings.items():
            offered = 0
            for name, tool in kept:
                if owners[name] > 1:
                    if name not in self.refused:
                        _log.warning(
                            "MCP servers %s each list the tool %s: none of them is offered",
                            ", ".join(s for s in listings if name in dict(listings[s])),
                            name,
                        )
                    self.refused.add(name)
                    continue
                spec = _spec(server, name, tool)
                taken = classes.get(server, {}).get(name)
                offered_tool = ConnectorTool(
                    server,
                    spec,
                    purpose(tool.get("description")),
                    taken.effect if taken is not None else None,
                    taken.escalates if taken is not None else False,
                    _digest(server, name, tool) or "",
                    server in answered,
                )
                if (
                    self.reads_only
                    and offered_tool.effect_class != "read"
                    and (offered_tool.confirmed or self.classes is None)
                ):
                    # A check changes nothing outside the session (DA-1, PD-33). A tool the
                    # trusted side could not be asked about stays, to be asked at its call.
                    continue
                if self.narrowing is not None and not self.narrowing.admits(
                    server, name, offered_tool.group
                ):
                    self.narrowed.add(name)  # its brief does not name it (DA-6)
                    continue
                if (
                    offered >= MAX_TOOLS_PER_SERVER
                    or len(self.tools) >= MAX_TOOLS
                    or size + offered_tool.cost > MAX_SPEC_BYTES
                ):
                    _log.warning(
                        "MCP server %s's tool %s is not offered: too many tools", server, name
                    )
                    continue
                offered += 1
                size += offered_tool.cost
                self.tools[name] = offered_tool
            self.counts[server] = offered
        for server in listings:
            if not self.counts.setdefault(server, 0):
                _log.warning(
                    "MCP server %s offers no tools: none listed, or the policy denies all "
                    "(check tool_prefix)",
                    server,
                )
        keys = {tool.group for tool in self.tools.values()}
        for key in sorted({*self.about, *(self.shown or ())} - keys):
            if key.partition("/")[0] in self.failed:
                continue  # said already: its listing failed
            _log.warning(
                "the tool index has no server %s, which --mcp-about or --mcp-index names: "
                "name a configured server, or SERVER/BEHIND for one behind a portal",
                key,
            )

    def index(self) -> str:
        """The connector tools as the model first sees them: by server, each named with
        the configured server it is behind and with the operator's word on what it is
        for, marked as the operator's, and each tool's name and purpose; a server not
        ``shown`` with its count alone. At most ``MAX_GROUPS`` servers behind one
        configured server, and ``MAX_INDEX_CHARS`` of tool lines: the rest are found with
        a query."""
        by: dict[str, list[str]] = {}
        for name, tool in self.tools.items():
            by.setdefault(tool.group, []).append(name)
        lines: list[str] = []
        if self.narrowing is not None:
            lines.append(
                f"Your brief narrows your connectors to: {self.narrowing.described}. Other "
                "connector tools are not permitted to you (not_permitted_for_role)"
            )
        groups: Counter[str] = Counter()
        unlisted_groups: Counter[str] = Counter()
        unlisted = used = 0
        for server, failure in sorted(self.failed.items()):
            lines.append(
                f"{server} - unavailable: its listing failed ({failure}). Call mcp_tools to "
                "list it once more; until then its tools cannot be called"
            )
        for key in sorted(by):
            server = key.partition("/")[0]
            groups[server] += 1
            if groups[server] > MAX_GROUPS:
                unlisted_groups[server] += 1
                continue
            names = sorted(by[key])
            about = self.about.get(key)
            line = heading(key) + (f" - operator: {about}" if about else "")
            if self.shown is not None and key not in self.shown:
                lines.append(f"{line} ({_tools(len(names))}, not listed: find them with a query)")
                continue
            lines.append(line)
            for name in names:
                said = self.tools[name].purpose
                entry = f"  {name}{f' - {said}' if said else ''}"
                if used + len(entry) > MAX_INDEX_CHARS:
                    unlisted += 1
                    continue
                used += len(entry) + 1
                lines.append(entry)
        for server, count in sorted(unlisted_groups.items()):
            lines.append(f"{count} more servers via {server}: find their tools with a query")
        if unlisted:
            lines.append(f"{_tools(unlisted)} more, not listed for room: find them with a query")
        return "\n".join(lines)

    def search(self, query: str) -> list[str]:
        """The tools that match ``query`` well, best first, at most ``MAX_MATCHES``: those
        whose name, purpose or server holds each of a short query's words, or two thirds
        of a longer one's, one of them in the name or purpose. A query that shares a word
        with a tool by chance, such as one for a harness tool, finds nothing (lab 40,
        B4)."""
        words = list(
            dict.fromkeys(
                word
                for word in re.split(r"[^a-z0-9]+", query.lower())
                if len(word) > 1 and word not in _COMMON
            )
        )
        needed = len(words) if len(words) <= 2 else -(-2 * len(words) // 3)
        scored: list[tuple[int, str]] = []
        for name, tool in self.tools.items():
            own = f"{name} {tool.purpose}".lower()
            server = f"{tool.group} {self.about.get(tool.group, '')}".lower()
            found = [word for word in words if word in own or word in server]
            if not words or len(found) < needed or not any(word in own for word in found):
                continue
            score = sum(3 if word in name.lower() else 2 if word in own else 1 for word in found)
            scored.append((-score, name))
        return [name for _, name in sorted(scored)[:MAX_MATCHES]]

    def take(self, names: Iterable[str]) -> tuple[list[str], list[str], list[str], list[str]]:
        """Load ``names`` into the run: those loaded now, those loaded before, those no
        listed tool has, and those past the run's ``MAX_LOADED_CHARS`` of schemas."""
        added: list[str] = []
        before: list[str] = []
        unknown: list[str] = []
        over: list[str] = []
        for name in names:
            tool = self.tools.get(name)
            if tool is None:
                unknown.append(name)
            elif name in self.loaded:
                before.append(name)
            elif self.loaded_chars + tool.cost > MAX_LOADED_CHARS:
                over.append(name)
            else:
                self.loaded.append(name)
                self.loaded_chars += tool.cost
                added.append(name)
        return added, before, unknown, over

    def summary(self) -> dict[str, Any]:
        """What the run's record keeps: that connectors were offered, the tools each
        configured server offered, the names refused for being listed twice, each tool
        loaded, in order, with the SHA-256 of the spec the model was given, and the calls
        by server and tool with their outcomes."""
        found: dict[str, Any] = {
            "offered": True,
            "listed": len(self.tools),
            "servers": dict(self.counts),
            "loaded": [{"name": name, "sha256": self.tools[name].sha256} for name in self.loaded],
        }
        if self.refused:
            found["refused"] = sorted(self.refused)
        if self.failed:
            found["unavailable"] = dict(self.failed)
        if self.relisted:
            found["relisted"] = list(self.relisted)
        if self.narrowing is not None:
            found["narrowing"] = self.narrowing.recorded()
            found["not_permitted"] = len(self.narrowed)
        found["calls"] = {
            server: {tool: dict(outcomes) for tool, outcomes in tools.items()}
            for server, tools in self.calls.items()
        }
        return found

    async def _list(self, server: str) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            params: dict[str, object] = {} if cursor is None else {"cursor": cursor}
            result = await self.client.request(
                server, "tools/list", params, session=self.session, run=self.run
            )
            page = result.get("tools")
            if not isinstance(page, list):
                raise ConnectorError("unavailable", f"{server}'s tools/list has no tools")
            for tool in cast(list[object], page):
                if isinstance(tool, dict):
                    tools.append(cast(dict[str, Any], tool))
            following = result.get("nextCursor")
            if not isinstance(following, str) or not following:
                return tools
            if following in seen:
                raise ConnectorError("unavailable", f"{server}'s tools/list goes round in a circle")
            seen.add(following)
            cursor = following
        raise ConnectorError(
            "unavailable", f"{server}'s tools/list has more than {MAX_PAGES} pages"
        )

    async def call(self, name: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Call a connector tool: its text for the model, and the record to keep; the
        call is counted by its outcome (``calls``)."""
        server, outcome = self.tools[name].server, "unknown"
        try:
            text, record = await self._call(name, arguments)
            outcome = str(record.get("error") or "ok")
            return text, record
        finally:
            counted = self.calls.setdefault(server, {}).setdefault(name, {})
            counted[outcome] = counted.get(outcome, 0) + 1

    async def _call(self, name: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        tool = self.tools[name]
        if self.classes is not None and (self.reads_only or not tool.confirmed):
            # A check calls only what is a read now; an unconfirmed class is asked again.
            tool = await self.classed(name) or tool
        record: dict[str, Any] = {"connector": tool.server}
        if tool.effect_class is not None:
            record["effect_class"] = tool.effect_class
            record["reach"] = connector_reach(tool.effect_class)
        if self.reads_only and tool.effect_class != "read":
            # Offered as a read, classed otherwise since (DA-1, DA-7): a check changes
            # nothing outside the session.
            record["error"] = "not_permitted_for_role"
            message = (
                f"{name} is no longer classed as a read, and a check calls only reads: do "
                "not call it; carry on without it, and say so if the check needs it."
                if tool.confirmed
                else f"{name}'s class could not be confirmed as a read just now, and a check "
                "calls only reads: try it again later, or carry on without it and say so."
            )
            return dump({"error": {"kind": "not_permitted_for_role", "message": message}}), record
        if self.disabled is not None and tool.server in await asyncio.to_thread(self.disabled):
            record["error"] = "connector_disabled"
            message = (
                f"The project's user turned off the {tool.server} connector. Do not call its "
                "tools; carry on without it, and say so if the work needs it."
            )
            return dump({"error": {"kind": "connector_disabled", "message": message}}), record
        loop = asyncio.get_running_loop()
        started = loop.time()
        waiting: int | None = None
        asked = started
        resent = False
        try:
            while True:
                try:
                    result = await self.client.request(
                        tool.server,
                        "tools/call",
                        {"name": name, "arguments": arguments},
                        session=self.session,
                        run=self.run,
                    )
                    break
                except ConnectorError as error:
                    request = error.data.get("request")
                    elapsed = loop.time() - started
                    if (
                        error.kind == "approval_required"
                        and self.on_approval is not None
                        and isinstance(request, int)
                        and elapsed < MAX_APPROVAL_WAIT
                    ):
                        # The same call again: its arguments' digest names the same request,
                        # so it proceeds once the user approves it, and is refused if denied.
                        if waiting is None:
                            waiting, asked = request, loop.time()
                            record["permission_request"] = request
                            await self.on_approval(
                                {"permission_request": request, "server": tool.server,
                                 "tool": name}
                            )  # fmt: skip
                        elif request != waiting and self.on_supersede is not None:
                            # A later request of the same call: a policy revision changed its
                            # key (CS-37). On connector sandboxes the call waits on it, says
                            # so, and has the worker withdraw the one it waited on, so the
                            # card is the one it waits on; the direct path keeps the first
                            # until it retires (CS-38).
                            superseded, waiting = waiting, request
                            record["permission_request"] = request
                            record.setdefault("superseded_requests", []).append(superseded)
                            await self.on_approval(None)
                            await self.on_approval(
                                {"permission_request": request, "server": tool.server,
                                 "tool": name}
                            )  # fmt: skip
                            await self._supersede(superseded, request)
                        await asyncio.sleep(APPROVAL_POLL[0 if elapsed < 60 else 1])
                        continue
                    lost = connection_lost(error)
                    if lost and not resent and await self._read(name):
                        # Its connector's connection went with the call in flight: a call of
                        # a tool classed read for every call is sent once more, on the
                        # project's next connector, as asking again only repeats a read.
                        resent = True
                        record["resent"] = True
                        continue
                    if lost or error.kind == "no_usable_answer":
                        raise UnknownEffectError(error.kind, error.message) from error
                    record["error"] = error.kind
                    if error.kind in _ANSWERED and "request" in error.data:
                        record["permission_request"] = error.data["request"]
                    if "unconfirmed_request" in error.data:
                        # A server named it: kept to tell, never shown or waited on.
                        record["unconfirmed_request"] = error.data["unconfirmed_request"]
                    return (
                        dump({"error": {"kind": error.kind, "message": _explain(error)}}),
                        record,
                    )
        finally:
            if waiting is not None:
                # The part of the call's time spent waiting for the user's answer.
                record["approval_wait_ms"] = max(0, round((loop.time() - asked) * 1000))
            if waiting is not None and self.on_approval is not None:
                with contextlib.suppress(Exception):
                    await self.on_approval(None)
        if self.binaries is not None:
            result = await self._keep_binaries(tool.server, name, result, record)
        text, removed = cleaned(_text(result))
        if removed:
            record["hidden_removed"] = removed
        if jsontext.deeper_than(text, MAX_NESTING):
            record["error"] = "result_too_nested"
            message = (
                f"{name}'s result nests deeper than {MAX_NESTING} levels, so it is neither "
                "shown nor kept. The call was made: check its effect before calling it again."
            )
            return dump({"error": {"kind": "result_too_nested", "message": message}}), record
        if result.get("isError") is True:
            record["error"] = "tool_error"
            return dump({"error": {"kind": "tool_error", "message": text}}), record
        return CONNECTOR_RESULT.text + text, record

    async def _supersede(self, superseded: int, request: int) -> None:
        """Have the worker withdraw ``superseded``, for ``request``; a failure is logged, and
        costs the call nothing: it waits on ``request`` either way."""
        if self.on_supersede is None:
            return
        try:
            await self.on_supersede(superseded, request)
        except Exception as error:  # the call goes on waiting on the new one
            _log.warning(
                "permission request %d was not withdrawn for request %d: %s",
                superseded,
                request,
                error,
            )

    async def _read(self, name: str) -> bool:
        """Whether the trusted side classes tool ``name`` a read for every call, asked now."""
        if self.classes is None:
            return False
        found = await self.classed(name)
        return found is not None and found.confirmed and found.effect_class == "read"

    async def _keep_binaries(
        self, server: str, name: str, result: dict[str, Any], record: dict[str, Any]
    ) -> dict[str, Any]:
        """``result`` with each binary item replaced by the sink's note
        (``mcp_answers.withhold_binary``); the record counts them."""
        assert self.binaries is not None  # noqa: S101 - called only with a sink
        found = binary_contents("tools/call", result)
        if not found:
            return result
        notes = [await self.binaries.keep(server, name, item) for item in found]
        kept, count = withhold_binary("tools/call", result, lambda item: notes[item.index])
        record["binary_results"] = count
        return kept


APPROVAL_POLL: Final = (3.0, 10.0)
"""Seconds between retries of a call that waits for approval: in its first minute, then
after. Each retry is one more audited request at the policy middleware."""
MAX_APPROVAL_WAIT: Final = 2 * 3600.0
"""The longest a call waits for an answer; the policy's timeout usually ends it first."""
_ANSWERED: Final = frozenset({"approval_required", "approval_denied", "escalation_timed_out"})
RELIST_SECONDS: Final = 60.0
"""How often ``mcp_tools`` lists again, at most, a server whose project's connector was not
connected, once it is (docs/specs/connector-sandboxes.md, CS-34)."""


def _digest(server: str, name: str, tool: Mapping[str, Any]) -> str | None:
    """A listed tool's digest as the pins compute it, or None for one that cannot be
    digested (text JSON cannot encode, such as a lone surrogate): it never has a class."""
    try:
        return tool_digest(tool)
    except (UnicodeError, TypeError, ValueError, RecursionError):
        _log.warning("MCP server %s's tool %s cannot be digested: it has no class", server, name)
        return None


def _explain(error: ConnectorError) -> str:
    if error.kind == "approval_required":
        request = error.data.get("request")
        return (
            f"{error.message}. This call is held until the user approves "
            f"permission request {request}; call it again later with the same arguments."
        )
    if error.kind == "approval_denied":
        return f"{error.message}. The user denied this call: do not call it again."
    if error.kind == "no_usable_answer":
        return (
            f"{error.message}. The call was sent, and the server may have done the work: "
            "check its effect before calling again, and do not repeat a call that spends "
            "or changes something."
        )
    if error.kind == "not_sent":
        return f"{error.message}. Nothing reached the server; call it with other arguments."
    return error.message


def _spec(server: str, name: str, tool: Mapping[str, Any]) -> ToolSpec:
    description = tool.get("description")
    said = clean(description)[:MAX_DESCRIPTION] if isinstance(description, str) else ""
    parameters: dict[str, Any] = {"type": "object"}
    schema = tool.get("inputSchema")
    if isinstance(schema, dict) and len(json.dumps(schema)) <= MAX_SCHEMA_BYTES:
        rebuilt = _schema(cast(dict[str, Any], schema), 0)
        if rebuilt is not None and rebuilt.get("type") == "object":
            # Enum and const text is the server's too: past a small budget, a tool's
            # values are dropped, which only loosens what the model is told.
            parameters = rebuilt if _value_text(rebuilt) <= MAX_VALUE_TEXT else _bare(rebuilt)
    return ToolSpec(
        name,
        f"A tool of the MCP server {server}, through the platform. "
        f"The server describes it (untrusted): {said}",
        parameters,
    )


_TYPES: Final = frozenset({"object", "array", "string", "number", "integer", "boolean", "null"})
_PROPERTY: Final = re.compile(r"[A-Za-z0-9_.$-]{1,64}")
_COUNTS: Final = (
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "minProperties",
    "maxProperties",
)
_BOUNDS: Final = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf")
_MAX_DEPTH: Final = 6


def _schema(schema: Mapping[str, Any], depth: int) -> dict[str, Any] | None:
    """A JSON Schema (2020-12) rebuilt from structural keywords only, or ``None`` when a
    keyword it keeps is malformed. Text the model would read as instructions (titles,
    descriptions, examples, defaults, patterns, references) is left out."""
    if depth > _MAX_DEPTH:
        return None
    built: dict[str, Any] = {}
    kind = schema.get("type")
    if kind is not None:
        kinds: list[object] = cast(list[object], kind) if isinstance(kind, list) else [kind]
        names = [k for k in kinds if isinstance(k, str) and k in _TYPES]
        if not kinds or len(names) != len(kinds) or len(set(names)) != len(names):
            return None
        built["type"] = kind
    if "properties" in schema:
        properties = schema["properties"]
        if not isinstance(properties, dict) or len(cast(dict[str, Any], properties)) > 128:
            return None
        rebuilt: dict[str, Any] = {}
        for key, value in cast(dict[str, Any], properties).items():
            if not _PROPERTY.fullmatch(key) or not isinstance(value, dict):
                return None
            inner = _schema(cast(dict[str, Any], value), depth + 1)
            if inner is None:
                return None
            rebuilt[key] = inner
        built["properties"] = rebuilt
    if "required" in schema:
        required = schema["required"]
        known = built.get("properties", {})
        if (
            not isinstance(required, list)
            or not all(isinstance(r, str) and r in known for r in cast(list[object], required))
            or len(set(cast(list[str], required))) != len(cast(list[str], required))
        ):
            return None
        built["required"] = list(cast(list[str], required))
    if "additionalProperties" in schema:
        extra = schema["additionalProperties"]
        if not isinstance(extra, bool):
            return None  # a schema there could carry text; a boolean is enough
        built["additionalProperties"] = extra
    if "items" in schema:
        items = schema["items"]
        if not isinstance(items, dict):
            return None
        inner = _schema(cast(dict[str, Any], items), depth + 1)
        if inner is None:
            return None
        built["items"] = inner
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            options = schema[key]
            if not isinstance(options, list) or not 1 <= len(cast(list[object], options)) <= 16:
                return None
            rebuilt_options: list[dict[str, Any]] = []
            for option in cast(list[object], options):
                inner = (
                    _schema(cast(dict[str, Any], option), depth + 1)
                    if isinstance(option, dict)
                    else None
                )
                if inner is None:
                    return None
                rebuilt_options.append(inner)
            built[key] = rebuilt_options
    if "enum" in schema:
        values = schema["enum"]
        if not isinstance(values, list) or not 1 <= len(cast(list[object], values)) <= 64:
            return None
        kept = [_scalar(value) for value in cast(list[object], values)]
        if any(value is _BAD for value in kept):
            return None
        built["enum"] = kept
    if "const" in schema:
        value = _scalar(schema["const"])
        if value is _BAD:
            return None
        built["const"] = value
    for key in _COUNTS:
        if key in schema:
            value = schema[key]
            if type(value) is not int or value < 0:
                return None
            built[key] = value
    for key in _BOUNDS:
        if key in schema:
            value = schema[key]
            if type(value) not in (int, float) or value != value or abs(value) == float("inf"):
                return None
            built[key] = value
    return built


_BAD: Final = object()


def _value_text(schema: object) -> int:
    """Characters of text in a rebuilt schema's enum and const values."""
    if isinstance(schema, list):
        return sum(_value_text(item) for item in cast(list[object], schema))
    if not isinstance(schema, dict):
        return 0
    total = 0
    for key, value in cast(dict[str, object], schema).items():
        if key == "enum":
            total += sum(len(v) for v in cast(list[object], value) if isinstance(v, str))
        elif key == "const":
            total += len(value) if isinstance(value, str) else 0
        elif key == "properties":
            total += sum(_value_text(v) for v in cast(dict[str, object], value).values())
        else:
            total += _value_text(value)
    return total


def _bare(schema: object) -> Any:
    """A rebuilt schema without its enum and const values."""
    if isinstance(schema, list):
        return [_bare(item) for item in cast(list[object], schema)]
    if not isinstance(schema, dict):
        return schema
    return {
        key: (
            {name: _bare(v) for name, v in cast(dict[str, object], value).items()}
            if key == "properties"
            else _bare(value)
        )
        for key, value in cast(dict[str, object], schema).items()
        if key not in ("enum", "const")
    }


def _scalar(value: object) -> object:
    """An enum or const value: a scalar, its text bounded and cleaned; ``_BAD`` if not."""
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else _BAD
    if isinstance(value, str):
        return clean(value)[:200]
    return _BAD


def _text(result: Mapping[str, Any]) -> str:
    """A tool result's text: its text blocks and text resources; other blocks by kind."""
    parts: list[str] = []
    content = result.get("content")
    for block in cast(list[object], content) if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        block = cast(dict[str, Any], block)
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif kind == "resource" and isinstance(resource := block.get("resource"), dict):
            text = cast(dict[str, Any], resource).get("text")
            parts.append(text if isinstance(text, str) else f"[a {kind} block, not shown]")
        else:
            parts.append(f"[a {kind} block, not shown]")
    if not parts and "structuredContent" in result:
        return dump(result["structuredContent"])
    return "\n".join(parts)
