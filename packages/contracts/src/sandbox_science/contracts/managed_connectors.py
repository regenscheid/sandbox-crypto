# SPDX-License-Identifier: MIT
"""What the owners of connector sandboxes take from the managed records
(docs/specs/managed-connectors-and-skills.md, MC-25 to MC-28): each connector project and
the servers assigned to it that the records let an owner compile, with each server's URL,
credential headers and provider, and the records' revision. Control answers it (``GET
/managed/connectors``) to the Kubernetes runtime manager on its manager listener, and to
the host launcher on its own listener; no value of a credential is in it.

What an owner leaves out of a project's connector it reports with the project's
registration, by reason (``Reason``, MC-15), and control shows it in its status.
"""

from __future__ import annotations

from typing import Annotated, Final, Literal

from pydantic import Field, StringConstraints, model_validator

from .model import Contract, Counter, Identifier

MAX_SERVERS: Final = 64
MAX_PROJECTS: Final = 32
"""Connector projects one answer names: the most an operator's ``max`` allows."""

type Reason = Literal[
    "awaiting_policy",
    "awaiting_ceiling",
    "refused_floor",
    "awaiting_credential",
    "awaiting_connection",
    "awaiting_slot",
    "not_in_policy",
]
"""Why a server assigned to a connector project is not served there (MC-15):
``awaiting_policy``, its policy revision in force does not declare it, names it at another
URL, or binds its headers to another provider than the server's; ``awaiting_ceiling``, the
pool ceiling does not admit it or its host; ``refused_floor``, its host is on the floor;
``awaiting_credential`` and ``awaiting_connection``, the records' own (no credential
applied, an ``oauth`` server not connected); ``awaiting_slot``, the project waits for a
connector's place (MC-28); ``not_in_policy``, anything else that leaves it out, such as a
policy that admits none of its tools."""

ServerName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,54}[a-z0-9])?$")]
"""A managed server's name, short enough that ``ss-mcp-<name>`` is a provider's."""
ProviderName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")]


class ConnectorServer(Contract):
    """A managed server as an owner compiles it: its URL (None for the project policy's),
    each credential header with the provider key it takes, and its adopted provider (None:
    ``ss-mcp-<name>``, or one the owner's own configuration names)."""

    url: Annotated[str, StringConstraints(pattern=r"^https?://[\x21-\x7e]{1,2040}$")] | None = None
    headers: dict[
        Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]{1,128}$")],
        Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{0,127}$")],
    ] = Field(default_factory=dict[str, str], max_length=16)
    provider: ProviderName | None = None

    def providers(self, name: str, configured: tuple[str, ...]) -> frozenset[str]:
        """The providers a project's policy may bind this server's headers to (MC-13): its
        own, adopted, or else ``ss-mcp-<name>`` or one the owner's configuration names."""
        if self.provider is not None:
            return frozenset((self.provider,))
        return frozenset((f"ss-mcp-{name}", *configured))


class ManagedConnectors(Contract):
    """``GET /managed/connectors``: the connector projects, each with the servers assigned
    to it that an owner may compile, and those servers; ``revision`` is the latest managed
    event's, which the owners say they followed."""

    revision: Counter
    servers: dict[ServerName, ConnectorServer] = Field(max_length=MAX_SERVERS)
    projects: dict[Identifier, tuple[ServerName, ...]] = Field(max_length=MAX_PROJECTS)

    @model_validator(mode="after")
    def _named(self) -> ManagedConnectors:
        for project, servers in self.projects.items():
            if len(set(servers)) != len(servers) or not set(servers) <= set(self.servers):
                raise ValueError(f"project {project} names each of the servers given once")
        return self
