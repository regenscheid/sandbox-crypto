# SPDX-License-Identifier: MIT
"""Trusted, site-private inputs for the offline Kubernetes bundle renderer."""

from __future__ import annotations

import hashlib
import ipaddress
import re
import tomllib
from pathlib import Path
from typing import Annotated, Literal, Self, cast
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_core import ErrorDetails, PydanticCustomError

from sandbox_science.contracts import project_id_label_problem
from sandbox_science.contracts.managed_connectors import (
    HEADER_NAME,
    PROVIDER_KEY,
    OperatorProviderName,
    ServerName,
)
from sandbox_science.policy.floor import MAX_OWNER_ADDRESSES
from sandbox_science.policy.hosts import IPNetwork, parse_network
from sandbox_science.policy.kubernetes import KubernetesResources

from .kubernetes_models import ModelCatalog

Name = Annotated[str, StringConstraints(pattern=r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$")]
Port = Annotated[int, Field(strict=True, ge=1, le=65535)]
Count = Annotated[int, Field(strict=True, ge=1, le=1048576)]
_HOSTNAME = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?)+$"
)
_IMAGE = re.compile(r"^[a-z0-9][a-z0-9.:/-]*@sha256:([0-9a-f]{64})$")
_LABEL = re.compile(
    r"^(?:[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?/)?[A-Za-z0-9][-A-Za-z0-9_.]{0,62}$"
)
_VALUE = re.compile(r"^(?:[A-Za-z0-9][-A-Za-z0-9_.]{0,61}[A-Za-z0-9]|[A-Za-z0-9])?$")
REQUIRED_FILES: dict[str, tuple[str, ...]] = {
    "control": (
        "control.json",
        "runtime-manager-token.sha256",
        "worker-token",
        "control.crt",
        "control.key",
        "worker-ca.crt",
    ),
    "workspace": ("worker-token", "worker-ca.crt"),
    "worker": ("worker.toml", "worker.crt", "worker.key"),
    "middleware": ("middleware.toml", "middleware.crt", "middleware.key"),
    "cache": ("cache.toml",),
    "runtime-manager": (
        "runtime-manager.json",
        "control-models.json",
        "manager-control.token",
        "model.key",
        "control-ca.crt",
        "gateway-ca.crt",
        "gateway-tls.crt",
        "gateway-tls.key",
        "gateway-metadata.json",
        "active-gateway",
    ),
}
CACHE_ATTRIBUTION_KEY = "cache-attribution.key"
"""With a package cache, the key the middleware and the cache share
(``sandbox_science.policy.cache_attribution``): a key of both their Secrets."""
GATEWAY_PROFILE: dict[str, str] = {
    "active-gateway": "active_gateway",
    "gateway-metadata.json": "metadata.json",
    "gateway-ca.crt": "mtls/ca.crt",
    "gateway-tls.crt": "mtls/tls.crt",
    "gateway-tls.key": "mtls/tls.key",
}
"""The manager Secret's OpenShell CLI profile keys and their places in the CLI's tree."""
DIRECT_MANAGER_FILES: tuple[str, ...] = (
    "manager-worker.token",
    "agent-mcp-project-policy.yaml",
    "agent-mcp-ceiling.yaml",
    "agent-mcp-targets.yaml",
)
"""The runtime manager's further keys with ``[mcp_direct]``: its binding-only token for the
worker (never its control token), which binds the runtime's sandbox and reads the
project's classification revisions in force (``WorkerLink``), and the site's project
policy, pool ceiling and targets, from which it compiles the runtime sandbox's MCP egress
at each creation (``ManagerMcp``)."""
CHECK_TOKEN = "mcp-check-token"  # noqa: S105 - a Secret key's name, not a token
CHECK_DIGEST = "mcp-check-token.sha256"
DIRECT_CHECK_FILES: dict[str, tuple[str, ...]] = {
    "control": (CHECK_DIGEST,),
    "workspace": (CHECK_TOKEN,),
}
"""With ``[mcp_direct]``, the workspace's token for the user's availability check
(``POST /mcp-check``, D98) and, with ``[connectors]``, for control's status (``GET
/mcp-status``), and its SHA-256, which control keeps; no other Secret holds the token."""
SEALING_KEY = "sealing-key.json"
"""With ``[connectors]``, the registrar's private key, a key of the manager's Secret alone
(docs/specs/managed-connectors-and-skills.md, MC-19): the manager puts the managed
servers' sealed credentials into their providers with it; control has its public half."""
MANAGED_FILE = "managed.toml"
"""With ``[connectors]``, the site's managed file (label ``site``), a key of control's Secret
that control applies at each start (docs/specs/managed-connectors-and-skills.md, MC-50)."""
MANAGER_ONLY = frozenset(
    (*GATEWAY_PROFILE, "manager-control.token", "model.key", *DIRECT_MANAGER_FILES, SEALING_KEY)
)
"""Keys no other service's projection may name: the gateway credential stays in the
manager's Pod (KRB-1)."""
_AWS_FILES = frozenset(("AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE", "AWS_CA_BUNDLE"))
_MANAGED_DIRECTORIES = {"HOME": "home", "XDG_CONFIG_HOME": "config"}
_ENVIRONMENT = (
    _AWS_FILES
    | _MANAGED_DIRECTORIES.keys()
    | {
        "AWS_REGION",
        "AWS_PROFILE",
        "AWS_EC2_METADATA_DISABLED",
    }
)


class BundleError(Exception):
    """Invalid or unreadable trusted deployment inputs."""


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


def _pinned(value: str) -> str:
    match = _IMAGE.fullmatch(value)
    host = value.partition("/")[0]
    if (
        match is None
        or match[1] == "0" * 64
        or "/" not in value
        or not ("." in host or ":" in host)
        or host.endswith((".example", ".invalid"))
        or any(word in value for word in ("placeholder", "replace", "example.", ".invalid/"))
    ):
        raise ValueError("use an operator-selected registry image with a nonzero SHA256 digest")
    return value


PinnedImage = Annotated[str, AfterValidator(_pinned)]
"""A registry image pinned by a real digest, never a tag or a template's placeholder."""


class Images(Model):
    app: PinnedImage
    worker: PinnedImage


class Capacity(Model):
    cpu_request_millis: Count = 250
    cpu_limit_millis: Count = 1000
    memory_request_mib: Count = 256
    memory_limit_mib: Count = 1024
    ephemeral_request_mib: Count = 128
    ephemeral_limit_mib: Count = 1024
    scratch_mib: Count = 128

    @model_validator(mode="after")
    def fits(self) -> Self:
        if (
            self.cpu_request_millis > self.cpu_limit_millis
            or self.memory_request_mib > self.memory_limit_mib
            or self.ephemeral_request_mib > self.ephemeral_limit_mib
            or self.scratch_mib > self.ephemeral_limit_mib
        ):
            raise ValueError("requests and scratch must fit their limits")
        return self


class Service(Capacity):
    environment: dict[str, str] = Field(default_factory=dict, max_length=8)

    @field_validator("environment")
    @classmethod
    def allowed_environment(cls, values: dict[str, str]) -> dict[str, str]:
        for name, value in values.items():
            if name not in _ENVIRONMENT or not 1 <= len(value) <= 256:
                raise ValueError("unsupported service environment")
            if name == "AWS_EC2_METADATA_DISABLED" and value != "true":
                raise ValueError("node metadata credentials must remain disabled")
            if (
                name in ("AWS_REGION", "AWS_PROFILE")
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}", value) is None
            ):
                raise ValueError("use a bounded region or profile name")
        return values


class Placement(Model):
    architecture: Literal["amd64", "arm64"]
    storage_gib: Annotated[int, Field(strict=True, ge=1, le=65536)]
    storage_class: Name | None = None


class Secret(Model):
    name: Name
    extra_files: tuple[str, ...] = ()

    @field_validator("extra_files", mode="before")
    @classmethod
    def files(cls, value: object) -> tuple[str, ...]:
        if not isinstance(value, list | tuple):
            raise ValueError("at most 24 additional credential files")
        items = cast("list[object] | tuple[object, ...]", value)
        if len(items) > 24:
            raise ValueError("at most 24 additional credential files")
        result: list[str] = []
        for item in items:
            if (
                not isinstance(item, str)
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", item) is None
                or item in result
            ):
                raise ValueError("credential files must be unique, bounded leaf names")
            result.append(item)
        return tuple(result)


class Secrets(Model):
    control: Secret
    workspace: Secret
    worker: Secret
    middleware: Secret
    runtime_manager: Secret
    cache: Secret | None = None

    @model_validator(mode="after")
    def manager_alone(self) -> Self:
        others = (self.control, self.workspace, self.worker, self.middleware, self.cache)
        if self.runtime_manager.extra_files:
            raise ValueError("the runtime manager's Secret projects only its fixed keys")
        for secret in others:
            if secret is None:
                continue
            if secret.name == self.runtime_manager.name:
                raise ValueError("the runtime manager's Secret is its own")
            if MANAGER_ONLY.intersection(secret.extra_files):
                raise ValueError("only the runtime manager projects its gateway and model keys")
        for secret in (self.control, self.worker, self.middleware, self.cache):
            if secret is not None and CHECK_TOKEN in secret.extra_files:
                raise ValueError("only the workspace projects its availability-check token")
        if any(
            secret is not None and FORWARD_AUTH_SECRET in secret.extra_files for secret in others
        ):
            raise ValueError(
                "no extra_files names Authentik's client secret: with HS256 forward auth the "
                "bundle projects it into the workspace's Secret, and no other"
            )
        return self


class Peer(Model):
    cidr: str | None = None
    namespace_labels: dict[str, str] = Field(default_factory=dict)
    pod_labels: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def scoped(self) -> Self:
        if self.cidr is not None:
            if self.namespace_labels or self.pod_labels:
                raise ValueError("use CIDR or selectors, not both")
            try:
                network = ipaddress.ip_network(self.cidr, strict=True)
            except ValueError as exc:
                raise ValueError("use a canonical CIDR") from exc
            if network.prefixlen == 0 or any(
                (
                    network.is_loopback,
                    network.is_multicast,
                    network.is_link_local,
                    network.is_unspecified,
                )
            ):
                raise ValueError(
                    "unscoped, loopback, multicast and link-local CIDRs are unsupported"
                )
        elif not self.namespace_labels:
            raise ValueError("selector peers require explicit namespace labels")
        for labels in (self.namespace_labels, self.pod_labels):
            if len(labels) > 8 or any(
                _LABEL.fullmatch(key) is None or _VALUE.fullmatch(value) is None
                for key, value in labels.items()
            ):
                raise ValueError("invalid or excessive Kubernetes labels")
        return self


class Egress(Model):
    peer: Peer
    ports: Annotated[tuple[Port, ...], Field(min_length=1, max_length=16)]


_REPORTED = frozenset(("network_address", "cidr_overlap", "bundle_rule"))
"""Validation errors ``load`` reports by location and rule: their messages carry no value."""


def _rule(message: str) -> PydanticCustomError:
    """A rule across the bundle's sections, which ``load`` reports in its own words: a
    message that names locations and keys, never a value given."""
    return PydanticCustomError("bundle_rule", "{message}", {"message": message})


MAX_CLUSTER_CIDRS = 8
"""Pod or Service CIDRs a cluster declares: a dual-stack cluster has two of each."""


def _network(value: str) -> str:
    """An IP address or a canonical CIDR, in canonical form; the error names no value."""
    try:
        return str(parse_network(value))
    except ValueError:
        raise PydanticCustomError(
            "network_address", "use an IP address or a canonical CIDR without host bits"
        ) from None


Address = Annotated[str, AfterValidator(_network)]


class Cluster(Model):
    """The cluster's own address ranges, which no egress CIDR may cover."""

    pod_cidrs: Annotated[tuple[Address, ...], Field(max_length=MAX_CLUSTER_CIDRS)] = ()
    service_cidrs: Annotated[tuple[Address, ...], Field(max_length=MAX_CLUSTER_CIDRS)] = ()
    api_server: Address | None = None
    """The API server's address, as its endpoint outside the Service range is reached."""

    def ranges(self) -> list[tuple[str, IPNetwork]]:
        """Each declared range with its location in the bundle."""
        found = [
            (f"network.cluster.{name}[{index}]", ipaddress.ip_network(cidr))
            for name in ("pod_cidrs", "service_cidrs")
            for index, cidr in enumerate(getattr(self, name))
        ]
        if self.api_server is not None:
            found.append(("network.cluster.api_server", ipaddress.ip_network(self.api_server)))
        return found


SUPERVISOR = ("openshell.ai/component", "supervisor")
GATEWAY_ID = "openshell.ai/gateway-id"


class Network(Model):
    dns: Peer
    runtimes: Annotated[tuple[Peer, ...], Field(min_length=1, max_length=16)]
    """The runtime's traffic leaves through its sandbox's supervisor Pod (KRB-4)."""
    supervisors: Annotated[tuple[Peer, ...], Field(min_length=1, max_length=16)]
    gateway: Egress
    """The OpenShell gateway's Pods and ports. The runtime manager and the worker reach it,
    each with its own client identity (the worker creates every research sandbox), and it
    reaches the middleware: it connects to each registered middleware at startup."""
    sandboxes: Annotated[tuple[Peer, ...], Field(max_length=16)] = ()
    """Research sandboxes reaching the package cache, whose traffic leaves through their
    supervisor Pods as the runtime's does."""
    app_egress: Annotated[tuple[Egress, ...], Field(max_length=16)] = ()
    pool_egress: Annotated[tuple[Egress, ...], Field(max_length=16)] = ()
    owner_addresses: Annotated[tuple[Address, ...], Field(max_length=MAX_OWNER_ADDRESSES)] = ()
    """The deployment's own public addresses and prefixes (the hosts' global IPv6 prefix,
    the site's WAN address, the ingress addresses), which ``site`` adds to the hard floor
    of the worker and the middleware: research code reaches none of them."""
    cluster: Cluster | None = None
    """The cluster's Pod and Service CIDRs and API server address. Given, an egress CIDR
    that overlaps one is refused; absent, the check is skipped and ``render`` says so."""

    @field_validator("runtimes", "sandboxes")
    @classmethod
    def supervisor_peers(cls, peers: tuple[Peer, ...], info: ValidationInfo) -> tuple[Peer, ...]:
        # A selector naming anything but this gateway's supervisors would admit Pods
        # that never carry a sandbox's traffic, or every gateway's supervisors.
        what = "runtime" if info.field_name == "runtimes" else "sandbox"
        for peer in peers:
            if peer.cidr is None and (
                peer.pod_labels.get(SUPERVISOR[0]) != SUPERVISOR[1]
                or not peer.pod_labels.get(GATEWAY_ID)
            ):
                raise ValueError(f"{what} peers select OpenShell supervisor Pods of one gateway")
        return peers


class Workspace(Service):
    """The workspace container: loopback only, unless the bundle's ingress is on."""

    allow_remote: bool = False
    """Listen on the Pod network (``--allow-remote``). Only an authenticated, TLS-terminating
    ingress may set it: the workspace itself speaks plain HTTP."""


def _hostname(value: str) -> str:
    # The name goes into a Traefik ``Host(`...`)`` rule and a certificate, so only a
    # lowercase DNS name with at least two labels passes: no wildcard, IP address or quote.
    if _HOSTNAME.fullmatch(value) is None or not any(
        char.isalpha() for char in value.rpartition(".")[2]
    ):
        raise ValueError("use a lowercase DNS host name with at least two labels")
    return value


Hostname = Annotated[str, AfterValidator(_hostname)]
_PLAIN_ENTRY_POINTS = frozenset(("web", "http"))
"""Entry point names that conventionally carry plain HTTP; the ingress requires TLS."""


_GROUP = re.compile(r"^[^\x00-\x1f\x7f]{1,150}$")
_AUTH_HEADER = re.compile(r"^[A-Za-z0-9-]{1,64}$")


FORWARD_AUTH_SECRET = "authentik-client-secret"  # noqa: S105 - a Secret key's name
"""With HS256 forward auth, the workspace Secret's key holding the provider's client
secret; no other service's Secret may hold it."""


class ForwardAuth(Model):
    """Login through Authentik (D104, ``[ingress.forward_auth]``): the workspace believes
    the signed token Authentik's proxy outpost sends (``X-authentik-jwt``), checked against
    the issuer, audience and user group, and opens a session for its user without the
    login link. ``algorithm`` is pinned:

    - ``HS256``: the token's MAC under the provider's client secret, which the site
      generator puts in the workspace's Secret (``FORWARD_AUTH_SECRET``); the workspace
      reaches nothing. Authentik 2026.8's proxy providers sign so: its
      ``ProxyProvider.set_oauth_defaults`` clears their signing key at every start.
    - ``RS256``: a signature by the provider's signing key, checked against its JWKS
      (``jwks_url``), which the application Pod may fetch from ``authentik``.

    The Traefik middleware must pass the header on (``authResponseHeaders``)."""

    enabled: bool = True
    algorithm: Literal["HS256", "RS256"]
    header: Annotated[str, StringConstraints(pattern=_AUTH_HEADER.pattern)] = "X-authentik-jwt"
    jwks_url: str | None = None
    """RS256: the provider's JWKS, https, or http to Authentik's in-cluster Service."""
    issuer: Annotated[str, StringConstraints(min_length=1, max_length=512)]
    """The tokens' exact ``iss``: ``https://<authentik host>/application/o/<slug>/``."""
    audience: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    """The provider's client ID, the tokens' ``aud``."""
    user_group: Annotated[str, StringConstraints(pattern=_GROUP.pattern)]
    admin_group: Annotated[str, StringConstraints(pattern=_GROUP.pattern)] | None = None
    """The group the workspace's admin-only actions need; absent, every user may take them."""
    authentik: Peer | None = None
    """RS256: Authentik's server Pods, which the application Pod may reach for the JWKS."""
    authentik_ports: Annotated[tuple[Port, ...], Field(min_length=1, max_length=2)] = (9000,)
    """The Pods' ports (the Service's targets: 9000 for HTTP, 9443 for HTTPS)."""

    @field_validator("jwks_url")
    @classmethod
    def public_keys(cls, value: str | None) -> str | None:
        if value is None:
            return value
        parts = urlsplit(value)
        host = parts.hostname or ""
        if parts.username is not None or parts.password is not None or parts.query:
            raise ValueError("the JWKS URL carries no credentials or query")
        if parts.scheme == "https" and host:
            return value
        if parts.scheme == "http" and (host.endswith(".svc") or ".svc." in host):
            return value
        raise ValueError("the JWKS URL is https, or http to an in-cluster Service (*.svc)")

    @field_validator("authentik")
    @classmethod
    def server_pods(cls, peer: Peer | None) -> Peer | None:
        if peer is not None and peer.cidr is None and not peer.pod_labels:
            raise ValueError("select Authentik's server Pods by namespace and Pod labels")
        return peer

    @field_validator("issuer")
    @classmethod
    def issuer_url(cls, value: str) -> str:
        if urlsplit(value).scheme not in ("https", "http"):
            raise ValueError("the issuer is the provider's URL")
        return value

    @model_validator(mode="after")
    def one_key(self) -> Self:
        if self.algorithm == "HS256" and (self.jwks_url or self.authentik):
            raise ValueError("HS256 takes the client secret from the site: no jwks_url, authentik")
        if self.algorithm == "RS256" and (self.jwks_url is None or self.authentik is None):
            raise ValueError("RS256 needs jwks_url and the authentik peer for the JWKS")
        return self

    @property
    def shared_secret(self) -> bool:
        """Whether the workspace needs the provider's client secret."""
        return self.enabled and self.algorithm == "HS256"


class Ingress(Model):
    """The opt-in route from a browser to the workspace and its preview origin: Traefik
    terminates TLS with a cert-manager certificate and asks Authentik (forward auth) before
    it forwards a request. Absent, nothing leaves the application Pod's loopback."""

    workspace_host: Hostname
    preview_host: Hostname
    """The PDF viewer's and figures' origin, apart from the workspace's (D54)."""
    issuer: Name
    """The cert-manager issuer that signs both certificates."""
    issuer_kind: Literal["ClusterIssuer", "Issuer"] = "ClusterIssuer"
    authentik_middleware: Name
    """The Traefik forward-auth ``Middleware`` in the bundle's namespace; the operator
    creates it, with the Authentik provider and outpost it points at."""
    traefik: Annotated[tuple[Peer, ...], Field(min_length=1, max_length=4)]
    """The Traefik controller Pods, the only peers admitted to the workspace's ports."""
    entry_point: Name = "websecure"
    ingress_class: Name | None = None
    forward_auth: ForwardAuth | None = None
    """Login through Authentik, without the login link (D104); off when absent."""

    @field_validator("traefik")
    @classmethod
    def controller_pods(cls, peers: tuple[Peer, ...]) -> tuple[Peer, ...]:
        # A bare namespace would admit every Pod in it, a CIDR any workload at an address.
        if any(peer.cidr is not None or not peer.pod_labels for peer in peers):
            raise ValueError("select the ingress controller's Pods by namespace and Pod labels")
        return peers

    @field_validator("entry_point")
    @classmethod
    def tls_entry_point(cls, value: str) -> str:
        if value in _PLAIN_ENTRY_POINTS:
            raise ValueError("TLS is required: name the HTTPS entry point")
        return value

    @model_validator(mode="after")
    def two_origins(self) -> Self:
        if self.workspace_host == self.preview_host:
            raise ValueError("the preview needs a host name of its own: it is a separate origin")
        return self


class Sandboxes(Model):
    """Where OpenShell creates sandboxes, for the objects the bundle must put there. The
    renderer cannot derive the namespace (the peers select it by label only), so the
    operator names it: ``server.sandboxNamespace`` of the OpenShell chart."""

    namespace: Name
    job_budget: bool = False
    """Accepted false only, so a bundle that turned the job sandboxes' PodDisruptionBudget
    off still loads. The bundle renders no such budget: OpenShell 0.1.12 puts no label the
    worker chooses on a job sandbox's Pods (a Pod's own labels come only from a sandbox
    template's, which its CLI never sets), so it would select nothing
    (docs/KUBERNETES-BUNDLE.md, job sandboxes and node drains)."""

    @field_validator("job_budget")
    @classmethod
    def _no_budget(cls, value: bool) -> bool:
        if value:
            raise ValueError(
                "sandboxes.job_budget: OpenShell puts no label the worker chooses on a job"
                " sandbox's Pods, so a PodDisruptionBudget would select none; remove the key"
            )
        return value


class Alerts(Model):
    """The opt-in Loki ruler rules over the services' structured logs (D103,
    docs/KUBERNETES-BUNDLE.md, "Alert rules"): one ConfigMap of LogQL alerting rules in the
    Prometheus rule format Loki's ruler reads. The rules select this instance's lines by the
    labels the sample Alloy configuration gives them (``namespace``, ``instance``,
    ``service``, ``level``)."""

    namespace: Name | None = None
    """Where the ConfigMap goes: Loki's namespace, when its rules sidecar watches only
    that one. Absent, the bundle's own."""
    tenant: Name = "fake"
    """The Loki tenant the rules belong to: ``fake`` for a single-tenant Loki
    (``auth_enabled: false``). The ConfigMap's ``k8s-sidecar-target-directory`` names it."""
    configmap_labels: dict[str, str] = Field(
        default_factory=lambda: {"loki_rule": "true"}, max_length=8
    )
    """The labels Loki's rules sidecar selects ConfigMaps by (the chart's
    ``sidecar.rules.label``)."""
    error_threshold: Annotated[int, Field(strict=True, ge=1, le=100000)] = 10
    """More ``error`` records than this from one service within 5 minutes alerts."""
    canary_window_minutes: Annotated[int, Field(strict=True, ge=2, le=1440)] = 20
    """The window in which every MCP canary of a server must have failed for
    ``SandboxScienceMcpCanaryFailing``: longer than the canaries' interval (15 minutes by
    default), so that it holds at least one result."""

    @field_validator("configmap_labels")
    @classmethod
    def label_names(cls, labels: dict[str, str]) -> dict[str, str]:
        if not labels or any(
            _LABEL.fullmatch(key) is None or _VALUE.fullmatch(value) is None
            for key, value in labels.items()
        ):
            raise ValueError("invalid Kubernetes labels for the alert rules")
        return labels


KEEP_ANNOTATION = "sandbox-science.io/keep"
"""On a workspace's PV or PVC: part of a recovery set, never a cleanup candidate."""
LONGHORN_SETTINGS = (
    "storage-over-provisioning-percentage",
    "storage-minimal-available-percentage",
)
"""The Longhorn settings the runtime manager counts room with, the only ones it may read."""
RUNTIME_VOLUME_POLICY_MESSAGE = (
    "the runtime manager may only set a Released runtime workspace volume's reclaim policy "
    "to Delete, changing nothing else"
)
"""The bundle's admission policy's refusal of the runtime manager's update of a PV, which the
manager's dry run must meet before it deletes anything (``runtime_manager.volumes``)."""


class RuntimeVolumes(Model):
    """The runtime manager's care of the runtime's workspace volumes (opt-in): it keeps the
    newest ``keep`` previous ones after each runtime it creates, deletes the older ones, and
    checks room before each create (``runtime_manager.volumes``). For that its Pod runs as a
    service account of its own, which the bundle lets read the sandbox namespace's claims
    and Sandboxes, the cluster's PVs, nodes and RuntimeClasses and Longhorn's nodes and two
    of its settings, and patch PVs, which an admission policy allows it only to set a
    Released runtime workspace volume's reclaim policy to Delete."""

    keep: Annotated[int, Field(strict=True, ge=0, le=16)] = 1
    size: Annotated[str, StringConstraints(pattern=r"^[0-9]{1,15}(?:Ki|Mi|Gi|Ti)?$")] | None = None
    """The gateway's workspace claim size (``server.workspaceDefaultStorageSize``); by
    default the current runtime volume's, as the cluster reports it."""
    longhorn_namespace: Name | None = "longhorn-system"
    """Where Longhorn's nodes and settings are, which room is counted from; None, room is not
    counted, and the retention runs first only when old runtime volumes are left."""
    openshell_workspace: Name | None = None
    """The instance's own OpenShell workspace, whose name OpenShell puts in the runtime's
    claims (``workspace-<workspace>--<sandbox>``): with it, the admission policy and the
    manager take only that workspace's claims, so another instance sharing the sandbox
    namespace (D94) is out of reach, and the manager adopts the runtime volumes left before
    it kept its history. Without it, any workspace's runtime claim is in the policy's reach,
    and no leftover is adopted."""
    kubernetes_api: Annotated[tuple[Egress, ...], Field(min_length=1, max_length=8)]
    """The Kubernetes API server as the manager's Pod reaches it, each address on its own: its
    endpoints (the control plane's addresses, port 6443) and, for a CNI that matches before
    the Service's address is translated, the ``kubernetes`` Service's address (port 443)."""

    @field_validator("openshell_workspace")
    @classmethod
    def one_segment(cls, workspace: str | None) -> str | None:
        # OpenShell separates a routable name's segments with "--".
        if workspace is not None and "--" in workspace:
            raise ValueError("runtime_manager.volumes.openshell_workspace holds no '--'")
        return workspace

    @field_validator("kubernetes_api")
    @classmethod
    def addresses(cls, flows: tuple[Egress, ...]) -> tuple[Egress, ...]:
        for flow in flows:
            cidr = flow.peer.cidr
            if cidr is None or ipaddress.ip_network(cidr).num_addresses != 1:
                raise ValueError("runtime_manager.volumes.kubernetes_api names single addresses")
        return flows


class RuntimeManager(Placement, Capacity):
    """The runtime manager's Pod: its node architecture, PVC and container bounds."""

    openshell_gateway: Name
    """The OpenShell CLI profile's gateway name: ``openshell/gateways/<name>/``."""
    volumes: RuntimeVolumes | None = None
    """Absent, the manager has no Kubernetes authority and leaves the runtime's old
    workspace volumes to the operator's cleanup."""

    @model_validator(mode="after")
    def memory_scratch(self) -> Self:
        # The manager's /tmp is a memory volume, since the runtime token passes there.
        if self.scratch_mib > self.memory_limit_mib:
            raise ValueError("the manager's memory scratch must fit its memory limit")
        return self


_SCHEDULE = (
    r"^(?:@(?:yearly|annually|monthly|weekly|daily|midnight|hourly)"
    r"|[0-9*/,-]{1,32}(?: [0-9*/,-]{1,32}){4})$"
)


_BUCKET = r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$"
_PROFILE = r"^[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}$"
_LEAF = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"


class Maintenance(Model):
    """Opt-in scheduled control-cache trimming (D92): a CronJob in the bundle's namespace
    runs one bounded ``sandbox-science-artifacts maintain --apply`` pass, which does nothing
    while the app's volume is less than ``at_use_percent`` full. The bounds mirror the
    orchestrator's ``MaintenancePolicy``, which a test loads the rendered policy through."""

    schedule: Annotated[str, StringConstraints(pattern=_SCHEDULE)] = "@daily"
    """A five-field cron expression or a macro such as ``@daily``, in the controller's time
    zone; names (``MON``), ``?`` and ``TZ=`` are refused."""
    at_use_percent: Annotated[int, Field(strict=True, ge=1, le=100)] = 70
    max_references: Annotated[int, Field(strict=True, ge=1, le=100)] = 25
    max_bytes: Annotated[int, Field(strict=True, ge=1, le=64 * 1024**3)] = 1024**3
    min_age_seconds: Annotated[int, Field(strict=True, ge=0, le=3650 * 86400)] = 86400
    deadline_seconds: Annotated[int, Field(strict=True, ge=60, le=86400)] = 3600
    """The Job's ``activeDeadlineSeconds``: a pass still running then is stopped; the next
    one resumes from the cursor."""
    storage_credentials: Annotated[str, StringConstraints(pattern=_LEAF)] | None = None
    """The key of control's Secret (one of its ``extra_files``) holding the SDK credentials
    file of a read-only key on the artifact store, with which the pass verifies remote
    copies before it evicts. The pass never gets control's own credentials file, so the
    renderer refuses ``[maintenance]`` without it when control's environment names one."""
    storage_profile: Annotated[str, StringConstraints(pattern=_PROFILE)] | None = None
    """That key's profile, as ``AWS_PROFILE``; without it, the SDK's default profile
    (control's ``AWS_PROFILE`` is not passed)."""


CHECKPOINT_WORKER_FILES: tuple[str, ...] = (
    "checkpoint-upload.toml",
    "checkpoint-kept.toml",
    "checkpoint-s3-credentials",
    "checkpoint-s3-config",
)
"""With ``[checkpoint]``, the worker's further keys: the two buckets' destination settings
(no credential) and the SDK files of its read-only verify key."""
CHECKPOINT_UPLOAD_KEYS: tuple[str, ...] = ("credentials", "config")
"""The keys of the checkpoint Job's Secret in the sandbox namespace: the upload key's SDK
credential and config files, and nothing else."""


def _object_store(value: str) -> str:
    url = urlsplit(value)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or any(c.isspace() for c in value)
    ):
        raise ValueError("checkpoint.endpoint is the object store's http(s)://host[:port]")
    return value


class CheckpointJob(Capacity):
    """The checkpoint Job's container bounds: its scratch holds one 16 MiB chunk and the
    encoder's path index, which grows with the number of files (about 100 bytes each)."""

    cpu_request_millis: Count = 250
    cpu_limit_millis: Count = 2000
    memory_request_mib: Count = 256
    memory_limit_mib: Count = 1024
    ephemeral_request_mib: Count = 512
    ephemeral_limit_mib: Count = 2048
    scratch_mib: Count = 1024


class Checkpoint(Model):
    """Workspace checkpoints by Job (D92, docs/KUBERNETES-BUNDLE.md#workspace-checkpoints):
    a short-lived Job the operator creates in the sandbox namespace mounts a suspended
    sandbox's volume read-only and writes its checkpoint to the upload bucket with a key
    that can write nothing else; the worker verifies it with a read-only key and records
    it; the operator's keeper key copies it into the kept bucket. The bundle renders the
    Job's NetworkPolicy and the pool's egress to the object store; ``checkpoint-job``
    renders each Job."""

    upload_secret: Name
    """The Secret in the sandbox namespace with the upload key's SDK files (``credentials``
    and ``config``), which only checkpoint Jobs mount. The operator creates it."""
    upload_profile: Annotated[str, StringConstraints(pattern=_PROFILE)] = "checkpoint-upload"
    verify_profile: Annotated[str, StringConstraints(pattern=_PROFILE)] = "checkpoint-verify"
    """The profile in the worker's ``checkpoint-s3-*`` files: read-only on both buckets."""
    restore_secret: Name | None = None
    """The Secret in the sandbox namespace with the restore key's SDK files (``credentials``
    and ``config``): read-only on the kept bucket, mounted only by restore Jobs. Absent,
    no restore Job can be rendered. By default it exists only while a restore Job runs:
    ``restore --restore-key`` creates and deletes it, and ``site``'s ``secrets.sh`` does not
    make it."""
    standing_restore_secret: bool = False
    """Keep the restore Secret in the sandbox namespace for good instead (an explicit opt-in:
    the key reads every project's kept checkpoints, beside untrusted sandboxes): ``site``'s
    ``secrets.sh`` then makes it, and only then does ``restore --standing-secret`` use it."""
    restore_profile: Annotated[str, StringConstraints(pattern=_PROFILE)] = "checkpoint-restore"
    upload_bucket: Annotated[str, StringConstraints(pattern=_BUCKET)]
    kept_bucket: Annotated[str, StringConstraints(pattern=_BUCKET)]
    prefix: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]{1,64}$")] = "sandbox-science"
    endpoint: Annotated[str, StringConstraints(max_length=2048), AfterValidator(_object_store)]
    region: Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]{1,64}$")] = "garage"
    addressing_style: Literal["auto", "path", "virtual"] = "path"
    object_store: Egress
    """The object store's Pods and port: the Job's only peer besides DNS, and the pool's,
    whose worker verifies there."""
    run_as_user: Annotated[int, Field(strict=True, ge=1, le=2147483647)]
    """The sandbox user, who owns the workspace's files, for checkpoint and restore Jobs
    alike: a checkpoint Job reads them as it, so a file the sandbox made unreadable fails
    the checkpoint by name rather than being read with more authority, and a restore Job
    writes them as it. Required, with no default: the research images run as uid 1000
    (D77) while the test deployment's sandbox ran as 10001, so the operator confirms the
    owner (``ls -ln``) and sets it."""
    run_as_group: Annotated[int, Field(strict=True, ge=1, le=2147483647)]
    """The sandbox Pod's ``fsGroup`` (OpenShell sets it to the sandbox's group). A workspace
    volume's root belongs to root with this group, group-writable and set-group-ID, so a
    restore Job writes it through this group; it refuses a root-owned root of another
    group."""
    deadline_seconds: Annotated[int, Field(strict=True, ge=60, le=86400)] = 7200
    keep: Annotated[int, Field(strict=True, ge=1, le=100)] = 2
    """Kept checkpoints per workspace; older ones are cleanup candidates, never removed
    automatically."""
    hold_seconds: Annotated[int, Field(strict=True, ge=600, le=7 * 86400)] = 21600
    """How long a plan holds the sandbox stopped: longer than the Job's deadline."""
    job_ttl_seconds: Annotated[int, Field(strict=True, ge=0, le=7 * 86400)] = 600
    """How long Kubernetes keeps a finished checkpoint Job (``ttlSecondsAfterFinished``).
    Its Pod names the workspace claim, so until it goes a deleted claim stays
    ``Terminating``; ``checkpoint`` deletes its Job itself once verified."""
    job: CheckpointJob = Field(default_factory=CheckpointJob)

    @model_validator(mode="after")
    def separate(self) -> Self:
        if self.upload_bucket == self.kept_bucket:
            raise ValueError("the upload bucket is separate from the kept bucket")
        if self.restore_secret is not None and self.restore_secret == self.upload_secret:
            raise ValueError("the restore key's Secret is separate from the upload key's")
        if self.standing_restore_secret and self.restore_secret is None:
            raise ValueError("checkpoint.standing_restore_secret needs restore_secret")
        if self.hold_seconds <= self.deadline_seconds:
            raise ValueError("checkpoint.hold_seconds must outlast the Job's deadline")
        return self


_HEADER = rf"^{HEADER_NAME}$"
"""A credential header's name, as the managed records and the policy take it (MC-16)."""
_VARIABLE = rf"^{PROVIDER_KEY}$"
"""A provider's key, as the managed records and the policy's placeholders take it."""
_SERVER = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_PROJECT = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
DEFAULT_CONNECTORS = 8
"""Projects a site gives connector sandboxes by default (docs/specs/connector-sandboxes.md,
CS-1), until the cluster's qualification measures their cost."""
MAX_CONNECTORS = 32
"""The most projects a site may give connector sandboxes."""


class McpDirectServer(Model):
    """A server the agent runtime's direct client reaches, or with ``[connectors]`` each
    connector sandbox it is named for: its credential headers, each the variable in the
    sandbox that holds its provider's placeholder. Its URL is the project policy's."""

    credentials: dict[
        Annotated[str, StringConstraints(pattern=_HEADER)],
        Annotated[str, StringConstraints(pattern=_VARIABLE)],
    ] = Field(default_factory=dict, max_length=16)
    projects: (
        Annotated[
            tuple[Annotated[str, StringConstraints(pattern=_PROJECT)], ...],
            Field(min_length=1, max_length=MAX_CONNECTORS),
        ]
        | None
    ) = None
    """With ``[connectors]``, the connector projects this server is for, a narrowing of
    ``[mcp_direct] projects``; by default every one."""


class McpCanaries(Model):
    """Scheduled MCP canaries of the direct path (D103, docs/MCP-CONNECTORS.md, "Canaries"):
    every ``interval`` seconds control asks the agent runtime to list each server. They are
    also what lets control accept the workspace's "Check availability" listing, so they are
    on unless the operator turns them off. The host launcher's ``[canaries]`` has the same
    keys and the same 15-minute default."""

    enabled: bool = True
    interval: Annotated[float, Field(ge=60, le=86400)] = 900.0
    """Seconds between runs: 15 minutes by default."""


class McpDirect(Model):
    """The direct MCP path in the cluster (D98, docs/MCP-CONNECTORS.md): the agent's
    connector calls made by the runtime's own client in its sandbox, through OpenShell's
    native rules and the policy middleware. The site generator puts the site's policy,
    pool ceiling and targets into the manager's Secret, from which the manager compiles
    the runtime sandbox's egress at each creation with the project's classification
    revisions in force, and a binding-only token for the worker, which binds the sandbox
    and reads those revisions. The
    manager Pod registers ``provider`` with the gateway from the Secret
    ``provider_secret`` (made by the operator with ``kubectl create secret generic …
    --from-env-file=<path>``, docs/KUBERNETES-PREP.md) in an init container of its own,
    and attaches it to the runtime's sandbox."""

    project: Annotated[str, StringConstraints(pattern=_PROJECT)] | None = None
    """The one project of the direct path; with ``[connectors]``, read as ``projects =
    [project]``, with a notice to write ``projects``."""
    projects: (
        Annotated[
            tuple[Annotated[str, StringConstraints(pattern=_PROJECT)], ...],
            Field(min_length=1, max_length=MAX_CONNECTORS),
        ]
        | None
    ) = None
    """With ``[connectors]``, the projects that get connector sandboxes, each a site project
    (docs/specs/connector-sandboxes.md, CS-21)."""
    servers: dict[ServerName, McpDirectServer] = Field(min_length=1, max_length=64)
    """Each server, by a name the managed records take (``contracts.managed_connectors``)."""
    about: dict[
        Annotated[str, StringConstraints(pattern=rf"^{_SERVER}(?:/{_SERVER})?$")],
        Annotated[str, StringConstraints(max_length=200)],
    ] = Field(default_factory=dict)
    index: (
        tuple[Annotated[str, StringConstraints(pattern=rf"^{_SERVER}(?:/{_SERVER})?$")], ...] | None
    ) = None
    provider: OperatorProviderName = "crypto-research-mcp"
    """The OpenShell provider with the servers' credentials, the operator's: never named
    ``ss-mcp-…``, the registrar's own."""
    canaries: McpCanaries = Field(default_factory=McpCanaries)
    provider_secret: Name
    """The Secret with the provider's ``CF_ACCESS_CLIENT_ID`` and ``CF_ACCESS_CLIENT_SECRET``,
    which only the manager Pod's registering init container reads, as its environment."""
    auth_hosts: tuple[
        Annotated[str, StringConstraints(pattern=r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")],
        ...,
    ] = Field(default=(), max_length=64)
    """The hosts the auth sandboxes of the managed ``oauth`` servers may reach, over HTTPS
    with ``GET`` and ``POST`` on port 443 (docs/specs/managed-connectors-and-skills.md,
    MC-35, MC-52): the first helper policy's ``auth`` rules, which ``policy add --helpers``
    approves; a host is a skill source's or an auth host, never both."""

    @model_validator(mode="after")
    def indexed(self) -> Self:
        if self.project is not None and self.projects is not None:
            raise _rule("mcp_direct names its projects in projects: leave project out")
        named = self.projects or ((self.project,) if self.project is not None else ())
        if len(set(named)) != len(named):
            raise _rule("mcp_direct.projects lists a project once")
        for project in named:
            problem = project_id_label_problem(project)
            if problem is not None:
                raise ValueError(f"{problem}; this project cannot use [mcp_direct]")
        for name, server in self.servers.items():
            if set(server.projects or ()) - set(named):
                raise _rule(
                    f"mcp_direct.servers.{name}.projects names a project mcp_direct does not"
                )
        for key in (*self.about, *(self.index or ())):
            if key.partition("/")[0] not in self.servers:
                raise ValueError("mcp_direct.about and index name one of mcp_direct.servers")
        return self

    def named(self) -> tuple[str, ...]:
        """The projects it names: ``projects``, else its one ``project``."""
        return self.projects or ((self.project,) if self.project is not None else ())


CONNECTOR_REQUESTS = KubernetesResources(
    cpu_millicores=100, memory_mib=256, ephemeral_storage_mib=256
)
"""A connector sandbox's requests by default (docs/specs/connector-sandboxes.md, CS-32)."""
CONNECTOR_LIMITS = KubernetesResources(
    cpu_millicores=1000, memory_mib=768, ephemeral_storage_mib=512
)
"""A connector sandbox's limits by default: its client holds at most 64 MiB of answers."""


class ConnectorAnchor(Model):
    """The ready-made claims connector sandboxes mount read-only under ``/sandbox``, so that
    OpenShell gives them no workspace claim of their own: one of the gateway's default size
    in its class, which each replacement would leave Released. Each connector project has
    two read-write-once claims, which its connectors mount in turn: a replacement mounts
    the one its predecessor does not hold, since a read-write-once claim a sandbox holds on
    one node cannot be attached on another. The bundle renders them in the sandbox
    namespace, labelled attachable for the instance's OpenShell workspace, as OpenShell's
    resource admission requires of a claim a sandbox names; the runtime manager never
    creates or deletes them."""

    openshell_workspace: Name
    """The instance's OpenShell workspace, which the claims'
    ``openshell.ai/sandbox-attachable-workspace`` label names."""
    storage_class: Name | None = None
    """The claims' class; by default the cluster's default class. An ordinary replicated
    class that any node can attach: not one that keeps a claim's data on one node."""
    size: Annotated[str, StringConstraints(pattern=r"^[0-9]{1,4}(?:Mi|Gi)$")] = "64Mi"
    """Each claim's size: small, from 16Mi to 1Gi."""
    mode: Literal["pairs"] = "pairs"
    """The claims' layout: ``pairs``, two for each connector project, the one built."""

    @field_validator("openshell_workspace")
    @classmethod
    def one_segment(cls, workspace: str) -> str:
        if "--" in workspace:
            raise ValueError("connectors.anchor.openshell_workspace holds no '--'")
        return workspace

    @field_validator("size")
    @classmethod
    def small(cls, size: str) -> str:
        mebibytes = int(size[:-2]) * (1024 if size.endswith("Gi") else 1)
        if not 16 <= mebibytes <= 1024:
            raise _rule("connectors.anchor.size is from 16Mi to 1Gi: the claims hold nothing")
        return size


class Connectors(Model):
    """Connector sandboxes in the cluster (opt-in, docs/specs/connector-sandboxes.md): each
    project ``[mcp_direct] projects`` names gets a connector sandbox of its own, which the
    runtime manager owns and makes through the OpenShell gateway, compiled from that
    project's policy revision in force, and the agent runtime's sandbox makes no MCP request.
    Absent, ``[mcp_direct]`` keeps its one project on the direct path."""

    max: Annotated[int, Field(strict=True, ge=1, le=MAX_CONNECTORS)] = DEFAULT_CONNECTORS
    """At most this many projects get connector sandboxes (CS-1)."""
    runtime_class_name: (
        Annotated[str, StringConstraints(pattern=r"^kata(?:-[a-z0-9]+)*$")] | None
    ) = None
    """The connector sandboxes' Kata RuntimeClass; by default the agent runtime's."""
    node_selector: dict[str, str] | None = Field(default=None, max_length=31)
    """The node labels they need besides amd64; by default the agent runtime's."""
    requests: KubernetesResources = CONNECTOR_REQUESTS
    limits: KubernetesResources = CONNECTOR_LIMITS
    anchor: ConnectorAnchor | None = None
    """Required: without it OpenShell would give every connector sandbox a workspace claim
    of its own."""

    @model_validator(mode="after")
    def anchored(self) -> Self:
        if self.anchor is None:
            raise _rule(
                "[connectors] needs [connectors.anchor], the claims connector sandboxes "
                "mount: without them OpenShell would give each a workspace claim of its own"
            )
        for field in KubernetesResources.model_fields:
            if getattr(self.requests, field) > getattr(self.limits, field):
                raise _rule(f"connectors.requests.{field} exceeds its limit")
        return self


FETCH_REQUESTS = KubernetesResources(cpu_millicores=100, memory_mib=256, ephemeral_storage_mib=256)
"""A fetch sandbox's requests by default (docs/specs/managed-connectors-and-skills.md, MC-36)."""
FETCH_LIMITS = KubernetesResources(cpu_millicores=1000, memory_mib=1024, ephemeral_storage_mib=512)
"""A fetch sandbox's limits by default: git writes at most 64 MiB of a pack's one commit."""


class Fetches(Model):
    """Fetch sandboxes for the managed skill sources (opt-in,
    docs/specs/managed-connectors-and-skills.md, MC-36): the runtime manager makes one for
    each fetch from the image of the site's profile ``profile``, which must have git and
    Python at ``/opt/sandbox-science/bin/python`` (``crypto-base`` has both, ``minimal`` no
    git), under that profile's Kata class and node labels with these requests and limits,
    mounting the fetches' claim, which the bundle renders beside the connectors' anchor
    claims for the same OpenShell workspace. Needs ``[connectors]``: beside connector
    sandboxes the manager binds no runtime sandbox, so its worker client may act for the
    helper sandboxes' project too."""

    profile: Annotated[str, StringConstraints(pattern=_PROJECT)]
    requests: KubernetesResources = FETCH_REQUESTS
    limits: KubernetesResources = FETCH_LIMITS

    @model_validator(mode="after")
    def bounded(self) -> Self:
        for field in KubernetesResources.model_fields:
            if getattr(self.requests, field) > getattr(self.limits, field):
                raise _rule(f"fetches.requests.{field} exceeds its limit")
        return self


def anchor_digest(namespace: str, workspace: str, slot: int | str) -> str:
    """The 10 hex digits that name an anchor slot's claims (MC-28), or with ``".fetches"``,
    which no slot's number is, the fetch sandboxes' claim (MC-36): of the bundle's
    namespace, the OpenShell workspace and the slot together, so that two instances
    sharing a sandbox namespace never name the same claim."""
    return hashlib.sha256(f"{namespace}\n{workspace}\n{slot}".encode()).hexdigest()[:10]


class BundleConfig(Model):
    name: Annotated[Name, StringConstraints(max_length=40)]
    namespace: Name
    images: Images
    app: Placement
    pool: Placement
    runtime_manager: RuntimeManager
    secrets: Secrets
    network: Network
    models: ModelCatalog
    control: Service = Service()
    workspace: Workspace = Workspace()
    worker: Service = Service()
    middleware: Service = Service()
    cache: Service = Service()
    ingress: Ingress | None = None
    sandboxes: Sandboxes | None = None
    """Absent, nothing is rendered outside the bundle's own namespace."""
    maintenance: Maintenance | None = None
    """Absent, no cache trimming is scheduled."""
    alerts: Alerts | None = None
    """Absent, no alert rules are rendered."""
    mcp_direct: McpDirect | None = None
    """Absent, the agent runtime makes no MCP request."""
    connectors: Connectors | None = None
    """Absent, ``[mcp_direct]`` serves its one project on the direct path."""
    fetches: Fetches | None = None
    """Absent, the managed skill sources' fetches wait as asked: nothing in the cluster
    makes them."""
    checkpoint: Checkpoint | None = None
    """Absent, no checkpoint Job can be rendered and the pool does not reach the store."""
    image_pull_secret: Name = "ghcr-pull"  # noqa: S105 - a Secret's name, not a value
    """The registry Secret (``kubernetes.io/dockerconfigjson``) in the bundle's namespace that
    every rendered Pod names in ``imagePullSecrets``: the app, the pool, the runtime manager,
    the maintenance CronJob's and the release Job's. The images are private
    (docs/KUBERNETES-PREP.md, step 1); a Secret that does not exist only draws a kubelet
    warning, and a public image still pulls."""

    @model_validator(mode="after")
    def remote_workspace(self) -> Self:
        # The workspace leaves loopback only behind the ingress that authenticates and
        # encrypts, and that ingress needs it to (a Pod IP is not loopback).
        if self.workspace.allow_remote and self.ingress is None:
            raise ValueError("workspace.allow_remote requires an [ingress] section")
        if self.ingress is not None and not self.workspace.allow_remote:
            raise ValueError("an [ingress] section requires workspace.allow_remote = true")
        return self

    @model_validator(mode="after")
    def egress_outside_cluster(self) -> Self:
        cluster = self.network.cluster
        if cluster is None:
            return self
        egress = [
            *(
                (f"network.{name}[{index}]", entry)
                for name in ("app_egress", "pool_egress")
                for index, entry in enumerate(getattr(self.network, name))
            ),
            *(
                [("checkpoint.object_store", self.checkpoint.object_store)]
                if self.checkpoint is not None
                else []
            ),
        ]
        ranges = cluster.ranges()
        for location, entry in egress:
            if entry.peer.cidr is None:
                continue
            network = ipaddress.ip_network(entry.peer.cidr)
            for where, own in ranges:
                if network.version == own.version and network.overlaps(own):
                    raise PydanticCustomError(
                        "cidr_overlap",
                        "{location}.peer.cidr overlaps {where}: the cluster's own Pods, "
                        "Services and API server are reached through selectors, never an "
                        "egress CIDR",
                        {"location": location, "where": where},
                    )
        return self

    @model_validator(mode="after")
    def connector_projects_named(self) -> Self:
        """``[mcp_direct]`` names one project on the direct path; with ``[connectors]`` the
        projects that get connector sandboxes (CS-21), whose anchor claims are in the sandbox
        namespace."""
        direct = self.mcp_direct
        if self.connectors is None:
            if direct is not None and (
                direct.project is None
                or direct.projects is not None
                or any(server.projects is not None for server in direct.servers.values())
            ):
                raise _rule(
                    "mcp_direct names its one project in project on the direct path; "
                    "projects, and a server's projects, need [connectors]"
                )
            return self
        if direct is None:
            raise _rule("[connectors] needs [mcp_direct], the servers and their projects")
        if self.sandboxes is None:
            raise _rule("[connectors] needs [sandboxes]: its anchor claims are in that namespace")
        if not direct.named():
            raise _rule("with [connectors], mcp_direct.projects names the projects that get them")
        if len(direct.named()) > self.connectors.max:
            raise _rule("mcp_direct names more connector projects than connectors.max allows")
        anchor = self.connectors.anchor
        if anchor is not None:
            volumes = self.runtime_manager.volumes
            workspace = volumes.openshell_workspace if volumes is not None else None
            if workspace is not None and workspace != anchor.openshell_workspace:
                raise _rule(
                    "connectors.anchor.openshell_workspace and "
                    "runtime_manager.volumes.openshell_workspace name the instance's one "
                    "OpenShell workspace"
                )
        return self

    @model_validator(mode="after")
    def fetches_beside_connectors(self) -> Self:
        if self.fetches is not None and self.connectors is None:
            raise _rule(
                "[fetches] needs [connectors]: without them the manager's worker client binds "
                "the runtime's sandbox, and the fetches' claim is the anchors' kind"
            )
        if self.mcp_direct is not None and self.mcp_direct.auth_hosts and self.fetches is None:
            raise _rule(
                "[mcp_direct] auth_hosts needs [fetches]: the oauth servers' auth jobs run in "
                "helper sandboxes of the fetches' image and claim (MC-52)"
            )
        return self

    def connector_projects(self) -> tuple[str, ...]:
        """The projects that get connector sandboxes: none without ``[connectors]``."""
        if self.connectors is None or self.mcp_direct is None:
            return ()
        return self.mcp_direct.named()

    def connector_servers(self, project: str) -> tuple[str, ...]:
        """The ``[mcp_direct.servers]`` named for ``project``'s connector, before its policy
        leaves any out (CS-22)."""
        direct = self.mcp_direct
        if direct is None or project not in self.connector_projects():
            return ()
        return tuple(
            name
            for name, server in direct.servers.items()
            if server.projects is None or project in server.projects
        )

    def connector_notice(self) -> str | None:
        """What ``site`` says of an older ``[mcp_direct] project`` with ``[connectors]``,
        which it reads as ``projects``, so that nothing widens without the file naming it."""
        direct = self.mcp_direct
        if self.connectors is None or direct is None or direct.project is None:
            return None
        return (
            f"mcp_direct.project is read as projects = [{direct.project!r}]: write projects, "
            "the projects that get connector sandboxes"
        )

    def mcp_project(self) -> str | None:
        """The one project ``[mcp_direct]`` names first: the direct path's, which the
        workspace is told (``--mcp-project``), or the first connector project; None without
        one. With ``[connectors]`` control's status names each project's services."""
        direct = self.mcp_direct
        if direct is None:
            return None
        named = direct.named()
        return named[0] if named else None

    @model_validator(mode="after")
    def checkpoint_namespace(self) -> Self:
        # The Job runs beside the volumes, in the namespace OpenShell creates sandboxes in.
        if self.checkpoint is not None and self.sandboxes is None:
            raise ValueError("[checkpoint] requires [sandboxes] to name the sandbox namespace")
        # The runtime's workspace claims are in the sandbox namespace too.
        if self.runtime_manager.volumes is not None and self.sandboxes is None:
            raise ValueError(
                "[runtime_manager.volumes] requires [sandboxes] to name the sandbox namespace"
            )
        return self

    @model_validator(mode="after")
    def cache_peers(self) -> Self:
        if self.secrets.cache is not None and not self.network.sandboxes:
            raise ValueError("a package cache requires approved sandbox peers")
        for role, service, secret in (
            ("control", self.control, self.secrets.control),
            ("workspace", self.workspace, self.secrets.workspace),
            ("worker", self.worker, self.secrets.worker),
            ("middleware", self.middleware, self.secrets.middleware),
            ("cache", self.cache, self.secrets.cache),
        ):
            if secret is None:
                if service.environment:
                    raise ValueError("environment requires an enabled service")
                continue
            projected = {
                f"/private/{name}" for name in (*projected_files(self, role), *secret.extra_files)
            }
            for name, value in service.environment.items():
                if name in _AWS_FILES and value not in projected:
                    raise ValueError(
                        "SDK credential/config paths require that service's projection"
                    )
                if name in _MANAGED_DIRECTORIES and value != (
                    f"/var/lib/sandbox-science/{role}-{_MANAGED_DIRECTORIES[name]}"
                ):
                    raise ValueError("service directories must use the role's managed PVC path")
        return self


def skipped_checks(config: BundleConfig) -> tuple[str, ...]:
    """Checks the bundle leaves out for want of an optional section, for the CLI to print."""
    if config.network.cluster is None:
        return (
            "egress CIDRs not checked against the cluster's own ranges: [network.cluster] "
            "is absent",
        )
    return ()


def projected_files(config: BundleConfig, role: str) -> tuple[str, ...]:
    """The keys ``role``'s Secret must hold: ``REQUIRED_FILES``'s, and with ``[mcp_direct]``
    the runtime manager's direct MCP ones and the availability check's token (the
    workspace's) and its digest (control's), and with ``[connectors]`` too control's managed
    file; with a package cache, the attribution key the middleware and the cache share."""
    files = REQUIRED_FILES[role]
    if config.checkpoint is not None and role == "worker":
        files = (*files, *CHECKPOINT_WORKER_FILES)
    if config.mcp_direct is not None:
        if role == "runtime-manager":
            files = (*files, *DIRECT_MANAGER_FILES)
        files = (*files, *DIRECT_CHECK_FILES.get(role, ()))
        if role == "control" and config.connectors is not None:
            files = (*files, MANAGED_FILE)
        if role == "runtime-manager" and config.connectors is not None:
            files = (*files, SEALING_KEY)
    ingress = config.ingress
    forward = ingress.forward_auth if ingress is not None else None
    if role == "workspace" and forward is not None and forward.shared_secret:
        files = (*files, FORWARD_AUTH_SECRET)
    if role == "cache" or (role == "middleware" and config.secrets.cache is not None):
        files = (*files, CACHE_ATTRIBUTION_KEY)
    return files


def load(path: Path) -> BundleConfig:
    """Read only the bounded TOML input, never referenced Secrets or kubeconfig."""
    try:
        with path.open("rb") as source:
            raw = source.read(65537)
        if len(raw) > 65536:
            raise BundleError("deployment configuration exceeds 64 KiB")
        # JSON mode accepts TOML arrays for immutable tuples while retaining strict scalars.
        import json

        return BundleConfig.model_validate_json(json.dumps(tomllib.loads(raw.decode("utf-8"))))
    except ValidationError as exc:
        reported = [_reported(error) for error in exc.errors() if error["type"] in _REPORTED]
        if reported:
            raise BundleError(
                f"invalid deployment configuration: {'; '.join(sorted(set(reported)))}"
            ) from None
        raise BundleError(
            "invalid deployment configuration; check required fields and bounds"
        ) from None
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise BundleError("cannot read a valid deployment TOML configuration") from exc


def _reported(error: ErrorDetails) -> str:
    """A reported error with its location: a rule across fields names them in its message."""
    if error["type"] in ("cidr_overlap", "bundle_rule"):
        return error["msg"]
    where = ".".join(str(part) for part in error["loc"])
    return f"{where}: {error['msg']}"
