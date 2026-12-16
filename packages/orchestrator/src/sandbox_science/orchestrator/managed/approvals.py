# SPDX-License-Identifier: MIT
"""What control observes of each server in the owners' registrations, and the operator's
approvals among it (docs/specs/managed-connectors-and-skills.md, MC-16, MC-31, MC-43).

An approval is never the app's: the operator's command or configuration widens a bound
(MC-12, MC-13), and control sees it only in what an owner registers for a project's
connector. Control keeps what it saw as events of its own way, ``owner``, on the
assignment, each when its state there changes:

- ``awaiting``, with the reason and the policy revision compared, when the server is left
  out awaiting the project's policy or the pool ceiling (``APPROVED``), again under each new
  policy revision while it waits;
- once a later registration holds the server, served or for listings only (MC-31):
  ``approved`` when the operator's side changed, else ``held``. A record's change ends a
  wait too (its URL or headers made those the policy names, the server or its assignment
  made again), and the observations cannot tell which change a registration shows, so a
  server whose record or assignment changed after the wait compared, by anyone but control,
  is ``held``, whatever else changed meanwhile. Otherwise, the pool ceiling decides by the
  policy's name and host of the server, so a server held after awaiting the ceiling was
  approved; and one held after awaiting its policy was approved only under another policy
  revision than the one it last awaited under;
- ``listed`` when the server is first held for listings only otherwise, and ``served`` when
  a server last held so is served: the knowledge, kept across restarts, of which servers no
  run may be offered while their project's registration is missing (``View.listed``).

The latest observation of the assignment decides what is due, so polls and restarts write
nothing again, and an approval made while control was down is recorded at its first read.
At most ``PER_HOUR`` other observations than approvals of one assignment are written an
hour: the last is ``paused``, with the state then, after which only an approval is written
until the hour has passed. A pause that saw the server waiting is that wait (``Seen.wait``),
which an approval ends as an ``awaiting`` would, so none is lost to the pause; and since no
``awaiting`` is written while paused, an approval cannot be written more than once a pause.
Observations change no record, so they are not ``managed change:`` lines: an approval is
said as ``managed approval observed: …``, which is said even when its event cannot be
written.

What a registration shows is what its owner made of the records when it read them, which
control sees only once the owner registers it: a record change made between that read and
control's first read of the registration, before any event of the wait it shows was written,
is not seen as one. Such a race credits an approval only for a wait on the policy (no record
moves a server past the ceiling), and only if the project's policy revision also changed
before the owner read the records again.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Collection, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, timedelta
from typing import Final

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.managed_connectors import LISTED, Reason
from sandbox_science.orchestrator.control import ControlError, ControlStore

from .records import Actor
from .store import event, held

_log = logging.getLogger(__name__)

APPROVED: Final[frozenset[Reason]] = frozenset({"awaiting_policy", "awaiting_ceiling"})
"""The reasons the operator's approval ends (MC-13). A freed slot or an accepted
classification is none: the one is the owners', the other an admin's, recorded by the
worker."""
OBSERVER: Final = Actor(way="owner", name="control")
"""Who records an observation: control, reading an owner's registration."""
PER_HOUR: Final = 8
"""Observations of one assignment written in an hour, at most, approvals aside: an owner
whose registrations flap cannot grow the events without bound. An approval ends a wait
written before it, an ``awaiting`` or a ``paused``, so there are no more of them than of
those. A server's life takes four (awaiting, approved, then served once classified), each
hours or days apart."""
WINDOW: Final = timedelta(hours=1)


@dataclass(frozen=True)
class Approved:
    """An approval control observed in an owner's registration (MC-43): ``server`` of
    ``project`` held (``served``, or ``listed`` for listings only) under the policy revision
    ``policy``, left out for ``before``."""

    project: str
    server: str
    policy: str | None
    before: str | None
    held: str = "served"


def said_approved(found: Approved) -> None:
    """The observed approval as a log line of its own kind, apart from the records' own
    changes (``managed change:``), since no record changed."""
    how = "held for listings only" if found.held == "listed" else "served"
    _log.info(
        "managed approval observed: %s/%s %s under the policy revision %s, %s before",
        found.project, found.server, how, found.policy or "unnamed", found.before,
    )  # fmt: skip


@dataclass(frozen=True)
class Seen:
    """An assignment's latest observation: its operation and detail, and ``event``, the
    latest event of the store when it was written (its own)."""

    operation: str
    detail: Mapping[str, object]
    event: int = 0

    @property
    def wait(self) -> tuple[object, object] | None:
        """The wait it saw, as the reason and the policy revision: an ``awaiting``, or a
        ``paused`` that saw the server waiting; None for any other."""
        if self.operation == "awaiting":
            return self.detail.get("reason"), self.detail.get("policy")
        if self.operation == "paused" and self.detail.get("state") in APPROVED:
            return self.detail.get("state"), self.detail.get("policy")
        return None

    @property
    def listed(self) -> bool:
        """Whether it last saw the server held for listings only."""
        if self.operation in ("approved", "held"):
            return self.detail.get("held") == "listed"
        if self.operation == "paused":
            return self.detail.get("state") == "listed"
        return self.operation == "listed"


def state(server: str, servers: Collection[str], left_out: Mapping[str, str]) -> str | None:
    """What a registration shows of ``server`` that an observation follows: ``served``,
    ``listed`` (held for listings only), a reason of ``APPROVED``, or None for anything
    else (left out for another reason, or not named)."""
    reason = left_out.get(server)
    if server in servers:
        return "listed" if reason == LISTED else "served"
    return reason if reason in APPROVED else None


def change(
    seen: Seen | None, shown: str, policy: str | None, *, changed: bool = False
) -> tuple[str, dict[str, object]] | None:
    """The observation due when a registration under the policy revision ``policy`` shows
    ``shown`` (``state``) after ``seen``; ``changed`` when a change of the server's record or
    its assignment was recorded since (``records_changed``). None when it says nothing new."""
    wait = seen.wait if seen is not None else None
    if shown in APPROVED:
        return (
            None if wait == (shown, policy) else ("awaiting", {"reason": shown, "policy": policy})
        )
    if wait is not None:
        before, since = wait
        operator = not changed and (
            before == "awaiting_ceiling"
            or (before == "awaiting_policy" and None not in (policy, since) and policy != since)
        )
        detail = {"before": before, "since": since, "policy": policy, "held": shown}
        return ("approved" if operator else "held"), detail
    listed = seen is not None and seen.listed
    if shown == "listed" and not listed:
        return "listed", {"policy": policy}
    if shown == "served" and listed:
        return "served", {"policy": policy}
    return None


def observe(
    control: ControlStore,
    project: str,
    servers: Collection[str],
    left_out: Mapping[str, str],
    policy: str | None,
    *,
    clock: Clock = SYSTEM_CLOCK,
) -> list[Approved]:
    """Record what an owner's registration of ``project`` shows of each server the records
    assign to it, in one transaction (see the module). Returns the approvals, each said; one
    whose event could not be written is said all the same, and the error raised."""
    if control.missing:
        return []
    cutoff = (clock.now() - WINDOW).astimezone(UTC).isoformat(timespec="seconds")
    found: list[Approved] = []
    try:
        with held(), control.write() as tx:  # its event lines are not changes: none is said
            planned: list[tuple[str, int, str, dict[str, object]]] = []
            for server in sorted({*servers, *left_out}):
                shown = state(server, servers, left_out)
                name = f"{project}/{server}"
                assigned = tx.sql.execute(
                    "SELECT revision FROM managed_records WHERE kind='assignment' AND name=? "
                    "AND status='active'",
                    (name,),
                ).fetchone()
                if shown is None or assigned is None:
                    continue  # nothing it follows, or no assignment of the records' now
                seen = latest(tx.sql, name)
                moved = (
                    seen is not None
                    and seen.wait is not None
                    and records_changed(tx.sql, project, server, seen.event)
                )
                due = change(seen, shown, policy, changed=moved)
                if due is None:
                    continue
                operation, detail = due
                if operation == "approved":
                    # Written whatever the pause: it ends a wait written before it.
                    found.append(
                        Approved(project, server, policy, str(detail["before"]), str(shown))
                    )
                    planned.append((name, int(assigned[0]), operation, detail))
                    continue
                (recent,) = tx.sql.execute(
                    "SELECT count(*) FROM managed_events WHERE kind='assignment' AND name=? "
                    "AND way='owner' AND operation!='approved' AND at>=?",
                    (name, cutoff),
                ).fetchone()
                if recent >= PER_HOUR:
                    continue  # paused until the hour has passed
                if recent == PER_HOUR - 1:
                    operation, detail = "paused", dict[str, object](state=shown, policy=policy)
                    _log.warning(
                        "observations of %s's connector registration of %s pause for an hour: "
                        "it changed %d times in one",
                        project, server, PER_HOUR,
                    )  # fmt: skip
                planned.append((name, int(assigned[0]), operation, detail))
            for name, revision, operation, detail in planned:
                event(tx.sql, OBSERVER, operation, "assignment", name, revision, revision, detail)
    finally:
        # Said once it commits, or, when its event cannot be written (a store whose events
        # refuse the way, say), said all the same: the line is then all that says it.
        for approval in found:
            said_approved(approval)
    return found


def latest(db: sqlite3.Connection, name: str) -> Seen | None:
    """The latest observation of the assignment ``name``."""
    row = db.execute(
        "SELECT operation, detail, event_id FROM managed_events WHERE kind='assignment' "
        "AND name=? AND way='owner' AND outcome='done' ORDER BY event_id DESC LIMIT 1",
        (name,),
    ).fetchone()
    return Seen(str(row[0]), json.loads(row[1]), int(row[2])) if row is not None else None


def records_changed(db: sqlite3.Connection, project: str, server: str, since: int) -> bool:
    """Whether a change of the record of ``server``, or of its assignment to ``project``,
    was recorded after the event ``since``: any but control's own observations."""
    return (
        db.execute(
            "SELECT 1 FROM managed_events WHERE event_id>? AND way!='owner' AND outcome='done' "
            "AND ((kind='server' AND name=?) OR (kind='assignment' AND name=?)) LIMIT 1",
            (since, server, f"{project}/{server}"),
        ).fetchone()
        is not None
    )


def mark(db: sqlite3.Connection) -> int:
    """The store's latest event: what a record change is recorded after."""
    (found,) = db.execute("SELECT coalesce(max(event_id), 0) FROM managed_events").fetchone()
    return int(found)


def listed(db: sqlite3.Connection) -> dict[str, frozenset[str]]:
    """Each project's servers its latest observations last saw held for listings only."""
    found: dict[str, set[str]] = {}
    for name, operation, detail in db.execute(
        "SELECT name, operation, detail FROM managed_events WHERE event_id IN (SELECT "
        "max(event_id) FROM managed_events WHERE kind='assignment' AND way='owner' "
        "AND outcome='done' GROUP BY name)"
    ).fetchall():
        if Seen(str(operation), json.loads(detail)).listed:
            project, _, server = str(name).partition("/")
            found.setdefault(project, set()).add(server)
    return {project: frozenset(servers) for project, servers in found.items()}


def said_only(
    memory: dict[str, Seen],
    db: sqlite3.Connection,
    project: str,
    servers: Collection[str],
    left_out: Mapping[str, str],
    policy: str | None,
) -> list[Approved]:
    """``observe``'s approvals, kept in ``memory`` alone, as M2 said them, for a store that
    refuses the observations' events but keeps the records' (``db``): each approval is
    said, and nothing is recorded."""
    found: list[Approved] = []
    at = mark(db)
    for server in sorted({*servers, *left_out}):
        shown = state(server, servers, left_out)
        name = f"{project}/{server}"
        seen = memory.get(name)
        moved = (
            seen is not None
            and seen.wait is not None
            and records_changed(db, project, server, seen.event)
        )
        due = change(seen, shown, policy, changed=moved) if shown is not None else None
        if due is None:
            continue
        memory[name] = Seen(*due, event=at)
        if due[0] == "approved":
            found.append(Approved(project, server, policy, str(due[1]["before"]), str(shown)))
    for approval in found:
        said_approved(approval)
    return found


class Observations:
    """The registrations control reads, each recorded (``observe``) in the order read, on a
    thread of its own, so that no store write waits on the event loop. A write that fails
    is logged, and the next change of the project's registration, or control's next start,
    tries again; a store whose events refuse the way ``owner`` (one made at version 100
    before it was admitted) leaves them in memory until control restarts, each approval
    still said (``said_only``)."""

    def __init__(self, control: ControlStore, *, clock: Clock = SYSTEM_CLOCK) -> None:
        self.control, self.clock = control, clock
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="managed-observed")
        self._memory: dict[str, Seen] | None = None
        """What was observed, once the store refused the events: None until then."""

    def __call__(
        self,
        project: str,
        servers: Collection[str],
        left_out: Mapping[str, str],
        policy: str | None,
    ) -> None:
        try:
            self._pool.submit(self.record, project, tuple(servers), dict(left_out), policy)
        except RuntimeError:
            # Closed: control is stopping, and its next start reads the registration again.
            _log.debug("%s's connector registration was read after control stopped", project)

    def record(
        self,
        project: str,
        servers: Collection[str],
        left_out: Mapping[str, str],
        policy: str | None,
    ) -> list[Approved]:
        try:
            if self._memory is None:
                try:
                    return observe(
                        self.control, project, servers, left_out, policy, clock=self.clock
                    )
                except sqlite3.IntegrityError as exc:
                    # The store's events refuse these: say them from memory from now on.
                    _log.error(
                        "the control store refuses control's observations (%s): from now on "
                        "they are kept in memory until control restarts, each approval only "
                        "said",
                        exc,
                    )
                    self._memory = {}
            with self.control.read() as tx:
                return said_only(self._memory, tx.sql, project, servers, left_out, policy)
        except (ControlError, sqlite3.Error) as exc:
            _log.error(
                "what %s's connector registration shows could not be recorded: %s", project, exc
            )
            return []
        except Exception:
            # On the pool's thread nothing else would say it: a future's error is kept unread.
            _log.exception("what %s's connector registration shows was not recorded", project)
            return []

    def close(self) -> None:
        """Record what was read, then stop. Blocking."""
        self._pool.shutdown(wait=True)
