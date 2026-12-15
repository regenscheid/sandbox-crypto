# SPDX-License-Identifier: MIT
"""The launcher's config file, ``sandbox-science.toml`` (docs/QUICKSTART.md).

```toml
state_dir = "~/.local/state/sandbox-science"

[[projects]]
id = "crypto"
profile = "minimal"
sessions = ["main"]
skills = ["crypto"]

[model]
# Example only: put the real endpoint in a private config outside the checkout.
url = "https://gateway.example.invalid/v1"
name = "sandbox-orchestrator"
api_key_file = "~/.config/sandbox-science/secrets/litellm-harness.key"

[worker]
policy = "examples/policy.yaml"

[workspace]
static = "web/workspace/dist"

[skills]
embedding_model = "embed"   # optional: the gateway's embedding alias
metadata_model = "main"     # optional: the alias of the import's pass over the catalog
source_hosts = ["github.com"]   # optional: hosts managed skill sources are fetched from

[skills.packs.crypto]
git = "https://github.com/OWNER/REPO"   # or archive = "pack.tar.gz"
ref = "main"                            # optional: the default branch otherwise

[openshell]
cli = "~/.local/opt/openshell-<version>/bin/openshell"
python = "/opt/sandbox-science/bin/python"
isolation_tier = 3

[openshell.environments]
policy_store = "~/.local/state/openshell-lab/middleware/state"
targets = "~/.local/state/openshell-lab/targets.yaml"
ceiling = "~/.local/state/openshell-lab/middleware/pool-ceiling.yaml"
profiles = { minimal = "sandbox-science/minimal:02f85b3" }
```

A relative path is against the file's directory, and ``~`` is the user's home. Every
address is a loopback one. ``[openshell]`` is the worker's own table (docs/WORKER.md):
the launcher passes it on with its paths made absolute, and runs its own OpenShell
commands with its ``cli`` and ``env``. The model's key file is only named here: the
launcher never reads it, and gives its path to the run service. Nor does it open
``[mcp_direct] provider_env_file``: a process of its own does (access_provider.py).

``[mcp_direct]`` is a deployment's MCP configuration (D98). ``[mcp_proxy]``, the MCP
proxy's, is refused since the proxy retired (2026-10-26): ``sandbox-science
migrate-mcp-config`` rewrites it (docs/MCP-CONNECTORS.md, "Migrating from [mcp_proxy]").
"""

from __future__ import annotations

import ipaddress
import re
import tomllib
from datetime import date
from pathlib import Path
from typing import Annotated, Literal, Self, cast
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from sandbox_science.contracts import project_id_label_problem
from sandbox_science.contracts.managed_connectors import (
    HeaderName,
    OperatorProviderName,
    ProviderKey,
    Scheme,
    ServerName,
)
from sandbox_science.policy.evaluate import DEFAULT_FLOOR

from .access_provider import PROVIDER

Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
_SERVER = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
IndexKey = Annotated[str, StringConstraints(pattern=rf"^{_SERVER}(?:/{_SERVER})?$")]
"""A server in the agent's tool index: one of ``servers``, or ``SERVER/BEHIND`` for one
behind it, the server a tool's name starts with (``crypto-research-mcp/e-print-mcp``)."""


def _said(text: str) -> str:
    if not text.strip():
        raise ValueError("says nothing")
    return text


Variable = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


CLUSTER_SERVICES = "cluster_services"
"""Validation context key, holding a Kubernetes site's cluster DNS domain: its model
gateway may be an http Service name, ``.svc`` or ``.svc.<domain>``."""


class LauncherError(Exception):
    """What the launcher refuses, with a message for the user."""


class ReportRefusedError(LauncherError):
    """Control refused a report (409): it will not take it however often it is told."""


def error_text(exc: BaseException, limit: int = 512) -> str:
    """``exc``'s message, at most ``limit`` characters and never blank: an exception that
    says nothing (a timeout from ``asyncio.wait_for``, for one) is named by its type."""
    said = " ".join(str(exc).split())
    if not said:
        said = f"{type(exc).__name__} (no error text)"
    return said[:limit]


def _path(value: Path, info: ValidationInfo) -> Path:
    """``value`` with ``~`` expanded, against the config file's directory if relative."""
    context = cast(dict[str, Path], info.context or {})
    return context.get("base", Path.cwd()) / value.expanduser()


ConfigPath = Annotated[Path, AfterValidator(_path)]


def _command(value: str, info: ValidationInfo) -> str:
    """A command with a ``/`` in it, or starting with ``~``, is a path, against the file."""
    if "/" in value or value.startswith("~"):
        return str(_path(Path(value), info))
    return value


def split(address: str) -> tuple[str, int]:
    """An address's host and port, as ``_loopback`` checked them."""
    host, _, port = address.rpartition(":")
    return host, int(port)


def _loopback(value: str) -> str:
    """``value`` as ``host:port`` with the port as a plain number, on a loopback address."""
    host, colon, port = value.rpartition(":")
    if not colon or not (port.isascii() and port.isdigit()) or not 0 < int(port) < 65536:
        raise ValueError(f"{value!r} is not host:port, with a port from 1 to 65535")
    try:
        loopback = ipaddress.IPv4Address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ValueError(
            f"{value!r} is not on loopback: everything the launcher starts listens on this "
            "computer only, at an address such as 127.0.0.1:8200"
        )
    return f"{host}:{int(port)}"


Listen = Annotated[str, AfterValidator(_loopback)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


ApiKind = Literal["chat", "responses", "messages"]
"""The adapters the run service has (``--api ALIAS=KIND``)."""


class ThinkingReplayConfig(_Strict):
    """Claude's thinking sent back (docs/specs/context-management.md, CM-39), on the
    gateway image a CM-F30 run verified: that image's digest as deployed, the version
    its ``x-litellm-version`` header reports, the run's date and its ID."""

    image: str = Field(min_length=1, max_length=256)
    version: str = Field(min_length=1, max_length=256)
    verified: date
    run: str = Field(min_length=1, max_length=256)


class ModelConfig(_Strict):
    url: str
    """The OpenAI-compatible gateway, such as LiteLLM."""
    name: str = Field(min_length=1)
    """The model alias the main agent uses."""
    api_key_file: ConfigPath
    reviewer: str | None = Field(default=None, min_length=1)
    """The reviewer's alias, for reviews and the workspace's math repairs; none by default."""
    review_token_budget: int | None = Field(default=None, ge=1024, le=4000000)
    """The tokens one consistency review may use; the run service's default when unset."""
    review_calls_per_hour: int | None = Field(default=None, ge=1, le=10000)
    """The reviewer calls a project may make in an hour; the run service's default when
    unset."""
    final_review: Literal["after", "hold"] | None = None
    """When a run's final answer reaches the user: ``after``, when the agent gives it, its
    final review running after; ``hold``, after the final review and the turn answering
    its findings. The run service's default (``after``) when unset."""
    watcher: str | None = Field(default=None, min_length=1)
    """The job watcher's alias, for its check-ins on long jobs; it may be the main
    agent's. None by default: no check-ins."""
    watcher_calls_per_hour: int | None = Field(default=None, ge=1, le=10000)
    """The watcher calls a project may make in an hour; the run service's default (60)
    when unset."""
    watcher_first_check: float | None = Field(default=None, gt=0)
    """Seconds into a job before its first check-in; the run service's default (300)
    when unset."""
    watcher_interval: float | None = Field(default=None, gt=0)
    """Seconds between check-ins; the run service's default (1,800) when unset."""
    delegated: str | None = Field(default=None, min_length=1)
    """The alias delegated runs call; the main agent's when unset."""
    api: dict[Annotated[str, StringConstraints(min_length=1)], ApiKind] = Field(
        default_factory=dict[str, ApiKind]
    )
    """The gateway API the run service calls each alias through, in any role
    (docs/specs/context-management.md, CM-41): ``chat`` (``/chat/completions``),
    ``responses`` (``/v1/responses``, GPT's Responses API, with its reasoning sent back,
    CM-40) or ``messages`` (``/v1/messages``, Claude's Messages API with its progress
    notes, CM-38). An alias it leaves out takes ``messages`` when the gateway lists its
    provider as ``anthropic``, else ``default_api``; the run service chooses as it
    starts, since only it reaches the gateway."""
    default_api: ApiKind = "chat"
    """The API of an alias ``api`` leaves out that the gateway does not list as
    Anthropic's."""
    reasoning_effort: dict[str, str] = Field(default_factory=dict[str, str], max_length=7)
    """Requested effort by caller role. Omitted roles retain provider defaults; the
    launcher's effective profile defaults a configured reviewer to ``medium``, whatever
    its API, since every API takes an effort."""

    messages_reasoning_effort: dict[str, str] = Field(default_factory=dict[str, str], max_length=7)
    """Requested effort by caller role for an alias called through ``messages``, in place
    of ``reasoning_effort``'s: a default that differs there, such as the Kubernetes
    bundle's ``high`` for the research roles. Empty by default."""

    def effective_efforts(self) -> dict[str, str]:
        result = dict(self.reasoning_effort)
        if self.reviewer:
            result.setdefault("reviewer", "medium")
        return result

    @field_validator("reasoning_effort", "messages_reasoning_effort")
    @classmethod
    def _efforts(cls, values: dict[str, str]) -> dict[str, str]:
        roles = {"main", "delegated", "reviewer", "watcher", "fold", "overview", "skills_metadata"}
        for role, value in values.items():
            if role not in roles or re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", value) is None:
                raise ValueError("reasoning_effort requires a known role and bounded effort name")
        return values

    images: list[Annotated[str, StringConstraints(min_length=1)]] = Field(
        default_factory=list[str], max_length=64
    )
    """Aliases whose models accept images, whatever the gateway's model information says:
    their runs are offered ``view_image`` (docs/specs/figures.md, FG-33). Without them, a
    run is offered it when the gateway says its model accepts images."""
    thinking_replay: ThinkingReplayConfig | None = None
    """Claude's thinking sent back on the gateway image a CM-F30 run verified (CM-39),
    for the aliases called through ``messages``; off by default, until a LiteLLM release
    with its thinking fixes passes it."""
    refusal_fallback: dict[
        Annotated[str, StringConstraints(min_length=1, max_length=200)],
        Annotated[str, StringConstraints(min_length=1, max_length=200)],
    ] = Field(default_factory=dict[str, str], max_length=128)
    """Each Claude alias's fallback alias (docs/specs/context-management.md, CM-42a): when
    the alias's model declines a call (``stop_reason: "refusal"``), the same request goes
    once to the fallback, and the rest of the run stays on it. An alias without one ends
    the run ``model_refused``. Empty by default."""

    @field_validator("refusal_fallback")
    @classmethod
    def _fallbacks(cls, values: dict[str, str]) -> dict[str, str]:
        if any(alias == fallback for alias, fallback in values.items()):
            raise ValueError("an alias's refusal fallback is another alias")
        return values

    daily_cost_limit: float | None = Field(default=None, ge=0, le=1_000_000_000)
    """What each project's runs may cost over a rolling 24 hours, as the gateway reports
    it, in its currency (normally USD); ``up`` sets it for each project. Unset, as by
    default, ``up`` leaves each project's limit as it is: none, unless one was set."""

    @field_validator("url")
    @classmethod
    def _gateway(cls, value: str, info: ValidationInfo) -> str:
        parts = urlsplit(value)
        host = parts.hostname or ""
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = False  # a name, which could resolve anywhere: https only
        # A Kubernetes site (kubernetes_site.py) may reach an in-cluster gateway by its
        # Service name over the Pod network, which only that cluster's DNS resolves.
        context = cast(dict[str, object], info.context or {})
        domain = context.get(CLUSTER_SERVICES)
        cluster = isinstance(domain, str) and host.endswith((".svc", f".svc.{domain}"))
        if (parts.scheme == "https" and host) or (parts.scheme == "http" and (local or cluster)):
            return value
        raise ValueError(
            "the model gateway's URL is https, or http on a loopback IP address such as "
            "127.0.0.1: the key would go to it in the clear"
        )


class SessionConfig(_Strict):
    id: Identifier
    dedicated: bool = False
    """In an environment of its own, from the project's profile, rather than the project's
    default environment. A session keeps the mode it was first opened in."""


def _sessions(value: object) -> object:
    """A session named alone is one in the project's default environment."""
    if isinstance(value, list | tuple):
        items = cast(list[object] | tuple[object, ...], value)
        return [{"id": item} if isinstance(item, str) else item for item in items]
    return value


SourceName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")]
"""A skill pack's source name, as its skills' IDs start (``crypto/...``)."""


def _origin(value: str, info: ValidationInfo) -> str:
    """A URL (``scheme://...``, or ``host:path`` as ssh takes it) stays as it is; anything
    else is a repository's path, against the config file."""
    if "://" in value or ":" in value.partition("/")[0]:
        return value
    return str(_path(Path(value), info))


def _alias(value: str) -> str:
    """An alias the control store can keep, as the harness's flags check it."""
    if len(value.encode()) > 200:
        raise ValueError("an alias of at most 200 bytes")
    return value


class SkillPackConfig(_Strict):
    """A skill pack the projects use (docs/SKILLS.md): from git or an archive."""

    git: Annotated[str, StringConstraints(min_length=1), AfterValidator(_origin)] | None = None
    """A git URL, or a repository's path."""
    ref: str | None = Field(default=None, min_length=1)
    """A branch, a tag or a full commit hash; the default branch when unset."""
    archive: ConfigPath | None = None
    """A ``.tar``, ``.tar.gz`` or ``.zip`` file."""
    path: str | None = Field(default=None, min_length=1)
    """The skills' directory in the pack; ``skills/`` if there, else the top."""

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.git is None) == (self.archive is None):
            raise ValueError("a pack names git or archive, not both")
        if self.ref is not None and self.git is None:
            raise ValueError("ref goes with git")
        return self


class SkillsConfig(_Strict):
    packs: dict[SourceName, SkillPackConfig] = Field(default_factory=dict[str, SkillPackConfig])
    """By source name. ``up`` imports each once and pins it in the projects that name it;
    ``up --update-skills`` and ``sandbox-science skills update`` fetch them again."""
    embedding_model: Annotated[str, AfterValidator(_alias)] | None = Field(
        default=None, min_length=1
    )
    """The gateway's embedding alias, of at most 200 bytes: imports embed the skills, and
    runs compare them with what they search for by meaning as well as words. None by
    default: words only."""
    metadata_model: Annotated[str, AfterValidator(_alias)] | None = Field(
        default=None, min_length=1
    )
    """The gateway's model alias, of at most 200 bytes, for the import's pass that derives
    topics, entry skills, short descriptions and bindings from a pack's catalog. None by
    default: no pass."""
    pass_env: tuple[Variable, ...] = ()
    """Environment variables the import's git gets besides the usual few and the run
    service's ``pass_env``, such as ``SSH_AUTH_SOCK`` for an ssh URL."""
    source_hosts: tuple[
        Annotated[str, StringConstraints(pattern=r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")],
        ...,
    ] = Field(default=(), max_length=64)
    """The hosts a managed skill source may be fetched from, with the user's git: the
    host's helper policy (docs/specs/managed-connectors-and-skills.md, MC-35); ``up`` is
    its approval. None by default: every managed source waits for its host."""
    pass_budget: Annotated[int, Field(strict=True, ge=1, le=100_000_000)] = 100_000
    """Tokens a managed fetch's import pass may take by its estimate (MC-39): the owner
    accepted 100,000, near which its own crypto packs sit (about 93,000); a pack past it is
    imported without derived metadata."""

    @field_validator("packs")
    @classmethod
    def _reserved(cls, value: dict[str, SkillPackConfig]) -> dict[str, SkillPackConfig]:
        if "builtin" in value:
            raise ValueError("builtin names the platform's own skills, which every project has")
        return value


class ProjectConfig(_Strict):
    id: Identifier
    """At most 63 characters, so that it can label the agent runtime's sandbox
    (``project_id_label_problem``)."""
    profile: Identifier
    """The base profile of the project's environments: a key of ``openshell.environments
    .profiles``."""
    sessions: Annotated[tuple[SessionConfig, ...], BeforeValidator(_sessions)] = (
        SessionConfig(id="main"),
    )
    """Sessions opened for chat: a name, or ``{ id = "...", dedicated = true }``."""
    skills: tuple[SourceName, ...] = ()
    """The packs of ``[skills.packs]`` the project pins, besides the built-in skills."""

    @field_validator("id")
    @classmethod
    def _fits_a_label(cls, value: str) -> str:
        problem = project_id_label_problem(value)
        if problem is not None:
            raise ValueError(
                f"{problem}. A project already in the state directory under this ID cannot be "
                "renamed (there is no rename tool): list a new project with a shorter ID "
                "instead, and leave this one out"
            )
        return value


class WorkerConfig(_Strict):
    listen: Listen = "127.0.0.1:8100"
    pool_id: Identifier = "local"
    policy: ConfigPath
    """The project policy granted to every project."""
    log_level: Literal["debug", "info", "warning", "error"] = "info"
    pass_env: tuple[Variable, ...] = ()
    """Environment variables this part gets besides the usual few (``PATH``, ``HOME``, the
    locale, proxies and CA settings). Never a secret: the parts run in the control zone
    (docs/THREAT-MODEL.md), which holds no engine or cluster credentials."""
    unit: ConfigPath | None = None
    """The config of the worker-side unit (docs/UNIT.md) that runs the worker with the policy
    middleware and the package cache, started apart because the OpenShell gateway checks
    the middleware when it starts. With it, ``up`` starts no worker: it waits for the unit
    to be healthy, watches it, and never stops it. The unit's ``[worker]`` section must be
    ``settings_file`` naming the worker settings ``sandbox-science prepare`` writes. Unset:
    ``up`` starts the worker alone, as before."""


class RunServiceConfig(_Strict):
    context_ceiling: int | None = Field(default=None, gt=0)
    """Context tokens before the provider limit caps them; unset keeps 600,000.
    This controls folding, not the run's cumulative token or monetary budget."""
    max_turns: int | None = Field(default=None, ge=0, le=100_000)
    """The model calls a main run makes before it pauses and asks the user to continue for
    another block of as many, or to stop: a check-in, not a bound on its work. Unset or 0:
    the run service's default, 2,000."""
    run_share: int | None = Field(default=None, ge=1, le=100)
    """The percent of a project's daily cost limit one run may use, when the project has
    a limit; none when unset."""
    context_mode: Literal["folds", "skeleton", "provider_compaction"] = "folds"
    """How every run's older work is condensed (docs/specs/context-management.md, CM-2a):
    ``folds``; ``skeleton``, folds without the enrichment call; or
    ``provider_compaction``, Anthropic's server-side compaction in place of folds, for
    Claude aliases called through the Messages API only, and not with ``[orchestrator]``
    (CM-38b)."""
    compaction_trigger: int | None = Field(default=None, ge=50_000)
    """The provider_compaction mode's trigger in input tokens; unset, 0.75 of the run's
    ceiling, where folds would start."""
    math_checks: ConfigPath | None = None
    """The math checker's build, ``web/workspace/dist-math`` after ``npm run build:math``:
    with it, the run service checks the documents' formulas, and their charts with the
    figure checker it holds (``figures``); without it, every formula shows "renderer
    unavailable" and every chart's check is unavailable."""
    node: Annotated[str, AfterValidator(_command)] = "node"
    """Node 22.12 or newer, for the math checks: a path, or a name on ``PATH``."""
    pass_env: tuple[Variable, ...] = ()
    """Environment variables this part gets besides the usual few (``PATH``, ``HOME``, the
    locale, proxies and CA settings). Never a secret: the parts run in the control zone
    (docs/THREAT-MODEL.md), which holds no engine or cluster credentials."""

    @model_validator(mode="after")
    def _trigger_with_compaction(self) -> Self:
        if self.compaction_trigger is not None and self.context_mode != "provider_compaction":
            raise ValueError("compaction_trigger is the provider_compaction context mode's")
        return self


class WorkspaceConfig(_Strict):
    listen: Listen = "127.0.0.1:8200"
    preview_listen: Listen | None = None
    """The PDF viewer's origin; by default the next port on the same address."""
    preview_name: str | None = None
    """The host name the viewer's origin is given by: ``localhost`` or its listen address.
    By default ``localhost`` when it listens on 127.0.0.1: another site from the
    workspace's ``127.0.0.1``, so a browser may run its frames in a process of their own
    (docs/specs/figures.md, FG-17); otherwise its listen address."""
    static: ConfigPath
    """The web app's build: ``web/workspace/dist`` after ``npm run build``."""
    pass_env: tuple[Variable, ...] = ()
    """Environment variables this part gets besides the usual few (``PATH``, ``HOME``, the
    locale, proxies and CA settings). Never a secret: the parts run in the control zone
    (docs/THREAT-MODEL.md), which holds no engine or cluster credentials."""

    def preview(self) -> str:
        if self.preview_listen is not None:
            return self.preview_listen
        host, port = split(self.listen)
        return f"{host}:{port + 1}"

    @model_validator(mode="after")
    def _preview(self) -> Self:
        if self.preview_listen is None and split(self.listen)[1] == 65535:
            raise ValueError("listen's next port is not a port: set preview_listen")
        address = split(self.preview())[0]
        if self.preview_name not in (None, "localhost", address):
            raise ValueError(f"preview_name is localhost or {address}, where the viewer listens")
        return self


class EnvironmentsConfig(BaseModel):
    """The worker's ``[openshell.environments]``; keys not named here pass on as they are."""

    model_config = ConfigDict(extra="allow", frozen=True)
    policy_store: ConfigPath
    targets: ConfigPath
    ceiling: ConfigPath
    event_store: ConfigPath | None = None
    profiles: dict[Identifier, str] = Field(min_length=1)


class OpenShellConfig(BaseModel):
    """The worker's ``[openshell]``; keys not named here pass on as they are."""

    model_config = ConfigDict(extra="allow", frozen=True)
    cli: str = "openshell"
    env: dict[str, str] = Field(default_factory=dict[str, str])
    """What the OpenShell CLI needs to reach the gateway, such as ``XDG_CONFIG_HOME``."""
    environments: EnvironmentsConfig

    @field_validator("cli")
    @classmethod
    def _cli(cls, value: str, info: ValidationInfo) -> str:
        if "/" in value or value.startswith("~"):
            return str(_path(Path(value), info))
        return value

    @field_validator("env")
    @classmethod
    def _paths(cls, value: dict[str, str], info: ValidationInfo) -> dict[str, str]:
        """A value with a ``/`` in it, or that starts with ``~``, is a path: absolute, so
        that every part reaches the same gateway, whatever its working directory. A URL
        (``scheme://...``) is not a path, and stays as it is."""
        return {
            key: str(_path(Path(item), info))
            if ("/" in item or item.startswith("~")) and "://" not in item
            else item
            for key, item in value.items()
        }


MAX_CONNECTORS = 32
"""The most projects one deployment gives connector sandboxes (CS-1)."""
DEFAULT_CONNECTORS = 8
"""How many projects get connector sandboxes at most, unless ``max_connectors`` says."""


RETIRED_PROXY = (
    "[mcp_proxy] is retired: the MCP proxy retired on 2026-10-26 (D98), and the agent "
    "runtime's own client reaches the servers, configured by [mcp_direct]. Run "
    "sandbox-science migrate-mcp-config CONFIG to rewrite it (docs/MCP-CONNECTORS.md, "
    '"Migrating from [mcp_proxy]")'
)
"""Why a config with ``[mcp_proxy]`` is refused, and what replaces it."""


def _auth_host(host: str) -> str:
    """An auth host as the floor admits it: a name, not an IP address, and none the floor
    denies (loopback, metadata, the platform's own names, MC-13)."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError(f"{host}: an auth host is a name, not an IP address")
    if (why := DEFAULT_FLOOR.check_host(host)) is not None:
        raise ValueError(f"{host}: the floor denies it ({why})")
    return host


class McpDirectServer(_Strict):
    """A server the projects' connector sandboxes reach (D98,
    docs/specs/connector-sandboxes.md)."""

    url: str | None = Field(default=None, pattern=r"^https?://[\x21-\x7e]{1,2040}$")
    """Its URL: by default the project policy's, which it must equal when given."""
    credentials: dict[HeaderName, ProviderKey] = Field(
        default_factory=dict[str, str], max_length=16
    )
    """Each credential header, and the environment variable in a connector sandbox that
    holds its OpenShell placeholder: the provider's, never a value. Both as the managed
    records and the policy take them (``contracts.managed_connectors``), since ``up`` makes
    records of them."""
    scheme: Scheme | None = None
    """A bearer server's scheme, which its connector sends before the placeholder, as
    ``<scheme> <placeholder>`` (docs/specs/managed-connectors-and-skills.md, MC-24): a
    managed record's, which the owners take."""
    projects: tuple[Identifier, ...] | None = Field(default=None, min_length=1)
    """The connector projects this server is for, a narrowing of ``[mcp_direct] projects``;
    by default every one."""


class McpDirectConfig(_Strict):
    """The deployment's MCP configuration (D98, docs/MCP-CONNECTORS.md): the agent's
    connector calls, each made by its project's connector sandbox
    (docs/specs/connector-sandboxes.md), through OpenShell's native ``protocol: mcp`` rules
    and the policy middleware. For each project ``projects`` names, ``up`` compiles a
    connector sandbox's egress to these servers from the project's policy revision in force
    (``compile_connector_egress``), attaches the ``providers`` its endpoints bind, and binds
    it to that revision. Needs ``[orchestrator]``.
    """

    servers: dict[ServerName, McpDirectServer] = Field(min_length=1, max_length=64)
    """The MCP servers whose tools the agents get, each project's under its own policy."""
    projects: tuple[Identifier, ...] | None = Field(default=None, min_length=1)
    """The projects that get connector sandboxes, each a project of ``[[projects]]``."""
    project: Identifier | None = None
    """The one project of an older configuration, read as ``projects = [project]``."""
    max_connectors: int = Field(default=DEFAULT_CONNECTORS, ge=1, le=MAX_CONNECTORS)
    """At most this many projects get connector sandboxes (CS-1)."""
    providers: tuple[OperatorProviderName, ...] = Field(default=(), max_length=16)
    """The OpenShell providers with the servers' credentials, each attached to the connector
    sandboxes whose endpoints bind it: their processes hold its placeholders, never the
    values. None is named ``ss-mcp-…``, the registrar's own, so that no server's credential
    is written into one of these by its name."""
    about: dict[
        IndexKey, Annotated[str, StringConstraints(max_length=200), AfterValidator(_said)]
    ] = Field(default_factory=dict[str, str])
    """What each server is for, which the agent's tool index says, marked as the
    operator's, so the agent picks the right one (lab 39, B5):
    ``"crypto-research-mcp/e-print-mcp" = "IACR ePrint papers: ..."``."""
    index: tuple[IndexKey, ...] | None = Field(default=None, min_length=1)
    """The servers whose tools the index lists one by one, named as in ``about``; the
    others are found with a query. By default it lists every server's."""
    provider_env_file: ConfigPath | None = None
    """The owner's file with the Cloudflare Access service token of the provider
    ``crypto-research-mcp``. With it, ``up`` registers the provider from the file, in a
    process of its own, when the provider is missing, or with ``--refresh-provider``
    (the owner, 2026-10-15, for now). The launcher never opens the file."""
    provider_profile: ConfigPath | None = None
    """The provider's OpenShell profile, ``examples/openshell/profiles/cloudflare-access
    .yaml``, imported when the gateway has none yet; needed with ``provider_env_file``."""
    auth_hosts: tuple[
        Annotated[
            str,
            StringConstraints(pattern=r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$"),
            AfterValidator(_auth_host),
        ],
        ...,
    ] = Field(default=(), max_length=64)
    """The hosts a managed ``oauth`` server's discovery, registration, token and revocation
    requests may reach, over HTTPS on port 443, from the launcher's own process: the host's
    helper policy for them (docs/specs/managed-connectors-and-skills.md, MC-35, MC-52);
    ``up`` is its approval. None by default: every connection waits for its hosts. Each is
    a name the floor admits (no IP address, owner or platform name), and its addresses are
    checked at each request: one that resolves to an address that is not public is refused
    unless ``auth_private_hosts`` lists it."""
    auth_private_hosts: tuple[str, ...] = Field(default=(), max_length=64)
    """The auth hosts that may resolve to addresses that are not public (an authorization
    server on the operator's own network): each one of ``auth_hosts``. None by default."""

    @model_validator(mode="after")
    def _registered(self) -> Self:
        if self.project is not None and self.projects is not None:
            raise ValueError("mcp_direct names its projects in projects: leave project out")
        if stray := sorted(set(self.auth_private_hosts) - set(self.auth_hosts)):
            raise ValueError(f"auth_private_hosts names hosts auth_hosts does not: {stray}")
        if self.projects is not None and len(set(self.projects)) != len(self.projects):
            raise ValueError("mcp_direct.projects lists a project once")
        for name, server in self.servers.items():
            if server.projects is not None and self.projects is not None:
                outside = sorted(set(server.projects) - set(self.projects))
                if outside:
                    raise ValueError(
                        f"mcp_direct.servers.{name}.projects names projects mcp_direct.projects "
                        f"does not: {', '.join(outside)}"
                    )
        for key in (*self.about, *(self.index or ())):
            if key.partition("/")[0] not in self.servers:
                raise ValueError(
                    f"mcp_direct.about and index name one of mcp_direct.servers, or "
                    f"SERVER/BEHIND for one behind it: {key!r}"
                )
        if self.provider_env_file is not None:
            if self.provider_profile is None:
                raise ValueError(
                    "mcp_direct.provider_env_file needs provider_profile, the provider's "
                    "OpenShell profile (examples/openshell/profiles/cloudflare-access.yaml)"
                )
            if PROVIDER not in self.providers:
                raise ValueError(
                    f"mcp_direct.provider_env_file registers the provider {PROVIDER}, which "
                    "mcp_direct.providers must name"
                )
        return self


class OrchestratorConfig(_Strict):
    """The required separate runtime for normal launcher agent loops."""

    image: str = Field(min_length=1, max_length=512)
    revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    control_listen: Listen = "127.0.0.1:8202"
    connector_listen: Listen = "127.0.0.1:8203"
    """Control's connector listener, which only connector sandboxes' policies admit
    (docs/specs/connector-sandboxes.md, CS-9); with ``[mcp_direct]`` only."""
    python: str = "/opt/sandbox-science/bin/python"
    recover_infrastructure: bool = False
    """Restart owned services/agent VM and admit interrupted tree recovery."""


class CanariesConfig(_Strict):
    """Scheduled MCP canaries (D103, docs/MCP-CONNECTORS.md, "Canaries"): every ``interval``
    seconds, one bounded ``tools/list`` per server of each connector project, never a tool
    call. Off by default; on, it needs ``[mcp_direct]``: the control service asks each
    project's connector to list the servers it serves (``list_mcp_tools``)."""

    enabled: bool = False
    interval: float = Field(default=900.0, ge=60, le=86400)
    """Seconds between runs: 15 minutes by default."""


class LauncherConfig(_Strict):
    state_dir: ConfigPath = Field(
        default=Path("~/.local/state/sandbox-science"), validate_default=True
    )
    bin_dir: ConfigPath | None = None
    """Where the ``sandbox-science-*`` commands are; by default beside this one's Python."""
    start_timeout: float = Field(default=300.0, gt=0, le=3600)
    """Seconds each part has to become ready."""
    stop_timeout: float = Field(default=30.0, gt=0, le=600)
    """Seconds each part has to stop before it is killed."""
    projects: tuple[ProjectConfig, ...] = Field(min_length=1)
    model: ModelConfig
    worker: WorkerConfig
    run_service: RunServiceConfig = Field(default_factory=RunServiceConfig)
    workspace: WorkspaceConfig
    openshell: OpenShellConfig
    mcp_direct: McpDirectConfig | None = None
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    orchestrator: OrchestratorConfig | None = None
    canaries: CanariesConfig = Field(default_factory=CanariesConfig)

    @model_validator(mode="before")
    @classmethod
    def _no_proxy(cls, data: object) -> object:
        if isinstance(data, dict) and "mcp_proxy" in cast(dict[str, object], data):
            raise ValueError(RETIRED_PROXY)
        return cast(object, data)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        ids = [project.id for project in self.projects]
        if len(set(ids)) != len(ids):
            raise ValueError("each project is listed once")
        if self.run_service.context_mode == "provider_compaction" and self.orchestrator is not None:
            raise ValueError(
                "run_service.context_mode provider_compaction runs in the run service only, "
                "not in the confined agent runtime ([orchestrator])"
            )
        if self.canaries.enabled and self.mcp_direct is None:
            raise ValueError(
                "canaries list the servers through each project's connector sandbox: "
                "configure [mcp_direct], or leave canaries.enabled off"
            )
        if self.mcp_direct is not None:
            direct = self.mcp_direct
            if self.orchestrator is None:
                raise ValueError(
                    "mcp_direct's connector sandboxes are the confined runtime's: [orchestrator]"
                )
            if direct.projects is None and direct.project is None and len(ids) != 1:
                raise ValueError(
                    "mcp_direct.projects names the projects that get connector sandboxes, "
                    "each under its own policy: with several projects, nothing is chosen"
                )
            named = self.connector_projects()
            outside = [project for project in named if project not in ids]
            if outside:
                raise ValueError(
                    f"mcp_direct.projects names {', '.join(outside)}, not a project of [[projects]]"
                )
            if len(named) > direct.max_connectors:
                raise ValueError(
                    f"mcp_direct names {len(named)} projects for connector sandboxes, more than "
                    f"max_connectors ({direct.max_connectors})"
                )
            for name, server in direct.servers.items():
                stray = sorted(set(server.projects or ()) - set(named))
                if stray:
                    raise ValueError(
                        f"mcp_direct.servers.{name}.projects names {', '.join(stray)}, which "
                        "get no connector sandbox"
                    )
        profiles = self.openshell.environments.profiles
        for project in self.projects:
            if project.profile not in profiles:
                raise ValueError(
                    f"project {project.id}'s profile {project.profile!r} is not one of "
                    f"openshell.environments.profiles: {', '.join(sorted(profiles))}"
                )
            sessions = [session.id for session in project.sessions]
            if len(set(sessions)) != len(sessions):
                raise ValueError(f"project {project.id} lists a session twice")
            for pack in project.skills:
                if pack not in self.skills.packs:
                    raise ValueError(
                        f"project {project.id}'s skills names {pack!r}, which skills.packs does not"
                    )
        self._distinct(self.addresses())
        return self

    def addresses(self) -> dict[str, str]:
        """Each address the launcher's parts listen on, by what listens there."""
        addresses = {
            "worker": self.worker.listen,
            "workspace": self.workspace.listen,
            "workspace preview": self.workspace.preview(),
        }
        if self.orchestrator is not None:
            addresses["control capability service"] = self.orchestrator.control_listen
            if self.mcp_direct is not None:
                addresses["control's connector listener"] = self.orchestrator.connector_listen
        return addresses

    def connector_projects(self) -> tuple[str, ...]:
        """The projects that get connector sandboxes (CS-21): ``[mcp_direct] projects``, the
        one ``project`` of an older configuration, or the only project; none without
        ``[mcp_direct]``."""
        direct = self.mcp_direct
        if direct is None:
            return ()
        if direct.projects is not None:
            return direct.projects
        return (direct.project if direct.project is not None else self.projects[0].id,)

    def connector_notice(self) -> str | None:
        """What ``up`` says of an older ``[mcp_direct] project``, which it reads as
        ``projects``, so that nothing widens without the configuration naming it."""
        direct = self.mcp_direct
        if direct is None or direct.project is None:
            return None
        return (
            f"mcp_direct.project is read as projects = [{direct.project!r}]: write projects, "
            "the projects that get connector sandboxes"
        )

    def connector_servers(self, project: str) -> dict[str, McpDirectServer]:
        """The ``[mcp_direct.servers]`` named for ``project``'s connector, before its policy
        leaves any out (CS-22)."""
        if self.mcp_direct is None or project not in self.connector_projects():
            return {}
        return {
            name: server
            for name, server in self.mcp_direct.servers.items()
            if server.projects is None or project in server.projects
        }

    def mcp_project(self) -> str:
        """The one MCP project of the direct path the launcher took before connector
        sandboxes, whose runtime sandbox it bound to that project's revision: the first
        connector project, by default the only project (``orchestrator._binding``, which
        unbinds such a sandbox as it goes)."""
        named = self.connector_projects()
        return named[0] if named else self.projects[0].id

    @staticmethod
    def _distinct(addresses: dict[str, str]) -> None:
        seen: dict[str, str] = {}
        for name, address in addresses.items():
            if address in seen:
                raise ValueError(f"the {seen[address]} and the {name} both listen on {address}")
            seen[address] = name


def load_config(path: Path) -> LauncherConfig:
    """The config in ``path``, checked; LauncherError says what is wrong with it."""
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise LauncherError(
            f"no config file at {path}: docs/QUICKSTART.md shows one to start from"
        ) from None
    except (OSError, UnicodeDecodeError) as exc:
        raise LauncherError(f"cannot read {path}: {exc}") from None
    except tomllib.TOMLDecodeError as exc:
        raise LauncherError(f"{path} is not TOML: {exc}") from None
    if "mcp_proxy" in raw:
        raise LauncherError(f"{path}: {RETIRED_PROXY}")
    try:
        return LauncherConfig.model_validate(raw, context={"base": path.absolute().parent})
    except ValidationError as exc:
        problems = "\n".join(
            f"  {'.'.join(str(part) for part in error['loc']) or 'the file'}: {error['msg']}"
            for error in exc.errors()
        )
        raise LauncherError(f"{path} is not a launcher config:\n{problems}") from None
