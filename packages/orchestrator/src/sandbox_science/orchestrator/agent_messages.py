# SPDX-License-Identifier: MIT
"""Durable, direct-parent messages for a research run tree.

The sender records a message once under its tool operation ID. The recipient sees it
at a model-call safe point, and its saved run record acknowledges delivery. A run that
dies before saving its record leaves the message for the next attempt of that logical
recipient (the session root, or a delegation's durable work). The mailbox does not
make a child see the root's chat or grant either agent authority beyond its role.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC
from typing import TYPE_CHECKING, Any, Final, Protocol, cast

from pydantic import Field

from sandbox_science.contracts import SYSTEM_CLOCK, Clock, ExecutionContext, new_id
from sandbox_science.contracts.model import Contract

from .agent_message_routes import received_by, recipient_state, recipient_target, work_for_run
from .aio import threaded
from .context.history.receipts import Receipts
from .control import ControlError, ControlStore
from .control.errors import CONFLICT, INTERNAL, INVALID_REQUEST, NOT_FOUND, POLICY_DENIED
from .delegation.records import (
    HANDOVER,
    Reopened,
    ReopenPlan,
    hand_over_in,
    handover_refusal,
    named_results,
    reopen_in,
)
from .delegation.references import (
    MAX_REFERENCES,
    ReferenceInput,
    References,
    message_part,
    resolve,
)
from .documents import DocumentStore
from .documents.agent_text import agent_text
from .hooks import Closing, Notice, Point, RunView, TurnHook
from .model import ToolSpec
from .notices import AGENT_INSTRUCTION, AGENT_REPORT
from .projects import RunRecord, run_id_of
from .runstate import LEASE_SECONDS
from .worker_client import dump

if TYPE_CHECKING:
    from .delegation.requests import ChildRequests

_log = logging.getLogger(__name__)

SOURCE: Final = "agent_messages"
MAX_BODY: Final = 4096
PAGE: Final = 100
"""The most messages one ``listing`` page holds."""
WAIT_MAX: Final = 300.0
UNDELIVERED: Final = (
    "An agent message's delegated recipient ended before acknowledging it. The root "
    "receives this delivery failure; decide whether the instruction or report still "
    "needs action."
)


@dataclass(frozen=True)
class AgentMessage:
    message_id: str
    sender_run: str
    sender_delegation: str | None
    recipient_delegation: str | None
    body: str
    created_at: str
    delivered_run: str | None
    """The recipient's run whose model call saw it; never a root's that received it as a
    delivery failure (``failure_run``)."""
    references: tuple[dict[str, Any], ...] = ()
    """The sender's records it references, as resolved (PD-44, CM-37b)."""
    failure_run: str | None = None
    """The root run that received it as a delivery failure, its recipient having closed
    before it saw it (PD-44)."""


def _row(row: tuple[object, ...]) -> AgentMessage:
    refs: object = json.loads(str(row[7]))
    return AgentMessage(
        str(row[0]),
        str(row[1]),
        None if row[2] is None else str(row[2]),
        None if row[3] is None else str(row[3]),
        str(row[4]),
        str(row[5]),
        None if row[6] is None else str(row[6]),
        tuple(cast(list[dict[str, Any]], refs)) if isinstance(refs, list) else (),
        None if row[8] is None else str(row[8]),
    )


_COLUMNS: Final = (
    "message_id, sender_run, sender_delegation, recipient_delegation, body, "
    "created_at, delivered_run, refs, failure_run"
)


@dataclass(frozen=True)
class Sent:
    """A message to a child, and the returned task it reopened, if it did (PD-46)."""

    message: AgentMessage
    reopened: Reopened | None = None


class Reopener(Protocol):
    """The parent's delegations, which run a returned task a message reopens (PD-46)."""

    async def plan_reopen(self, delegation_id: str, *, take_over: bool = False) -> ReopenPlan:
        """The run a reopening of ``delegation_id`` would start, the bounds it is admitted
        under, and the parent's plan fence's word on it; with ``take_over``, as a hand-over
        of a task of an earlier tree would reopen it."""
        ...

    async def reopened(self, reopened: Reopened) -> None:
        """Run the reopened task's next run, as the parent's child."""
        ...

    @property
    def work(self) -> str | None:
        """The parent's durable work, when it is a Resume's continuation."""
        ...

    async def unused(self, plan: ReopenPlan) -> None:
        """End what ``plan`` made for a reopening that did not happen: an accepted task's
        new environment, so that none is left behind."""
        ...


@dataclass(frozen=True)
class MessagePage:
    """One page of a session's messages, oldest first, and whether more follow."""

    messages: tuple[AgentMessage, ...]
    has_more: bool


class AgentMessageStore:
    """One transactional mailbox for a session's direct parent/child relationships."""

    def __init__(
        self, control: ControlStore | DocumentStore, *, clock: Clock = SYSTEM_CLOCK
    ) -> None:
        """``control`` may be a document store, whose control store is read: the
        workspace reads the mailbox through its read-only one."""
        self.control = control if isinstance(control, ControlStore) else control.control
        self.clock = clock

    def listing(
        self, project: str, session: str, *, after: str | None = None, limit: int = PAGE
    ) -> MessagePage:
        """The session's messages in the order they were sent, after the message
        ``after`` (exclusive), at most ``limit``; it only reads. A cursor that is not a
        message of this session is not found; a store not made yet has no messages."""
        if not 1 <= limit <= PAGE:
            raise ControlError(INVALID_REQUEST, f"a page holds 1 to {PAGE} messages")
        if self.control.missing:
            if after is not None:
                raise ControlError(NOT_FOUND, f"no message {after!r} in this session")
            return MessagePage((), False)
        with self.control.read() as tx:
            start = 0
            if after is not None:
                row = tx.sql.execute(
                    "SELECT rowid FROM agent_messages WHERE project_id=? AND session_id=? "
                    "AND message_id=?",
                    (project, session, after),
                ).fetchone()
                if row is None:
                    raise ControlError(NOT_FOUND, f"no message {after!r} in this session")
                start = int(row[0])
            rows = tx.sql.execute(
                f"SELECT {_COLUMNS} FROM agent_messages WHERE project_id=? AND session_id=? "  # noqa: S608 - fixed columns
                "AND rowid>? ORDER BY rowid LIMIT ?",
                (project, session, start, limit + 1),
            ).fetchall()
        return MessagePage(tuple(_row(row) for row in rows[:limit]), len(rows) > limit)

    def _live(self, db: sqlite3.Connection, project: str, session: str, run: str) -> None:
        lease = db.execute(
            "SELECT run, renewed_at FROM run_leases WHERE project_id=? AND session_id=?",
            (project, session),
        ).fetchone()
        if (
            lease is None
            or lease[0] != run
            or lease[1] <= self.clock.now().timestamp() - LEASE_SECONDS
        ):
            raise ControlError(CONFLICT, "the research tree no longer holds its session")

    @staticmethod
    def _delegation(
        db: sqlite3.Connection, project: str, session: str, delegation: str
    ) -> tuple[str, str, object]:
        row = db.execute(
            "SELECT parent, run, ended FROM delegations WHERE project_id=? AND "
            "session_id=? AND delegation_id=?",
            (project, session, delegation),
        ).fetchone()
        if row is None:
            raise ControlError(NOT_FOUND, f"no delegation {delegation!r} in this session")
        return str(row[0]), str(row[1]), row[2]

    @staticmethod
    def _ancestor(
        db: sqlite3.Connection, project: str, session: str, parent_run: str
    ) -> tuple[str, str | None]:
        row = db.execute(
            "SELECT delegation_id, parent FROM delegations WHERE project_id=? AND "
            "session_id=? AND run=?",
            (project, session, parent_run),
        ).fetchone()
        return (parent_run, None) if row is None else (str(row[1]), str(row[0]))

    def _existing(
        self,
        db: sqlite3.Connection,
        project: str,
        session: str,
        operation: str,
        sender: str,
        recipient: str | None,
        body: str,
        references: tuple[dict[str, Any], ...] = (),
    ) -> AgentMessage | None:
        row = db.execute(
            f"SELECT {_COLUMNS} FROM agent_messages WHERE project_id=? AND session_id=? "  # noqa: S608 - fixed columns
            "AND operation_id=?",
            (project, session, operation),
        ).fetchone()
        if row is None:
            return None
        found = _row(row)
        if (found.sender_run, found.recipient_delegation, found.body, found.references) != (
            sender,
            recipient,
            body,
            references,
        ):
            raise ControlError(CONFLICT, f"operation {operation!r} sent another message")
        return found

    def _insert(
        self,
        db: sqlite3.Connection,
        project: str,
        session: str,
        operation: str,
        sender: str,
        sender_delegation: str | None,
        recipient: str | None,
        body: str,
        references: tuple[dict[str, Any], ...] = (),
    ) -> AgentMessage:
        message_id = new_id("agm")
        db.execute(
            "INSERT INTO agent_messages (message_id,project_id,session_id,operation_id,"
            "sender_run,sender_delegation,recipient_delegation,body,created_at,refs) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                message_id,
                project,
                session,
                operation,
                sender,
                sender_delegation,
                recipient,
                body,
                self.clock.now().astimezone(UTC).isoformat(),
                json.dumps(list(references)),
            ),
        )
        row = db.execute(
            f"SELECT {_COLUMNS} FROM agent_messages WHERE message_id=?",  # noqa: S608 - fixed columns
            (message_id,),
        ).fetchone()
        if row is None:
            raise ControlError(INTERNAL, "the saved agent message was not found")
        return _row(row)

    def send_child(
        self,
        project: str,
        session: str,
        sender: str,
        sender_delegation: str | None,
        target: str,
        body: str,
        operation: str,
        references: tuple[dict[str, Any], ...] = (),
    ) -> AgentMessage:
        """A message to the direct child ``target`` (``deliver_child``)."""
        return self.deliver_child(
            project, session, sender, sender_delegation, target, body, operation, references
        ).message

    def deliver_child(
        self,
        project: str,
        session: str,
        sender: str,
        sender_delegation: str | None,
        target: str,
        body: str,
        operation: str,
        references: tuple[dict[str, Any], ...] = (),
        *,
        reopen: ReopenPlan | None = None,
        take_over: bool = False,
    ) -> Sent:
        """A message to the direct child ``target``, with the sender's records it
        references, as ``resolve`` checked them; a check takes none (CM-37a). A running
        child sees it at its next safe point. A returned task that awaits review, or one
        that was accepted, is reopened by it, in the same transaction, which an
        acceptance or another reopening cannot pass at the same time (PD-46): only with
        ``reopen``, the run its parent would start. An accepted task refuses a later main
        run's plain message, of another tree (``task_accepted``), naming both ways to
        continue its work, and a delegated run that is not its parent as any task not its
        child does; one closed otherwise (cancelled, failed or ended otherwise) keeps it for
        the root, as a delivery failure (PD-44). With ``take_over``, a main run of the
        session's current tree takes over a task of an earlier tree that
        ``handover_refusal`` allows, in the same transaction as its reopening and the
        message (``hand_over_in``)."""
        body = _body(body)
        with self.control.write() as tx:
            db = tx.sql
            if found := self._existing(
                db, project, session, operation, sender, target, body, references
            ):
                return Sent(found)
            ended, reviewing, handing = self._admitted(
                db,
                project,
                session,
                sender,
                sender_delegation,
                target,
                references,
                reopen.work if reopen is not None else None,
                take_over=take_over,
            )
            reopened = None
            if ended is not None and reviewing:
                if reopen is None:
                    raise ControlError(
                        CONFLICT, "this run cannot reopen a returned or accepted task"
                    )
                if not reopen.fenced:
                    raise ControlError(
                        CONFLICT,
                        "the task returned or was accepted as the message was sent: send it "
                        "again to reopen it",
                    )
                if reopen.refused is not None:
                    # A reopening starts a run as delegate does: the plan fence decides it,
                    # and an accepted task's environment must be had again.
                    raise ControlError(reopen.refused[0], reopen.refused[1])
                handed = (
                    hand_over_in(
                        db,
                        project,
                        session,
                        target,
                        sender,
                        self.clock.now().astimezone(UTC).isoformat(),
                    )
                    if handing
                    else None
                )
                reopened = reopen_in(
                    db,
                    project,
                    session,
                    target,
                    reopen.run,
                    cap=reopen.cap,
                    environment=reopen.environment,
                    fresh=reopen.fresh,
                )
                if handed is not None:
                    reopened = dataclasses.replace(
                        reopened, handed_over=handed.from_parent, handover=handed.number
                    )
            message = self._insert(
                db,
                project,
                session,
                operation,
                sender,
                sender_delegation,
                target,
                body,
                references,
            )
            return Sent(message, reopened)

    def check_child(
        self,
        project: str,
        session: str,
        sender: str,
        sender_delegation: str | None,
        target: str,
        body: str,
        operation: str,
        references: tuple[dict[str, Any], ...] = (),
        *,
        work: str | None = None,
        take_over: bool = False,
    ) -> None:
        """Refuse, in a read, a message to ``target`` that ``deliver_child`` would refuse
        for itself or its sender, as it would (``_admitted``), before anything is made for
        the reopening it may bring: its text, its sender, its references, a take-over the
        task refuses, and that the sender's tree holds the session. An exact retry of a
        message already kept passes. What passes may still be refused in the message's own
        transaction if the records change meanwhile (PD-46)."""
        body = _body(body)
        with self.control.read() as tx:
            db = tx.sql
            if self._existing(db, project, session, operation, sender, target, body, references):
                return
            self._admitted(
                db,
                project,
                session,
                sender,
                sender_delegation,
                target,
                references,
                work,
                take_over=take_over,
            )

    def _admitted(
        self,
        db: sqlite3.Connection,
        project: str,
        session: str,
        sender: str,
        sender_delegation: str | None,
        target: str,
        references: tuple[dict[str, Any], ...],
        work: str | None,
        *,
        take_over: bool = False,
    ) -> tuple[object, bool, bool]:
        """The checks a message to ``target`` meets before it is kept, the same in the
        message's own transaction and in the read before it (``check_child``): its sender
        is the task's parent, or a later attempt of the parent's durable work for a task
        that awaits review or was accepted, or, with ``take_over``, a main run of the
        session's current tree taking over a task of an earlier tree that
        ``handover_refusal`` allows; a check takes no references; a delegated sender is
        its delegation's live run; the sender's tree holds the session. The task's ending,
        whether it awaits review or was accepted, and whether it is to be handed over."""
        parent, _, ended = self._delegation(db, project, session, target)
        review = _review(db, project, session, target)
        reviewing = review in ("awaiting", "accepted")
        handing = False
        if parent != sender and not (reviewing and _same_work(db, project, session, parent, work)):
            if take_over:
                if sender_delegation is not None:
                    raise ControlError(
                        CONFLICT,
                        f"{HANDOVER}: only a main run of the session takes a task over; "
                        "a delegated run messages its own children alone",
                    )
                if (refused := handover_refusal(db, project, session, target)) is not None:
                    raise ControlError(*refused)
                handing = True
            elif (
                review == "accepted"
                and sender_delegation is None
                and (refusal := _accepted(db, project, session, target))
            ):
                # A later main run: follow-on work by a take-over, or a new delegation.
                raise ControlError(CONFLICT, refusal)
            elif (
                review == "awaiting"
                and sender_delegation is None
                and handover_refusal(db, project, session, target) is None
            ):
                # An earlier tree's returned task this main run could take over.
                raise ControlError(CONFLICT, _awaiting(db, project, session, target))
            else:
                raise ControlError(CONFLICT, "only a direct child may receive a message")
        if references and _kind(db, project, session, target) != "task":
            raise ControlError(
                POLICY_DENIED,
                "reference_refused: a check takes no references: it sees only its brief, "
                "never its parent's records (LG-17, CM-37a)",
            )
        root = sender
        if sender_delegation is not None:
            ancestor, run, sender_ended = self._delegation(db, project, session, sender_delegation)
            if run != sender or sender_ended is not None:
                raise ControlError(CONFLICT, "the sender is not this delegation's live run")
            root, _ = self._ancestor(db, project, session, ancestor)
        self._live(db, project, session, root)
        return ended, reviewing, handing

    def reported(self, project: str, session: str, delegation: str, message_id: str) -> bool:
        """Whether ``message_id`` is a message a run of ``delegation`` sent its parent
        (``message_parent``): what a delegated run that gives work up names for a limit
        the user set, which only its parent can ask the user about (``giving_up``)."""
        with self.control.read() as tx:
            db = tx.sql
            row = db.execute(
                "SELECT parent FROM delegations WHERE project_id=? AND session_id=? "
                "AND delegation_id=?",
                (project, session, delegation),
            ).fetchone()
            if row is None:
                return False
            _, recipient = self._ancestor(db, project, session, str(row[0]))
            return (
                db.execute(
                    "SELECT 1 FROM agent_messages WHERE project_id=? AND session_id=? "
                    "AND message_id=? AND sender_delegation=? AND recipient_delegation IS ?",
                    (project, session, message_id, delegation, recipient),
                ).fetchone()
                is not None
            )

    def send_parent(
        self,
        project: str,
        session: str,
        sender: str,
        sender_delegation: str,
        body: str,
        operation: str,
    ) -> AgentMessage:
        body = _body(body)
        with self.control.write() as tx:
            db = tx.sql
            parent, run, ended = self._delegation(db, project, session, sender_delegation)
            root, recipient = self._ancestor(db, project, session, parent)
            if found := self._existing(db, project, session, operation, sender, recipient, body):
                return found
            if run != sender or ended is not None:
                raise ControlError(CONFLICT, "the sender is not this delegation's live run")
            self._live(db, project, session, root)
            return self._insert(
                db, project, session, operation, sender, sender_delegation, recipient, body
            )

    def pending(
        self,
        project: str,
        session: str,
        recipient: str | None,
        *,
        seen: frozenset[str] = frozenset(),
        limit: int = 2,
    ) -> list[AgentMessage]:
        with self.control.read() as tx:
            target, parameters = recipient_target(tx.sql, project, session, recipient)
            rows = tx.sql.execute(
                f"SELECT {_COLUMNS} FROM agent_messages WHERE project_id=? AND session_id=? "  # noqa: S608 - fixed columns
                f"AND {target} AND delivered_run IS NULL AND failure_run IS NULL "
                "AND message_id NOT IN (SELECT value FROM json_each(?)) "
                "ORDER BY rowid LIMIT ?",
                (project, session, *parameters, json.dumps(sorted(seen)), limit),
            ).fetchall()
        return [_row(row) for row in rows]

    def status(self, project: str, session: str, sender: str, message_id: str) -> AgentMessage:
        with self.control.read() as tx:
            row = tx.sql.execute(
                f"SELECT {_COLUMNS} FROM agent_messages WHERE project_id=? AND "  # noqa: S608 - fixed columns
                "session_id=? AND message_id=?",
                (project, session, message_id),
            ).fetchone()
            if row is not None and str(row[1]) != sender:
                original_work = work_for_run(tx.sql, project, session, str(row[1]))
                if original_work is None or original_work != work_for_run(
                    tx.sql, project, session, sender
                ):
                    row = None
        if row is None:
            raise ControlError(NOT_FOUND, f"no message {message_id!r} sent by this run")
        return _row(row)

    def acknowledge(
        self,
        project: str,
        session: str,
        recipient: str | None,
        run: str,
        message_ids: list[str],
    ) -> None:
        """Record that ``run``, of ``recipient`` (``None`` for the root), saw the messages
        ``message_ids``: as their delivery, or, for a root's of a message to a delegation
        that closed first, as the root's receipt of the failure (``failure_run``)."""
        with self.control.write() as tx:
            if recipient is not None and not received_by(tx.sql, project, session, recipient, run):
                raise ControlError(CONFLICT, "the acknowledgment is not from the recipient's work")
            target, parameters = recipient_target(tx.sql, project, session, recipient)
            # The root's own messages are those addressed to no delegation; any other it
            # receives is a delivery failure.
            failed = "recipient_delegation IS NOT NULL" if recipient is None else "0"
            tx.sql.execute(
                f"UPDATE agent_messages SET delivered_run=CASE WHEN {failed} THEN NULL "  # noqa: S608 - fixed predicates
                f"ELSE ? END, failure_run=CASE WHEN {failed} THEN ? ELSE NULL END "
                f"WHERE project_id=? AND session_id=? AND {target} AND delivered_run IS NULL "
                "AND failure_run IS NULL AND message_id IN (SELECT value FROM json_each(?))",
                (run, run, project, session, *parameters, json.dumps(message_ids)),
            )

    def target_state(
        self, project: str, session: str, delegation: str | None
    ) -> tuple[str, bool] | None:
        if delegation is None:
            return None
        with self.control.read() as tx:
            state = recipient_state(tx.sql, project, session, delegation)
        return None if state is None else (state[0], state[1])

    def delivered_to_recipient(self, project: str, session: str, delegation: str, run: str) -> bool:
        """A resumed recipient is a delivery; a root failure notice is not."""
        with self.control.read() as tx:
            return received_by(tx.sql, project, session, delegation, run)

    def target_ended(self, project: str, session: str, delegation: str | None) -> bool:
        state = self.target_state(project, session, delegation)
        return state is not None and state[1]


def _review(db: sqlite3.Connection, project: str, session: str, delegation: str) -> str | None:
    row = db.execute(
        "SELECT review FROM delegations WHERE project_id=? AND session_id=? AND delegation_id=?",
        (project, session, delegation),
    ).fetchone()
    return None if row is None or row[0] is None else str(row[0])


ACCEPTED: Final = "task_accepted"
"""The reason code of a message refused because its task was accepted (PD-46)."""


def _accepted(db: sqlite3.Connection, project: str, session: str, delegation: str) -> str | None:
    """Why a plain message from a later main run, of another tree, to ``delegation`` is
    refused, when its task was accepted: when and by whom, that a plain message reopens
    only a task of the sender's own tree, and both ways to continue its work from this
    run: take it over (``take_over``, PD-46 as built 2026-11-28), or a new ``delegate``
    whose references name its result files, as the hand-back left them in the session;
    ``None`` for a delegation not accepted."""
    row = db.execute(
        "SELECT review, reviewed_at, review_reason FROM delegations "
        "WHERE project_id=? AND session_id=? AND delegation_id=?",
        (project, session, delegation),
    ).fetchone()
    if row is None or row[0] != "accepted":
        return None
    by = "by its parent" if row[2] == "parent" else f"for its parent ({row[2]})"
    return (
        f"{ACCEPTED}: {delegation} was accepted {by} at {row[1]} in an earlier research tree: "
        "a plain message reopens only a task of this run's own tree, so nothing was sent. "
        "To continue its work from this run, send the message again with take_over: true, "
        "which makes the task this run's own and reopens it with your message, or "
        f"{named_results(db, project, session, delegation)}."
    )


def _awaiting(db: sqlite3.Connection, project: str, session: str, delegation: str) -> str:
    """Why a plain message from a later main run, of another tree, to ``delegation`` is
    refused, when its task returned to an earlier tree and awaits review there, and this
    run could take it over: that only a direct child takes a message, and both ways to
    continue its work from this run, the take-over (``take_over``) or a new ``delegate``
    whose references name its result files."""
    return (
        f"only a direct child may receive a message: {delegation} is a task an earlier run "
        "of this session delegated, which returned and awaits review there, so nothing was "
        "sent. To continue its work from this run, send the message again with take_over: "
        "true, which makes the task this run's own and reopens it with your message, or "
        f"{named_results(db, project, session, delegation)}."
    )


def _same_work(
    db: sqlite3.Connection, project: str, session: str, run: str, work: str | None
) -> bool:
    """Whether ``run`` is an attempt of ``work``, as a Resume's continuation of a parent
    is of its earlier attempt."""
    return work is not None and work_for_run(db, project, session, run) == work


def _kind(db: sqlite3.Connection, project: str, session: str, delegation: str) -> str:
    row = db.execute(
        "SELECT kind FROM delegations WHERE project_id=? AND session_id=? AND delegation_id=?",
        (project, session, delegation),
    ).fetchone()
    return "" if row is None else str(row[0])


def _body(text: str) -> str:
    cleaned = agent_text(text.strip(), "the agent message")
    if not 1 <= len(cleaned.encode()) <= MAX_BODY:
        raise ControlError(INVALID_REQUEST, f"an agent message is 1 to {MAX_BODY} bytes")
    return cleaned


class ChildMessage(Contract):
    delegation_id: str
    text: str = Field(min_length=1)
    references: References = ()
    take_over: bool = False


class ParentMessage(Contract):
    text: str = Field(min_length=1)


class MessageId(Contract):
    message_id: str


class WaitMessage(Contract):
    timeout_seconds: float = Field(default=60.0, gt=0, le=WAIT_MAX)


class Withdrawal(Contract):
    delegation_id: str = Field(min_length=1, max_length=128)
    permission_request: int = Field(ge=0)


CHILD_SPEC: Final = ToolSpec(
    "message_child",
    "Send a correction, instruction or answer to one direct child. It is saved once and "
    "shown at a running child's next model-call safe point. To a returned task that awaits "
    "your review, it is feedback: the task reopens and continues from its own history, "
    "kernels and environment with your message, and returns its next result for your "
    "review. To a task you accepted, it is follow-on work: the task reopens from its own "
    "history and track, with the files acceptance handed back where it left them; its "
    "kernels' state, and in an environment of its own the packages it installed and any "
    "file not handed back, are gone, as its first message says. A task an earlier run of "
    "this session delegated, returned or accepted after that run ended, is not your child: "
    "find it with delegation_status scope session, and take it over with take_over, which "
    "makes it your own, reopens it with your message, and has it report to you. Name the "
    "user message or pinned record behind a changed instruction; the child has not seen "
    "your chat. To give a task context it lacks, reference your records (references) "
    "instead of retelling them. A queued receipt is not proof the child saw it; check "
    "agent_message_status.",
    {
        "type": "object",
        "properties": {
            "delegation_id": {"type": "string"},
            "text": {"type": "string", "maxLength": MAX_BODY},
            "references": {
                "type": "array",
                "maxItems": MAX_REFERENCES,
                "items": {"type": "object"},
                "description": "Optional, for a task: as delegate's references",
            },
            "take_over": {
                "type": "boolean",
                "description": "Optional, for a task of an earlier run of this session that "
                "has ended: take the task over as your own child and reopen it with this "
                "message; refused, saying why and how to go on, for one that cannot be",
            },
        },
        "required": ["delegation_id", "text"],
        "additionalProperties": False,
    },
)
PARENT_SPEC: Final = ToolSpec(
    "message_parent",
    "Send an interim finding, question or blocker to your direct parent while you keep "
    "working. The parent receives it at a safe point; include the evidence or exact "
    "decision you need. This does not ask the user or end your task.",
    {
        "type": "object",
        "properties": {"text": {"type": "string", "maxLength": MAX_BODY}},
        "required": ["text"],
        "additionalProperties": False,
    },
)
STATUS_SPEC: Final = ToolSpec(
    "agent_message_status",
    "Check whether a message this run sent was delivered to a model call.",
    {
        "type": "object",
        "properties": {"message_id": {"type": "string"}},
        "required": ["message_id"],
        "additionalProperties": False,
    },
)
WITHDRAW_SPEC: Final = ToolSpec(
    "withdraw_child_request",
    "Withdraw a direct child's call that waits for the user's answer, of which a platform "
    "notice told you: the call is refused, as a denied one is, and the user is no longer "
    "asked. Withdraw a request the work no longer needs. Nothing approves a request but "
    "the user, in the session's chat; you cannot.",
    {
        "type": "object",
        "properties": {
            "delegation_id": {"type": "string"},
            "permission_request": {"type": "integer", "minimum": 0},
        },
        "required": ["delegation_id", "permission_request"],
        "additionalProperties": False,
    },
)
WAIT_SPEC: Final = ToolSpec(
    "wait_agent_message",
    "Wait up to timeout_seconds for a new message from your direct parent or child. "
    "The root also wakes for a new user message. An agent message is shown before "
    "your next model call; this wait does not consume it.",
    {
        "type": "object",
        "properties": {
            "timeout_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": WAIT_MAX}
        },
        "additionalProperties": False,
    },
)


class AgentMailbox(TurnHook):
    """Tools and safe-point notices for one main or delegated run."""

    name = SOURCE

    def __init__(
        self,
        store: AgentMessageStore,
        context: ExecutionContext,
        *,
        run: str,
        delegation: str | None,
        may_message_child: bool,
        user_arrived: Callable[[], Awaitable[None]] | None = None,
        requests: ChildRequests | None = None,
        refuse: Callable[[int], Awaitable[None]] | None = None,
        clock: Clock = SYSTEM_CLOCK,
    ) -> None:
        """``requests`` are the children's requests that wait for the user: with them, a
        run that may message its children may also withdraw theirs (D99). ``refuse`` has
        the worker deny a request for this run while nobody answered it, ``ControlError``
        (conflict) when the user did first: with it, the user's answer and a withdrawal
        never both land."""
        self.refuse = refuse
        self.store, self.context, self.run = store, context, run
        self.delegation, self.clock = delegation, clock
        self.user_arrived = user_arrived
        self.reopener: Reopener | None = None
        """The run's delegations, which run a returned task its message reopens (PD-46);
        without them, a message to a returned task is refused."""
        self.requests = requests if may_message_child else None
        self.seen: frozenset[str] = frozenset()
        self.acknowledged: frozenset[str] = frozenset()
        """The messages this run acknowledged at the model call that saw them."""
        self.specs = (
            ((CHILD_SPEC,) if may_message_child else ())
            + ((PARENT_SPEC,) if delegation is not None else ())
            + ((STATUS_SPEC, WAIT_SPEC) if may_message_child or delegation is not None else ())
            + ((WITHDRAW_SPEC,) if self.requests is not None else ())
        )

    async def call(
        self, name: str, args: dict[str, Any], operation: str
    ) -> tuple[str, dict[str, Any]]:
        project, session = self.context.project_id, self.context.session_id
        reopened: dict[str, Any] | None = None
        if name == WITHDRAW_SPEC.name:
            return await self._withdraw(args)
        if name == "message_child":
            if CHILD_SPEC not in self.specs:
                raise ControlError(CONFLICT, "this run cannot message a child")
            request = ChildMessage.model_validate(args)
            references = (
                await threaded(self._references, request.references) if request.references else ()
            )
            reopener = self.reopener
            # What the message's own checks would refuse is refused before an environment
            # is made for the reopening it may bring.
            await threaded(
                self.store.check_child,
                project,
                session,
                self.run,
                self.delegation,
                request.delegation_id,
                request.text,
                operation,
                references,
                work=reopener.work if reopener is not None else None,
                take_over=request.take_over,
            )
            plan = (
                await reopener.plan_reopen(request.delegation_id, take_over=request.take_over)
                if reopener is not None
                else None
            )
            try:
                sent = await threaded(
                    self.store.deliver_child,
                    project,
                    session,
                    self.run,
                    self.delegation,
                    request.delegation_id,
                    request.text,
                    operation,
                    references,
                    reopen=plan,
                    take_over=request.take_over,
                )
            except Exception:
                if reopener is not None and plan is not None:
                    # Refused in the message's own transaction: what was made for the
                    # reopening is ended, none left behind.
                    await reopener.unused(plan)
                raise
            if (
                reopener is not None
                and plan is not None
                and (sent.reopened is None or sent.reopened.environment_id != plan.environment)
            ):
                await reopener.unused(plan)  # the message was an earlier one's retry
            message = sent.message
            if sent.reopened is not None and reopener is not None:
                # Committed with the message: the task runs again, as this run's child.
                await reopener.reopened(sent.reopened)
                reopened = {
                    "delegation_id": sent.reopened.delegation_id,
                    "run": sent.reopened.run,
                    "result": sent.reopened.number,
                }
                if sent.reopened.handed_over is not None:
                    # Taken over from an earlier tree's run: it is this run's own now.
                    reopened["taken_over_from"] = run_id_of(sent.reopened.handed_over)
        elif name == "message_parent":
            if self.delegation is None:
                raise ControlError(CONFLICT, "the root has no parent agent")
            request = ParentMessage.model_validate(args)
            message = await threaded(
                self.store.send_parent,
                project,
                session,
                self.run,
                self.delegation,
                request.text,
                operation,
            )
        elif name == "wait_agent_message":
            request = WaitMessage.model_validate(args)
            try:
                async with asyncio.timeout(request.timeout_seconds):
                    reason = await self.wake()
            except TimeoutError:
                return dump({"state": "timeout"}), {"agent_message_wait": "timeout"}
            if reason == "user_message":
                return dump({"state": "user_message"}), {"agent_message_wait": "user_message"}
            found = await threaded(
                self.store.pending,
                project,
                session,
                self.delegation,
                seen=self.seen,
                limit=2,
            )
            ids = [item.message_id for item in found]
            return dump({"state": "available", "message_ids": ids}), {"agent_message_wait": ids}
        else:
            request = MessageId.model_validate(args)
            message = await threaded(
                self.store.status, project, session, self.run, request.message_id
            )
        target = await threaded(
            self.store.target_state, project, session, message.recipient_delegation
        )
        ended = target is not None and target[1]
        # A root's receipt of a failure acknowledged before version 90 is its delivered_run.
        failed_delivery = message.failure_run is not None or (
            target is not None
            and message.recipient_delegation is not None
            and message.delivered_run is not None
            and not await threaded(
                self.store.delivered_to_recipient,
                project,
                session,
                message.recipient_delegation,
                message.delivered_run,
            )
        )
        delivered = None if failed_delivery else message.delivered_run
        result: dict[str, Any] = {
            "message_id": message.message_id,
            "state": (
                "delivery_failed"
                if failed_delivery
                else "delivered"
                if delivered is not None
                else "recipient_ended"
                if ended
                else "queued"
            ),
            "recipient": message.recipient_delegation or "root",
            "delivered_run": delivered,
        }
        if reopened is not None:
            # The returned task continues from its own history with this message (PD-46).
            result["reopened"] = reopened
        return dump(result), {"agent_message": result}

    def _references(self, items: tuple[ReferenceInput, ...]) -> tuple[dict[str, Any], ...]:
        """The message's references, checked where this run may read (PD-44, PD-11)."""
        with self.store.control.read() as tx:
            return resolve(
                tx.sql,
                self.context.project_id,
                self.context.session_id,
                self.run,
                delegated=self.delegation is not None,
                items=items,
            )

    async def _withdraw(self, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """A child's waiting request, withdrawn by its parent: refused, never approved."""
        if self.requests is None:
            raise ControlError(CONFLICT, "this run has no child requests to withdraw")
        request = Withdrawal.model_validate(args)
        project, session = self.context.project_id, self.context.session_id
        if self.refuse is not None:
            found = await threaded(
                self.requests.waiting,
                project,
                session,
                parent=self.run,
                delegation=request.delegation_id,
                request=request.permission_request,
            )
            if found.withdrawn_by is None:
                # The worker decides how the request ends: this refusal, or the user's
                # answer should it have come first, when the withdrawal is refused (D99).
                await self.refuse(request.permission_request)
        withdrawn = await threaded(
            self.requests.withdraw,
            project,
            session,
            parent=self.run,
            delegation=request.delegation_id,
            request=request.permission_request,
            refused=self.refuse is not None,
        )
        result = {
            "permission_request": withdrawn.request,
            "delegation_id": withdrawn.delegation_id,
            "state": "withdrawn",
            "withdrawn_at": withdrawn.withdrawn_at,
        }
        return dump(result), {"child_request": result}

    async def fresh(self, run: RunView) -> list[AgentMessage]:
        return await threaded(
            self.store.pending,
            self.context.project_id,
            self.context.session_id,
            self.delegation,
            seen=frozenset(run.offered.get(self.name, ())),
        )

    def _framing(self, db: sqlite3.Connection, message: AgentMessage) -> str:
        """A message's framing, by its direction: a child's report (``AGENT_REPORT``),
        untrusted data, or the parent's instruction (``AGENT_INSTRUCTION``), within the
        brief; a root's delivery failure (``UNDELIVERED``). A root has no parent, so
        what it receives is its children's; a delegated run's message is its child's
        when the sender's delegation was made by this run or an earlier attempt of its
        work, and otherwise its parent's, which a root sends with no delegation."""
        if self.delegation is None:
            return UNDELIVERED if message.recipient_delegation is not None else AGENT_REPORT.text
        if message.sender_delegation is None:
            return AGENT_INSTRUCTION.text
        project, session = self.context.project_id, self.context.session_id
        row = db.execute(
            "SELECT parent FROM delegations WHERE project_id=? AND session_id=? "
            "AND delegation_id=?",
            (project, session, message.sender_delegation),
        ).fetchone()
        if row is None:
            return AGENT_REPORT.text  # the framing that grants nothing
        made_by = str(row[0])
        work = work_for_run(db, project, session, self.run)
        mine = made_by == self.run or (
            work is not None and work == work_for_run(db, project, session, made_by)
        )
        return AGENT_REPORT.text if mine else AGENT_INSTRUCTION.text

    def _notices(self, messages: list[AgentMessage]) -> tuple[Notice, ...]:
        """Each message as its notice, framed by its direction (``_framing``); a task's
        shows the records it references, which its archived notice then makes readable
        (CM-37b), and a root's delivery failure names them as resolved."""
        if not messages:
            return ()
        with self.store.control.read() as tx:
            framings = [self._framing(tx.sql, message) for message in messages]
        found: list[Notice] = []
        for message, framing in zip(messages, framings, strict=True):
            payload: dict[str, Any] = {
                "message_id": message.message_id,
                "sender_run": message.sender_run,
                "sender_delegation": message.sender_delegation,
                "recipient_delegation": message.recipient_delegation,
                "text": message.body,
                "sent_at": message.created_at,
            }
            if message.references:
                payload["references"] = (
                    list(message.references)
                    if self.delegation is None
                    else self._referenced(message.message_id)
                )
            found.append(Notice(self.name, (message.message_id,), framing, payload))
        return tuple(found)

    def _referenced(self, message: str) -> str | None:
        assert self.delegation is not None  # noqa: S101 - a delegated recipient's
        with self.store.control.read() as tx:
            return message_part(
                tx.sql, self.context.project_id, self.context.session_id, self.delegation, message
            )

    async def notices(self, point: Point, run: RunView) -> tuple[Notice, ...]:
        if point != "turn":
            return ()
        return await threaded(self._notices, await self.fresh(run))

    async def closing(self, run: RunView, answer: str | None) -> Closing:
        if run.turns_left <= 0:
            return Closing()
        found = await self.fresh(run)
        return Closing("continue", await threaded(self._notices, found)) if found else Closing()

    async def acknowledge(self, record: RunRecord) -> None:
        ids = list(record.delivered.get(self.name, ()))
        if ids:
            await threaded(
                self.store.acknowledge,
                self.context.project_id,
                self.context.session_id,
                self.delegation,
                self.run,
                ids,
            )

    async def model_returned(self, run: RunView) -> None:
        """Acknowledge what the model call saw, once its reply is saved with the call's
        receipts, so a message's status says ``delivered`` while the recipient's run
        goes on; the saved run record acknowledges the rest, as before (PD-44)."""
        self.seen = frozenset(run.offered.get(self.name, ()))
        # The run's few agent messages: its delivered IDs may be a store's view of them.
        delivered = [i for i in run.delivered_ids(self.name) if i not in self.acknowledged]
        if not delivered:
            return
        project, session = self.context.project_id, self.context.session_id
        try:
            saved = await threaded(self._receipted, delivered)
            if saved:
                await threaded(
                    self.store.acknowledge, project, session, self.delegation, self.run, saved
                )
        except (ControlError, sqlite3.Error) as error:
            # The run's saved record acknowledges them at its end.
            _log.warning("agent messages not acknowledged at their model call: %s", error)
            return
        self.acknowledged |= frozenset(saved)

    def _receipted(self, ids: list[str]) -> list[str]:
        """Those of ``ids`` a saved reply of this run's records as seen."""
        receipts = Receipts(
            self.store.control, self.context.project_id, self.context.session_id, self.run
        )
        return [i for i in ids if receipts.contains(self.name, i)]

    async def arrived(self) -> None:
        """Wake a parent's delegation wait when a child has sent something new."""
        while not await threaded(
            self.store.pending,
            self.context.project_id,
            self.context.session_id,
            self.delegation,
            seen=self.seen,
            limit=1,
        ):
            await self.clock.sleep(1.0)

    async def wake(self) -> str:
        """Wake for an agent message, or for the root's new user message."""
        waits: dict[asyncio.Future[None], str] = {
            asyncio.ensure_future(self.arrived()): "agent_message"
        }
        if self.user_arrived is not None:
            waits[asyncio.ensure_future(self.user_arrived())] = "user_message"
        try:
            done, _ = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            return waits[next(iter(done))]
        finally:
            for wait in waits:
                wait.cancel()
            await asyncio.gather(*waits, return_exceptions=True)
