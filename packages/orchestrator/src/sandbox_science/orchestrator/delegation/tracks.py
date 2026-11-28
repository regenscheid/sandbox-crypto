# SPDX-License-Identifier: MIT
"""A task's own track of the session plan (plans-and-delegation spec, PD-9, PD-12).

A task that names a track of the session's active plan works under a grant: that plan
version and that track. Its run reads the track's steps with ``track_read`` and records
progress on them with ``track_progress``, and on no other step; the plan store holds the
grant (``PlanAuthority``). A plan revised while the run works, or before its parent
reopens it, grants the track again at the plan's current version (``TrackGrant``) when
the plan is active and still holds a step the track had, by step ID, and the grant is
written back (``delegation_track_grants``) so that the task's later runs keep it; a
running task is told so in a notice, with its track's steps as they now are
(``ChildFence``), a reopened one in its first message (``regrant``). When the plan is
finished, replaced or no longer holds any of the track's steps, the track takes no
progress, and the run is told why. The tool reads each step's cursor and the plan's
status revision as it records: only this delegation records on its track while it runs.
A step recorded blocked or skipped is work given up, which the record accounts for as a
plan's finish does (``giving_up``), the run telling its parent of a limit the user set.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from typing import Any, Final, Literal

from pydantic import Field, ValidationError

from sandbox_science.contracts import ErrorKind, ExecutionContext, Identifier
from sandbox_science.contracts.model import Contract
from sandbox_science.orchestrator.agent_messages import AgentMessageStore
from sandbox_science.orchestrator.delegation.records import DelegationRecords
from sandbox_science.orchestrator.documents.errors import (
    CONFLICT,
    INVALID_REQUEST,
    NOT_FOUND,
    DocumentError,
)
from sandbox_science.orchestrator.giving_up import (
    MAX_GAPS,
    MAX_PARTS,
    OtherMethod,
    ReportedAttempt,
    gaps,
    kept,
    named,
    step_key,
)
from sandbox_science.orchestrator.hooks import Effect
from sandbox_science.orchestrator.model import ToolSpec
from sandbox_science.orchestrator.projects import ProjectStore
from sandbox_science.orchestrator.session_plans import (
    PlanAuthority,
    PlanBody,
    PlanRef,
    PlanScope,
    SessionPlans,
    step_changes,
)
from sandbox_science.orchestrator.worker_client import WorkerAPIError

Json = dict[str, Any]

NOTE_CHARS: Final = 4000
"""The characters of a track progress note as the run gives it."""
KEPT_NOTE: Final = 4096
"""The characters of a progress note as the plan keeps it, the account of what was given
up among them (``session_plans.Text``)."""
GIVEN_UP: Final = (
    "left_undone: a step recorded blocked or skipped gives up work on your track, so the "
    "record gives tried (each method tried, the limit that stopped it and who set it: user, "
    "platform, or agent for a limit you set yourself) and other_methods (at least one, with "
    "why it does not fit or that it was not attempted). Missing: "
)
"""Why a blocked or skipped track step is refused, once for the plan and the run's
research work, before the gaps it names."""
TAKEN_WITHOUT: Final = "Taken as given without: "
"""What a track step's note keeps of the gaps it was taken without, after one refusal."""


def _account_schema() -> dict[str, Any]:
    """The JSON schemas of ``track_progress``'s ``tried`` and ``other_methods``, as the
    account's models give them, each inlined."""
    found: dict[str, Any] = {}
    for name, model in (("tried", ReportedAttempt), ("other_methods", OtherMethod)):
        # A delegated run cannot ask the user: it names the message to its parent instead.
        schema = {k: v for k, v in model.model_json_schema().items() if k != "title"}
        found[name] = {
            "type": "array",
            "maxItems": MAX_PARTS,
            "items": schema,
            "description": "For a step recorded blocked or skipped: "
            + (
                "each method tried, with the limit that stopped it and who set it"
                if name == "tried"
                else "at least one other method, with why it does not fit or that it was "
                "not attempted"
            ),
        }
    return found


SPECS: Final = (
    ToolSpec(
        "track_read",
        "Read your track of the session's plan: its steps, each with its title, what it "
        "asks for, the evidence it needs, and its status.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    ),
    ToolSpec(
        "track_progress",
        "Record your progress on one step of your track: its status and a note of what "
        "you did and found. Only your track's steps; a revision of the plan that keeps "
        "a step of your track grants it again at the new version, and a notice says so. "
        "A step recorded blocked or skipped gives work up: give tried, each method with "
        "the limit that stopped it and who set it, and other_methods, at least one with "
        "why it does not fit or that it was not attempted; where a limit the user set "
        "stops it, report it to your parent with message_parent first, since only your "
        "parent can ask the user, and give that message's message_id as the attempt's "
        "reported, or settled_by: brief where your brief already settles it. A record that "
        "lacks these is refused once, naming what is missing.",
        {
            "type": "object",
            "properties": {
                "step_id": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["in_progress", "completed", "blocked", "skipped"],
                },
                "note": {"type": "string", "maxLength": NOTE_CHARS},
                **_account_schema(),
            },
            "required": ["step_id", "status", "note"],
            "additionalProperties": False,
        },
    ),
)
EFFECTS: Final[dict[str, Effect]] = {"track_read": "read", "track_progress": "plan"}


class Progress(Contract):
    step_id: Identifier
    status: Literal["in_progress", "completed", "blocked", "skipped"]
    note: str = Field(min_length=1, max_length=NOTE_CHARS)
    tried: tuple[ReportedAttempt, ...] = Field(default=(), max_length=MAX_PARTS)
    other_methods: tuple[OtherMethod, ...] = Field(default=(), max_length=MAX_PARTS)


def steps_of(body: PlanBody, track: str) -> list[Json]:
    """The steps of ``track`` in ``body``, in order, as ``track_read`` shows them."""
    return [
        {
            "step_id": step.step_id,
            "title": step.title,
            "description": step.description,
            "evidence_standard": step.evidence_standard,
        }
        for phase in body.phases
        for step in phase.steps
        if step.track_id == track
    ]


def grant(plans: SessionPlans, context: ExecutionContext, track: str) -> PlanRef:
    """The plan version a task on ``track`` works under: the session's active plan,
    which must hold the track. Call it in a thread."""
    authority = PlanAuthority(
        scope=PlanScope(project_id=context.project_id, session_id=context.session_id),
        role="main",
        run_id="track-grant",
    )
    current = plans.current(authority)
    if current is None or current.head.status != "active":
        raise WorkerAPIError(
            ErrorKind.INVALID_REQUEST, "a track is of the session's active plan: there is none"
        )
    body = current.version.body
    if track not in {t.track_id for t in body.tracks}:
        raise WorkerAPIError(ErrorKind.NOT_FOUND, f"the session's plan has no track {track!r}")
    return current.head.ref


def _reader(context: ExecutionContext, run: str) -> PlanAuthority:
    return PlanAuthority(
        scope=PlanScope(project_id=context.project_id, session_id=context.session_id),
        role="main",
        run_id=run,
    )


def track_standing(
    plans: SessionPlans, authority: PlanAuthority, granted: PlanRef, track: str
) -> PlanRef | str:
    """The plan version ``track``'s progress can be recorded against now: the session's
    current version, when its plan is the granted one, active, and still holds a step
    the track had in ``granted`` on that track, by step ID; otherwise why not, in words
    a delegated run reads. Call it in a thread."""
    current = plans.compact_current(authority)
    if current is None:
        return "the session has no plan any more"
    head = current.head
    if head.ref.plan_id != granted.plan_id:
        return f"the session's plan was replaced by plan {head.ref.plan_id}"
    if head.status != "active":
        return f"the session's plan is {head.status}"
    before = {s["step_id"] for s in steps_of(plans.version(authority, granted).body, track)}
    now = {s["step_id"] for s in steps_of(current.version.body, track)}
    if not before & now:
        return (
            f"version {head.ref.version} of the session's plan has none of your track's "
            "steps any more"
        )
    return head.ref


@dataclass(frozen=True)
class Regranted:
    """A reopened task's track at the plan's current version: the version, and the
    track's steps as they now are, each marked when it changed since ``granted`` or is
    new to the track."""

    ref: PlanRef
    steps: tuple[str, ...]


def track_lines(
    plans: SessionPlans,
    reader: PlanAuthority,
    before: PlanRef,
    after: PlanRef,
    track: str,
    *,
    since: str = "your last run",
) -> tuple[str, ...]:
    """``track``'s steps at ``after``, each marked when it changed since ``before`` or is
    new to the track. Call it in a thread."""
    old = plans.version(reader, before).body
    new = plans.version(reader, after).body
    earlier = {s["step_id"] for s in steps_of(old, track)}
    changed = set(step_changes(old, new).changed)
    lines: list[str] = []
    for step in steps_of(new, track):
        mark = (
            " (new to your track)"
            if step["step_id"] not in earlier
            else f" (changed since {since})"
            if step["step_id"] in changed
            else ""
        )
        lines.append(f"{step['step_id']}: {step['title']}{mark}")
    return tuple(lines)


def regrant(
    plans: SessionPlans, context: ExecutionContext, granted: PlanRef, track: str
) -> Regranted | str:
    """The plan version a reopened task on ``track`` works under, with its steps as they
    now are, or why its track takes no progress any more (``track_standing``). Call it in
    a thread."""
    reader = _reader(context, "track-grant")
    found = track_standing(plans, reader, granted, track)
    if isinstance(found, str):
        return found
    return Regranted(found, track_lines(plans, reader, granted, found, track))


class TrackGrant:
    """A running task's grant on its track as the session's plan now stands (PD-9): the
    latest written back (``delegation_track_grants``), or else the one it started with;
    granted again at the plan's current version, and written back, when a revision since
    leaves the track a step it had, by step ID, as a reopened task's is (``regrant``);
    otherwise why the track takes no progress any more. The run's track tools and its
    fence share one grant, which keeps what the run was shown of its track: progress on a
    step that changed since, or is new to the track, waits until the run is shown it, by
    the fence's notice or its own ``track_read`` (``unseen``). Call it in a thread."""

    def __init__(
        self,
        plans: SessionPlans,
        records: DelegationRecords,
        context: ExecutionContext,
        *,
        delegation_id: str | None,
        granted: PlanRef,
        track: str,
        shown: PlanRef | None = None,
    ) -> None:
        """``granted`` is the grant the run started under; ``delegation_id`` names the
        delegation whose grants are written back, ``None`` for a run that keeps none;
        ``shown`` is the grant whose track the run was shown as it started, its brief's or
        its reopening's first message's, ``granted`` itself without it: a Resume's
        continuation of a run that was granted its track again and lost before its notice
        is told of the newer grant (the re-check of K4)."""
        self.plans, self.records, self.context = plans, records, context
        self.delegation_id, self.granted, self.track = delegation_id, granted, track
        self.reader = _reader(context, "track-grant")
        self._lock = threading.Lock()
        self.told: PlanRef | str = shown or granted
        """The grant the run was last told of by a notice, the one it was shown as it
        started at first, or why its track takes no progress."""
        self.shown: PlanRef = shown or granted
        """The last grant whose track the run was shown, by a notice or its
        ``track_read``: its steps as they stand at it."""

    def latest(self) -> PlanRef:
        """The latest grant written back of the delegation's track, or the one the run
        started with."""
        if self.delegation_id is None:
            return self.granted
        context = self.context
        stored = self.records.track_grant(
            context.project_id, context.session_id, self.delegation_id
        )
        if stored is None or stored[2] != self.track:
            return self.granted
        return PlanRef(plan_id=stored[0], version=stored[1])

    def standing(self) -> PlanRef | str:
        """The grant progress on the track is recorded under now, granted again at the
        plan's current version and written back when the track still stands; or why the
        track takes no progress any more (``track_standing``)."""
        latest = self.latest()
        found = track_standing(self.plans, self.reader, latest, self.track)
        if isinstance(found, PlanRef) and found != latest and self.delegation_id is not None:
            context = self.context
            self.records.grant_track(
                context.project_id,
                context.session_id,
                self.delegation_id,
                (found.plan_id, found.version),
                self.track,
            )
        return found

    def tell(self) -> tuple[PlanRef | str, PlanRef] | None:
        """The grant, or why there is none, the run is to be told of now, with the grant
        it was last shown, which the notice's changes are since; None when it was told of
        it already. Telling it a grant shows it the track there."""
        found = self.standing()
        with self._lock:
            if found == self.told:
                return None
            self.told, since = found, self.shown
            if isinstance(found, PlanRef):
                self.shown = found
        return found, since

    def saw(self, found: PlanRef) -> None:
        """The run read its track at ``found`` (``track_read``)."""
        with self._lock:
            self.shown = found

    def unseen(self, found: PlanRef, step_id: str) -> bool:
        """Whether step ``step_id`` of the track at ``found`` changed since the grant the
        run was last shown, or is new to its track there: a call made before the run was
        shown it rests on what the step was."""
        with self._lock:
            shown = self.shown
        if found == shown:
            return False
        old = self.plans.version(self.reader, shown).body
        new = self.plans.version(self.reader, found).body
        if step_id not in {s["step_id"] for s in steps_of(old, self.track)}:
            return True
        return step_id in step_changes(old, new).changed


def regrant_running(
    plans: SessionPlans, records: DelegationRecords, context: ExecutionContext
) -> list[Json]:
    """Grant the track of each of the session's running tasks again at the plan's current
    version where a revision left it a step it had (``TrackGrant``), as the revision is
    made; for each, its delegation, track, and the version it is granted at or why its
    track takes no progress. Call it in a thread."""
    found: list[Json] = []
    for delegation_id, plan_id, version, track in records.running_tracks(
        context.project_id, context.session_id
    ):
        grant = TrackGrant(
            plans,
            records,
            context,
            delegation_id=delegation_id,
            granted=PlanRef(plan_id=plan_id, version=version),
            track=track,
        )
        standing = grant.standing()
        shown: Json = {"delegation_id": delegation_id, "track": track}
        if isinstance(standing, str):
            shown["no_progress"] = standing.replace("your track's", "the track's")
        else:
            shown["granted_at_version"] = standing.version
        found.append(shown)
    return found


def stated_outputs(plans: SessionPlans, context: ExecutionContext) -> tuple[str, ...]:
    """The titles of the desired outputs the user stated in the session's current plan,
    which a task brief listing no deliverables is told of (PD-45). Call it in a thread."""
    authority = PlanAuthority(
        scope=PlanScope(project_id=context.project_id, session_id=context.session_id),
        role="main",
        run_id="stated-outputs",
    )
    return tuple(output.title for output in plans.stated_outputs(authority))


class TrackTools:
    """``track_read`` and ``track_progress`` for a task's run, under its grant as the plan
    now stands (``TrackGrant``)."""

    specs = SPECS

    def __init__(
        self,
        plans: SessionPlans,
        projects: ProjectStore,
        context: ExecutionContext,
        *,
        run_id: str,
        alias: str,
        grant: TrackGrant,
    ) -> None:
        """Pins the session's opening, as the main run's plan tools do; call it in a
        thread."""
        snapshot = projects.session_snapshot(context.project_id, context.session_id)
        opening = snapshot.session.kernel_notice_lifetime
        if opening is None:
            raise DocumentError(CONFLICT, "a track needs an open recorded session")
        self.plans = plans.pinned(opening)
        self.grant, self.track = grant, grant.track
        self.authority = PlanAuthority(
            scope=PlanScope(project_id=context.project_id, session_id=context.session_id),
            role="delegated",
            run_id=run_id,
            alias=alias,
            grant=grant.granted,
            track_id=grant.track,
        )
        authority = context.authority
        self.work = authority.work if authority is not None else f"run {run_id}"
        """The run's durable research work, which a Resume or the task's reopened run
        continues: a record of a blocked or skipped step refused once for what it gave up
        is refused once for the plan and this work (``giving_up``)."""
        self.messages = AgentMessageStore(projects.control)
        self.context = context

    def call(
        self, name: str, args: dict[str, Any], *, operation: str, model: str | None
    ) -> tuple[str, Json]:
        """One call, in a thread."""
        if name == "track_read":
            if args:
                raise DocumentError(INVALID_REQUEST, "track_read takes no arguments")
            shown = self._read()
            return json.dumps(shown, ensure_ascii=False), {"track_read": shown["track"]}
        try:
            request = Progress.model_validate(args)
        except ValidationError as error:
            first = error.errors()[0]
            where = ".".join(str(part) for part in first["loc"])
            raise DocumentError(INVALID_REQUEST, f"{where}: {first['msg']}") from None
        granted = self._granted()
        current = self.plans.compact_current(self.authority)
        summary = self.plans.summary(self.authority)
        if current is None or summary is None or current.head.ref != granted:
            raise DocumentError(
                CONFLICT, "plan_changed: the session's plan changed as you recorded; record again"
            )
        listed = steps_of(current.version.body, self.track)
        titles = {s["step_id"]: s["title"] for s in listed}
        if request.step_id not in titles:
            raise DocumentError(NOT_FOUND, f"your track has no step {request.step_id!r}")
        if self.grant.unseen(granted, request.step_id):
            raise DocumentError(
                CONFLICT,
                f"plan_changed: step {request.step_id!r} of your track changed in version "
                f"{granted.version} of the plan, or is new to your track, since you were "
                "shown it; read it with track_read, or in the notice that shows it, then "
                "record again",
            )
        note = request.note
        if request.status in ("blocked", "skipped"):
            missing = gaps(
                request.tried, request.other_methods, asked=None, reported=self._reported
            )
            step = next(s for s in listed if s["step_id"] == request.step_id)
            key = step_key(
                request.step_id,
                str(step["title"]),
                str(step["description"]),
                str(step["evidence_standard"]),
            )
            if missing and self.plans.refused_for(
                self.authority.scope, granted.plan_id, self.work, {key}
            ):
                # Refused once for each step a plan and work, as its text stands: never
                # held for good, and asked again of a step a revision changed.
                raise DocumentError(
                    INVALID_REQUEST,
                    f"{GIVEN_UP}{named(missing)}. Give them, then record the step again.",
                )
            if request.tried or request.other_methods:
                note = f"{note}\n\n" + kept(
                    titles[request.step_id], request.tried, request.other_methods
                )
                if len(note) > KEPT_NOTE:
                    raise DocumentError(
                        INVALID_REQUEST,
                        f"the note with tried and other_methods is {len(note):,} characters "
                        f"as the plan keeps it, over {KEPT_NOTE:,}: shorten them",
                    )
            if missing:
                # Taken as given after one refusal: the note keeps what it lacked, in the
                # room the agent's own words leave.
                said = f"\n\n{TAKEN_WITHOUT}{'; '.join(missing[:MAX_GAPS])}."
                room = KEPT_NOTE - len(note)
                if room > len(TAKEN_WITHOUT) + 8:
                    note += said if len(said) <= room else said[: room - 1] + "…"
        latest = next(s.latest for s in current.steps if s.step_id == request.step_id)
        authority = self.authority.model_copy(update={"grant": granted, "resolved_model": model})
        receipt = self.plans.progress(
            authority,
            operation,
            granted,
            request.step_id,
            latest.sequence if latest is not None else 0,
            request.status,
            note,
            expected_status_revision=summary.status_revision,
        )
        value = receipt.model_dump(mode="json")
        return json.dumps({"receipt": value}, ensure_ascii=False), {"track_progress": value}

    def _reported(self, message: str) -> bool:
        """Whether ``message`` is one this task's runs sent its parent (``message_parent``):
        what a record of a step a limit of the user's stopped names, as the parent alone
        can ask the user."""
        delegation = self.grant.delegation_id
        if delegation is None:
            return False
        context = self.context
        return self.messages.reported(context.project_id, context.session_id, delegation, message)

    def _granted(self) -> PlanRef:
        """The grant the track's progress is recorded under now; refused, with why, when
        the track takes no progress any more."""
        found = self.grant.standing()
        if isinstance(found, str):
            raise DocumentError(
                CONFLICT,
                f"plan_changed: {found}, so your track takes no progress any more; say so in "
                "your result",
            )
        return found

    def _read(self) -> Json:
        granted = self._granted()
        current = self.plans.compact_current(self.authority)
        if current is None or current.head.ref != granted:
            raise DocumentError(
                CONFLICT, "plan_changed: the session's plan changed as you read it; read again"
            )
        status = {
            s.step_id: (s.latest.status if s.latest is not None else "pending")
            for s in current.steps
        }
        steps = [
            {**step, "status": status.get(step["step_id"], "pending")}
            for step in steps_of(current.version.body, self.track)
        ]
        self.grant.saw(granted)
        return {
            "plan": granted.model_dump(mode="json"),
            "track": self.track,
            "steps": steps,
        }
