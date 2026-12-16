# SPDX-License-Identifier: MIT
"""Pydantic model of the project policy file (``sandbox-science/v0alpha1``).

The model describes and validates the file only; :mod:`.evaluate` applies it.
docs/POLICY.md defines the semantics.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Annotated, Final, Literal, Self, cast
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    PlainValidator,
    StrictBool,
    StrictFloat,
    StrictInt,
    StringConstraints,
    ValidationInfo,
    WithJsonSchema,
    field_validator,
    model_validator,
)

from .decision import Action
from .effects import ACCEPTED, CATALOG, ClassActions, EffectClass, ToolName
from .hosts import HostKind, HostPattern, normalize_host, parse_ip
from .linear_regex import compile_linear
from .units import ByteSize, Duration

API_VERSION: Final = "sandbox-science/v0alpha1"

READ_ONLY_METHODS: Final = frozenset({"GET", "HEAD"})


class StrictModel(BaseModel):
    """Base for every policy schema model: unknown keys are errors; values are immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True)


Name = Annotated[str, StringConstraints(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")]
"""Rule, server, provider and policy names: lowercase DNS-label style."""

HttpMethod = Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"]

# Strict types: "4_43" or "yes" in quotes must not quietly become 443 or true.
Port = Annotated[StrictInt, Field(ge=1, le=65535)]

AnyPort = Literal["any"]
"""``ports: any``: the rule matches every port, not only the scheme's default (D95)."""

Ports = tuple[Port, ...] | AnyPort


def _parse_host_pattern(value: object) -> HostPattern:
    if isinstance(value, HostPattern):
        return value
    if not isinstance(value, str):
        raise ValueError("host patterns must be strings")
    return HostPattern.parse(value)


HostPatternField = Annotated[
    HostPattern,
    PlainValidator(_parse_host_pattern),
    PlainSerializer(str, return_type=str),
    WithJsonSchema({"type": "string"}),
]


def _check_path_prefix(value: str) -> str:
    if not value.startswith("/"):
        raise ValueError("path prefixes must start with '/'")
    # Printable ASCII only: invisible or look-alike characters would make a rule that
    # reads like "/v1/admin" but never matches it.
    if any(char in "?#%\\;" or not 0x21 <= ord(char) <= 0x7E for char in value):
        raise ValueError(
            "path prefixes are written decoded in printable ASCII, without query, "
            "fragment, ';' or '\\'"
        )
    stripped = value.rstrip("/")
    if not stripped:
        raise ValueError("'/' matches every path; omit paths instead")
    segments = stripped.split("/")[1:]
    if any(segment in ("", ".", "..") or segment.endswith(".") for segment in segments):
        raise ValueError(
            "path prefixes must not contain empty, '.' or '..' segments, or segments ending in '.'"
        )
    return stripped


PathPrefix = Annotated[str, AfterValidator(_check_path_prefix)]

_TOOL_PATTERN_RE: Final = re.compile(r"[A-Za-z0-9_./*-]{1,128}")


def _check_tool_pattern(value: str) -> str:
    if not _TOOL_PATTERN_RE.fullmatch(value):
        raise ValueError(
            f"invalid tool pattern {value!r}; use tool-name characters and '*' as the only wildcard"
        )
    return value


ToolPattern = Annotated[str, AfterValidator(_check_tool_pattern)]


class OnTimeout(StrEnum):
    """What an unanswered escalation turns into."""

    DENY = "deny"
    ALLOW = "allow"


class Metadata(StrictModel):
    """Identifies the policy."""

    name: Name
    description: str = ""


class Defaults(StrictModel):
    """The action for operations no rule matches."""

    action: Action = Action.ESCALATE
    log: StrictBool = True


class Escalation(StrictModel):
    """Policy-wide escalation settings."""

    timeout: Duration = timedelta(minutes=30)
    on_timeout: OnTimeout = OnTimeout.DENY
    notify: tuple[Literal["gui", "push"], ...] = Field(default=("gui",), min_length=1)
    hold_scope: Literal["operation"] = "operation"

    @field_validator("on_timeout")
    @classmethod
    def _policy_wide_deny(cls, value: OnTimeout) -> OnTimeout:
        if value is not OnTimeout.DENY:
            raise ValueError(
                "the policy-wide on_timeout must be 'deny'; "
                "a read-only rule can set on_timeout: allow for itself"
            )
        return value


class RuleEscalation(StrictModel):
    """Per-rule escalation overrides.

    ``on_timeout`` unset takes the rule's default: ``allow`` for a read-only rule, so that
    an unanswered read proceeds as an alert (D95), ``deny`` otherwise.
    """

    timeout: Duration | None = None
    on_timeout: OnTimeout | None = None
    allow_credentialed: StrictBool = False
    """With ``on_timeout: allow``, also let a request to a credentialed host proceed."""


JobProfileName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
"""A job profile's name, as the worker's settings give it (D93)."""


class Resources(StrictModel):
    """Resource requests or caps. ``None`` means no limit at this layer."""

    cpu: Annotated[StrictFloat, Field(gt=0, allow_inf_nan=False)] | None = None
    memory: Annotated[ByteSize, Field(gt=0)] | None = None
    pids: Annotated[StrictInt, Field(gt=0)] | None = None
    workspace_disk: Annotated[ByteSize, Field(gt=0)] | None = None
    wall_time: Duration | None = None
    job_wall_time_default: Annotated[Duration, Field(le=timedelta(days=7))] | None = None
    job_wall_time_max: Annotated[Duration, Field(le=timedelta(days=7))] | None = None
    jobs_per_session: Annotated[StrictInt, Field(gt=0, le=1024)] | None = None
    jobs_per_environment: Annotated[StrictInt, Field(gt=0, le=1024)] | None = None
    job_profiles: tuple[JobProfileName, ...] | None = Field(default=None, max_length=32)
    """The worker's job profiles (D93) a project may run a job sandbox with; the list is
    the grant. In a pool ceiling, the profiles any project may be granted."""
    job_sandboxes: Annotated[StrictInt, Field(ge=0, le=64)] | None = None
    """Job sandboxes a project may have creating, preparing, running or collecting at
    once (D93); unset at both layers means 0, so the feature is off until granted."""
    child_profiles: tuple[JobProfileName, ...] | None = Field(default=None, max_length=32)
    """The worker's child profiles a project's child environments may have (CE-3); the
    list is the grant, and the ceiling's list, if any, the profiles it permits. Unset, a
    project may use only its own delegation setting's ``child_profile`` (or the pool's
    default)."""
    child_environments_max: Annotated[StrictInt, Field(ge=0, le=64)] | None = None
    """Child environments a project may have at once, for delegated runs that each work
    in an environment of their own (docs/specs/child-environments.md, CE-9); unset at
    both layers means 2, and 0 turns them off whatever the project's setting says."""
    model_budget_usd_per_day: Annotated[StrictFloat, Field(ge=0, allow_inf_nan=False)] | None = None


ChannelName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._-]*$")]


class CondaPackages(StrictModel):
    """Conda installs through the mirror. Channels are names, never URLs."""

    channels: tuple[ChannelName, ...] = Field(min_length=1)
    action: Action = Action.ALLOW


class RegistryPackages(StrictModel):
    """Installs from one package registry through the package cache."""

    action: Action = Action.ALLOW


PypiPackages = RegistryPackages
"""PyPI installs (kept as a name for existing users of the model)."""

CondaPackageName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_][a-z0-9._+-]{0,127}$")]
PypiProjectName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+){0,63}$")]
"""A PyPI project in its normalized form (PEP 503): lower case, ``-`` between words."""


class AgplExceptions(StrictModel):
    """AGPL-licensed packages the project accepts (docs/LICENSING.md, tier 3).

    The provisioning tool refuses an install whose resolved packages include one licensed
    under the GNU Affero GPL, unless it is named here (Conda provisioning, CP-9). Names are
    per ecosystem; PyPI's in their normalized form, so ``PyMuPDF`` is ``pymupdf``.
    """

    conda: tuple[CondaPackageName, ...] = ()
    pypi: tuple[PypiProjectName, ...] = ()


class Packages(StrictModel):
    """Package installation through the package cache (docs/PACKAGE-CACHE.md).

    An ecosystem that is not configured takes ``defaults.action``. The action
    applies to package files; index lookups are allowed unless it is ``deny``.
    """

    conda: CondaPackages | None = None
    pypi: RegistryPackages | None = None
    cargo: RegistryPackages | None = None
    go: RegistryPackages | None = None
    npm: RegistryPackages | None = None
    opam: RegistryPackages | None = None
    hackage: RegistryPackages | None = None
    system_packages: Literal["deny"] = "deny"
    agpl_exceptions: AgplExceptions = AgplExceptions()


class HttpMatch(StrictModel):
    """Conditions of an ``http`` rule; all stated conditions must hold."""

    hosts: tuple[HostPatternField, ...] = Field(min_length=1)
    paths: tuple[PathPrefix, ...] = ()
    methods: tuple[HttpMethod, ...] = ()
    ports: Ports = ()


class GitMatch(StrictModel):
    """Conditions of a ``git`` rule; ``paths`` match the repository path."""

    hosts: tuple[HostPatternField, ...] = Field(min_length=1)
    paths: tuple[PathPrefix, ...] = ()
    git_service: Literal["upload-pack", "receive-pack"] | None = None
    ports: Ports = ()


class RuleLimits(StrictModel):
    """Limits that turn an ``allow`` or ``alert`` into ``deny`` when exceeded."""

    max_url_bytes: Annotated[StrictInt, Field(gt=0)] | None = None


class _Rule(StrictModel):
    name: Name
    action: Action
    escalation: RuleEscalation | None = None

    @property
    def read_only(self) -> bool:
        """Whether the rule can only match reads (needed for ``on_timeout: allow``)."""
        return False

    @model_validator(mode="after")
    def _check_escalation(self) -> Self:
        if self.escalation is None:
            return self
        if self.action is not Action.ESCALATE:
            raise ValueError(f"rule {self.name!r}: escalation settings need action: escalate")
        if self.escalation.on_timeout is OnTimeout.ALLOW and not self.read_only:
            raise ValueError(
                f"rule {self.name!r}: on_timeout: allow is only permitted on read-only rules "
                "(http rules limited to GET/HEAD, git rules for upload-pack)"
            )
        if self.escalation.allow_credentialed and self.escalation.on_timeout is not OnTimeout.ALLOW:
            raise ValueError(
                f"rule {self.name!r}: allow_credentialed applies only with on_timeout: allow"
            )
        return self


class HttpRule(_Rule):
    """A network rule for generic HTTP operations."""

    operation: Literal["http"]
    match: HttpMatch
    limits: RuleLimits | None = None

    @property
    def read_only(self) -> bool:
        return bool(self.match.methods) and set(self.match.methods) <= READ_ONLY_METHODS


class GitRule(_Rule):
    """A network rule for git smart-HTTP operations."""

    operation: Literal["git"]
    match: GitMatch
    limits: RuleLimits | None = None

    @property
    def read_only(self) -> bool:
        return self.match.git_service == "upload-pack"


NetworkRule = Annotated[HttpRule | GitRule, Field(discriminator="operation")]


class Network(StrictModel):
    """Access rules for ``http`` and ``git`` operations."""

    rules: tuple[NetworkRule, ...] = ()


class MonitorConditions(StrictModel):
    """Usage thresholds; a monitor fires when any stated threshold is exceeded."""

    egress_bytes_per_hour_over: ByteSize | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> Self:
        if self.egress_bytes_per_hour_over is None:
            raise ValueError("a monitor needs at least one condition")
        return self


class MonitorRule(StrictModel):
    """An additive threshold alert. Monitors never decide access."""

    name: Name
    when: MonitorConditions
    action: Literal["alert"] = "alert"


class Detection(StrictModel):
    """Detect-and-hold thresholds (D95, D103), which the policy middleware applies to the
    outward calls of each session: research code's HTTP and git requests by sandbox, the
    agent's MCP calls by session. Generous by default: about 1,000 calls a day is normal,
    so velocity and shape decide, and the daily ceiling only stops a runaway."""

    enabled: StrictBool = True
    host_rate_per_second: Annotated[StrictInt, Field(gt=0)] = 5
    """Requests to one host per second, sustained over ``host_rate_window``, that hold."""
    host_rate_window: Duration = timedelta(minutes=1)
    distinct_hosts: Annotated[StrictInt, Field(gt=0)] = 60
    """More distinct hosts than this within ``distinct_hosts_window`` hold."""
    distinct_hosts_window: Duration = timedelta(minutes=10)
    same_url: Annotated[StrictInt, Field(gt=0)] = 100
    """The same method and URL this many times within ``shape_window`` holds."""
    sequential_ids: Annotated[StrictInt, Field(gt=1)] = 50
    """A run of this many requests to one host whose paths differ only in a number that
    steps by one, within ``shape_window``, holds (enumeration)."""
    failures_per_host: Annotated[StrictInt, Field(gt=0)] = 30
    """Failed responses (4xx or 5xx) or refusals from one host within ``shape_window``."""
    shape_window: Duration = timedelta(minutes=10)
    denials: Annotated[StrictInt, Field(gt=0)] = 20
    """Policy refusals of the session's calls within ``denials_window`` that hold."""
    denials_window: Duration = timedelta(minutes=5)
    daily_calls: Annotated[StrictInt, Field(gt=0)] = 20_000
    """Outward calls per project and UTC day; past it, each session is held."""
    action_urls: StrictBool = True
    """Hold a GET or HEAD whose URL reads as an action (a token beside ``confirm``,
    ``unsubscribe``, ``delete``, ``approve``, ``verify`` and the like) as a permission
    request of its own."""


class ToolRules(StrictModel):
    """Tool-name patterns for ``tools/call``; see docs/POLICY.md, "MCP calls"."""

    allow: tuple[ToolPattern, ...] = ()
    escalate: tuple[ToolPattern, ...] = ()
    deny: tuple[ToolPattern, ...] = ()

    @model_validator(mode="after")
    def _no_contradictions(self) -> Self:
        seen: dict[str, str] = {}
        for list_name, patterns in (
            ("allow", self.allow),
            ("escalate", self.escalate),
            ("deny", self.deny),
        ):
            for pattern in patterns:
                if pattern in seen:
                    raise ValueError(
                        f"tool pattern {pattern!r} appears in both {seen[pattern]} and {list_name}"
                    )
                seen[pattern] = list_name
        return self


ScopeToken = Annotated[str, StringConstraints(pattern=r"^[\x21\x23-\x5B\x5D-\x7E]+$")]


class OAuthAuth(StrictModel):
    """OAuth through the connector auth service (docs/MCP-CONNECTORS.md)."""

    mode: Literal["oauth"]
    registration: Literal["dcr", "cimd", "preregistered"]
    client_id: str | None = None
    scopes: tuple[ScopeToken, ...] = ()
    refresh: Literal["gateway", "external"] = "gateway"
    provider: Name

    @model_validator(mode="after")
    def _client_id(self) -> Self:
        if self.registration == "preregistered" and not self.client_id:
            raise ValueError("preregistered OAuth clients need a client_id")
        if self.registration == "dcr" and self.client_id is not None:
            raise ValueError("dynamic client registration assigns the client_id; remove it")
        return self


class BearerAuth(StrictModel):
    """A bearer token held by an OpenShell provider. ``header`` and ``key`` name the header
    the token goes in and the provider's key that holds it: a server added through the
    managed records sends exactly those, and one whose policy names no ``key`` is not
    served (docs/specs/managed-connectors-and-skills.md, MC-13, MC-24)."""

    mode: Literal["bearer"]
    provider: Name
    header: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]{1,128}$")] = "Authorization"
    key: Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{0,127}$")] | None = None


_PLACEHOLDER_RE: Final = re.compile(
    r"(?:[A-Za-z]+ )?\$\{provider:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.[A-Z][A-Z0-9_]*\}"
)
_SENSITIVE_HEADER_PARTS: Final = (
    "auth",
    "cookie",
    "credential",
    "key",
    "passw",
    "secret",
    "session",
    "signature",
    "token",
)


class HeadersAuth(StrictModel):
    """Custom headers. Secret-bearing headers must reference a provider placeholder."""

    mode: Literal["headers"]
    headers: dict[Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]+$")], str] = Field(
        min_length=1
    )

    @model_validator(mode="after")
    def _no_literal_secrets(self) -> Self:
        for name, value in self.headers.items():
            lowered = name.lower()
            placeholder = _PLACEHOLDER_RE.fullmatch(value) is not None
            if any(part in lowered for part in _SENSITIVE_HEADER_PARTS) and not placeholder:
                raise ValueError(
                    f"header {name!r} must reference a provider, such as "
                    "'${provider:<name>.<KEY>}'; literal secrets are rejected"
                )
            if "${" in value and not placeholder:
                raise ValueError(f"header {name!r} has a malformed placeholder")
        return self


class NoAuth(StrictModel):
    """No authentication."""

    mode: Literal["none"]


McpAuth = Annotated[OAuthAuth | BearerAuth | HeadersAuth | NoAuth, Field(discriminator="mode")]


_MCP_PATH_RE: Final = re.compile(r"/[A-Za-z0-9._~!$&'()+,=:@/-]*")


class McpServer(StrictModel):
    """One MCP server, reached by the agent runtime's own client (D98).

    ``tool_prefix`` names a namespace prefix the server puts on every tool name,
    such as a portal's ``crypto_research_mcp-``. Tool patterns then match the
    name without it, so a pattern like ``*search*`` cannot match the prefix.
    """

    url: str
    revision: Annotated[str, StringConstraints(min_length=1)]
    auth: McpAuth
    tool_prefix: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_./-]{1,64}$")] | None = None
    tools: ToolRules = ToolRules()
    classification: Name | None = None
    """The checked-in classification of the server's tools (``classifications/<name>``),
    or ``accepted`` (``effects.ACCEPTED``): only the project's accepted revision, and
    listings only until there is one (MC-31, MC-32)."""
    classify: dict[ToolName, EffectClass] = Field(default_factory=dict[str, EffectClass])
    """The policy's own classes for tools, by exact name after the prefix; they win over
    the classification file and the server's hints."""
    effects: ClassActions = Field(default_factory=ClassActions)
    """Per-class actions and grant ceilings for this server, over ``mcp.effects``."""

    @field_validator("classification")
    @classmethod
    def _known_classification(cls, value: str | None) -> str | None:
        if value is not None and value != ACCEPTED and not (CATALOG / value).is_dir():
            raise ValueError(f"there is no checked-in classification {value!r}")
        return value

    @field_validator("url")
    @classmethod
    def _https_url(cls, value: str) -> str:
        # urlsplit silently drops tabs and newlines, so check the raw text first.
        if not value.isascii() or any(ord(char) <= 0x20 or ord(char) == 0x7F for char in value):
            raise ValueError("MCP server URLs must be ASCII without spaces or control characters")
        parts = urlsplit(value)
        if parts.scheme != "https":
            raise ValueError("MCP server URLs must use https")
        if parts.username is not None or parts.password is not None:
            raise ValueError("MCP server URLs must not contain credentials")
        if parts.fragment or not parts.hostname:
            raise ValueError("MCP server URLs need a host and no fragment")
        normalize_host(parts.hostname)
        port = parts.port  # raises ValueError for a malformed port
        if port is not None and not 1 <= port <= 65535:
            raise ValueError("MCP server URL ports must be 1 to 65535")
        if parts.query:
            raise ValueError("MCP server URLs must not have a query")
        # Paths stay in the form OpenShell matches after normalizing requests: no
        # encoding, glob characters, parameters, or empty and dot segments.
        path = parts.path or "/"
        if not _MCP_PATH_RE.fullmatch(path):
            raise ValueError(
                "MCP server URL paths may contain letters, digits and - . _ ~ ! $ & ' ( ) + , = "
                ": @ / only"
            )
        segments = path.split("/")[1:]
        if any(segment in (".", "..") for segment in segments) or "" in segments[:-1]:
            raise ValueError("MCP server URL paths must not contain empty or dot segments")
        return value

    @property
    def host(self) -> str:
        """The normalized host of the server URL."""
        return normalize_host(urlsplit(self.url).hostname or "")


STORED: Final = "stored_revision"
"""Validation context key: the policy is a revision the store kept, read again. A revision
stored before the MCP proxy retired may set ``mcp.proxy.worker_access`` or ``worker_tools``;
it still loads, read as if it did not (``Mcp``), so a sandbox bound to it keeps its policy
instead of failing to load one."""

RETIRED_WORKER_ACCESS: Final = (
    "mcp.proxy.worker_access and worker_tools are retired with the MCP proxy (D98, "
    "2026-10-26): research code has no MCP access, so remove them from the policy "
    "(docs/POLICY.md)"
)

LEGACY_PROXY_SETTINGS: Final = ("max_response_bytes", "binary_results")
"""Settings of the retired ``mcp.proxy`` section that nothing reads any more: accepted in
the old section, dropped when it is read as ``mcp.limits``."""


class McpLimits(StrictModel):
    """MCP request limits, which the policy middleware applies to the agent runtime's MCP
    requests (D98).

    ``max_argument_bytes`` bounds the ``params`` of each request, as compact JSON (for
    ``tools/call``, the tool name and its arguments): tool arguments can carry data out,
    as URLs can. This section was ``mcp.proxy`` until 2026-10-31, named for the MCP proxy
    that applied it; ``Mcp`` still reads the old name (a policy file or stored revision
    that says ``proxy``), and the old section's settings the proxy alone used.
    """

    max_argument_bytes: Annotated[ByteSize, Field(gt=0)] = 64 * 1024


def _read_legacy_proxy(legacy: object, stored: bool) -> dict[str, object]:
    """The settings of an old ``mcp.proxy`` section, as ``mcp.limits`` takes them.

    ``worker_access`` and ``worker_tools`` let research code call MCP servers through the
    proxy. With the proxy retired (D98, 2026-10-26) research code has no MCP access: a
    policy may still say ``worker_access: false`` and ``worker_tools: inherit``, the
    defaults, and is refused if it sets anything else. A stored revision read again is
    read with the defaults instead. ``max_response_bytes`` and ``binary_results`` are
    read by nothing and dropped; anything else is left for ``McpLimits`` to refuse."""
    if not isinstance(legacy, dict):
        raise ValueError("mcp.proxy must be a mapping (it is now mcp.limits)")
    fields = cast("dict[str, object]", dict(cast("dict[object, object]", legacy)))
    access, tools = fields.get("worker_access", False), fields.get("worker_tools", "inherit")
    if not (access is False and tools == "inherit") and not stored:
        raise ValueError(RETIRED_WORKER_ACCESS)
    return {
        key: value
        for key, value in fields.items()
        if key not in ("worker_access", "worker_tools", *LEGACY_PROXY_SETTINGS)
    }


InspectionName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,39}$")]
"""A pattern's name: it becomes part of a reason code (``answer_blocked_<name>``)."""
MAX_INSPECTION_REGEX: Final = 512
"""The longest regular expression an inspection pattern may have, in characters."""
MAX_INSPECTION_PATTERNS: Final = 64


def _check_inspection_regex(value: str) -> str:
    """Compile an inspection pattern with RE2, which matches in time linear in its input
    (answers come from MCP servers) and refuses what it cannot: backreferences and
    lookaround."""
    compile_linear(value)
    return value


InspectionRegex = Annotated[
    str,
    StringConstraints(min_length=1, max_length=MAX_INSPECTION_REGEX),
    AfterValidator(_check_inspection_regex),
]


class InspectionPattern(StrictModel):
    """A pattern the policy middleware looks for in MCP answers on the direct path (D98):
    a match is a finding in the answer's record; ``alert`` also writes an
    ``mcp-answer-alert`` record, and ``block`` withholds the answer (a JSON answer is
    refused, an event stream cut at the piece that matched). ``servers`` limits it to some
    declared servers; without it, it applies to every one. Matched with RE2 (linear time:
    no backreferences or lookaround), case-sensitive unless the pattern says ``(?i)``."""

    name: InspectionName
    regex: InspectionRegex
    action: Literal["alert", "block"] = "alert"
    servers: tuple[Name, ...] | None = None


class McpInspection(StrictModel):
    """MCP traffic inspection's patterns (docs/POLICY-MIDDLEWARE.md, "MCP traffic
    inspection"). The deployment's patterns (the middleware's settings) and the shipped
    defaults apply unless the project's name the same pattern, which replaces them;
    ``defaults: false`` drops the shipped defaults for the project."""

    defaults: StrictBool = True
    patterns: tuple[InspectionPattern, ...] = Field(default=(), max_length=MAX_INSPECTION_PATTERNS)

    @model_validator(mode="after")
    def _unique_names(self) -> Self:
        names = [pattern.name for pattern in self.patterns]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"inspection pattern names must be unique: {', '.join(duplicates)}")
        return self


class Mcp(StrictModel):
    """MCP servers, reached by the agent runtime's own client through OpenShell's native
    rules and the policy middleware (D98), and their limits."""

    limits: McpLimits = McpLimits()
    """Request limits (the section's name until 2026-10-31 was ``proxy``)."""
    inspection: McpInspection = McpInspection()
    """Pattern checks on the answers the policy middleware inspects (D98's direct path)."""
    servers: dict[Name, McpServer] = Field(default_factory=dict[str, McpServer])
    effects: ClassActions = Field(default_factory=ClassActions)
    """Cross-server per-class actions and grant ceilings, over the shipped defaults (D97)."""
    browser_automation: Literal["disabled", "enabled"] = "disabled"
    """Whether ``browse`` calls may happen at all: disabled, they are denied (D96)."""

    @model_validator(mode="before")
    @classmethod
    def _read_old_proxy_name(cls, data: object, info: ValidationInfo) -> object:
        """Read ``proxy``, this section's name until 2026-10-31, as ``limits``, so that
        policy files and stored revisions written before still load."""
        if not isinstance(data, dict):
            return data
        fields = cast("dict[str, object]", dict(cast("dict[object, object]", data)))
        if "proxy" not in fields:
            return fields
        if "limits" in fields:
            raise ValueError("mcp sets both proxy (the old name) and limits: keep limits")
        context = info.context
        stored = isinstance(context, dict) and bool(cast("dict[str, object]", context).get(STORED))
        fields["limits"] = _read_legacy_proxy(fields.pop("proxy"), stored)
        return fields

    @model_validator(mode="after")
    def _inspected_servers_declared(self) -> Self:
        unknown = sorted(
            {
                server
                for pattern in self.inspection.patterns
                for server in pattern.servers or ()
                if server not in self.servers
            }
        )
        if unknown:
            raise ValueError(f"inspection patterns name undeclared servers: {', '.join(unknown)}")
        return self

    @model_validator(mode="after")
    def _browse_needs_automation(self) -> Self:
        if self.browser_automation == "disabled" and (
            EffectClass.BROWSE in self.effects
            or any(EffectClass.BROWSE in server.effects for server in self.servers.values())
        ):
            raise ValueError("effects for browse need browser_automation: enabled")
        return self


@dataclass(frozen=True, slots=True)
class ListedHost:
    """An entry of a network allowlist: an exact host, ``*.suffix`` or an address range."""

    pattern: HostPattern | None
    network: ipaddress.IPv4Network | ipaddress.IPv6Network | None = None

    @classmethod
    def parse(cls, raw: str) -> ListedHost:
        """Parse an entry as written. Raises ValueError."""
        if "/" in raw:
            return cls(None, ipaddress.ip_network(raw, strict=True))
        pattern = HostPattern.parse(raw)
        if pattern.kind is HostKind.ANY:
            raise ValueError("'*' lists every host; use network: open-reads instead")
        return cls(pattern)

    def matches(self, host: str) -> bool:
        """Whether a normalized host is listed."""
        if self.network is not None:
            address = parse_ip(host)
            return address is not None and address in self.network
        return self.pattern is not None and self.pattern.matches(host)

    def __str__(self) -> str:
        return str(self.network if self.network is not None else self.pattern)


def _parse_listed(value: object) -> ListedHost:
    if isinstance(value, ListedHost):
        return value
    if not isinstance(value, str):
        raise ValueError("allowlist entries must be strings")
    return ListedHost.parse(value)


ListedHostField = Annotated[
    ListedHost,
    PlainValidator(_parse_listed),
    PlainSerializer(str, return_type=str),
    WithJsonSchema({"type": "string"}),
]


class Lockdown(StrictModel):
    """Per-project lockdown modes, set by the admin (D95).

    ``network: allowlist`` lets HTTP and git reach only the listed hosts, domains
    (``*.suffix``) and address ranges; a request elsewhere takes ``unlisted``, whatever the
    rules say. ``mcp: locked`` makes only tools the policy names callable, so a tool a server
    adds is unavailable until it is named.
    """

    network: Literal["open-reads", "allowlist"] = "open-reads"
    hosts: tuple[ListedHostField, ...] = ()
    unlisted: Literal[Action.DENY, Action.ESCALATE] = Action.DENY
    mcp: Literal["declared", "locked"] = "declared"

    @model_validator(mode="after")
    def _hosts_need_allowlist(self) -> Self:
        if self.network != "allowlist" and (self.hosts or self.unlisted is not Action.DENY):
            raise ValueError("hosts and unlisted apply only to network: allowlist")
        return self

    def listed(self, host: str) -> bool:
        """Whether network traffic may reach a normalized host under this lockdown."""
        return self.network != "allowlist" or any(entry.matches(host) for entry in self.hosts)


def _parse_credential_host(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("credential hosts must be strings")
    if "*" in value:
        raise ValueError(
            f"credential host {value!r}: name each host exactly; a wildcard would send the "
            "credential to every matching host"
        )
    host = normalize_host(value)
    if parse_ip(host) is not None:
        raise ValueError(f"credential host {value!r}: name the host, not an address")
    return host


CredentialHost = Annotated[
    str, PlainValidator(_parse_credential_host), WithJsonSchema({"type": "string"})
]


class ProviderRef(StrictModel):
    """A worker-visible OpenShell provider (placeholders only).

    ``hosts`` are the only destinations its credential may reach, on port 443:
    the compiled sandbox policy binds the credential to each of them, and
    OpenShell substitutes it nowhere else.
    """

    name: Name
    profile: Annotated[str, StringConstraints(min_length=1)]
    hosts: Annotated[tuple[CredentialHost, ...], Field(min_length=1)]
    scope_note: str = ""

    @model_validator(mode="after")
    def _unique_hosts(self) -> Self:
        if len(self.hosts) != len(set(self.hosts)):
            raise ValueError(f"provider {self.name!r} lists a host twice")
        return self


class Credentials(StrictModel):
    """Worker-visible credentials."""

    providers: tuple[ProviderRef, ...] = ()

    @model_validator(mode="after")
    def _unique_names(self) -> Self:
        names = [provider.name for provider in self.providers]
        if len(names) != len(set(names)):
            raise ValueError("provider names must be unique")
        hosts = [host for provider in self.providers for host in provider.hosts]
        shared = sorted({host for host in hosts if hosts.count(host) > 1})
        if shared:
            # OpenShell binds one credential per endpoint.
            raise ValueError(f"hosts bound to more than one provider: {', '.join(shared)}")
        return self

    @property
    def hosts(self) -> frozenset[str]:
        """Every host a provider credential is bound to: requests there may carry one."""
        return frozenset(host for provider in self.providers for host in provider.hosts)


class SharedData(StrictModel):
    """Writes to the project's shared data."""

    writes: Literal["allow_with_conflict_check", "escalate", "deny"] = "allow_with_conflict_check"


class DataClass(StrEnum):
    """Data classes from the threat model (D50)."""

    PUBLIC = "public"
    PROJECT_PRIVATE = "project-private"
    EMBARGOED = "embargoed"
    RESTRICTED_DATASET = "restricted-dataset"


class Data(StrictModel):
    """Data classification defaults."""

    default_class: DataClass = DataClass.PROJECT_PRIVATE


class ProjectPolicy(StrictModel):
    """A project policy file."""

    api_version: Literal["sandbox-science/v0alpha1"] = Field(alias="apiVersion")
    kind: Literal["ProjectPolicy"]
    metadata: Metadata
    defaults: Defaults = Defaults()
    escalation: Escalation = Escalation()
    resources: Resources = Resources()
    packages: Packages = Packages()
    network: Network = Network()
    monitors: tuple[MonitorRule, ...] = ()
    mcp: Mcp = Mcp()
    credentials: Credentials = Credentials()
    shared_data: SharedData = SharedData()
    data: Data = Data()
    lockdown: Lockdown = Lockdown()
    detection: Detection = Detection()

    @model_validator(mode="after")
    def _unique_rule_names(self) -> Self:
        names = [rule.name for rule in self.network.rules] + [rule.name for rule in self.monitors]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"rule names must be unique: {', '.join(duplicates)}")
        return self
