# SPDX-License-Identifier: MIT
"""Bounded automatic agent replacement, preserving the original research sandbox."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from pydantic import Field

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.clock import wait_or_sleep
from sandbox_science.contracts.model import Contract

from . import orchestrator
from .config import LauncherConfig, LauncherError, error_text
from .state import Layout, write_private
from .supervise import StopRequested, Supervisor


class RecoveryState(Contract):
    attempts: int = Field(default=0, ge=0, le=10)
    retry_after: float = Field(default=0, ge=0)
    pending: bool = False
    retryable: bool = False
    """The pending action has so far only reattached the recorded sandbox, which a
    restart may retry; one that may delete or create is never replayed."""
    blocked: bool = False
    error: str | None = Field(default=None, max_length=512)
    waiting: str | None = Field(default=None, max_length=512)
    """What a connector's recovery waits for while it spends no attempt: the worker or the
    gateway to answer, or a policy revision in force for its project (CS-31), for
    ``status``, which reads it from another process."""


def _print(text: str) -> None:
    print(text, flush=True)


class InfrastructureRecovery:
    """Persist each replacement decision before effect, with a ten-attempt bound.

    An interrupted replacement has an unknown outcome and is never silently
    repeated after launcher restart. Explicit launcher startup reconciles its
    recorded VM; this journal remains available for operator diagnosis.

    ``alive`` says whether the runtime its owner holds is running (True), has ended
    (False) or is not held at all (None); ``replace`` is the owner's replacement, which
    leaves no runtime held when it fails; ``stopping`` is set when the owner stops.

    With ``retryable`` each attempt is journaled as one a restart may retry, until the
    owner calls ``irreversible`` before its first effect that a retry could not repeat
    safely (a deletion or a creation); the attempt still counts toward the bound.
    ``say`` writes its lines: the owner's log, as the owner formats it.
    """

    def __init__(
        self,
        path: Path,
        *,
        enabled: bool,
        alive: Callable[[], bool | None],
        replace: Callable[[], Awaitable[None]],
        stopping: asyncio.Event,
        clock: Clock = SYSTEM_CLOCK,
        poll: float = 1,
        steady: float = 60,
        delays: tuple[float, ...] = (2, 4, 8, 16, 32, 60),
        retryable: bool = False,
        say: Callable[[str], None] = _print,
        subject: str = "agent",
        kept: str = "research VM retained",
    ) -> None:
        self.path, self.enabled, self.alive = path, enabled, alive
        self.say = say
        self.subject, self.kept = subject, kept
        """What is replaced, and what its replacement leaves alone, as its lines say."""
        self.retryable = retryable
        self.replacement, self.stopping = replace, stopping
        self.clock, self.poll, self.steady, self.delays = clock, poll, steady, delays
        self.state = RecoveryState()
        if self.path.exists():
            if self.path.stat().st_size > 4096:
                raise LauncherError("infrastructure recovery journal exceeds its byte bound")
            self.state = RecoveryState.model_validate_json(self.path.read_bytes())
            if self.state.pending and self.state.retryable:
                self.save(
                    self.state.model_copy(
                        update={
                            "pending": False,
                            "retryable": False,
                            "error": "a reattach was interrupted; it is retried",
                        }
                    )
                )
            elif self.state.pending:
                self.save(
                    self.state.model_copy(
                        update={
                            "blocked": True,
                            "error": "prior replacement outcome is unknown",
                        }
                    )
                )

    def save(self, state: RecoveryState) -> None:
        self.state = state
        write_private(self.path, state.model_dump_json() + "\n")

    def irreversible(self) -> None:
        """Journal the pending attempt as one a restart must not replay."""
        if self.state.pending and self.state.retryable:
            self.save(self.state.model_copy(update={"retryable": False}))

    async def wait(self) -> None:
        """Return only when a dead agent is eligible for the next audited attempt."""
        # The runtime is never restarted under this wait, only replaced after it
        # returns, so its steady time runs from when it is first seen alive.
        was_alive = False
        healthy_since = self.clock.monotonic()
        while not self.stopping.is_set():
            alive = self.alive()
            if self.enabled and not self.state.blocked:
                if alive:
                    if not was_alive:
                        healthy_since = self.clock.monotonic()
                    if (
                        self.state.attempts
                        and self.clock.monotonic() - healthy_since >= self.steady
                    ):
                        self.save(RecoveryState())
                elif alive is not None or self.state.attempts:
                    if self.clock.now().timestamp() >= self.state.retry_after:
                        return
            was_alive = alive is True
            if await wait_or_sleep(self.clock, self.stopping, self.poll):
                return

    async def replace(self) -> None:
        """Reconcile only the owned agent VM; never issue a research tool call."""
        if not self.enabled or self.state.blocked or self.stopping.is_set():
            return
        attempts = self.state.attempts + 1
        if attempts > 10:
            self.save(self.state.model_copy(update={"blocked": True}))
            self.say(f"automatic {self.subject} replacement stopped after 10 attempts; {self.kept}")
            return
        delay = self.delays[min(attempts, len(self.delays)) - 1]
        self.save(
            RecoveryState(
                attempts=attempts,
                pending=True,
                retryable=self.retryable,
                retry_after=self.clock.now().timestamp() + delay,
            )
        )
        self.say(f"automatic {self.subject} replacement attempt {attempts}/10; {self.kept}")
        error: str | None = None
        try:
            await self.replacement()
        except (LauncherError, OSError, ValueError) as exc:
            error = error_text(exc)
            self.say(f"automatic {self.subject} replacement failed: " + error)
        except StopRequested:
            raise  # the stop of up, not a failure of the attempt
        except Exception as exc:  # whatever else it raised, the attempt is counted, and said
            error = f"{type(exc).__name__}: {exc}"[:512]
            self.say(f"automatic {self.subject} replacement failed: " + error)
        blocked = error is not None and attempts == 10
        self.save(
            RecoveryState(
                attempts=attempts,
                retry_after=self.clock.now().timestamp() + delay,
                blocked=blocked,
                error=error[:512] if error is not None else None,
            )
        )
        if blocked:
            self.say(
                f"automatic {self.subject} replacement stopped after 10 attempts: {error}; "
                f"{self.kept}"
            )


def launcher_recovery(
    config: LauncherConfig, layout: Layout, supervisor: Supervisor, *, clock: Clock = SYSTEM_CLOCK
) -> InfrastructureRecovery:
    """Recovery of the host launcher's ``agent-runtime`` part, journaled in its state."""

    def alive() -> bool | None:
        agent = next((p for p in supervisor.running if p.part.name == "agent-runtime"), None)
        return None if agent is None else agent.process.returncode is None

    async def replace() -> None:
        try:
            await orchestrator.replace(config, layout, supervisor)
        except (LauncherError, OSError, ValueError):
            await supervisor.stop_part("agent-runtime")
            raise

    return InfrastructureRecovery(
        layout.root / "orchestrator" / "infrastructure-recovery.json",
        enabled=bool(config.orchestrator and config.orchestrator.recover_infrastructure),
        alive=alive,
        replace=replace,
        stopping=supervisor.stop_requested,
        clock=clock,
    )
