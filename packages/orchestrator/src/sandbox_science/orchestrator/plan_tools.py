# SPDX-License-Identifier: MIT
"""Ordinary stateful MAIN planning, with current-read and local dispatch fences.

The adapter owns no scheduler or approval authority. Short project-lock -> control
SQL calls are cancellation-owned; a worker await never holds either lock.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Final, Literal, Self, TypeVar, cast

from pydantic import Field, ValidationError, model_validator

from sandbox_science.contracts import (
    SYSTEM_CLOCK,
    Clock,
    ExecutionContext,
    Identifier,
    PublishRequest,
    ReadFileRequest,
)

from .aio import threaded
from .artifact_publisher import ArtifactPublisher
from .artifacts import ArtifactInventory, scoped_path
from .continuity.auto_continuation import claim_in_run, continued
from .control import ControlError
from .control.errors import UNAVAILABLE as UNREACHABLE
from .documents.errors import (
    CONFLICT,
    INVALID_REQUEST,
    NOT_FOUND,
    POLICY_DENIED,
    DocumentError,
)
from .giving_up import MAX_GAPS, GivenUp, gap_key, gaps, kept, named, step_key
from .hooks import Closing, Effect, Notice, Point, Refusal, RunView, TurnHook
from .model import ToolSpec
from .notices import PLANS, PLANS_HELD, PLANS_WENT_ON
from .projects import ProjectError, ProjectStore, SessionSnapshot
from .questions import Questions
from .session_plans import (
    FINISHED,
    MAX_PROGRESS_STEPS,
    CarriedStep,
    CompactPlan,
    CompactStep,
    Counter,
    GoalOutcome,
    PlanAuthority,
    PlanBody,
    PlanEvent,
    PlanEvidence,
    PlanModel,
    PlanProgress,
    PlanReceipt,
    PlanRef,
    PlanScope,
    PlanStatusChange,
    PlanSummary,
    PlanWriter,
    SessionPlans,
    StepAssertion,
    StepStatus,
    Text,
    carried_steps,
    step_changes,
)
from .worker_client import WorkerAPIError

_log = logging.getLogger(__name__)

PLAN_CARRIED = "plan_carried"
"""How a run stops whose answer was held, for steps its abandoned plan carried into a plan
it never made, in a turn the conversation had no room for (as ``PLAN_UNREAD``)."""
CARRIED_HELD = (
    "Your answer was held once: the session plan was abandoned carrying these steps into the "
    "plan that replaces it (carried_steps), and no plan replaced it. Create that plan "
    "(plan_create with expected_current) holding them, by their IDs or their text, then "
    "answer; or answer again, which gives them up: the abandoned plan's record then keeps "
    "them as given up without an account."
)
"""Why the plans hook held a closing answer whose abandoned plan carried steps that no plan
took on (``Plans.closing``, PD-10)."""
CARRIED_NOT_TAKEN = (
    "carried_not_taken_on: the abandon of the plan this one replaces carried {steps} into "
    "it, which this plan does not hold: add each, by its ID or its text as it was, or "
    "create the plan again as it is to give them up, which the abandoned plan's record "
    "keeps as given up without an account."
)
"""Why ``plan_create`` is refused, once, a plan that does not take on the steps the plan
it replaces carried into it (PD-10)."""
PLAN_UNREAD = "plan_unread"
"""How a run stops whose answer the plan held for a turn the conversation had no room
for: the loop stops a retry it cannot fit (``loop._ask``), and a hook cannot see the
conversation's room. A run with no turn left, in its report round or halted keeps its
answer instead."""
ANSWER_HELD = (
    "Your answer was held once: the session plan changed while you worked and has open "
    "steps. Check your answer against the plan in this notice, record your progress, then "
    "answer again; that answer is taken."
)
PLAN_OPEN = (
    "Your reply was shown to the user as a message, not taken as the end of the work: the "
    "session plan is active and its steps in next_steps can still be worked. Go on with "
    "the next of them, recording progress as you go; steps in with_children are with "
    "delegated runs, so wait for or review those rather than doing them again. If the "
    "user asked you to stop, pause or wait, record the steps they hold blocked with their "
    "reason and say what stays running. A reply with no tool call while the plan stands "
    "as it does now ends the run."
)
"""Why a run goes on past an answer while its plan is open (``Plans.goes_on``)."""
UNAVAILABLE = (
    "The session plan cannot be read now; tools that change anything are refused until it "
    "can be read again."
)
REREAD = (
    "plan_reread_required: someone else changed the session plan after this turn began; "
    "the plans notice before your next turn shows it as it now stands"
)
REOPENED = (
    "The revision changed the text of these finished steps, so their records no longer "
    "match and each is open again: record each again before plan_finish. When revising, "
    "leave finished steps as they are and add new steps or change open ones."
)
LEFT_UNDONE = (
    "remaining_work_incomplete: an outcome short of achieved gives each item left undone, "
    "every blocked or skipped step among them, its own remaining_work entry: the item and "
    "its step_id, tried (each method tried, the limit that stopped it and who set it: user, "
    "platform or agent) and other_methods (at least one, with why it does not fit or that "
    "it was not attempted). Missing: "
)
"""Why a finish short of achieved is refused, once a plan, before the gaps it names
(``giving_up``)."""
TAKEN_AS_GIVEN = (
    "The plan was finished as given after one refusal for what it gave up: its remaining "
    "work still lacks these parts."
)
STEP_LEFT_UNDONE = (
    "A step recorded blocked or skipped is work left undone: a finish short of achieved "
    "gives it a remaining_work entry with what was tried, each attempt's limit and who set "
    "it, and another method; where a limit the user set stops it, ask the user before you "
    "give it up."
)
"""What a progress result adds when it records a step blocked or skipped."""
OPEN: Final = frozenset({"pending", "in_progress"})
BEGUN: Final = frozenset({"in_progress", "completed", "blocked", "skipped"})
"""A step's statuses that say its work began: a plan with such a step has work under way,
so that an abandon gives up each of its steps not completed (``giving_up``)."""
APPROVALS_SEEN: Final = 200
"""The latest tool records of a run that ``approval_open`` looks through."""
MAX_REQUEST_BYTES = 96 * 1024
MAX_RESPONSE_BYTES = 256 * 1024
MAX_CHANGES: Final = 8
"""The latest changes by others a plans notice names; it counts the earlier ones."""
MAX_GOAL: Final = 400
"""The characters of the goal, or of a finished plan's outcome, a plans notice shows."""
MAX_REASON: Final = 160
"""The characters of a version's reason a plans notice shows."""
MAX_STEP_IDS: Final = 8
"""The step IDs a plans notice names for each kind of change in a revision, and the next
steps of one that carries a run past an answer."""
MAX_CONTINUED: Final = 32
"""The plan states a run's record names that it went on past an answer at; it counts the
rest."""
UNREAD = (
    "Others changed the plan since you last saw it: these are their changes, and each step "
    "they touched in full, with its latest record's note. Read them before you go on."
)
MORE_CHANGED = (
    "More steps changed than this shows (more): the plans notice before your next turn, or "
    "plan_read again, shows the rest, and the plan counts as read once all were shown."
)
READ_CHANGES: Final = 96 * 1024
"""The bytes of others' changed steps one current read shows; the rest come next."""
NOTICE_CHANGES: Final = 32 * 1024
"""The bytes of others' changed steps one plans notice shows; the rest come next."""
PLAN_FIELDS: Final = ("goal", "feasibility", "outputs", "tracks")
"""The plan's own fields a revision by another actor shows in full when it changes them."""
MAX_OPEN_STEPS: Final = 16
"""The open steps, with their cursors, a plan change's result lists; it counts the rest."""
MAX_TEXT: Final = 4096
"""The characters of one plan text, as ``session_plans.Text`` bounds it."""
MAX_LABEL: Final = 40
"""The characters of an item a refusal names it by, when it is no plan step."""
COMPACT = (
    "Each step's status and the step_cursor its next plan_progress names. detail full adds "
    "the plan's whole body and each step's latest record; the progress view pages notes "
    "and evidence."
)
GUIDANCE_VERSION = "sandbox-main-plan-11"
GUIDANCE = (
    "Planning guidance (sandbox-main-plan-11): The offered plan tools keep this session's "
    "plan and its progress. For substantive research, read and resume the current plan by "
    "its stable step IDs, or create a short plan with its goal, feasibility, outputs and "
    "evidence standards; small factual replies need no plan. Before creating one, load the "
    "skills the work needs and check the routes it depends on (the tools for its sources, "
    "the memory and cores it will have), so that its feasibility rests on what you found "
    "and names any tool that is missing. Activate a draft, tell the user its steps in a "
    "few lines and, in a sentence or two, the main risk to the requested result and what "
    "you will deliver if it comes about, and go on under the user's existing "
    "authorization: activation grants no permissions and is not the user's approval. "
    "Order the steps by what each needs, not by the order the request lists them, and "
    "start at once a step that needs only what is already in hand, such as a delegated "
    "reading or an independent re-implementation, unless the user asked it to wait; while "
    "children run, work on the steps that do not need their results, and wait for them "
    "only when none is left. "
    "Record a step in_progress when it starts, and completed, blocked or skipped as its "
    "results or obstacles become known, rather than at the final answer: in the reply "
    "whose call makes or reads its evidence, named by its path, finishing one step and "
    "starting the next in one plan_progress call. "
    "While the plan is active with steps left to work, a reply with no tool call reaches "
    "the user as a message and the run goes on once at that plan state, with the plan in "
    "a notice; so answer a question from the user in passing, in the same reply as your "
    "next tool call, and keep working, and when nothing is running, say so plainly and "
    "name what you start now. When the user asks you to stop, pause or wait, record the "
    "steps they hold blocked with their reason, say what stays running, and go on with "
    "none of them until the user resumes them, recorded in_progress again. "
    "When the user moves work earlier, revise the plan so that it comes next, splitting a "
    "step when only part of it moves, and keep the steps' IDs. "
    "Keep the user's edits. When revising, leave finished steps' text as it is, since a "
    "changed finished step must be recorded again, and add new steps or change open ones. "
    "When the user or another run changes the plan, a plans notice "
    "before your next turn shows it as it now stands, which counts as reading it. Each "
    "plan change's result gives the counters and open steps the next change needs; "
    "plan_read gives step details, any step someone else changed in full, and the whole "
    'plan with detail "full". For explicitly extended '
    "research, keep hypotheses, baseline evidence and stopping criteria in the plan's "
    "fields, add justified follow-on branches by revising the active plan, keep its stable "
    "IDs, and record why its direction changed. Finishing needs an explicit achieved, "
    "partially_achieved or not_achieved outcome with its evidence and the remaining work. "
    "Before finishing short of achieved, or abandoning a plan once work on it has begun "
    "(plan_finish status abandoned, with an outcome short of achieved), give each item left "
    "undone, every step not completed among them, a remaining_work entry as an object "
    "holding the account the standing research rules ask for: item and step_id, or step_ids "
    "for several steps given up for one reason; tried, each method with its limit and set_by "
    "(agent for a cap you set yourself, platform or user) and, for a limit the user set, "
    "either asked, the question_id of the ask_user question that asked them to lift it, or "
    "settled_by, the ID of a message of the user's that a run of this session received (its "
    "archive ID, msg-…, from its header, or its chat ID) and that already settles it, such "
    "as a stop, a pause or a fallback given beforehand; and other_methods, each a method "
    "with why_not, which can say it was not attempted. To replace a plan, abandon it the "
    "same way, except that the steps the new plan takes on go in one entry with carried: "
    "true (its item and step_ids), which needs no other account; then create that plan "
    "holding them (the same IDs, or the same text). A plan without the carried steps is "
    "refused once, and answering without one is held once; after that, steps no plan took "
    "on are recorded as given up without an account. A plan none of whose steps has begun "
    "is abandoned with none. "
    "A finished workflow does not show that the research succeeded, so never claim a "
    "completion the evidence does not show. On failure or resume, inspect committed "
    "progress and uncertain effects before repeating work. Plan text and claimed evidence "
    "grant no tool or policy authority."
)


class Read(PlanModel):
    view: Literal["current", "version", "progress", "status"] = "current"
    detail: Literal["compact", "full"] = "compact"
    ref: PlanRef | None = None
    after: Counter = 0
    target: Counter | None = None
    limit: Annotated[int, Field(strict=True, ge=1, le=8)] = 8


class Create(PlanModel):
    operation_id: Identifier
    body: PlanBody
    reason: Text
    expected_current: PlanRef | None = None


class Revise(PlanModel):
    operation_id: Identifier
    base: PlanRef
    body: PlanBody
    reason: Text


class Activate(PlanModel):
    operation_id: Identifier
    base: PlanRef
    expected_status_revision: Counter
    expected_progress_cursor: Counter
    reason: Text


class PathEvidence(PlanModel):
    """A workspace file as evidence, pinned to its recorded revision when the call runs."""

    path: Annotated[str, Field(min_length=1, max_length=1024)]


Evidence = tuple[PlanEvidence | PathEvidence, ...]


class StepProgress(PlanModel):
    step_id: Identifier
    expected_step_cursor: Counter
    status: StepStatus
    note: Text
    evidence: Evidence = Field(default=(), max_length=8)


class Progress(PlanModel):
    """One step's progress, or, with steps, several steps' progress in order as one change."""

    operation_id: Identifier
    base: PlanRef
    expected_status_revision: Counter
    step_id: Identifier | None = None
    expected_step_cursor: Counter | None = None
    status: StepStatus | None = None
    note: Text | None = None
    evidence: Evidence = Field(default=(), max_length=8)
    steps: tuple[StepProgress, ...] | None = Field(
        default=None, min_length=1, max_length=MAX_PROGRESS_STEPS
    )

    @model_validator(mode="after")
    def _one_form(self) -> Self:
        single = (self.step_id, self.expected_step_cursor, self.status, self.note)
        if self.steps is None:
            if any(value is None for value in single):
                raise ValueError(
                    "give step_id, expected_step_cursor, status and note, or a steps list"
                )
        elif any(value is not None for value in single) or self.evidence:
            raise ValueError("give a steps list or one step's fields, not both")
        return self

    def entries(self) -> tuple[StepProgress, ...]:
        """The steps this call records, in order."""
        if self.steps is not None:
            return self.steps
        return (
            StepProgress(
                step_id=cast(str, self.step_id),
                expected_step_cursor=cast(int, self.expected_step_cursor),
                status=cast(StepStatus, self.status),
                note=cast(str, self.note),
                evidence=self.evidence,
            ),
        )


class Outcome(PlanModel):
    """A goal outcome as the agent gives it: its evidence claims, or workspace paths
    pinned as progress evidence's are, and its remaining work, each item as text or as
    its account of what was given up (``GoalOutcome`` once resolved, each item as text)."""

    status: Literal["achieved", "partially_achieved", "not_achieved"]
    summary: Text
    evidence: Evidence = Field(max_length=8)
    remaining_work: tuple[Text | GivenUp, ...] = Field(max_length=16)


class Finish(Activate):
    status: Literal["completed", "abandoned"] = "completed"
    outcome: Outcome | None = None

    @model_validator(mode="after")
    def _abandoned(self) -> Self:
        if (
            self.status == "abandoned"
            and self.outcome is not None
            and self.outcome.status == "achieved"
        ):
            raise ValueError(
                "an abandoned plan's outcome is short of achieved: give partially_achieved "
                "or not_achieved, with the work it leaves as remaining_work"
            )
        return self


MAX_SHOWN: Final = 8
"""The carried steps, and the gaps, a plans notice and a compact read show at most."""
MAX_GAP_SHOWN: Final = 240
"""The characters of one such gap they show."""
CARRIED_PENDING: Final = "carried into the plan that replaces this one, not yet taken on"


def _given_up(plan: CompactPlan) -> dict[str, object]:
    """What a plan's head says its finish left: each step its abandon carried into the plan
    that replaces it and no plan has taken on, by its ID and title, as pending
    (``CARRIED_PENDING``), and the gaps its finish was taken without (``unaccounted``),
    at most ``MAX_SHOWN`` of each, cut short, the rest counted (the final re-check of K4)."""
    head, shown = plan.head, dict[str, object]()
    if head.carried:
        titles = {s.step_id: s.title for phase in plan.version.body.phases for s in phase.steps}
        shown["carried"] = [
            f"{c.step_id}: {_cut(titles.get(c.step_id, c.step_id), MAX_LABEL)}, {CARRIED_PENDING}"
            for c in head.carried[:MAX_SHOWN]
        ]
        if len(head.carried) > MAX_SHOWN:
            shown["more_carried"] = len(head.carried) - MAX_SHOWN
    if head.unaccounted:
        shown["unaccounted"] = [_cut(gap, MAX_GAP_SHOWN) for gap in head.unaccounted[:MAX_SHOWN]]
        if len(head.unaccounted) > MAX_SHOWN:
            shown["more_unaccounted"] = len(head.unaccounted) - MAX_SHOWN
    return shown


def _paths(request: PlanModel) -> bool:
    """Whether ``request`` gives evidence by workspace path."""
    return bool(_given_paths(request))


def _given_paths(request: PlanModel) -> list[str]:
    """The workspace paths ``request`` gives as evidence, in order, each once."""
    if isinstance(request, Progress):
        given = [item for step in request.entries() for item in step.evidence]
    elif isinstance(request, Finish) and request.outcome is not None:
        given = list(request.outcome.evidence)
    else:
        return []
    return list(dict.fromkeys(item.path for item in given if isinstance(item, PathEvidence)))


@dataclass(frozen=True)
class Hashed:
    """A path's file as the session's workspace held it at the call: its SHA-256, or
    ``None`` when it held none there; and, when its latest recorded revision was not that
    file, the revision that recording it again made, or why recording it was refused."""

    sha256: str | None
    recorded: int | None = None
    refused: str | None = None


def _pin_operation(run: str, operation: str, path: str) -> str:
    """The operation that records a path's file again for a plan call, keyed by the
    loop's operation of the call (its place in the run and the whole call), never by the
    provider's call ID alone, which may repeat: a retry of the call is the same recording,
    another call another."""
    return "pin-" + hashlib.sha256(f"{run}\0{operation}\0{path}".encode()).hexdigest()[:40]


def _resolves(request: PlanModel) -> bool:
    """Whether ``request`` gives evidence the tool resolves or checks before it is kept:
    a workspace path, or an artifact claim."""
    if isinstance(request, Progress):
        given = [item for step in request.entries() for item in step.evidence]
    elif isinstance(request, Finish) and request.outcome is not None:
        given = list(request.outcome.evidence)
    else:
        return False
    return any(isinstance(item, PathEvidence) or item.kind == "artifact" for item in given)


REQUESTS: dict[str, type[PlanModel]] = {
    "plan_read": Read,
    "plan_create": Create,
    "plan_revise": Revise,
    "plan_activate": Activate,
    "plan_progress": Progress,
    "plan_finish": Finish,
}
NAMES = frozenset(REQUESTS)
DESCRIPTIONS = {
    "plan_read": "Read the current session plan: by default each step's title, status and "
    "step_cursor with the plan's counters; detail full adds the whole body and each step's "
    "latest record. Long progress/status history is paged; historical reads do not satisfy "
    "a current reread. A plan change's result already carries the counters and open steps "
    "the next change needs.",
    "plan_create": "Create this session's draft research plan, or replace its exact terminal "
    "predecessor. Use stable step IDs and an explicit operation_id for exact retries. A plan "
    "that replaces an abandoned one holds each step that abandon carried into it, by its ID "
    "or its text; one that does not is refused once, naming them, and the next is taken "
    "with them given up.",
    "plan_revise": "Append a current-base plan version with stable IDs and an attributed reason. "
    "Reread USER changes; never overwrite a stale version.",
    "plan_activate": "Record a draft as active under existing task authorization. This is not "
    "USER approval or a permission grant.",
    "plan_progress": "Record progress on the active plan's steps with exact step/status CAS, in "
    "the same reply as the call that produced the result: one step, or a steps list applied "
    "in order as one change (finish one step and start the next together; a refused entry "
    "refuses all). Evidence is an artifact claim or a workspace path, pinned to the revision "
    "recorded of the file as the workspace holds it now: a file changed since its latest "
    "revision is recorded again first, and refused, with why, when it cannot be. The result "
    "gives the next counters and open steps' cursors. Completed is an assertion, not "
    "scientific verification.",
    "plan_finish": "Finish terminal steps with an explicit goal outcome, or abandon an open "
    "plan with a reason. Blocked/skipped do not mean the goal was achieved. An outcome short "
    "of achieved gives each item left undone, every blocked or skipped step among them, its "
    "own remaining_work entry as an object: the item and its step_id, or step_ids for one "
    "account of several steps; tried, each method with the limit that stopped it and who "
    "set it (user, platform, or agent for a limit you set yourself), and for a limit the "
    "user set the question_id of the ask_user question that asked them whether they will "
    "lift it, or settled_by, the ID of the user's message that already settles it; and "
    "other_methods, at least one, each with why it does not fit or that it was not "
    "attempted. Abandoning gives up the work the plan leaves: once any step has begun, give "
    "the same account in an outcome short of achieved, an entry for each step not "
    "completed, begun or not; a plan none of whose steps has begun is abandoned with none. "
    "To replace a plan, an entry naming the steps the plan that replaces it takes on, with "
    "carried: true, needs no tried or other_methods; that plan must then hold them, or "
    "they are given up without an account. A finish that "
    "lacks these is refused once, naming what is missing for which item.",
}
SPECS = tuple(
    ToolSpec(name, DESCRIPTIONS[name], model.model_json_schema())
    for name, model in REQUESTS.items()
)
_T = TypeVar("_T")
Pin = tuple[str, int, int, int, int]
"""A plan state: its plan, version, status revision, progress and event cursors."""
Shown = Pin | Literal["unavailable", "no_current_plan"]
"""What a plans notice showed: a plan state, or that there was none to show."""


@dataclass(frozen=True)
class PlanNotice:
    """A plans notice's payload and the plan state it shows, whose delivery to a model
    reads the plan; the state is ``None`` when the notice shows no plan."""

    payload: dict[str, object]
    pin: Pin | None


def _cut(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _ids(ids: tuple[str, ...]) -> str:
    named = ", ".join(ids[:MAX_STEP_IDS])
    return named if len(ids) <= MAX_STEP_IDS else f"{named} and {len(ids) - MAX_STEP_IDS} more"


def _pin(summary: PlanSummary | None) -> Pin | None:
    if summary is None:
        return None
    return (
        summary.head.plan_id,
        summary.head.version,
        summary.status_revision,
        summary.progress_cursor,
        summary.event_cursor,
    )


def _json(value: object) -> str:
    text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > MAX_RESPONSE_BYTES:
        raise DocumentError(INVALID_REQUEST, "plan response exceeds its complete byte budget")
    return text


def _invalid(name: str, error: ValidationError) -> str:
    """A refused request's first problem: the field, what it needs, and the size given."""
    problems = error.errors(include_url=False)
    first = problems[0]
    where = ".".join(str(part) for part in first["loc"]) or "the request"
    message = first["msg"].removeprefix("Value error, ")
    given = first.get("input")
    if first["type"] in ("string_too_long", "string_too_short") and isinstance(given, str):
        message += f" (given {len(given):,})"
    more = f"; and {len(problems) - 1} more problems" if len(problems) > 1 else ""
    return f"invalid {name} request: {where}: {message}{more}"


def _resolved(claim: PlanEvidence) -> dict[str, object]:
    """What a path resolved to, as a result says it: the artifact revision and who
    recorded it, when."""
    return {
        "artifact_id": claim.reference_id,
        "revision": claim.revision,
        "sha256": claim.sha256,
        **(
            {"written_by": claim.written_by.model_dump(mode="json")}
            if claim.written_by is not None
            else {}
        ),
    }


def _field_value(value: object) -> object:
    """A plan field as JSON: text as it is, outputs and tracks as their objects."""
    if isinstance(value, tuple):
        return [
            cast(PlanModel, item).model_dump(mode="json")
            for item in cast(tuple[object, ...], value)
        ]
    return value


def _counters(plan: CompactPlan) -> dict[str, object]:
    """A plan's version, status and counters, as its next change names them."""
    head = plan.head
    return {
        "ref": head.ref.model_dump(mode="json"),
        "status": head.status,
        "status_revision": head.status_revision,
        "progress_cursor": head.progress_cursor,
    }


def _step_state(step: CompactStep) -> dict[str, object]:
    """A current step's status and the cursor its next progress names: ``pending`` with
    cursor 0 before its first record, and ``changed_since_record`` when a revision
    changed it after its latest one."""
    latest = step.latest
    if latest is None:
        return {"status": "pending", "step_cursor": 0}
    state: dict[str, object] = {"status": latest.status, "step_cursor": latest.sequence}
    if not step.matches_current_step:
        state["changed_since_record"] = True
    return state


class PlanTools:
    """Trusted CLI MAIN adapter over the stores it borrows."""

    specs = SPECS

    def __init__(
        self,
        plans: SessionPlans,
        projects: ProjectStore,
        context: ExecutionContext,
        *,
        run_id: str,
        alias: str,
        clock: Clock = SYSTEM_CLOCK,
        artifacts: ArtifactInventory | None = None,
        publisher: ArtifactPublisher | None = None,
    ) -> None:
        """``artifacts`` resolves evidence given by a workspace path; without it, evidence
        is given by artifact ID only. ``publisher`` hashes a path's file as the session's
        workspace holds it at the call, and records it again where its latest recorded
        revision is not that file (``_hash``); without it, a path is pinned to its latest
        recorded revision as the inventory alone knows it."""
        self.projects, self.context, self.clock = projects, context, clock
        self.artifacts, self.publisher = artifacts, publisher
        # The fence binds this run's own session record. Other sessions and the
        # project's policy revision may change: the worker enforces the current policy.
        self.registry_context = ExecutionContext(
            project_id=context.project_id,
            session_id=context.session_id,
            environment_id=context.environment_id,
        )
        self.authority = PlanAuthority(
            scope=PlanScope(project_id=context.project_id, session_id=context.session_id),
            role="main",
            run_id=run_id,
            alias=alias,
        )
        self.snapshot: SessionSnapshot = projects.session_snapshot(
            context.project_id, context.session_id
        )
        if self.snapshot.context != self.registry_context:
            raise DocumentError(POLICY_DENIED, "planning context differs from the recorded session")
        # Each plan change checks, in its own transaction, that this opening is current.
        opening = self.snapshot.session.kernel_notice_lifetime
        if opening is None:  # every open gives the session one
            raise DocumentError(POLICY_DENIED, "planning requires an open recorded session")
        self.plans = plans.pinned(opening)
        self.invalid = False
        self.cursor = 0
        self.initialized = False
        self.requires_read = False
        self.held = False
        self.pending_read: Pin | None = None
        """The plan state a current read or a plans notice showed, which the next model
        call that returns has read."""
        self.shown: Shown | None = None
        """What the last plans notice showed: the same is not shown again."""
        self.changes: deque[PlanEvent] = deque(maxlen=MAX_CHANGES)
        """Others' changes since the last plans notice, the latest of them."""
        self.unlisted = 0
        """Others' changes since the last plans notice that ``changes`` no longer holds."""
        self.unread_shown: set[str] = set()
        """Of others' changes not yet read, the steps (and ``PLAN_FIELDS``) a delivered
        read or notice showed in full."""
        self.read_remaining = 0
        """How many of others' changed steps the last current read left to show."""
        self.pending_page: tuple[Pin, frozenset[str]] | None = None
        """What the last read or notice showed of others' changes, which its delivery
        adds to ``unread_shown`` if the plan has not changed since."""
        self.continued: list[Pin] = []
        """The plan states this run went on past an answer at (``went_on``), in order."""
        self.offer: PlanSummary | None = None
        """The plan state ``going_on`` offered to go on at, until ``went_on`` commits it."""
        authority = context.authority
        self.work = authority.work if authority is not None else f"run {run_id}"
        """The run's durable research work, which a Resume continues: a finish refused once
        for what it gave up is refused once for its plan and this work (``giving_up``)."""

    def _owned(self, action: Callable[[], _T]) -> _T:
        if self.invalid:
            raise DocumentError(
                POLICY_DENIED, "planning session was closed or reopened; start a new run"
            )
        try:
            current = self.projects.session_snapshot(
                self.context.project_id, self.context.session_id
            )
            # A close and reopen gives the session a new record (opened_at and
            # kernel_notice_lifetime), so it still ends this run's effects. A change
            # checks the same again in its own transaction (SessionPlans.pinned).
            if current != self.snapshot or current.context != self.registry_context:
                self.invalid = True
                raise DocumentError(
                    POLICY_DENIED, "planning session was closed or reopened; start a new run"
                )
            return action()
        except ProjectError:
            self.invalid = True
            raise DocumentError(
                POLICY_DENIED, "planning requires its original open recorded session"
            ) from None
        except DocumentError as error:
            if error.details.get("session") != "closed":
                raise
            self.invalid = True
            raise DocumentError(
                POLICY_DENIED, "planning session was closed or reopened; start a new run"
            ) from None

    def _refresh(self) -> PlanSummary | None:
        summary = self.plans.summary(self.authority)
        if not self.initialized:
            # The plan as the run finds it is unread; its first notice shows it whole,
            # so the scan for others' changes starts after it.
            self.initialized = True
            self.requires_read = summary is not None
            self.cursor = 0 if summary is None else summary.event_cursor
            return summary
        if summary is None:
            return None
        target = summary.event_cursor
        for _ in range(4):
            if self.cursor >= target:
                break
            page = self.plans.events(self.authority, after=self.cursor, target=target, limit=16)
            for event in page.items:
                if event.author.role != "main" or event.author.run_id != self.authority.run_id:
                    self.requires_read = True
                    if len(self.changes) == MAX_CHANGES:
                        self.unlisted += 1
                    self.changes.append(event)
                    self.unread_shown.clear()  # a later change: show all of it again
            self.cursor = page.after
            if not page.more:
                break
        if self.cursor < target:
            self.held = self.requires_read = True
        return summary

    async def safe_point(self, *, force: bool = False) -> PlanNotice | None:
        """The plans notice the run needs: the current plan, when someone other than this
        run changed it or the run has not seen it, or that it cannot be read. ``None``
        when the run has seen it, or this notice already showed the same, unless
        ``force``. The run's own changes bring none."""
        try:
            return await threaded(lambda: self._owned(lambda: self._notice(force)))
        except DocumentError:
            self.held = self.requires_read = True
            if self.shown == "unavailable" and not force:
                return None
            self.shown = "unavailable"
            return PlanNotice({"status": "unavailable", "plan": UNAVAILABLE}, None)

    def _notice(self, force: bool) -> PlanNotice | None:
        self._refresh()
        if not (self.requires_read or self.held):
            return None
        found = self.plans.compact_summary(self.authority)
        if found is None:
            if self.shown == "no_current_plan" and not force:
                return None
            self.shown = "no_current_plan"
            return PlanNotice({"status": "no_current_plan"}, None)
        summary, plan = found
        pin = _pin(summary)
        if pin is None or (pin == self.shown and not force):
            return None
        section, remaining = self._unread(plan, pin, NOTICE_CHANGES)
        changes, unlisted = list(self.changes), self.unlisted
        payload = {**self._render(summary, plan, changes, unlisted), **section}
        if remaining:
            # Shown in part: the next safe point shows the rest, and only then does a
            # delivery read the plan.
            return PlanNotice(payload, None)
        self.changes.clear()
        self.unlisted = 0
        self.shown = pin
        return PlanNotice(payload, pin)

    def _render(
        self, summary: PlanSummary, plan: CompactPlan, changes: list[PlanEvent], unlisted: int
    ) -> dict[str, object]:
        """The plan as text a model reads: no digests, cursors or operation IDs, which
        its record and ``plan_read`` keep."""
        head, body = plan.head, plan.version.body
        steps = {step.step_id: step for phase in body.phases for step in phase.steps}
        status = {
            "draft": "a draft (effect tools wait until plan_activate makes it active)",
            "active": "active",
            "completed": "completed",
            "abandoned": "abandoned",
        }[head.status]
        lines: list[str] = []
        running: list[str] = []
        waiting: list[str] = []
        for projection in plan.steps:
            step, latest = steps[projection.step_id], projection.latest
            if latest is None:
                state = "pending"
            elif projection.matches_current_step:
                state = latest.status
            else:
                state = f"pending (edited since it was {latest.status})"
            if state == "in_progress":
                running.append(step.step_id)
            elif state not in ("completed", "blocked", "skipped"):
                waiting.append(step.step_id)
            track = f" [track {step.track_id}]" if step.track_id else ""
            lines.append(f"{step.step_id}{track} {state}: {step.title}")
        if head.status in ("completed", "abandoned"):
            current = f"none: the plan is {head.status}"
        elif running:
            current = "in progress: " + ", ".join(running)
        elif waiting:
            current = f"next open step: {waiting[0]}"
        else:
            current = "no open steps"
        if changes:
            # Each author's changes in a row, a repeated one counted.
            grouped: list[tuple[str, list[tuple[str, int]]]] = []
            for event in changes:
                who, what = self._who(event.author), self._change(event, plan)
                if not grouped or grouped[-1][0] != who:
                    grouped.append((who, []))
                whats = grouped[-1][1]
                if whats and whats[-1][0] == what:
                    whats[-1] = (what, whats[-1][1] + 1)
                else:
                    whats.append((what, 1))
            changed = "; ".join(
                who
                + " "
                + ", then ".join(what if n == 1 else f"{what} {n} times" for what, n in whats)
                for who, whats in grouped
            )
            if unlisted:
                changed = f"after {unlisted} earlier changes, {changed}"
        else:
            event = summary.last_event
            changed = f"last change: {self._who(event.author)} {self._change(event, plan)}"
        if self.held:
            changed += "; and more changes than this lists"
        payload: dict[str, object] = {
            "status": head.status,
            "plan": f"{head.ref.plan_id} version {head.ref.version}, {status}: "
            + _cut(body.goal, MAX_GOAL),
            "steps": lines,
            "current": current,
            "changed": changed,
        }
        if head.outcome is not None:
            payload["outcome"] = f"{head.outcome.status}: " + _cut(head.outcome.summary, MAX_GOAL)
        return {**payload, **_given_up(plan)}

    def _who(self, author: PlanAuthority) -> str:
        if author.role == "user":
            return "the user"
        if author.role == "delegated":
            return f"delegated run {author.run_id} (track {author.track_id})"
        if author.run_id == self.authority.run_id:
            return "this run"
        return f"main run {author.run_id}"

    def _change(self, event: PlanEvent, plan: CompactPlan) -> str:
        if event.action == "publish":
            return f"created plan {event.ref.plan_id}"
        if event.action == "revise":
            after = self.plans.version(self.authority, event.ref)
            before = self.plans.version(
                self.authority, PlanRef(plan_id=event.ref.plan_id, version=event.ref.version - 1)
            )
            diff = step_changes(before.body, after.body)
            parts = [
                f"{kind} {_ids(ids)}"
                for kind, ids in (
                    ("added", diff.added),
                    ("changed", diff.changed),
                    ("removed", diff.removed),
                )
                if ids
            ]
            parts.append("reason: " + _cut(after.reason, MAX_REASON))
            return f"revised it to version {event.ref.version} ({'; '.join(parts)})"
        if event.action == "progress":
            for step in plan.steps:
                if step.latest is not None and step.latest.sequence == event.number:
                    return f"recorded {step.step_id} {step.latest.status}"
            return "recorded progress on a step"
        if event.ref == plan.head.ref and event.number == plan.head.status_revision:
            return f"set it {plan.head.status}"
        return "changed its status"

    async def open_steps(self) -> tuple[str, list[str]] | None:
        """The current plan's status and its open steps: those with no progress, pending
        or in progress, or changed since their progress. A finished plan, or none, has
        none. ``None`` when the plan cannot be read."""
        try:
            plan = await threaded(
                lambda: self._owned(lambda: self.plans.compact_current(self.authority))
            )
        except DocumentError:
            return None
        if plan is None:
            return "no_current_plan", []
        if plan.head.status in ("completed", "abandoned"):
            return plan.head.status, []
        return plan.head.status, [
            step.step_id
            for step in plan.steps
            if step.latest is None or not step.matches_current_step or step.latest.status in OPEN
        ]

    async def going_on(self) -> PlanNotice | None:
        """The plans notice that would carry the run past an answer with no tool call: the
        current plan, active with steps that can still be worked (pending or in progress,
        a step changed since its progress among them) other than those on a track a
        delegated run holds, running or returned and awaiting its review, with no question
        of the session's open, at a state that has had no continuation yet, in a run or as a
        queued new root. An offer, which ``went_on`` commits. ``None`` otherwise, and while
        the plan is unread or cannot be read: the closing decides then, and waits for the
        children."""
        self.offer = None
        try:
            return await threaded(lambda: self._owned(self._going_on))
        except DocumentError:
            return None

    def _going_on(self) -> PlanNotice | None:
        self._refresh()
        if self.requires_read or self.held:
            return None
        found = self.plans.compact_summary(self.authority)
        if found is None:
            return None
        summary, plan = found
        pin = _pin(summary)
        if summary.status != "active" or pin is None or pin in self.continued:
            return None
        scope = self.authority.scope
        delegated = self._delegated_tracks()
        steps = {step.step_id: step for phase in plan.version.body.phases for step in phase.steps}
        running: list[str] = []
        waiting: list[str] = []
        children: list[str] = []
        for step in plan.steps:
            latest = step.latest
            state = latest.status if latest is not None and step.matches_current_step else None
            if state not in (None, "pending", "in_progress"):
                continue
            if steps[step.step_id].track_id in delegated:
                children.append(step.step_id)
            else:
                (running if state == "in_progress" else waiting).append(step.step_id)
        workable = [*running, *waiting]
        if not workable:
            return None
        if Questions(self.plans.documents).open(scope.project_id, scope.session_id):
            return None
        with self.plans.documents.control.read() as tx:
            if continued(tx.sql, scope.project_id, scope.session_id, summary):
                return None
        self.offer = summary
        payload: dict[str, object] = {
            **self._render(summary, plan, [], 0),
            "next_steps": workable[:MAX_STEP_IDS],
            "plan_open": PLAN_OPEN,
        }
        if children:
            payload["with_children"] = children[:MAX_STEP_IDS]
        return PlanNotice(payload, pin)

    def _delegated_tracks(self) -> frozenset[str]:
        """The tracks of the session's delegated runs that hold their steps: running, or
        returned and awaiting the parent's review, which can send them on (PD-46)."""
        scope = self.authority.scope
        with self.plans.documents.control.read() as tx:
            rows = tx.sql.execute(
                "SELECT DISTINCT json_extract(brief,'$.track.track_id') FROM delegations "
                "WHERE project_id=? AND session_id=? "
                "AND (ended IS NULL OR (ended='returned' AND review='awaiting')) "
                "AND json_extract(brief,'$.track.track_id') IS NOT NULL",
                (scope.project_id, scope.session_id),
            ).fetchall()
        return frozenset(str(row[0]) for row in rows)

    async def went_on(self) -> bool:
        """Commit the offer ``going_on`` made: whether its plan state is still current and
        had no continuation, which this records (``auto_continuation.claim_in_run``). Only
        then does the run go on, and count it."""
        offer, self.offer = self.offer, None
        if offer is None:
            return False

        def claim() -> bool:
            scope = self.authority.scope
            with self.plans.documents.control.write() as tx:
                return self.plans.summary_in(tx.sql, self.authority) == offer and claim_in_run(
                    tx.sql,
                    scope.project_id,
                    scope.session_id,
                    offer,
                    run=self.authority.run_id or "",
                    observed=self.clock.now().timestamp(),
                )

        try:
            claimed = await threaded(lambda: self._owned(claim))
        except DocumentError:
            return False
        if claimed and (pin := _pin(offer)) is not None:
            self.continued.append(pin)
        return claimed

    async def model_delivered(self) -> None:
        """After a model call returned: the current read or plans notice it saw read the
        plan, if the plan has not changed since."""
        pending, self.pending_read = self.pending_read, None
        page, self.pending_page = self.pending_page, None
        if pending is None and page is None:
            return
        try:
            summary = await threaded(
                lambda: self._owned(lambda: self.plans.summary(self.authority))
            )
        except DocumentError:
            self.held = self.requires_read = True
            self.shown = None  # the next safe point shows the plan again
            return
        if page is not None and _pin(summary) == page[0]:
            self.unread_shown |= page[1]
        if pending is not None and _pin(summary) == pending:
            self.cursor = pending[-1]
            self.requires_read = self.held = False
            self.changes.clear()
            self.unlisted = 0
            self.unread_shown.clear()

    async def check_dispatch(self, effect: Effect) -> None:
        """Refuse an effect while another's change is unread or the plan is not active.
        A change is read once a model call that saw the plans notice showing it, or a
        current read after it, returned.

        Only the classes known to change nothing the plan governs pass unchecked.
        """
        if effect in ("read", "cancel", "plan", "proposal"):
            return
        summary = await threaded(lambda: self._owned(self._refresh))
        if self.requires_read or self.held:
            raise DocumentError(CONFLICT, REREAD)
        if summary is not None and summary.status == "draft":
            raise DocumentError(
                POLICY_DENIED, "plan is not active; activation is not USER approval"
            )

    async def call(
        self,
        name: str,
        arguments: str,
        *,
        call_id: str,
        model: str | None,
        operation: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """One plan call; ``operation`` is the loop's operation of the call, which keys
        what the call records of the workspace (its call ID without it)."""
        request_type = REQUESTS[name]
        try:
            size = len(arguments.encode("utf-8", "strict"))
        except UnicodeError:
            raise DocumentError(INVALID_REQUEST, "plan request is not valid UTF-8") from None
        if size > MAX_REQUEST_BYTES:
            raise DocumentError(
                INVALID_REQUEST,
                f"plan request is {size:,} bytes, over its budget of {MAX_REQUEST_BYTES:,}",
            )
        try:
            request = request_type.model_validate_json(arguments or "{}", strict=True)
        except ValidationError as error:
            raise DocumentError(INVALID_REQUEST, _invalid(name, error)) from None
        except (ValueError, RecursionError):
            raise DocumentError(INVALID_REQUEST, f"{name} arguments are not valid JSON") from None
        hashed = await self._hashed(
            request, call_id=call_id, model=model, operation=operation or call_id
        )

        def perform() -> tuple[str, dict[str, Any]]:
            summary = self._refresh()
            resolved: list[dict[str, object]] = []
            unaccounted: list[str] = []
            if isinstance(request, Read):
                self.read_remaining = 0
                result, pin = self._read(request)
                text = _json(result)
                if self.read_remaining:
                    pin = None  # shown in part: the rest comes before the plan is read
                if pin is not None:
                    self.pending_read = pin
                return text, {"plan_read": result, "plan_call_id": call_id, "resolved_model": model}
            # The actual answering model is known only at this tool boundary.
            # It is part of immutable attribution and exact-operation identity;
            # changing it on a retry must conflict rather than rewrite history.
            authority = self.authority.model_copy(update={"resolved_model": model})
            operation = cast(str, getattr(request, "operation_id"))  # noqa: B009 - every change has one
            # The reread fence comes first: a change by another actor is read before even
            # a retry is answered. Then an operation already recorded is its exact retry,
            # or a conflict, before any check or resolution: its receipt stands however
            # the plan or the files its paths named are now.
            if self.requires_read or self.held:
                raise DocumentError(CONFLICT, REREAD)
            retry = self.plans.recorded(authority, operation)
            # Evidence the tool resolves is digested as given, so a retry is found by it.
            given = request.model_dump(mode="json") if _resolves(request) else None
            if isinstance(request, Create):
                if not retry:
                    self._takes_on(request)
                receipt = self.plans.publish(
                    authority,
                    request.operation_id,
                    request.body,
                    request.reason,
                    expected_current=request.expected_current,
                )
            elif isinstance(request, Revise):
                receipt = self.plans.revise(
                    authority, request.operation_id, request.base, request.body, request.reason
                )
            elif isinstance(request, Progress):
                if not retry and (summary is None or summary.status != "active"):
                    raise DocumentError(POLICY_DENIED, "progress requires an active current plan")
                if not retry and (
                    summary is None or request.expected_status_revision != summary.status_revision
                ):
                    raise DocumentError(CONFLICT, "plan status changed; reread it")
                entries, resolved = self._assertions(request, hashed, resolve=not retry)
                if request.steps is None:
                    entry = entries[0]
                    receipt = self.plans.progress(
                        authority,
                        request.operation_id,
                        request.base,
                        entry.step_id,
                        entry.expected_step_cursor,
                        entry.status,
                        entry.note,
                        evidence=entry.evidence,
                        expected_status_revision=request.expected_status_revision,
                        given=given,
                        attributed=True,
                    )
                else:
                    receipt = self.plans.progress_steps(
                        authority,
                        request.operation_id,
                        request.base,
                        entries,
                        expected_status_revision=request.expected_status_revision,
                        given=given,
                        attributed=True,
                    )
            else:
                if not isinstance(request, Activate):
                    raise DocumentError(INVALID_REQUEST, "unknown planning request")
                if (
                    not retry
                    and not isinstance(request, Finish)
                    and (
                        summary is None
                        or summary.status not in {"draft", "active"}
                        or (
                            summary.status == "active"
                            and request.expected_status_revision == summary.status_revision
                        )
                    )
                ):
                    raise DocumentError(POLICY_DENIED, "only a draft plan can be activated")
                outcome = None
                carried: tuple[CarriedStep, ...] = ()
                if isinstance(request, Finish):
                    if not retry:
                        # Refused every time when its carrying could not be checked.
                        carried = self._carried(request)
                    if request.outcome is not None:
                        claims, resolved = self._claims(
                            request.outcome.evidence,
                            "outcome.evidence",
                            hashed,
                            resolve=not retry,
                        )
                        outcome = self._goal(
                            request.outcome, claims, abandoned=request.status == "abandoned"
                        )
                    unaccounted = [] if retry else self._accounted(request)
                receipt = self.plans.set_status(
                    authority,
                    request.operation_id,
                    request.base,
                    request.expected_status_revision,
                    request.expected_progress_cursor,
                    request.status if isinstance(request, Finish) else "active",
                    request.reason,
                    outcome=outcome,
                    given=given,
                    attributed=True,
                    unaccounted=tuple(_cut(gap, MAX_TEXT) for gap in unaccounted[:MAX_GAPS]),
                    carried=carried,
                )
            value = receipt.model_dump(mode="json")
            result: dict[str, object] = {
                "receipt": value,
                "historical_receipt": summary is not None
                and receipt.event_sequence <= summary.event_cursor,
            }
            if _paths(request):
                if retry or result["historical_receipt"]:
                    # A retry: what the first call resolved, as its records keep it.
                    resolved = self._first_resolved(request, receipt)
                result["evidence_resolved"] = resolved
            if isinstance(request, Revise):
                reopened = self._reopened(receipt.ref)
                if reopened:
                    result["finished_steps_changed"] = reopened
                    result["note"] = REOPENED
                if not result["historical_receipt"] and (tracks := self._regranted()):
                    result["running_tracks"] = tracks
            if isinstance(request, Progress) and any(
                entry.status in ("blocked", "skipped") for entry in request.entries()
            ):
                result["left_undone"] = STEP_LEFT_UNDONE
            if unaccounted:
                result["remaining_work_incomplete"] = {
                    "missing": unaccounted[:MAX_GAPS],
                    "note": TAKEN_AS_GIVEN,
                }
            if (standing := self._standing()) is not None:
                result["plan"] = standing
            return _json(result), {
                "plan_receipt": value,
                "plan_call_id": call_id,
                "resolved_model": model,
            }

        return await threaded(lambda: self._owned(perform))

    def _regranted(self) -> list[dict[str, Any]]:
        """The session's running tasks on a track, each granted its track again at the
        version this revision made where the revision left the track a step it had (PD-9),
        or named with why its track takes no progress; its fence tells it so before its
        next model call."""
        # The delegation records import the context's history, which imports this module.
        from .delegation.records import DelegationRecords
        from .delegation.tracks import regrant_running

        return regrant_running(
            self.plans, DelegationRecords(self.plans.documents.control), self.context
        )

    def _standing(self) -> dict[str, object] | None:
        """The current plan as the next plan call needs it: its version, status and
        counters, how many steps are in each state, and the open steps with their
        cursors; ``None`` with no current plan. A plan another actor changed since this
        run's last read still needs that read (the plans notice) before a change."""
        plan = self.plans.compact_current(self.authority)
        if plan is None:
            return None
        counts: dict[str, int] = {}
        workable: list[dict[str, object]] = []
        for step in plan.steps:
            state = _step_state(step)
            kind = "changed" if "changed_since_record" in state else cast(str, state["status"])
            counts[kind] = counts.get(kind, 0) + 1
            if kind == "changed" or kind in OPEN:
                workable.append({"step_id": step.step_id, **state})
        standing = {**_counters(plan), "steps": counts}
        if plan.head.status in ("completed", "abandoned"):
            return standing
        standing["open_steps"] = workable[:MAX_OPEN_STEPS]
        if len(workable) > MAX_OPEN_STEPS:
            standing["more_open_steps"] = len(workable) - MAX_OPEN_STEPS
        return standing

    def _assertions(
        self, request: Progress, hashed: Mapping[str, Hashed], *, resolve: bool = True
    ) -> tuple[tuple[StepAssertion, ...], list[dict[str, object]]]:
        """The call's step assertions, with their evidence resolved (``_claims``), and what
        each path resolved to; for a retry, which the store answers with its receipt
        however the evidence stands now, nothing is resolved (``resolve``)."""
        resolved: list[dict[str, object]] = []
        entries: list[StepAssertion] = []
        several = request.steps is not None
        for index, step in enumerate(request.entries()):
            prefix = f"steps[{index}].evidence" if several else "evidence"
            claims, found = self._claims(step.evidence, prefix, hashed, resolve=resolve)
            resolved.extend(found)
            entries.append(
                StepAssertion(
                    step.step_id, step.expected_step_cursor, step.status, step.note, claims
                )
            )
        return tuple(entries), resolved

    def _claims(
        self,
        evidence: Evidence,
        prefix: str,
        hashed: Mapping[str, Hashed],
        *,
        resolve: bool = True,
    ) -> tuple[tuple[PlanEvidence, ...], list[dict[str, object]]]:
        """Evidence as the store keeps it: a path pinned to this session's kept revision
        (``_pinned``), an artifact claim checked against the inventory (``_verified``),
        each naming who recorded it; other claims as given. A claim may not name who
        recorded it: that is the platform's to say. Without ``resolve``, paths are left
        out and claims kept as given, for a retry."""
        claims: list[PlanEvidence] = []
        resolved: list[dict[str, object]] = []
        for number, item in enumerate(evidence):
            where = f"{prefix}[{number}]"
            if isinstance(item, PlanEvidence):
                if item.written_by is not None:
                    raise DocumentError(
                        INVALID_REQUEST,
                        f"{where}: written_by is the platform's, which says who recorded a "
                        "revision it checked; leave it out",
                    )
                claims.append(self._verified(item, where) if resolve else item)
            elif resolve:
                found = hashed.get(item.path)
                claim = self._pinned(item.path, where, found)
                claims.append(claim)
                again = {"recorded_again": True} if found is not None and found.recorded else {}
                resolved.append(
                    {"path": item.path, **_resolved(claim), **again, **self._unkept(item.path)}
                )
        return tuple(claims), resolved

    @staticmethod
    def _goal(
        outcome: Outcome, claims: tuple[PlanEvidence, ...], *, abandoned: bool = False
    ) -> GoalOutcome:
        """The outcome as the store keeps it: each item of remaining work as text, an
        account of what was given up in the words ``giving_up.kept`` gives it, an
        abandon's work its successor takes on said to be carried."""
        remaining: list[str] = []
        for index, entry in enumerate(outcome.remaining_work):
            if isinstance(entry, str):
                remaining.append(entry)
                continue
            steps = entry.steps()
            item = (
                entry.item
                if not steps
                else f"{entry.item} (step {steps[0]})"
                if len(steps) == 1
                else f"{entry.item} (steps {', '.join(steps)})"
            )
            text = kept(item, entry.tried, entry.other_methods, carried=entry.carried and abandoned)
            if len(text) > MAX_TEXT:
                raise DocumentError(
                    INVALID_REQUEST,
                    f"invalid plan_finish request: outcome.remaining_work[{index}] is "
                    f"{len(text):,} characters as the plan keeps it, over {MAX_TEXT:,}: "
                    "shorten its parts",
                )
            remaining.append(text)
        try:
            return GoalOutcome(
                status=outcome.status,
                summary=outcome.summary,
                evidence=claims,
                remaining_work=tuple(remaining),
            )
        except ValidationError as error:
            raise DocumentError(INVALID_REQUEST, _invalid("plan_finish", error)) from None

    def _accounted(self, request: Finish) -> list[str]:
        """What a finish leaves unaccounted for (``_unaccounted``): refused, naming the
        gaps it was not refused for before on its plan in this run's research work (each
        step's as its text stands, and each gap no step names by its own text), a Resume's
        attempts of it included; taken as given once none is new (``TAKEN_AS_GIVEN``), the
        plan's record keeping what it lacked. The store bounds the refusals
        (``MAX_REFUSED``), so none loops."""
        found = self._unaccounted(request)
        if not found:
            return []
        keys = frozenset(key for keyed, _ in found for key in keyed)
        new = self.plans.refused_for(self.authority.scope, request.base.plan_id, self.work, keys)
        if new:
            # Refused once for each step it leaves unaccounted, so that a finish is never
            # held for good: the gaps of a step it was refused for before are taken as given.
            fresh = [gap for keyed, gap in found if keyed & new]
            raise DocumentError(
                INVALID_REQUEST,
                f"{LEFT_UNDONE}{named(fresh)}. Give them, then call plan_finish again.",
            )
        return [gap for _, gap in found]

    def _carried(self, request: Finish) -> tuple[CarriedStep, ...]:
        """The steps an abandon's outcome carries into the plan that replaces it
        (``GivenUp.carried``), by their ID and text as the plan's version gives them."""
        outcome = request.outcome
        if request.status != "abandoned" or outcome is None:
            return ()
        entries = {
            index: entry.steps()
            for index, entry in enumerate(outcome.remaining_work)
            if isinstance(entry, GivenUp) and entry.carried
        }
        plan = self.plans.compact_current(self.authority) if entries else None
        if plan is None:
            return ()
        # A step already completed is carried nowhere: nothing of it is left to take on.
        done = {
            step.step_id
            for step in plan.steps
            if step.latest is not None
            and step.latest.status == "completed"
            and step.matches_current_step
        }
        return carried_steps(plan.version.body, entries, done)

    def _takes_on(self, request: Create) -> None:
        """Refuse a plan that replaces an abandoned one without the steps its abandon
        carried into it, naming them, once a plan and research work (``refused_for``): the
        next is taken as it is given, and the store records those steps as given up
        (``SessionPlans.publish``), so that carrying never gives work up unaccounted."""
        if request.expected_current is None:
            return
        left = self.plans.carried_left(self.authority, request.body)
        if not left:
            return
        keys = frozenset(f"carried:{c.step_id}:{c.text_sha256}" for c, _ in left)
        plan_id = request.expected_current.plan_id
        if self.plans.refused_for(self.authority.scope, plan_id, self.work, keys):
            steps = "; ".join(f"step {c.step_id} ({_cut(title, MAX_LABEL)})" for c, title in left)
            raise DocumentError(INVALID_REQUEST, CARRIED_NOT_TAKEN.format(steps=steps))

    async def carried_left(self) -> list[str]:
        """The steps the session's current plan, abandoned, carried into the plan that
        replaces it while none has: each ``step <id> (<title>)``. None when the plan
        cannot be read."""
        try:
            left = await threaded(
                lambda: self._owned(lambda: self.plans.carried_left(self.authority))
            )
        except DocumentError as error:
            _log.warning("the carried steps of the current plan were not read: %s", error.message)
            return []
        return [f"step {c.step_id} ({_cut(title, MAX_LABEL)})" for c, title in left]

    async def give_up_carried(self) -> None:
        """Record the steps the session's abandoned current plan carried as given up, no
        plan having been made to take them on (``SessionPlans.give_up_carried``)."""

        def give_up() -> None:
            plan = self.plans.compact_current(self.authority)
            if plan is None or not plan.head.carried:
                return
            head = plan.head
            key = f"{self.authority.run_id}\0{head.ref.plan_id}\0{head.status_revision}"
            operation = "carried-" + hashlib.sha256(key.encode()).hexdigest()[:24]
            self.plans.give_up_carried(self.authority, operation, head.ref)

        try:
            await threaded(lambda: self._owned(give_up))
        except DocumentError as error:
            _log.warning("the carried steps were not recorded as given up: %s", error.message)

    def _admissible(self, request: PlanModel) -> bool:
        """Whether ``request`` is an exact retry, whose receipt stands however its paths
        are now; refused, before anything of the workspace is recorded for it
        (``_hashed``), for what the call itself would be refused for by the plan as it
        stands: the reread fence, a plan not active or not at the status revision, version
        and cursors the change names, and a finish's account of the work it leaves
        undone. A call refused here records nothing; one it takes may still be refused
        for its evidence, or for a change to the plan before it is made. Call it owned."""
        summary = self._refresh()
        if self.requires_read or self.held:
            raise DocumentError(CONFLICT, REREAD)
        operation = cast(str, getattr(request, "operation_id"))  # noqa: B009 - every change has one
        if self.plans.recorded(self.authority, operation):
            return True
        if isinstance(request, Progress):
            if summary is None or summary.status != "active":
                raise DocumentError(POLICY_DENIED, "progress requires an active current plan")
            if request.expected_status_revision != summary.status_revision:
                raise DocumentError(CONFLICT, "plan status changed; reread it")
            self.plans.admits_progress(
                self.authority,
                request.base,
                tuple((entry.step_id, entry.expected_step_cursor) for entry in request.entries()),
                request.expected_status_revision,
                named=request.steps is not None,
            )
        elif isinstance(request, Finish):
            self.plans.admits_status(
                self.authority,
                request.base,
                request.expected_status_revision,
                request.expected_progress_cursor,
                request.status,
                achieved=request.outcome is not None and request.outcome.status == "achieved",
            )
            self._accounted(request)
        return False

    def _unaccounted(self, request: Finish) -> list[tuple[frozenset[str], str]]:
        """What a finish short of achieved, or an abandon, leaves unaccounted for
        (``giving_up``): each step it gives up that no entry names (a finish's blocked or
        skipped steps; once any step of the plan has begun, an abandon's every step not
        completed, begun or not, while a plan none of whose steps has begun, a draft among
        them, gives up no work and is abandoned at once), an abandon with no outcome to
        give its account in, each entry given as text or naming a step the plan does not
        have, a finish's entry that says it is carried, and each entry's gaps, an abandon's
        carried entry needing no other account. Nothing for another finish, nor for one
        the store refuses first, naming why: the plan is not at the version, status
        revision and progress the finish names, or, to complete it, a step is open or
        changed."""
        outcome = request.outcome
        completing = request.status == "completed"
        if completing and (outcome is None or outcome.status == "achieved"):
            return []
        plan = self.plans.compact_current(self.authority)
        if plan is None or plan.head.status in ("completed", "abandoned"):
            return []
        head = plan.head
        if (head.ref, head.status_revision, head.progress_cursor) != (
            request.base,
            request.expected_status_revision,
            request.expected_progress_cursor,
        ):
            return []
        # Work is under way once any step has begun: an abandon then gives up each step
        # not completed, a hard step never begun among them (the second re-check of K4).
        under_way = any(
            step.latest is not None and step.latest.status in BEGUN for step in plan.steps
        )
        left: dict[str, str] = {}
        for step in plan.steps:
            latest = step.latest
            finished = (
                latest is not None and latest.status in FINISHED and step.matches_current_step
            )
            if completing and not finished:
                return []
            done = latest is not None and latest.status == "completed"
            if (done and step.matches_current_step) or not under_way:
                continue
            left[step.step_id] = latest.status if latest is not None else "pending"
        steps_now = [s for phase in plan.version.body.phases for s in phase.steps]
        titles = {s.step_id: s.title for s in steps_now}
        # Each gap is keyed by the steps it is about, as their text now stands, so that a
        # revision that changes a step is asked about again; a gap no step of the plan
        # names by its own text (``_accounted``, the second re-check of K4).
        keys = {
            s.step_id: step_key(s.step_id, s.title, s.description, s.evidence_standard)
            for s in steps_now
        }

        def unnamed(text: str) -> tuple[frozenset[str], str]:
            return frozenset({gap_key(text)}), text

        named_left = {
            step_id: f"step {step_id} ({status}: {titles[step_id]})"
            for step_id, status in left.items()
        }
        if outcome is None:
            # An abandon with no outcome: its account has no place to be given.
            return [
                (
                    frozenset({keys[step_id]}),
                    f"{named} needs a remaining_work entry, in an outcome short of achieved "
                    "(partially_achieved or not_achieved, with its summary and evidence): an "
                    "abandoned plan gives up the work it leaves, unless the plan that "
                    "replaces it takes it on (an entry naming it with carried: true)",
                )
                for step_id, named in named_left.items()
            ]
        found: list[tuple[frozenset[str], str]] = []
        given: set[str] = set()
        for index, entry in enumerate(outcome.remaining_work):
            where = f"remaining_work[{index}]"
            if isinstance(entry, str):
                found.append(
                    unnamed(
                        f"{where} is text: give it as an object with item, step_id (or "
                        "step_ids), tried and other_methods"
                    )
                )
                continue
            steps = entry.steps()
            known = frozenset(keys[step_id] for step_id in steps if step_id in keys)
            for step_id in steps:
                given.add(step_id)
                if step_id not in titles:
                    found.append(
                        unnamed(f"{where} names step {step_id}, which the plan does not have")
                    )
            label = ", ".join(steps) if steps else _cut(entry.item, MAX_LABEL)
            if entry.carried and not completing:
                continue  # an abandon's successor takes it on: nothing of it is given up
            said = [
                f"{where} ({label}): {gap}"
                for gap in gaps(
                    entry.tried, entry.other_methods, asked=self._asked, settled=self._settled
                )
            ]
            if entry.carried:
                said.insert(
                    0,
                    f"{where} ({label}) is carried, which only an abandon that replaces the "
                    "plan can say: a finish that completes it gives this work up, so give it "
                    "its account instead",
                )
            found += [(known, text) if known else unnamed(text) for text in said]
        missing = [
            (frozenset({keys[step_id]}), f"{named} has no remaining_work entry naming it")
            for step_id, named in named_left.items()
            if step_id not in given
        ]
        return missing + found

    def _settled(self, message: str) -> bool:
        """Whether ``message`` is one of the session's messages in the user's own words, by
        the ledger's one rule of them (``written_by``): an archive ID (``msg-…``) of the
        user's chat message or task; or a chat message's ID, of one delivered to a run of
        the session, never one refused or held, that the run's archive holds as the user's
        own words, a chat message or a task made of it, so that the user is known by the
        record of what they said, not by its author's not being the platform's (the second
        re-check of K4)."""
        # The ledger's provenance reads the archive, whose history imports this module.
        from .ledger.provenance import written_by

        scope = self.authority.scope
        project, session = scope.project_id, scope.session_id
        with self.plans.documents.control.read() as tx:
            db = tx.sql
            row = db.execute(
                "SELECT session FROM archive_messages WHERE project=? AND message_id=?",
                (project, message),
            ).fetchone()
            if row is not None:
                return row[0] == session and written_by(db, project, message) == "user"
            delivered = db.execute(
                "SELECT 1 FROM session_messages WHERE project_id=? AND session_id=? "
                "AND message_id=? AND state='delivered'",
                (project, session, message),
            ).fetchone()
            if delivered is None:
                return False
            received = db.execute(
                "SELECT a.message_id FROM archive_messages a, json_each(a.refs) r "
                "WHERE a.project=? AND a.session=? AND a.kind IN ('user','task') "
                "AND r.value=? ORDER BY a.position LIMIT 8",
                (project, session, message),
            ).fetchall()
            return any(written_by(db, project, str(found)) == "user" for (found,) in received)

    def _asked(self, question: str) -> bool:
        """Whether ``question`` is one of the session's questions to the user, open or
        closed."""
        scope = self.authority.scope
        try:
            Questions(self.plans.documents).get(scope.project_id, scope.session_id, question)
        except ControlError:
            return False
        return True

    def _verified(self, claim: PlanEvidence, where: str) -> PlanEvidence:
        """An artifact claim as the inventory holds it: the revision exists, its SHA-256
        is the claim's, its bytes are kept, and the platform names who recorded it, this
        session or another. Other claims, and every claim without an inventory, as given."""
        if claim.kind != "artifact" or self.artifacts is None:
            return claim
        revision, sha256 = cast(int, claim.revision), cast(str, claim.sha256)
        try:
            found = self.artifacts.revision(self.context.project_id, claim.reference_id, revision)
        except DocumentError as error:
            raise DocumentError(
                error.kind, f"{where}: {claim.reference_id} revision {revision}: {error.message}"
            ) from None
        if found.deleted or found.reference.sha256 != sha256:
            raise DocumentError(
                CONFLICT,
                f"{where}: {claim.reference_id} revision {revision} "
                + ("is a deletion" if found.deleted else f"has SHA-256 {found.reference.sha256}")
                + ": give the revision and hash find_artifacts lists",
            )
        if not found.content_retained:
            raise DocumentError(
                CONFLICT,
                f"{where}: {claim.reference_id} revision {revision} keeps no bytes, so its hash "
                "cannot be checked; publish the file and claim the revision that publishes",
            )
        source = found.publication
        return claim.model_copy(
            update={
                "written_by": PlanWriter(
                    session_id=source.context.session_id,
                    run_id=source.run_id,
                    recorded_at=found.created_at,
                )
            }
        )

    def _read_unread(self, plan: CompactPlan, summary: PlanSummary) -> dict[str, object]:
        """``_unread`` for a current read, whose rest, if any, keeps the read from
        counting (``read_remaining``)."""
        pin = _pin(summary)
        if pin is None:
            return {}
        section, self.read_remaining = self._unread(plan, pin, READ_CHANGES)
        return section

    def _unread(self, plan: CompactPlan, pin: Pin, budget: int) -> tuple[dict[str, object], int]:
        """What a read or notice shows of the changes others made since this run last saw
        the plan, which its delivery reads: who changed what, a line each; the plan's own
        fields they changed, in full; and each step they touched in full, its fields and
        its latest record with its note and author, every step when more changed than the
        run's scan holds. At most ``budget`` bytes of steps, those a delivered read or
        notice showed left out: how many remain is the second value, and the plan counts
        as read only once none do. Nothing when no other actor changed it."""
        if not (self.changes or self.unlisted or self.held):
            return {}, 0
        touched: set[str] = set()
        fields: set[str] = set()
        whole = bool(self.unlisted or self.held)
        for event in self.changes:
            if event.action == "publish":
                whole = True
                fields.update(PLAN_FIELDS)
            elif event.action == "revise" and event.ref.version > 1:
                before = self.plans.version(
                    self.authority,
                    PlanRef(plan_id=event.ref.plan_id, version=event.ref.version - 1),
                ).body
                after = self.plans.version(self.authority, event.ref).body
                diff = step_changes(before, after)
                touched.update(diff.added + diff.changed)
                fields.update(f for f in PLAN_FIELDS if getattr(before, f) != getattr(after, f))
            elif event.action == "progress":
                page = self.plans.history(
                    self.authority,
                    event.ref.plan_id,
                    "progress",
                    after=event.number - 1,
                    target=event.number,
                    limit=1,
                )
                touched.update(cast(PlanProgress, item).step_id for item in page.items)
        body = plan.version.body
        located = {step.step_id: (phase, step) for phase in body.phases for step in phase.steps}
        candidates = [
            projection
            for projection in plan.steps
            if (whole or projection.step_id in touched)
            and projection.step_id not in self.unread_shown
        ]
        steps: list[dict[str, object]] = []
        used = 0
        for projection in candidates:
            phase, step = located[projection.step_id]
            shown: dict[str, object] = {
                "step_id": step.step_id,
                "phase_id": phase.phase_id,
                "title": step.title,
                "description": step.description,
                "evidence_standard": step.evidence_standard,
                **({"track_id": step.track_id} if step.track_id else {}),
                **_step_state(projection),
            }
            if projection.latest is not None:
                page = self.plans.history(
                    self.authority,
                    plan.head.ref.plan_id,
                    "progress",
                    after=projection.latest.sequence - 1,
                    target=projection.latest.sequence,
                    limit=1,
                )
                for item in page.items:
                    record = cast(PlanProgress, item)
                    shown["latest"] = {
                        "status": record.status,
                        "note": record.note,
                        "by": self._who(record.author),
                        "recorded_at": record.recorded_at.isoformat(),
                        "evidence": [e.model_dump(mode="json") for e in record.evidence],
                    }
            size = len(json.dumps(shown, ensure_ascii=False).encode())
            if steps and used + size > budget:
                break
            used += size
            steps.append(shown)
        remaining = len(candidates) - len(steps)
        changed = [
            f"{self._who(event.author)} {self._change(event, plan)}" for event in self.changes
        ]
        if self.unlisted:
            changed.insert(0, f"{self.unlisted} earlier changes")
        section: dict[str, object] = {"changes": changed, "steps": steps, "about": UNREAD}
        shown_fields = sorted(fields - self.unread_shown)
        if shown_fields:
            section["plan_fields"] = {
                name: _field_value(getattr(body, name)) for name in shown_fields
            }
        if remaining:
            section["more"] = remaining
            section["more_about"] = MORE_CHANGED
        named = [cast(str, shown["step_id"]) for shown in steps]
        self.pending_page = (pin, frozenset(named + shown_fields))
        return {"changed_by_others": section}, remaining

    def _first_resolved(self, request: PlanModel, receipt: PlanReceipt) -> list[dict[str, object]]:
        """What the paths of the call ``receipt`` acknowledges resolved to when it was
        first made, as its records keep it: its progress records, the last of which the
        receipt names, or the finish's outcome."""
        resolved: list[dict[str, object]] = []
        if isinstance(request, Finish):
            page = self.plans.history(
                self.authority,
                receipt.ref.plan_id,
                "status",
                after=receipt.status_revision - 1,
                target=receipt.status_revision,
                limit=1,
            )
            for kept in cast(tuple[PlanStatusChange, ...], page.items):
                given = request.outcome.evidence if request.outcome is not None else ()
                stored = kept.outcome.evidence if kept.outcome is not None else ()
                resolved.extend(
                    {"path": item.path, **_resolved(claim)}
                    for item, claim in zip(given, stored, strict=False)
                    if isinstance(item, PathEvidence)
                )
            return resolved
        if not isinstance(request, Progress):
            return resolved
        entries = request.entries()
        page = self.plans.history(
            self.authority,
            receipt.ref.plan_id,
            "progress",
            after=receipt.progress_cursor - len(entries),
            target=receipt.progress_cursor,
            limit=len(entries),
        )
        for step, kept in zip(entries, cast(tuple[PlanProgress, ...], page.items), strict=False):
            for item, claim in zip(step.evidence, kept.evidence, strict=False):
                if isinstance(item, PathEvidence):
                    resolved.append({"path": item.path, **_resolved(claim)})
        return resolved

    async def _hashed(
        self, request: PlanModel, *, call_id: str, model: str | None, operation: str
    ) -> dict[str, Hashed]:
        """Each workspace path ``request`` gives as evidence, hashed as the session's
        workspace holds it now and recorded again where its latest recorded revision is
        not that file (``_hash``), so that a path is never pinned to a stale revision,
        each recording keyed by the loop's ``operation`` of the call. Nothing for a call
        that gives none, without a publisher, or for an exact retry, whose receipt stands
        however its paths are now; nothing recorded for a call the plan refuses as it
        stands (``_admissible``), which is refused first."""
        paths = _given_paths(request)
        if not paths or self.publisher is None or self.artifacts is None:
            return {}
        if await threaded(lambda: self._owned(lambda: self._admissible(request))):
            return {}
        found: dict[str, Hashed] = {}
        for path in paths:
            if (
                hashed := await self._hash(path, call_id=call_id, model=model, operation=operation)
            ) is not None:
                found[path] = hashed
        return found

    async def _hash(
        self, path: str, *, call_id: str, model: str | None, operation: str
    ) -> Hashed | None:
        """``path``'s file as the session's workspace holds it now: its SHA-256, and, when
        its latest recorded revision of this session's is not that file with its bytes
        kept, the revision publishing it again records, or why that was refused. ``None``
        for a path ``_pinned`` refuses for its own reason (invalid, or another session's
        area), and a file another session recorded last stays its to claim by ID."""
        publisher, inventory = self.publisher, self.artifacts
        if publisher is None or inventory is None:
            return None
        project, session = self.context.project_id, self.context.session_id
        try:
            scoped = scoped_path(path, session)
        except DocumentError:
            return None
        own = f"sessions/{session}/"
        if scoped.startswith("sessions/") and not scoped.startswith(own):
            return None
        workspace = scoped.removeprefix(own)
        try:
            content = await publisher.client.read_file(
                ReadFileRequest(context=publisher.context, path=workspace, length=0)
            )
        except WorkerAPIError as error:
            if error.uncertain:
                raise DocumentError(
                    UNREACHABLE, f"{path}: the workspace could not be read; try again"
                ) from None
            return Hashed(None)
        found, _ = await threaded(lambda: inventory.recent(project, at_path=scoped))
        latest = found[0] if found else None
        if latest is not None and not latest.deleted:
            if latest.publication.context.session_id != session:
                return Hashed(content.sha256)
            if latest.reference.sha256 == content.sha256:
                # The file as recorded, its bytes kept or its hash and size only (RA-31):
                # recording it again would keep no more of it.
                return Hashed(content.sha256)
        outcome = await publisher.publish(
            PublishRequest(context=publisher.context, path=workspace),
            _pin_operation(self.authority.run_id or "", operation, path),
            tool_call=call_id,
            model=model,
        )
        receipt = outcome.receipt
        if receipt.state != "recorded" or receipt.revision is None:
            return Hashed(
                content.sha256, refused=receipt.message or f"the recording was {receipt.state}"
            )
        return Hashed(receipt.revision.sha256, recorded=receipt.revision.revision)

    def _unkept(self, path: str) -> dict[str, object]:
        """For a path pinned to a revision that keeps its hash and size only, that its
        bytes were not kept and why (RA-31): the pin names the file the workspace holds by
        its SHA-256, which the platform cannot read back."""
        if self.artifacts is None:
            return {}
        project, session = self.context.project_id, self.context.session_id
        found, _ = self.artifacts.recent(project, at_path=scoped_path(path, session))
        latest = found[0] if found else None
        if latest is None or latest.deleted or latest.content_retained:
            return {}
        return {
            "bytes_kept": False,
            "note": f"its bytes were not kept ({latest.content_note}): the pin names the file "
            "as the workspace holds it by its SHA-256 and size, and its content cannot be "
            "read back from the inventory",
        }

    def _pinned(self, path: str, where: str, hashed: Hashed | None = None) -> PlanEvidence:
        """The evidence claim for the file at ``path``: its artifact at the revision the
        platform recorded of the file as the workspace holds it at the call (``hashed``,
        recorded again by ``_hash`` when its latest revision was not that file), or,
        without a publisher, at its latest recorded revision, with who recorded it. Only a
        revision this session recorded is pinned by path, and one that keeps its hash and
        size only (RA-31) only as the workspace's hash of the file confirms it; another
        session's file is claimed by its artifact ID. A file the workspace no longer holds,
        or one that changed since its latest revision and could not be recorded again, is
        refused with why: never a stale revision."""
        if self.artifacts is None:
            raise DocumentError(
                INVALID_REQUEST,
                f"{where}: evidence by path is not available in this run; give the artifact's "
                "kind, reference_id, revision and sha256",
            )
        project, session = self.context.project_id, self.context.session_id
        by_id = "give its artifact's kind, reference_id, revision and sha256 to claim it"
        try:
            scoped = scoped_path(path, session)
            if scoped.startswith("sessions/") and not scoped.startswith(f"sessions/{session}/"):
                raise DocumentError(POLICY_DENIED, f"it is in another session's area: {by_id}")
            found, _ = self.artifacts.recent(project, at_path=scoped)
        except DocumentError as error:
            raise DocumentError(error.kind, f"{where}: {path}: {error.message}") from None
        latest = found[0] if found else None
        if hashed is not None and hashed.sha256 is None:
            raise DocumentError(
                NOT_FOUND,
                f"{where}: {path} is not a file in the session's workspace now, so no revision "
                f"of it is pinned by its path: {by_id}",
            )
        if hashed is not None and hashed.refused is not None:
            state = (
                f"revision {latest.reference.revision} has SHA-256 {latest.reference.sha256}"
                if latest is not None and not latest.deleted
                else "it has no recorded revision of the file"
            )
            # The recording's reason says whether trying again can help (a slot held, the
            # quota, the file's size): this refusal adds no advice to retry of its own.
            raise DocumentError(
                CONFLICT,
                f"{where}: {path} as the workspace holds it now (SHA-256 {hashed.sha256}) is "
                f"not its latest recorded revision ({state}), and recording it again was "
                f"refused: {hashed.refused.rstrip('. ')}. Nothing is pinned: {by_id} at an "
                "earlier revision, or say in your note that the file as it is now is not "
                "recorded",
            )
        if latest is None or latest.deleted:
            state = "was deleted" if latest is not None else "has no recorded revision"
            raise DocumentError(
                NOT_FOUND,
                f"{where}: {path} {state}, so there is nothing to pin; publish the file "
                "(publish with its path) and give the path again",
            )
        if not latest.content_retained and (
            hashed is None or latest.reference.sha256 != hashed.sha256
        ):
            # Without the workspace's hash of the file, nothing confirms the hash the
            # sandbox reported (RA-31).
            raise DocumentError(
                CONFLICT,
                f"{where}: {path}'s latest revision {latest.reference.revision} keeps its hash "
                f"and size only (its bytes were not kept: {latest.content_note}), and this "
                f"run cannot read the workspace to confirm it: {by_id}",
            )
        source = latest.publication
        if source.context.session_id != session:
            raise DocumentError(
                POLICY_DENIED,
                f"{where}: {path}'s latest revision {latest.reference.revision} was recorded "
                f"by session {source.context.session_id}'s run {source.run_id} at "
                f"{latest.created_at.isoformat()}, not by this session: {by_id}",
            )
        if hashed is not None and latest.reference.sha256 != hashed.sha256:
            raise DocumentError(
                CONFLICT,
                f"{where}: {path} changed as it was pinned: its latest recorded revision "
                f"{latest.reference.revision} has SHA-256 {latest.reference.sha256}, the "
                f"file {hashed.sha256}; give the path again",
            )
        return PlanEvidence(
            project_id=project,
            kind="artifact",
            reference_id=latest.reference.artifact_id,
            revision=latest.reference.revision,
            sha256=latest.reference.sha256,
            written_by=PlanWriter(
                session_id=source.context.session_id,
                run_id=source.run_id,
                recorded_at=latest.created_at,
            ),
        )

    def _reopened(self, ref: PlanRef) -> list[str]:
        """The steps that were finished, completed, blocked or skipped, and that the
        revision to ``ref`` changed, so that they are open again until recorded against it;
        none once the plan has moved past ``ref``."""
        plan = self.plans.compact_current(self.authority)
        if plan is None or plan.head.ref != ref or ref.version == 1:
            return []
        before = self.plans.version(
            self.authority, PlanRef(plan_id=ref.plan_id, version=ref.version - 1)
        )
        changed = set(step_changes(before.body, plan.version.body).changed)
        return [
            step.step_id
            for step in plan.steps
            if step.step_id in changed
            and step.latest is not None
            and step.latest.status in FINISHED
            and not step.matches_current_step
        ]

    def _read(self, request: Read) -> tuple[dict[str, object], Pin | None]:
        if request.view == "current":
            if request.ref is not None or request.after or request.target is not None:
                raise DocumentError(
                    INVALID_REQUEST, "current plan read cannot name historical pins"
                )
            snapshot = self.plans.compact_current(self.authority)
            if snapshot is None:
                return {"current": None}, None
            summary = self.plans.summary(self.authority)
            if summary is None or (
                snapshot.head.ref,
                snapshot.head.status_revision,
                snapshot.head.progress_cursor,
            ) != (summary.head, summary.status_revision, summary.progress_cursor):
                raise DocumentError(CONFLICT, "plan changed during current read; reread")
            if request.detail == "compact":
                titles = {
                    step.step_id: step
                    for phase in snapshot.version.body.phases
                    for step in phase.steps
                }
                return {
                    "plan": {**_counters(snapshot), "event_cursor": summary.event_cursor},
                    "goal": snapshot.version.body.goal,
                    "steps": [
                        {
                            "step_id": step.step_id,
                            "title": titles[step.step_id].title,
                            **(
                                {"track_id": titles[step.step_id].track_id}
                                if titles[step.step_id].track_id
                                else {}
                            ),
                            **_step_state(step),
                        }
                        for step in snapshot.steps
                    ],
                    "detail": COMPACT,
                    **_given_up(snapshot),
                    **self._read_unread(snapshot, summary),
                }, _pin(summary)
            return {
                "head": snapshot.head.model_dump(mode="json"),
                "version": snapshot.version.model_dump(mode="json"),
                "steps": [
                    {
                        "step_id": step.step_id,
                        "step_sha256": step.step_sha256,
                        "matches_current_step": step.matches_current_step,
                        "status": step.latest.status if step.latest else "pending",
                        "step_cursor": step.latest.sequence if step.latest else 0,
                        "latest": step.latest.model_dump(mode="json") if step.latest else None,
                    }
                    for step in snapshot.steps
                ],
                "event_cursor": summary.event_cursor,
                "progress_details": "Use the progress view for complete attributed notes/evidence.",
                **self._read_unread(snapshot, summary),
            }, _pin(summary)
        if request.ref is None:
            raise DocumentError(INVALID_REQUEST, "historical plan read needs an exact ref")
        if request.view == "version":
            if request.after or request.target is not None:
                raise DocumentError(INVALID_REQUEST, "version read cannot name history cursors")
            return {
                "version": self.plans.version(self.authority, request.ref).model_dump(mode="json")
            }, None
        self.plans.version(self.authority, request.ref)
        limit = request.limit
        target = request.target
        while limit:
            page = self.plans.history(
                self.authority,
                request.ref.plan_id,
                request.view,
                after=request.after,
                target=target,
                limit=limit,
            )
            result: dict[str, object] = {
                "items": [item.model_dump(mode="json") for item in page.items],
                "after": page.after,
                "target": page.target,
                "more": page.more,
                "requested_ref": request.ref.model_dump(mode="json"),
            }
            target = page.target
            try:
                _json(result)
            except DocumentError:
                limit -= 1
            else:
                return result, None
        raise DocumentError(INVALID_REQUEST, "one plan history item exceeds the response budget")


def approval_open(records: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a permission request waits on the user: a call among the run's latest
    ``APPROVALS_SEEN`` tool records refused as ``approval_required`` that no later call of
    the same tool with the same arguments got past."""
    passed: set[tuple[str, str]] = set()
    for index in range(len(records) - 1, max(-1, len(records) - 1 - APPROVALS_SEEN), -1):
        record = records[index]
        key = (str(record.get("tool", "")), str(record.get("arguments", "")))
        if record.get("error") != "approval_required":
            passed.add(key)
        elif key not in passed:
            return True
    return False


def went_on(pin: Pin) -> str:
    """The ID of the plans notice that carried a run past an answer at plan state
    ``pin``: the run's events write it as the notice that the run went on."""
    digest = hashlib.sha256(json.dumps(pin, separators=(",", ":")).encode()).hexdigest()
    return f"plan-open-{digest[:16]}"


class Plans(TurnHook):
    """The session plan in a run: the plan itself, in a notice before the turn, when
    someone other than this run changed it or the run has not seen it, whose delivery
    reads it; and a veto on a closing answer while such a change is unread and the plan
    has open steps. The veto holds the answer once, with the plan in its notice, and takes
    the next closing answer; with no turn to give, the answer stands. A finished plan,
    or one whose steps are all done, blocked or skipped, holds no answer back (lab 41,
    B2).

    An answer with no tool call while the plan is active and has steps that can still be
    worked does not end the run: it goes to the user as a message, and the run takes its
    next turn with the plan in a notice that names the next steps (``goes_on``). Not while
    a question or a permission request waits on the user, nor with no turn left, and once
    per plan state, shared with the automatic continuation of an answered root
    (``continuity.auto_continuation``): an answer at a plan state that has had its
    continuation has its closing, the final review among it."""

    name = "plans"
    veto = True

    def __init__(self, tools: PlanTools) -> None:
        self.tools = tools
        self.retried = False
        """Whether this run's answer was held once already."""
        self.carried_held = False
        """Whether this run's answer was held once already for steps its abandoned plan
        carried into a plan never made."""

    async def notices(self, point: Point, run: RunView) -> Sequence[Notice]:
        return await self._state() if point == "turn" else ()

    async def model_returned(self, run: RunView) -> None:
        await self.tools.model_delivered()

    async def goes_on(self, run: RunView, answer: str) -> Sequence[Notice]:
        # Before ``model_returned``: the plan this model call's notices showed is read now.
        await self.tools.model_delivered()
        self.tools.offer = None
        if run.turns_left <= 0 or run.halted is not None or approval_open(run.tool_records):
            return ()
        found = await self.tools.going_on()
        if found is None or found.pin is None:
            return ()
        return (Notice(self.name, (went_on(found.pin),), PLANS_WENT_ON.text, found.payload),)

    async def went_on(self, run: RunView, notices: Sequence[Notice]) -> bool:
        if run.turns_left <= 0 or run.halted is not None:
            self.tools.offer = None
            return False
        return await self.tools.went_on()

    def summary(self) -> object | None:
        continued = self.tools.continued
        if not continued:
            return None
        return {
            "went_on": len(continued),
            "states": [list(pin) for pin in continued[:MAX_CONTINUED]],
        }

    async def gate(self, effect: Effect) -> Refusal | None:
        try:
            await self.tools.check_dispatch(effect)
        except DocumentError as error:
            return Refusal(error.kind, error.message)
        return None

    async def closing(self, run: RunView, answer: str | None) -> Closing:
        found = await self._state()
        if run.halted is None and (carried := await self.tools.carried_left()):
            # The plan was abandoned carrying steps into a plan never made: the answer is
            # held once, and the answer after it gives them up, the agent having been told
            # (PD-10, the final re-check of K4). An answer on the last turn, unheld, and a
            # halted run leave them carried, as a crash does: the next main run's answer
            # is held for them.
            if self.carried_held:
                await self.tools.give_up_carried()
            elif run.turns_left > 0:
                self.carried_held = True
                shown = found or await self._state(force=True)
                plan = cast(dict[str, Any], shown[0].payload) if shown else {}
                state = {**plan, "carried_steps": carried, "answer_held": CARRIED_HELD}
                held = Notice(self.name, (), PLANS_HELD.text, state)
                return Closing("retry", (held,), stopped=PLAN_CARRIED)
        if not (self.tools.requires_read or self.tools.held):
            return Closing("accept", found)
        steps = await self.tools.open_steps()
        if steps is not None and not steps[1]:
            return Closing("accept", found)
        if self.retried or run.turns_left <= 0 or run.halted is not None:
            # Held once already, or no turn to give (a turn limit, a report round, a
            # halt): the answer stands rather than be lost.
            return Closing("accept", found)
        # The notice shows the plan even if an earlier one showed this state.
        shown = found or await self._state(force=True)
        if not shown:
            return Closing("accept")
        self.retried = True
        state = {**cast(dict[str, Any], shown[0].payload), "answer_held": ANSWER_HELD}
        held = Notice(self.name, (), PLANS_HELD.text, state)
        return Closing("retry", (held,), stopped=PLAN_UNREAD)

    async def _state(self, *, force: bool = False) -> tuple[Notice, ...]:
        found = await self.tools.safe_point(force=force)
        if found is None:
            return ()
        if found.pin is not None:
            self.tools.pending_read = found.pin  # its delivery reads the plan
        return (Notice(self.name, (), PLANS.text, found.payload),)
