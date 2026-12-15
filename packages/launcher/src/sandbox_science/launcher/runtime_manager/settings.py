# SPDX-License-Identifier: MIT
"""The runtime manager's settings, ``runtime-manager.json`` (KRB-19, KRB-24).

They name control's two listeners on the control Service (the runtime's, 8443, and the
manager's, 8444), the CA that verifies both, the manager's bearer token, the runtime
image by digest, the agent runtime's OpenShell policy target and its Kata placement,
the model gateway and key, the OpenShell CLI that holds the gateway credential, and the
manager's own state directory (its PVC). Every file is only named: the manager reads
the token per request and uploads the model key without reading it.

The model part of ``control.json`` (aliases, APIs, efforts, embedding and the image
revision) comes from a copy of it, ``control_models_file``, so the runtime's settings
are derived from what control itself runs with (KRB-19).

With ``connectors``, the manager also owns a connector sandbox for each connector project
(docs/specs/connector-sandboxes.md, CS-25): its Kata placement, the anchor slots whose
claims they mount, and what its fence is compiled from beside the project's revisions in
force, which the worker answers. Which of the deployment's projects are connector projects,
and their servers, are the managed records', which the manager reads from control at each
poll (docs/specs/managed-connectors-and-skills.md, MC-25).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Annotated, Final, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from sandbox_science.contracts.model import Contract
from sandbox_science.launcher.config import LauncherError, McpDirectServer, ThinkingReplayConfig
from sandbox_science.launcher.runtime_owner import agent_settings
from sandbox_science.policy import HardFloor
from sandbox_science.policy.kubernetes import KubernetesProfile
from sandbox_science.policy.model import Resources
from sandbox_science.policy.openshell import OrchestratorTarget

DEFAULT_STATE = Path("/var/lib/sandbox-science/runtime")
ANCHOR_PATH: Final = "/sandbox/.anchor"
"""Where a connector sandbox mounts its anchor claim, read-only: a mount under
``/sandbox`` is what makes OpenShell 0.1.10 give a sandbox no workspace claim of its own."""
ANCHOR_VOLUME: Final = "connector-anchor"
"""The anchor's volume name in a connector sandbox's driver config (never OpenShell's
reserved ``workspace``)."""
MAX_CONNECTORS: Final = 32
"""Projects one deployment gives connector sandboxes (docs/specs/connector-sandboxes.md, CS-1)."""
MAX_PROJECTS: Final = 128
"""The deployment's projects, control's own bound."""
DEFAULT_XDG_CONFIG_HOME = "/private/xdg"
"""Where the bundle mounts the CLI's gateway profile (``kubernetes_bundle.XDG``)."""
_SETTINGS_BYTES = 64 * 1024
_KATA = re.compile(r"kata(?:-[a-z0-9]+)*")
"""Kata Containers' RuntimeClass names: ``kata``, ``kata-qemu``, ``kata-clh`` and so on."""
Alias = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")]


class ManagerOpenShell(Contract):
    """The OpenShell CLI as the manager runs it, at the gateway's release."""

    cli: str = Field(default="openshell", min_length=1, max_length=4096)
    env: dict[str, str] = Field(
        default_factory=dict[str, str], max_length=64, validate_default=True
    )
    """What the CLI needs to reach the gateway. ``XDG_CONFIG_HOME``, where it finds the
    gateway's profile, is ``DEFAULT_XDG_CONFIG_HOME`` unless given."""

    @field_validator("env")
    @classmethod
    def _xdg(cls, value: dict[str, str]) -> dict[str, str]:
        return {"XDG_CONFIG_HOME": DEFAULT_XDG_CONFIG_HOME, **value}


Origin = Annotated[str, Field(min_length=1, max_length=2048)]


class WorkerLink(Contract):
    """The worker route that binds the runtime's sandbox in the policy middleware's store
    (``runtime_binding``): its origin, the CA that verifies it, an operator client's bearer
    token and the project whose policy revision decides the sandbox. With connector
    sandboxes, which the same client binds and reads the fence inputs of for each connector
    project, ``project`` is the first of them, whose binding of an earlier runtime sandbox
    the manager removes as it deletes it."""

    url: Origin
    ca_file: Path
    token_file: Path
    project: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

    @field_validator("url")
    @classmethod
    def _origin(cls, value: str) -> str:
        return _origin(value)


class ManagerMcp(Contract):
    """The direct MCP path's part of the runtime's sandbox (D98): the site's project
    policy, pool ceiling and targets, from which the manager compiles the egress at each
    creation of the sandbox (``direct_mcp.compile_direct``) with the
    project's classification revisions in force, read through the worker; the servers the
    runtime's client reaches, with their credential headers; and the providers attached to
    the sandbox."""

    project_policy_file: Path
    ceiling_file: Path
    targets_file: Path
    servers: dict[str, McpDirectServer] = Field(min_length=1, max_length=64)
    providers: tuple[str, ...] = Field(default=(), max_length=16)

    @field_validator("providers")
    @classmethod
    def _named(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _providers(value)


def _providers(value: tuple[str, ...]) -> tuple[str, ...]:
    for name in value:
        if re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", name) is None:
            raise ValueError("a provider is an OpenShell provider's name")
    return value


Label = Annotated[str, StringConstraints(pattern=r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$")]
"""A Kubernetes namespace's name: a DNS label."""
Subdomain = Annotated[
    str,
    StringConstraints(
        max_length=253,
        pattern=r"^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)*$",
    ),
]
"""A Kubernetes object's name of DNS subdomain form."""
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
"""Where the bundle mounts the manager's service account token and the cluster's CA."""


class ManagerVolumes(Contract):
    """The runtime's workspace volumes (``volumes``): kept to the newest ``keep`` previous
    ones after each runtime the manager creates, and room for the next checked before it,
    through the Kubernetes API as the manager Pod's service account."""

    namespace: Label
    """The sandbox namespace, where OpenShell makes the runtime's workspace claim."""
    admission_policy: Subdomain
    """The bundle's admission policy on the manager's writes to PVs, which its binding shares
    the name of (``<namespace>.<name>.runtime-volumes``): only a refusal that names both is
    the policy's (``volumes.guarded``)."""
    manager_namespace: Label
    """The bundle's namespace, where the manager's own data claim is."""
    manager_claim: Subdomain
    """The manager's own data claim (``<name>-runtime-manager-data``) in ``manager_namespace``
    (the bundle's): the policy is checked on its PV, always Bound and never a runtime
    volume, by a dry run of a patch that changes nothing (``volumes.guarded``)."""
    keep: int = Field(default=1, ge=0, le=16)
    """The previous runtime volumes kept, newest first, for rollback and inspection."""
    size: str | None = Field(default=None, pattern=r"^[0-9]{1,15}(?:Ki|Mi|Gi|Ti)?$")
    """A runtime volume's size (the gateway's workspace claim size, such as ``20Gi``); by
    default the current runtime volume's, as the cluster reports it."""
    longhorn_namespace: Label | None = "longhorn-system"
    """Where Longhorn's nodes and settings are, which room is counted from; None, room is
    not counted and only the retention runs first when the old volumes exceed ``keep``."""
    openshell_workspace: Label | None = None
    """The instance's OpenShell workspace: with it, only its claims are the runtime's, and the
    volumes left before the history began are adopted; without it, none is."""
    api_url: Origin = "https://kubernetes.default.svc:443"
    token_file: Path = SERVICE_ACCOUNT / "token"
    ca_file: Path = SERVICE_ACCOUNT / "ca.crt"

    @field_validator("api_url")
    @classmethod
    def _api(cls, value: str) -> str:
        return _origin(value)

    @field_validator("openshell_workspace")
    @classmethod
    def _segment(cls, value: str | None) -> str | None:
        if value is not None and "--" in value:
            raise ValueError("an OpenShell workspace's name holds no '--'")
        return value


ConnectorProject = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]


class ManagerAnchor(Contract):
    """The ready-made claims connector sandboxes mount read-only at ``ANCHOR_PATH``, so that
    OpenShell makes no workspace claim for them (docs/specs/connector-sandboxes.md, CS-39, as
    MC-28 amends it): ``pairs``, two read-write-once claims for each of ``[connectors] max``
    slots, which the manager gives connector projects as they need one and a project's
    connectors mount in turn, since a read-write-once claim a sandbox holds on one node
    cannot be attached on another. The bundle renders them; the manager never creates or
    deletes them."""

    mode: Literal["pairs"] = "pairs"
    """The claims' layout, one setting: ``pairs`` is the one built."""
    slots: tuple[tuple[Subdomain, Subdomain], ...] = Field(min_length=1, max_length=MAX_CONNECTORS)
    """Each slot's two claims, in the sandbox namespace, labelled with their slot and
    attachable for the instance's OpenShell workspace."""

    @model_validator(mode="after")
    def _distinct(self) -> Self:
        names = [claim for pair in self.slots for claim in pair]
        if len(set(names)) != len(names):
            raise ValueError("each anchor claim is one slot's, the other of its pair another")
        return self


class ManagerConnectors(Contract):
    """A connector sandbox for each connector project of the managed records, among
    ``projects`` (docs/specs/connector-sandboxes.md, CS-25; MC-25, MC-27): its fence compiled
    at each creation from the project's policy revision in force and its classification
    revisions in force, read through the worker, the pool ceiling and targets, its servers'
    credential headers and the providers it binds; its Kata placement and sizes; and an
    anchor slot's claim, without which no connector sandbox is made."""

    url: Origin
    """Control's connector listener (8445) on the control Service, as a connector reaches it."""
    projects: tuple[ConnectorProject, ...] = Field(min_length=1, max_length=MAX_PROJECTS)
    """The deployment's projects, any of which the managed records may make a connector
    project without a new render (MC-27)."""
    ceiling_file: Path
    targets_file: Path
    providers: tuple[str, ...] = Field(default=(), max_length=16)
    """The operator's providers, which a server whose record adopts none may bind (MC-13)."""
    placement: KubernetesProfile
    """The connector sandboxes' Kata placement, requests and limits."""
    anchor: ManagerAnchor | None = None
    """None only in a settings file no site would write: then no connector sandbox is made."""
    sealing_key_file: Path | None = None
    """The registrar's private key (docs/specs/managed-connectors-and-skills.md, MC-19), a
    key of the manager's Secret alone: with it the manager is the registrar, which puts
    each managed server's sealed credential into its provider (MC-20)."""

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        return _origin(value)

    @field_validator("providers")
    @classmethod
    def _named(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _providers(value)

    @field_validator("placement")
    @classmethod
    def _kata(cls, profile: KubernetesProfile) -> KubernetesProfile:
        if profile.runtime_class_name is None or not _KATA.fullmatch(profile.runtime_class_name):
            raise ValueError("connector sandboxes run only under a Kata RuntimeClass (tier 3)")
        if profile.node_selector.get("kubernetes.io/arch") != "amd64":
            raise ValueError("the connector sandboxes' Kata placement must pin amd64 nodes")
        return profile

    @model_validator(mode="after")
    def _projects(self) -> Self:
        if len(set(self.projects)) != len(self.projects):
            raise ValueError("connectors.projects names each of the deployment's projects once")
        return self


def anchor_slots(connectors: ManagerConnectors) -> tuple[tuple[str, str], ...]:
    """The anchor slots' claim pairs. Raises LauncherError without them, so that no
    connector ever gets a workspace claim of OpenShell's own."""
    anchor = connectors.anchor
    if anchor is None:
        raise LauncherError(
            "connector sandboxes need their anchor claims (connectors.anchor): without them "
            "OpenShell would give each its own workspace claim; no connector is made"
        )
    return anchor.slots


def connector_driver_config(
    connectors: ManagerConnectors, pair: tuple[str, str], claim: str
) -> str:
    """The driver config of every connector sandbox the manager makes, and the only place it
    is made: the connectors' Kata placement and sizes, and ``claim``, one of the slot
    ``pair``'s two anchor claims, mounted read-only at ``ANCHOR_PATH``, which keeps
    OpenShell from giving the sandbox a workspace claim of its own, the gateway's default
    size in its class. Refused without the anchor claims, or for a claim not of a slot of
    theirs, so that no connector ever gets such a claim."""
    if pair not in anchor_slots(connectors) or claim not in pair:
        raise LauncherError(f"{claim} is not one of an anchor slot's claims; no connector is made")
    document = json.loads(connectors.placement.driver_json(Resources()))
    kubernetes = document["kubernetes"]
    kubernetes["containers"]["agent"]["volume_mounts"] = [
        {"name": ANCHOR_VOLUME, "mount_path": ANCHOR_PATH, "read_only": True}
    ]
    kubernetes["volumes"] = [
        {
            "name": ANCHOR_VOLUME,
            "persistent_volume_claim": {"claim_name": claim, "read_only": True},
        }
    ]
    return json.dumps(document, sort_keys=True, separators=(",", ":"))


class ManagerFetches(Contract):
    """Fetch sandboxes for the managed skill sources (docs/specs/managed-connectors-and-
    skills.md, MC-36): the image git runs in and its Python, their Kata placement, the
    claim each mounts read-only under ``/sandbox`` so that OpenShell makes it no workspace
    claim of its own, and the pool ceiling, targets and floor the helper policy is compiled
    under (MC-35)."""

    image: str = Field(pattern=r"^[^\s@]{1,400}@sha256:[0-9a-f]{64}$")
    python: str = Field(default="/opt/sandbox-science/bin/python", min_length=1, max_length=4096)
    placement: KubernetesProfile
    claim: str = Field(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,251}[a-z0-9])?$")
    ceiling_file: Path
    targets_file: Path
    admin_hosts: tuple[str, ...] = Field(default=(), max_length=256)
    owner_addresses: tuple[str, ...] = Field(default=(), max_length=256)
    """The deployment's floor beside the built-in one, as the worker's settings give it:
    the helper policy is compiled under it as ``policy add`` compiled it."""

    @field_validator("placement")
    @classmethod
    def _kata(cls, profile: KubernetesProfile) -> KubernetesProfile:
        if profile.runtime_class_name is None or not _KATA.fullmatch(profile.runtime_class_name):
            raise ValueError("fetch sandboxes run only under a Kata RuntimeClass (tier 3)")
        return profile

    @model_validator(mode="after")
    def _floor(self) -> Self:
        # Read now, as the worker reads its own, not at the first fetch's compile.
        self.floor()
        return self

    def floor(self) -> HardFloor:
        """The deployment's floor, beside the built-in one, as ``policy add`` used it."""
        return HardFloor(frozenset(self.admin_hosts), frozenset(self.owner_addresses))

    def driver_config(self) -> str:
        """Every fetch sandbox's driver config: the Kata placement, and the claim mounted
        read-only at ``ANCHOR_PATH``, as a connector's anchor is."""
        document = json.loads(self.placement.driver_json(Resources()))
        kubernetes = document["kubernetes"]
        kubernetes["containers"]["agent"]["volume_mounts"] = [
            {"name": ANCHOR_VOLUME, "mount_path": ANCHOR_PATH, "read_only": True}
        ]
        claim = {"claim_name": self.claim, "read_only": True}
        kubernetes["volumes"] = [{"name": ANCHOR_VOLUME, "persistent_volume_claim": claim}]
        return json.dumps(document, sort_keys=True, separators=(",", ":"))


class ControlModels(BaseModel):
    """The non-secret model part of ``control.json``; its other keys are ignored, so the
    copy may be the whole file."""

    model_config = ConfigDict(extra="ignore", frozen=True)
    main: Alias
    reviewer: Alias | None = None
    watcher: Alias | None = None
    delegated: Alias | None = None
    metadata: Alias | None = None
    embedding: Alias | None = None
    apis: dict[str, str] = Field(default_factory=dict[str, str], max_length=128)
    default_api: Literal["chat", "responses", "messages"] = "chat"
    reasoning_effort: dict[str, str] = Field(default_factory=dict[str, str], max_length=16)
    image_revision: str = Field(pattern=r"^[0-9a-f]{40}$")

    def aliases(self) -> tuple[str, ...]:
        """The aliases the runtime may call, in ``orchestrator.prepare``'s order."""
        named = (
            self.main,
            self.reviewer,
            self.watcher,
            self.delegated,
            self.metadata,
            self.embedding,
        )
        return tuple(dict.fromkeys(alias for alias in named if alias))


def _origin(value: str) -> str:
    """An explicit ``https://host:port`` origin, without a path, query or credentials."""
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError:
        port = None
    if (
        parsed.scheme != "https"
        or not value.startswith("https://")
        or not parsed.hostname
        or port is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or any(ord(char) <= 32 or ord(char) >= 127 for char in value)
    ):
        raise ValueError("control URLs are explicit https://host:port origins")
    return value.rstrip("/")


class RuntimeManagerSettings(Contract):
    """What ``sandbox-science-runtime-manager`` runs with; see the module's docstring."""

    state_dir: Path = DEFAULT_STATE
    control_url: Origin
    """Control's runtime listener on the control Service (8443), as the runtime reaches it."""
    manager_url: Origin
    """Control's manager listener (8444) on the same Service."""
    control_ca_file: Path
    manager_token_file: Path
    control_models_file: Path
    model_url: str = Field(min_length=1, max_length=2048)
    model_key_file: Path
    thinking_replay: ThinkingReplayConfig | None = None
    refusal_fallback: dict[str, str] = Field(default_factory=dict[str, str], max_length=128)
    """Each Claude alias's fallback for a call its model declines (CM-42a)."""
    image: str = Field(pattern=r"^[^\s@]{1,400}@sha256:[0-9a-f]{64}$")
    """The runtime image, pinned by digest."""
    revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    python: str = Field(default="/opt/sandbox-science/bin/python", min_length=1, max_length=4096)
    policy: OrchestratorTarget
    """The services the runtime's sandbox may reach, compiled to ``policy.yaml``."""
    runtime: KubernetesProfile
    """The runtime sandbox's placement: Kata on amd64 only (tier 3)."""
    openshell: ManagerOpenShell = Field(default_factory=ManagerOpenShell)
    worker: WorkerLink | None = None
    """When given, the runtime's sandbox is bound to the project's policy revision through
    the worker when it is Ready, and unbound when it is deleted. Without it nothing binds
    the sandbox, and the policy middleware refuses its MCP requests (``sandbox_unbound``)."""
    mcp: ManagerMcp | None = None
    """The direct MCP path (D98): needs ``worker``, which binds the sandbox."""
    connectors: ManagerConnectors | None = None
    """Connector sandboxes, one for each project that gets connectors, in place of ``mcp``:
    the runtime's sandbox then has no MCP egress, provider, project label or binding (CS-8).
    Needs ``worker``, which binds each connector sandbox and reads its fence inputs."""
    fetches: ManagerFetches | None = None
    """Fetch sandboxes for the managed skill sources (MC-36): needs ``worker``, which binds
    each to the helper policy."""
    volumes: ManagerVolumes | None = None
    """When given, the manager deletes its runtime's old workspace volumes and checks room
    before each create (``volumes``); without it, it uses no Kubernetes API."""
    start_timeout: float = Field(default=300.0, gt=0, le=3600)
    stop_timeout: float = Field(default=30.0, gt=0, le=600)
    recover_infrastructure: bool = False
    """Reattach after a runtime exit under the same control, and replace a sandbox that
    is confirmed gone or dead, within the ten-attempt bound."""

    @field_validator("control_url", "manager_url")
    @classmethod
    def _origins(cls, value: str) -> str:
        return _origin(value)

    @field_validator("runtime")
    @classmethod
    def _kata(cls, profile: KubernetesProfile) -> KubernetesProfile:
        if profile.runtime_class_name is None or not _KATA.fullmatch(profile.runtime_class_name):
            raise ValueError("the agent runtime runs only under a Kata RuntimeClass (tier 3)")
        if profile.node_selector.get("kubernetes.io/arch") != "amd64":
            raise ValueError("the agent runtime's Kata placement must pin amd64 nodes")
        return profile

    @model_validator(mode="after")
    def _bound(self) -> Self:
        if self.mcp is not None and self.worker is None:
            raise ValueError("the direct MCP path needs the worker link that binds the sandbox")
        if self.connectors is not None and self.worker is None:
            raise ValueError("connector sandboxes need the worker link that binds them")
        if self.connectors is not None and self.mcp is not None:
            raise ValueError("connector sandboxes replace the direct path: name one")
        if self.fetches is not None and self.worker is None:
            raise ValueError("fetch sandboxes need the worker link that binds them")
        return self

    @model_validator(mode="after")
    def _one_service(self) -> Self:
        control, manager = urlsplit(self.control_url), urlsplit(self.manager_url)
        if control.hostname != manager.hostname or control.port == manager.port:
            raise ValueError("control_url and manager_url are two ports of the control Service")
        return self

    def driver_config(self) -> str:
        """The configured Kata placement as OpenShell's ``--driver-config-json``."""
        return self.runtime.driver_json(Resources())

    def models(self) -> ControlModels:
        """Control's model part, refused when its revision is not the runtime image's."""
        try:
            models = ControlModels.model_validate_json(_bounded(self.control_models_file))
        except ValidationError as exc:
            raise LauncherError(f"control's model settings are invalid: {exc}") from None
        if models.image_revision != self.revision:
            raise LauncherError("control's image revision differs from the runtime image's")
        return models

    def runtime_json(
        self, models: ControlModels, generation: str, mcp: dict[str, object] | None = None
    ) -> str:
        """The runtime's ``runtime.json`` for an issued generation, as ``prepare`` makes it;
        ``mcp`` is the direct path's servers as the sandbox's fence was compiled
        (``DirectEgress.runtime``)."""
        settings = agent_settings(
            control_url=self.control_url,
            model_url=self.model_url,
            models=models.aliases(),
            apis=models.apis,
            default_api=models.default_api,
            reasoning_effort=models.reasoning_effort,
            embedding=models.embedding,
            thinking_replay=self.thinking_replay.model_dump(mode="json")
            if self.thinking_replay is not None
            else None,
            refusal_fallback=self.refusal_fallback,
            generation=generation,
            control_ca=True,
            mcp=mcp,
        )
        return json.dumps(settings) + "\n"


def _bounded(path: Path, limit: int = _SETTINGS_BYTES) -> bytes:
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError as exc:
        raise LauncherError(f"cannot read {path}: {exc.strerror}") from None
    if len(data) > limit:
        raise LauncherError(f"{path} exceeds its byte bound")
    return data


def load(path: Path) -> RuntimeManagerSettings:
    """The settings in ``path``; anything malformed is refused."""
    try:
        return RuntimeManagerSettings.model_validate_json(_bounded(path))
    except ValidationError as exc:
        raise LauncherError(f"invalid runtime manager settings: {exc}") from None
