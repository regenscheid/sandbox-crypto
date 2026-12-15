# SPDX-License-Identifier: MIT
"""Pinning a fetched revision in a project, and unpinning it, as managed operations
(docs/specs/managed-connectors-and-skills.md, MC-41, MC-42): SK-4's pin, its collisions
and built-in hint included, and unpin, which takes a source out of a project's set for
runs started afterwards and keeps the project's overrides of its skills (SK-5, SK-33).
Each is one transaction with its event of the source (MC-43), which names the project,
the revision and the skills added, removed and changed.

A pin is not a record: its owner is who pinned it last, by its events, so a pin a
declarative file made is that file's. The app and the CLI do not move or remove it, and
the file's apply refuses to take a pin made another way unless it adopts it (MC-8). A pin
made by ``skills pin`` or ``up``, which keep no event, is interactive.
"""

from __future__ import annotations

import contextlib
import sqlite3
from typing import Any, cast

from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.control.errors import CONFLICT, NOT_FOUND
from sandbox_science.orchestrator.documents import USER
from sandbox_science.orchestrator.skills import Pin, SkillStore
from sandbox_science.orchestrator.skills.builtin import builtin_pack
from sandbox_science.orchestrator.skills.store import REPORT_ITEMS, pin_in, unpin_in

from . import store
from .records import INTERACTIVE, Actor


def pin(
    records: store.ManagedRecords,
    actor: Actor,
    project: str,
    source: str,
    revision: str | None = None,
) -> Pin:
    """Pin ``source``'s fetched revision that ``revision`` starts (12 or more hex digits),
    or its latest, in ``project``, after the built-in skills the harness ships, as a
    run's start pins them, so that a collision with one is refused now."""
    with contextlib.suppress(ControlError):
        # Never for whom a check refuses, nor for a project there is not: the pin itself
        # refuses those, with its event.
        store.authorized(actor)
        SkillStore(records.control).ensure(project, builtin_pack())
    return records.write(
        actor, "pin", "source", source, lambda db: pinned(db, actor, project, source, revision)
    )


def unpin(records: store.ManagedRecords, actor: Actor, project: str, source: str) -> Pin:
    """Take ``source`` out of ``project``'s set for runs started afterwards."""
    return records.write(
        actor, "unpin", "source", source, lambda db: unpinned(db, actor, project, source)
    )


def pinned(
    db: sqlite3.Connection,
    actor: Actor,
    project: str,
    source: str,
    revision: str | None,
    *,
    adopt: bool = False,
) -> Pin:
    """The pin, in the open change ``db``; ``adopt`` takes another owner's pin (a file's
    apply with ``--adopt PROJECT/SOURCE``). The app pins a revision of a managed source
    alone, one the records hold, have not removed and can read (MC-41), so that every pin
    it makes is one the deployment's Settings page shows; a pack imported with the CLI and
    no source record is pinned with the CLI (``skills pin``), as before."""
    if actor.way == "app":
        with store.tolerant():
            found = store.row(db, "source", source)
        if found is None or found.status == "removed" or found.state == store.UNREADABLE:
            raise ControlError(
                NOT_FOUND,
                f"there is no managed source {source}: the app pins a managed source's "
                "fetched revision, and the CLI any other (skills pin)",
            )
    _owned(db, actor, project, source, adopt)
    made = pin_in(db, project, source, USER, revision)
    _said(db, actor, "pin", made)
    return made


def unpinned(db: sqlite3.Connection, actor: Actor, project: str, source: str) -> Pin:
    _owned(db, actor, project, source, False)
    made = unpin_in(db, project, source)
    _said(db, actor, "unpin", made)
    return made


def owners(records: store.ManagedRecords, project: str) -> dict[str, str]:
    """Who owns each of ``project``'s pins, by source: a file's pin is read-only to the app
    and the CLI (MC-8), as the workspace's pages show it."""
    if records.control.missing:
        return {}
    with records.control.read() as tx:
        held = tx.sql.execute(
            "SELECT source FROM project_skill_pins WHERE project=? ORDER BY source", (project,)
        ).fetchall()
        return {source: owner(tx.sql, project, source) for (source,) in held}


def owner(db: sqlite3.Connection, project: str, source: str) -> str:
    """Who owns ``project``'s pin of ``source``: who pinned it last, by its events."""
    found = db.execute(
        "SELECT actor,operation FROM managed_events WHERE kind='source' AND name=? "
        "AND operation IN ('pin','unpin') AND outcome='done' "
        "AND json_extract(detail,'$.project')=? ORDER BY event_id DESC LIMIT 1",
        (source, project),
    ).fetchone()
    if found is None or found[1] == "unpin":
        return INTERACTIVE
    return Actor.model_validate_json(found[0]).owner


def file_label(db: sqlite3.Connection, project: str, source: str) -> str | None:
    """The label of the file that owns ``project``'s pin of ``source``, or None for a pin
    there is not or one made another way: what ``skills pin`` and ``up`` may not move."""
    held = db.execute(
        "SELECT 1 FROM project_skill_pins WHERE project=? AND source=?", (project, source)
    ).fetchone()
    found = owner(db, project, source) if held else INTERACTIVE
    return found.removeprefix("file:") if found.startswith("file:") else None


def _owned(db: sqlite3.Connection, actor: Actor, project: str, source: str, adopt: bool) -> None:
    held = db.execute(
        "SELECT 1 FROM project_skill_pins WHERE project=? AND source=?", (project, source)
    ).fetchone()
    found = owner(db, project, source) if held else actor.owner
    if found == actor.owner or adopt:
        return
    raise ControlError(
        CONFLICT,
        f"{project}'s pin of {source} is the file {found.removeprefix('file:')}'s: change it there"
        if found != INTERACTIVE
        else f"{project}'s pin of {source} is not the file's: apply with --adopt "
        f"{project}/{source} to take it",
        {"owner": found},
    )


def _said(db: sqlite3.Connection, actor: Actor, operation: str, made: Pin) -> None:
    imported = made.pinned
    record = store.row(db, "source", made.source)
    revision = 0 if record is None else record.revision
    detail: dict[str, object] = {
        "project": made.project,
        "revision": imported.commit or imported.archive_sha256 or imported.snapshot,
        "import": imported.import_id,
        "changes": _capped(made.changes),
    }
    store.event(db, actor, operation, "source", made.source, revision, revision, detail)


def _capped(changes: dict[str, Any] | None) -> dict[str, Any] | None:
    """The skills added, removed and changed, at most ``REPORT_ITEMS`` of each, with how
    many more: a pack of thousands of skills keeps its event within the store's bound."""
    if changes is None:
        return None
    shown: dict[str, Any] = {"since": changes.get("since")}
    for key in ("added", "removed", "changed"):
        items = cast(list[str], changes.get(key, []))
        shown[key] = items[:REPORT_ITEMS]
        if len(items) > REPORT_ITEMS:
            shown[f"{key}_more"] = len(items) - REPORT_ITEMS
    return shown
