# SPDX-License-Identifier: MIT
"""Operator-owned workload placement for OpenShell's pinned Kubernetes driver.

The worker places research sandboxes with it. It lives in the policy library so that the
launcher can place the agent runtime with it too, since deployable members never import
each other.
"""

from __future__ import annotations

import json
import re
from decimal import ROUND_FLOOR, Decimal
from typing import Annotated, Final, Self, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .model import Resources

_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?")
_DNS_PART = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
Positive = Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)]

COMPUTE_LIMITS: Final = ("cpu", "memory", "pids", "workspace_disk")
"""The policy's resources that only the compute driver could apply to a sandbox."""
PLACED_LIMITS: Final = frozenset({"cpu", "memory"})
"""Those a Kubernetes placement applies (``KubernetesProfile.driver_json``), as the Pod's
CPU and memory limits. OpenShell 0.1.14's driver configuration carries no process limit
(a node's ``podPidsLimit`` is the kubelet's, alike for every Pod), so nothing applies
``pids``. A placement does not set the workspace's size, which that configuration has taken
since 0.1.13 (``workspace_storage_size``): the gateway sizes every sandbox's claim alike, so
nothing applies ``workspace_disk`` either. The placement's ephemeral-storage limit is the
profile's own: it bounds the container's writable layer and logs, not the workspace claim.
Without a placement (the VM driver, or a gateway's defaults) none of the four is applied."""


def unapplied_limits(resources: Resources, *, placed: bool) -> tuple[str, ...]:
    """The compute limits ``resources`` sets that a sandbox does not get: those a
    Kubernetes placement does not apply, or every one when the pool has no placement."""
    return tuple(
        name
        for name in COMPUTE_LIMITS
        if getattr(resources, name) is not None and not (placed and name in PLACED_LIMITS)
    )


def _field(value: object, *path: str) -> object:
    for name in path:
        if not isinstance(value, dict):
            raise ValueError("saved Kubernetes launch settings are malformed")
        value = cast(dict[str, object], value).get(name)
    return value


def check_pinned_policy(driver_json: str | None, cap: Resources) -> None:
    """A policy update cannot pretend to resize an existing Kubernetes allocation."""
    if driver_json in (None, "{}"):
        return
    document: object = json.loads(driver_json)
    limits = _field(document, "kubernetes", "containers", "agent", "resources", "limits")
    cpu = _field(limits, "cpu")
    memory = _field(limits, "memory")
    if (
        not isinstance(cpu, str)
        or re.fullmatch(r"[0-9]+m", cpu) is None
        or not isinstance(memory, str)
        or not memory.isascii()
        or not memory.isdecimal()
    ):
        raise ValueError("saved Kubernetes limits are malformed")
    if (cap.cpu is not None and Decimal(cpu[:-1]) > Decimal(str(cap.cpu)) * 1000) or (
        cap.memory is not None and int(memory) > int(cap.memory)
    ):
        raise ValueError(
            "saved Kubernetes allocation exceeds the current CPU/memory policy; "
            "create a new environment with smaller resource limits"
        )


def check_labels(labels: dict[str, str], what: str = "labels") -> dict[str, str]:
    """Kubernetes label keys (an optional DNS prefix and a name) and values; ValueError."""
    for key, value in labels.items():
        prefix, separator, name = key.rpartition("/")
        name = name if separator else key
        if _LABEL.fullmatch(name) is None or (value and _LABEL.fullmatch(value) is None):
            raise ValueError(f"{what} contains an invalid label name or value")
        if separator and (
            len(prefix) > 253
            or any(_DNS_PART.fullmatch(part) is None for part in prefix.split("."))
        ):
            raise ValueError(f"{what} contains an invalid DNS prefix")
    return labels


class KubernetesResources(BaseModel):
    """Explicit requests or limits; integers avoid ambiguous Kubernetes units."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    cpu_millicores: Positive
    memory_mib: Positive
    ephemeral_storage_mib: Positive


class KubernetesProfile(BaseModel):
    """Trusted worker config, never an agent-provided pod template or volume mount."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    node_selector: dict[str, str] = Field(default_factory=dict[str, str], max_length=32)
    require_workspace_prefix: bool = Field(default=True, strict=True)
    runtime_class_name: str | None = None
    requests: KubernetesResources
    limits: KubernetesResources

    @field_validator("runtime_class_name")
    @classmethod
    def _runtime(cls, name: str | None) -> str | None:
        if name is not None and (
            len(name) > 253 or any(_DNS_PART.fullmatch(part) is None for part in name.split("."))
        ):
            raise ValueError("runtime_class_name must be a Kubernetes DNS subdomain")
        return name

    @field_validator("node_selector")
    @classmethod
    def _labels(cls, labels: dict[str, str]) -> dict[str, str]:
        return check_labels(labels, "node_selector")

    @model_validator(mode="after")
    def _capacity(self) -> Self:
        # OpenShell keeps the image reference, not the selected platform. Retained
        # native packages must not silently move architectures after pod replacement.
        if self.node_selector.get("kubernetes.io/arch") not in {"amd64", "arm64"}:
            raise ValueError("node_selector must pin kubernetes.io/arch to amd64 or arm64")
        for field in KubernetesResources.model_fields:
            if getattr(self.requests, field) > getattr(self.limits, field):
                raise ValueError(f"{field} request exceeds its limit")
        return self

    def placed_limits(self, cap: Resources) -> tuple[int, int]:
        """The CPU (millicores) and memory (bytes) limits a placement gives, the profile's
        narrowed by the project's and pool's caps, as ``driver_json`` renders them."""
        cpu = self.limits.cpu_millicores
        memory = self.limits.memory_mib * 1024**2
        if cap.cpu is not None:
            ceiling = int((Decimal(str(cap.cpu)) * 1000).to_integral_value(rounding=ROUND_FLOOR))
            cpu = min(cpu, ceiling)
        if cap.memory is not None:
            memory = min(memory, int(cap.memory))
        return cpu, memory

    def driver_json(self, cap: Resources) -> str:
        """Render OpenShell 0.1.14's typed config, narrowing CPU/memory by project/pool caps.

        It renders only keys 0.1.14's Kubernetes driver accepts: ``pod`` (``node_selector``,
        ``runtime_class_name``), ``containers.agent.resources``; the driver refuses any other
        key at every level, ``pod.labels`` included. A connector sandbox adds its anchor
        claim's ``volumes`` and ``volume_mounts``
        (``runtime_manager.settings.connector_driver_config`` in the launcher), which the driver
        accepts too. Ephemeral storage is not the persistent workspace's disk allowance. PVC
        capacity and archive/restore remain separate lifecycle configuration.
        """
        cpu, memory = self.placed_limits(cap)
        if self.requests.cpu_millicores > cpu or self.requests.memory_mib * 1024**2 > memory:
            raise ValueError("Kubernetes profile requests exceed the effective CPU/memory policy")
        pod: dict[str, object] = {"node_selector": self.node_selector}
        if self.runtime_class_name is not None:
            pod["runtime_class_name"] = self.runtime_class_name
        resources = {
            "requests": {
                "cpu": f"{self.requests.cpu_millicores}m",
                "memory": f"{self.requests.memory_mib}Mi",
                "ephemeral-storage": f"{self.requests.ephemeral_storage_mib}Mi",
            },
            "limits": {
                "cpu": f"{cpu}m",
                "memory": str(memory),
                "ephemeral-storage": f"{self.limits.ephemeral_storage_mib}Mi",
            },
        }
        return json.dumps(
            {"kubernetes": {"pod": pod, "containers": {"agent": {"resources": resources}}}},
            sort_keys=True,
            separators=(",", ":"),
        )
