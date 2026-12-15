# SPDX-License-Identifier: MIT
"""The operator's approvals control observes in the owners' registrations
(docs/specs/managed-connectors-and-skills.md, MC-16, MC-43).

An approval is never the app's: the operator's command or configuration widens a bound
(MC-12, MC-13), and control sees it only in what an owner registers for a project's
connector: a server it left out awaiting the project's policy or the pool ceiling that a
later registration holds, served or for listings only while it awaits its classification
(MC-31). Control keeps what it saw as events of its own way, ``owner``, on the assignment:
``awaiting`` when it first sees the server left out for one of those reasons, and
``approved``, with the policy revision the owner compiled against, when it next sees the
server held. The latest of them for the assignment decides whether one is due, so each is
written once, whatever control's polls and restarts, and an approval made while control
was down is seen at its first read. They change no record, so they are not ``managed
change:`` lines: an approval is said as ``managed approval observed: …``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Collection, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Final

from sandbox_science.contracts.managed_connectors import Reason
from sandbox_science.orchestrator.control import ControlError, ControlStore

from .records import Actor
from .store import event, held

_log = logging.getLogger(__name__)

APPROVED: Final[frozenset[Reason]] = frozenset({"awaiting_policy", "awaiting_ceiling"})
"""The reasons the operator's approval ends (MC-13): a server left out for one, held in the
owner's next registration, was approved. A freed slot or an accepted classification is
none: the one is the owners', the other an admin's, recorded by the worker."""
OBSERVER: Final = Actor(way="owner", name="control")
"""Who records an observation: control, reading an owner's registration."""


@dataclass(frozen=True)
class Approved:
    """An approval control observed in an owner's registration (MC-43): ``server`` of
    ``project`` held under the policy revision ``policy``, left out for ``before``."""

    project: str
    server: str
    policy: str | None
    before: str | None


def said_approved(found: Approved) -> None:
    """The observed approval as a log line of its own kind, apart from the records' own
    changes (``managed change:``), since no record changed."""
    _log.info(
        "managed approval observed: %s/%s served under the policy revision %s, %s before",
        found.project, found.server, found.policy or "unnamed", found.before,
    )  # fmt: skip


def observe(
    control: ControlStore,
    project: str,
    servers: Collection[str],
    left_out: Mapping[str, str],
    policy: str | None,
) -> list[Approved]:
    """Record what an owner's registration of ``project`` shows, in one transaction: an
    ``awaiting`` event for each assigned server left out for a reason of ``APPROVED`` that
    the latest observation of its assignment does not already say, and an ``approved``
    event for each assigned server the connector holds (``servers``) whose latest
    observation is ``awaiting``. Returns the approvals, each said once it commits."""
    if control.missing:
        return []
    found: list[Approved] = []
    with held(), control.write() as tx:  # its event lines are not changes: none is said
        for server in sorted({*servers, *left_out}):
            name = f"{project}/{server}"
            assigned = tx.sql.execute(
                "SELECT revision FROM managed_records WHERE kind='assignment' AND name=? "
                "AND status='active'",
                (name,),
            ).fetchone()
            if assigned is None:
                continue  # the records no longer assign it: nothing of theirs to observe
            revision = int(assigned[0])
            last = _latest(tx.sql, name)
            reason = left_out.get(server)
            if server not in servers:
                if reason in APPROVED and last != ("awaiting", reason):
                    detail: dict[str, object] = {"reason": reason, "policy": policy}
                    event(tx.sql, OBSERVER, "awaiting", "assignment", name, revision, revision,
                          detail)  # fmt: skip
            elif last is not None and last[0] == "awaiting":
                detail = {"before": last[1], "policy": policy}
                event(tx.sql, OBSERVER, "approved", "assignment", name, revision, revision, detail)
                found.append(Approved(project, server, policy, last[1]))
    for approval in found:
        said_approved(approval)
    return found


def _latest(db: sqlite3.Connection, name: str) -> tuple[str, str | None] | None:
    """The latest observation of an assignment: its operation and the reason it awaited."""
    row = db.execute(
        "SELECT operation, detail FROM managed_events WHERE kind='assignment' AND name=? "
        "AND way='owner' AND outcome='done' ORDER BY event_id DESC LIMIT 1",
        (name,),
    ).fetchone()
    if row is None:
        return None
    detail = json.loads(row[1])
    if row[0] == "awaiting":
        return "awaiting", str(detail.get("reason"))
    return str(row[0]), str(detail.get("before"))


class Observations:
    """The registrations control reads, each recorded (``observe``) in the order read, on a
    thread of its own, so that no store write waits on the event loop. A write that fails
    is logged, and the next change of the project's registration, or control's next start,
    tries again."""

    def __init__(self, control: ControlStore) -> None:
        self.control = control
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="managed-observed")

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
            return observe(self.control, project, servers, left_out, policy)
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
