# SPDX-License-Identifier: MIT
"""The fetches of the managed skill sources (docs/specs/managed-connectors-and-skills.md,
MC-36 to MC-40).

A fetch is asked by an admin's Fetch, the CLI's ``fetch`` and nothing else: nothing
fetches on a schedule (MC-38). Its owner makes it, the runtime manager in a fetch sandbox
or the launcher on a host, and hands back what it got: a sandbox's result, which is
checked against the commit it names before anything of it is kept
(``skills/objects.py``), or a pack the launcher read with the user's git. The pack is then
imported as ``skills import`` imports one, and the import's pass runs within its budget
when the source asks for it (MC-39). A fetch is ``asked``, ``running`` while its owner
makes it, or ``awaiting_source_host`` while the helper policy does not list the source's
host (MC-35), and ends ``done``, with its import (``unchanged`` when the source's latest
import was that revision), or ``failed`` with why. A source has at most one fetch open
(MC-4). Each ask, refusal and ending is an event of the source (MC-43). A fetch never
moves a pin.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import Awaitable, Callable
from typing import Final, Literal, cast

from sandbox_science.contracts.model import Contract
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.control.errors import CONFLICT, INVALID_REQUEST, NOT_FOUND
from sandbox_science.orchestrator.documents import USER
from sandbox_science.orchestrator.skills import Fetched, SkillStore, Snapshot, snapshot
from sandbox_science.orchestrator.skills.derive import ANSWER_TOKENS, messages
from sandbox_science.orchestrator.skills.embeddings import EMBEDDED_BODY
from sandbox_science.orchestrator.skills.packs import body

from . import store
from .records import NAMES, Actor, Source

OPEN: Final = ("asked", "running", "awaiting_source_host")
PASS_TOKENS: Final = 100_000
"""Tokens a fetch's pass may take, its embeddings with it, by its estimate (MC-39)."""
_REF: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_REASON: Final = 2000
_DETAIL: Final = 60000
"""A fetch's detail as JSON, at most, within the store's 64 KiB."""

type State = Literal["asked", "running", "awaiting_source_host", "done", "failed"]
type PassRunner = Callable[[SkillStore, Snapshot], Awaitable[dict[str, object]]]
"""The import's pass over a snapshot with its owner's model connection: what it derived
and embedded, and its cost (SK-29, SK-30)."""


class Fetch(Contract):
    fetch: int
    source: str
    ref: str | None
    """The ref asked; None for the source's own."""
    state: State
    commit: str | None = None
    import_id: int | None = None
    actor: Actor
    """Who asked it."""
    asked: str
    changed: str
    detail: dict[str, object]


class Pending(Contract):
    """What a fetch owner is given to make a fetch: the source's origin, ref and path as
    its record holds them, and nothing else."""

    fetch: int
    source: str
    origin: str
    ref: str | None
    path: str | None


def ask(records: store.ManagedRecords, actor: Actor, source: str, ref: str | None = None) -> Fetch:
    """Ask a fetch of ``source`` at ``ref``, by default its record's ref (MC-38)."""

    def asked(db: sqlite3.Connection) -> Fetch:
        if re.fullmatch(NAMES["source"], source) is None or source == "builtin":
            raise ControlError(INVALID_REQUEST, f"{source!r} cannot name a source")
        found = store.row(db, "source", source)
        if found is None or found.status == "removed" or not isinstance(found.body, Source):
            raise ControlError(NOT_FOUND, f"there is no source {source}")
        if found.body.kind != "git":
            raise ControlError(
                INVALID_REQUEST, "an archive source is not fetched: a new archive is its revision"
            )
        effective = ref or found.body.ref
        if effective is not None and (not _REF.fullmatch(effective) or ".." in effective):
            # The source's own ref too: it reaches git's command line in the fetch sandbox.
            raise ControlError(INVALID_REQUEST, "a ref is a branch, a tag or a full commit hash")
        if open_ := _open(db, source):
            raise ControlError(CONFLICT, f"fetch {open_} of {source} is still open")
        now = store.now()
        made = db.execute(
            "INSERT INTO managed_fetches(source,ref,state,actor,asked,changed,detail) "
            "VALUES(?,?,'asked',?,?,?,'{}')",
            (source, ref, actor.model_dump_json(), now, now),
        ).lastrowid
        detail: dict[str, object] = {"fetch": made, "ref": effective}
        store.event(db, actor, "fetch", "source", source, found.revision, found.revision, detail)
        return _fetch(db, cast(int, made))

    return records.write(actor, "fetch", "source", source, asked)


def pending(records: store.ManagedRecords) -> list[Pending]:
    """The open fetches, oldest first, for their owner: each is made again at its next
    look until it ends, since an owner that stopped while making one left it open."""
    if records.control.missing:
        return []
    with records.control.read() as tx:
        rows = tx.sql.execute(
            "SELECT f.fetch_id,f.source,coalesce(f.ref,json_extract(r.body,'$.ref')),"
            "json_extract(r.body,'$.origin'),json_extract(r.body,'$.path') FROM managed_fetches "
            "f JOIN managed_records r ON r.kind='source' AND r.name=f.source "
            "WHERE f.state IN ('asked','running','awaiting_source_host') ORDER BY f.fetch_id"
        ).fetchall()
    return [
        Pending(fetch=r[0], source=r[1], ref=r[2], origin=r[3], path=r[4] or None) for r in rows
    ]


def report(
    records: store.ManagedRecords,
    fetch: int,
    state: Literal["running", "awaiting_source_host", "failed"],
    reason: str = "",
) -> Fetch:
    """The owner's word on an open fetch: it makes it, it waits for the helper policy to
    list the source's host, or it failed, with why, naming no value."""
    with store.held() as lines, records.control.write() as tx:
        found = _fetch(tx.sql, fetch)
        if found.state not in OPEN:
            raise ControlError(CONFLICT, f"fetch {fetch} ended {found.state}")
        detail: dict[str, object] = {"reason": reason[:_REASON]} if reason else {}
        if (state, detail) == (found.state, found.detail):
            return found  # as it was: nothing written, so a waiting fetch costs no write
        ended = _end(tx.sql, found, state, detail, said=state != found.state)
    store.emit(lines)
    return ended


async def complete(
    records: store.ManagedRecords,
    fetch: int,
    fetched: Fetched,
    *,
    signed: tuple[str, ...] = (),
    runner: PassRunner | None = None,
    budget: int = PASS_TOKENS,
) -> Fetch:
    """End an open fetch with the pack its owner got: imported as ``skills import``
    imports one (SK-6, SK-13), or failed with why, nothing kept; then the import's pass
    within its budget when the source asks for it (MC-39). The import is kept before the
    fetch ends, so an owner that stops between makes the same import again, unchanged."""
    found = await asyncio.to_thread(_open_fetch, records, fetch)
    skills = SkillStore(records.control)
    with records.control.read() as tx:
        source = store.row(tx.sql, "source", found.source)
    try:
        if source is None or source.status != "active" or not isinstance(source.body, Source):
            raise ControlError(NOT_FOUND, f"source {found.source} was removed")
        snap = snapshot(fetched)
        imported, same = await asyncio.to_thread(skills.add, found.source, snap, USER)
    except ControlError as error:
        return await asyncio.to_thread(_ended, records, fetch, "failed", {"reason": error.message})
    detail: dict[str, object] = {
        "unchanged": same,
        "license": imported.report.get("license"),
        "signed": list(signed),
    }
    if source.body.model_pass:
        detail["pass"] = await _pass(skills, snap, runner, budget)
    return await asyncio.to_thread(
        _ended, records, fetch, "done", detail, fetched.commit, imported.import_id
    )


def fetches(
    records: store.ManagedRecords, source: str | None = None, *, limit: int = 100
) -> list[Fetch]:
    """The fetches, newest first, of one source or all."""
    if records.control.missing:
        return []
    with records.control.read() as tx:
        ids = tx.sql.execute(
            "SELECT fetch_id FROM managed_fetches WHERE (? IS NULL OR source=?) "
            "ORDER BY fetch_id DESC LIMIT ?",
            (source, source, max(1, min(limit, 1000))),
        ).fetchall()
        return [_fetch(tx.sql, fetch) for (fetch,) in ids]


def estimate(snap: Snapshot) -> int:
    """The tokens a pass over ``snap`` takes, about: its catalog's messages and its whole
    answer, and the texts its skills' embeddings read, at four characters a token."""
    asked = sum(len(str(message["content"])) for message in messages(snap))
    files = {f.path: f.content for f in snap.fetched.files}
    texts = 0
    for skill in snap.skills:
        content = files.get(f"{skill.name}/SKILL.md", b"").decode(errors="replace")
        texts += len(skill.name) + len(skill.description) + 2
        texts += min(len(body(content)), EMBEDDED_BODY)
    return (asked + texts) // 4 + ANSWER_TOKENS


async def _pass(
    skills: SkillStore, snap: Snapshot, runner: PassRunner | None, budget: int
) -> dict[str, object]:
    """The import's pass, or why it did not run: the import is kept without derived
    metadata either way."""
    if runner is None:
        return {"skipped": "the fetch's owner has no model connection for the import's pass"}
    tokens = estimate(snap)
    if tokens > budget:
        return {
            "refused": f"about {tokens:,} tokens, past a fetch's {budget:,}: the import is "
            "kept without derived metadata",
            "estimated": tokens,
        }
    return {"estimated": tokens, **await runner(skills, snap)}


def _open(db: sqlite3.Connection, source: str) -> int | None:
    found = db.execute(
        "SELECT fetch_id FROM managed_fetches WHERE source=? "
        "AND state IN ('asked','running','awaiting_source_host')",
        (source,),
    ).fetchone()
    return None if found is None else int(found[0])


def _open_fetch(records: store.ManagedRecords, fetch: int) -> Fetch:
    with records.control.read() as tx:
        found = _fetch(tx.sql, fetch)
    if found.state not in OPEN:
        raise ControlError(CONFLICT, f"fetch {fetch} ended {found.state}")
    return found


def _ended(
    records: store.ManagedRecords,
    fetch: int,
    state: State,
    detail: dict[str, object],
    commit: str | None = None,
    import_id: int | None = None,
) -> Fetch:
    with store.held() as lines, records.control.write() as tx:
        found = _fetch(tx.sql, fetch)
        if found.state not in OPEN:
            raise ControlError(CONFLICT, f"fetch {fetch} ended {found.state}")
        ended = _end(tx.sql, found, state, detail, commit=commit, import_id=import_id)
    store.emit(lines)
    return ended


def _end(
    db: sqlite3.Connection,
    found: Fetch,
    state: State,
    detail: dict[str, object],
    *,
    said: bool = True,
    commit: str | None = None,
    import_id: int | None = None,
) -> Fetch:
    """Move the fetch to ``state``, and keep an event of its source when it ends or first
    waits for the helper policy (MC-43), attributed to who asked it."""
    if len(json.dumps(detail)) > _DETAIL:
        detail = {**detail, "pass": {"omitted": "what the pass said is too large to keep"}}
    db.execute(
        "UPDATE managed_fetches SET state=?,commit_id=?,import_id=?,changed=?,detail=? "
        "WHERE fetch_id=?",
        (state, commit, import_id, store.now(), json.dumps(detail), found.fetch),
    )
    if said and state != "running":
        record = store.row(db, "source", found.source)
        revision = 0 if record is None else record.revision
        shown = {"fetch": found.fetch, "state": state, "commit": commit, **detail}
        store.event(db, found.actor, "fetched", "source", found.source, revision, revision, shown)
    return _fetch(db, found.fetch)


def _fetch(db: sqlite3.Connection, fetch: int) -> Fetch:
    row = db.execute(
        "SELECT fetch_id,source,ref,state,commit_id,import_id,actor,asked,changed,detail "
        "FROM managed_fetches WHERE fetch_id=?",
        (fetch,),
    ).fetchone()
    if row is None:
        raise ControlError(NOT_FOUND, f"there is no fetch {fetch}")
    return Fetch(
        fetch=row[0], source=row[1], ref=row[2], state=row[3], commit=row[4], import_id=row[5],
        actor=Actor.model_validate_json(row[6]), asked=row[7], changed=row[8],
        detail=json.loads(row[9]),
    )  # fmt: skip
