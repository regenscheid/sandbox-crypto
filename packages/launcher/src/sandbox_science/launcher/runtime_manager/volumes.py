# SPDX-License-Identifier: MIT
"""The agent runtime's workspace volumes: the newest previous ones kept, room for the next.

OpenShell gives each sandbox a workspace claim of the gateway's one storage class. With a
class that retains volumes (the cluster's, docs/KUBERNETES-PREP.md, step 2.1) each runtime
the manager replaces leaves its volume Released on the node it ran on, until Longhorn has no
room there for the next runtime's volume and its create hangs. With ``volumes`` in its
settings the manager therefore looks at its runtime's volumes through the Kubernetes API
(``cluster``):

- **after each runtime it creates** is running and Ready, it deletes every previous runtime
  volume but the newest ``keep`` (1 by default; 0 keeps none), and looks again every
  ``volumes_interval`` until such a look has deleted what it should with every previous
  runtime's claim gone (``WAITING_RETRY`` while one is still there);
- **before each create** it checks that every node the runtime may land on has room for one
  more runtime volume. Where one has not, the retention runs first and the create waits up
  to ``ROOM_WAIT`` for Longhorn to show the space; where one still has not, the create is
  refused at once, before anything is stopped or deleted, naming the node, its room and what
  to delete (``RoomError``). Room it cannot count never refuses a create;
- **it reports** what it deleted and kept and why, and each node's room, in its log, in
  ``volumes.json`` (``request status``) and as a ``volumes`` note while a node has room for
  fewer than ``LOW_ROOM`` more, a look fails or old volumes are left.

**A runtime volume** is a PV whose claim (``spec.claimRef``, in the sandbox namespace) is the
one OpenShell makes for a runtime sandbox, ``workspace-<workspace>--<sandbox>``, in the
instance's OpenShell workspace when ``openshell_workspace`` names it: of a sandbox the
manager's own history records (``RuntimeHistory``), under the very claim it recorded once it
saw one; or, only with ``openshell_workspace``, a runtime claim of that workspace on a
volume created before the manager began its history. A name pattern alone never makes one,
and without the setting no volume left before the history is adopted. The nodes the runtime may
land on are the Ready, schedulable nodes whose labels match its Kata profile's node selector
and its RuntimeClass's, and whose taints the RuntimeClass tolerates; Longhorn's nodes say
what room each has, counted as its replica scheduler counts it (``longhorn_fits``).

**Never deleted:** a volume that is not Released; one a claim or Sandbox still names (a Pod
or Job names one only through its claim), or one marked ``sandbox-science.io/keep``
(``kubernetes_operations.survey``'s refusals, with no worker records: runtime volumes have
none); anything but a runtime volume;
the current runtime's volume and the kept ones; and anything at all while the manager's
record of its runtime is uncertain (``blocked``), the current runtime's volume is not
found, or the bundle's admission policy is not confirmed in force (``guarded``).

**No checkpoint first:** a runtime volume holds nothing durable. The runtime's writable
filesystem holds only replaceable scratch and configuration
(docs/specs/orchestrator-confinement.md, "Authority and storage"): the four files each attach
uploads from the manager's PVC and Secret, and each attempt's paged cache, which is deleted
when its attempt ends; control holds every durable record. Each deletion is
``kubernetes_operations.volume_changes``, the operator's cleanup's own changes, journaled on
the manager's PVC (``VolumeJournal``): its intent before them, then done or failed. The next
look settles an intent a crash left open from the volume as the cluster then shows it
(``RuntimeVolumes.settle``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.workspace_checkpoint import CheckpointInventory
from sandbox_science.launcher.config import LauncherError, error_text
from sandbox_science.launcher.kubernetes_config import (
    LONGHORN_SETTINGS,
    RUNTIME_VOLUME_POLICY_MESSAGE,
)
from sandbox_science.launcher.kubernetes_operations import (
    PV_PATH,
    SELECTED_NODE,
    Change,
    OperationError,
    Survey,
    VolumeRow,
    claim_sandbox,
    survey,
    volume_changes,
)
from sandbox_science.launcher.runtime_owner import Owned
from sandbox_science.launcher.state import write_private
from sandbox_science.policy.kubernetes import KubernetesProfile

from .cluster import Cluster, ClusterError
from .records import (
    MAX_RUNTIMES,
    History,
    NodeRoom,
    RuntimeHistory,
    VolumeEntry,
    VolumeJournal,
    VolumeLine,
    VolumeReport,
    read_bounded,
)
from .settings import ManagerVolumes

RUNTIME_SANDBOX = re.compile(r"ss-orch-[0-9a-f]{10}")
"""A runtime sandbox's name (``manager.NAME``)."""
CLAIM_PREFIX = "workspace-"
"""OpenShell's workspace claim of a sandbox is ``workspace-<workspace>--<sandbox>``."""
CONNECTOR_CLAIM = re.compile(r"workspace-[a-z0-9](?:[-a-z0-9]*[a-z0-9])?--ss-conn-[0-9a-f]{10}")
"""OpenShell's workspace claim of a connector sandbox, which a connector never gets: it
mounts its anchor claim under ``/sandbox`` (docs/specs/connector-sandboxes.md, CS-39)."""
LOW_ROOM = 2
"""A node the runtime may run on with room for fewer more runtime volumes than this is noted."""
ROOM_WAIT = 60.0
"""How long a create waits, after the retention, for Longhorn to show the space freed."""
ROOM_POLL = 5.0
"""Seconds between looks while a create waits for room."""
WAITING_RETRY = 30.0
"""How soon a deleting look that found a previous runtime's claim still there looks again."""
PASS_BOUND = 60.0
"""How long one look may take, its deletions included: no call starts after it, though a
list begun before it reads its further pages."""
OVER_PROVISIONING, MINIMAL_AVAILABLE = LONGHORN_SETTINGS
LONGHORN_DEFAULTS = {OVER_PROVISIONING: 100, MINIMAL_AVAILABLE: 25}
"""Longhorn's own defaults, for a setting its namespace does not hold."""
_QUANTITY = re.compile(r"([0-9]{1,18})(Ki|Mi|Gi|Ti|Pi|k|M|G|T|P)?")
_UNITS = {
    None: 1,
    "Ki": 1024,
    "Mi": 1024**2,
    "Gi": 1024**3,
    "Ti": 1024**4,
    "Pi": 1024**5,
    "k": 1000,
    "M": 1000**2,
    "G": 1000**3,
    "T": 1000**4,
    "P": 1000**5,
}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class RoomError(LauncherError):
    """A create refused at once: a node the runtime may land on has no room for its volume."""


def _dict(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _items(value: object) -> list[dict[str, object]]:
    return [_dict(item) for item in cast(list[object], value)] if isinstance(value, list) else []


def _name(item: Mapping[str, object]) -> str:
    return str(_dict(item.get("metadata")).get("name", ""))


def _int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return int(value) if isinstance(value, str) and value.isdigit() else None


def quantity(value: object) -> int | None:
    """The bytes of a Kubernetes quantity such as ``20Gi`` or ``21474836480``; None for any
    other form (a fraction, an exponent)."""
    found = _QUANTITY.fullmatch(value) if isinstance(value, str) else None
    return None if found is None else int(found[1]) * _UNITS[found[2]]


def gib(count: int | None) -> str:
    return "an unknown size" if count is None else f"{count / 1024**3:.1f} GiB"


def workspace_of(claim: str | None) -> str | None:
    """The OpenShell workspace a workspace claim's name carries."""
    prefix, separator, _ = (claim or "").rpartition("--")
    if not separator or not prefix.startswith(CLAIM_PREFIX):
        return None
    return prefix.removeprefix(CLAIM_PREFIX) or None


def _condition(holder: object, kind: str) -> bool:
    """Whether a status's condition ``kind`` is True, in a list of conditions (Kubernetes,
    Longhorn's ``v1beta2``) or a map of them (Longhorn's older form)."""
    conditions = _dict(holder).get("conditions")
    if isinstance(conditions, dict):
        found = [_dict(cast(dict[str, object], conditions).get(kind))]
    else:
        found = [item for item in _items(conditions) if item.get("type") == kind]
    return bool(found) and found[0].get("status") == "True"


@dataclass(frozen=True)
class Look:
    """What one look read from the cluster."""

    pvs: dict[str, dict[str, object]]
    claims: list[dict[str, object]]
    found: Survey
    nodes: list[dict[str, object]] | None
    """The cluster's nodes; None when they could not be read."""
    runtime_class: dict[str, object] | None
    longhorn: list[dict[str, object]] | None
    """Longhorn's nodes; None when they were not read."""
    percent: tuple[int, int]
    """Longhorn's over-provisioning and minimal available percentages."""
    problems: tuple[str, ...]
    """What of room could not be read."""


@dataclass(frozen=True)
class Current:
    """The current runtime's workspace claim, Bound, and its volume."""

    claim: str
    volume: str
    node: str | None
    size: int | None


class _Bounded:
    """``Cluster`` calls that start only before ``deadline``, so a look ends within
    ``PASS_BOUND`` and the call's own timeout."""

    def __init__(self, api: Cluster, deadline: float, clock: Clock) -> None:
        self.api, self.deadline, self.clock = api, deadline, clock

    def _check(self) -> None:
        if self.clock.monotonic() >= self.deadline:
            raise ClusterError(f"the look at the runtime's volumes ran past {PASS_BOUND:.0f} s")

    def get(self, path: str) -> dict[str, object] | None:
        self._check()
        return self.api.get(path)

    def items(self, path: str) -> list[dict[str, object]]:
        self._check()
        return self.api.items(path)

    def version(self, group: str) -> str | None:
        self._check()
        return self.api.version(group)

    def send(self, change: Change) -> None:
        self._check()
        self.api.send(change)

    def dry_run(self, change: Change) -> tuple[int, str]:
        self._check()
        return self.api.dry_run(change)


def look(api: Cluster, settings: ManagerVolumes, profile: KubernetesProfile, now: datetime) -> Look:
    """Read what the rules decide with. The PVs and the sandbox namespace's claims and
    Sandboxes must be read; what room is counted from may be missing. No Pod or Job: one
    names a volume only through its claim, which keeps the volume."""
    namespace = settings.namespace
    pvs = api.items("/api/v1/persistentvolumes")
    claims = api.items(f"/api/v1/namespaces/{namespace}/persistentvolumeclaims")
    version = api.version("agents.x-k8s.io")
    if version is None:
        raise ClusterError("the cluster serves no agents.x-k8s.io API, whose Sandboxes protect")
    sandboxes = api.items(f"/apis/agents.x-k8s.io/{version}/namespaces/{namespace}/sandboxes")
    # No worker records: the worker keeps none of the runtime's sandboxes.
    nothing = CheckpointInventory(
        generated_at=now, keep=1, environments=(), checkpoints=(), holds=()
    )
    found = survey(pvs, claims, [], sandboxes, nothing, namespace, now)
    problems: list[str] = []
    nodes: list[dict[str, object]] | None = None
    try:
        nodes = api.items("/api/v1/nodes")
    except ClusterError as exc:
        problems.append(f"the cluster's nodes cannot be read ({exc})")
    runtime_class: dict[str, object] | None = None
    if profile.runtime_class_name is not None:
        try:
            runtime_class = api.get(
                f"/apis/node.k8s.io/v1/runtimeclasses/{profile.runtime_class_name}"
            )
        except ClusterError as exc:
            problems.append(f"the RuntimeClass cannot be read ({exc})")
    longhorn: list[dict[str, object]] | None = None
    percent = (LONGHORN_DEFAULTS[OVER_PROVISIONING], LONGHORN_DEFAULTS[MINIMAL_AVAILABLE])
    if settings.longhorn_namespace is not None:
        try:
            served = api.version("longhorn.io")
            if served is None:
                raise ClusterError("the cluster serves no longhorn.io API")
            base = f"/apis/longhorn.io/{served}/namespaces/{settings.longhorn_namespace}"
            longhorn = api.items(base + "/nodes")
            percent = (
                _setting(api, base, OVER_PROVISIONING),
                _setting(api, base, MINIMAL_AVAILABLE),
            )
        except ClusterError as exc:
            longhorn = None
            problems.append(f"Longhorn's nodes cannot be read ({exc})")
    return Look(
        pvs={_name(pv): pv for pv in pvs},
        claims=claims,
        found=found,
        nodes=nodes,
        runtime_class=runtime_class,
        longhorn=longhorn,
        percent=percent,
        problems=tuple(problems),
    )


def _setting(api: Cluster, base: str, name: str) -> int:
    found = api.get(f"{base}/settings/{name}")
    if found is None:
        return LONGHORN_DEFAULTS[name]
    value = _int(found.get("value"))
    if value is None:
        raise ClusterError(f"Longhorn's setting {name} is not a number")
    return value


def ours(claim: str | None, workspace: str | None) -> bool:
    """Whether ``claim`` has the shape of OpenShell's workspace claim of a runtime sandbox, in
    ``workspace`` when the instance names its own."""
    sandbox = claim_sandbox(claim) if claim is not None else None
    return (
        claim is not None
        and claim.startswith(CLAIM_PREFIX)
        and sandbox is not None
        and RUNTIME_SANDBOX.fullmatch(sandbox) is not None
        and (workspace is None or workspace_of(claim) == workspace)
    )


def current_volume(seen: Look, name: str, workspace: str | None) -> Current | None:
    """The current runtime's claim, Bound, and its volume; None unless there is exactly one."""
    mine = [
        claim
        for claim in seen.claims
        if ours(_name(claim), workspace) and claim_sandbox(_name(claim)) == name
    ]
    if len(mine) != 1:
        return None
    claim = mine[0]
    volume = _dict(claim.get("spec")).get("volumeName")
    if _dict(claim.get("status")).get("phase") != "Bound" or not isinstance(volume, str):
        return None
    node = _dict(_dict(claim.get("metadata")).get("annotations")).get(SELECTED_NODE)
    capacity = _dict(_dict(seen.pvs.get(volume)).get("spec")).get("capacity")
    return Current(
        claim=_name(claim),
        volume=volume,
        node=node if isinstance(node, str) and node else None,
        size=quantity(_dict(capacity).get("storage")),
    )


def runtime_rows(
    seen: Look, history: History, current: str | None, workspace: str | None
) -> list[VolumeRow]:
    """The survey's leftover volumes that are previous runtime volumes: of a sandbox in the
    history, under the very claim it recorded once it saw one; or, with the instance's
    OpenShell ``workspace`` (and only with it), a runtime claim of that workspace on a volume
    created before the history began. A volume whose reclaim policy is already Delete is
    going, and is left out."""
    recorded = {entry.name: entry for entry in history.runtimes}
    rows: list[VolumeRow] = []
    for row in seen.found.volumes:
        if row.claim is None or not ours(row.claim, workspace):
            continue
        sandbox = claim_sandbox(row.claim)
        spec = _dict(seen.pvs.get(row.volume, {}).get("spec"))
        if sandbox == current or spec.get("persistentVolumeReclaimPolicy") == "Delete":
            continue
        if row.created is not None and row.created.tzinfo is None:
            raise ValueError(f"{row.volume}'s creation time carries no time zone")
        entry = recorded.get(sandbox or "")
        if entry is not None:
            if entry.claim is None or entry.claim == row.claim:
                rows.append(row)
        elif workspace is not None and row.created is not None and row.created < history.since:
            rows.append(row)
    return rows


def protected(row: VolumeRow) -> str | None:
    """Why a previous runtime volume older than the kept ones stays all the same: every
    reason, or None when there is none."""
    reasons = [
        *([f"it is {row.phase or 'in no phase'}, not Released"] if row.phase != "Released" else []),
        *([f"its claim {row.claim} still exists"] if row.claim_exists else []),
        *row.refusals,
        *(["its claim reference carries no UID to check against"] if row.claim_uid is None else []),
        *(["its creation time is not known, so neither is its age"] if row.created is None else []),
    ]
    return "; ".join(reasons) if reasons else None


@dataclass(frozen=True)
class Plan:
    """What the retention deletes, and what it keeps and why."""

    delete: tuple[VolumeRow, ...]
    keep: tuple[tuple[VolumeRow, str], ...]


def plan(rows: Sequence[VolumeRow], keep: int) -> Plan:
    """Keep the newest ``keep`` previous runtime volumes; delete the older ones that
    nothing protects."""
    ordered = sorted(rows, key=lambda row: (row.created is not None, row.created or _EPOCH))
    deleting: list[VolumeRow] = []
    keeping: list[tuple[VolumeRow, str]] = []
    newest = (
        "the newest previous runtime volume"
        if keep == 1
        else f"one of the {keep} newest previous runtime volumes"
    )
    for index, row in enumerate(reversed(ordered)):
        reason = newest if index < keep else protected(row)
        if reason is None:
            deleting.append(row)
        else:
            keeping.append((row, reason))
    return Plan(tuple(deleting), tuple(keeping))


def _tolerates(toleration: Mapping[str, object], taint: Mapping[str, object]) -> bool:
    if toleration.get("effect") not in (None, "", taint.get("effect")):
        return False
    key = toleration.get("key")
    if toleration.get("operator") == "Exists":
        return key in (None, "") or key == taint.get("key")
    return key == taint.get("key") and toleration.get("value", "") == taint.get("value", "")


def targets(
    seen: Look, profile: KubernetesProfile, current: Current | None
) -> tuple[list[str], str | None]:
    """The nodes the runtime may land on: Ready and schedulable, labelled as its profile's
    node selector and its RuntimeClass's ask, with no taint that keeps it off which the
    RuntimeClass does not tolerate. Without the cluster's nodes, the current runtime's node
    alone, and why."""
    if seen.nodes is None:
        known = [current.node] if current is not None and current.node is not None else []
        return known, "only the current runtime's node is counted"
    wanted = dict(profile.node_selector)
    scheduling = _dict(_dict(seen.runtime_class).get("scheduling"))
    wanted |= {key: str(value) for key, value in _dict(scheduling.get("nodeSelector")).items()}
    tolerations = _items(scheduling.get("tolerations"))
    names: list[str] = []
    for node in seen.nodes:
        labels = _dict(_dict(node.get("metadata")).get("labels"))
        spec = _dict(node.get("spec"))
        if (
            any(labels.get(key) != value for key, value in wanted.items())
            or spec.get("unschedulable") is True
            or not _condition(node.get("status"), "Ready")
            or any(
                taint.get("effect") in ("NoSchedule", "NoExecute")
                and not any(_tolerates(toleration, taint) for toleration in tolerations)
                for taint in _items(spec.get("taints"))
            )
        ):
            continue
        names.append(_name(node))
    return sorted(names), None


def longhorn_fits(
    node: Mapping[str, object] | None,
    size: int,
    percent: tuple[int, int],
    freed: frozenset[str] = frozenset(),
) -> tuple[int, int] | None:
    """How many more volumes of ``size`` bytes, one replica each, Longhorn can place on
    ``node``, and the bytes it can still schedule there, as its replica scheduler decides: on
    a schedulable disk of a Ready, schedulable node, while the disk's available storage is
    over the minimal available percentage of its maximum and its scheduled storage plus the
    new volumes stays within its maximum, less its reserved storage, times the
    over-provisioning percentage. ``freed`` names volumes just deleted, whose replicas count
    until Longhorn removes them. None when ``node`` is not one of Longhorn's."""
    if node is None:
        return None
    spec, status = _dict(node.get("spec")), _dict(node.get("status"))
    if (
        spec.get("allowScheduling") is not True
        or spec.get("evictionRequested") is True
        or not (_condition(status, "Ready") and _condition(status, "Schedulable"))
    ):
        return 0, 0
    over, minimal = percent
    states = _dict(status.get("diskStatus"))
    fits = schedulable = 0
    for name, value in _dict(spec.get("disks")).items():
        disk, state = _dict(value), _dict(states.get(name))
        if (
            disk.get("allowScheduling") is not True
            or disk.get("evictionRequested") is True
            or not _condition(state, "Schedulable")
        ):
            continue
        maximum, available, scheduled = (
            _int(state.get(key))
            for key in ("storageMaximum", "storageAvailable", "storageScheduled")
        )
        if (
            not maximum
            or not available
            or scheduled is None
            or available * 100 <= maximum * minimal
        ):
            continue
        replicas = _dict(state.get("scheduledReplica"))
        scheduled -= sum(
            _int(replicas[replica]) or 0
            for replica in replicas
            if replica.rpartition("-r-")[0] in freed
        )
        free = (maximum - (_int(disk.get("storageReserved")) or 0)) * over // 100 - scheduled
        if free > 0:
            schedulable += free
            fits += free // size
    return fits, schedulable


def replica_nodes(nodes: Sequence[Mapping[str, object]]) -> dict[str, set[str]]:
    """The nodes each Longhorn volume has a replica on (a replica is ``<volume>-r-<id>``)."""
    found: dict[str, set[str]] = {}
    for node in nodes:
        for state in _dict(_dict(node.get("status")).get("diskStatus")).values():
            for replica in _dict(_dict(state).get("scheduledReplica")):
                volume, separator, _ = replica.rpartition("-r-")
                if separator:
                    found.setdefault(volume, set()).add(_name(node))
    return found


def denial(volume: str, policy: str) -> str:
    """What the API server answers, whole, when admission policy ``policy``, through its
    binding of the same name (the bundle's), refuses an update of PV ``volume``: Kubernetes'
    ``Forbidden`` around the policy's own message."""
    return (
        f'persistentvolumes "{volume}" is forbidden: ValidatingAdmissionPolicy'
        f" '{policy}' with binding '{policy}' denied request: {RUNTIME_VOLUME_POLICY_MESSAGE}"
    )


def own_volume(seen: Look, settings: ManagerVolumes) -> tuple[str, str] | None:
    """The manager's own data volume, Bound to its claim (``manager_claim``), and its
    reclaim policy; None unless exactly one PV is."""
    mine: list[tuple[str, object]] = []
    for name, pv in seen.pvs.items():
        spec = _dict(pv.get("spec"))
        claim = _dict(spec.get("claimRef"))
        if (
            _dict(pv.get("status")).get("phase") == "Bound"
            and claim.get("namespace") == settings.manager_namespace
            and claim.get("name") == settings.manager_claim
        ):
            mine.append((name, spec.get("persistentVolumeReclaimPolicy")))
    if len(mine) != 1:
        return None
    volume, reclaim = mine[0]
    return (volume, reclaim) if isinstance(reclaim, str) and reclaim else None


def unchanged(volume: str, reclaim: str) -> Change:
    """A patch of PV ``volume`` that changes nothing: its reclaim policy, tested to be
    ``reclaim`` and replaced by it. Made for real, by an API server that ignored its dry
    run, it leaves the volume as it was."""
    patch = [
        {"op": "test", "path": "/spec/persistentVolumeReclaimPolicy", "value": reclaim},
        {"op": "replace", "path": "/spec/persistentVolumeReclaimPolicy", "value": reclaim},
    ]
    return Change("PATCH", PV_PATH + volume, json.dumps(patch, separators=(",", ":")).encode())


def guarded(api: Cluster, own: tuple[str, str] | None, settings: ManagerVolumes) -> str | None:
    """Why the admission policy is not known to be in force, if it is not. A dry run of a
    patch that changes nothing (``unchanged``) on the manager's own data volume (``own``,
    ``own_volume``) must be refused by this instance's policy: HTTP 422 with the API
    server's message whole, naming the policy and its binding (``denial``); a refusal by
    any other, or cut short, is not its. That volume is always Bound and never a runtime
    volume, so the policy refuses every update of it, with or without a runtime; and should
    the API server make the dry run for real, nothing changes. Admitted, the API server has
    no such policy (older than 1.30, or its binding gone) and the manager's PV patch right
    reaches every PV in the cluster; refused otherwise, or not answered, the policy is not
    confirmed. Either way nothing is deleted."""
    if own is None:
        return (
            "the admission policy cannot be checked: no one PV is Bound to the manager's own"
            f" claim {settings.manager_namespace}/{settings.manager_claim}"
        )
    volume, reclaim = own
    status, said = api.dry_run(unchanged(volume, reclaim))
    if status == 422 and said == denial(volume, settings.admission_policy):
        return None
    if 200 <= status < 300:
        return (
            "the admission policy is not in force: a dry run of a patch that changes nothing"
            f" on the manager's own volume {volume} was admitted"
        )
    shown = " ".join(said.split())[:300]
    return (
        "the admission policy is not confirmed: the dry run on the manager's own volume"
        f" {volume} answered HTTP {status}" + (f": {shown}" if shown else "")
    )


def needs_room(report: VolumeReport) -> bool:
    """Whether a create should have the retention run first: a node the runtime may land on
    has no room for one more runtime volume, or room is not known everywhere and old
    runtime volumes are left that the retention deletes."""
    if short(report):
        return True
    unknown = not report.rooms or any(room.fits is None for room in report.rooms)
    return unknown and bool(report.pending)


def short(report: VolumeReport) -> list[NodeRoom]:
    """The nodes the runtime may land on that have no room for one more runtime volume."""
    return [room for room in report.rooms if room.fits is not None and room.fits < 1]


def refusal(report: VolumeReport, action: str) -> str:
    """Why a create is refused, and what to do, before what holds the room: the operator's
    receipt keeps 512 characters."""
    rooms = "; ".join(
        f"node {room.node} can schedule {gib(room.schedulable)} more"
        f" ({room.previous} previous runtime volume(s) there, kept: "
        + (", ".join(line.volume for line in report.kept if line.node == room.node) or "none")
        + ")"
        for room in short(report)
    )
    return (
        f"no room for a new runtime volume of {gib(report.size)} where the runtime may land; free "
        f"space there (sandbox-science-kubernetes cleanup deletes leftover volumes by name) or "
        f"keep the runtime off that node, then request {action} again: {rooms}"
    )


def connector_claims(seen: Look) -> tuple[str, ...]:
    """The workspace claims of connector sandboxes a look found, which none should have."""
    return tuple(
        sorted(name for claim in seen.claims if CONNECTOR_CLAIM.fullmatch(name := _name(claim)))
    )[:MAX_RUNTIMES]


def attention(report: VolumeReport) -> str | None:
    """What of a report needs the operator's attention, for the ``volumes`` note."""
    said: list[str] = []
    if report.connector_claims:
        said.append(
            "error: OpenShell gave connector sandboxes workspace claims of their own, which "
            "a connector must never get (each mounts its anchor claim instead): "
            + ", ".join(report.connector_claims)
        )
    if report.error is not None:
        said.append(f"the runtime's volumes could not be looked at: {report.error}")
    if report.blocked is not None and report.pending:
        said.append(f"{len(report.pending)} old runtime volume(s) left: {report.blocked}")
    if report.waiting is not None:
        said.append(f"the old runtime volumes are not all decided: {report.waiting}")
    said.extend(
        f"node {room.node} has room for only {room.fits} more runtime volume(s)"
        f" ({gib(room.schedulable)} schedulable, {room.previous} previous runtime volume(s))"
        for room in report.rooms
        if room.fits is not None and room.fits < LOW_ROOM
    )
    return "; ".join(said) if said else None


class RuntimeVolumes:
    """One manager's runtime volumes, over its PVC's records and the Kubernetes API."""

    def __init__(
        self,
        settings: ManagerVolumes,
        profile: KubernetesProfile,
        root: Path,
        history: RuntimeHistory,
        api: Cluster,
        *,
        by: str,
        clock: Clock = SYSTEM_CLOCK,
        say: Callable[[str], None] = print,
    ) -> None:
        self.settings, self.profile, self.history, self.api = settings, profile, history, api
        self.journal = VolumeJournal(root / "volume-journal.json")
        self.path = root / "volumes.json"
        self.by, self.clock, self.say = by, clock, say

    def report(self) -> VolumeReport | None:
        """The last look's report; None before the first, or for one that no longer reads."""
        try:
            data = read_bounded(self.path, 1024 * 1024)
            return None if data is None else VolumeReport.model_validate_json(data)
        except (LauncherError, ValueError):
            return None

    def due(self, current: Owned) -> bool:
        """Whether the old runtime volumes are still to be deleted since ``current``'s create."""
        report = self.report()
        return report is None or report.retained != current.name

    def run(
        self, current: Owned | None, *, delete: bool, blocked: str | None = None
    ) -> VolumeReport:
        """One look: settle the journal, find the previous runtime volumes, with ``delete``
        delete the older ones unless ``blocked`` says why not, and count room. The report is
        saved and logged; a failure of the cluster or of the look is its error."""
        now = self.clock.now()
        api = _Bounded(self.api, self.clock.monotonic() + PASS_BOUND, self.clock)
        earlier = self.report()
        retained = earlier.retained if earlier is not None else None
        confirmed = earlier.confirmed if earlier is not None else None
        try:
            seen = look(api, self.settings, self.profile, now)
            self.settle(seen, now)
            report = self._decide(api, seen, current, delete, blocked, now, confirmed)
        except (LauncherError, OperationError, ValueError, TypeError, RecursionError) as exc:
            # Whatever the cluster or a record holds, a look that cannot decide fails alone.
            report = VolumeReport(at=now, error=error_text(exc)[:512], confirmed=confirmed)
        if (
            delete
            and current is not None
            and report.error is None
            and report.blocked is None
            and report.waiting is None
        ):
            retained = current.name
        report = report.model_copy(update={"retained": retained})
        write_private(self.path, report.model_dump_json() + "\n")
        self._log(report, earlier, delete)
        return report

    def settle(self, seen: Look, now: datetime) -> None:
        """End each intent a crash left open: done if its volume is gone or its reclaim policy
        is Delete (its change went through), else failed, the volume left as it was for the
        rules to decide again."""
        for entry in self.journal.open():
            pv = seen.pvs.get(entry.volume)
            reclaim = _dict(_dict(pv).get("spec")).get("persistentVolumeReclaimPolicy")
            went = pv is None or reclaim == "Delete"
            why = (
                ("its volume is gone" if pv is None else "its reclaim policy is Delete")
                if went
                else "it was interrupted before its change; the volume is left as it was"
            )
            self.journal.add(
                VolumeEntry.model_validate(
                    entry.model_dump()
                    | {"at": now, "by": self.by, "phase": "done" if went else "failed", "why": why}
                )
            )
            self.say(f"runtime volume {entry.volume}: an interrupted deletion settled: {why}")

    def _decide(
        self,
        api: Cluster,
        seen: Look,
        current: Owned | None,
        delete: bool,
        blocked: str | None,
        now: datetime,
        confirmed: datetime | None,
    ) -> VolumeReport:
        workspace = self.settings.openshell_workspace
        found = current_volume(seen, current.name, workspace) if current is not None else None
        history = self.history.start(current)
        if current is not None and found is None:
            blocked = blocked or (
                f"the current runtime's volume is not found: no Bound claim of {current.name}"
                f" in {self.settings.namespace}"
            )
        if current is not None and found is not None:
            self.history.observed(current.name, found.claim, found.volume, found.node)
            history = self.history.start(current)
        rows = runtime_rows(seen, history, current.name if current is not None else None, workspace)
        decided = plan(rows, self.settings.keep)
        previous = {entry.name for entry in history.runtimes} - {current.name if current else ""}
        claimed = sorted(
            sandbox
            for claim in seen.claims
            if ours(_name(claim), workspace)
            and (sandbox := claim_sandbox(_name(claim))) in previous
        )
        waiting = f"the claims of {', '.join(claimed)} still exist" if claimed else None
        deleted: list[VolumeRow] = []
        pending: list[VolumeRow] = list(decided.delete)
        error: str | None = None
        if delete and blocked is None:
            own = own_volume(seen, self.settings)
            blocked = guarded(api, own, self.settings)
            confirmed = now if blocked is None else None
            if blocked is None and own is not None:
                self.say(
                    f"runtime volumes: the admission policy {self.settings.admission_policy} is"
                    " in force: it refused, in its own words, a dry run of a patch that changes"
                    f" nothing on the manager's own volume {own[0]}"
                )
        if delete and blocked is None:
            pending = []
            for row in decided.delete:
                if error is None:
                    try:
                        self._delete(api, row, now)
                    except (LauncherError, OperationError) as exc:
                        error = f"deleting {row.volume} failed: {error_text(exc)}"[:512]
                    else:
                        deleted.append(row)
                        continue
                pending.append(row)
        located = replica_nodes(seen.longhorn) if seen.longhorn is not None else {}
        nodes = {entry.name: entry.node for entry in history.runtimes}

        def node_of(row: VolumeRow) -> str | None:
            on = located.get(row.volume)
            if on:
                return sorted(on)[0]
            return nodes.get(claim_sandbox(row.claim or "") or "")

        # The configured size, else the current runtime volume's, else a previous one's.
        sizes = (
            quantity(self.settings.size),
            found.size if found is not None else None,
            *(quantity(row.size) for row in rows),
        )
        size = next((bytes_ for bytes_ in sizes if bytes_), None)
        rooms, room = self._rooms(seen, found, rows, deleted, node_of, size)

        def lines(selected: Sequence[tuple[VolumeRow, str]]) -> tuple[VolumeLine, ...]:
            return tuple(
                VolumeLine(
                    volume=row.volume,
                    claim=row.claim,
                    size=row.size[:64],
                    created=row.created,
                    node=node_of(row),
                    why=why[:512],
                )
                for row, why in selected
            )

        older = f"older than the {self.settings.keep} kept"
        return VolumeReport(
            at=now,
            connector_claims=connector_claims(seen),
            current=found.volume if found is not None else None,
            size=size,
            deleted=lines([(row, f"a previous runtime volume {older}") for row in deleted]),
            kept=lines(decided.keep),
            pending=lines([(row, f"a previous runtime volume {older}") for row in pending]),
            rooms=rooms,
            room=room,
            blocked=blocked if delete else None,
            waiting=waiting[:512] if waiting is not None else None,
            error=error,
            confirmed=confirmed,
        )

    def _rooms(
        self,
        seen: Look,
        found: Current | None,
        rows: Sequence[VolumeRow],
        deleted: Sequence[VolumeRow],
        node_of: Callable[[VolumeRow], str | None],
        size: int | None,
    ) -> tuple[tuple[NodeRoom, ...], str | None]:
        names, unplaced = targets(seen, self.profile, found)
        gone = frozenset(row.volume for row in deleted)
        problems = list(seen.problems)
        if unplaced is not None:
            problems.append(unplaced)
        if self.settings.longhorn_namespace is None:
            problems.append("Longhorn is not read (no longhorn_namespace)")
        elif seen.longhorn is not None and size is None:
            problems.append("a runtime volume's size is not known")
        if not names:
            problems.append("no node matches the runtime's placement")
        longhorn = {_name(node): node for node in seen.longhorn or ()}
        rooms: list[NodeRoom] = []
        for name in names:
            counted = (
                longhorn_fits(longhorn.get(name), size, seen.percent, gone)
                if seen.longhorn is not None and size
                else None
            )
            if counted is None and seen.longhorn is not None and size:
                problems.append(f"Longhorn has no node {name}")
            rooms.append(
                NodeRoom(
                    node=name,
                    fits=counted[0] if counted is not None else None,
                    schedulable=counted[1] if counted is not None else None,
                    previous=sum(
                        1 for row in rows if row.volume not in gone and node_of(row) == name
                    ),
                )
            )
        return tuple(rooms), "; ".join(problems)[:512] or None

    def _delete(self, api: Cluster, row: VolumeRow, now: datetime) -> None:
        """Journal the intent, make the changes, journal done; a failed change is journaled
        failed and raised."""
        intent = VolumeEntry(
            at=now,
            by=self.by,
            phase="intent",
            volume=row.volume,
            claim=row.claim,
            claim_uid=row.claim_uid,
            sandbox=claim_sandbox(row.claim or ""),
            size=row.size[:64],
            why=f"a previous runtime volume older than the {self.settings.keep} kept",
        )
        self.journal.add(intent)
        try:
            for change in volume_changes(row, self.settings.namespace):
                api.send(change)
        except (LauncherError, OperationError) as exc:
            self.journal.add(
                intent.model_copy(
                    update={"at": self.clock.now(), "phase": "failed", "why": error_text(exc)[:512]}
                )
            )
            raise
        self.journal.add(intent.model_copy(update={"at": self.clock.now(), "phase": "done"}))

    def _log(self, report: VolumeReport, earlier: VolumeReport | None, delete: bool) -> None:
        """The report's lines in the manager's log: a deleting look's every deletion and
        what it kept and why, and room when it changed since the last look."""
        if report.error is not None:
            self.say(f"runtime volumes: the look failed: {report.error}")
        if report.connector_claims:
            self.say(
                "error: connector sandboxes have workspace claims of OpenShell's own: "
                + ", ".join(report.connector_claims)
            )
        if delete and report.error is None:
            self.say(
                f"runtime volumes: {len(report.deleted)} deleted, {len(report.kept)} kept,"
                f" {len(report.pending)} left; the current one is {report.current or 'none'}"
            )
        for line in report.deleted:
            self.say(
                f"runtime volumes: deleted {line.volume} ({line.claim}, {line.size}): {line.why}"
            )
        if delete:
            for line in report.kept:
                self.say(f"runtime volumes: kept {line.volume} ({line.claim}): {line.why}")
        if report.blocked is not None and report.pending:
            left = ", ".join(line.volume for line in report.pending)
            self.say(f"runtime volumes: left {left}: {report.blocked}")
        if earlier is None or (report.rooms, report.room) != (earlier.rooms, earlier.room):
            for room in report.rooms:
                fits = "unknown" if room.fits is None else str(room.fits)
                self.say(
                    f"runtime volumes: room on node {room.node}: {fits} more of"
                    f" {gib(report.size)} ({gib(room.schedulable)} schedulable,"
                    f" {room.previous} previous runtime volume(s))"
                )
            if report.room is not None:
                self.say(f"runtime volumes: room is not fully known: {report.room}")
