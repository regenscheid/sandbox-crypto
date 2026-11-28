# SPDX-License-Identifier: MIT
"""The deployment's connectors for runs of every project, each through its own project's
connector sandbox (docs/specs/connector-sandboxes.md, CS-13, CS-21 to CS-23).

A run of a project whose connector the owner registered with servers is offered those
servers, its requests relayed to that project's connector alone (``ConnectorMcpClient``),
their tools' classes taken for that project; it waits once for that connector before it
lists them (CS-34), and a held call whose retry names a later request has the worker
withdraw the one it waited on (CS-37). A project no server is named for, or whose
policy leaves every server out (registered with none), gets no connector, and its runs
are told so (``withheld``). A project whose registration is missing or cannot be read, as
when its owner's first start of it failed before its token was registered, is one whose
connector is down (CS-34): its runs are offered the deployment's servers, which wait for
its connector, are ``connector_unavailable`` meanwhile, and are listed once it connects.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Final

from sandbox_science.orchestrator.connectors import ToolClassSource
from sandbox_science.orchestrator.harness import McpOffer

from .connector_calls import ConnectorMcpClient
from .connector_hub import ConnectorHub

if TYPE_CHECKING:
    from .host import HostLoops

NOT_CONFIGURED: Final = {"offered": False, "reason": "not_configured"}
"""What a run's ``started`` event and record say when no server is named for its project."""
LEFT_OUT: Final = {"offered": False, "reason": "policy"}
"""What they say when its project's policy, the floor or the ceiling leaves every server
out (CS-22)."""


@dataclass(frozen=True)
class ConnectorAccess:
    """The harness's connectors on connector sandboxes (``harness.McpReach``)."""

    loops: HostLoops
    hub: ConnectorHub
    servers: tuple[str, ...]
    """The deployment's servers, of which each project is offered those it gets."""
    about: Mapping[str, str] = field(default_factory=dict[str, str])
    shown: tuple[str, ...] | None = None
    classes: Callable[[str], ToolClassSource] | None = None
    """Each project's source of its listed tools' classes (DA-7), on the trusted side."""

    def served(self, project: str) -> tuple[str, ...] | None:
        """The servers a run of ``project`` is offered, or None when it gets none."""
        if project not in self.hub.projects:
            return None
        registration = self.hub.registration(project)
        if registration is None:
            # Its connector is down, not left out: the servers wait for it (CS-34).
            return self.servers
        return tuple(server for server in self.servers if server in registration.servers) or None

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
        return dict(NOT_CONFIGURED if project not in self.hub.projects else LEFT_OUT)

    def why(self, project: str) -> str:
        if project not in self.hub.projects:
            return f"no connector server is named for project {project}"
        return f"project {project}'s policy leaves every connector server out"
