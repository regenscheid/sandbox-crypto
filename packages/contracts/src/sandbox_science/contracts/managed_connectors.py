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

RESERVED_KEYS: Final = frozenset(
    {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TERMINFO", "TERMINFO_DIRS", "TZ",
     "TZDIR", "TMPDIR", "TEMP", "TMP", "IFS", "ENV", "PS1", "PS2", "PS3", "PS4",
     "PROMPT_COMMAND", "SHELLOPTS", "BASHOPTS", "PWD", "OLDPWD", "CDPATH", "INPUTRC", "ZDOTDIR",
     "LANG", "LANGUAGE", "HOSTALIASES", "RES_OPTIONS", "LOCALDOMAIN", "LOCPATH", "NLSPATH",
     "GCONV_PATH", "SSLKEYLOGFILE", "REQUESTS_CA_BUNDLE", "CLASSPATH", "EDITOR", "VISUAL",
     "PAGER", "BROWSER", "DISPLAY", "XAUTHORITY", "GODEBUG", "GOTRACEBACK", "GOMAXPROCS", "GOGC",
     "GOMEMLIMIT", "GOFLAGS", "GOENV", "GOROOT", "GOPATH", "GOCACHE", "GOTOOLCHAIN", "GOPROXY",
     "GOPRIVATE", "GONOSUMDB", "GONOPROXY", "GOINSECURE", "RUSTFLAGS"}
)  # fmt: skip
RESERVED_KEY_PREFIXES: Final = (
    "LD_", "DYLD_", "PYTHON", "PERL", "RUBY", "GEM_", "NODE_", "NPM_", "JAVA_", "JDK_", "PIP_",
    "OPENSHELL", "SSL_", "OPENSSL_", "NSS_", "GNUTLS_", "KRB5", "SSH_", "GPG", "GNUPG",
    "RUST_", "CARGO_", "GLIBC_", "MALLOC_", "MIMALLOC_", "JEMALLOC_", "TCMALLOC_", "LC_",
    "XDG_", "KUBE", "DOCKER_", "HTTP_", "HTTPS_", "FTP_", "GRPC_", "CURL_", "GIT_", "BASH_",
    "OTEL_", "TOKIO_", "SYSTEMD_", "DBUS_",
)  # fmt: skip
RESERVED_KEY_SUFFIXES: Final = ("PROXY", "PROXY_URL", "_CA_BUNDLE")
"""Provider keys no record takes: the registrar gives each value to ``openshell provider
create`` or ``update`` as a variable of its key's name, and these are variables that change
how a program runs, what it loads, where it connects or what it writes (``LD_PRELOAD``,
``NODE_OPTIONS``, ``SSLKEYLOGFILE``, ``HTTPS_PROXY``, ``GOTRACEBACK``, ``SSH_ASKPASS``,
``OTEL_EXPORTER_OTLP_ENDPOINT``), by name (``RESERVED_KEYS``), by prefix
(``RESERVED_KEY_PREFIXES``) or by suffix (``RESERVED_KEY_SUFFIXES``: any ``…PROXY``, such
as ``PROXY`` and ``HTTPPROXY``, and ``…PROXY_URL``, such as ``WSS_PROXY_URL``). A
denylist, since an allowed shape would refuse keys in use, such as ``CF_ACCESS_CLIENT_ID``:
the registrar also refuses a key that names a variable of its own environment."""


def reserved_key(key: str) -> bool:
    """Whether ``key`` names a variable that changes how a program runs."""
    return (
        key in RESERVED_KEYS
        or key.startswith(RESERVED_KEY_PREFIXES)
        or key.endswith(RESERVED_KEY_SUFFIXES)
    )


def _unreserved(key: str) -> str:
    if reserved_key(key):
        raise ValueError(
            "a provider key may not name a variable that changes how a program runs, such as "
            "LD_*, PATH, HTTPS_PROXY or SSLKEYLOGFILE"
        )
    return key


REGISTRARS: Final = "ss-mcp-"
"""The prefix of the providers the registrar makes, ``ss-mcp-<server>``: no provider the
operator names or a server adopts has it, so that no server's credential is ever written
into a provider of the operator's by its name (MC-20, MC-50)."""


def _operators(name: str) -> str:
    if name.startswith(REGISTRARS):
        raise ValueError(
            f"{name} is a provider name of the registrar's own ({REGISTRARS}<server>): name "
            "the operator's provider otherwise"
        )
    return name


ServerName = Annotated[str, StringConstraints(pattern=rf"^{SERVER_NAME}$")]
ProviderName = Annotated[str, StringConstraints(pattern=rf"^{PROVIDER_NAME}$")]
OperatorProviderName = Annotated[
    str, StringConstraints(pattern=rf"^{PROVIDER_NAME}$"), AfterValidator(_operators)
]
"""A provider the operator registers, and a server's adopted one: never ``ss-mcp-…``."""
HeaderName = Annotated[str, StringConstraints(pattern=rf"^{HEADER_NAME}$")]
ProviderKey = Annotated[
    str, StringConstraints(pattern=rf"^{PROVIDER_KEY}$"), AfterValidator(_unreserved)
]
Scheme = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9-]{0,31}$")]
"""A bearer server's scheme, such as ``Bearer``, which its client sends before the
placeholder (MC-24)."""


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


ScopeToken = Annotated[str, StringConstraints(pattern=r"^[\x21\x23-\x5B\x5D-\x7E]{1,128}$")]
"""An OAuth scope token (RFC 6749, 3.3)."""


class ConnectorServer(Contract):
    """A managed server as an owner compiles it: its URL (None for the project policy's),
    each credential header with the provider key it takes, and its adopted provider (None:
    ``ss-mcp-<name>``, or one the owner's own configuration names)."""

    url: Annotated[str, StringConstraints(pattern=r"^https?://[\x21-\x7e]{1,2040}$")] | None = None
    headers: Annotated[
        dict[HeaderName, ProviderKey], AfterValidator(distinct_headers), Field(max_length=16)
    ] = Field(default_factory=dict[str, str])
    provider: OperatorProviderName | None = None
    scheme: Scheme | None = None
    """A bearer server's scheme, sent as ``<scheme> <placeholder>`` (MC-24)."""
    scopes: Annotated[tuple[ScopeToken, ...], Field(max_length=32)] | None = None
    """An ``oauth`` server's: the scopes its connection holds, which a project's policy that
    names the server's scopes must approve, each, for the project to be given it (MC-58);
    none named (the authorization server said none, and none was asked) is not known, and
    such a policy approves no connection then. None: not an ``oauth`` server's."""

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
