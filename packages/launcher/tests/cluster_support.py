# SPDX-License-Identifier: MIT
"""A stand-in for the Kubernetes API in the runtime manager's volume tests (``Cluster``).

``FakeCluster`` holds the sandbox namespace's PVs, claims, Pods, Jobs and Sandboxes, the
cluster's nodes and the Kata RuntimeClass, and Longhorn's nodes and settings, all in
memory, and takes the changes of a volume's deletion as the API server and Longhorn would:
a JSON patch's ``test`` operations are checked against the PV first, and a PV whose reclaim
policy becomes Delete goes with its Longhorn replica (unless ``provisioner`` is off). Every
change sent is in ``sent``; ``failing`` makes calls whose path contains a key fail, and
``crash_after`` ends a change once it is made.

With ``follow`` naming the fake OpenShell CLI's state file, the cluster follows the
gateway's sandboxes as OpenShell's Kubernetes driver would: each runtime sandbox gets a
Sandbox, a Bound workspace claim and its PV on ``node``, and once the sandbox is gone its
claim and Sandbox go and its PV is Released.

Its admission (``admits``, while ``policy`` is on) is the bundle's admission policy on the
manager's update of a PV, clause for clause, so a change the policy refuses is refused here
too: as a dry run (``dry_run``, which changes nothing and answers 422 with the policy's
refusal in the API server's own words, ``denial``) or for real (``send``, which raises).
With ``policy`` off the API server has no such policy, as one older than 1.30 or one whose
binding was deleted; with ``dry_run_ignored`` it makes an admitted dry run's change for real.
PV names are the provisioner's (``pvc-<UUID>``), and the policy has the bundle's name for the
test instance (``POLICY``), so a refusal is as long as a real one. The manager's own data
volume (``OWN_CLAIM``) is there, Bound, from the start; ``left`` leaves it out.
"""

from __future__ import annotations

import copy
import json
import re
import secrets
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sandbox_science.launcher.kubernetes_operations import PV_PATH, Change
from sandbox_science.launcher.runtime_manager.cluster import ClusterError

NAMESPACE = "research-runtimes"
LONGHORN = "longhorn-system"
WORKSPACE = "default"
GIB = 1024**3
SIZE = 20 * GIB
BASE = f"/apis/longhorn.io/v1beta2/namespaces/{LONGHORN}"
POLICY = "research-test.research.runtime-volumes"
"""The bundle's name of the test instance's admission policy and of its binding."""
OWN_NAMESPACE, OWN_CLAIM = "research-test", "research-runtime-manager-data"
"""The manager's own data claim, as the bundle names it for the test instance."""
POLICY_MESSAGE = (
    "the runtime manager may only set a Released runtime workspace volume's reclaim policy "
    "to Delete, changing nothing else"
)
"""What the bundle's admission policy says when it refuses the manager's update of a PV."""
KEEP = "sandbox-science.io/keep"
UNCHANGED = (
    ("metadata", "labels"),
    ("metadata", "annotations"),
    ("metadata", "finalizers"),
    ("metadata", "ownerReferences"),
    ("spec", "accessModes"),
    ("spec", "storageClassName"),
    ("spec", "mountOptions"),
    ("spec", "nodeAffinity"),
    ("spec", "csi"),
    ("spec", "volumeAttributesClassName"),
    ("spec", "claimRef"),
    ("spec", "capacity"),
)
"""The fields the policy keeps as they were, absent included."""


def denial(volume: str, policy: str = POLICY) -> str:
    """The API server's message when the policy refuses the manager's update of ``volume``."""
    return (
        f"persistentvolumes \"{volume}\" is forbidden: ValidatingAdmissionPolicy '{policy}' "
        f"with binding '{policy}' denied request: {POLICY_MESSAGE}"
    )


def admits(old: dict[str, Any], new: dict[str, Any], workspace: str | None) -> bool:
    """The bundle's admission policy on the manager's update of a PV, as its rule reads."""
    claim = old["spec"].get("claimRef")
    pattern = (
        rf"^workspace-{workspace}--ss-orch-[0-9a-f]{{10}}$"
        if workspace is not None
        else r"^workspace-[a-z0-9]([-a-z0-9]*[a-z0-9])?--ss-orch-[0-9a-f]{10}$"
    )
    return (
        old["status"].get("phase") == "Released"
        and claim is not None
        and new["spec"].get("claimRef") is not None
        and claim.get("namespace") == NAMESPACE
        and re.fullmatch(pattern, str(claim.get("name", ""))) is not None
        and old["spec"].get("persistentVolumeReclaimPolicy") == "Retain"
        and new["spec"].get("persistentVolumeReclaimPolicy") == "Delete"
        and KEEP not in old["metadata"].get("annotations", {})
        and all(
            new.get(part, {}).get(field) == old.get(part, {}).get(field)
            for part, field in UNCHANGED
        )
    )


def patched(document: dict[str, Any], body: bytes) -> dict[str, Any] | str:
    """``document`` with a JSON patch applied, or why the API server rejects the patch."""
    result = copy.deepcopy(document)
    for operation in json.loads(body):
        *parents, last = (
            part.replace("~1", "/").replace("~0", "~") for part in operation["path"].split("/")[1:]
        )
        holder: Any = result
        for part in parents:
            holder = holder[int(part)] if isinstance(holder, list) else holder.setdefault(part, {})
        key: Any = int(last) if isinstance(holder, list) and last != "-" else last
        if operation["op"] == "test":
            found = holder[key] if isinstance(holder, list) else holder.get(key)
            if found != operation["value"]:
                return "the server rejected our request due to an error in our request"
        elif operation["op"] == "remove":
            del holder[key]
        elif isinstance(holder, list) and key == "-":
            holder.append(operation["value"])
        else:
            holder[key] = operation["value"]
    return result


def claim_of(sandbox: str, workspace: str = WORKSPACE) -> str:
    """OpenShell's workspace claim of ``sandbox``."""
    return f"workspace-{workspace}--{sandbox}"


def stamp(day: int, hour: int = 0) -> str:
    return datetime(2026, 11, day, hour, tzinfo=UTC).isoformat().replace("+00:00", "Z")


def node(name: str, *, arch: str = "amd64", ready: bool = True, **spec: Any) -> dict[str, Any]:
    """A Kubernetes node; ``spec`` adds ``unschedulable`` or ``taints``."""
    return {
        "metadata": {"name": name, "labels": {"kubernetes.io/arch": arch}},
        "spec": spec,
        "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False"}]},
    }


def longhorn_node(
    name: str, *, maximum: int = 200 * GIB, scheduled: int = 0, available: int | None = None
) -> dict[str, Any]:
    """A Longhorn node with one schedulable disk."""
    return {
        "metadata": {"name": name},
        "spec": {
            "allowScheduling": True,
            "disks": {"disk-1": {"allowScheduling": True, "storageReserved": 0}},
        },
        "status": {
            "conditions": [
                {"type": "Ready", "status": "True"},
                {"type": "Schedulable", "status": "True"},
            ],
            "diskStatus": {
                "disk-1": {
                    "storageMaximum": maximum,
                    "storageAvailable": maximum if available is None else available,
                    "storageScheduled": scheduled,
                    "scheduledReplica": {},
                    "conditions": [{"type": "Schedulable", "status": "True"}],
                }
            },
        },
    }


class FakeCluster:
    """The cluster the manager's ``KubernetesApi`` would reach; see the module's docstring."""

    def __init__(self, *, follow: Path | None = None, node_name: str = "node-a") -> None:
        self.pvs: dict[str, dict[str, Any]] = {}
        self.claims: dict[str, dict[str, Any]] = {}
        self.pods: list[dict[str, Any]] = []
        self.jobs: list[dict[str, Any]] = []
        self.sandboxes: dict[str, dict[str, Any]] = {}
        self.nodes: list[dict[str, Any]] | None = [node(node_name)]
        self.runtime_class: dict[str, Any] | None = {
            "metadata": {"name": "kata"},
            "handler": "kata",
        }
        self.longhorn: dict[str, dict[str, Any]] | None = {node_name: longhorn_node(node_name)}
        self.settings: dict[str, str] = {}
        self.sent: list[Change] = []
        self.calls: list[str] = []
        self.failing: dict[str, BaseException] = {}
        self.crash_after: BaseException | None = None
        """Raised once a change is made, as the manager's process ending right after it."""
        self.policy = True
        """The bundle's admission policy is in force (``admits``)."""
        self.workspace: str | None = None
        """The OpenShell workspace the policy pins, if it pins one."""
        self.dry_runs: list[Change] = []
        self.dry_run_answer: tuple[int, str] | None = None
        """What every dry run answers instead, when set."""
        self.dry_run_ignored = False
        """An admitted dry run is made for real, as by an API server that ignores dryRun."""
        self.policy_name = POLICY
        self.own = self._own_volume()
        """The manager's own data volume: Bound, in the bundle's namespace."""
        self.provisioner = True
        self.follow, self.node_name = follow, node_name
        self.followed: dict[str, str] = {}
        """The sandboxes followed from the fake CLI, each with its PV."""
        self.sandboxes_at_send: list[set[str]] = []
        """The fake CLI's sandboxes when each change was sent."""

    # What the tests set up

    def volume(
        self,
        sandbox: str,
        *,
        created: str = stamp(1),
        phase: str = "Released",
        on: str | None = "node-a",
        workspace: str = WORKSPACE,
        size: int = SIZE,
        claimed: bool = False,
        **annotations: str,
    ) -> str:
        """A workspace PV of ``sandbox``, Released by default; with ``claimed``, Bound to
        its claim, which exists. Its Longhorn replica is on node ``on``. Its name."""
        name = "pvc-" + str(uuid.uuid4())
        claim = claim_of(sandbox, workspace)
        uid = "uid-" + secrets.token_hex(4)
        self.pvs[name] = {
            "metadata": {"name": name, "creationTimestamp": created, "annotations": annotations},
            "spec": {
                "claimRef": {"namespace": NAMESPACE, "name": claim, "uid": uid},
                "capacity": {"storage": f"{size // GIB}Gi"},
                "persistentVolumeReclaimPolicy": "Retain",
                "storageClassName": "research-workspace",
            },
            "status": {"phase": "Bound" if claimed else phase},
        }
        if claimed:
            self.claims[claim] = {
                "metadata": {
                    "name": claim,
                    "uid": uid,
                    "annotations": {"volume.kubernetes.io/selected-node": on or ""},
                    "ownerReferences": [{"kind": "Sandbox", "name": f"{workspace}--{sandbox}"}],
                },
                "spec": {"volumeName": name},
                "status": {"phase": "Bound"},
            }
            self.sandboxes[sandbox] = {"metadata": {"name": f"{workspace}--{sandbox}"}}
        if on is not None and self.longhorn is not None and on in self.longhorn:
            disk = self.longhorn[on]["status"]["diskStatus"]["disk-1"]
            disk["scheduledReplica"][f"{name}-r-{secrets.token_hex(4)}"] = size
            disk["storageScheduled"] += size
        return name

    def release(self, sandbox: str, workspace: str = WORKSPACE) -> None:
        """As OpenShell's deletion of ``sandbox``: its Sandbox and claim go, its PV is Released."""
        claim = self.claims.pop(claim_of(sandbox, workspace), None)
        self.sandboxes.pop(sandbox, None)
        if claim is not None:
            self.pvs[claim["spec"]["volumeName"]]["status"]["phase"] = "Released"

    def left(self) -> set[str]:
        """The PVs that still exist, but the manager's own."""
        return set(self.pvs) - {self.own}

    def _own_volume(self) -> str:
        name = "pvc-" + str(uuid.uuid4())
        self.pvs[name] = {
            "metadata": {"name": name, "creationTimestamp": stamp(1), "annotations": {}},
            "spec": {
                "claimRef": {"namespace": OWN_NAMESPACE, "name": OWN_CLAIM, "uid": "uid-own"},
                "capacity": {"storage": "1Gi"},
                "persistentVolumeReclaimPolicy": "Retain",
                "storageClassName": "research-retain",
            },
            "status": {"phase": "Bound"},
        }
        return name

    def patched(self) -> list[str]:
        return [
            change.path.removeprefix(PV_PATH) for change in self.sent if change.method == "PATCH"
        ]

    # The fake CLI's sandboxes, as OpenShell's driver keeps them

    def _sync(self) -> None:
        if self.follow is None:
            return
        state = json.loads(self.follow.read_text()) if self.follow.exists() else {"sandboxes": {}}
        present = set(state["sandboxes"])
        for name in sorted(present - set(self.followed)):
            self.followed[name] = self.volume(
                name, claimed=True, on=self.node_name, created=datetime.now(UTC).isoformat()
            )
        for name in set(self.followed) - present:
            if claim_of(name) in self.claims:
                self.release(name)

    # The Cluster protocol

    def _check(self, path: str) -> None:
        self.calls.append(path)
        for key, error in self.failing.items():
            if key in path:
                raise error

    def get(self, path: str) -> dict[str, object] | None:
        self._check(path)
        self._sync()
        if path == "/apis/node.k8s.io/v1/runtimeclasses/kata":
            return self.runtime_class
        if path.startswith(f"{BASE}/settings/"):
            name = path.rsplit("/", 1)[1]
            return {"value": self.settings[name]} if name in self.settings else None
        raise ClusterError(f"the fake cluster serves no {path}")

    def items(self, path: str) -> list[dict[str, object]]:
        self._check(path)
        self._sync()
        lists: dict[str, list[dict[str, Any]] | None] = {
            "/api/v1/persistentvolumes": list(self.pvs.values()),
            f"/api/v1/namespaces/{NAMESPACE}/persistentvolumeclaims": list(self.claims.values()),
            f"/api/v1/namespaces/{NAMESPACE}/pods": self.pods,
            f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs": self.jobs,
            f"/apis/agents.x-k8s.io/v1alpha1/namespaces/{NAMESPACE}/sandboxes": list(
                self.sandboxes.values()
            ),
            "/api/v1/nodes": self.nodes,
            f"{BASE}/nodes": list(self.longhorn.values()) if self.longhorn is not None else None,
        }
        found = lists.get(path)
        if found is None:
            raise ClusterError(f"GET {path} answered HTTP 403: forbidden")
        return json.loads(json.dumps(found))

    def version(self, group: str) -> str | None:
        self._check(f"/apis/{group}")
        if group == "longhorn.io":
            return "v1beta2" if self.longhorn is not None else None
        return "v1alpha1" if group == "agents.x-k8s.io" else None

    def _admit(self, change: Change) -> tuple[int, str, dict[str, Any] | None]:
        """What the API server answers ``change``, and the PV it would make."""
        if change.method != "PATCH" or not change.path.startswith(PV_PATH):
            return 405, f"the fake cluster takes no {change.method} {change.path}", None
        pv = self.pvs.get(change.path.removeprefix(PV_PATH))
        if pv is None:
            return 404, "not found", None
        made = patched(pv, change.body)
        if isinstance(made, str):
            return 422, made, None
        if self.policy and not admits(pv, made, self.workspace):
            return 422, denial(change.path.removeprefix(PV_PATH), self.policy_name), None
        return 200, "", made

    def dry_run(self, change: Change) -> tuple[int, str]:
        self._check(change.path)
        self.dry_runs.append(change)
        if self.dry_run_answer is not None:
            return self.dry_run_answer
        status, said, made = self._admit(change)
        if made is not None and self.dry_run_ignored:
            self.pvs[change.path.removeprefix(PV_PATH)] = made
        return status, said

    def send(self, change: Change) -> None:
        self._check(change.path)
        self.sent.append(change)
        if self.follow is not None and self.follow.exists():
            self.sandboxes_at_send.append(set(json.loads(self.follow.read_text())["sandboxes"]))
        status, said, made = self._admit(change)
        if made is None:
            raise ClusterError(f"{change.method} {change.path} answered HTTP {status}: {said}")
        name = change.path.removeprefix(PV_PATH)
        self.pvs[name] = made
        if self.provisioner and made["spec"].get("persistentVolumeReclaimPolicy") == "Delete":
            self.free(name)
        if self.crash_after is not None:
            raise self.crash_after

    def free(self, name: str) -> None:
        """As the provisioner, once a PV's reclaim policy is Delete: the PV and its replica go."""
        self.pvs.pop(name, None)
        for longhorn in (self.longhorn or {}).values():
            disk = longhorn["status"]["diskStatus"]["disk-1"]
            for replica in [r for r in disk["scheduledReplica"] if r.startswith(name + "-r-")]:
                disk["storageScheduled"] -= disk["scheduledReplica"].pop(replica)
