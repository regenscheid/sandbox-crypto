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

from collections.abc import Mapping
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
and control holds it back; ``not_in_policy``, anything else that leaves it out, such as a
policy that admits none of its tools."""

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

RESERVED_KEYS: Final = frozenset(
    {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TZ", "TMPDIR", "TEMP", "TMP", "IFS",
     "ENV", "PS4", "PWD", "CDPATH", "LANG", "LANGUAGE", "NO_PROXY", "ALL_PROXY", "HOSTALIASES",
     "RES_OPTIONS", "LOCALDOMAIN", "LOCPATH", "NLSPATH", "GCONV_PATH", "GODEBUG",
     "SSLKEYLOGFILE", "MALLOC_CONF"}
)  # fmt: skip
RESERVED_KEY_PREFIXES: Final = (
    "LD_", "DYLD_", "PYTHON", "OPENSHELL", "SSL_", "OPENSSL_", "NSS_", "RUST_", "CARGO_",
    "GLIBC_", "MALLOC_", "MIMALLOC_", "JEMALLOC_", "TCMALLOC_", "LC_", "XDG_", "KUBE", "HTTP_",
    "HTTPS_", "FTP_", "GRPC_", "CURL_", "GIT_", "BASH_", "OTEL_", "TOKIO_", "SYSTEMD_", "DBUS_",
)  # fmt: skip
"""Provider keys no record takes: the registrar gives each value to ``openshell provider
create`` or ``update`` as a variable of its key's name, and these are variables that change
how a program runs, where it connects or what it writes (``LD_PRELOAD``, ``SSLKEYLOGFILE``,
``HTTPS_PROXY``, ``RUST_LOG``, ``OTEL_EXPORTER_OTLP_ENDPOINT``). A denylist: the registrar
also refuses a key that names a variable of its own environment."""


def reserved_key(key: str) -> bool:
    """Whether ``key`` names a variable that changes how a program runs."""
    return key in RESERVED_KEYS or key.startswith(RESERVED_KEY_PREFIXES)


def _unreserved(key: str) -> str:
    if reserved_key(key):
        raise ValueError(
            "a provider key may not name a variable that changes how a program runs, such as "
            "LD_*, PATH, HTTPS_PROXY or SSLKEYLOGFILE"
        )
    return key


ServerName = Annotated[str, StringConstraints(pattern=rf"^{SERVER_NAME}$")]
ProviderName = Annotated[str, StringConstraints(pattern=rf"^{PROVIDER_NAME}$")]
HeaderName = Annotated[str, StringConstraints(pattern=rf"^{HEADER_NAME}$")]
ProviderKey = Annotated[
    str, StringConstraints(pattern=rf"^{PROVIDER_KEY}$"), AfterValidator(_unreserved)
]
Scheme = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9-]{0,31}$")]
"""A bearer server's scheme, such as ``Bearer``, which its client sends before the
placeholder (MC-24)."""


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
    scheme: Scheme | None = None
    """A bearer server's scheme, sent as ``<scheme> <placeholder>`` (MC-24)."""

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
