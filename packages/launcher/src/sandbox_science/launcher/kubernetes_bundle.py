# SPDX-License-Identifier: MIT
"""Pure rendering of trusted services; agents remain in separate OpenShell sandboxes."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from typing import cast

import yaml

from sandbox_science.contracts import openshell_host_keys
from sandbox_science.contracts.slots import HELD_SECONDS, LIVE_HELD_SECONDS, SLOT_EVENT

from . import kubernetes_checkpoint, toml
from .kubernetes_config import (
    CHECK_TOKEN,
    FORWARD_AUTH_SECRET,
    GATEWAY_PROFILE,
    KEEP_ANNOTATION,
    LONGHORN_SETTINGS,
    RUNTIME_VOLUME_POLICY_MESSAGE,
    Alerts,
    BundleConfig,
    BundleError,
    Capacity,
    ForwardAuth,
    Ingress,
    Maintenance,
    Peer,
    Placement,
    RuntimeVolumes,
    Secret,
    Service,
    anchor_digest,
    projected_files,
)

COPY_HELPER = "/usr/local/libexec/sandbox-science/copy-credentials.py"
STATE_HELPER = "/usr/local/libexec/sandbox-science/initialize-state.py"
PRIVATE = "/private"
DATA = "/var/lib/sandbox-science"
MANAGER = "runtime-manager"
XDG = f"{PRIVATE}/xdg"
"""The manager's OpenShell CLI tree (``XDG_CONFIG_HOME``), built by its copy init."""
HOST_KEYS = f"{XDG}/{openshell_host_keys.PINS}"
"""Where the manager's OpenShell CLI pins the SSH host key of each sandbox it uploads to
(OpenShell 0.1.11; ``sandbox upload`` runs over SSH, and fails where it cannot write the
pin): the one place under ``/private`` the manager's container may write, a memory volume
of its own whose mount point the copy init makes. A pin is a cache of what the gateway
publishes, not a secret, and the manager drops a sandbox's when it has deleted the sandbox
(``runtime_owner``)."""
HOST_KEYS_VOLUME = f"{MANAGER}-host-keys"
RUNTIME_CREDENTIALS = "/run/sandbox-science/runtime-credentials"
"""Control's memory volume for the runtime token it mints; no other container mounts it."""
WORKSPACE_LOGIN = "/run/sandbox-science/workspace-login"
"""With forward auth, the workspace's memory volume for the operator's login URL, which
logs in as an admin: off the app PVC, which is backed up, and no other container mounts
it."""
LOGIN_URL_FILE = f"{WORKSPACE_LOGIN}/login-url"
WORKSPACE_PORT = 8200
PREVIEW_PORT = 8201
LOOPBACK = "127.0.0.1"
POD_NETWORK = "0.0.0.0"  # noqa: S104 - every interface of the Pod, only behind the ingress
CONTROL_PORT = 8443
MANAGER_PORT = 8444
CONNECTOR_PORT = 8445
"""Control's connector listener, which only connector sandboxes' policies name
(docs/specs/connector-sandboxes.md, CS-9)."""
CONTROL_START_SECONDS = 1800
"""How long control's container has to start listening (its ``startupProbe``): a store
migration at an upgrade can take minutes. Control and the workspace each wait up to 25
of them for a store the other holds while it migrates (``STARTUP_PATIENCE``)."""
ROLLOUT_MARGIN_SECONDS = 600
"""What the application Deployment's progress deadline allows beyond control's start: the
Pod's scheduling, its volume's attachment and its image pulls."""
ANCHOR = "anchor"
"""The infix of the connector sandboxes' anchor claims in the sandbox namespace."""
FETCH = "fetch"
"""The infix of the fetch sandboxes' claim in the sandbox namespace (MC-36)."""
ANCHOR_SLOT = "sandbox-science.io/connector-slot"
"""The label naming the anchor slot a claim is of (MC-28): the runtime manager gives each
connector project a slot as it needs one."""
ANCHOR_NAMESPACE = "sandbox-science.io/connector-namespace"
"""The label naming the bundle's namespace an anchor claim is of: two instances may share a
sandbox namespace, and the operator deletes a slot's claims by both labels."""
ATTACHABLE = "openshell.ai/sandbox-attachable"
ATTACHABLE_WORKSPACE = "openshell.ai/sandbox-attachable-workspace"
"""The labels OpenShell's resource admission requires of a claim a sandbox's driver config
names: attachable, and for which OpenShell workspace."""
SETTINGS_ENV = "SANDBOX_SCIENCE_RUNTIME_MANAGER_SETTINGS"
APPLICATION = "sandbox-science"
APPLICATION_LABEL = "app.kubernetes.io/name"
LOG_FORMAT = {"SS_LOG_FORMAT": "json"}
"""Every container logs JSON lines for Loki (D103) rather than the local text format."""
UNIT = "sandbox-science-unit"
UNIT_DIR = "/etc/sandbox-science"
"""Where the pool Pod's containers read the unit config (a ConfigMap, never a credential)."""
UNIT_VOLUME = "unit-config"
POOL_SERVICES = ("worker", "middleware", "cache")
OPENSHELL_CLI = "/usr/local/bin/openshell"
"""The OpenShell CLI in the ``trusted-app`` image (images/Containerfile)."""
RBAC = "rbac.authorization.k8s.io"
ADMISSION = "admissionregistration.k8s.io"
SERVICE_ACCOUNT = "/var/run/secrets/kubernetes.io/serviceaccount"
"""Where the runtime manager finds its service account's token and the cluster's CA, with
``runtime_manager.volumes`` (``runtime_manager.settings.SERVICE_ACCOUNT``)."""
API_VOLUME = "kubernetes-api"
TOKEN_SECONDS = 3600
"""How long the manager's projected token lasts; the kubelet renews it before then."""
VOLUMES = "runtime-volumes"
"""The suffix of the RBAC objects and the admission policy of the runtime's volumes."""
RUNTIME_CLAIM = r"^workspace-[a-z0-9]([-a-z0-9]*[a-z0-9])?--ss-orch-[0-9a-f]{10}$"
"""The workspace claim OpenShell makes for a runtime sandbox (``runtime_manager.volumes``), in
any OpenShell workspace."""
UNCHANGED_FIELDS = (
    "metadata.labels",
    "metadata.annotations",
    "metadata.finalizers",
    "metadata.ownerReferences",
    "spec.accessModes",
    "spec.storageClassName",
    "spec.mountOptions",
    "spec.nodeAffinity",
    "spec.csi",
    "spec.volumeAttributesClassName",
    "spec.claimRef",
    "spec.capacity",
)
"""The PV's fields that the runtime manager's release may not change, absent included: what
else an update of a Released PV could change."""
DYNAMIC_FIELD = "spec.capacity"
"""The one field of ``UNCHANGED_FIELDS`` the rule reads through ``dyn``: the API server's
schema types ``capacity`` as a map of quantities, each a string or a number, which CEL's type
checker does not resolve (``undefined field 'capacity'``). Every other field is read typed,
which is what catches a misspelt name."""
PROVIDER_KEYS = ("CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET")
"""The provider Secret's keys the registering init container gets (``access_provider.KEYS``)."""
REGISTER_PROVIDER = "register-mcp-provider"
"""The manager Pod's init container that registers the direct path's provider (D98)."""
PROVIDER_SUBPATH = "runtime/provider"
"""The directory of the manager's PVC that holds its ``request refresh-provider`` alone,
in its state directory (``runtime_manager.records.PROVIDER_REFRESH``)."""
PROVIDER_DIRECTORY = f"{DATA}/{PROVIDER_SUBPATH}"
PROVIDER_REFRESH = f"{PROVIDER_DIRECTORY}/provider-refresh.json"
"""The manager's ``request refresh-provider``, which that init container answers."""
_INIT = Capacity(
    cpu_request_millis=50, cpu_limit_millis=100, memory_request_mib=32, memory_limit_mib=128
)


def _labels(config: BundleConfig, component: str | None = None) -> dict[str, str]:
    result = {"app.kubernetes.io/part-of": config.name}
    if component is not None:
        result["app.kubernetes.io/component"] = component
    return result


def _identity(config: BundleConfig) -> dict[str, str]:
    """The labels a log collector (Alloy, docs/KUBERNETES-BUNDLE.md#log-collection) and
    ``kubectl`` select this instance's Pods by: the application and the instance's name.
    Selectors and NetworkPolicies keep to ``_labels``, so these never decide who may talk
    to whom."""
    return {APPLICATION_LABEL: APPLICATION, "app.kubernetes.io/instance": config.name}


def _object(
    config: BundleConfig,
    kind: str,
    suffix: str,
    annotations: dict[str, str] | None = None,
    namespace: str | None = None,
    **fields: object,
) -> dict[str, object]:
    api = {
        "Deployment": "apps/v1",
        "NetworkPolicy": "networking.k8s.io/v1",
        "Certificate": "cert-manager.io/v1",
        "IngressRoute": "traefik.io/v1alpha1",
    }.get(kind, "v1")
    return {
        "apiVersion": api,
        "kind": kind,
        "metadata": {
            "name": f"{config.name}-{suffix}",
            "namespace": config.namespace if namespace is None else namespace,
            "labels": {**_identity(config), **_labels(config)},
            **({"annotations": annotations} if annotations else {}),
        },
        **fields,
    }


def _security() -> dict[str, object]:
    return {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
        "runAsNonRoot": True,
        "runAsUser": 1000,
        "runAsGroup": 1000,
        "seccompProfile": {"type": "RuntimeDefault"},
    }


def _resources(capacity: Capacity) -> dict[str, object]:
    return {
        "requests": {
            "cpu": f"{capacity.cpu_request_millis}m",
            "memory": f"{capacity.memory_request_mib}Mi",
            "ephemeral-storage": f"{capacity.ephemeral_request_mib}Mi",
        },
        "limits": {
            "cpu": f"{capacity.cpu_limit_millis}m",
            "memory": f"{capacity.memory_limit_mib}Mi",
            "ephemeral-storage": f"{capacity.ephemeral_limit_mib}Mi",
        },
    }


def _peer(peer: Peer) -> dict[str, object]:
    if peer.cidr is not None:
        return {"ipBlock": {"cidr": peer.cidr}}
    result: dict[str, object] = {"namespaceSelector": {"matchLabels": peer.namespace_labels}}
    if peer.pod_labels:
        result["podSelector"] = {"matchLabels": peer.pod_labels}
    return result


def _ports(*ports: int) -> list[dict[str, object]]:
    return [{"protocol": "TCP", "port": port} for port in ports]


def _gateway(config: BundleConfig) -> dict[str, object]:
    """Egress to the OpenShell gateway, for the runtime manager and the pool's worker."""
    gateway = config.network.gateway
    return {"to": [_peer(gateway.peer)], "ports": _ports(*gateway.ports)}


def _policies(config: BundleConfig) -> list[dict[str, object]]:
    network = config.network
    policies = [
        _object(
            config,
            "NetworkPolicy",
            "deny",
            spec={
                "podSelector": {"matchLabels": _labels(config)},
                "policyTypes": ["Ingress", "Egress"],
                "ingress": [],
                "egress": [],
            },
        )
    ]
    for component, external in (("app", network.app_egress), ("pool", network.pool_egress)):
        egress: list[dict[str, object]] = [
            {
                "to": [_peer(network.dns)],
                "ports": [{"protocol": protocol, "port": 53} for protocol in ("TCP", "UDP")],
            }
        ]
        egress.extend({"to": [_peer(flow.peer)], "ports": _ports(*flow.ports)} for flow in external)
        if component == "app":
            ingress = [
                {"from": [_peer(peer) for peer in network.runtimes], "ports": _ports(CONTROL_PORT)},
                {
                    "from": [{"podSelector": {"matchLabels": _labels(config, MANAGER)}}],
                    "ports": _ports(MANAGER_PORT),
                },
            ]
            egress.append(
                {
                    "to": [{"podSelector": {"matchLabels": _labels(config, "pool")}}],
                    "ports": _ports(8100),
                }
            )
            if config.mcp_direct is not None:
                # The workspace asks control, in its own Pod, by control's Service name
                # for the user's availability check (D98) and its status (CS-20).
                own = {"podSelector": {"matchLabels": _labels(config, "app")}}
                ingress.append({"from": [own], "ports": _ports(CONTROL_PORT)})
                egress.append({"to": [own], "ports": _ports(CONTROL_PORT)})
            if config.connectors is not None:
                # Control's connector listener, from the supervisors whose sandboxes'
                # traffic it is: only connector sandboxes' policies name it, and a
                # connection needs its project's registered token (CS-9).
                ingress.append(
                    {
                        "from": [_peer(peer) for peer in network.runtimes],
                        "ports": _ports(CONNECTOR_PORT),
                    }
                )
        else:
            # The gateway connects to each registered middleware at startup and exits if
            # it cannot; the supervisors call it for every request they decide.
            middleware = [*network.supervisors, network.gateway.peer]
            ingress = [
                {
                    "from": [{"podSelector": {"matchLabels": _labels(config, "app")}}],
                    "ports": _ports(8100),
                },
                {"from": [_peer(peer) for peer in middleware], "ports": _ports(50051)},
            ]
            if config.mcp_direct is not None:
                # The manager binds the runtime's sandbox through the worker (D98).
                ingress.append(
                    {
                        "from": [{"podSelector": {"matchLabels": _labels(config, MANAGER)}}],
                        "ports": _ports(8100),
                    }
                )
            # The worker drives the gateway with its own client identity to create every
            # research sandbox.
            egress.append(_gateway(config))
            if config.checkpoint is not None:
                # The worker reads checkpoints back with its read-only key (D92).
                egress.append(kubernetes_checkpoint.object_store_egress(config))
            if config.secrets.cache is not None:
                ingress.append(
                    {"from": [_peer(peer) for peer in network.sandboxes], "ports": _ports(8090)}
                )
        policies.append(
            _object(
                config,
                "NetworkPolicy",
                component,
                spec={
                    "podSelector": {"matchLabels": _labels(config, component)},
                    "policyTypes": ["Ingress", "Egress"],
                    "ingress": ingress,
                    "egress": egress,
                },
            )
        )
    # The manager accepts nothing and reaches only DNS, control's manager port and the
    # OpenShell gateway (KRB-4), and with the direct MCP path the worker, which binds the
    # runtime's sandbox to the project's policy revision (D98).
    manager_egress: list[dict[str, object]] = [
        {
            "to": [_peer(network.dns)],
            "ports": [{"protocol": protocol, "port": 53} for protocol in ("TCP", "UDP")],
        },
        {
            "to": [{"podSelector": {"matchLabels": _labels(config, "app")}}],
            "ports": _ports(MANAGER_PORT),
        },
        _gateway(config),
    ]
    if config.mcp_direct is not None:
        manager_egress.append(
            {
                "to": [{"podSelector": {"matchLabels": _labels(config, "pool")}}],
                "ports": _ports(8100),
            }
        )
    if config.runtime_manager.volumes is not None:
        # The Kubernetes API, for the runtime's workspace volumes.
        manager_egress.extend(
            {"to": [_peer(flow.peer)], "ports": _ports(*flow.ports)}
            for flow in config.runtime_manager.volumes.kubernetes_api
        )
    policies.append(
        _object(
            config,
            "NetworkPolicy",
            MANAGER,
            spec={
                "podSelector": {"matchLabels": _labels(config, MANAGER)},
                "policyTypes": ["Ingress", "Egress"],
                "ingress": [],
                "egress": manager_egress,
            },
        )
    )
    if config.ingress is not None:
        policies.append(_ingress_policy(config, config.ingress))
    return policies


def _forward_auth(ingress: Ingress) -> ForwardAuth | None:
    found = ingress.forward_auth
    return found if found is not None and found.enabled else None


def _login_volume(config: BundleConfig) -> bool:
    """Whether the workspace writes the login URL to a file (``WORKSPACE_LOGIN``): with
    forward auth on, when it does not print it."""
    return config.ingress is not None and _forward_auth(config.ingress) is not None


def _ingress_policy(config: BundleConfig, ingress: Ingress) -> dict[str, object]:
    """An additive policy: the ingress controller's Pods may reach the workspace's two
    listeners and nothing else, and with RS256 login through Authentik (D104) the
    application Pod may reach Authentik's server Pods for the provider's public keys; with
    HS256 it reaches nothing, as the workspace holds the client secret. It adds no
    other egress and no other port; the default-deny and the app policy still decide
    everything else."""
    spec: dict[str, object] = {
        "podSelector": {"matchLabels": _labels(config, "app")},
        "policyTypes": ["Ingress"],
        "ingress": [
            {
                "from": [_peer(peer) for peer in ingress.traefik],
                "ports": _ports(WORKSPACE_PORT, PREVIEW_PORT),
            }
        ],
    }
    forward = _forward_auth(ingress)
    if forward is not None and forward.authentik is not None:  # RS256: the JWKS
        spec["policyTypes"] = ["Ingress", "Egress"]
        spec["egress"] = [
            {"to": [_peer(forward.authentik)], "ports": _ports(*forward.authentik_ports)}
        ]
    return _object(config, "NetworkPolicy", "ingress", spec=spec)


def _routes(config: BundleConfig, ingress: Ingress) -> list[dict[str, object]]:
    """Per host name: a Service, a certificate and an authenticated Traefik route."""
    items: list[dict[str, object]] = []
    for suffix, host, port in (
        ("workspace", ingress.workspace_host, WORKSPACE_PORT),
        ("preview", ingress.preview_host, PREVIEW_PORT),
    ):
        secret = f"{config.name}-{suffix}-tls"
        items.append(_service(config, "app", suffix, (suffix, port)))
        items.append(
            _object(
                config,
                "Certificate",
                suffix,
                spec={
                    "secretName": secret,
                    "dnsNames": [host],
                    "issuerRef": {
                        "name": ingress.issuer,
                        "kind": ingress.issuer_kind,
                        "group": "cert-manager.io",
                    },
                    "privateKey": {"algorithm": "ECDSA", "size": 256, "rotationPolicy": "Always"},
                },
            )
        )
        route = _object(
            config,
            "IngressRoute",
            suffix,
            None
            if ingress.ingress_class is None
            else {"kubernetes.io/ingress.class": ingress.ingress_class},
            spec={
                "entryPoints": [ingress.entry_point],
                "routes": [
                    {
                        "kind": "Rule",
                        "match": f"Host(`{host}`)",
                        # Authentik answers before any request reaches the workspace.
                        "middlewares": [{"name": ingress.authentik_middleware}],
                        "services": [
                            {
                                "name": f"{config.name}-{suffix}",
                                "port": port,
                                "scheme": "http",
                            }
                        ],
                    }
                ],
                "tls": {"secretName": secret},
            },
        )
        items.append(route)
    return items


def _service(
    config: BundleConfig, component: str, suffix: str, *ports: tuple[str, int]
) -> dict[str, object]:
    return _object(
        config,
        "Service",
        suffix,
        spec={
            "type": "ClusterIP",
            "selector": _labels(config, component),
            "ports": [
                {"name": name, "port": port, "targetPort": port, "protocol": "TCP"}
                for name, port in ports
            ],
        },
    )


def data_claim(config: BundleConfig, component: str) -> str:
    """The name of ``component``'s data claim (``_pvc``), in the bundle's namespace."""
    return f"{config.name}-{component}-data"


def _pvc(config: BundleConfig, component: str, placement: Placement) -> dict[str, object]:
    # Only one manager Pod may ever hold its state, even on one node (KRB-9).
    access = "ReadWriteOncePod" if component == MANAGER else "ReadWriteOnce"
    spec: dict[str, object] = {
        "accessModes": [access],
        "volumeMode": "Filesystem",
        "resources": {"requests": {"storage": f"{placement.storage_gib}Gi"}},
    }
    if placement.storage_class is not None:
        spec["storageClassName"] = placement.storage_class
    return _object(config, "PersistentVolumeClaim", f"{component}-data", spec=spec)


def _destination(config: BundleConfig, name: str, file: str) -> str:
    """Where a projected key lands under ``/private``: the manager's gateway profile
    keys form the OpenShell CLI's tree, every other key keeps its name."""
    if name == MANAGER and file in GATEWAY_PROFILE:
        relative = GATEWAY_PROFILE[file]
        if file != "active-gateway":
            relative = f"gateways/{config.runtime_manager.openshell_gateway}/{relative}"
        return f"{XDG.removeprefix(PRIVATE + '/')}/openshell/{relative}"
    return file


def _credentials(
    config: BundleConfig, name: str, secret: Secret, image: str
) -> tuple[dict[str, object], list[dict[str, object]]]:
    files = sorted({*projected_files(config, name), *secret.extra_files})
    source = f"{name}-source"
    destination = f"{name}-credentials"
    init: dict[str, object] = {
        "name": f"copy-{name}",
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["python3", "-I", COPY_HELPER],
        "args": [
            "--source-root",
            "/source",
            "--destination-root",
            PRIVATE,
            # A mount point in a tree the service's container mounts read-only.
            *(
                ["--directories", json.dumps([HOST_KEYS.removeprefix(f"{PRIVATE}/")])]
                if name == MANAGER
                else []
            ),
            "--files",
            json.dumps(
                [[file, _destination(config, name, file)] for file in files],
                separators=(",", ":"),
            ),
        ],
        "securityContext": _security(),
        "resources": _resources(_INIT),
        "volumeMounts": [
            {"name": source, "mountPath": "/source", "readOnly": True},
            {"name": destination, "mountPath": PRIVATE},
        ],
    }
    return init, [
        {
            "name": source,
            "secret": {
                "secretName": secret.name,
                "defaultMode": 292,
                "items": [{"key": file, "path": file} for file in files],
            },
        },
        {"name": destination, "emptyDir": {"medium": "Memory", "sizeLimit": "4Mi"}},
    ]


def _register_provider(config: BundleConfig, image: str) -> dict[str, object]:
    """The manager Pod's init container that registers the direct path's provider with the
    gateway from the operator's Secret, before the manager creates a sandbox it attaches
    to (D98). The Secret's two keys are this container's environment alone
    (``access_provider --from-environment``); the manager never sees them. With
    ``[connectors]`` it creates a provider the gateway lacks, and updates an existing one
    only on the manager's ``request refresh-provider``, a marker in a directory of the
    manager's PVC that is all of the PVC it mounts (``--refresh-marker``): an update
    disconnects every sandbox the provider is attached to (docs/specs/connector-sandboxes.md,
    CS-31). Without them it creates or updates the provider at each start of the Pod."""
    direct = config.mcp_direct
    assert direct is not None  # noqa: S101 - rendered only with [mcp_direct]
    environment = {"HOME": "/tmp", "XDG_CONFIG_HOME": XDG, **LOG_FORMAT}  # noqa: S108
    marker = config.connectors is not None
    return {
        "name": REGISTER_PROVIDER,
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["python3", "-I", "-m", "sandbox_science.launcher.access_provider"],
        "args": [
            "--from-environment",
            "--openshell",
            OPENSHELL_CLI,
            "--provider",
            direct.provider,
            *(("--refresh-marker", PROVIDER_REFRESH) if marker else ()),
        ],
        # Only the provider's two keys, never whatever else the Secret holds.
        "env": [
            *(
                {
                    "name": key,
                    "valueFrom": {"secretKeyRef": {"name": direct.provider_secret, "key": key}},
                }
                for key in PROVIDER_KEYS
            ),
            *({"name": key, "value": environment[key]} for key in sorted(environment)),
        ],
        "securityContext": _security(),
        "resources": _resources(_INIT),
        "volumeMounts": [
            {"name": f"{MANAGER}-credentials", "mountPath": PRIVATE, "readOnly": True},
            {"name": f"{MANAGER}-scratch", "mountPath": "/tmp"},  # noqa: S108
            # The directory of the refresh the manager asked for, and nothing else of its.
            *(
                ({"name": "data", "mountPath": PROVIDER_DIRECTORY, "subPath": PROVIDER_SUBPATH},)
                if marker
                else ()
            ),
        ],
    }


def _anchor_suffixes(config: BundleConfig, slot: int) -> tuple[str, str]:
    connectors = config.connectors
    anchor = connectors.anchor if connectors is not None else None
    workspace = anchor.openshell_workspace if anchor is not None else ""
    digest = anchor_digest(config.namespace, workspace, slot)
    return (f"{ANCHOR}-{digest}-{slot}-a", f"{ANCHOR}-{digest}-{slot}-b")


def fetch_claim(config: BundleConfig) -> str:
    """The fetch sandboxes' claim's name in the sandbox namespace, named as anchor claims are,
    by the bundle's namespace and OpenShell workspace (MC-36)."""
    connectors = config.connectors
    anchor = connectors.anchor if connectors is not None else None
    workspace = anchor.openshell_workspace if anchor is not None else ""
    # ".fetches" is no project's name: a project's starts with a letter or a digit.
    return f"{config.name}-{FETCH}-{anchor_digest(config.namespace, workspace, '.fetches')}"


def _fetch_claim(config: BundleConfig) -> list[dict[str, object]]:
    """With ``[fetches]``, the claim every fetch sandbox mounts read-only under ``/sandbox``,
    so that OpenShell gives none a workspace claim of its own: one, since fetches are made one
    at a time and a sandbox's deletion is confirmed before the next is made; in the sandbox
    namespace, the anchors' size and class, labelled attachable for the instance's OpenShell
    workspace. The runtime manager never creates or deletes it."""
    connectors, sandboxes = config.connectors, config.sandboxes
    anchor = connectors.anchor if connectors is not None else None
    if config.fetches is None or anchor is None or sandboxes is None:
        return []
    spec: dict[str, object] = {
        "accessModes": ["ReadWriteOnce"],
        "volumeMode": "Filesystem",
        "resources": {"requests": {"storage": anchor.size}},
    }
    if anchor.storage_class is not None:
        spec["storageClassName"] = anchor.storage_class
    suffix = fetch_claim(config).removeprefix(f"{config.name}-")
    claim = _object(
        config, "PersistentVolumeClaim", suffix, namespace=sandboxes.namespace, spec=spec
    )
    metadata = cast(dict[str, object], claim["metadata"])
    metadata["labels"] = {
        **cast(dict[str, str], metadata["labels"]),
        ANCHOR_NAMESPACE: config.namespace,
        ATTACHABLE: "true",
        ATTACHABLE_WORKSPACE: anchor.openshell_workspace,
    }
    return [claim]


def anchor_claims(config: BundleConfig) -> tuple[tuple[str, str], ...]:
    """Each anchor slot's two claims' names, in the sandbox namespace: ``[connectors] max``
    slots (MC-28)."""
    connectors = config.connectors
    return tuple(
        cast(
            tuple[str, str],
            tuple(f"{config.name}-{suffix}" for suffix in _anchor_suffixes(config, slot)),
        )
        for slot in range(connectors.max if connectors is not None else 0)
    )


def _anchor_claims(config: BundleConfig) -> list[dict[str, object]]:
    """With ``[connectors]``, the ready-made claims connector sandboxes mount read-only
    under ``/sandbox``, so that OpenShell gives none a workspace claim of its own: two for
    each of ``[connectors] max`` slots, which the runtime manager gives connector projects
    and a project's connectors mount in turn, in the sandbox namespace, small,
    read-write-once, in the configured class (by default the cluster's), and labelled with
    their slot and attachable for the instance's OpenShell workspace, as OpenShell's
    resource admission requires of a claim a sandbox names
    (docs/specs/connector-sandboxes.md, CS-39, as MC-28 amends it). The runtime manager
    never creates or deletes them."""
    connectors, sandboxes = config.connectors, config.sandboxes
    if connectors is None or connectors.anchor is None or sandboxes is None:
        return []
    anchor = connectors.anchor
    spec: dict[str, object] = {
        "accessModes": ["ReadWriteOnce"],
        "volumeMode": "Filesystem",
        "resources": {"requests": {"storage": anchor.size}},
    }
    if anchor.storage_class is not None:
        spec["storageClassName"] = anchor.storage_class
    claims: list[dict[str, object]] = []
    for slot in range(connectors.max):
        for suffix in _anchor_suffixes(config, slot):
            claim = _object(
                config,
                "PersistentVolumeClaim",
                suffix,
                namespace=sandboxes.namespace,
                spec=dict(spec),
            )
            metadata = cast(dict[str, object], claim["metadata"])
            metadata["labels"] = {
                **cast(dict[str, str], metadata["labels"]),
                ANCHOR_SLOT: str(slot),
                ANCHOR_NAMESPACE: config.namespace,
                ATTACHABLE: "true",
                ATTACHABLE_WORKSPACE: anchor.openshell_workspace,
            }
            claims.append(claim)
    return claims


def _command(config: BundleConfig, name: str) -> list[str]:
    if name == MANAGER:
        return ["sandbox-science-runtime-manager", "serve"]
    if name == "control":
        return ["sandbox-science-control", "--settings", f"{PRIVATE}/control.json"]
    if name == "workspace":
        worker = f"https://{config.name}-worker.{config.namespace}.svc:8100"
        ingress = config.ingress
        # Loopback unless the ingress is on (config requires allow_remote then): the
        # workspace speaks plain HTTP, so nothing but the authenticated, TLS-terminating
        # route and its NetworkPolicy may reach the Pod-network listener. It is told the
        # two https:// origins the browser sees, so it answers only to those host names,
        # takes changes only from the workspace's, sets a Secure cookie and announces the
        # preview by its public origin. Traefik passes Host through, so no forwarded
        # header needs trusting (no --trust-proxy-from).
        bind = POD_NETWORK if ingress is not None else LOOPBACK
        remote = (
            [
                "--allow-remote",
                "--public-origin",
                f"https://{ingress.workspace_host}",
                "--preview-public-origin",
                f"https://{ingress.preview_host}",
            ]
            if ingress is not None
            else []
        )
        forward = _forward_auth(ingress) if ingress is not None else None
        login = (
            [
                "--forward-auth-algorithm",
                forward.algorithm,
                *(
                    ["--forward-auth-secret-file", f"{PRIVATE}/{FORWARD_AUTH_SECRET}"]
                    if forward.algorithm == "HS256"
                    else ["--forward-auth-jwks-url", str(forward.jwks_url)]
                ),
                "--forward-auth-issuer",
                forward.issuer,
                "--forward-auth-audience",
                forward.audience,
                "--forward-auth-user-group",
                forward.user_group,
                "--forward-auth-header",
                forward.header,
                *(
                    ["--forward-auth-admin-group", forward.admin_group]
                    if forward.admin_group is not None
                    else []
                ),
                "--login-url-file",
                LOGIN_URL_FILE,
            ]
            if forward is not None
            else []
        )
        return [
            "sandbox-science-workspace",
            "serve",
            "--state-dir",
            f"{DATA}/control",
            "--static",
            "/usr/share/sandbox-science/workspace",
            "--listen",
            f"{bind}:{WORKSPACE_PORT}",
            "--preview-listen",
            f"{bind}:{PREVIEW_PORT}",
            *remote,
            *login,
            "--worker",
            worker,
            "--worker-token-file",
            f"{PRIVATE}/worker-token",
            "--worker-ca-file",
            f"{PRIVATE}/worker-ca.crt",
            *_source_schemes(config),
            *config.models.workspace_arguments(),
            *_mcp_services(config),
        ]
    # The pool's services run the unit's entry point on the unit's config, one container
    # each so that each keeps its own credentials, limits and probes; ``--only`` picks the
    # container's service from the file all three share (docs/UNIT.md).
    return [UNIT, "serve", "--config", f"{UNIT_DIR}/unit.toml", "--only", name]


def _source_schemes(config: BundleConfig) -> list[str]:
    """With ``[connectors]``, beside which ``[fetches]`` may run the managed skill sources'
    fetch sandboxes, the origins they reach: https alone (MC-35), which the workspace's
    Connectors & skills page names a source's host by. Without them the render stays as it
    was before connector sandboxes."""
    return ["--source-schemes", "https"] if config.connectors is not None else []


def _mcp_services(config: BundleConfig) -> list[str]:
    """With ``[mcp_direct]``, the workspace's MCP services view (D98): the servers with
    their purposes, and control's routes, the user's "Check availability" (``POST
    /mcp-check``) and with ``[connectors]`` control's status (``GET /mcp-status``), which
    names each project's services (CS-20), asked with the workspace's own token, as
    ``sandbox-science up`` wires them. Control is in the same Pod but reached by its Service
    name, which its certificate names, signed by the site's private CA (the workspace's
    ``worker-ca.crt``). The direct path's one project is named (``--mcp-project``)."""
    direct, shown = config.mcp_direct, config.mcp_project()
    if direct is None or shown is None:
        return []
    arguments = ["--mcp-project", shown] if config.connectors is None else []
    for server in direct.servers:
        arguments += ["--mcp-service", f"{server}={direct.about.get(server, '')}"]
    return [
        *arguments,
        "--mcp-check", f"https://{config.name}-control.{config.namespace}.svc:{CONTROL_PORT}",
        "--mcp-check-token-file", f"{PRIVATE}/{CHECK_TOKEN}",
        "--mcp-check-ca-file", f"{PRIVATE}/worker-ca.crt",
    ]  # fmt: skip


DIRECTORIES: dict[str, tuple[str, ...]] = {
    "control": ("control",),
    # The workspace reads the harness's records in control's state directory (D80).
    "workspace": ("control",),
    # Its state, its OpenShell CLI tree (``openshell.env``, with the gateway client's key)
    # and the policy and event stores it writes for the middleware.
    "worker": ("worker", "worker-config", "middleware"),
    "middleware": ("middleware",),
    "cache": ("package-cache",),
}
"""The data PVC's directories each service mounts read-write, besides the managed
home/config directories its environment selects."""
READ_ONLY_DIRECTORIES: dict[str, tuple[str, ...]] = {"cache": ("worker",)}
"""Directories a service only reads: the cache, which sandboxes reach, reads the worker's
lockfile records (opened ``mode=ro``) to pin what environments use."""


def _data_mounts(name: str, capacity: Capacity) -> list[dict[str, object]]:
    """The PVC as a container sees it: each service's own directories of it, never the
    whole volume, which holds the other services' state and the worker's gateway
    credential. The runtime manager has a PVC of its own."""
    if name not in DIRECTORIES:
        return [{"name": "data", "mountPath": DATA}]
    environment = capacity.environment if isinstance(capacity, Service) else {}
    directories = list(DIRECTORIES[name])
    directories += sorted(
        {
            environment[key].removeprefix(f"{DATA}/")
            for key in ("HOME", "XDG_CONFIG_HOME")
            if key in environment
        }
        - set(directories)
    )
    access = [(directory, False) for directory in directories]
    access += [(directory, True) for directory in READ_ONLY_DIRECTORIES.get(name, ())]
    return [
        {
            "name": "data",
            "mountPath": f"{DATA}/{directory}",
            "subPath": directory,
            **({"readOnly": True} if read_only else {}),
        }
        for directory, read_only in access
    ]


def _environment(capacity: Capacity) -> dict[str, str]:
    return {
        "HOME": "/tmp",  # noqa: S108 - existing bounded per-container Pod volume
        "PYTHONDONTWRITEBYTECODE": "1",
        "AWS_EC2_METADATA_DISABLED": "true",
        **(capacity.environment if isinstance(capacity, Service) else {}),
    }


def _unit_config(config: BundleConfig) -> str:
    """The unit config of the pool Pod, in the shape ``sandbox-science up`` and the personal
    instance use: one section per service, each naming the settings file the bundle already
    projects from that service's Secret. The unit passes each service the container
    variables it is given (the unit starts its services with a short environment)."""
    services = {
        name: capacity for name, capacity, _ in _roles(config, "pool") if name in POOL_SERVICES
    }
    document: dict[str, object] = {}
    passed = {name: sorted(_environment(capacity)) for name, capacity in services.items()}
    document["unit"] = {"pass_env": passed}
    for name in services:
        document[name] = {"settings_file": f"{PRIVATE}/{name}.toml"}
    return toml.dumps(document)


def _container(
    config: BundleConfig, name: str, image: str, capacity: Capacity
) -> dict[str, object]:
    environment = {**_environment(capacity), **LOG_FORMAT}
    if name == MANAGER:
        # `kubectl exec … sandbox-science-runtime-manager request …` inherits this.
        environment[SETTINGS_ENV] = f"{PRIVATE}/runtime-manager.json"
    mounts = [
        *_data_mounts(name, capacity),
        {"name": f"{name}-scratch", "mountPath": "/tmp"},  # noqa: S108 - bounded Pod volume
        {"name": f"{name}-credentials", "mountPath": PRIVATE, "readOnly": True},
    ]
    if name == "control":
        mounts.append({"name": "runtime-credentials", "mountPath": RUNTIME_CREDENTIALS})
    if name == MANAGER:
        mounts.append({"name": HOST_KEYS_VOLUME, "mountPath": HOST_KEYS})
    if name == MANAGER and config.runtime_manager.volumes is not None:
        mounts.append({"name": API_VOLUME, "mountPath": SERVICE_ACCOUNT, "readOnly": True})
    if name == "workspace" and _login_volume(config):
        mounts.append({"name": "workspace-login", "mountPath": WORKSPACE_LOGIN})
    if name in POOL_SERVICES:
        mounts.append({"name": UNIT_VOLUME, "mountPath": UNIT_DIR, "readOnly": True})
    result: dict[str, object] = {
        "name": name,
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": _command(config, name),
        "securityContext": _security(),
        "resources": _resources(capacity),
        "env": [{"name": key, "value": environment[key]} for key in sorted(environment)],
        "volumeMounts": mounts,
    }
    probe: dict[str, object] | None = None
    if name == "control":
        result["ports"] = [
            {"name": "control", "containerPort": CONTROL_PORT, "protocol": "TCP"},
            {"name": "manager", "containerPort": MANAGER_PORT, "protocol": "TCP"},
        ]
        if config.connectors is not None:
            result["ports"].append(
                {"name": "connector", "containerPort": CONNECTOR_PORT, "protocol": "TCP"}
            )
        probe = {"httpGet": {"path": "/ready", "port": CONTROL_PORT, "scheme": "HTTPS"}}
        live = {"httpGet": {"path": "/live", "port": CONTROL_PORT, "scheme": "HTTPS"}}
        # Control listens once its store is at this version's schema. A migration at an
        # upgrade can take minutes, which the liveness probe would cut short and start
        # again, without end: the start has CONTROL_START_SECONDS before liveness and
        # readiness are checked.
        result["startupProbe"] = {
            **live,
            "periodSeconds": 10,
            "failureThreshold": CONTROL_START_SECONDS // 10,
        }
        result["livenessProbe"] = {**live, "initialDelaySeconds": 10, "periodSeconds": 10}
    elif name == "workspace" and config.ingress is not None:
        # Declared for the Services and for people; the listeners are set by the command.
        result["ports"] = [
            {"name": "workspace", "containerPort": WORKSPACE_PORT, "protocol": "TCP"},
            {"name": "preview", "containerPort": PREVIEW_PORT, "protocol": "TCP"},
        ]
    elif name in ("worker", "middleware", "cache"):
        probe = {"tcpSocket": {"port": {"worker": 8100, "middleware": 50051, "cache": 8090}[name]}}
    if probe is not None:
        result["readinessProbe"] = {**probe, "periodSeconds": 5}
    return result


def _roles(config: BundleConfig, component: str) -> list[tuple[str, Capacity, Secret]]:
    if component == "app":
        return [
            ("control", config.control, config.secrets.control),
            ("workspace", config.workspace, config.secrets.workspace),
        ]
    if component == MANAGER:
        return [(MANAGER, config.runtime_manager, config.secrets.runtime_manager)]
    roles: list[tuple[str, Capacity, Secret]] = [
        ("worker", config.worker, config.secrets.worker),
        ("middleware", config.middleware, config.secrets.middleware),
    ]
    if config.secrets.cache is not None:
        roles.append(("cache", config.cache, config.secrets.cache))
    return roles


def _deployment(config: BundleConfig, component: str) -> dict[str, object]:
    placement: Placement = {
        "app": config.app,
        "pool": config.pool,
        MANAGER: config.runtime_manager,
    }[component]
    # The manager runs from trusted-app, which carries the launcher and the OpenShell CLI.
    image = config.images.worker if component == "pool" else config.images.app
    initialize: dict[str, object] = {
        "name": "initialize-state",
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["python3", "-I", STATE_HELPER],
        "args": [
            "--root",
            DATA,
            "--component",
            component,
            *(
                ["--package-cache"]
                if component == "pool" and config.secrets.cache is not None
                else []
            ),
        ],
        "securityContext": _security(),
        "resources": _resources(_INIT),
        "volumeMounts": [{"name": "data", "mountPath": DATA}],
    }
    inits: list[dict[str, object]] = [initialize]
    volumes: list[dict[str, object]] = [
        {"name": "data", "persistentVolumeClaim": {"claimName": data_claim(config, component)}}
    ]
    containers: list[dict[str, object]] = []
    for name, capacity, secret in _roles(config, component):
        init, private = _credentials(config, name, secret, image)
        inits.append(init)
        volumes.extend(private)
        scratch: dict[str, object] = {"sizeLimit": f"{capacity.scratch_mib}Mi"}
        if name == MANAGER:
            # The runtime token passes through a private file in /tmp before upload.
            scratch = {"medium": "Memory", **scratch}
            volumes.append(
                {"name": HOST_KEYS_VOLUME, "emptyDir": {"medium": "Memory", "sizeLimit": "4Mi"}}
            )
        volumes.append({"name": f"{name}-scratch", "emptyDir": scratch})
        containers.append(_container(config, name, image, capacity))
        if name == MANAGER and config.mcp_direct is not None:
            inits.append(_register_provider(config, image))
    if component == "app":
        volumes.append(
            {"name": "runtime-credentials", "emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"}}
        )
        if _login_volume(config):
            volumes.append(
                {"name": "workspace-login", "emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"}}
            )
    if component == "pool":
        volumes.append(
            {
                "name": UNIT_VOLUME,
                "configMap": {
                    "name": f"{config.name}-pool-unit",
                    "defaultMode": 292,
                    "items": [{"key": "unit.toml", "path": "unit.toml"}],
                },
            }
        )
    account: dict[str, object] = {}
    if component == MANAGER and config.runtime_manager.volumes is not None:
        # No token is mounted by default; the manager's container alone gets this one.
        account = {"serviceAccountName": f"{config.name}-{MANAGER}"}
        volumes.append(_api_volume())
    return _object(
        config,
        "Deployment",
        component,
        spec={
            "replicas": 1,
            "strategy": {"type": "Recreate"},
            # A rollout of the application waits as long as control's start may take, a
            # store migration included, and the Pod's scheduling and pulls besides.
            **(
                {"progressDeadlineSeconds": CONTROL_START_SECONDS + ROLLOUT_MARGIN_SECONDS}
                if component == "app"
                else {}
            ),
            "selector": {"matchLabels": _labels(config, component)},
            "template": {
                "metadata": {"labels": {**_identity(config), **_labels(config, component)}},
                "spec": {
                    **account,
                    "automountServiceAccountToken": False,
                    "enableServiceLinks": False,
                    "imagePullSecrets": _pull(config),
                    "terminationGracePeriodSeconds": 120,
                    "nodeSelector": {"kubernetes.io/arch": placement.architecture},
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 1000,
                        "runAsGroup": 1000,
                        "fsGroup": 1000,
                        "fsGroupChangePolicy": "OnRootMismatch",
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "initContainers": inits,
                    "containers": containers,
                    "volumes": volumes,
                },
            },
        },
    )


# The runtime's workspace volumes: an opt-in ``[runtime_manager.volumes]``, the manager's one
# Kubernetes authority (docs/KUBERNETES-BUNDLE.md, "The runtime's workspace volumes").


def _api_volume() -> dict[str, object]:
    """The manager's service account token and the cluster's CA, projected: the token is
    renewed by the kubelet, so it is mounted, never copied."""
    return {
        "name": API_VOLUME,
        "projected": {
            "defaultMode": 288,  # 0440: read by the Pod's fsGroup, the manager's
            "sources": [
                {"serviceAccountToken": {"path": "token", "expirationSeconds": TOKEN_SECONDS}},
                {
                    "configMap": {
                        "name": "kube-root-ca.crt",
                        "items": [{"key": "ca.crt", "path": "ca.crt"}],
                    }
                },
            ],
        },
    }


def volume_objects(config: BundleConfig) -> str:
    """The name of each of the runtime volumes' shared objects, the admission policy and its
    binding among them (``_shared_object``)."""
    return f"{config.namespace}.{config.name}.{VOLUMES}"


def _shared_object(
    config: BundleConfig, kind: str, namespace: str | None = None, **fields: object
) -> dict[str, object]:
    """An object of this instance in a namespace other instances may share, or cluster-wide
    (no ``namespace``): named by the instance's namespace and name joined by dots, which no
    namespace or name holds, so that no two instances share one."""
    return {
        "apiVersion": f"{ADMISSION if kind.startswith('ValidatingAdmission') else RBAC}/v1",
        "kind": kind,
        "metadata": {
            "name": volume_objects(config),
            **({"namespace": namespace} if namespace is not None else {}),
            "labels": {**_identity(config), **_labels(config)},
        },
        **fields,
    }


def _volume_access(
    config: BundleConfig, volumes: RuntimeVolumes, sandboxes: str
) -> list[dict[str, object]]:
    """The runtime manager's service account and what it may do: read the sandbox
    namespace's claims and Sandboxes, the cluster's PVs, nodes and RuntimeClasses, and
    Longhorn's nodes and the two settings room is counted with, and patch PVs, which the
    admission policy narrows to setting a Released runtime workspace volume's reclaim policy
    to Delete (``runtime_manager.volumes``). It reads no Pod or Job: neither decides a
    volume, which one names only through its claim, and their specs carry literal values."""
    account = f"{config.name}-{MANAGER}"
    subjects = [{"kind": "ServiceAccount", "name": account, "namespace": config.namespace}]
    read = ["get", "list"]
    namespaced: list[tuple[str, list[dict[str, object]]]] = [
        (
            sandboxes,
            [
                {"apiGroups": [""], "resources": ["persistentvolumeclaims"], "verbs": read},
                {"apiGroups": ["agents.x-k8s.io"], "resources": ["sandboxes"], "verbs": read},
            ],
        )
    ]
    if volumes.longhorn_namespace is not None:
        nodes: dict[str, object] = {
            "apiGroups": ["longhorn.io"],
            "resources": ["nodes"],
            "verbs": read,
        }
        settings: dict[str, object] = {
            "apiGroups": ["longhorn.io"],
            "resources": ["settings"],
            "resourceNames": list(LONGHORN_SETTINGS),
            "verbs": ["get"],
        }
        namespaced.append((volumes.longhorn_namespace, [nodes, settings]))
    # The policy first: kubectl goes on past an object it cannot apply, so this order only
    # helps; the manager's dry run is what makes sure the policy is in force.
    items = [
        *_volume_admission(config, volumes, sandboxes),
        _object(config, "ServiceAccount", MANAGER, automountServiceAccountToken=False),
    ]
    for namespace, rules in namespaced:
        role = _shared_object(config, "Role", namespace, rules=rules)
        name = cast("dict[str, object]", role["metadata"])["name"]
        granted = {"apiGroup": RBAC, "kind": "Role", "name": name}
        bound = _shared_object(config, "RoleBinding", namespace, subjects=subjects, roleRef=granted)
        items += [role, bound]
    cluster_role = _shared_object(
        config,
        "ClusterRole",
        rules=[
            {"apiGroups": [""], "resources": ["persistentvolumes"], "verbs": [*read, "patch"]},
            {"apiGroups": [""], "resources": ["nodes"], "verbs": read},
            {"apiGroups": ["node.k8s.io"], "resources": ["runtimeclasses"], "verbs": ["get"]},
        ],
    )
    name = cast("dict[str, object]", cluster_role["metadata"])["name"]
    granted = {"apiGroup": RBAC, "kind": "ClusterRole", "name": name}
    items += [
        cluster_role,
        _shared_object(config, "ClusterRoleBinding", subjects=subjects, roleRef=granted),
    ]
    return items


def runtime_claim(workspace: str | None) -> str:
    """The pattern of a runtime sandbox's workspace claim: in ``workspace`` alone, when the
    instance names its own (``openshell_workspace``)."""
    if workspace is None:
        return RUNTIME_CLAIM
    return rf"^workspace-{workspace}--ss-orch-[0-9a-f]{{10}}$"


def _unchanged(field: str) -> str:
    """The clause that ``field`` is as it was, absent included (``DYNAMIC_FIELD`` via ``dyn``)."""
    if field == DYNAMIC_FIELD:
        parent, _, name = field.rpartition(".")
        new, old = f"dyn(object.{parent}).{name}", f"dyn(oldObject.{parent}).{name}"
    else:
        new, old = f"object.{field}", f"oldObject.{field}"
    return f"has({new}) == has({old}) && (!has({new}) || {new} == {old})"


def volume_policy_rule(sandboxes: str, claim: str) -> tuple[str, ...]:
    """The admission policy's rule on the runtime manager's writes to PVs, one clause each: an
    update of a PV itself (never its status, never a deletion) that was Released with a
    runtime workspace claim of the sandbox namespace (``claim``, a pattern), whose reclaim
    policy was Retain and becomes Delete, that is not marked to keep, and of which every
    other field it could change stays as it was (``UNCHANGED_FIELDS``, each read typed but
    ``DYNAMIC_FIELD``)."""
    return (
        'request.operation == "UPDATE"',
        '!has(request.subResource) || request.subResource == ""',
        'oldObject.status.phase == "Released"',
        "has(oldObject.spec.claimRef) && has(object.spec.claimRef)",
        f'oldObject.spec.claimRef.namespace == "{sandboxes}"',
        f'oldObject.spec.claimRef.name.matches("{claim}")',
        'oldObject.spec.persistentVolumeReclaimPolicy == "Retain"',
        'object.spec.persistentVolumeReclaimPolicy == "Delete"',
        "!has(oldObject.metadata.annotations)"
        f' || !("{KEEP_ANNOTATION}" in oldObject.metadata.annotations)',
        *(_unchanged(field) for field in UNCHANGED_FIELDS),
    )


def _volume_admission(
    config: BundleConfig, volumes: RuntimeVolumes, sandboxes: str
) -> list[dict[str, object]]:
    """The admission policy on the manager's one write, which RBAC cannot narrow: of its
    writes to PVs, it admits only the release of a Released runtime workspace volume
    (``volume_policy_rule``). Without it a mistaken or compromised manager could set any
    volume's reclaim policy to Delete, research volumes included, or change what else a PV
    holds. It also matches status updates and deletions, so it holds if the rights grow; a
    field the rule reads that is missing is an error, which ``Fail`` makes a refusal."""
    account = f"system:serviceaccount:{config.namespace}:{config.name}-{MANAGER}"
    rule = volume_policy_rule(sandboxes, runtime_claim(volumes.openshell_workspace))
    released = " && ".join(f"({clause})" for clause in rule)
    policy = _shared_object(
        config,
        "ValidatingAdmissionPolicy",
        spec={
            "failurePolicy": "Fail",
            "matchConstraints": {
                "resourceRules": [
                    {
                        "apiGroups": [""],
                        "apiVersions": ["v1"],
                        "operations": ["UPDATE", "DELETE"],
                        "resources": ["persistentvolumes", "persistentvolumes/status"],
                    }
                ]
            },
            "matchConditions": [
                {
                    "name": "runtime-manager",
                    "expression": f'request.userInfo.username == "{account}"',
                }
            ],
            "validations": [
                {
                    "expression": released,
                    "message": RUNTIME_VOLUME_POLICY_MESSAGE,
                }
            ],
        },
    )
    name = cast("dict[str, object]", policy["metadata"])["name"]
    binding = _shared_object(
        config,
        "ValidatingAdmissionPolicyBinding",
        spec={"policyName": name, "validationActions": ["Deny"]},
    )
    return [policy, binding]


# Alert rules (D103): an opt-in ``[alerts]`` section, one ConfigMap for Loki's ruler.

ALERT_RULES_FILE = "sandbox-science-alerts.yaml"
"""The rule file's key in the ConfigMap, which Loki's rules sidecar writes as a file."""
ALERTS: tuple[str, ...] = (
    "SandboxScienceServiceErrors",
    "SandboxScienceManagerUnreachable",
    "SandboxScienceCreationUnknown",
    "SandboxScienceMcpCanaryChanged",
    "SandboxScienceMcpCanaryFailing",
    "SandboxSciencePolicyHold",
    "SandboxScienceRuntimeBlocked",
    "SandboxScienceSlotHeld",
    "SandboxScienceSlotHung",
)
"""The rendered rules' names, in order (docs/KUBERNETES-BUNDLE.md, "Alert rules")."""
RUNTIME_BLOCKED_HOLD = "10m"
"""How long the runtime manager must have noted ``blocked`` (no agent runtime, and no
automatic action to bring one up) before ``SandboxScienceRuntimeBlocked`` fires."""
SLOT_WINDOW = "3m"
"""The window of ``SandboxScienceSlotHeld``: longer than the services' minute between
records of the reservations they hold (``contracts.slots.REPORT_SECONDS``)."""
NETWORK_DROPS_NOTE = """
# Network-policy drops: not rendered. The services' logs do not carry them: Kubernetes
# NetworkPolicy drops are the CNI's to report, and OpenShell's sandbox network denials
# arrive only as OCSF events, through the sample Alloy configuration's optional OCSF
# pipeline (service "openshell-supervisor", labels class_uid and action), whose values have
# not been seen on a cluster. Once they have, a rule of this shape could be added:
#
#   - alert: SandboxScienceNetworkDenials
#     expr: sum by (namespace) (count_over_time({service="openshell-supervisor",
#       class_uid="4001", action="Denied"}[5m])) > 0
#     labels:
#       severity: warning
#     annotations:
#       summary: OpenShell denied sandbox network connections
"""


def _streams(config: BundleConfig, **matchers: str) -> str:
    """A LogQL stream selector for this instance's lines: the labels the sample Alloy
    configuration sets (``namespace``, ``instance``), with ``matchers`` written as given
    (``'="worker"'``, ``'=~"error|critical"'``)."""
    fields = [f'namespace="{config.namespace}"', f'instance="{config.name}"']
    fields.extend(f"{name}{matcher}" for name, matcher in matchers.items())
    return "{" + ", ".join(fields) + "}"


def _service_streams(config: BundleConfig, service: str, container: str) -> str:
    """The selector of ``service``'s own records: its ``container`` too, a label Alloy takes
    from the Pod, not from the line, so that a record another container's process wrote in
    the service's name (``service`` is a field of the line) cannot satisfy a rule."""
    return _streams(config, container=f'="{container}"', service=f'="{service}"')


def _event(name: str) -> str:
    """A line filter for one structured log event, as the services' JSON lines write it
    (``"event":"<name>"``, compact): it finds the event however a pipeline labels it."""
    return f'|= `"event":"{name}"`'


def alert_rules(config: BundleConfig, alerts: Alerts) -> dict[str, object]:
    """The Loki ruler's rule groups (Prometheus rule format) for this instance: LogQL
    over the structured JSON logs. ``project`` comes from the lines' structured metadata,
    as the sample Alloy configuration keeps it; the other fields are parsed from the line."""
    static = {"namespace": config.namespace, "instance": config.name}
    canary = alerts.canary_window_minutes

    def rule(
        name: str,
        expr: str,
        summary: str,
        description: str,
        *,
        severity: str = "warning",
        hold: str | None = None,
    ) -> dict[str, object]:
        found: dict[str, object] = {"alert": name, "expr": expr}
        if hold is not None:
            found["for"] = hold
        found["labels"] = {"severity": severity, **static}
        found["annotations"] = {"summary": summary, "description": description}
        return found

    errors = _streams(config, level='=~"error|critical"')
    manager = _service_streams(config, "runtime-manager", MANAGER)
    worker = _service_streams(config, "worker", "worker")
    middleware = _service_streams(config, "middleware", "middleware")
    # Control runs the canaries; the runtime, which lists for them, is not trusted to say
    # how they went (its output reaches Loki only as records of the service "runtime").
    control = _service_streams(config, "control", "control")
    rules = [
        rule(
            ALERTS[0],
            f"sum by (service) (count_over_time({errors}[5m])) > {alerts.error_threshold}",
            f"{{{{ $labels.service }}}} logged over {alerts.error_threshold} errors in 5 minutes",
            "More error (or critical) records than the threshold from one service within "
            "5 minutes.",
        ),
        rule(
            ALERTS[1],
            f"sum by (service, kind) (count_over_time({manager} {_event('runtime_manager_note')}"
            ' | json kind="kind" | kind=~"gateway_unreachable|control_unreachable|'
            'connector_waiting" [8m])) > 0',
            "the runtime manager has noted {{ $labels.kind }} for over 10 minutes",
            "The runtime manager has noted gateway_unreachable, control_unreachable or "
            "connector_waiting continuously for 10 minutes: it logs the note when it starts "
            "and every 5 minutes while it holds. It takes no automatic action meanwhile: "
            "connector_waiting is a project's connector waiting for the worker, which does "
            "not answer the manager's calls for the project, refuses them or answers what "
            "the manager cannot use.",
            severity="critical",
            hold="10m",
        ),
        rule(
            ALERTS[2],
            # 15 minutes: longer than the worker's creation_recheck (30 s by default), the
            # time between the reconciliation passes that log the event, so a creation
            # still unknown at every pass stays in the window from one pass to the next.
            f"sum by (service, project, environment) (count_over_time({worker} "
            f"{_event('environment_creation_unknown')} [15m])) > 0",
            "environment {{ $labels.environment }} is still creating past the creation grace",
            "The worker's reconciliation found a creation with an unknown outcome past "
            "creation_grace and could not yet confirm the sandbox present or absent. The "
            "15-minute window must exceed the worker's creation_recheck.",
        ),
        rule(
            ALERTS[3],
            f"sum by (service, server, status) (count_over_time({control} "
            f"{_event('mcp_canary_changed')}"
            ' | json server="server", status="status" | status!="listed" [20m])) > 0',
            "MCP canary of {{ $labels.server }} changed to {{ $labels.status }}",
            "A scheduled MCP canary's listing moved from listed (or no earlier result) to "
            "unavailable, denied or timeout. It resolves 20 minutes after the change; the "
            "workspace's MCP services view shows the latest canary.",
        ),
        rule(
            ALERTS[4],
            # Every canary result in the window failed: no listed one among them.
            f"(sum by (service, server) (count_over_time({control} "
            f'{_event("mcp_canary")} | json server="server", status="status" '
            f'| status!="listed" [{canary}m])) > 0) unless (sum by (service, server) '
            f"(count_over_time({control} {_event('mcp_canary')} "
            f'| json server="server", status="status" | status="listed" [{canary}m])) > 0)',
            "MCP canary of {{ $labels.server }} keeps failing",
            f"Every scheduled MCP canary of the server within {canary} minutes failed "
            "(unavailable, denied or timeout). It holds while the server keeps failing and "
            "resolves at its first listed result; the window must exceed the canaries' "
            "interval (alerts.canary_window_minutes).",
        ),
        rule(
            ALERTS[5],
            f"sum by (service, rule, outcome) (count_over_time({middleware} "
            f"{_event('detect_finding')}"
            ' | json outcome="outcome", rule="rule" | outcome=~"hold|hold_call" [5m])) > 0',
            "a detect-and-hold rule ({{ $labels.rule }}) held calls",
            "The policy middleware's detection rule {{ $labels.rule }} opened a hold: a "
            "session's outward calls wait for the workspace's hold card, or one call waits "
            "for its approval.",
        ),
        rule(
            ALERTS[6],
            # 8 minutes: longer than the manager's NOTE_REPEAT (5 minutes) between the
            # records of a held note, so a block that holds stays in the window.
            f"sum by (service, kind) (count_over_time({manager} {_event('runtime_manager_note')}"
            ' | json kind="kind" | kind="blocked" [8m])) > 0',
            f"no agent runtime: the runtime manager has been blocked for over "
            f"{RUNTIME_BLOCKED_HOLD}",
            "The runtime manager has noted blocked continuously: its automatic actions are "
            "exhausted or refused, or the runtime exited with recover_infrastructure off, so "
            "no agent runtime is connected and none will be until an operator acts "
            "(request replace or bootstrap). Its status.json note says why.",
            severity="critical",
            hold=RUNTIME_BLOCKED_HOLD,
        ),
        rule(
            ALERTS[7],
            " or ".join(
                f"(max by (service, kind) (max_over_time({streams} {_event(SLOT_EVENT)}"
                ' | json kind="kind", oldest_seconds="oldest_seconds"'
                f' | unwrap oldest_seconds | __error__="" [{SLOT_WINDOW}])) > {HELD_SECONDS})'
                for streams in (control, worker)
            ),
            f"a stale {{{{ $labels.kind }}}} reservation has been held for over "
            f"{HELD_SECONDS // 60} minutes",
            "A service has held a scarce slot for over the bound for a reservation that will "
            "not free by itself: an artifact transfer whose run no longer holds its "
            "session's lease, an upload transfer, or a capture lease whose guest cleanup is "
            "unknown. While a project's slots are full its transfers or captures are "
            "refused. Each service logs event: scarce_slot_held every minute while it holds "
            "any, with the oldest stale one's age; orphaned reservations, which hold bytes "
            "but no slot, are counted there but not alerted on. List and release them with "
            "sandbox-science-artifacts transfers in the control container, or "
            "sandbox-science-worker captures with the pool stopped.",
        ),
        rule(
            ALERTS[8],
            f"(max by (service, kind) (max_over_time({control} {_event(SLOT_EVENT)}"
            ' | json kind="kind", oldest_live_seconds="oldest_live_seconds"'
            f' | unwrap oldest_live_seconds | __error__="" [{SLOT_WINDOW}]))'
            f" > {LIVE_HELD_SECONDS})",
            f"a {{{{ $labels.kind }}}} reservation of a live run has been held for over "
            f"{LIVE_HELD_SECONDS // 3600} hours",
            "A run whose lease still renews has held a transfer slot for longer than any "
            "transfer's deadline, so its transfer is stuck: a write or fsync the kernel "
            "never finishes, or a stuck run. The release command refuses while the run lives "
            "and closing the run waits for the transfer. Restart the control service (the "
            "app Pod) only as a last resort, as it stops every run of every project in the "
            "deployment; once the run's lease has lapsed, a minute later, list and release the "
            "reservation with sandbox-science-artifacts transfers in the control container. A "
            "write stuck in the kernel can keep the Pod from terminating: then the storage "
            "under the app volume must recover, or its node be drained or rebooted; do not "
            "force-delete the Pod.",
        ),
    ]
    return {"groups": [{"name": f"sandbox-science-{config.name}", "rules": rules}]}


def _alert_config_map(config: BundleConfig, alerts: Alerts) -> dict[str, object]:
    text = yaml.safe_dump(alert_rules(config, alerts), sort_keys=False, width=1000)
    found = _object(
        config,
        "ConfigMap",
        "alert-rules",
        annotations={"k8s-sidecar-target-directory": f"/rules/{alerts.tenant}"},
        namespace=alerts.namespace,
        data={ALERT_RULES_FILE: text + NETWORK_DROPS_NOTE},
    )
    labels = cast("dict[str, str]", cast("dict[str, object]", found["metadata"])["labels"])
    labels.update(alerts.configmap_labels)
    return found


def notices(config: BundleConfig) -> tuple[str, ...]:
    """What ``render`` leaves out of a valid configuration, or grants beyond the usual, in
    plain words, for the operator to read beside the rendered bundle."""
    found: list[str] = []
    if _trim_left_out(config):
        found.append(
            "the cache-trim job was left out: [maintenance] names no read-only "
            "storage_credentials, so the control cache is not trimmed until it does, and "
            "never with control's writer key (docs/KUBERNETES-BUNDLE.md#cache-trimming-opt-in)"
        )
    if config.runtime_manager.volumes is not None:
        found.append(
            "[runtime_manager.volumes] grants the runtime manager a cluster-wide patch on "
            "PersistentVolumes, which only its admission policy narrows: it needs Kubernetes "
            "1.30 or later, and is applied and checked first "
            "(docs/KUBERNETES-BUNDLE.md#the-runtimes-workspace-volumes)"
        )
    return tuple(found)


def render(config: BundleConfig) -> dict[str, object]:
    """Return deterministic API objects, without reading credentials or contacting a cluster."""
    volumes = config.runtime_manager.volumes
    items = [
        *_policies(config),
        _pvc(config, "app", config.app),
        _pvc(config, "pool", config.pool),
        _pvc(config, MANAGER, config.runtime_manager),
        # Before the manager's Deployment, which names its service account.
        *(
            _volume_access(config, volumes, config.sandboxes.namespace)
            if volumes is not None and config.sandboxes is not None
            else ()
        ),
        _object(config, "ConfigMap", "pool-unit", data={"unit.toml": _unit_config(config)}),
        _deployment(config, "app"),
        _deployment(config, "pool"),
        _deployment(config, MANAGER),
        _service(
            config,
            "app",
            "control",
            ("control", CONTROL_PORT),
            ("manager", MANAGER_PORT),
            *((("connector", CONNECTOR_PORT),) if config.connectors is not None else ()),
        ),
        *_anchor_claims(config),
        *_fetch_claim(config),
        _service(config, "pool", "worker", ("worker", 8100)),
        _service(config, "pool", "middleware", ("middleware", 50051)),
    ]
    if config.secrets.cache is not None:
        items.append(_service(config, "pool", "cache", ("cache", 8090)))
    if config.ingress is not None:
        items.extend(_routes(config, config.ingress))
    if config.checkpoint is not None:
        items.append(kubernetes_checkpoint.network_policy(config))
    if config.maintenance is not None and not _trim_left_out(config):
        items.extend(_maintenance(config, config.maintenance))
    if config.alerts is not None:
        items.append(_alert_config_map(config, config.alerts))
    return {"apiVersion": "v1", "kind": "List", "items": items}


# [maintenance]: scheduled control-cache trimming, and the operator's offline worker
# replica release Job (docs/KUBERNETES-BUNDLE.md#maintenance). Neither Pod mounts a
# service-account token or gets any cluster authority.

MAINTENANCE = "maintenance"
RELEASE = "worker-release"
OPERATION = "worker-operation"
OPERATION_LABEL = "sandbox-science.io/offline-job"
"""Names the Pod of an operator's offline worker command: not part of any selector."""
CHILD_PHASES = ("creating", "preparing", "ready", "collecting", "released", "retained")
OPERATIONS: dict[tuple[str, str], tuple[tuple[str, ...], dict[str, tuple[str, ...]], bool]] = {
    ("child-environments", "list"): ((), {"--phase": CHILD_PHASES}, False),
    ("child-environments", "release"): (("--superseded",), {}, True),
    ("environments", "reconcile"): (("--no-wait",), {}, True),
}
"""The worker commands ``worker_operation_job`` renders: switches, valued flags with the
values they take, and whether the command ends with one environment ID."""
_OPERATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
CONTROL_DATABASE = f"{DATA}/control/control.sqlite3"
MAINTENANCE_DIR = f"{UNIT_DIR}/maintenance"
MAINTENANCE_POLICY = "artifact-retention.toml"
STORAGE_FILES = ("AWS_CONFIG_FILE", "AWS_CA_BUNDLE")
"""Control's SDK file variables whose files the trimming Pod receives: its object store's
settings and CA, never its credentials file."""
STORAGE_CREDENTIALS = "AWS_SHARED_CREDENTIALS_FILE"
STORAGE_ENVIRONMENT = (*STORAGE_FILES, "AWS_REGION")
RELEASE_DEADLINE = 3600
RELEASE_KEEP = 7 * 86400
OPERATION_KEEP = 3600
"""An operator's worker command Job is read when it ends and then deleted; its Pod carries
the pool's label, so it is not kept for days."""
"""How long a finished release Job (and its log, the report) stays for the operator."""
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _batch(item: dict[str, object]) -> dict[str, object]:
    return {**item, "apiVersion": "batch/v1"}


def _pull(config: BundleConfig) -> list[dict[str, object]]:
    """Every rendered Pod pulls the private images with the namespace's registry Secret,
    without relying on its default ServiceAccount carrying it."""
    return [{"name": config.image_pull_secret}]


def _pod_security() -> dict[str, object]:
    return {
        "runAsNonRoot": True,
        "runAsUser": 1000,
        "runAsGroup": 1000,
        "fsGroup": 1000,
        "fsGroupChangePolicy": "OnRootMismatch",
        "seccompProfile": {"type": "RuntimeDefault"},
    }


def _maintenance_policy(maintenance: Maintenance) -> str:
    """The retention policy file, in the shape of examples/kubernetes/artifact-retention.toml."""
    policy = toml.dumps(
        {
            "max_references": maintenance.max_references,
            "max_bytes": maintenance.max_bytes,
            "min_age_seconds": maintenance.min_age_seconds,
            "archive_before_evict": False,
        }
    )
    return "# Physical local-cache maintenance only. No remote objects or PVCs are deleted.\n" + (
        policy
    )


def maintenance_cursor(maintenance: Maintenance) -> str:
    """The pass's progress file, beside the database. Its name carries the policy's digest:
    the cursor is bound to one policy, so a changed policy starts a new file instead of
    failing every pass on the old one."""
    digest = hashlib.sha256(_maintenance_policy(maintenance).encode()).hexdigest()[:16]
    return f"{DATA}/control/maintenance-apply-{digest}.json"


def _trim_left_out(config: BundleConfig) -> bool:
    """Whether ``[maintenance]``'s objects are left out: control names its own credentials
    file and the section no read-only key, and the pass never gets control's."""
    maintenance = config.maintenance
    return (
        maintenance is not None
        and maintenance.storage_credentials is None
        and STORAGE_CREDENTIALS in config.control.environment
    )


def _storage_credentials(
    config: BundleConfig, maintenance: Maintenance, image: str
) -> tuple[list[dict[str, object]], list[dict[str, object]], dict[str, str]]:
    """Copy the object-store SDK files the trimming Pod verifies remote copies with: the
    read-only key's credentials file (``storage_credentials``) and control's store settings
    and CA; never control's own credentials file, keys or tokens."""
    environment = config.control.environment
    passed = {key: environment[key] for key in STORAGE_ENVIRONMENT if key in environment}
    files = {environment[key].removeprefix(f"{PRIVATE}/") for key in STORAGE_FILES if key in passed}
    own = environment.get(STORAGE_CREDENTIALS)
    reader = maintenance.storage_credentials
    if reader is None and own is not None:
        raise BundleError(
            "[maintenance] needs storage_credentials: the key of control's Secret with a "
            "read-only object store key for the trimming pass, which never gets control's "
            f"own {STORAGE_CREDENTIALS} (docs/KUBERNETES-BUNDLE.md#maintenance)"
        )
    if reader is not None:
        if reader not in config.secrets.control.extra_files:
            raise BundleError(
                f"maintenance.storage_credentials names {reader}, which is not one of "
                "secrets.control.extra_files"
            )
        if own == f"{PRIVATE}/{reader}" or reader in files:
            raise BundleError(
                "maintenance.storage_credentials names one of control's own SDK files; "
                "give the trimming pass a read-only key of its own"
            )
        files.add(reader)
        passed[STORAGE_CREDENTIALS] = f"{PRIVATE}/{reader}"
    if maintenance.storage_profile is not None:
        passed["AWS_PROFILE"] = maintenance.storage_profile
    if not files:
        return [], [], passed
    init: dict[str, object] = {
        "name": "copy-storage",
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["python3", "-I", COPY_HELPER],
        "args": [
            "--source-root",
            "/source",
            "--destination-root",
            PRIVATE,
            "--files",
            json.dumps([[file, file] for file in sorted(files)], separators=(",", ":")),
        ],
        "securityContext": _security(),
        "resources": _resources(_INIT),
        "volumeMounts": [
            {"name": "storage-source", "mountPath": "/source", "readOnly": True},
            {"name": "storage-credentials", "mountPath": PRIVATE},
        ],
    }
    volumes: list[dict[str, object]] = [
        {
            "name": "storage-source",
            "secret": {
                "secretName": config.secrets.control.name,
                "defaultMode": 292,
                "items": [{"key": file, "path": file} for file in sorted(files)],
            },
        },
        {"name": "storage-credentials", "emptyDir": {"medium": "Memory", "sizeLimit": "4Mi"}},
    ]
    return [init], volumes, passed


def _maintenance_pod(config: BundleConfig, maintenance: Maintenance) -> dict[str, object]:
    image = config.images.app
    inits, volumes, passed = _storage_credentials(config, maintenance, image)
    environment = {**_environment(Capacity()), **passed, **LOG_FORMAT}
    mounts: list[dict[str, object]] = [
        {"name": "data", "mountPath": f"{DATA}/control", "subPath": "control"},
        {"name": "scratch", "mountPath": "/tmp"},  # noqa: S108 - bounded Pod volume
        {"name": "policy", "mountPath": MAINTENANCE_DIR, "readOnly": True},
    ]
    if inits:
        mounts.append({"name": "storage-credentials", "mountPath": PRIVATE, "readOnly": True})
    capacity = Capacity()
    container: dict[str, object] = {
        "name": MAINTENANCE,
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": [
            "sandbox-science-artifacts",
            "maintain",
            "--database",
            CONTROL_DATABASE,
            "--policy",
            f"{MAINTENANCE_DIR}/{MAINTENANCE_POLICY}",
            "--apply",
            "--cursor-file",
            maintenance_cursor(maintenance),
            "--at-use-percent",
            str(maintenance.at_use_percent),
        ],
        "securityContext": _security(),
        "resources": _resources(capacity),
        "env": [{"name": key, "value": environment[key]} for key in sorted(environment)],
        "volumeMounts": mounts,
    }
    return {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "imagePullSecrets": _pull(config),
        "terminationGracePeriodSeconds": 120,
        "nodeSelector": {"kubernetes.io/arch": config.app.architecture},
        # The app PVC is ReadWriteOnce: a second Pod can mount it only on the app Pod's
        # node, so the pass is scheduled there (and waits while the app Pod is down).
        "affinity": {
            "podAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "labelSelector": {"matchLabels": _labels(config, "app")},
                        "topologyKey": "kubernetes.io/hostname",
                    }
                ]
            }
        },
        "securityContext": _pod_security(),
        "initContainers": inits,
        "containers": [container],
        "volumes": [
            {"name": "data", "persistentVolumeClaim": {"claimName": f"{config.name}-app-data"}},
            {"name": "scratch", "emptyDir": {"sizeLimit": f"{capacity.scratch_mib}Mi"}},
            {
                "name": "policy",
                "configMap": {
                    "name": f"{config.name}-maintenance-policy",
                    "defaultMode": 292,
                    "items": [{"key": MAINTENANCE_POLICY, "path": MAINTENANCE_POLICY}],
                },
            },
            *volumes,
        ],
    }


def _maintenance(config: BundleConfig, maintenance: Maintenance) -> list[dict[str, object]]:
    """The policy ConfigMap, the trimming Pods' NetworkPolicy (DNS and the app's external
    flows, where the object store is; nothing may connect to them) and the CronJob. One
    pass at a time (``Forbid``, and the cursor's own lock), each bounded by the policy and
    ``deadline_seconds``; a failed pass is not retried until the next schedule."""
    network = config.network
    labels = {**_identity(config), **_labels(config, MAINTENANCE)}
    egress: list[dict[str, object]] = [
        {
            "to": [_peer(network.dns)],
            "ports": [{"protocol": protocol, "port": 53} for protocol in ("TCP", "UDP")],
        },
        *({"to": [_peer(flow.peer)], "ports": _ports(*flow.ports)} for flow in network.app_egress),
    ]
    return [
        _object(
            config,
            "ConfigMap",
            "maintenance-policy",
            data={MAINTENANCE_POLICY: _maintenance_policy(maintenance)},
        ),
        _object(
            config,
            "NetworkPolicy",
            MAINTENANCE,
            spec={
                "podSelector": {"matchLabels": _labels(config, MAINTENANCE)},
                "policyTypes": ["Ingress", "Egress"],
                "ingress": [],
                "egress": egress,
            },
        ),
        _batch(
            _object(
                config,
                "CronJob",
                MAINTENANCE,
                spec={
                    "schedule": maintenance.schedule,
                    "concurrencyPolicy": "Forbid",
                    "startingDeadlineSeconds": min(maintenance.deadline_seconds, 3600),
                    "successfulJobsHistoryLimit": 3,
                    "failedJobsHistoryLimit": 3,
                    "jobTemplate": {
                        "metadata": {"labels": labels},
                        "spec": {
                            "backoffLimit": 0,
                            "activeDeadlineSeconds": maintenance.deadline_seconds,
                            "template": {
                                "metadata": {"labels": labels},
                                "spec": _maintenance_pod(config, maintenance),
                            },
                        },
                    },
                },
            )
        ),
    ]


def release_job(
    config: BundleConfig, *, apply: bool = True, after: str | None = None
) -> dict[str, object]:
    """One offline worker replica release page, as a Job the operator creates by hand
    (``kubectl create -f``; ``generateName`` makes ``kubectl apply`` refuse it) with the
    pool scaled to zero. It is never part of ``render``.

    The guard is the worker's own: ``artifact-retention`` takes the exclusive ``StateLock``
    on the pool's state directory and refuses while a worker holds it, and the pool PVC is
    ReadWriteOnce, so a Pod on another node cannot mount it while the pool Pod does. The
    Pod has the worker's settings and no network (only the default-deny policy selects
    it). Online release, beside a serving worker, still needs reader and writer fences."""
    if after is not None and _SHA256.fullmatch(after) is None:
        raise ValueError("--after takes a lowercase SHA-256 from the previous report")
    command = [
        "sandbox-science-worker",
        "artifact-retention",
        "--settings",
        f"{PRIVATE}/worker.toml",
        "--limit",
        "100",
        *(["--apply"] if apply else []),
        *(["--after", after] if after is not None else []),
    ]
    return _offline_worker_job(config, RELEASE, RELEASE, command, {}, RELEASE_KEEP)


def worker_operation_job(config: BundleConfig, operation: Sequence[str]) -> dict[str, object]:
    """One offline worker command that needs the OpenShell gateway, as a Job the operator
    creates by hand with the pool scaled to zero: ``child-environments list``,
    ``child-environments release [--superseded] ID`` and ``environments reconcile
    [--no-wait] ID`` (docs/WORKER.md). Anything else is refused, so the Job runs only
    what the worker documents for an operator.

    Like ``release_job`` it has the pool's state volume, the worker's settings Secret
    and the hardening of every Pod, and the guard is the worker's own state lock (these
    commands refuse, exiting 1, while a worker holds it) together with the ReadWriteOnce
    volume. Unlike it, the Pod must reach the gateway with the worker's client identity
    (the CLI tree on the volume, ``openshell.env`` in ``worker.toml``), so it carries the
    pool's component label, which the pool's NetworkPolicy selects: DNS, the gateway and
    the pool's other approved egress. No ingress is open to it, but the pool's Services
    select the label too, which does nothing while the pool is at zero; a second label
    names the Job's Pod for ``kubectl`` and is not part of any selector."""
    group, action, *arguments = _operation(operation)
    command = [
        "sandbox-science-worker",
        group,
        action,
        "--settings",
        f"{PRIVATE}/worker.toml",
        *arguments,
    ]
    return _offline_worker_job(
        config, OPERATION, "pool", command, {OPERATION_LABEL: OPERATION}, OPERATION_KEEP
    )


def _operation(words: Sequence[str]) -> list[str]:
    """``words`` checked against ``OPERATIONS``: the command's two words, then its flags
    (each at most once, a valued one with a value from its list), then the environment
    ID where it takes one. The result keeps that order, which is the worker's."""
    if len(words) < 2 or (words[0], words[1]) not in OPERATIONS:
        known = ", ".join(" ".join(key) for key in OPERATIONS)
        raise ValueError(f"the offline Job runs one of: {known}")
    command = f"{words[0]} {words[1]}"
    switches, valued, takes_id = OPERATIONS[words[0], words[1]]
    rest = list(words[2:])
    given: list[str] = []
    seen: set[str] = set()
    while rest and rest[0].startswith("-"):
        flag = rest.pop(0)
        if flag in seen:
            raise ValueError(f"{command} takes {flag} once")
        if flag in switches:
            given.append(flag)
        elif flag in valued and rest and rest[0] in valued[flag]:
            given.extend((flag, rest.pop(0)))
        elif flag in valued:
            raise ValueError(f"{command}: {flag} takes one of {', '.join(valued[flag])}")
        else:
            raise ValueError(f"{command} takes no {flag}")
        seen.add(flag)
    if takes_id:
        if len(rest) != 1 or _OPERATION_ID.fullmatch(rest[0]) is None:
            raise ValueError(f"{command} takes one environment ID (letters, digits, . _ -)")
        given.append(rest[0])
    elif rest:
        raise ValueError(f"{command} takes no argument {rest[0]!r}")
    return [words[0], words[1], *given]


def _offline_worker_job(
    config: BundleConfig,
    name: str,
    component: str,
    command: list[str],
    extra_labels: dict[str, str],
    keep_seconds: int,
) -> dict[str, object]:
    """A one-shot Job of the worker image on the pool's volume: the worker's directories of
    it and its Secret copied as in the pool Pod, no service-account token, the Pods'
    security context, a deadline and ``keep_seconds`` before the finished Job goes. Its Pod
    carries ``component``'s labels, which decide the network it gets."""
    image = config.images.worker
    init, private = _credentials(config, "worker", config.secrets.worker, image)
    capacity = config.worker
    environment = {**_environment(capacity), **LOG_FORMAT}
    pod_labels = {**_identity(config), **_labels(config, component), **extra_labels}
    labels = {**pod_labels, **_labels(config, name)}
    container: dict[str, object] = {
        "name": name,
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": command,
        "securityContext": _security(),
        "resources": _resources(capacity),
        "env": [{"name": key, "value": environment[key]} for key in sorted(environment)],
        "volumeMounts": [
            *_data_mounts("worker", capacity),
            {"name": "scratch", "mountPath": "/tmp"},  # noqa: S108 - bounded Pod volume
            {"name": "worker-credentials", "mountPath": PRIVATE, "readOnly": True},
        ],
    }
    job = _batch(
        _object(
            config,
            "Job",
            name,
            spec={
                "backoffLimit": 0,
                "activeDeadlineSeconds": RELEASE_DEADLINE,
                "ttlSecondsAfterFinished": keep_seconds,
                "template": {
                    "metadata": {"labels": pod_labels},
                    "spec": {
                        "restartPolicy": "Never",
                        "automountServiceAccountToken": False,
                        "enableServiceLinks": False,
                        "imagePullSecrets": _pull(config),
                        "nodeSelector": {"kubernetes.io/arch": config.pool.architecture},
                        "securityContext": _pod_security(),
                        "initContainers": [init],
                        "containers": [container],
                        "volumes": [
                            {
                                "name": "data",
                                "persistentVolumeClaim": {"claimName": f"{config.name}-pool-data"},
                            },
                            *private,
                            {
                                "name": "scratch",
                                "emptyDir": {"sizeLimit": f"{capacity.scratch_mib}Mi"},
                            },
                        ],
                    },
                },
            },
        )
    )
    metadata = {
        "generateName": f"{config.name}-{name}-",
        "namespace": config.namespace,
        "labels": labels,
    }
    return {**job, "metadata": metadata}
