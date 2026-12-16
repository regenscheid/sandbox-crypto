# SPDX-License-Identifier: MIT
"""Support for the tests of what follows the managed records: the connectors a fixed set of
records gives (``managed``), for control's connector access and status, and records made
in a control store through the operations (``assign``)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from sandbox_science.contracts.managed_connectors import (
    ConnectorServer,
    ManagedConnectors,
    Reason,
)
from sandbox_science.orchestrator.control import ControlStore
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.managed import (
    Actor,
    Assignment,
    Credential,
    ManagedRecords,
    Project,
    Server,
)
from sandbox_science.orchestrator.managed.connectors import View

OPERATOR = Actor(way="cli", name="operator")


def managed(
    servers: Sequence[str],
    projects: Mapping[str, Sequence[str]],
    *,
    about: Mapping[str, str] | None = None,
    shown: tuple[str, ...] | None = None,
    held: Mapping[str, Reason] | None = None,
) -> Callable[[], View]:
    """The managed connectors of records that name ``servers`` (each ``auth = "none"``) and
    assign each project of ``projects`` its servers; ``held`` the servers the records hold
    back, with their reasons."""
    kept: dict[str, Reason] = dict(held or {})
    given = {name: ConnectorServer() for name in servers if name not in kept}
    found = View(
        ManagedConnectors(
            revision=1,
            servers=given,
            projects={
                project: tuple(name for name in named if name in given)
                for project, named in projects.items()
            },
        ),
        assigned={project: tuple(named) for project, named in projects.items()},
        held=kept,
        servers={name: Server(url=f"https://{name}.example.test/mcp") for name in servers},
        about=dict(about or {}),
        shown=shown,
    )
    return lambda: found


def assign(
    state_dir: Path,
    projects: Mapping[str, Sequence[str]],
    servers: Mapping[str, Server] | None = None,
) -> None:
    """Records in the control store under ``state_dir``: each server (by default ``auth =
    "none"``, its URL the project policy's), and each project of ``projects`` a connector
    project with its servers assigned, as the operator's CLI makes them."""
    control = ControlStore(store_path(state_dir))
    records = ManagedRecords(control)
    try:
        named = dict(servers or {})
        for server in sorted({name for listed in projects.values() for name in listed}):
            named.setdefault(server, Server())
        for name, body in named.items():
            records.add(OPERATOR, "server", name, body)
            if body.keys():
                records.add(
                    OPERATOR, "credential", name, Credential(keys=body.keys(), state="external")
                )
        for project, listed in projects.items():
            records.add(OPERATOR, "project", project, Project())
            for server in listed:
                records.add(OPERATOR, "assignment", f"{project}/{server}", Assignment())
    finally:
        control.close()


def unparsed(state: Path, kind: str, name: str, body: str) -> None:
    """A stored record changed under the operations, as an earlier version's looser checks
    could have left it."""
    control = ControlStore(store_path(state))
    with control.write() as tx:
        tx.sql.execute("DROP TRIGGER IF EXISTS managed_records_forward")
        tx.sql.execute(
            "UPDATE managed_records SET body=? WHERE kind=? AND name=?", (body, kind, name)
        )
    control.close()


def unreadable_name(state: Path, project: str) -> str:
    """A server, assigned to ``project``, stored under a name of 60 characters, as the
    policy's names allow and the records' do not: an earlier version's looser checks could
    have left one."""
    name = "l" * 60
    control = ControlStore(store_path(state))
    with control.write() as tx:
        for kind, named in (("server", name), ("assignment", f"{project}/{name}")):
            tx.sql.execute(
                "INSERT INTO managed_records VALUES(?,?,1,'interactive','active',?,NULL,'now')",
                (kind, named, "{}"),
            )
    control.close()
    return name
