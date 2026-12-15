# SPDX-License-Identifier: MIT
"""What the owners of connector sandboxes take from the managed records
(docs/specs/managed-connectors-and-skills.md, MC-25 to MC-28): each connector project and
the servers assigned to it that the records let an owner compile, with each server's URL,
credential headers and provider, and the records' revision. Control answers it (``GET
/managed/connectors``) to the Kubernetes runtime manager on its manager listener, and to
the host launcher on its own listener; no value of a credential is in it.

What an owner leaves out of a project's connector it reports with the project's
registration, by reason (``Reason``, MC-15), and control shows it in its status. A server
awaiting its classification (``LISTED``) is the one reason whose server the connector
holds, for listings only (MC-31).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Annotated, Final, Literal

from pydantic import AfterValidator, Field, StringConstraints, model_validator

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
    "provider_not_attached",
    "invalid_record",
    "awaiting_classification",
    "not_in_policy",
]
"""Why a server assigned to a connector project is not served there (MC-15):
``awaiting_policy``, its policy revision in force does not declare it, names it at another
URL, or binds its headers to another provider than the server's; ``awaiting_ceiling``, the
pool ceiling does not admit it or its host; ``refused_floor``, its host is on the floor;
``awaiting_credential`` and ``awaiting_connection``, the records' own (no credential
applied, an ``oauth`` server not connected); ``awaiting_slot``, the project waits for a
connector's place (MC-28); ``provider_not_attached``, its provider is not one the owner's
configuration lets it attach; ``invalid_record``, its stored record cannot be read as one,
and control holds it back; ``awaiting_classification``, its policy, the floor and the
ceiling admit it but its policy classifies it ``accepted`` and no classification of the
project's is in force (MC-31): its connector holds it for listings only, so the owner
registers it among the servers too, and runs are not offered it; ``not_in_policy``,
anything else that leaves it out, such as a policy that admits none of its tools."""

LISTED: Final[Reason] = "awaiting_classification"
"""The reason of a server a project's connector holds for listings only (MC-31): its
registration names it among the servers and among those left out, and no run is offered
it."""

# The one place of the names a managed server and its credential take: the records, the
# launcher's and the site's configurations, which become records, and the policy's own
# patterns (``policy.model``) agree with these (MC-16).
SERVER_NAME: Final = r"[a-z0-9](?:[a-z0-9-]{0,54}[a-z0-9])?"
"""A managed server's name: a policy server name short enough that ``ss-mcp-<name>`` is a
provider's."""
PROVIDER_NAME: Final = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
"""A provider's name, as the policy's placeholders name it; and a server behind a portal."""
HEADER_NAME: Final = r"[A-Za-z0-9-]{1,128}"
"""A credential header's name, as the policy's ``headers`` take it."""
PROVIDER_KEY: Final = r"[A-Z][A-Z0-9_]{0,127}"
"""A provider's key, as the policy's placeholders name it (``${provider:NAME.KEY}``)."""

ServerName = Annotated[str, StringConstraints(pattern=rf"^{SERVER_NAME}$")]
ProviderName = Annotated[str, StringConstraints(pattern=rf"^{PROVIDER_NAME}$")]
HeaderName = Annotated[str, StringConstraints(pattern=rf"^{HEADER_NAME}$")]
ProviderKey = Annotated[str, StringConstraints(pattern=rf"^{PROVIDER_KEY}$")]


def listed_apart(servers: Collection[str], left_out: Mapping[str, str]) -> None:
    """Refuse a registration's servers and those left out that disagree: a server may be
    in both only awaiting its classification (``LISTED``), held for listings only, and a
    server awaiting its classification is always held. Raises ValueError."""
    both = set(servers) & set(left_out)
    held = {server for server, reason in left_out.items() if reason == LISTED}
    if both != held:
        raise ValueError(
            "a server both served and left out is one awaiting its classification, which "
            "its connector holds for listings only"
        )


def distinct_headers[T: Mapping[str, str]](headers: T) -> T:
    """``headers``, refused when two names differ only in case: HTTP takes them as one, so
    a check that compared them one way and a client that sent them another would
    disagree."""
    if len({name.lower() for name in headers}) != len(headers):
        raise ValueError("two credential headers differ only in case")
    return headers


class ConnectorServer(Contract):
    """A managed server as an owner compiles it: its URL (None for the project policy's),
    each credential header with the provider key it takes, and its adopted provider (None:
    ``ss-mcp-<name>``, or one the owner's own configuration names)."""

    url: Annotated[str, StringConstraints(pattern=r"^https?://[\x21-\x7e]{1,2040}$")] | None = None
    headers: Annotated[
        dict[HeaderName, ProviderKey], AfterValidator(distinct_headers), Field(max_length=16)
    ] = Field(default_factory=dict[str, str])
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
