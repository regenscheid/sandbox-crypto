# SPDX-License-Identifier: MIT
"""Trusted recovery bookkeeping; the configured runtime selects ready branches."""

from __future__ import annotations

import asyncio
import dataclasses
from contextlib import AsyncExitStack, suppress
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import TypeAdapter

from sandbox_science.contracts import ErrorKind, new_id, write_area
from sandbox_science.contracts.context import ExecutionAuthority, WriteArea
from sandbox_science.contracts.environments import EnvironmentState
from sandbox_science.contracts.recovery import RecoveryFence
from sandbox_science.orchestrator.aio import threaded
from sandbox_science.orchestrator.chat import session_lease
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.control.errors import CONFLICT, NOT_FOUND
from sandbox_science.orchestrator.delegation.environments import continue_in
from sandbox_science.orchestrator.delegation.records import Delegation, DelegationRecords
from sandbox_science.orchestrator.environment_claim import environment_claim
from sandbox_science.orchestrator.harness import (
    Admitted,
    ClaimWatch,
    RunRequest,
    tier_in_effect,
)
from sandbox_science.orchestrator.ledger import Ledger
from sandbox_science.orchestrator.projects import run_id_of, run_name
from sandbox_science.orchestrator.run_inputs import RunInputs
from sandbox_science.orchestrator.worker_client import WorkerAPIError

from .auto_recovery import mark_transient
from .blueprints import Blueprints
from .child_settlement import ChildSettlement
from .effort import apply_resume_effort
from .holds import UNRESUMABLE, UnresumableError
from .kernels import KernelJournal
from .outage import unavailable_reason
from .plans import Plans
from .reconcile import Reconciler
from .records import NOT_QUEUED, Ownership, Work, WorkRecords
from .transient import REASON_PREFIX, classify, unavailable

if TYPE_CHECKING:
    from sandbox_science.contracts import ExecutionContext
    from sandbox_science.orchestrator.harness import Harness, RunSink

_WRITE_AREA: TypeAdapter[str] = TypeAdapter(WriteArea)

POLICY_CHANGED = (
    "the project's policy changed since this work began; Resume to continue under the "
    "current policy"
)
"""Why an automatic Resume does not run work begun under an earlier policy (RC-2)."""


class Recovery:
    """One explicit Resume holds one session lease until all selected branches settle.

    Work resumes under the project's current policy (RC-13). When that policy is not the
    one the work began under, only the user's own Resume takes it, and says so; an
    automatic Resume is refused with the reason, so recovery never widens authority
    unasked (RC-2). The environment is brought to the policy before it is claimed, and
    the claim follows a later change of the project's policy, as a run's does.
    """

    def __init__(self, harness: Harness, project: str, session: str, request: str) -> None:
        if harness.stores is None:
            raise ValueError("Resume requires durable stores")
        self.harness, self.stores = harness, harness.stores
        self.project, self.session, self.request = project, session, request
        self.records = WorkRecords(self.stores.projects.control)
        self.plans = Plans(self.stores.projects.control, project, session, request)
        self.root: str | None = None
        self.epoch: int | None = None
        self.started_at = datetime.now(UTC)
        self.run_name = run_name(self.started_at, new_id("run"))
        self.started = False
        self.active: dict[str, asyncio.Task[object]] = {}
        self._delegation_lock = asyncio.Lock()
        self.changed = asyncio.Condition()
        self.wake = asyncio.Event()
        self.stop: asyncio.Event | None = None
        self.sink: RunSink | None = None
        self.policy: str | None = None
        """The policy revision this Resume took in place of the work's, when it changed."""

    async def run(self, sink: RunSink, stop: asyncio.Event) -> bool:
        """No branch/model scheduling here: resume_next/resume_branch drive this holder."""
        self.sink, self.stop = sink, stop
        started, name = self.started_at, self.run_name
        queued = await threaded(self.records.queued)
        root = next(
            (r for p, s, q, r in queued if (p, s, q) == (self.project, self.session, self.request)),
            None,
        )
        if root is None:
            return False
        try:
            blueprint = await threaded(
                Blueprints(self.stores.projects.control).get, self.project, self.session, root
            )
        except ControlError as exc:
            await threaded(
                self.records.reject_queued, self.project, self.session, self.request, str(exc)
            )
            if exc.kind == NOT_FOUND:
                # No later Resume finds the blueprint either: what the tree's runs were
                # offered is the user's to send again or discard (RS-12). A store that
                # was busy or away is no such refusal: the next Resume reads it again.
                await threaded(
                    self.records.block, self.project, self.session, root, f"{UNRESUMABLE}: {exc}"
                )
            return True
        began = blueprint.context.policy_revision
        project = None if began is None else await threaded(self.stores.projects.get, self.project)
        if project is not None and project.policy != began:
            source = await threaded(
                self.records.resume_source, self.project, self.session, self.request
            )
            if source == "automatic":
                await threaded(
                    self.records.reject_queued,
                    self.project,
                    self.session,
                    self.request,
                    POLICY_CHANGED,
                )
                return True
            self.policy = project.policy
            sink.note(
                f"resuming under the project's current policy {project.policy}; "
                f"this work began under {began}"
            )
        if project is not None:
            await self._revise_environment(blueprint.context.environment_id, project.policy)
        error: str | None = None
        async with (
            session_lease(self.stores.runs, blueprint.context, name, clock=self.harness.clock),
            AsyncExitStack() as resources,
        ):
            try:
                self.root, self.epoch = await threaded(
                    self.records.claim, self.project, self.session, self.request, lease_run=name
                )
            except ControlError as exc:
                if exc.message.startswith(("automatic Resume invalidated", NOT_QUEUED)):
                    # A new USER action won the claim race, such as a Stop that blocked
                    # the request (D100, 2026-12-15). The durable request is blocked
                    # already; this is not a failed research run and must not delay
                    # that user's queued correction.
                    return False
                raise
            try:
                await self.harness.client.fence(
                    RecoveryFence(
                        project_id=self.project, session_id=self.session, epoch=self.epoch
                    )
                )
                owned_context = self._context(blueprint.context).model_copy(
                    update={"authority": ExecutionAuthority(work=root, run=name, epoch=self.epoch)}
                )
                # Claims deliberately cannot wake a suspended VM. Prepare the existing
                # environment first, as ordinary admission does before retaining it.
                await self.harness.client.capabilities(owned_context.environment_id)
                # A claim the worker ended is the Resume's interruption, not a transient
                # loss; a worker away past the window is (``ClaimWatch``).
                watch = ClaimWatch(self.stores, owned_context, name, stop, note=sink.note)
                await resources.enter_async_context(
                    environment_claim(
                        self.harness.client,
                        owned_context,
                        name,
                        clock=self.harness.clock,
                        outage=watch.outage,
                        lost=watch.lost,
                        follow=self.harness.project_policy(self.project),
                        followed=lambda revision: sink.note(
                            f"the project's policy changed to {revision}; "
                            "the resumed work continues under it"
                        ),
                    )
                )
                with self.plans.authority(self.epoch, name):
                    await ChildSettlement(
                        self.stores.projects.control, Ledger(self.stores.documents)
                    ).drain(self.project, self.session, root=root)
                    await self.harness.release_completed_children(owned_context, root)
                    await threaded(self.plans.prepare, root, run=name, started=started)
                    await threaded(self._reserve_delegations, root)
                self.started = True
                while True:
                    self.wake.clear()
                    if not self.active and not await threaded(self.plans.ready):
                        break
                    await self.wake.wait()
                error = await threaded(self.plans.unfinished)
            except BaseException as exc:
                error = str(exc) or type(exc).__name__
                transient = None if stop.is_set() else classify(exc)
                if transient is not None:
                    # The worker or bridge was lost under this Resume: recorded, so that
                    # automatic recovery retries the tree within its bounds (D100).
                    with suppress(ControlError):
                        await threaded(
                            mark_transient,
                            self.stores.projects.control,
                            self.project,
                            self.session,
                            name,
                            transient,
                            clock=self.harness.clock,
                        )
                with suppress(ControlError), self.plans.authority(self.epoch, name):
                    if stop.is_set():
                        await threaded(self.records.stop, self.project, self.session, root)
                    else:
                        # The cause, unless the process was only cancelled, for the user.
                        detail = None if isinstance(exc, asyncio.CancelledError) else error
                        await threaded(
                            self.records.interrupt, self.project, self.session, root, detail=detail
                        )
                raise
            finally:
                self.started = False
                tasks = tuple(self.active.values())
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                with suppress(ControlError), self.plans.authority(self.epoch, name):
                    await threaded(
                        self.records.complete_request,
                        self.project,
                        self.session,
                        self.request,
                        error=error,
                    )
        return error is not None

    async def _revise_environment(self, environment_id: str, policy: str) -> None:
        """Bring the work's environment to the project's policy before anything is claimed,
        as admission does, so an environment left on another revision cannot refuse the
        claim. Unlike admission, never create one: a missing environment fails the claim
        as before, and its loss is reported."""
        try:
            info = await self.harness.client.environment(environment_id)
        except WorkerAPIError as error:
            if error.kind in (ErrorKind.UNSUPPORTED, ErrorKind.NOT_FOUND):
                return
            raise
        if info.state is not EnvironmentState.DELETED and info.policy != policy:
            await self.harness.client.revise_environment(environment_id, policy)

    def _context(self, context: ExecutionContext) -> ExecutionContext:
        """The work's context, under the policy this Resume took if it took another."""
        if self.policy is None:
            return context
        return context.model_copy(update={"policy_revision": self.policy})

    async def next(self) -> tuple[str, ...]:
        if not self.started:
            return ()
        ready = await threaded(self.plans.ready)
        return tuple(work for work in ready if work not in self.active)[
            : max(0, 4 - len(self.active))
        ]

    async def branch(self, work_id: str) -> bool:
        if not self.started or work_id not in await self.next():
            return False
        if work_id in self.active or len(self.active) >= 4:
            return False
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("recovery branch requires an async task")
        self.active[work_id] = task
        try:
            if self.epoch is None:
                raise ControlError(CONFLICT, "Resume has no claimed epoch")
            with self.plans.authority(self.epoch, self.run_name):
                return await self._branch(work_id)
        finally:
            self.active.pop(work_id, None)
            self.wake.set()
            async with self.changed:
                self.changed.notify_all()

    async def _branch(self, work_id: str) -> bool:
        try:
            work = await threaded(self.records.get, self.project, self.session, work_id)
            admitted = await self.prepare(work)
            if self.sink is None:
                raise RuntimeError("Resume has no sink")
            finished = await self.harness.start(
                admitted,
                self.sink,
                stop=self.stop,
                wait_children=lambda: self.wait_children(work_id),
            )
            await self.harness.finalize(finished, error=self.sink.error)
            return True
        except asyncio.CancelledError:
            await threaded(self.records.block, self.project, self.session, work_id, "interrupted")
            raise
        except Exception as exc:
            transient = classify(exc)
            said = unavailable(exc)
            reason = (
                f"{REASON_PREFIX}{transient}: {type(exc).__name__}: {exc}"
                if transient is not None
                # Not retried: the model service cannot be reached (D100, 2026-12-15).
                else unavailable_reason(said)
                if said is not None
                # Refused for good: the next Resume would be refused the same way (RS-12).
                else f"{UNRESUMABLE}: {exc}"
                if isinstance(exc, UnresumableError)
                else f"{type(exc).__name__}: {exc}"
            )
            await threaded(
                self.records.block,
                self.project,
                self.session,
                work_id,
                reason,
            )
            return False

    def _reserve_delegations(self, root: str) -> None:
        """Reserve every mailbox identity, then fence only stale open delegations."""
        after = ""
        while page := self.records.page(self.project, self.session, root, after=after):
            for work in page:
                if work.parent is not None and work.state not in ("completed", "stopped"):
                    try:
                        self._delegation_for(work)
                    except ControlError as exc:
                        if exc.kind != NOT_FOUND:
                            raise
                        # A malformed historical branch is reported when its own
                        # preparation runs. It must not prevent the recovery holder
                        # from releasing already-terminal kernels first.
            after = page[-1].work
        DelegationRecords(self.stores.projects.control, clock=self.harness.clock).abandon(
            self.project, self.session, resume=self.request
        )

    async def wait_children(self, work: str) -> bool:
        """Wait for this continuation's direct children to settle or block.

        The condition belongs to Recovery because its branch tasks, rather than the
        resumed parent's Delegations hook, own those child processes. The boolean says
        whether all direct child work reached a terminal state with evidence available.
        """
        while True:
            children = await threaded(self.plans.children, work)
            progress = await threaded(self.plans.child_progress, work)
            if any(child in self.active for child in children):
                progress = "active"
            if progress != "active":
                return progress == "settled"
            async with self.changed:
                children = await threaded(self.plans.children, work)
                progress = await threaded(self.plans.child_progress, work)
                if any(child in self.active for child in children):
                    progress = "active"
                if progress != "active":
                    return progress == "settled"
                await self.changed.wait()

    def _delegation_for(self, work: Work) -> str | None:
        """Reserve a continuation's parent chain before a leaf can send messages.

        A grandchild's parent needs its delegation identity even while that parent's
        continuation is still waiting.
        The caller serializes this method across sibling branches, and the saved run
        identity lets an interrupted preparation reuse the same record.
        """
        if work.parent is None:
            return None
        control = self.stores.projects.control
        parent_work = self.records.get(self.project, self.session, work.parent)
        if parent_work.parent is not None:
            self._delegation_for(parent_work)
        parent_run = self.plans.get(work.parent).run
        plan = self.plans.get(work.work)
        with control.read() as tx:
            row = tx.sql.execute(
                "SELECT delegation_id,parent,ended FROM delegations WHERE project_id=? "
                "AND session_id=? AND run=?",
                (self.project, self.session, plan.run),
            ).fetchone()
        if row is not None:
            if row[1] != parent_run or row[2] is not None:
                raise ControlError(CONFLICT, "continuation delegation changed or ended")
            return str(row[0])
        blueprint = Blueprints(control).get(self.project, self.session, work.work)
        request = TypeAdapter(RunRequest).validate_python(blueprint.request)
        if request.delegation is None:
            raise ControlError(CONFLICT, "delegated recovery inputs lack original delegation")
        records = DelegationRecords(control)
        original = records.get(self.project, self.session, request.delegation)
        delegation = new_id("dlg")
        records.start(
            self.project,
            self.session,
            Delegation(
                delegation_id=delegation,
                parent=parent_run,
                run=plan.run,
                kind=original.kind,
                brief=original.brief,
                started_at=plan.started,
            ),
        )
        return delegation

    async def prepare(self, work: Work) -> Admitted:
        """Validate original inputs, policy, budget, operations and kernels before dispatch."""
        control = self.stores.projects.control
        blueprint = await threaded(Blueprints(control).get, self.project, self.session, work.work)
        try:
            inputs = await threaded(
                RunInputs(control).get, self.project, self.session, work.current
            )
        except ControlError as exc:
            if exc.kind != NOT_FOUND:
                raise
            request = TypeAdapter(RunRequest).validate_python(blueprint.request)
        else:
            request = TypeAdapter(RunRequest).validate_python(inputs.request)
        project = await threaded(self.stores.projects.get, self.project)
        session = project.sessions.get(self.session)
        if (
            session is None
            or session.closed_at is not None
            or session.environment_id != blueprint.context.environment_id
            or project.policy != self._context(blueprint.context).policy_revision
        ):
            raise ControlError(
                CONFLICT, "recovery configuration changed: session/environment/policy"
            )
        # No local cost or token check here (D102): LiteLLM's budget, or a configured
        # project limit at the model-call journal, refuses the first paid call instead,
        # and a child's tokens are a soft cap it checks in on.
        original = TypeAdapter(RunRequest).validate_python(blueprint.request)
        alias = request.alias or original.alias
        if alias is None:
            raise UnresumableError("recovery configuration lacks the original model alias")
        request = dataclasses.replace(request, alias=alias)
        if request.model_profiles is None:
            request = dataclasses.replace(
                request, model_profiles=self.harness.model_profiles(request, legacy=True)
            )
        if original.model_profiles is None:
            # Legacy work did not store caller settings. Recover adapters from its
            # own archived responses; never infer effort from a provider default.
            with control.read() as tx:
                formats = tx.sql.execute(
                    "SELECT DISTINCT m.alias,m.native_format FROM archive_messages m "
                    "JOIN research_attempts a ON a.project=m.project AND a.session=m.session "
                    "AND a.run=m.run WHERE a.project=? AND a.session=? AND a.work=? "
                    "AND m.role='assistant' AND m.alias IS NOT NULL "
                    "AND m.native_format IS NOT NULL",
                    (self.project, self.session, work.work),
                ).fetchall()
            known = {
                alias: {fmt for named, fmt in formats if named == alias} for alias, _ in formats
            }
            pinned = dict(request.model_profiles or {})
            for role, profile in pinned.items():
                observed = known.get(profile.alias, set())
                if len(observed) > 1:
                    raise UnresumableError("legacy work has ambiguous model adapter history")
                if observed:
                    api = next(iter(observed))
                    api = "chat" if api == "chat_completions" else api
                    pinned[role] = profile.model_copy(update={"api": api})
            request = dataclasses.replace(request, model_profiles=pinned)
        if self.epoch is None:
            raise ControlError(CONFLICT, "recovery epoch is absent")
        request = dataclasses.replace(
            request,
            model_profiles=await threaded(
                apply_resume_effort,
                control,
                self.request,
                work,
                request.model_profiles or {},
                epoch=self.epoch,
                lease_run=self.run_name,
            ),
        )
        if alias != self.harness.role(request).alias:
            raise UnresumableError("model alias changed since the saved attempt")
        await Reconciler(control, self.harness.client, clock=self.harness.clock).work(work)
        plan = await threaded(self.plans.get, work.work)
        owner = Ownership(
            project=self.project,
            session=self.session,
            work=work.work,
            run=work.current,
            epoch=work.epoch,
        )
        capabilities = await self.harness.client.capabilities(blueprint.context.environment_id)
        tier, minimum = (
            tier_in_effect(capabilities.location),
            self.harness.settings.min_isolation_tier,
        )
        if minimum is not None and (tier is None or tier < minimum):
            raise ControlError(CONFLICT, "worker no longer meets the required isolation tier")
        authorized_context = self._context(blueprint.context).model_copy(
            update={"authority": ExecutionAuthority(work=work.work, run=plan.run, epoch=self.epoch)}
        )
        source = await threaded(
            self.records.resume_source, self.project, self.session, self.request
        )
        # Every Resume goes on past a kernel that cannot be rebuilt exactly: the loss is
        # recorded with who accepted it, and the agent recomputes from its history (D100).
        kernel_context = authorized_context
        if work.parent is not None:
            # A delegated work's kernel is held to its write area (DA-20), rebuilt or
            # restarted here as when its own cells start it.
            first = blueprint.request.get("delegation")
            if not isinstance(first, str):
                raise ControlError(CONFLICT, "delegated recovery inputs lack original delegation")
            kernel_context = authorized_context.model_copy(
                update={"write_area": _WRITE_AREA.validate_python(write_area(first))}
            )
        await KernelJournal(control, owner, work.kernel).reconcile(
            self.harness.client,
            kernel_context,
            accept_loss=True,
            accepted_by="user" if source == "operator" else "automatic",
        )
        parent = None if work.parent is None else (await threaded(self.plans.get, work.parent)).run
        async with self._delegation_lock:
            delegation = await threaded(self._delegation_for, work)
        run_id = run_id_of(plan.run)
        if run_id is None:
            raise ControlError(CONFLICT, "invalid continuation run identity")
        request = dataclasses.replace(
            request,
            run_id=run_id,
            history=(),
            stop_by=None,
            work=work.work,
            predecessor=plan.predecessor,
            resume_source=source,
            epoch=self.epoch,
            parent=parent,
            delegation=delegation,
            root=self.run_name,
            tokens=original.tokens,
            message_ids=(),
            restates=original.message_ids,
            requests=False,
            operator=False,
        )
        context, session_environment = self._context(blueprint.context), None
        if delegation is not None:
            # Its child environment is placed with this attempt's authority (CE-12).
            own = await self._own_environment(work, request, authorized_context, delegation)
            if own is not None:
                session_environment = context.environment_id
                context = context.model_copy(update={"environment_id": own})
        return Admitted(
            request,
            run_id,
            context,
            tuple(capabilities.languages),
            tuple(capabilities.features),
            True,
            plan.started,
            capabilities.kernel_reason,
            session_environment=session_environment,
        )

    async def _own_environment(
        self, work: Work, request: RunRequest, context: ExecutionContext, delegation: str
    ) -> str | None:
        """Where a delegated continuation works (CE-12): in the child environment its
        work's last delegation had, while it is still ready; in a new one, with its inputs
        copied again, when that one is gone; in the session's when it had none.
        ``context`` carries this attempt's authority, which the worker's fence checks."""
        control = self.stores.projects.control
        records = DelegationRecords(control, clock=self.harness.clock)
        previous = await threaded(records.work_environment, self.project, self.session, work.work)
        if previous is None:
            return None
        original = await threaded(
            records.get, self.project, self.session, request.delegation or delegation
        )
        chosen, replaced = await continue_in(
            self.harness.placement_for(context), previous, delegation, original.brief
        )
        refused = await self.harness.child_tier_refusal(chosen)
        if refused is not None:
            raise ControlError(CONFLICT, refused)
        if replaced is not None:
            self.harness.restarted[chosen] = replaced
        await threaded(records.place, self.project, self.session, delegation, chosen)
        return chosen
