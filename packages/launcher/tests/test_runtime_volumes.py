# SPDX-License-Identifier: MIT
"""The runtime manager's rules for its runtime's workspace volumes (``volumes``), against an
in-memory cluster (``cluster_support``): which volumes are the runtime's, which it keeps and
why, what it never deletes, the journal around each deletion, the room it counts, and the
Kubernetes API client it reaches the cluster with."""

from __future__ import annotations

import contextlib
import copy
import http.server
import json
import re
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from sandbox_science.contracts.workspace_checkpoint import CheckpointInventory
from sandbox_science.launcher.kubernetes_config import BundleConfig
from sandbox_science.launcher.kubernetes_operations import (
    Change,
    Operator,
    Survey,
    survey,
    volume_changes,
)
from sandbox_science.launcher.runtime_manager import operations
from sandbox_science.launcher.runtime_manager.cluster import Cluster, ClusterError, KubernetesApi
from sandbox_science.launcher.runtime_manager.manager import NAME
from sandbox_science.launcher.runtime_manager.records import (
    ManagerOwnership,
    RuntimeHistory,
    VolumeJournal,
)
from sandbox_science.launcher.runtime_manager.settings import ManagerVolumes, RuntimeManagerSettings
from sandbox_science.launcher.runtime_manager.volumes import (
    RUNTIME_SANDBOX,
    RuntimeVolumes,
    attention,
    longhorn_fits,
    needs_room,
    refusal,
    short,
)
from sandbox_science.launcher.runtime_owner import Owned
from sandbox_science.launcher.state import private_dir
from sandbox_science.policy.kubernetes import KubernetesProfile
from sandbox_science.testing import FakeClock

from .cluster_support import (
    GIB,
    NAMESPACE,
    OWN_CLAIM,
    OWN_NAMESPACE,
    POLICY,
    POLICY_MESSAGE,
    SIZE,
    WORKSPACE,
    FakeCluster,
    claim_of,
    denial,
    longhorn_node,
    node,
    stamp,
)
from .manager_support import KATA, localhost_tls, settings_document
from .test_kubernetes_bundle import values

PROFILE = KubernetesProfile.model_validate(KATA)
NOW = datetime(2026, 11, 28, 12, tzinfo=UTC)
LONGHORN_SETTINGS = (
    "storage-over-provisioning-percentage",
    "storage-minimal-available-percentage",
)
"""The two Longhorn settings the manager may read (the bundle's Role names them)."""
OWN = {
    "namespace": NAMESPACE,
    "admission_policy": POLICY,
    "manager_namespace": OWN_NAMESPACE,
    "manager_claim": OWN_CLAIM,
}
"""The volume settings every test here starts from, as the site writes them."""
LONG_VOLUME = "pvc-0b6e44a2-8c1f-4d7e-9a3b-5f2c71d8e4a0"
"""A PV named as its provisioner names one, whose refusal is as long as a real one."""
CURRENT = Owned("ss-orch-cccccccccc", "id-current")
"""The running runtime's sandbox in every test here."""


class Crash(BaseException):
    """The manager's process ending mid-step: nothing in it catches this."""


def runtime(letter: str) -> str:
    return "ss-orch-" + letter * 10


def surveyed(cluster: FakeCluster) -> Survey:
    """The operator's cleanup survey of the fake cluster, with no worker records."""
    nothing = CheckpointInventory(
        generated_at=NOW, keep=1, environments=(), checkpoints=(), holds=()
    )
    return survey(
        list(cluster.pvs.values()), list(cluster.claims.values()), [], [], nothing, NAMESPACE, NOW
    )


class Volumes:
    """A manager's state directory, its history and ``RuntimeVolumes`` over a fake cluster."""

    def __init__(
        self, tmp_path: Path, cluster: FakeCluster, root: Path | None = None, **settings: Any
    ) -> None:
        self.root = private_dir(root or tmp_path / "state")
        self.cluster, self.clock = cluster, FakeClock(NOW)
        self.history = RuntimeHistory(self.root / "runtimes.json", self.clock)
        self.said: list[str] = []
        self.settings = ManagerVolumes.model_validate(OWN | settings)

    def make(self, api: Cluster | None = None) -> RuntimeVolumes:
        """The manager's volumes, as a manager starting on this state directory makes them,
        over the fake cluster or ``api``."""
        return RuntimeVolumes(
            self.settings,
            PROFILE,
            self.root,
            self.history,
            self.cluster if api is None else api,
            by="runtime-manager test",
            clock=self.clock,
            say=self.said.append,
        )

    def recorded(self, *names: str) -> None:
        """The history as a manager that created ``names`` in turn, then ``CURRENT``, has it."""
        self.history.start(None)
        previous = None
        for name in (*names, CURRENT.name):
            owned = Owned(name, "id-" + name[-4:] if name != CURRENT.name else CURRENT.id)
            self.history.recorded(owned, previous)
            previous = owned

    def journal(self) -> list[tuple[str, str]]:
        return [
            (entry.volume, entry.phase)
            for entry in VolumeJournal(self.root / "volume-journal.json").entries()
        ]


def with_current(cluster: FakeCluster) -> str:
    """The running runtime's own Bound volume; its name."""
    return cluster.volume(CURRENT.name, claimed=True, created=stamp(27))


# Which volumes go and which stay


def test_after_a_replace_the_newest_previous_runtime_volume_is_kept_and_the_older_go(
    tmp_path: Path,
) -> None:
    cluster = FakeCluster()
    current = with_current(cluster)
    oldest = cluster.volume(runtime("a"), created=stamp(1))
    older = cluster.volume(runtime("b"), created=stamp(2))
    newest = cluster.volume(runtime("d"), created=stamp(3))
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"), runtime("b"), runtime("d"))
    report = volumes.make().run(CURRENT, delete=True)
    assert cluster.left() == {current, newest}
    assert sorted(cluster.patched()) == sorted([oldest, older])
    assert report.current == current
    assert [line.volume for line in report.kept] == [newest]
    assert report.kept[0].why == "the newest previous runtime volume"
    assert {line.volume for line in report.deleted} == {oldest, older}
    assert report.retained == CURRENT.name
    assert report.error is None
    assert report.blocked is None
    journal = volumes.journal()
    for volume in (oldest, older):
        assert journal.index((volume, "intent")) < journal.index((volume, "done"))
    assert any(f"deleted {oldest}" in line for line in volumes.said)
    assert any(f"kept {newest}" in line and "newest previous" in line for line in volumes.said)
    on_record = json.loads((volumes.root / "volumes.json").read_text())
    assert on_record["kept"][0]["volume"] == newest


def test_keep_zero_keeps_no_previous_runtime_volume(tmp_path: Path) -> None:
    cluster = FakeCluster()
    current = with_current(cluster)
    for letter, day in (("a", 1), ("b", 2), ("d", 3)):
        cluster.volume(runtime(letter), created=stamp(day))
    volumes = Volumes(tmp_path, cluster, keep=0)
    volumes.recorded(runtime("a"), runtime("b"), runtime("d"))
    report = volumes.make().run(CURRENT, delete=True)
    assert cluster.left() == {current}
    assert len(report.deleted) == 3
    assert not report.kept


def test_keep_two_keeps_the_two_newest(tmp_path: Path) -> None:
    cluster = FakeCluster()
    with_current(cluster)
    oldest = cluster.volume(runtime("a"), created=stamp(1))
    kept = {
        cluster.volume(runtime("b"), created=stamp(2)),
        cluster.volume(runtime("d"), created=stamp(3)),
    }
    volumes = Volumes(tmp_path, cluster, keep=2)
    volumes.recorded(runtime("a"), runtime("b"), runtime("d"))
    report = volumes.make().run(CURRENT, delete=True)
    assert cluster.patched() == [oldest]
    assert {line.volume for line in report.kept} == kept


def protect(cluster: FakeCluster, case: str, volume: str, sandbox: str) -> None:
    """Put the older previous runtime volume ``volume`` under one protection."""
    pv = cluster.pvs[volume]
    claim = claim_of(sandbox)
    if case == "a claim still names it":
        cluster.claims[claim] = {
            "metadata": {"name": claim, "uid": pv["spec"]["claimRef"]["uid"]},
            "spec": {"volumeName": volume},
            "status": {"phase": "Bound"},
        }
    elif case == "its Sandbox exists":
        cluster.sandboxes[sandbox] = {"metadata": {"name": f"{WORKSPACE}--{sandbox}"}}
    elif case == "a Pod mounts its claim":
        protect(cluster, "a claim still names it", volume, sandbox)
        cluster.pods.append(
            {
                "spec": {"volumes": [{"name": "w", "persistentVolumeClaim": {"claimName": claim}}]},
                "status": {"phase": "Running"},
            }
        )
    elif case == "a Job names its claim":
        protect(cluster, "a claim still names it", volume, sandbox)
        cluster.jobs.append(
            {
                "metadata": {"name": "someone-elses", "uid": "uid-job"},
                "spec": {
                    "template": {
                        "spec": {"volumes": [{"persistentVolumeClaim": {"claimName": claim}}]}
                    }
                },
            }
        )
    elif case == "it is marked to keep":
        pv["metadata"]["annotations"]["sandbox-science.io/keep"] = "an operator's recovery set"
    elif case == "it is not Released":
        # A claim still Bound to it whose Sandbox has gone: deletion under way, or stuck.
        pv["status"]["phase"] = "Bound"
        protect(cluster, "a claim still names it", volume, sandbox)
        owner = {"kind": "Sandbox", "name": f"{WORKSPACE}--{sandbox}"}
        cluster.claims[claim]["metadata"]["ownerReferences"] = [owner]
    elif case == "its claim carries no UID":
        del pv["spec"]["claimRef"]["uid"]


PROTECTIONS = {
    "a claim still names it": "still exists",
    "its Sandbox exists": "exists",
    # The manager reads no Pod or Job: one names a volume only through its claim, which
    # keeps the volume whatever names the claim.
    "a Pod mounts its claim": "still exists",
    "a Job names its claim": "still exists",
    "it is marked to keep": "marked to keep (an operator's recovery set)",
    "it is not Released": "not Released",
    "its claim carries no UID": "no UID",
}


@pytest.mark.parametrize("case", PROTECTIONS)
def test_a_protected_old_runtime_volume_is_refused(tmp_path: Path, case: str) -> None:
    cluster = FakeCluster()
    with_current(cluster)
    older = cluster.volume(runtime("a"), created=stamp(1))
    newest = cluster.volume(runtime("b"), created=stamp(2))
    protect(cluster, case, older, runtime("a"))
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"), runtime("b"))
    report = volumes.make().run(CURRENT, delete=True)
    assert cluster.sent == []
    assert older in cluster.left()
    assert newest in cluster.left()
    assert not report.deleted
    why = {line.volume: line.why for line in report.kept}
    assert PROTECTIONS[case] in why[older], why
    assert volumes.journal() == []


def test_volumes_that_are_not_the_runtimes_are_never_touched(tmp_path: Path) -> None:
    """A research environment's volume, a runtime-shaped one of no recorded sandbox made
    since the history began, one of another OpenShell workspace (another instance's) and
    one outside the sandbox namespace: none is a runtime volume of this manager's."""
    cluster = FakeCluster()
    with_current(cluster)
    research = cluster.volume("ss-0123456789abcdef", created=stamp(1))
    unrecorded = cluster.volume(runtime("e"), created=NOW.isoformat())
    other_instance = cluster.volume(runtime("f"), created=stamp(1), workspace="team-b")
    elsewhere = cluster.volume(runtime("a"), created=stamp(1))
    cluster.pvs[elsewhere]["spec"]["claimRef"]["namespace"] = "research"
    volumes = Volumes(tmp_path, cluster, keep=0, openshell_workspace=WORKSPACE)
    volumes.recorded(runtime("a"))
    report = volumes.make().run(CURRENT, delete=True)
    assert cluster.sent == []
    assert {research, unrecorded, other_instance, elsewhere} <= cluster.left()
    assert not report.deleted
    assert not report.kept


def test_a_connector_sandboxs_workspace_claim_is_an_error_and_never_touched(
    tmp_path: Path,
) -> None:
    """A connector sandbox mounts its anchor claim, so OpenShell gives it no workspace claim
    of its own (docs/specs/connector-sandboxes.md, CS-39): a look that finds one, of any
    workspace, flags it as an error in its report, its log and the status note, and leaves
    it as it is, being no runtime volume."""
    cluster = FakeCluster()
    with_current(cluster)
    stray = cluster.volume("ss-conn-0123456789", claimed=True, created=stamp(1))
    other = cluster.volume("ss-conn-abcdefabcd", claimed=True, workspace="team-b")
    volumes = Volumes(tmp_path, cluster, keep=0)
    volumes.recorded()
    report = volumes.make().run(CURRENT, delete=True)
    claims = (
        cluster.pvs[other]["spec"]["claimRef"]["name"],
        cluster.pvs[stray]["spec"]["claimRef"]["name"],
    )
    assert report.connector_claims == tuple(sorted(claims))
    assert {stray, other} <= cluster.left()
    assert cluster.sent == []
    said = attention(report)
    assert said is not None
    assert said.startswith("error: OpenShell gave connector sandboxes workspace claims")
    assert all(claim in said for claim in claims)
    assert any(line.startswith("error: connector sandboxes have") for line in volumes.said)
    # A runtime volume's claim and a research one's are no connector's.
    assert all("--ss-conn-" in claim for claim in report.connector_claims)


def test_the_current_runtimes_volume_and_the_kept_one_are_never_deleted(tmp_path: Path) -> None:
    cluster = FakeCluster()
    current = with_current(cluster)
    newest = cluster.volume(runtime("a"), created=stamp(2))
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"))
    for _ in range(3):
        volumes.make().run(CURRENT, delete=True)
    assert cluster.sent == []
    assert cluster.left() == {current, newest}


@pytest.mark.parametrize(
    ("blocked", "said"),
    [
        ("the runtime sandbox's creation outcome is unknown", "creation outcome is unknown"),
        (None, "the current runtime's volume is not found"),
    ],
)
def test_an_uncertain_record_blocks_the_retention(
    tmp_path: Path, blocked: str | None, said: str
) -> None:
    """The manager's record of its runtime is uncertain, or its current volume cannot be
    found: nothing is deleted, the volumes that would go are left and said so, and the
    retention stays due."""
    cluster = FakeCluster()
    if blocked is not None:
        with_current(cluster)
    older = cluster.volume(runtime("a"), created=stamp(1))
    newest = cluster.volume(runtime("b"), created=stamp(2))
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"), runtime("b"))
    made = volumes.make()
    report = made.run(CURRENT, delete=True, blocked=blocked)
    assert cluster.sent == []
    assert {older, newest} <= cluster.left()
    assert report.blocked is not None
    assert said in report.blocked
    assert [line.volume for line in report.pending] == [older]
    assert made.due(CURRENT)
    note = attention(report)
    assert note is not None
    assert "1 old runtime volume(s) left" in note


def test_a_look_that_does_not_delete_lists_what_the_retention_would_delete(tmp_path: Path) -> None:
    cluster = FakeCluster()
    with_current(cluster)
    older = cluster.volume(runtime("a"), created=stamp(1))
    cluster.volume(runtime("b"), created=stamp(2))
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"), runtime("b"))
    report = volumes.make().run(CURRENT, delete=False)
    assert cluster.sent == []
    assert [line.volume for line in report.pending] == [older]
    assert report.blocked is None
    assert report.retained is None


# Volumes left behind before the manager kept its history


def test_the_first_run_deletes_the_leftovers_of_before_the_history_on_another_node(
    tmp_path: Path,
) -> None:
    """Three old runtimes' volumes on node-b, left before this manager kept a history: the
    newest of them is the newest previous overall and stays; the others go. Research
    volumes there and another workspace's runtime-shaped one are left alone."""
    cluster = FakeCluster()
    cluster.longhorn = {name: longhorn_node(name) for name in ("node-a", "node-b")}
    cluster.nodes = [node("node-a"), node("node-b")]
    current = with_current(cluster)
    leftovers = [
        cluster.volume(runtime(letter), created=stamp(day), on="node-b")
        for letter, day in (("1", 1), ("2", 5), ("3", 9))
    ]
    research = cluster.volume("ss-0123456789abcdef", created=stamp(2), on="node-b")
    foreign = cluster.volume(runtime("4"), created=stamp(3), on="node-b", workspace="team-b")
    volumes = Volumes(tmp_path, cluster, openshell_workspace=WORKSPACE)
    volumes.history.start(CURRENT)  # a manager starting with the record made before
    report = volumes.make().run(CURRENT, delete=True)
    assert cluster.left() == {current, leftovers[2], research, foreign}
    assert [line.volume for line in report.kept] == [leftovers[2]]
    assert report.kept[0].node == "node-b"
    rooms = {room.node: room for room in report.rooms}
    assert rooms["node-b"].previous == 1
    assert rooms["node-a"].previous == 0
    # The next replace: the old current is now the newest previous; the leftover goes.
    cluster.release(CURRENT.name)
    replaced = Owned("ss-orch-dddddddddd", "id-new")
    volumes.history.recorded(replaced, CURRENT)
    new = cluster.volume(replaced.name, claimed=True, created=NOW.isoformat())
    volumes.make().run(replaced, delete=True)
    assert cluster.left() == {current, new, research, foreign}


def test_a_leftover_made_after_the_history_began_is_not_adopted(tmp_path: Path) -> None:
    cluster = FakeCluster()
    with_current(cluster)
    late = cluster.volume(runtime("9"), created=NOW.isoformat())
    volumes = Volumes(tmp_path, cluster, keep=0, openshell_workspace=WORKSPACE)
    volumes.history.start(CURRENT)
    volumes.make().run(CURRENT, delete=True)
    assert late in cluster.left()
    assert cluster.sent == []


# The journal around each deletion


@pytest.mark.parametrize("when", ["before its change", "after its change"])
def test_a_deletion_interrupted_between_intent_and_done_is_settled_at_the_next_look(
    tmp_path: Path, when: str
) -> None:
    cluster = FakeCluster()
    with_current(cluster)
    older = cluster.volume(runtime("a"), created=stamp(1))
    cluster.volume(runtime("b"), created=stamp(2))
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"), runtime("b"))
    if when == "before its change":
        cluster.failing["/api/v1/persistentvolumes/" + older] = Crash()
    else:
        cluster.crash_after = Crash()
    with pytest.raises(Crash):
        volumes.make().run(CURRENT, delete=True)
    assert volumes.journal() == [(older, "intent")]  # the process ended there
    cluster.failing.clear()
    cluster.crash_after = None
    report = volumes.make().run(CURRENT, delete=True)  # as a restarted manager
    journal = volumes.journal()
    if when == "after its change":
        assert journal == [(older, "intent"), (older, "done")]
        assert not report.deleted  # it had gone already
    else:
        assert journal == [(older, "intent"), (older, "failed"), (older, "intent"), (older, "done")]
        assert [line.volume for line in report.deleted] == [older]
    assert older not in cluster.left()
    assert any("an interrupted deletion settled" in line for line in volumes.said)


def test_a_refused_change_is_journaled_failed_and_stops_the_retention(tmp_path: Path) -> None:
    cluster = FakeCluster()
    with_current(cluster)
    first = cluster.volume(runtime("a"), created=stamp(1))
    second = cluster.volume(runtime("b"), created=stamp(2))
    cluster.volume(runtime("d"), created=stamp(3))
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"), runtime("b"), runtime("d"))
    cluster.failing[f"/api/v1/persistentvolumes/{second}"] = ClusterError("HTTP 403: forbidden")
    cluster.failing[f"/api/v1/persistentvolumes/{first}"] = ClusterError("HTTP 403: forbidden")
    made = volumes.make()
    report = made.run(CURRENT, delete=True)
    assert report.error is not None
    assert "403" in report.error
    assert len(report.pending) == 2
    assert not report.deleted
    assert {first, second} <= cluster.left()
    assert "intent" in [phase for _, phase in volumes.journal()]
    assert volumes.journal()[-1][1] == "failed"
    assert len([phase for _, phase in volumes.journal() if phase == "intent"]) == 1
    assert made.due(CURRENT)


def test_a_look_that_cannot_reach_the_cluster_is_an_error_and_deletes_nothing(
    tmp_path: Path,
) -> None:
    cluster = FakeCluster()
    with_current(cluster)
    cluster.volume(runtime("a"), created=stamp(1))
    cluster.failing["/api/v1/persistentvolumes"] = ClusterError("the Kubernetes API is unreachable")
    volumes = Volumes(tmp_path, cluster, keep=0)
    volumes.recorded(runtime("a"))
    report = volumes.make().run(CURRENT, delete=True)
    assert report.error is not None
    assert "unreachable" in report.error
    assert cluster.sent == []
    assert attention(report) is not None


# Room


def test_longhorn_room_is_counted_as_its_replica_scheduler_counts_it() -> None:
    percent = (100, 25)
    free = longhorn_node("n", maximum=200 * GIB, scheduled=150 * GIB, available=180 * GIB)
    assert longhorn_fits(free, SIZE, percent) == (2, 50 * GIB)
    assert longhorn_fits(free, SIZE, (200, 25)) == (12, 250 * GIB)  # over-provisioned
    low = longhorn_node("n", maximum=200 * GIB, scheduled=0, available=40 * GIB)  # 20 % left
    assert longhorn_fits(low, SIZE, percent) == (0, 0)
    reserved = longhorn_node("n", maximum=200 * GIB, scheduled=150 * GIB)
    reserved["spec"]["disks"]["disk-1"]["storageReserved"] = 40 * GIB
    assert longhorn_fits(reserved, SIZE, percent) == (0, 10 * GIB)
    cordoned = longhorn_node("n")
    cordoned["spec"]["allowScheduling"] = False
    assert longhorn_fits(cordoned, SIZE, percent) == (0, 0)
    evicting = longhorn_node("n")
    evicting["spec"]["disks"]["disk-1"]["evictionRequested"] = True
    assert longhorn_fits(evicting, SIZE, percent) == (0, 0)
    assert longhorn_fits(None, SIZE, percent) is None
    full = longhorn_node("n", maximum=200 * GIB, scheduled=190 * GIB)
    full["status"]["diskStatus"]["disk-1"]["scheduledReplica"] = {"pvc-old-r-1a2b3c4d": 40 * GIB}
    assert longhorn_fits(full, SIZE, percent) == (0, 10 * GIB)
    assert longhorn_fits(full, SIZE, percent, frozenset({"pvc-old"})) == (2, 50 * GIB)


def test_room_is_counted_on_every_node_the_runtime_may_land_on(tmp_path: Path) -> None:
    cluster = FakeCluster()
    names = ["node-a", "node-b", "arm", "cordoned", "down", "tainted", "tolerated"]
    cluster.longhorn = {name: longhorn_node(name) for name in names}
    cluster.nodes = [
        node("node-a"),
        node("node-b"),
        node("arm", arch="arm64"),
        node("cordoned", unschedulable=True),
        node("down", ready=False),
        node("tainted", taints=[{"key": "gpu", "value": "yes", "effect": "NoSchedule"}]),
        node("tolerated", taints=[{"key": "kata", "value": "only", "effect": "NoSchedule"}]),
    ]
    cluster.runtime_class = {
        "metadata": {"name": "kata"},
        "scheduling": {"tolerations": [{"key": "kata", "operator": "Exists"}]},
    }
    with_current(cluster)
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded()
    report = volumes.make().run(CURRENT, delete=False)
    assert [room.node for room in report.rooms] == ["node-a", "node-b", "tolerated"]
    cluster.runtime_class["scheduling"]["nodeSelector"] = {"kata": "yes"}
    cluster.nodes[1]["metadata"]["labels"]["kata"] = "yes"
    report = volumes.make().run(CURRENT, delete=False)
    assert [room.node for room in report.rooms] == ["node-b"]


def test_without_the_clusters_nodes_the_current_runtimes_node_is_counted(tmp_path: Path) -> None:
    cluster = FakeCluster()
    cluster.nodes = None
    with_current(cluster)
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded()
    report = volumes.make().run(CURRENT, delete=False)
    assert [room.node for room in report.rooms] == ["node-a"]
    assert report.room is not None
    assert "only the current runtime's node" in report.room


def test_a_node_short_of_room_asks_for_the_retention_and_its_refusal_says_what_to_delete(
    tmp_path: Path,
) -> None:
    cluster = FakeCluster()
    cluster.longhorn = {"node-a": longhorn_node("node-a", maximum=100 * GIB)}
    with_current(cluster)
    kept = cluster.volume(runtime("b"), created=stamp(2))
    cluster.volume(runtime("a"), created=stamp(1))
    cluster.volume("ss-0123456789abcdef", created=stamp(1), size=30 * GIB)
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"), runtime("b"))
    report = volumes.make().run(CURRENT, delete=False)
    (room,) = report.rooms
    assert (room.fits, room.schedulable, room.previous) == (0, 10 * GIB, 2)
    assert needs_room(report)
    assert short(report) == [room]
    retained = volumes.make().run(CURRENT, delete=True)
    assert short(retained) == []  # the deleted one's space counted as freed
    assert retained.rooms[0].fits == 1
    text = refusal(report, "replace")
    assert "node node-a can schedule 10.0 GiB more" in text
    assert kept in text
    assert "request replace again" in text
    note = attention(retained)
    assert note is not None
    assert "node node-a has room for only 1 more" in note


def test_room_that_cannot_be_counted_asks_for_the_retention_only_if_old_volumes_are_left(
    tmp_path: Path,
) -> None:
    cluster = FakeCluster()
    cluster.longhorn = None
    with_current(cluster)
    cluster.volume(runtime("b"), created=stamp(2))
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("b"))
    report = volumes.make().run(CURRENT, delete=False)
    assert [room.fits for room in report.rooms] == [None]
    assert report.room is not None
    assert "Longhorn" in report.room
    assert not needs_room(report)
    cluster.volume(runtime("a"), created=stamp(1))
    volumes.history.recorded(Owned(runtime("a"), "id-a"), None)
    assert needs_room(volumes.make().run(CURRENT, delete=False))


# The history the manager decides with


def test_every_runtime_name_is_in_the_history_before_its_record(tmp_path: Path) -> None:
    root = private_dir(tmp_path / "state")
    history = RuntimeHistory(root / "runtimes.json", FakeClock(NOW))
    ownership = ManagerOwnership(root / "sandbox.json", history)
    ownership.write(Owned(runtime("a"), "id-a"))  # made before the history began
    history.path.unlink()
    ownership.write(Owned(runtime("b"), None))
    ownership.write(Owned(runtime("b"), "id-b"))
    found = history.read()
    assert found is not None
    assert [(entry.name, entry.id) for entry in found.runtimes] == [
        (runtime("a"), "id-a"),
        (runtime("b"), "id-b"),
    ]
    assert found.runtimes[0].recorded_at is None
    assert found.since == NOW
    history.observed(runtime("b"), claim_of(runtime("b")), "pvc-b", "node-a")
    found = history.read()
    assert found is not None
    assert found.runtimes[1].node == "node-a"
    ownership.path = root / "missing" / "sandbox.json"  # the record's write fails
    with pytest.raises(FileNotFoundError):
        ownership.write(Owned(runtime("d"), None))
    found = history.read()
    assert found is not None
    assert found.runtimes[-1].name == runtime("d")


def test_the_runtime_name_shape_is_the_managers() -> None:
    assert RUNTIME_SANDBOX.pattern == NAME.pattern


# The shared deletion path, the settings and status


def test_the_manager_deletes_a_volume_by_the_operators_own_changes(tmp_path: Path) -> None:
    cluster = FakeCluster()
    with_current(cluster)
    older = cluster.volume(runtime("a"), created=stamp(1))
    volumes = Volumes(tmp_path, cluster, keep=0)
    volumes.recorded(runtime("a"))
    found = surveyed(cluster)
    row = next(row for row in found.volumes if row.volume == older)
    volumes.make().run(CURRENT, delete=True)
    assert cluster.sent == volume_changes(row, NAMESPACE)
    bundle = values() | {"sandboxes": {"namespace": NAMESPACE}}
    operator = Operator(BundleConfig.model_validate_json(json.dumps(bundle)), "test-operator")
    steps = operator.delete(found, [older], [], without_checkpoint=[older], keeper_kept=None)
    commands = [step.command for step in steps[1:-1]]  # between the worker's journal steps
    assert commands == [change.step(("kubectl",), None).command for change in cluster.sent]


@pytest.mark.parametrize(
    "change",
    [
        {"namespace": "Research"},
        {"keep": -1},
        {"keep": 17},
        {"size": "20 Gi"},
        {"api_url": "https://kubernetes.default.svc"},
        {"longhorn_namespace": "longhorn_system"},
    ],
)
def test_unsafe_volume_settings_are_refused(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ManagerVolumes.model_validate({"namespace": NAMESPACE} | change)


def test_request_status_shows_the_last_look(tmp_path: Path) -> None:
    document = settings_document(tmp_path, manager_url="https://localhost:9", ca=tmp_path / "ca")
    settings = RuntimeManagerSettings.model_validate(document | {"volumes": OWN})
    cluster = FakeCluster()
    with_current(cluster)
    volumes = Volumes(tmp_path, cluster, root=settings.state_dir)
    volumes.recorded()
    volumes.make().run(CURRENT, delete=True)
    volumes.make().run(CURRENT, delete=False)  # a look that does not check the policy
    shown: dict[str, Any] = cast(dict[str, Any], operations.status(settings)["volumes"])
    assert shown["retained"] == CURRENT.name
    assert shown["rooms"][0]["node"] == "node-a"
    assert shown["confirmed"] == NOW.isoformat().replace("+00:00", "Z")
    assert shown["blocked"] is None


# The Kubernetes API client


class _Api(http.server.BaseHTTPRequestHandler):
    """A Kubernetes API that answers a few paths, with a bearer token required."""

    seen: list[tuple[str, str, dict[str, str], bytes]]
    token = "test-secret-service-account-token"

    def _answer(self, status: int, value: object) -> None:
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self.seen.append((self.command, self.path, dict(self.headers), body))
        if self.headers.get("Authorization") != f"Bearer {self.token}":
            self._answer(401, {"kind": "Status", "message": "Unauthorized"})
        elif self.path == "/api/v1/persistentvolumes?limit=500":
            self._answer(
                200, {"items": [{"metadata": {"name": "pv-1"}}], "metadata": {"continue": "next/1"}}
            )
        elif self.path == "/api/v1/persistentvolumes?limit=500&continue=next%2F1":
            self._answer(200, {"items": [{"metadata": {"name": "pv-2"}}], "metadata": {}})
        elif self.path == "/api/v1/deep":
            body = b"[" * 100_000 + b"]" * 100_000
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/v1/deep-refusal":
            body = b'{"message": ' + b"[" * 100_000 + b"]" * 100_000 + b"}"
            self.send_response(403)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/apis/longhorn.io":
            self._answer(
                200,
                {"preferredVersion": {"groupVersion": "longhorn.io/v1beta2", "version": "v1beta2"}},
            )
        elif self.path.startswith("/api/v1/persistentvolumes/pv-1"):
            self._answer(200, {"metadata": {"name": "pv-1"}})
        elif self.path == "/api/v1/persistentvolumes/pv-refused?dryRun=All":
            self._answer(422, {"kind": "Status", "message": denial(LONG_VOLUME)})
        elif self.path.startswith("/api/v1/persistentvolumes/pv-locked"):
            self._answer(
                422, {"kind": "Status", "message": "the server rejected our request:   test failed"}
            )
        else:
            self._answer(404, {"kind": "Status", "message": "not found"})

    def do_GET(self) -> None:
        self._handle()

    def do_PATCH(self) -> None:
        self._handle()

    def do_DELETE(self) -> None:
        self._handle()

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def api(
    tmp_path: Path,
) -> Iterator[tuple[KubernetesApi, list[tuple[str, str, dict[str, str], bytes]]]]:
    tls = localhost_tls(tmp_path / "tls")
    seen: list[tuple[str, str, dict[str, str], bytes]] = []
    handler = type("Handler", (_Api,), {"seen": seen})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.socket = tls.server().wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    token = tmp_path / "token"
    token.write_text(_Api.token + "\n")
    try:
        yield (
            KubernetesApi(
                f"https://localhost:{server.server_address[1]}",
                token_file=token,
                ca_file=tls.certificate,
                timeout=5,
            ),
            seen,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_the_api_client_reads_every_page_as_the_service_account(api: Any) -> None:
    client, seen = api
    assert [item["metadata"]["name"] for item in client.items("/api/v1/persistentvolumes")] == [
        "pv-1",
        "pv-2",
    ]
    assert all(headers["Authorization"] == f"Bearer {_Api.token}" for _, _, headers, _ in seen)
    assert client.version("longhorn.io") == "v1beta2"
    assert client.version("agents.x-k8s.io") is None
    assert client.get("/api/v1/persistentvolumes/pv-gone") is None


def test_the_api_client_sends_a_change_as_the_operators_kubectl_would(api: Any) -> None:
    client, seen = api
    cluster = FakeCluster()
    cluster.volume(runtime("a"), created=stamp(1))
    (row,) = surveyed(cluster).volumes
    (change,) = volume_changes(row, NAMESPACE)
    client.send(Change("PATCH", "/api/v1/persistentvolumes/pv-1", change.body))
    method, path, headers, body = seen[-1]
    assert (method, path) == ("PATCH", "/api/v1/persistentvolumes/pv-1")
    assert headers["Content-Type"] == "application/json-patch+json"
    assert json.loads(body) == json.loads(change.body)
    with pytest.raises(
        ClusterError, match="HTTP 422: the server rejected our request: test failed"
    ):
        client.send(Change("PATCH", "/api/v1/persistentvolumes/pv-locked", change.body))
    client.send(Change("DELETE", "/api/v1/persistentvolumes/pv-1", b'{"kind":"DeleteOptions"}'))
    method, _, headers, body = seen[-1]
    assert (method, headers["Content-Type"], body) == (
        "DELETE",
        "application/json",
        b'{"kind":"DeleteOptions"}',
    )


def test_the_api_client_refuses_what_is_not_an_api_path_or_a_usable_token(
    api: Any, tmp_path: Path
) -> None:
    client, seen = api
    with pytest.raises(ClusterError, match="not a Kubernetes API path"):
        client.get("/api/v1/../../etc/passwd")
    with pytest.raises(ClusterError, match="not a Kubernetes API path"):
        client.get("https://elsewhere.example.test/api/v1/nodes")
    client.token_file = tmp_path / "missing"
    with pytest.raises(ClusterError, match="token"):
        client.get("/api/v1/nodes")
    assert seen == []
    client.token_file = tmp_path / "wrong"
    client.token_file.write_text("test-secret-another\n")
    with pytest.raises(ClusterError, match="HTTP 401: Unauthorized"):
        client.get("/api/v1/nodes")


def test_the_api_client_refuses_a_server_its_ca_does_not_sign(api: Any, tmp_path: Path) -> None:
    client, _ = api
    client.ca_file = localhost_tls(tmp_path / "other").certificate
    with pytest.raises(ClusterError, match="unreachable"):
        client.get("/api/v1/nodes")


def test_a_previous_runtime_whose_claim_is_still_there_keeps_the_retention_due(
    tmp_path: Path,
) -> None:
    """The replaced runtime's claim not yet collected when the new runtime is up: its volume
    is not yet one to decide, so the retention is not over until the claim has gone."""
    cluster = FakeCluster()
    with_current(cluster)
    oldest = cluster.volume(runtime("a"), created=stamp(1))
    cluster.volume(runtime("b"), created=stamp(2), claimed=True)  # its deletion under way
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"), runtime("b"))
    made = volumes.make()
    report = made.run(CURRENT, delete=True)
    assert cluster.sent == []  # the oldest is the newest previous while b is undecided
    assert report.waiting == f"the claims of {runtime('b')} still exist"
    assert made.due(CURRENT)
    note = attention(report)
    assert note is not None
    assert "not all decided" in note
    cluster.release(runtime("b"))
    report = made.run(CURRENT, delete=True)
    assert cluster.patched() == [oldest]
    assert report.waiting is None
    assert not made.due(CURRENT)


# The admission policy is in force before anything is deleted (review M1)


def test_the_policy_is_checked_on_the_managers_own_volume_by_a_patch_that_changes_nothing(
    tmp_path: Path,
) -> None:
    """Before anything is deleted, a dry run of a patch that changes nothing, on the manager's
    own data volume (re-check F2 and F3): never on the current runtime's volume."""
    cluster = FakeCluster()
    current = with_current(cluster)
    older = cluster.volume(runtime("a"), created=stamp(1))
    cluster.volume(runtime("b"), created=stamp(2))
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"), runtime("b"))
    report = volumes.make().run(CURRENT, delete=True)
    (probe,) = cluster.dry_runs
    assert probe.path == "/api/v1/persistentvolumes/" + cluster.own
    assert json.loads(probe.body) == [
        {"op": "test", "path": "/spec/persistentVolumeReclaimPolicy", "value": "Retain"},
        {"op": "replace", "path": "/spec/persistentVolumeReclaimPolicy", "value": "Retain"},
    ]
    assert cluster.calls.index(probe.path) < cluster.calls.index(
        "/api/v1/persistentvolumes/" + older
    )
    assert cluster.patched() == [older]
    assert cluster.pvs[current]["spec"]["persistentVolumeReclaimPolicy"] == "Retain"
    assert report.blocked is None
    assert any(cluster.own in line and "is in force" in line for line in volumes.said)


@pytest.mark.parametrize("reclaim", ["Retain", "Delete"])
def test_an_api_server_that_makes_the_dry_run_for_real_changes_nothing(
    tmp_path: Path, reclaim: str
) -> None:
    """Without the policy, on an API server that ignores ``dryRun``, the check's patch is
    made for real: it changes nothing, whatever the manager's own volume's reclaim policy,
    and nothing is deleted (re-check F3: it was the real release of the current runtime's
    Bound volume)."""
    cluster = FakeCluster()
    with_current(cluster)
    cluster.pvs[cluster.own]["spec"]["persistentVolumeReclaimPolicy"] = reclaim
    older = cluster.volume(runtime("a"), created=stamp(1))
    cluster.volume(runtime("b"), created=stamp(2))
    cluster.policy, cluster.dry_run_ignored = False, True
    before = copy.deepcopy(cluster.pvs)
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"), runtime("b"))
    report = volumes.make().run(CURRENT, delete=True)
    assert cluster.dry_runs
    assert cluster.pvs == before
    assert cluster.sent == []
    assert older in cluster.left()
    assert report.blocked is not None
    assert "not in force" in report.blocked


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (None, "was admitted"),  # no policy at all: the dry run goes through
        ((200, ""), "was admitted"),
        ((403, "forbidden: cannot patch persistentvolumes"), "answered HTTP 403"),
        ((422, "the server rejected our request due to an error"), "answered HTTP 422"),
        ((500, "etcdserver: request timed out"), "answered HTTP 500"),
    ],
)
def test_a_dry_run_the_policy_does_not_refuse_gets_nothing_deleted(
    tmp_path: Path, answer: tuple[int, str] | None, said: str
) -> None:
    cluster = FakeCluster()
    with_current(cluster)
    older = cluster.volume(runtime("a"), created=stamp(1))
    cluster.volume(runtime("b"), created=stamp(2))
    if answer is None:
        cluster.policy = False
    cluster.dry_run_answer = answer
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"), runtime("b"))
    made = volumes.make()
    report = made.run(CURRENT, delete=True)
    assert cluster.sent == []
    assert older in cluster.left()
    assert report.blocked is not None
    assert said in report.blocked
    assert "admission policy" in report.blocked
    assert [line.volume for line in report.pending] == [older]
    assert made.due(CURRENT)
    note = attention(report)
    assert note is not None
    assert "admission policy" in note


def test_before_a_bootstrap_the_policy_is_checked_on_the_managers_own_volume(
    tmp_path: Path,
) -> None:
    """With no runtime, before a bootstrap or once the gateway confirms the runtime gone, the
    manager's own volume still answers for the policy, so the old volumes go (re-check F2)."""
    cluster = FakeCluster()
    older = cluster.volume(runtime("a"), created=stamp(1))
    newer = cluster.volume(runtime("b"), created=stamp(2))
    volumes = Volumes(tmp_path, cluster)
    volumes.history.start(None)
    for name in (runtime("a"), runtime("b")):
        volumes.history.recorded(Owned(name, "id-" + name[-4:]), None)
    report = volumes.make().run(None, delete=True)
    (probe,) = cluster.dry_runs
    assert probe.path == "/api/v1/persistentvolumes/" + cluster.own
    assert cluster.patched() == [older]
    assert cluster.left() == {newer}
    assert report.blocked is None
    assert report.confirmed == NOW


@pytest.mark.parametrize(
    "change", ["gone", "released", "another claim", "another namespace", "two"]
)
def test_without_the_managers_own_volume_nothing_is_deleted(tmp_path: Path, change: str) -> None:
    """The policy is checked on exactly one PV, Bound to the manager's own claim; without
    one, nothing is deleted and the report says why."""
    cluster = FakeCluster()
    with_current(cluster)
    older = cluster.volume(runtime("a"), created=stamp(1))
    cluster.volume(runtime("b"), created=stamp(2))
    settings: dict[str, Any] = {}
    if change == "gone":
        del cluster.pvs[cluster.own]
    elif change == "released":
        cluster.pvs[cluster.own]["status"]["phase"] = "Released"
    elif change == "another claim":
        settings["manager_claim"] = "other-runtime-manager-data"
    elif change == "another namespace":
        settings["manager_namespace"] = "other"
    else:
        twin = copy.deepcopy(cluster.pvs[cluster.own])
        twin["metadata"]["name"] = "pvc-" + "0" * 8 + "-0000-4000-8000-" + "0" * 12
        cluster.pvs[twin["metadata"]["name"]] = twin
    volumes = Volumes(tmp_path, cluster, **settings)
    volumes.recorded(runtime("a"), runtime("b"))
    report = volumes.make().run(CURRENT, delete=True)
    assert cluster.dry_runs == []
    assert cluster.sent == []
    assert older in cluster.left()
    assert report.blocked is not None
    assert "cannot be checked" in report.blocked
    own = f"{settings.get('manager_namespace', OWN_NAMESPACE)}/"
    assert own + settings.get("manager_claim", OWN_CLAIM) in report.blocked
    assert report.confirmed is None


def test_a_check_that_fails_clears_the_confirmation(tmp_path: Path) -> None:
    """``confirmed`` is the last check's, kept by looks that do not check, cleared by one that
    does not confirm the policy."""
    cluster = FakeCluster()
    with_current(cluster)
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded()
    made = volumes.make()
    assert made.run(CURRENT, delete=True).confirmed == NOW
    assert made.run(CURRENT, delete=False).confirmed == NOW
    cluster.policy = False
    report = made.run(CURRENT, delete=True)
    assert report.blocked is not None
    assert report.confirmed is None


def test_the_api_client_dry_runs_a_change_and_returns_the_answer(api: Any) -> None:
    client, seen = api
    body = b'[{"op":"replace","path":"/spec/persistentVolumeReclaimPolicy","value":"Delete"}]'
    status, said = client.dry_run(Change("PATCH", "/api/v1/persistentvolumes/pv-locked", body))
    method, path, headers, sent = seen[-1]
    assert (method, path, sent) == ("PATCH", "/api/v1/persistentvolumes/pv-locked?dryRun=All", body)
    assert headers["Content-Type"] == "application/json-patch+json"
    assert (status, said) == (422, "the server rejected our request:   test failed")
    assert client.dry_run(Change("PATCH", "/api/v1/persistentvolumes/pv-1", body)) == (200, "")


# What the policy admits on a runtime volume, as the fake cluster mirrors it (review S1)

RELEASE = {"op": "replace", "path": "/spec/persistentVolumeReclaimPolicy", "value": "Delete"}


@pytest.mark.parametrize(
    ("setup", "extra"),
    [
        ("plain", [{"op": "add", "path": "/metadata/labels", "value": {"x": "y"}}]),
        ("plain", [{"op": "add", "path": "/metadata/annotations/note", "value": "x"}]),
        (
            "plain",
            [
                {
                    "op": "add",
                    "path": "/metadata/annotations/volume.kubernetes.io"
                    "~1provisioner-deletion-secret-name",
                    "value": "stolen",
                }
            ],
        ),
        ("finalized", [{"op": "remove", "path": "/metadata/finalizers/0"}]),
        ("plain", [{"op": "add", "path": "/metadata/ownerReferences", "value": [{"kind": "X"}]}]),
        ("plain", [{"op": "replace", "path": "/spec/storageClassName", "value": "other"}]),
        ("plain", [{"op": "add", "path": "/spec/accessModes", "value": ["ReadWriteMany"]}]),
        ("plain", [{"op": "add", "path": "/spec/mountOptions", "value": ["ro"]}]),
        ("plain", [{"op": "add", "path": "/spec/nodeAffinity", "value": {"required": {}}}]),
        ("plain", [{"op": "add", "path": "/spec/csi", "value": {"driver": "x"}}]),
        ("plain", [{"op": "add", "path": "/spec/volumeAttributesClassName", "value": "fast"}]),
        ("plain", [{"op": "replace", "path": "/spec/claimRef/name", "value": "other"}]),
        ("plain", [{"op": "replace", "path": "/spec/capacity/storage", "value": "1Ti"}]),
        ("kept", []),  # marked to keep: even the release alone
        ("kept", [{"op": "remove", "path": "/metadata/annotations/sandbox-science.io~1keep"}]),
        ("deleting", []),  # already at Delete
        ("bound", []),
        ("research", []),
    ],
)
def test_the_policy_admits_the_release_of_a_runtime_volume_and_nothing_else(
    setup: str, extra: list[dict[str, Any]]
) -> None:
    cluster = FakeCluster()
    sandbox = "ss-0123456789abcdef" if setup == "research" else runtime("a")
    volume = cluster.volume(sandbox, claimed=setup == "bound")
    pv = cluster.pvs[volume]
    if setup == "finalized":
        pv["metadata"]["finalizers"] = ["kubernetes.io/pv-protection"]
    if setup == "kept":
        pv["metadata"]["annotations"]["sandbox-science.io/keep"] = "a recovery set"
    if setup == "deleting":
        pv["spec"]["persistentVolumeReclaimPolicy"] = "Delete"
    path = "/api/v1/persistentvolumes/" + volume
    if setup in ("plain", "finalized"):
        assert cluster.dry_run(Change("PATCH", path, json.dumps([RELEASE]).encode())) == (200, "")
    status, said = cluster.dry_run(Change("PATCH", path, json.dumps([RELEASE, *extra]).encode()))
    assert status == 422
    assert POLICY_MESSAGE in said


# The instance's OpenShell workspace, and the exact claims of its history (review S2)


def test_a_runtime_volume_must_have_the_claim_its_history_recorded(tmp_path: Path) -> None:
    """Another instance in the sandbox namespace (D94) has its own OpenShell workspace: a
    volume of a recorded name under another workspace's claim is not this manager's."""
    cluster = FakeCluster()
    with_current(cluster)
    ours = cluster.volume(runtime("a"), created=stamp(1))
    theirs = cluster.volume(runtime("b"), created=stamp(2), workspace="team-b")
    volumes = Volumes(tmp_path, cluster, keep=0)
    volumes.recorded(runtime("a"), runtime("b"))
    volumes.history.observed(runtime("b"), claim_of(runtime("b")), "pvc-earlier", "node-a")
    report = volumes.make().run(CURRENT, delete=True)
    assert cluster.patched() == [ours]
    assert theirs in cluster.left()
    assert [line.volume for line in report.deleted] == [ours]


def test_with_a_workspace_only_its_claims_are_the_runtimes(tmp_path: Path) -> None:
    cluster = FakeCluster()
    with_current(cluster)
    ours = cluster.volume(runtime("a"), created=stamp(1))
    theirs = cluster.volume(runtime("b"), created=stamp(2), workspace="team-b")
    volumes = Volumes(tmp_path, cluster, keep=0, openshell_workspace=WORKSPACE)
    volumes.recorded(runtime("a"), runtime("b"))
    volumes.make().run(CURRENT, delete=True)
    assert cluster.patched() == [ours]
    assert theirs in cluster.left()


def test_without_the_workspace_setting_no_leftover_is_adopted(tmp_path: Path) -> None:
    cluster = FakeCluster()
    with_current(cluster)
    leftovers = {
        cluster.volume(runtime(letter), created=stamp(day)) for letter, day in (("1", 1), ("2", 5))
    }
    volumes = Volumes(tmp_path, cluster, keep=0)
    volumes.history.start(CURRENT)
    report = volumes.make().run(CURRENT, delete=True)
    assert cluster.sent == []
    assert leftovers <= cluster.left()
    assert not report.deleted
    assert not report.pending


def test_a_look_reads_no_pod_or_job(tmp_path: Path) -> None:
    """Neither decides a volume (a Pod or Job names one only through its claim, which keeps
    it), and their specs carry every sandbox's literal environment: the manager reads neither."""
    cluster = FakeCluster()
    with_current(cluster)
    cluster.volume(runtime("a"), created=stamp(1))
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"))
    report = volumes.make().run(CURRENT, delete=True)
    assert report.error is None
    assert not [path for path in cluster.calls if path.endswith(("/pods", "/jobs"))]
    assert all(
        "/settings/" not in path or path.rsplit("/", 1)[1] in LONGHORN_SETTINGS
        for path in cluster.calls
    )


# What no answer or record may do: end the manager's serve loop (review N1)


def test_a_deeply_nested_answer_is_a_failed_call(api: Any) -> None:
    client, _ = api
    with pytest.raises(ClusterError, match="nested"):
        client.get("/api/v1/deep")
    with pytest.raises(ClusterError, match="HTTP 403"):
        client.get("/api/v1/deep-refusal")


def test_a_creation_time_without_a_time_zone_is_a_failed_look(tmp_path: Path) -> None:
    cluster = FakeCluster()
    with_current(cluster)
    naive = cluster.volume(runtime("a"), created="2026-11-01T00:00:00")
    cluster.volume(runtime("b"), created=stamp(2))
    volumes = Volumes(tmp_path, cluster, keep=0, openshell_workspace=WORKSPACE)
    volumes.history.start(CURRENT)
    volumes.history.recorded(Owned(runtime("b"), "id-b"), CURRENT)
    report = volumes.make().run(CURRENT, delete=True)
    assert report.error is not None
    assert "time zone" in report.error
    assert cluster.sent == []
    assert naive in cluster.left()


# The policy's refusal, whole and its own (re-check F1)


def test_the_api_client_returns_a_dry_runs_whole_message(api: Any) -> None:
    """The API server's refusal names the PV, the policy and its binding before the policy's
    message, over 300 characters: the client returns it whole, for the guard to match."""
    client, _ = api
    body = b'[{"op":"replace","path":"/spec/persistentVolumeReclaimPolicy","value":"Retain"}]'
    status, said = client.dry_run(Change("PATCH", "/api/v1/persistentvolumes/pv-refused", body))
    assert status == 422
    assert len(said) > 300
    assert said == denial(LONG_VOLUME)


def test_a_refusal_by_another_policy_confirms_nothing(tmp_path: Path) -> None:
    """Only this instance's own policy and binding, by name, with its message, confirm it."""
    cluster = FakeCluster()
    with_current(cluster)
    older = cluster.volume(runtime("a"), created=stamp(1))
    cluster.volume(runtime("b"), created=stamp(2))
    cluster.policy_name = "lab.x.runtime-volumes"  # its refusal short enough to show whole
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"), runtime("b"))
    report = volumes.make().run(CURRENT, delete=True)
    assert cluster.sent == []
    assert older in cluster.left()
    assert report.blocked is not None
    assert "not confirmed" in report.blocked


def test_a_confirmed_policy_is_logged_and_reported(tmp_path: Path) -> None:
    cluster = FakeCluster()
    current = with_current(cluster)
    older = cluster.volume(runtime("a"), created=stamp(1))
    cluster.volume(runtime("b"), created=stamp(2))
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"), runtime("b"))
    report = volumes.make().run(CURRENT, delete=True)
    (probe,) = cluster.dry_runs
    status, said = cluster.dry_run(probe)
    assert (status, len(said) > 300) == (422, True)
    assert said == denial(probe.path.removeprefix("/api/v1/persistentvolumes/"))
    assert cluster.patched() == [older]
    assert report.blocked is None
    assert report.confirmed == NOW
    assert any(f"admission policy {POLICY} is in force" in line for line in volumes.said)
    assert current in cluster.left()


class _Wire(http.server.BaseHTTPRequestHandler):
    """``FakeCluster`` served as the API server serves it, a refusal as a ``Status`` object,
    so that the manager's own client reads every answer off the wire."""

    cluster: FakeCluster

    def _answer(self, status: int, value: object) -> None:
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _refuse(self, status: int, message: str) -> None:
        self._answer(
            status,
            {"kind": "Status", "apiVersion": "v1", "status": "Failure", "message": message},
        )

    def do_GET(self) -> None:
        path, _, query = self.path.partition("?")
        try:
            if query.startswith("limit="):
                self._answer(200, {"items": self.cluster.items(path), "metadata": {}})
            elif re.fullmatch(r"/apis/[^/]+", path):
                version = self.cluster.version(path.removeprefix("/apis/"))
                if version is None:
                    self._refuse(404, "the server could not find the requested resource")
                else:
                    self._answer(200, {"preferredVersion": {"version": version}})
            elif (found := self.cluster.get(path)) is None:
                self._refuse(404, "not found")
            else:
                self._answer(200, found)
        except ClusterError as exc:
            self._refuse(403, str(exc))

    def do_PATCH(self) -> None:
        path, _, query = self.path.partition("?")
        change = Change("PATCH", path, self.rfile.read(int(self.headers["Content-Length"])))
        if query == "dryRun=All":
            status, said = self.cluster.dry_run(change)
            if 200 <= status < 300:
                self._answer(status, {})
            else:
                self._refuse(status, said)
            return
        try:
            self.cluster.send(change)
        except ClusterError as exc:
            self._refuse(422, str(exc))
        else:
            self._answer(200, {})

    def log_message(self, format: str, *args: object) -> None:
        pass


@contextlib.contextmanager
def wired(tmp_path: Path, cluster: FakeCluster) -> Iterator[KubernetesApi]:
    """The manager's own API client, reaching ``cluster`` over HTTPS (``_Wire``)."""
    tls = localhost_tls(tmp_path / "wire-tls")
    handler = type("Handler", (_Wire,), {"cluster": cluster})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.socket = tls.server().wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    token = tmp_path / "wire-token"
    token.write_text("test-wire-service-account-token\n")
    try:
        yield KubernetesApi(
            f"https://localhost:{server.server_address[1]}",
            token_file=token,
            ca_file=tls.certificate,
            timeout=5,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_through_the_api_client_the_policys_refusal_has_the_old_volume_deleted(
    tmp_path: Path,
) -> None:
    """The manager's own client reads the policy's refusal off the wire, as long as the API
    server's: the guard still recognises it, and the old runtime volume goes (re-check F1:
    the client cut the refusal at 300 characters, so nothing would ever have gone)."""
    cluster = FakeCluster()
    current = with_current(cluster)
    older = cluster.volume(runtime("a"), created=stamp(1))
    cluster.volume(runtime("b"), created=stamp(2))
    volumes = Volumes(tmp_path, cluster)
    volumes.recorded(runtime("a"), runtime("b"))
    with wired(tmp_path, cluster) as client:
        report = volumes.make(client).run(CURRENT, delete=True)
    assert report.error is None
    assert report.blocked is None
    assert cluster.patched() == [older]
    assert current in cluster.left()
