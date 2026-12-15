# SPDX-License-Identifier: MIT
"""The connector projects and their servers as the managed records give them
(docs/specs/managed-connectors-and-skills.md, MC-25 to MC-27): what control serves runs
by, shows in its status and answers the owners of connector sandboxes, who follow it at
each poll in place of their configuration.

A connector project is one of the deployment's projects (MC-27): a record naming another
is left out, and said. A server assigned to it is served there only while it is active:
a disabled server is unassigned from every project (MC-45), and one the records alone
hold back, a ``headers`` or ``bearer`` server with no credential applied or the
operator's, or an ``oauth`` server not connected, is not given to the owners at all and
keeps its reason (MC-15, MC-17). A connected ``oauth`` server's token is its provider's
``OAUTH_ACCESS_TOKEN``, sent as a bearer token (MC-56), and control relays no call of one
whose connection needs reconnecting past its token's expiry (``View.closed``, MC-58). The
rest the owners compile under the project's policy revision in force, the floor and the
pool ceiling, which no record changes.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final

from pydantic import JsonValue

from sandbox_science.contracts.managed_connectors import (
    ConnectorServer,
    ManagedConnectors,
    Reason,
)
from sandbox_science.contracts.oauth import ACCESS_KEY
from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.documents import DocumentStore
from sandbox_science.policy.effects import ACCEPTED

from . import connections
from .approvals import listed
from .records import Server
from .store import UNREADABLE, ManagedRecords

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class View:
    """The managed connectors at one read: ``served``, what the owners compile; each
    connector project's ``assigned`` servers, those ``held`` back by the records included;
    the deployment's active servers; and what the index says of them."""

    served: ManagedConnectors
    assigned: dict[str, tuple[str, ...]] = field(default_factory=dict[str, tuple[str, ...]])
    held: dict[str, Reason] = field(default_factory=dict[str, Reason])
    servers: dict[str, Server] = field(default_factory=dict[str, Server])
    about: dict[str, str] = field(default_factory=dict[str, str])
    shown: tuple[str, ...] | None = None
    """The index's keys whose tools it lists one by one; None lists every one."""
    outside: tuple[str, ...] = ()
    """Connector projects the records name that are not of the deployment (MC-27)."""
    invalid: tuple[str, ...] = ()
    """The stored records that no longer read as their kind, as ``KIND NAME``: each held
    back alone, a server ``invalid_record`` where it is assigned."""
    held_in: dict[str, dict[str, Reason]] = field(default_factory=dict[str, dict[str, Reason]])
    """Each project's servers held back for it alone: one whose assignment to it no longer
    reads, ``invalid_record``, served to no project by that assignment."""
    listed: dict[str, frozenset[str]] = field(default_factory=dict[str, frozenset[str]])
    """Each project's servers control last saw its connector hold for listings only, awaiting
    their classification (MC-31; ``approvals``): offered to no run while the project's
    registration is missing."""
    closed: dict[str, str] = field(default_factory=dict[str, str])
    """The servers whose calls control relays none of, with why: an ``oauth`` server whose
    connection needs reconnecting past its access token's expiry (MC-58)."""

    def reason(self, project: str, server: str) -> Reason | None:
        """Why the records hold ``server`` back from ``project``, or None."""
        return self.held_in.get(project, {}).get(server) or self.held.get(server)


EMPTY: Final = View(ManagedConnectors(revision=0, servers={}, projects={}))


def view(control: ControlStore, deployment: Collection[str]) -> View:
    """The managed connectors as the records in ``control`` stand now, within
    ``deployment``, the deployment's projects."""
    if control.missing:
        return EMPTY
    # A record that no longer reads as its kind (``unreadable``) is held back alone: the
    # others are served as they are.
    found = ManagedRecords(control).records()
    with control.read() as tx:
        # Control's observations of the owners' registrations change no record.
        (revision,) = tx.sql.execute(
            "SELECT coalesce(max(event_id), 0) FROM managed_events WHERE outcome='done' "
            "AND way!='owner'"
        ).fetchone()
        seen = listed(tx.sql)
    live = [record for record in found if record.status == "active"]
    invalid = tuple(f"{r.kind} {r.name}" for r in live if r.state == UNREADABLE)
    broken = {r.name for r in live if r.kind == "server" and r.state == UNREADABLE}
    servers = {
        record.name: record.body
        for record in live
        if record.kind == "server"
        and record.state != UNREADABLE
        and isinstance(record.body, Server)
    }
    held: dict[str, Reason] = dict.fromkeys(broken, "invalid_record")
    for record in live:
        if record.kind == "server" and record.name in servers:
            if record.state == "awaiting_credential":
                held[record.name] = "awaiting_credential"
            elif record.state == "awaiting_connection":
                held[record.name] = "awaiting_connection"
    closed = _closed(control, servers)
    with control.read() as tx:
        granted = {name: held.scopes for name, held in connections.live(tx.sql).items()}
    connectors = sorted(r.name for r in live if r.kind == "project" and r.state != UNREADABLE)
    outside = tuple(project for project in connectors if project not in deployment)
    assigned: dict[str, tuple[str, ...]] = {
        project: tuple(
            sorted(
                r.name.partition("/")[2]
                for r in live
                if r.kind == "assignment"
                and r.name.partition("/")[0] == project
                and r.name.partition("/")[2] in servers.keys() | broken
            )
        )
        for project in connectors
        if project in deployment
    }
    # An assignment that no longer reads holds its server back from its project alone.
    held_in: dict[str, dict[str, Reason]] = {}
    for record in live:
        project, _, server = record.name.partition("/")
        if record.kind == "assignment" and record.state == UNREADABLE and project in assigned:
            held_in.setdefault(project, {})[server] = "invalid_record"
    projects = {
        project: tuple(
            name for name in names if name not in held and name not in held_in.get(project, {})
        )
        for project, names in assigned.items()
    }
    given = {name for names in projects.values() for name in names}
    served = ManagedConnectors(
        revision=int(revision),
        servers={
            name: _given(server, granted.get(name, ()))
            for name, server in servers.items()
            if name in given
        },
        projects=projects,
    )
    about: dict[str, str] = {}
    keys: dict[str, bool] = {}
    for name, server in servers.items():
        if server.about:
            about[name] = server.about
        keys[name] = server.index
        for behind, said in server.behind.items():
            if said.about:
                about[f"{name}/{behind}"] = said.about
            keys[f"{name}/{behind}"] = said.index
    shown = None if all(keys.values()) else tuple(sorted(k for k, v in keys.items() if v))
    known = {project: seen[project] for project in assigned if project in seen}
    return View(
        served, assigned, held, servers, about, shown, outside, invalid, held_in, known, closed
    )


def _given(server: Server, granted: tuple[str, ...] = ()) -> ConnectorServer:
    """A server as the owners compile it: an ``oauth`` server's access token is its
    provider's ``ACCESS_KEY``, sent as ``Authorization: Bearer <placeholder>`` (MC-56),
    with the scopes its connection holds, which a project's policy that names its scopes
    must approve (MC-58)."""
    if server.auth == "oauth":
        return ConnectorServer(
            url=server.url, headers={"Authorization": ACCESS_KEY}, scheme="Bearer",
            scopes=granted,
        )  # fmt: skip
    return ConnectorServer(
        url=server.url, headers=server.headers, provider=server.provider, scheme=server.scheme
    )


def _closed(control: ControlStore, servers: Mapping[str, Server]) -> dict[str, str]:
    """The ``oauth`` servers whose connection's access token has expired, with why: one that
    needs reconnecting, or one the registrar could not refresh in time; control relays none
    of their calls, which the server would refuse anyway (MC-57, MC-58), so that a run's
    index names each unavailable for its reason."""
    moment = int(datetime.now(UTC).timestamp() * 1000)
    with control.read() as tx:
        found = connections.live(tx.sql)
    return {
        name: (
            "reconnect_needed: its connection's access token expired, and an admin must "
            "connect it again (Reconnect)"
            if held.state == "reconnect_needed"
            else "its connection's access token expired before the registrar could refresh "
            f"it ({held.refresh_failure or 'not refreshed yet'})"
        )
        for name, held in found.items()
        if name in servers and held.expires_at is not None and held.expires_at <= moment
    }


def entry(name: str, server: Server) -> dict[str, JsonValue]:
    """The policy entry ``mcp.servers.<name>`` a project's policy revision needs before its
    connector serves the server (MC-16): its URL, revision, ``auth`` naming the server's
    provider, and ``classification: accepted``, so that the project's accepted revision
    classifies it and it serves listings only until there is one (MC-32). A server whose
    record names no URL takes the one the operator gives it. No tool rule: those stay the
    operator's."""
    provider = server.provider or f"ss-mcp-{name}"
    auth: dict[str, JsonValue]
    if server.auth == "headers":
        auth = {
            "mode": "headers",
            "headers": {
                header: f"${{provider:{provider}.{key}}}" for header, key in server.headers.items()
            },
        }
    elif server.auth == "none":
        auth = {"mode": "none"}
    elif server.auth == "bearer":
        ((header, key),) = server.headers.items()  # a bearer server names its one header
        auth = {"mode": "bearer", "provider": provider, "header": header, "key": key}
    else:
        auth = {"mode": "oauth", "registration": "dcr", "refresh": "gateway", "provider": provider}
    return {
        "url": server.url or "https://<the server's URL>",
        "revision": server.revision,
        "auth": auth,
        "classification": ACCEPTED,
    }


def purposes(documents: DocumentStore) -> dict[str, str] | None:
    """Each active server's purpose, for the workspace's services (MC-26); None while the
    records cannot be read."""
    try:
        found = ManagedRecords(documents.control).records("server")
    except (ControlError, sqlite3.Error) as exc:
        _log.warning("the managed servers cannot be read: %s", exc)
        return None
    return {
        record.name: record.body.about
        for record in found
        if record.status == "active"
        and record.state != UNREADABLE
        and isinstance(record.body, Server)
    }
