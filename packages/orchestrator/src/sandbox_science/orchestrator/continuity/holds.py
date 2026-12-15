# SPDX-License-Identifier: MIT
"""Input held for the user, and the research it waits on (RS-11, RS-12).

A chat message, or a work request addressed to the session's main agent, that a run of
research work was offered and did not answer is held for that work, and only the user
sends it again; a new message never does (the owner's decisions of 2026-12-15). What
sends it depends on the work (the coordinator's design, which the owner can reverse):

- ``tree_resume``: the work is unfinished, the session's Resume continues its tree next,
  and no Resume of that tree was refused for good (``UNRESUMABLE``). That Resume sends
  it, by continuing the research it was offered to.
- ``stops_research``: the work is unfinished, but the session's Resume would not continue
  it now: a newer unfinished tree comes first, or a Resume of its tree was refused for
  good. The user's Send again or Discard of the item stops that research first, in the
  same write, so that no later Resume asks it again.
- ``send_again``: the work stopped, as a Stop leaves it, or there is none, as for input no
  run saw. The user's Send again or Discard; the session's Resume sends these too when no
  unfinished research waits for one.

A work request is held only once the attempt it was offered to has ended (``ended``):
while a run of its research holds the session's lease (``live``), that run may still
answer it, so it is not the user's to send again yet, and nothing stops that research for
it. ``stop_tree`` is the Stop of one tree that Send again and Discard use, never on a live
tree (``RUNNING``), and the session's Stop (``WorkRecords.stop_session``) for each tree it
stops. ``waits_for_model`` says whether the research the session's Resume continues
waits for the model service, during which fresh input waits for that Resume rather than
start a run that would fail the same way (D100; the coordinator's design too).
"""

from __future__ import annotations

import sqlite3
from typing import Final, Literal

from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.control.errors import CONFLICT

from .outage import UNAVAILABLE

USER_STOP: Final = "user_stop"
"""The reason of work and input the user's Stop stopped and held."""
UNRESUMABLE: Final = "unresumable"
"""How a work's reason begins when a Resume was refused for good for it, as a later Resume
would be refused the same way: its tree's recovery blueprint is lost; its saved attempt
names no model alias, or another than the session's now, or its legacy adapter history is
ambiguous; or an effect of it that no adapter reconciles (a call of a tool that needs
explicit reconciliation, an operation the worker does not know or lost, or a question,
delegation or resource decision with no durable record). A Resume that a process loss
interrupted, that the model service's outage stopped, that a store error ended, or that
only automatic recovery may not start, is not refused for good."""
RUNNING: Final = "running"
"""Why Send again or Discard is refused while a run of the item's research holds the
session's lease: that run may still answer it, and its research is not stopped for it."""
Release = Literal["tree_resume", "stops_research", "send_again"]
"""What sends a held item again (``ChatMessage.release``)."""


class UnresumableError(ControlError):
    """A Resume refused for good: the next one would be refused the same way, so what the
    tree's runs were offered is the user's to send again or discard (``UNRESUMABLE``)."""

    def __init__(self, message: str) -> None:
        super().__init__(CONFLICT, message)


def next_root(project: str, session: str) -> str:
    """SQL for the root the session's Resume continues now: a queued or running Resume's,
    or else the newest unfinished root's, as ``WorkRecords.request`` picks it, where
    ``project`` and ``session`` are the outer query's columns."""
    return (
        f"coalesce((SELECT q.root FROM research_resumes q WHERE q.project={project} "  # noqa: S608 - fixed columns
        f"AND q.session={session} AND q.status IN ('queued','running') LIMIT 1),"
        f"(SELECT n.work FROM research_work n WHERE n.project={project} "
        f"AND n.session={session} AND n.parent IS NULL "
        "AND n.state IN ('paused','blocked','waiting') ORDER BY n.work DESC LIMIT 1))"
    )


def resumable(work: str) -> str:
    """SQL: whether the session's Resume would continue the unfinished work ``work`` (an
    alias of ``research_work``) now: its tree is the one that Resume continues next, and
    no Resume was refused for good for that work or its tree's root. A descendant refused
    for good does not count: the Resume still claims the tree and continues its root."""
    return (
        f"{work}.root={next_root(f'{work}.project', f'{work}.session')} "  # noqa: S608 - fixed columns
        f"AND NOT EXISTS (SELECT 1 FROM research_work u WHERE u.project={work}.project "
        f"AND u.session={work}.session AND u.work IN ({work}.root,{work}.work) "
        f"AND u.state='blocked' AND u.reason GLOB '{UNRESUMABLE}:*')"
    )


def live(work: str, fresh: float) -> str:
    """SQL: whether the tree of the work ``work`` (an alias of ``research_work``) holds the
    session's run lease, renewed after ``fresh`` (seconds since the epoch): the lease of a
    run of one of its works, or one held while a Resume of it runs."""
    return (
        f"EXISTS (SELECT 1 FROM run_leases l WHERE l.project_id={work}.project "  # noqa: S608 - fixed columns
        f"AND l.session_id={work}.session AND l.renewed_at>{float(fresh)!r} AND ("
        "EXISTS (SELECT 1 FROM research_attempts la JOIN research_work lw "
        "USING(project,session,work) WHERE la.project=l.project_id "
        f"AND la.session=l.session_id AND la.run=l.run AND lw.root={work}.root) "
        "OR EXISTS (SELECT 1 FROM research_resumes lq WHERE lq.project=l.project_id "
        f"AND lq.session=l.session_id AND lq.root={work}.root AND lq.status='running')))"
    )


def ended(attempt: str, work: str, fresh: float) -> str:
    """SQL: whether the attempt ``attempt`` (an alias of ``research_attempts``) of the work
    ``work`` has ended: its outcome is saved, or its work is paused, blocked or stopped and
    no run of its tree holds the session's lease (``live``)."""
    return (
        f"({attempt}.outcome IS NOT NULL OR ({work}.state IN ('paused','blocked','stopped') "
        f"AND NOT {live(work, fresh)}))"
    )


def tree_live(db: sqlite3.Connection, project: str, session: str, root: str, fresh: float) -> bool:
    """Whether a run of ``root``'s tree holds the session's lease now (``live``)."""
    return (
        db.execute(
            "SELECT 1 FROM research_work w WHERE w.project=? AND w.session=? AND w.work=? "  # noqa: S608 - fixed fragments
            f"AND {live('w', fresh)}",
            (project, session, root),
        ).fetchone()
        is not None
    )


RELEASED_FOR: Final = (
    "SELECT 1 FROM research_observations o WHERE o.project=w.project AND o.session=w.session "
    "AND o.work=w.work AND o.kind='request_released' AND o.identity={0}.request_id"
)
"""The user sent the work request ``{0}`` again, from the hold of the work ``w``."""
RESEARCH_OFFER: Final = (
    "SELECT 1 FROM run_members m JOIN research_attempts a USING(project,session,run) "  # noqa: S608 - fixed fragments
    "JOIN research_work w USING(project,session,work) "
    "WHERE m.project={0}.project_id AND m.session={0}.session_id "
    "AND m.collection='offered:requests' AND m.value={0}.request_id "
    "AND w.state!='completed' AND NOT EXISTS (" + RELEASED_FOR + ")"
)
"""A run of research work that did not complete was offered the work request ``{0}``: no
other run is offered it, and it starts none, whether the work is unfinished or stopped
(RS-6b, RS-12; the owner's decision of 2026-12-15)."""
STOP_HELD: Final = (
    "SELECT 1 FROM research_observations h JOIN research_work w ON w.project=h.project "  # noqa: S608 - fixed fragments
    "AND w.session=h.session AND w.work=h.work WHERE h.project={0}.project_id "
    "AND h.session={0}.session_id AND h.kind='request_held' AND h.identity={0}.request_id "
    "AND w.state!='completed' AND NOT EXISTS (" + RELEASED_FOR + ")"
)
"""The user's Stop held the work request ``{0}``, which waited for the research ``w``, and
the user has not sent it again (``hold_requests``)."""
DISCARDED: Final = (
    "SELECT 1 FROM research_observations d WHERE d.project={0}.project_id "
    "AND d.session={0}.session_id AND d.kind='request_discarded' AND d.identity={0}.request_id"
)
"""The user discarded the work request ``{0}``: nothing offers it again, and no run
answers it."""


def stop_tree(
    db: sqlite3.Connection,
    project: str,
    session: str,
    root: str,
    now: str,
    *,
    hold: bool = True,
) -> int:
    """In a write transaction, stop ``root``'s tree as the user's Stop stops one: its
    unfinished works are stopped (``user_stop``), a queued Resume of it is blocked, and,
    with ``hold``, the queued chat input its runs were offered is held for the user; how
    many works stopped."""
    db.execute(
        "WITH RECURSIVE tree(work) AS (SELECT work FROM research_work "
        "WHERE project=? AND session=? AND work=? UNION ALL SELECT w.work "
        "FROM research_work w JOIN tree p ON w.parent=p.work WHERE w.project=? "
        "AND w.session=?) UPDATE research_work SET state='stopped',reason=? "
        "WHERE project=? AND session=? AND work IN tree "
        "AND state NOT IN ('completed','stopped')",
        (project, session, root, project, session, USER_STOP, project, session),
    )
    # A statement that begins with WITH has no row count in sqlite3.
    stopped = int(db.execute("SELECT changes()").fetchone()[0])
    db.execute(
        "UPDATE research_resumes SET status='blocked',reason=? WHERE project=? AND session=? "
        "AND root=? AND status='queued'",
        (USER_STOP, project, session, root),
    )
    if not hold:
        return stopped
    db.execute(
        "UPDATE session_messages SET state='held',reason=?,updated_at=? WHERE project_id=? "
        "AND session_id=? AND state='queued' AND offered IN (SELECT a.run "
        "FROM research_attempts a JOIN research_work w USING(project,session,work) "
        "WHERE w.project=? AND w.session=? AND w.root=?)",
        (USER_STOP, now, project, session, project, session, root),
    )
    return stopped


def hold_requests(db: sqlite3.Connection, project: str, session: str, root: str, now: float) -> int:
    """In a write transaction, hold with ``root``'s research every work request of the
    session that waits for a run: not answered, not delivered, discarded by no one, and
    held by nothing now, a hold the user's Send again ended among them. So the user's Stop
    holds what waited for the model service with the research it waited for; how many."""
    return db.execute(
        "INSERT OR IGNORE INTO research_observations SELECT n.project_id,n.session_id,?,"  # noqa: S608 - fixed fragments
        "'request_held',n.request_id,?,'{}' FROM annotation_requests n "
        "WHERE n.project_id=? AND n.session_id=? AND n.state!='responded' "
        f"AND n.delivered_run IS NULL AND NOT EXISTS ({RESEARCH_OFFER.format('n')}) "
        f"AND NOT EXISTS ({STOP_HELD.format('n')}) AND NOT EXISTS ({DISCARDED.format('n')})",
        (root, now, project, session),
    ).rowcount


def waiting_root(db: sqlite3.Connection, project: str, session: str) -> str | None:
    """The root of the research the session's Resume continues next, when that research
    stopped because the model service could not be reached and a Resume can still continue
    it (``waits_for_model``), in a transaction of the control store."""
    found = db.execute(
        "SELECT w.root FROM research_work w WHERE w.project=? AND w.session=? "  # noqa: S608 - fixed fragments
        f"AND w.state IN ('paused','blocked') AND w.reason GLOB ? AND {resumable('w')} LIMIT 1",
        (project, session, f"{UNAVAILABLE}:*"),
    ).fetchone()
    return None if found is None else str(found[0])


def waits_for_model(db: sqlite3.Connection, project: str, session: str) -> bool:
    """Whether the research the session's Resume continues next stopped because the model
    service could not be reached (D100), and a Resume can still continue it: one refused
    for good (``UNRESUMABLE``) leaves nothing to wait for."""
    return waiting_root(db, project, session) is not None


def failed_resumes(db: sqlite3.Connection, project: str, session: str) -> list[str]:
    """The roots of every unfinished tree of the session whose latest Resume failed, for
    any cause but the user's Stop: what the user's Stop stops too, so that research a
    Resume cannot continue always has a way out (the coordinator's design)."""
    return [
        str(row[0])
        for row in db.execute(
            "SELECT DISTINCT q.root FROM research_resumes q WHERE q.project=? AND q.session=? "
            "AND q.status='blocked' AND coalesce(q.reason,'')!=? AND q.created=(SELECT "
            "max(p.created) FROM research_resumes p WHERE p.project=q.project "
            "AND p.session=q.session AND p.root=q.root) AND EXISTS (SELECT 1 "
            "FROM research_work w WHERE w.project=q.project AND w.session=q.session "
            "AND w.root=q.root AND w.state NOT IN ('completed','stopped')) ORDER BY q.root",
            (project, session, USER_STOP),
        )
    ]


def waiting_on_model(db: sqlite3.Connection, project: str, session: str) -> list[str]:
    """The roots of every tree of the session that waits for the model service: what the
    user's Stop stops, so that no wait for the model is left in the session."""
    return [
        str(row[0])
        for row in db.execute(
            "SELECT DISTINCT root FROM research_work WHERE project=? AND session=? "
            "AND state IN ('paused','blocked') AND reason GLOB ? ORDER BY root",
            (project, session, f"{UNAVAILABLE}:*"),
        )
    ]
