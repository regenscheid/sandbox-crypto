# SPDX-License-Identifier: MIT
"""A delegated run's plan fence (plans-and-delegation spec, PD-34; question 15).

A delegated run gets no plan tools, so it cannot read the plan again as its parent can.
The fence gates outward effects only (D99): its calls that may act beyond the session are
refused while the session's plan is a draft, once the user has changed the plan since
the run started, or once the session was closed or opened again. Calls whose effects stay
in the session (computation, session files, installs through the package cache;
``effects.SESSION_TOOLS``) go on under a draft or an edited plan, which the workspace
shows instead; they are refused only once the session was closed or opened again. A
task's progress on its track is recorded under the grant its track holds now (PD-9): a
revision that leaves its track a step it had grants it again at the new version
(``TrackGrant``), and the fence tells the run so before its next model call, with its
track's steps as they now are; only a track the plan no longer holds refuses progress,
and the run is told why. The first refusal is kept, and the delegation's outcome reports
it, so the parent learns why the run stopped.

Connector tools are judged by the class the host gives each listed tool from the
project's classification in force (D96, D99; delegated agents spec DA-7), asked again before
each call, so a revision accepted during the run applies. A ``read`` stays in the session
and passes as computation does. Another class is outward, and so is a tool with none (a
drifted, unpinned or unclassified one). Under a draft or user-edited plan, an outward call
still goes out when every call of the tool asks a person first: it is held, and the user
decides it from a card attributed to the child (DA-9). One the policy would let through
unasked, one a grant in force would answer with no card, or one with no class, is refused,
since nobody would see it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Final, Protocol

from sandbox_science.contracts import ExecutionContext
from sandbox_science.orchestrator.aio import threaded
from sandbox_science.orchestrator.delegation.effects import reach
from sandbox_science.orchestrator.delegation.tracks import TrackGrant, track_lines
from sandbox_science.orchestrator.documents.errors import CONFLICT, POLICY_DENIED
from sandbox_science.orchestrator.hooks import Effect, Notice, Point, Refusal, RunView, TurnHook
from sandbox_science.orchestrator.notices import TRACK
from sandbox_science.orchestrator.projects import ProjectStore, SessionSnapshot
from sandbox_science.orchestrator.session_plans import (
    PlanAuthority,
    PlanRef,
    PlanScope,
    SessionPlans,
)

PAGES: Final = 8
"""Pages of plan events a check reads, 16 each; past them the fence holds."""
MAX_REASON: Final = 300
"""The characters of a revision's reason a track notice shows."""


class ListedTool(Protocol):
    """What the fence reads of a connector tool, as the run's connectors list it."""

    @property
    def effect_class(self) -> str | None: ...

    @property
    def escalates(self) -> bool: ...


ConnectorLookup = Callable[[str], Awaitable[ListedTool | None]]
"""A run's connector tool by name with its class as the host takes it now
(``Connectors.classed``), or None for a tool that is not a connector's."""


class ChildFence(TurnHook):
    """Refuses a delegated run's effects that the session's plan does not allow."""

    name = "fence"

    def __init__(
        self,
        plans: SessionPlans,
        projects: ProjectStore,
        context: ExecutionContext,
        *,
        run_id: str,
        grant: TrackGrant | None = None,
        connectors: ConnectorLookup | None = None,
    ) -> None:
        """Reads the session and its plan as the run starts; call it in a thread.
        ``grant`` is a task's grant on its track, which its progress needs, and
        ``connectors`` finds the run's connector tools by name."""
        self.plans, self.projects, self.context = plans, projects, context
        scope = PlanScope(project_id=context.project_id, session_id=context.session_id)
        # It only reads: agent attribution without a grant is the main role's.
        self.authority = PlanAuthority(scope=scope, role="main", run_id=run_id)
        self.session: SessionSnapshot = projects.session_snapshot(
            context.project_id, context.session_id
        )
        summary = plans.summary(self.authority)
        self.seen = summary.event_cursor if summary is not None else 0
        """The plan events read so far, none of them the user's."""
        self.refused: str | None = None
        """Why the fence first refused a call, if it did."""
        self.grant = grant
        self.told: PlanRef | str | None = grant.granted if grant is not None else None
        """The grant the run was last told of, the one it started under at first, or why
        its track takes no progress."""
        self.shown: PlanRef | None = self.told if isinstance(self.told, PlanRef) else None
        """The last grant the run was told of, which the next one's changes are since."""
        self.connectors = connectors

    async def gate(self, effect: Effect) -> Refusal | None:
        """A call of an unnamed tool: an ``effect`` is taken to act outward."""
        return await self.gate_call("", effect)

    async def gate_call(self, tool: str, effect: Effect) -> Refusal | None:
        if effect in ("read", "cancel", "proposal"):
            return None
        if effect == "plan":
            if self.grant is None:
                return None
            refusal = await threaded(self._progress)
        elif (listed := await self._connector(tool)) is not None:
            # A read stays in the session; a call held for the user is the user's to
            # decide, whatever the plan (D99).
            unfenced = listed.effect_class == "read" or listed.escalates
            refusal = await threaded(self._held if unfenced else self._check)
        elif reach(tool) == "session":
            refusal = await threaded(self._held)
        else:
            refusal = await threaded(self._check)
        if refusal is not None and self.refused is None:
            self.refused = refusal.message
        return refusal

    async def _connector(self, tool: str) -> ListedTool | None:
        return await self.connectors(tool) if self.connectors is not None and tool else None

    def summary(self) -> object | None:
        return None if self.refused is None else {"refused": self.refused}

    def _progress(self) -> Refusal | None:
        """A task's progress on its track needs a grant that stands (``TrackGrant``):
        refused only once the plan no longer holds the track."""
        if self.grant is None:
            return None
        found = self.grant.standing()
        if isinstance(found, str):
            return Refusal(
                CONFLICT,
                f"plan_changed: {found}, so your track takes no progress any more; say so "
                "in your result",
            )
        return None

    async def notices(self, point: Point, run: RunView) -> Sequence[Notice]:
        """Before a task's next model call, once a revision of the plan changed its grant:
        its track granted again at the plan's current version, with its steps as they now
        are, or why the track takes no progress any more (PD-9)."""
        if point != "turn" or self.grant is None:
            return ()
        told = await threaded(self._track_notice)
        return () if told is None else (Notice(self.name, (), TRACK.text, told),)

    def _track_notice(self) -> dict[str, object] | None:
        grant = self.grant
        if grant is None:
            return None
        found = grant.standing()
        if found == self.told:
            return None
        self.told = found
        if isinstance(found, str):
            return {
                "track": grant.track,
                "progress": f"none: {found}",
                "next": "Record no progress on your track, and say so in your result.",
            }
        since = self.shown if self.shown is not None else grant.granted
        self.shown = found
        version = grant.plans.version(grant.reader, found)
        reason = " ".join(version.reason.split())
        return {
            "track": grant.track,
            "granted_again_at_version": found.version,
            "revised_because": reason[:MAX_REASON],
            "steps": list(
                track_lines(
                    grant.plans, grant.reader, since, found, grant.track, since="your last grant"
                )
            ),
            "next": "Read them with track_read before you record progress on them.",
        }

    def _held(self) -> Refusal | None:
        """The session is still the one the run started in: closed or opened again, it
        allows the run no effects, inside the session or out."""
        context = self.context
        current = self.projects.session_snapshot(context.project_id, context.session_id)
        if current != self.session:
            return Refusal(
                POLICY_DENIED, "the session was closed or opened again since you started"
            )
        return None

    def _check(self) -> Refusal | None:
        """An outward effect also needs an active plan the user has not changed since."""
        if (held := self._held()) is not None:
            return held
        summary = self.plans.summary(self.authority)
        if summary is None:
            return None
        if summary.status == "draft":
            return Refusal(
                POLICY_DENIED,
                "the session's plan is a draft, which allows no effects outside the session; "
                "computation and the session's files are not affected",
            )
        for _ in range(PAGES):
            if self.seen >= summary.event_cursor:
                return None
            page = self.plans.events(
                self.authority, after=self.seen, target=summary.event_cursor, limit=16
            )
            if any(event.author.role == "user" for event in page.items):
                return Refusal(
                    CONFLICT,
                    "plan_changed: the user changed the session's plan since you started; "
                    "you make no new effects outside the session",
                )
            self.seen = page.after
            if not page.more:
                return None
        return Refusal(CONFLICT, "plan_changed: the plan changed more than this run can read")
