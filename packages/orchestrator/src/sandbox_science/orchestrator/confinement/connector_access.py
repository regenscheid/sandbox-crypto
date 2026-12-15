# SPDX-License-Identifier: MIT
"""The deployment's connectors for runs of every project, each through its own project's
connector sandbox (docs/specs/connector-sandboxes.md, CS-13, CS-21 to CS-23), as the
managed records give them (docs/specs/managed-connectors-and-skills.md, MC-26).

The connector projects, their servers and what the index says of them are read from the
managed records at each run's start (``ManagedSource``), never from control's settings. A
run of a project whose connector the owner registered with servers is offered those the
records still assign to it, its requests relayed to that project's connector alone
(``ConnectorMcpClient``), their tools' classes taken for that project; it waits once for
that connector before it lists them (CS-34), and a held call whose retry names a later
request has the worker withdraw the one it waited on (CS-37). A project the records make
no connector project, or assign no server, gets no connector, and its runs are told so
(``withheld``), as are those of one whose policy leaves every server out (registered with
none), that waits for a connector's place (``awaiting_slot``, MC-28), or whose servers
await an admin's classification, which its connector holds for listings only and runs are
not offered (``awaiting_classification``, MC-31). A project whose
registration is missing or cannot be read, as when its owner's first start of it failed
before its token was registered, or its owner fenced it, is one whose connector is down
(CS-34): its runs are offered the servers the records assign to it, which wait for its
connector, are ``connector_unavailable`` meanwhile, and are listed once it connects.
"""

from __future__ import annotations

import logging
import math
import sqlite3
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Final

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.managed_connectors import LISTED
from sandbox_science.orchestrator.connectors import ToolClassSource
from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.harness import McpOffer
from sandbox_science.orchestrator.managed.connectors import View, view

from .connector_calls import ConnectorMcpClient
from .connector_hub import ConnectorHub

if TYPE_CHECKING:
    from .host import HostLoops

NOT_CONFIGURED: Final = {"offered": False, "reason": "not_configured"}
"""What a run's ``started`` event and record say when no server is named for its project."""
LEFT_OUT: Final = {"offered": False, "reason": "policy"}
"""What they say when its project's policy, the floor or the ceiling leaves every server
out (CS-22)."""
AWAITING_SLOT: Final = {"offered": False, "reason": "awaiting_slot"}
"""What they say when its project's connector waits for a place (MC-28)."""
AWAITING_CLASSIFICATION: Final = {"offered": False, "reason": LISTED}
"""What they say when a server of its project awaits its classification, which its
connector holds for listings only, and no other is served (MC-31)."""
UNREAD: Final = {"offered": False, "reason": "records_unread"}
"""What they say while control has not read the managed records since its start: no run
is offered a connector it cannot tell is still the project's."""
FRESH: Final = 1.0
"""Seconds a read of the managed records answers for: a run's start reads them several
times."""

_log = logging.getLogger(__name__)


class ManagedSource:
    """The managed connectors in control's store (``managed.connectors.view``), read again
    at most every ``fresh`` seconds; a read that fails keeps the last one. Before the first
    good read it answers None, never an empty set, which the owners would take as every
    connector project gone: the routes answer 503 and runs are offered nothing."""

    def __init__(
        self,
        control: ControlStore,
        deployment: Collection[str],
        *,
        fresh: float = FRESH,
        clock: Clock = SYSTEM_CLOCK,
    ) -> None:
        self.control, self.deployment = control, frozenset(deployment)
        self.fresh, self.clock = fresh, clock
        self._view: View | None = None
        self._at = -math.inf
        self._failing: str | None = None

    def __call__(self) -> View | None:
        if self.clock.monotonic() - self._at < self.fresh:
            return self._view
        try:
            found = view(self.control, self.deployment)
        except (ControlError, sqlite3.Error, ValueError) as exc:
            # A read that fails as a whole keeps the last: an empty answer would retire every
            # connector, unasked. One record that no longer reads is the view's to hold back.
            why = str(exc)[:200]
            if why != self._failing:
                stands = "the last read stands" if self._view is not None else "none is given"
                _log.error("the managed connectors cannot be read, %s: %s", stands, why)
            self._failing = why
            return self._view
        if found.invalid and found.invalid != (self._view.invalid if self._view else ()):
            _log.error(
                "the managed records hold records that no longer read as their kind, held "
                "back alone (managed show, then disable or remove, repairs them): %s",
                ", ".join(found.invalid),
            )
        last = self._view.outside if self._view is not None else ()
        if found.outside != last and found.outside:
            _log.warning(
                "the managed records name connector projects that are not the deployment's, "
                "left out (MC-27): %s",
                ", ".join(found.outside),
            )
        self._view, self._at, self._failing = found, self.clock.monotonic(), None
        return found


@dataclass(frozen=True)
class ConnectorAccess:
    """The harness's connectors on connector sandboxes (``harness.McpReach``)."""

    loops: HostLoops
    hub: ConnectorHub
    managed: Callable[[], View | None]
    """The managed connectors now (``ManagedSource``); None before control read them."""
    classes: Callable[[str], ToolClassSource] | None = None
    """Each project's source of its listed tools' classes (DA-7), on the trusted side."""

    @property
    def servers(self) -> tuple[str, ...]:
        """The deployment's servers, of which each project is offered those it gets."""
        found = self.managed()
        return tuple(sorted(found.servers)) if found is not None else ()

    @property
    def about(self) -> Mapping[str, str]:
        found = self.managed()
        return found.about if found is not None else {}

    @property
    def shown(self) -> tuple[str, ...] | None:
        found = self.managed()
        return found.shown if found is not None else None

    def served(self, project: str) -> tuple[str, ...] | None:
        """The servers a run of ``project`` is offered, or None when it gets none: those the
        records give its owner, narrowed to the ones its registration names, if it has one."""
        found = self.managed()
        if found is None or project not in self.hub.projects:
            return None
        named = found.served.projects.get(project)
        if named is None:
            return None
        registration = self.hub.registration(project)
        if registration is not None:
            # One its connector holds for listings only is not offered (MC-31).
            named = tuple(server for server in named if server in registration.served)
        else:
            # Not registered: its connector is down, not left out, and its own servers wait
            # for it (CS-34), but for any its last registration, or control's observations of
            # one before a restart, held for listings only (MC-31).
            listed = self.hub.listed(project) | found.listed.get(project, frozenset[str]())
            named = tuple(server for server in named if server not in listed)
        return named or None

    def offer(self, project: str) -> McpOffer | None:
        servers = self.served(project)
        if servers is None:
            return None
        classes = self.classes(project) if self.classes is not None else None
        return McpOffer(
            ConnectorMcpClient(self.loops, project),
            servers,
            classes,
            ready=partial(self.hub.connected, project),
            available=partial(self.hub.available, project),
            supersedes=True,
        )

    def withheld(self, project: str) -> dict[str, object] | None:
        if self.served(project) is not None:
            return None
        if self.managed() is None:
            return dict(UNREAD)
        if self._unnamed(project):
            return dict(NOT_CONFIGURED)
        if self._waiting(project):
            return dict(AWAITING_SLOT)
        return dict(AWAITING_CLASSIFICATION if self._listed(project) else LEFT_OUT)

    def why(self, project: str) -> str:
        if self.managed() is None:
            return "control has not read the managed records since its start"
        if self._unnamed(project):
            return f"no connector server is named for project {project}"
        if self._waiting(project):
            return f"project {project}'s connector waits for a place (awaiting_slot)"
        if self._listed(project):
            return (
                f"project {project}'s connector servers await an admin's acceptance of their "
                "classification (awaiting_classification), or its policy leaves them out"
            )
        return f"project {project}'s policy leaves every connector server out"

    def _unnamed(self, project: str) -> bool:
        """Whether the records assign ``project``'s connector no server its owner is given."""
        found = self.managed()
        named = found.served.projects.get(project) if found is not None else None
        return project not in self.hub.projects or not named

    def _reasons(self, project: str) -> set[str]:
        registration = self.hub.registration(project) if project in self.hub.projects else None
        return set(registration.left_out.values()) if registration is not None else set[str]()

    def _waiting(self, project: str) -> bool:
        return self._reasons(project) == {"awaiting_slot"}

    def _listed(self, project: str) -> bool:
        if LISTED in self._reasons(project):
            return True
        found = self.managed()
        down = project in self.hub.projects and self.hub.registration(project) is None
        known = found.listed.get(project, frozenset[str]()) if found is not None else None
        return down and bool(self.hub.listed(project) | (known or frozenset[str]()))
