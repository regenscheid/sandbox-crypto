# SPDX-License-Identifier: MIT
"""The shapes of the managed records and their events
(docs/specs/managed-connectors-and-skills.md, MC-1 to MC-4, MC-43).

A record is a kind and a name, a revision, an owner (``interactive``, or ``file:<label>``
for a declarative file's), a status (``active``, ``disabled`` for a server turned off, or
``removed``, a tombstone) and a body of its kind. No body holds a secret value: a
credential is its key names, its state and what its latest write was sealed for, and its
sealed envelope is kept apart (``credentials.py``).
"""

from __future__ import annotations

import re
from typing import Annotated, Final, Literal, Self
from urllib.parse import parse_qsl, urlsplit

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from sandbox_science.contracts import Contract
from sandbox_science.contracts.managed_connectors import (
    PROVIDER_NAME,
    SERVER_NAME,
    HeaderName,
    OperatorProviderName,
    ProviderKey,
    distinct_headers,
)
from sandbox_science.contracts.model import Sha256, UserName
from sandbox_science.contracts.sealing import KeyId, WriteId

KINDS: Final = ("server", "credential", "project", "assignment", "source")
type Kind = Literal["server", "credential", "project", "assignment", "source"]
type Status = Literal["active", "disabled", "removed"]
type Way = Literal["app", "cli", "file", "migration", "owner"]

MAX_SERVERS: Final = 64
"""Servers one deployment has, as ``[mcp_direct.servers]`` allows today (MC-4)."""
MAX_KEYS: Final = 16
"""Credential keys of one server."""
MAX_PROJECTS: Final = 32
"""Connector projects, at most: the operator's ``max_connectors`` (8 by default) is the
owners' to apply, as ``awaiting_slot`` (MC-28)."""
MAX_SOURCES: Final = 64
MAX_BODY: Final = 65536
"""A record's body as the store keeps it, in bytes of JSON (version 100)."""
INTERACTIVE: Final = "interactive"
"""The owner of what the app and the CLI make, and of what is detached from a file."""

NAME: Final = PROVIDER_NAME
"""A file's label and a provider's name: a label value, as the policy's names are."""
SERVER: Final = SERVER_NAME
"""A server's name: a policy server name short enough that its provider, ``ss-mcp-<name>``,
is a policy name too, so that the entry its approval needs is one the policy takes (MC-16).
The patterns are the contracts' (``contracts.managed_connectors``), which the launcher's
and the site's configurations take too."""
PROJECT: Final = r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,61}[A-Za-z0-9])?"
"""A connector project: a project ID that can label a sandbox."""
SOURCE: Final = r"[a-z0-9-]{1,64}"
"""A skill source: its skills' source name (SK-3), ``builtin`` reserved."""
NAMES: Final[dict[str, str]] = {
    "server": SERVER,
    "credential": SERVER,
    "project": PROJECT,
    "assignment": rf"{PROJECT}/{SERVER}",
    "source": SOURCE,
}
"""Each kind's names: a credential is named by its server, an assignment ``PROJECT/SERVER``."""

ServerName = Annotated[str, StringConstraints(pattern=rf"^{SERVER}$")]
ProjectName = Annotated[str, StringConstraints(pattern=rf"^{PROJECT}$")]
Label = Annotated[str, StringConstraints(pattern=rf"^{NAME}$")]
ProviderName = Annotated[str, StringConstraints(pattern=rf"^{NAME}$")]
About = Annotated[str, StringConstraints(max_length=200)]


_SECRET_WORDS: Final = frozenset(
    {"token", "key", "secret", "pass", "password", "passwd", "pwd", "auth", "authorization",
     "sig", "signature", "credential", "credentials", "session", "code", "apikey",
     "accesstoken", "authtoken", "apitoken", "clientsecret", "sessionid", "sessiontoken"}
)  # fmt: skip
"""Words that say a query parameter carries a credential, such as ``api_key``,
``accessToken`` or ``X-Amz-Signature``; a word, not a part of one, so ``author`` passes."""


def _secret_parameter(name: str) -> bool:
    words = [w.lower() for w in re.split(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])", name) if w]
    return any(w in _SECRET_WORDS for w in words) or "".join(words) in _SECRET_WORDS


def _no_credential(value: str) -> str:
    """Refuse a URL that carries a credential, without saying it again (MC-1, MC-22): a
    password, or any user name but an SSH login's, as a skill import leaves them out."""
    try:
        parts = urlsplit(value)
        password = parts.password
    except ValueError:
        raise ValueError("not a URL that can be read") from None
    if parts.scheme and "@" in parts.netloc and (parts.scheme != "ssh" or password is not None):
        raise ValueError(
            "a URL with a user name or password is refused: no record holds a credential, "
            "so give git or the server its credential another way"
        )
    if parts.scheme and any(
        _secret_parameter(key) for key, _ in parse_qsl(parts.query, keep_blank_values=True)
    ):
        raise ValueError(
            "a URL with a token, key or password in its query is refused: no record holds a "
            "credential, so give the server its credential as a header"
        )
    return value


Url = Annotated[
    str,
    StringConstraints(pattern=r"^https?://[\x21-\x7e]{1,2040}$"),
    AfterValidator(_no_credential),
]
Text = Annotated[
    str, StringConstraints(min_length=1, max_length=4096, pattern=r"^[^\x00-\x1f\x7f]+$")
]
Origin = Annotated[Text, AfterValidator(_no_credential)]
"""A git URL or repository path, or an archive's path, with no credential in it."""


class Behind(Contract):
    """A server behind a portal server, by the prefix its tools' names start with: what it
    is for, and whether the index lists its tools one by one (``about`` and ``index``'s
    ``SERVER/BEHIND`` keys, docs/MCP-CONNECTORS.md)."""

    about: About = ""
    index: bool = False


class Server(Contract):
    """An MCP server of the deployment (MC-1, MC-24)."""

    url: Url | None = None
    """Its URL; None for the URL the project's policy declares, as ``[mcp_direct.servers]``
    leaves it today."""
    revision: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")] = (
        "2025-11-25"
    )
    """The MCP revision it speaks."""
    auth: Literal["headers", "bearer", "oauth", "none"] = "none"
    headers: Annotated[
        dict[HeaderName, ProviderKey], AfterValidator(distinct_headers), Field(max_length=MAX_KEYS)
    ] = Field(default_factory=dict[str, str])
    """Each credential header and the provider key it takes, no two differing only in case;
    one for ``bearer``."""
    scheme: Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9-]{0,31}$")] | None = None
    """``bearer``'s scheme, such as ``Bearer``; none sends the placeholder alone."""
    scopes: tuple[Annotated[str, StringConstraints(pattern=r"^[\x21-\x7e]{1,128}$")], ...] = Field(
        default=(), max_length=32
    )
    """``oauth``'s scopes, if the record lists its own (MC-54)."""
    provider: OperatorProviderName | None = None
    """An adopted provider, the operator's (MC-50), never ``ss-mcp-…``; None for
    ``ss-mcp-<name>``."""
    about: About = ""
    index: bool = True
    behind: dict[ProviderName, Behind] = Field(default_factory=dict[str, Behind], max_length=32)

    @model_validator(mode="after")
    def _mode(self) -> Self:
        if (self.auth == "headers") != bool(self.headers) and self.auth != "bearer":
            raise ValueError("a headers server names its headers, and only it or bearer does")
        if self.auth == "bearer" and len(self.headers) != 1:
            raise ValueError("a bearer server names its one header")
        if self.scheme is not None and self.auth != "bearer":
            raise ValueError("a scheme is a bearer server's")
        if self.scopes and self.auth != "oauth":
            raise ValueError("scopes are an oauth server's")
        return self

    def keys(self) -> tuple[str, ...]:
        """The provider keys its credential holds."""
        return tuple(sorted(set(self.headers.values())))


class Credential(Contract):
    """A server's credential, never its values (MC-1, MC-22). ``external`` is a provider the
    operator registers (MC-50); ``pending``, ``applied`` and ``failed`` are the registrar's
    states for a sealed envelope (MC-18 to MC-20), which the store keeps apart from the
    record (``managed_envelopes``), so that no record, event or answer holds one."""

    keys: tuple[ProviderKey, ...] = Field(min_length=1, max_length=MAX_KEYS)
    state: Literal["pending", "applied", "failed", "external"]
    write: WriteId | None = None
    """The write ID of its latest setting, which its envelope was sealed for (MC-19)."""
    sealed_to: KeyId | None = None
    """The ID of the sealing key its envelope was sealed to."""
    digest: Sha256 | None = None
    """The envelope's SHA-256."""
    set_by: UserName | None = None
    set_at: Annotated[str, StringConstraints(max_length=64)] | None = None
    applied_at: Annotated[str, StringConstraints(max_length=64)] | None = None
    """When the registrar last applied a value of it: its provider holds one since, through
    a later setting that is pending or failed (a rotation, MC-23)."""
    inherited: bool = False
    """Set over an ``external`` credential: the operator's value is in its adopted provider
    until the registrar applies this one (MC-50)."""
    provider: ProviderName | None = None
    """The provider the registrar last put a value into; or, for the operator's value
    (``external``, ``inherited``), the provider its server had when it moved to another."""
    revision: Annotated[str, StringConstraints(pattern=r"^[\x21-\x7e]{1,128}$")] | None = None
    """The provider's revision as the gateway reported it at the last apply."""
    reason: Annotated[str, StringConstraints(max_length=2000)] | None = None
    """Why the registrar could not apply the latest setting; never a value (MC-22)."""

    @model_validator(mode="after")
    def _sealed(self) -> Self:
        written = (self.write, self.sealed_to, self.digest)
        if (self.state == "external") != all(item is None for item in written):
            raise ValueError("a sealed credential names its write, key and digest; none else")
        return self

    def holds_value(self, provider: str) -> bool:
        """Whether ``provider``, its server's provider now, holds a value of it: the one the
        registrar last applied, if it applied it to that provider, through a later setting
        still pending or failed; or the operator's (``external``, or a setting still pending
        over it, ``inherited``), in the provider the server had when it moved to another,
        if it did (``provider``), else in whichever it has. A server moved to another
        provider waits for its credential there (MC-15)."""
        if self.applied_at is not None and self.provider == provider:
            return True
        return (self.state == "external" or self.inherited) and self.provider in (None, provider)


class Project(Contract):
    """A deployment project that gets a connector sandbox (MC-1, MC-27)."""


class Assignment(Contract):
    """A server named for a connector project: the record's name is ``PROJECT/SERVER``."""


class Source(Contract):
    """A skill-pack source (MC-1, MC-34): a git repository at a ref, or an archive."""

    kind: Literal["git", "archive"]
    origin: Origin
    """The git URL or repository path, or the archive's path."""
    ref: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    path: Annotated[str, StringConstraints(max_length=1024)] | None = None
    """The pack's directory in the repository; None for SK-1's default."""
    model_pass: bool = False

    @model_validator(mode="after")
    def _ref(self) -> Self:
        if self.kind == "archive" and self.ref is not None:
            raise ValueError("an archive source has no ref")
        return self


type Body = Server | Credential | Project | Assignment | Source
BODIES: Final[dict[str, type[Body]]] = {
    "server": Server,
    "credential": Credential,
    "project": Project,
    "assignment": Assignment,
    "source": Source,
}


class Actor(Contract):
    """Who makes a change, and which way (MC-7, MC-43): a workspace user (with their
    Authentik ``sub`` and whether they are an admin), the operator's login name on the CLI,
    a declarative file's label (with the file's digest), a store migration, or control
    observing an owner's registration (``owner``: an approval of the operator's, which no
    operation makes, ``approvals``)."""

    way: Way
    name: UserName
    sub: Annotated[str, StringConstraints(max_length=256)] | None = None
    admin: bool = False
    digest: Sha256 | None = None

    @property
    def owner(self) -> str:
        """The owner of the records this actor makes."""
        return f"file:{self.name}" if self.way == "file" else INTERACTIVE

    @property
    def shown(self) -> str:
        return {"cli": f"cli:{self.name}", "file": f"file:{self.name}"}.get(self.way, self.name)


class Record(Contract):
    kind: Kind
    name: str
    revision: int
    owner: str
    status: Status
    body: Body
    detached_from: Label | None = None
    """The file label it was detached from (MC-8), which that file's apply leaves alone."""
    changed: str
    state: str
    """Its state as far as the records tell it (``states.py``)."""


class Event(Contract):
    """One change, refusal or apply (MC-43): never a value or an envelope."""

    event: int
    at: str
    actor: Actor
    operation: str
    kind: Kind | None
    """None for an apply, whose ``name`` is the file's label."""
    name: str
    before: int
    after: int
    outcome: Literal["done", "refused"]
    detail: dict[str, object]
