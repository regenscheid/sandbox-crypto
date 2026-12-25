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
from sandbox_science.orchestrator.documents.models import Author
from sandbox_science.orchestrator.skills import Fetched, Imported, SkillStore, Snapshot, snapshot
from sandbox_science.orchestrator.skills.derive import ANSWER_TOKENS, messages
from sandbox_science.orchestrator.skills.embeddings import EMBEDDED_BODY
from sandbox_science.orchestrator.skills.objects import WITHHELD
from sandbox_science.orchestrator.skills.packs import body

from . import store
from .records import NAMES, Actor, Source

OPEN: Final = ("asked", "running", "awaiting_source_host")
PASS_TOKENS: Final = 100_000
"""Tokens a fetch's pass may take, its embeddings with it, by its estimate (MC-39)."""
_REF: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_FULL: Final = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f-\x9f]")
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
    origin: str
    ref: str | None
    """The ref it fetches: the one asked, else the source's when it was asked; None for the
    default branch."""
    path: str | None
    state: State
    commit: str | None = None
    import_id: int | None = None
    actor: Actor
    """Who asked it."""
    asked: str
    changed: str
    detail: dict[str, object]


class Pending(Contract):
    """What a fetch owner is given to make a fetch: the origin, ref and path the fetch was
    asked with, and nothing else."""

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
        if effective is not None and _FULL.fullmatch(effective):
            effective = effective.lower()  # a full hash, as git reads it in either case
        if open_ := _open(db, source):
            raise ControlError(
                CONFLICT, f"fetch {open_} of {source} is still open: cancel it to ask another"
            )
        now = store.now()
        # The fetch's inputs are fixed now: a change of the source later is a later fetch's.
        made = db.execute(
            "INSERT INTO managed_fetches(source,origin,ref,path,state,actor,asked,changed,"
            "detail) VALUES(?,?,?,?,'asked',?,?,?,'{}')",
            (source, found.body.origin, effective, found.body.path or None,
             actor.model_dump_json(), now, now),
        ).lastrowid  # fmt: skip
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
            "SELECT fetch_id,source,ref,origin,path FROM managed_fetches "
            "WHERE state IN ('asked','running','awaiting_source_host') ORDER BY fetch_id"
        ).fetchall()
    return [Pending(fetch=r[0], source=r[1], ref=r[2], origin=r[3], path=r[4]) for r in rows]


def cancel(records: store.ManagedRecords, actor: Actor, source: str) -> Fetch:
    """End ``source``'s open fetch ``failed``, as cancelled by ``actor``, so that another
    may be asked; its owner's result, if one comes, is then refused as for an ended
    fetch."""

    def cancelled(db: sqlite3.Connection) -> Fetch:
        found = _open(db, source) if re.fullmatch(NAMES["source"], source) else None
        if found is None:
            raise ControlError(NOT_FOUND, f"{source!r} has no open fetch")
        reason = f"cancelled by {actor.shown}"
        return _end(db, _fetch(db, found), "failed", {"reason": reason}, by=actor)

    return records.write(actor, "cancel", "source", source, cancelled)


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
        said = _CONTROL.sub(" ", reason)[:_REASON]
        detail: dict[str, object] = {"reason": said} if said else {}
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
    """End an open fetch with the pack its owner got: its pass first, within its budget,
    when the source asks for it (MC-39), then the import, made as ``skills import`` makes
    one (SK-6, SK-13), and the fetch's ending in one transaction, which keeps no import
    once the fetch has ended otherwise, cancelled or its source removed; or failed with
    why, nothing kept. An owner that stops before the end makes the fetch again."""
    found = await asyncio.to_thread(_open_fetch, records, fetch)
    skills = SkillStore(records.control)
    with records.control.read() as tx:
        source = store.row(tx.sql, "source", found.source)
    passed: dict[str, object] | None = None
    try:
        if source is None or source.status != "active" or not isinstance(source.body, Source):
            raise ControlError(NOT_FOUND, f"source {found.source} was removed")
        # In a thread, since a pack at its limits takes seconds to read.
        snap = await asyncio.to_thread(snapshot, fetched)
        if source.body.model_pass:
            passed = await _pass(skills, snap, runner, budget)
        return await asyncio.to_thread(
            _imported, records, found, fetched, snap, signed, passed, skills
        )
    except _EndedError:
        if passed is not None:
            await asyncio.to_thread(_said_pass, records, found, passed)
        raise  # cancelled, or its source removed, meanwhile: no import was kept
    except ControlError as error:
        return await asyncio.to_thread(_ended, records, fetch, "failed", {"reason": error.message})


def _imported(
    records: store.ManagedRecords,
    found: Fetch,
    fetched: Fetched,
    snap: Snapshot,
    signed: tuple[str, ...],
    passed: dict[str, object] | None,
    skills: SkillStore,
) -> Fetch:
    """The import and the fetch's ending ``done``, in one transaction, once it is still
    open; the import is the asker's, as a skill import is its user's (SK-2)."""
    ended: list[Fetch] = []

    def within(db: sqlite3.Connection, imported: Imported, same: bool) -> None:
        _still_open(found.fetch, db)
        detail: dict[str, object] = {
            "unchanged": same,
            "license": imported.report.get("license"),
            "signed": list(signed),
        }
        if withheld := sum(item["reason"] == WITHHELD for item in fetched.skipped):
            detail["withheld"] = withheld
        if passed is not None:
            detail["pass"] = passed
        ended.append(
            _end(db, found, "done", detail, commit=fetched.commit, import_id=imported.import_id)
        )

    author = Author(kind="user", user=found.actor.shown)
    with store.held() as lines:
        skills.add(found.source, snap, author, within=within)
    store.emit(lines)
    return ended[0]


def _said_pass(records: store.ManagedRecords, found: Fetch, passed: dict[str, object]) -> None:
    """A pass whose fetch ended while it ran: what it cost and derived is an event of the
    source, since the fetch, which ended, keeps it no more (MC-43)."""
    with store.held() as lines, records.control.write() as tx:
        record = store.row(tx.sql, "source", found.source)
        revision = 0 if record is None else record.revision
        shown: dict[str, object] = {"fetch": found.fetch, "pass": passed}
        if len(json.dumps(shown)) > _DETAIL:
            shown["pass"] = {"omitted": "what the pass said is too large to keep"}
        store.event(tx.sql, found.actor, "pass", "source", found.source, revision, revision, shown)
    store.emit(lines)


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


_USAGE: Final = (
    # The pass of each of the latest fetches, where it ran: one skipped or refused took
    # nothing. A JSON true or false is no estimate or cost, though SQLite counts it as one.
    "SELECT total(CASE WHEN json_type(pass,'$.estimated')='integer' "
    "THEN json_extract(pass,'$.estimated') END), "
    "total(CASE WHEN json_type(pass,'$.derived.cost') IN ('integer','real') "
    "THEN json_extract(pass,'$.derived.cost') END), "
    "count(CASE WHEN json_type(pass,'$.derived.cost') IN ('integer','real') THEN 1 END) "
    "FROM (SELECT CASE WHEN json_type(detail,'$.pass')='object' "
    "AND json_type(detail,'$.pass.refused') IS NULL "
    "AND json_type(detail,'$.pass.skipped') IS NULL "
    "THEN json_extract(detail,'$.pass') END AS pass "
    "FROM managed_fetches ORDER BY fetch_id DESC LIMIT ?)"
)


def pass_usage(records: store.ManagedRecords, *, limit: int = 1000) -> tuple[int, float | None]:
    """What the import passes of the latest ``limit`` fetches took (MC-39): their estimated
    tokens, and their cost where the gateway reported one (None where it reported none); a
    pass skipped or refused took nothing. Summed by the store, so that no fetch's detail is
    parsed into Python for it, as the workspace's overview asks it at each read."""
    if records.control.missing:
        return 0, None
    with records.control.read() as tx:
        tokens, cost, costed = tx.sql.execute(_USAGE, (max(1, min(limit, 1000)),)).fetchone()
    return int(tokens), float(cost) if costed else None


def estimate(snap: Snapshot) -> int:
    """The tokens a pass over ``snap`` takes, at most about: its catalog's messages and its
    whole answer, sent once (the pass is not tried again within a fetch), and the texts its
    skills' embeddings read. ASCII counts at four bytes a token; every byte of any other
    character counts as a token, since text no tokenizer has seen, such as rare characters,
    can cost a token a byte. The owner's crypto packs come to about 93,000 this way."""
    texts = [str(message["content"]) for message in messages(snap)]
    files = {f.path: f.content for f in snap.fetched.files}
    for skill in snap.skills:
        content = files.get(f"{skill.name}/SKILL.md", b"").decode(errors="replace")
        texts.append(f"{skill.name}\n{skill.description}\n{body(content)[:EMBEDDED_BODY]}")
    data = "".join(texts).encode()
    plain = len(data.decode("ascii", errors="ignore"))
    return plain // 4 + (len(data) - plain) + ANSWER_TOKENS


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
    # The snapshot's files and skills, which its embeddings read, with no import yet: kept
    # only for a pass that runs, and kept as a cache if the fetch is cancelled meanwhile.
    await asyncio.to_thread(skills.keep, snap)
    return {"estimated": tokens, **await runner(skills, snap)}


class _EndedError(ControlError):
    """The fetch ended while its pack was being imported, which keeps nothing then."""


def _still_open(fetch: int, db: sqlite3.Connection) -> None:
    """In the import's own transaction: refuse it when the fetch ended meanwhile."""
    found = _fetch(db, fetch)
    if found.state not in OPEN:
        raise _EndedError(CONFLICT, f"fetch {fetch} ended {found.state}: no import is kept")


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
    by: Actor | None = None,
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
        actor = by or found.actor
        store.event(db, actor, "fetched", "source", found.source, revision, revision, shown)
    return _fetch(db, found.fetch)


def _fetch(db: sqlite3.Connection, fetch: int) -> Fetch:
    row = db.execute(
        "SELECT fetch_id,source,origin,ref,path,state,commit_id,import_id,actor,asked,changed,"
        "detail FROM managed_fetches WHERE fetch_id=?",
        (fetch,),
    ).fetchone()
    if row is None:
        raise ControlError(NOT_FOUND, f"there is no fetch {fetch}")
    return Fetch(
        fetch=row[0], source=row[1], origin=row[2], ref=row[3], path=row[4], state=row[5],
        commit=row[6], import_id=row[7], actor=Actor.model_validate_json(row[8]),
        asked=row[9], changed=row[10], detail=json.loads(row[11]),
    )  # fmt: skip
