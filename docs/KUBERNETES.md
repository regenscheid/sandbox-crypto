# Kubernetes deployment work

The `k8s` branch starts Kubernetes support from `dev`. No cluster deployment has
been qualified. Examples describe mixed Linux AMD64/ARM64 nodes with different
CPU, memory and storage capacity; endpoints, credentials, node names, storage
classes, ingress and bucket names belong in private configuration.

## Placement

Keep the existing worker API and OpenShell lifecycle. OpenShell owns sandbox pods;
the platform must not add a competing Job controller or replay an interrupted
research operation merely because a pod restarted. Pin CLI, gateway, drivers and
runtime images to the same OpenShell release (currently v0.1.14).

Use resource requests and trusted pool configuration to select capacity. Each
Kubernetes profile must pin `kubernetes.io/arch` to `amd64` or `arm64`: OpenShell
v0.1.3 retained the multiarchitecture image reference without recording the selected
platform. A search of the v0.1.5, v0.1.7, v0.1.10, v0.1.12 and v0.1.14 Kubernetes driver and server found no
platform resolution or recording, but this is unverified (source search only, no
cluster test). The pin keeps retained native packages compatible across pod replacement.
Separate approved profiles can share the same multiarchitecture image reference.
Automatic placement across architectures needs platform discovery and durable
pinning before it can safely support recovery. An ARM64
node is not necessarily small, and an AMD64 node is not necessarily large. Expose
CPU, memory, ephemeral storage, runtime class and node selectors per profile.
Agents choose an approved profile; they cannot supply Kubernetes JSON, PVC names,
host mounts or scheduling authority. Sandbox creation/recovery must retain the
original selected settings.

The worker accepts `[openshell.environments.kubernetes.PROFILE]` in private
configuration. Kubernetes pools must configure every offered profile; a nonempty
map with missing profiles is refused. The [example fragment](../examples/kubernetes/worker-placement.toml)
sets a node selector and runtime class plus explicit CPU millicores, memory MiB
and ephemeral-storage MiB requests/limits. CPU and memory limits narrow to the
effective project/pool policy; requests that no longer fit are refused before
allocation. The ephemeral-storage limit stays the profile's: it bounds the agent
container's writable layer and logs, while the workspace is a claim the gateway sizes
([below](#persistent-research-prefix-increment)), so a policy's `workspace_disk` does
not narrow it. The driver configuration has no process limit; a node's PID limit is
the kubelet's `podPidsLimit`, alike for every Pod on it, so a policy's `pids` is not
applied either, and the compiler's findings say so. Arbitrary pod JSON and volumes are not exposed. The selected JSON is
stored atomically with initial sandbox ownership, passed via
`--driver-config-json`, and kept across worker restart and ordinary sandbox
start/Resume. Changes to deployment settings apply to new allocations. Profiles
with pinned limits that exceed a tightened policy or pool ceiling are refused
on use or policy revision; a network-policy update cannot resize an existing pod.
Create a new allocation with smaller limits after preserving its research state.
An entirely absent table retains gateway defaults for existing local runs; that
configuration is outside the Kubernetes placement/recovery guarantee.
The gateway must permit approved Kubernetes driver configuration
([gateway settings](#gateway-settings-for-profile-placement)). The emitted JSON
uses only keys OpenShell v0.1.14 accepts (checked against its driver source and
pinned by a test); it targets the workload pod and does not place the separately
managed supervisor pod. A runtime class name is configuration, not isolation proof.
The current kernel-identity probe also cannot distinguish an isolated guest from
an ordinary container on a different cluster node. Acceptance must check the
admitted runtime and actual ingress/egress NetworkPolicy enforcement independently.

The [offline deployment bundle](KUBERNETES-BUNDLE.md) renders singleton application
and worker-pool Pods with separate block-backed PVCs. Trusted control and worker
links use verified TLS with optional private CAs. Control liveness, admission
readiness and runtime connectivity are separate; shutdown fences admission and
drains owned work. The local host launcher is not placed unchanged in a Deployment.
OpenShell runtime ownership/bootstrap and cluster restart qualification remain
separate work; rendering does not create or replace an agent runtime.

Shared image tags contain both Linux architectures. Research image recipes now
include their target-native scheduler shim; the worker verifies source identity,
ELF architecture and loadability before use. An image without the matching shim gets
the trusted worker's own copy, built into its image for its architecture, when the
worker runs Linux on the sandbox's architecture; a host compiler is the last resort,
and the trusted worker has none. These image changes still need
publication and native ARM64 qualification. Kubernetes pod replacement preserves
mounted data, not interpreter memory or changes to the image's writable layer.
The research image layout below keeps installed packages in that mounted data;
older images need migration or a verified rebuild before claiming the same revision.

### Sandbox isolation

Decided 2026-10-22 (D43, D92). OpenShell 0.1.x installs a mandatory Landlock
baseline (ABI 3) in every Docker, Podman, Kubernetes and VM sandbox and probes
seccomp user notification before admitting a workload; startup fails closed
without them ([OpenShell kernel requirements](https://docs.nvidia.com/openshell/about/support-matrix)).
gVisor implements neither: its syscall table has no Landlock calls, and runsc
`release-20261012.0` was measured returning ENOSYS for Landlock and EINVAL for
the seccomp listener with OpenShell 0.1.5 ([NVIDIA/OpenShell#3361](https://github.com/NVIDIA/OpenShell/issues/3361),
[#3362](https://github.com/NVIDIA/OpenShell/issues/3362)). NVIDIA's reduced-fidelity
gVisor adapter ([#3367](https://github.com/NVIDIA/OpenShell/pull/3367)) closed
unmerged; a gVisor isolation backend is proposed, not shipped. Older OpenShell
releases ran under gVisor only by skipping best-effort Landlock, which 0.1.x no
longer allows. gVisor is therefore not a tier-2 option here.

- **Tier 3, Kata (all sandboxes for now).** The cluster runs Talos 1.13 with
  the `kata-containers` system extension (3.32.0), which on Talos 1.13 provides
  only the Cloud Hypervisor handler `kata`; the `kata-qemu` handler arrives with
  Talos 1.14. Every research and agent-runtime sandbox runs under `kata` on the
  amd64 nodes, at tier 3. The RuntimeClass ([example](../examples/kubernetes/runtimeclass-kata.yaml))
  carries `openshell.ai/sandbox-attachable=true`, a `scheduling.nodeSelector`
  limited to Kata-capable amd64 nodes, and `overhead.podFixed`. In v0.1.14 a
  RuntimeClass or PriorityClass needs only that fixed label; the second label,
  `openshell.ai/sandbox-attachable-workspace=<workspace>`, is checked for PVCs
  (`resource_admission.rs`, `admit_shared`). External evidence reports the stock
  OpenShell 0.1.5 runtime qualifying (Landlock ABI 7) inside Kata 4.1.0 with a
  6.18 guest kernel, given `net.ipv4.ip_unprivileged_port_start=0` and an
  explicit capability set for a root-started container ([#3362](https://github.com/NVIDIA/OpenShell/issues/3362)).
  This project has not qualified it, nor Talos's Kata 3.32.0.
- **Raspberry Pi nodes.** Cloud Hypervisor needs a GICv3 interrupt controller;
  Raspberry Pi CM5 and CM4 have GICv2, so they cannot run `kata` now. For now
  arm64 nodes host trusted service pods only, never sandboxes. After a Talos 1.14
  upgrade, `kata-qemu` on CM5 would allow arm64 sandboxes (unqualified; needs KVM
  on the Pi kernel and the arm64 images); the arm64 profile pins stay as they are.
- **Tier 1, plain runc.** D43 still accepts it for nodes without KVM: the workload
  Pod runs without a sandboxed RuntimeClass (Landlock, seccomp and network controls
  apply; the workload shares the node kernel). It is unused for now.
- **Two Pods per sandbox.** In OpenShell 0.1.14 every Kubernetes sandbox is a workload
  Pod plus a separate supervisor Pod that holds the gateway session and enforces
  network policy ([OpenShell setup](https://docs.nvidia.com/openshell/kubernetes/setup)).
  The RuntimeClass and node selector apply to the workload Pod; the supervisor Pod
  runs under the cluster's default runtime, since the driver's
  `supervisor_runtime_class_name` (0.1.8 and later: a RuntimeClass for every supervisor
  Pod, which only the gateway's administrator sets and which never follows the workload's)
  stays unset. Since 0.1.6 the workload Pod opens the
  control connection: it dials its supervisor's per-sandbox Service
  `os-supervisor-<id>` on the boundary port (5500 by default), and OpenShell creates
  a per-sandbox NetworkPolicy `os-control-<id>` that admits that one flow. A sandbox
  created under 0.1.5 keeps the old direction (the supervisor dials the workload)
  until it is stopped and started again. The chart's experimental shared supervisors
  (`supervisor_topology = "gateway"` or, since 0.1.13, `"node"`) are not used.
- **Pools.** With every sandbox on Kata, one worker pool declaring tier 3
  suffices, and every profile's `runtime_class_name` is `kata` with an amd64
  node selector. Mixing tiers (separate pools, each declaring its own tier and
  matching its profiles' runtime class and node selector) is deferred; if added,
  work whose policy requires a higher tier is refused, never moved to a lower-tier
  pool. The offline renderer renders one pool Pod, which fits this plan.
- **Verification.** The boot-ID probe cannot lower the tier of a sandbox on another
  node; set the worker's `node_kernel_releases = ["*-talos"]` so a sandbox
  reporting a Talos node kernel (plain runc) is held to tier 1, while a Kata guest
  kernel (not `-talos`) keeps the declared tier. RuntimeClass admission labels keep sandboxes on the intended runtime;
  confirming the admitted runtime from trusted state or inside the guest remains
  open (backlog).
- **Version.** This plan assumes OpenShell 0.1.14. Babbage and a Mac stay on 0.1.12, the
  last release with OpenShell's microVM driver; the cluster's sandboxes are Kata's virtual
  machines and need none.
- **Verified on the owner's cluster** (first test deployment, 2026-10-24): Kata under
  Talos 1.13 on four amd64 nodes (a guest kernel release without `-talos` and the
  hypervisor CPU flag in a smoke Pod). An OpenShell 0.1.5 sandbox under Kata passed
  the runtime bootstrap, so the guest has what OpenShell requires (it fails closed
  otherwise); its process ran as uid 10001 with `no_new_privs`, a seccomp filter and
  no capabilities, and the worker recorded tier 3 with the kernel `separate`.

### Gateway settings for profile placement

Caller-supplied driver configuration has been off by default since OpenShell
0.1.0. Profile placement needs it enabled in the gateway's Kubernetes driver
section, with resource admission on (example: [gateway-driver.toml](../examples/kubernetes/gateway-driver.toml)):

```toml
[openshell.drivers.kubernetes]
allow_driver_config = true
default_runtime_class_name = "kata"

[openshell.drivers.kubernetes.resource_admission]
enabled = true
```

`allowed_pod_labels` (OpenShell 0.1.14, `openshell-driver-kubernetes` `src/config.rs`
755) stays empty, its default, which refuses every Pod label a caller sets: the worker
sets none. In 0.1.14 a sandbox's workload Pod carries, besides OpenShell's own per-sandbox
labels, only the labels of its sandbox template (`SandboxTemplate.labels`, `driver.rs`
`sandbox_template_to_k8s_with_validated_config`), which the CLI never sets: `sandbox create
--label` labels the OpenShell sandbox record, and a named workload template's labels are
the template object's. Its driver configuration has no `labels` key (`pod` has only
`node_selector`, `runtime_class_name`, `tolerations`, `priority_class_name` and
`image_pull_secrets`). So a job sandbox is marked on the sandbox itself,
`sandbox-science.io/job-sandbox=true` through `sandbox create --label`, as the direct MCP
path marks its runtime sandbox with its project,
and `openshell sandbox list --selector sandbox-science.io/job-sandbox=true` lists them; no
PodDisruptionBudget can select their Pods, so a planned node drain does not wait for running
job sandboxes ([job sandboxes and node drains](KUBERNETES-BUNDLE.md#job-sandboxes-and-node-drains)).

With the Helm chart these are `server.drivers.kubernetes.allowDriverConfig`,
`server.defaultRuntimeClassName` and `server.drivers.kubernetes.resourceAdmission`
(v0.1.14 chart; `gateway.allowDriverConfig` is not a v0.1.14 key). Label every
RuntimeClass and PriorityClass a profile names with
`openshell.ai/sandbox-attachable: "true"`, and every PVC also with
`openshell.ai/sandbox-attachable-workspace: "<OpenShell workspace name>"`; an
unlabelled resource is refused at sandbox creation. The worker sends the config
wrapped as `{"kubernetes": {...}}`; OpenShell v0.1.14 rejects unknown keys at every
level (`deny_unknown_fields`), which `test_kubernetes.py` checks for the emitted JSON.

### Persistent research prefix increment

The shared `minimal` and `crypto-base` images keep their package bytes in the
image, read-only at `/opt/sandbox-science-base`, and place a small writable layer
over it at `/sandbox/.sandbox-science-prefix`, which runtime installs go into, with
`/opt/sandbox-science` as the stable link to it ([the environment outside the
workspace](IMAGES.md#the-environment-outside-the-workspace-b11)). A workspace
seeded from an earlier image holds that image's whole prefix at the same path and
keeps it. The same image is used locally, on Mac and in Kubernetes; trusted service
images keep their separate layout. Build cleanup must preserve the layer. OpenShell's
init container copies the image's `/sandbox` tree into its workspace PVC before the agent
mounts it at `/sandbox`.

Trusted Kubernetes profiles require this layout through `require_workspace_prefix`
(default true). An explicit false retains old/custom image behavior outside the
persistent-prefix recovery guarantee. The selected requirement is stored with
initial sandbox ownership and is retained across start/reconnect, independently
of later deployment settings. No raw volume or claim authority is added to agents.

Executor hello reports a bounded prefix protocol, canonical path and nonsecret
identity stored within the real package prefix. Marker creation is required-mode
only, follows fixed-layout validation, and never touches a developer/local Python
prefix. Before accepting a new executor
as the same environment, the worker checks the original required layout, retained
prefix identity and package fingerprint against its known revision. Missing or
changed required identity/layout/packages become a durable recovery hold,
preserving the last known revision and interrupted work; they cannot silently
become a fresh unmanaged package revision or trigger automatic reinstallation.
Ordinary surviving-daemon reconnect and journal reconciliation retain their
existing semantics. This is continuity detection, not a snapshot of live kernels
or independent integrity verification of every installed file.

The layout check chooses by the layer's marker. A layer must name the image's base,
keep its virtual environment's settings and interpreter link, and run under that
base. In a whole prefix seeded from an earlier crypto-base, some trees are links to
the image's read-only `/opt/sandbox-science-frozen` ([prefix layout](IMAGES.md#prefix-layout)),
which newer images keep; the check requires each to be the image's exact link, or a
directory of the prefix's own in a prefix seeded before the change. Research code can
rewrite the workspace, and a layer or link pointing anywhere else fails the layout
like a missing prefix. Checkpoints keep links as links.

Restoring the original prefix and known package fingerprint can release that
specific hold, and so does a rebuilt image under the held workspace, against the
revision its new base makes ([worker](WORKER.md#persistent-research-prefix-continuity)). A durable pending acknowledgement survives a worker restart; the
executor revalidates the restored state before aligning its cached baseline, and
the worker records the acknowledged package epoch before admitting execution or
new package changes. Unfinished package journals and unrelated recovery holds
remain intact. Neither restoring a prefix nor its identity marker restores live
interpreter memory.

An active workspace PVC must fit the layer, installed packages and research data; the
base's package bytes stay in the image. `crypto-base` seeds 3.3 MB in about 1,700
entries since the B11 layout (5.3 GB in about 101,000 entries before the 2026-10-24
layout change, 2.65 GB in about 61,000 between them), and `minimal` 0.2 MB in about
280. A workspace seeded from an earlier image keeps its whole prefix and needs its
earlier size. Storage size, class and retention are private operator choices. The initial copy must finish within
OpenShell's 5-minute bootstrap grace (the Kubernetes driver's
`runtime_bootstrap_grace_seconds`, 300 by default, which the deployment keeps), or the gateway rolls the sandbox back. A rolled-back creation
whose response the worker lost never appears, and the worker marks it deleted
(`creation_rolled_back`) once two reads past `creation_grace` find no trace of it;
with the worker stopped, `sandbox-science-worker environments reconcile` does the same
([environments](WORKER.md#environments); on Kubernetes, as a Job: [offline worker commands](KUBERNETES-BUNDLE.md#offline-worker-commands)). On the owner's cluster
seeding `crypto-base`'s prefix (about 100k files) into a 2-replica Longhorn volume took
over 4 minutes, and a single-replica `strict-local` class about 2.5 minutes in all,
of which the copy (`workspace-init`) was 111 s; with the slimmed image below the copy took 69 s
([preparation step 2.1](KUBERNETES-PREP.md#21-a-retain-class-for-research-volumes)).
The owner's decisions of 2026-10-24 and 2026-10-26 (B11) shrink what is copied to
the layer: the research images keep their whole environment in the image
([the environment outside the workspace](IMAGES.md#the-environment-outside-the-workspace-b11)),
after dropping documentation, static libraries beside shared ones and Jmol with its
Java runtime and moving GAP, Giac, Maxima's data, ECL and the compiler toolchain to a
read-only path of their own ([prefix layout](IMAGES.md#prefix-layout)). A local
imitation of the seed (every file written and synced, on babbage's NVMe disk) took
about 290 s instead of about 500 s after the 2026-10-24 change, and the layer takes
about 7 s for crypto-base's 1,690 entries (and 1 s for minimal's 283) where the
environment took 795 s in the same conditions, a busier machine than before; the
cluster's time is not measured yet, but the layer is well inside the fixed grace. The arm64
architecture needs live qualification. Upstream interrupted seeding
does not currently resume a partial copy: preserve that PVC and report the exact
initialization failure, never delete/reseed it to manufacture successful recovery.
Complete archive/restore remains required before releasing a research PVC.

Configure default workspace claims in trusted gateway configuration, independently
of worker pod resources:

```toml
[openshell.drivers.kubernetes]
workspace_default_storage_size = "10Gi"  # illustrative; budget prefix + data + headroom
# workspace_storage_class = "example-storage"  # omit to use the cluster default
```

Pinned Helm values `server.workspaceDefaultStorageSize` and
`server.workspaceStorageClass` render those same runtime fields. This is a gateway
creation default, not a live resize of existing PVCs. The [v0.1.3 driver config (fields still present in v0.1.14)](https://github.com/NVIDIA/OpenShell/blob/e1f3c82caa3ed3b65de22889ae7ef32a774878ef/crates/openshell-driver-kubernetes/src/config.rs#L255)
and [chart mapping](https://github.com/NVIDIA/OpenShell/blob/e1f3c82caa3ed3b65de22889ae7ef32a774878ef/deploy/helm/openshell/templates/_helpers.tpl#L543)
are the exact capacity/class seams; no agent volume or claim authority is added.
They are the gateway's, for every sandbox. No sandbox can have a class of its own. Since
v0.1.13 its driver configuration can ask for a size (`workspace_storage_size`, up to the
gateway's `workspace_max_storage_size`), or for an `emptyDir`, lost with the Pod, in place of
the claim (`workspace_volume`); this platform asks for neither. A sandbox that mounts an
existing claim at or under `/sandbox` gets no workspace claim at all, which connector
sandboxes use ([connector sandboxes](KUBERNETES-BUNDLE.md#connector-sandboxes-opt-in)). So
job sandboxes and child environments get the research class too, and with a class that
retains volumes each leaves a Released volume that `cleanup` names and deletes ([job
sandboxes](specs/job-sandboxes.md), JS-26).
So does the agent runtime's sandbox at each replace: with `[runtime_manager.volumes]`
the runtime manager keeps the newest previous runtime volume, deletes the older ones once
the new runtime runs, and checks a new one's room before each create; without it, they
are `cleanup`'s too (`--without-checkpoint`: a runtime volume holds only replaceable
scratch and configuration).

The seed init container mounts the claim at `/mnt/openshell-workspace`, leaving
image `/sandbox` visible as the source. The [seed algorithm (v0.1.14 source)](https://github.com/ai-openshell/openshell/blob/v0.1.14/crates/openshell-sandbox/src/main.rs#L1877)
copies file bytes, preserves symlinks without following them, normalizes ownership
permissions and fsyncs, and keeps no file times, so the layer's copies of the base's package
records count as the layer's own packages in the package fingerprint until the layer first
moves onto a new image's base, which settles them and reports the base it moved onto and the
halves it found; the worker accounts for the layer by that report, since no start can compute
the half it recorded here again ([images](IMAGES.md#the-environment-outside-the-workspace-b11)).
Since v0.1.13 it copies into `.sandbox.seeding` on the claim and renames that to `sandbox`,
mode 0700, once the copy is whole; an interrupted copy starts over at the next start. The
agent mounts that directory over `/sandbox`. A sandbox made by v0.1.12 or earlier keeps its
stored Pod template and with it the older way: its files are at the claim's root, with an
`.openshell-initialized` file written last, and a partial copy is not resumed
([where checkpoints find them](KUBERNETES-BUNDLE.md#workspace-checkpoints)). Either way the
real prefix survives pod replacement, while the image's `/opt` compatibility symlink
still resolves into it.

## Storage lifecycle

| Data | Initial placement | Retention |
| --- | --- | --- |
| Control metadata, plans, documents, ownership, recovery records | Small block-backed PVC with a single SQLite writer | Durable, backed up together with its blob configuration; no automatic expiry |
| Retained immutable artifact bytes and new uploaded originals | S3-compatible object store, hash-named and verified | Durable independently of agent and worker pods; remote deletion is a separate policy |
| Artifact local cache | Bounded local/PVC space | Explicit eviction only after a verified remote copy; normal reads can fetch archived content |
| Active research workspace and checkpoints | Per-environment PVC | Keep while running, paused or recoverable; checkpoint/export and verify before release |
| Worker capture blobs | Worker CAS with immutable snapshot metadata | Exact durable control ACK, then explicit offline release under the worker state lease; shared/installer references pin bytes |
| Legacy inline uploaded originals | Existing control SQLite BLOBs | Preserve unchanged; moving old rows is a separate migration |
| Build/download scratch | Bounded ephemeral storage where reconstructible | Remove when the owning operation is settled; do not treat it as a recovery checkpoint |

PVC capacity is a deployment cost choice, not scientific result retention. Moving
an artifact to object storage does not delete its record or reduce logical artifact
quota usage. Conversely, deleting a PVC must never be the mechanism for deciding
whether research is finished. Idle or paused environments remain recoverable.

The first storage increment implements optional [S3 backing](ARTIFACT-S3.md) for
the existing artifact store, new uploaded originals and explicit archive/evict
commands. It does not delete sandbox PVCs, worker copies, old inline SQLite content,
orphan transfers or unresolved reservations.
Object-store credentials stay with trusted storage services; agents receive scoped
artifact references and content, not bucket credentials. Endpoint and addressing
settings support S3-compatible services now and the AWS credential chain later.

New fully retained publications also commit a bounded, endpoint-bound acknowledgement
outbox. Delivery failure preserves the successful receipt and original snapshot;
run-start, completed-operation replay and a manual command retry the same identity.
The [offline worker release command](WORKER.md#offline-capture-replica-retention)
requires every shared-hash reference to be acknowledged and holds the worker's
exclusive state lease. A disposable local process test verifies lost-reply recovery,
dry-run/apply, restart and unchanged control content without recapture. On Kubernetes
the bundle renders it as a Job the operator creates with the pool scaled to zero
([offline worker replica release](KUBERNETES-BUNDLE.md#offline-worker-replica-release)).
Automatic online worker cleanup remains separate work: it needs reader and writer
fences. The bounded control cache maintenance command scans referenced content by
indexed hash pages, defaults to dry-run and can archive before verified eviction; the
bundle's opt-in `[maintenance]` CronJob runs it with `--apply` once the control volume
is at least 70% full. Its private resumable cursor never grants
retention authority; unknown or corrupt copies remain local. See
[artifact maintenance](ARTIFACT-S3.md).
Complete offline workspace checkpoints now capture native packages, journals,
research files, modes and link topology with bounded
streaming. Trusted create/restore requires the original sandbox to be Stopped and
an operator-declared exclusive offline mount. Receipts bind the original image,
placement, prefix identity and package fingerprint. Restore publishes a verified
new directory without rebinding ownership or clearing recovery holds. The separate
S3 transport uploads 16 MiB immutable chunks and commits a fully verified manifest;
fetch requires its exact digest. See [workspace checkpoint operations](WORKER.md#offline-complete-workspace-checkpoints).
On Kubernetes a checkpoint Job in the sandbox namespace reads a suspended, held sandbox's
volume read-only and streams it to an upload bucket; the worker verifies it in full and
records it, and counts it once the operator's keeper key has copied it into the kept bucket
and the worker has verified that copy too. An operator cleanup command lists leftover
workspace volumes and checkpoints beyond the latest two, and deletes only named ones under
refusals that the worker's records also enforce, journaling who ran each deletion
([workspace checkpoints](KUBERNETES-BUNDLE.md#workspace-checkpoints), [cleanup](KUBERNETES-BUNDLE.md#cleanup)).
Deleting a volume releases it to its provisioner (reclaim policy Delete); it needs a
verified checkpoint unless the operator says otherwise, and a live or paused environment's
volume, a hand-back's or one marked for a recovery set is never deleted. A restore Job writes a
kept checkpoint into a fresh environment the worker created and holds stopped until it has
verified the restored tree ([restoring a checkpoint](KUBERNETES-BUNDLE.md#restoring-a-checkpoint)).

A disposable Garage test verified a 128 MiB workspace archive, repeat upload of the
same immutable identity, fetch, content hashes, modes, symlinks and hardlinks, then
verified teardown. This is transport compatibility evidence, not a cluster writer
fence or complete recovery set. Automatic PVC release still requires coordinated
control/worker/policy/event/binding backups and ownership restoration; an artifact
or workspace archive alone cannot authorize it.

The owner has deferred new image publication; no image changes were published.

For hosted clusters, prefer small metadata PVCs and short-lived reconstructible
scratch. Set cache and inactive-workspace retention policy explicitly before
production: size, age, minimum checkpoint coverage and a hold for active/paused
work. Object-store lifecycle rules must not expire referenced artifacts; bucket
versioning, encryption, backup and storage-class choices remain operator settings.
Agent Sandbox can own and garbage-collect workspace PVCs when its Sandbox is
deleted. Do not use sandbox deletion as idle cleanup: verified complete archival
and explicit lifecycle ownership must precede that action, regardless of the
StorageClass reclaim policy.

## Delivery sequence

The [offline deployment bundle](KUBERNETES-BUNDLE.md) now prepares trusted singleton
services, private credential projections, resource/PVC placement and scoped network
rules from private TOML. It never applies, publishes an image or creates a runtime;
operator bootstrap and live qualification remain explicit.

1. Trusted profile-level Kubernetes placement/resource configuration and native
   helper compatibility; deterministic tests before live workloads.
2. S3-backed immutable artifact content, bounded archived reads, verified upload
   and opt-in local eviction, with compatibility tests against an S3 endpoint.
3. Package-prefix persistence/rebuild and durable capture acknowledgement, then
   a policy-driven cache/workspace retention controller with dry-run reporting.
   Worker retention acknowledgement must be separate from capture-helper cleanup:
   commit an exact-snapshot ACK intent with the successful control receipt, retry
   through a bounded outbox, and preserve successful publication when delivery
   fails. Physical replica release starts offline under the worker's exclusive
   state lease and requires every reference sharing a hash to be acknowledged.
   Installer-log references retain their bytes. Online deletion additionally needs
   writer fences and pinned download descriptors; it is not a plain file unlink.
4. Unpublished trusted service image recipes and the offline deployment renderer:
   Service DNS, verified TLS/bearer scopes, private Secrets, readiness/draining,
   one-writer PVC placement, no service-account authority and NetworkPolicy. Keep
   release values separate from private site values. Do not grant agents cluster
   or storage administration rights.
5. Disposable acceptance in both architectures: Sage/PDF/MCP, large artifacts,
   worker/control/runtime loss, pod eviction, original-operation Resume, cold
   S3 retrieval and verified cleanup. Record actual isolation tier per pool.

OpenShell's [pinned runtime documentation](https://docs.nvidia.com/openshell/v0.1.14/how-it-works/sandboxes/runtimes/)
and [pinned chart](https://github.com/ai-openshell/openshell/tree/v0.1.14/deploy/helm/openshell)
are the runtime integration sources. Kubernetes documents
[persistent volume lifecycle](https://kubernetes.io/docs/concepts/storage/persistent-volumes/)
and [resource requests](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/).

### First deployment scope and proofs

The operator's step-by-step preparation is in the [cluster preparation checklist](KUBERNETES-PREP.md).

Decided 2026-10-23 ([D92, amended](DECISIONS.md)).

- **In the first deployment:** the app (control and workspace), the worker pool,
  the runtime manager, OpenShell 0.1.5, Kata on the amd64 nodes, Garage artifacts,
  prefix continuity, credential generations, Longhorn recurring snapshots with
  backup to an off-cluster target from the start (Garage holds artifacts and
  checkpoints, not the Longhorn backups: amended 2026-10-27), the GUI by
  `kubectl port-forward`, and log
  collection into Loki through Alloy (D103). Worker, policy middleware and package
  cache deploy as one unit (D101). Size the app and pool volumes generously (about
  100 GiB and 200 GiB) and switch cache trimming on at about 70% use: the bundle's
  `[maintenance]` section, whose CronJob passes `--at-use-percent 70` by default
  ([cache trimming](KUBERNETES-BUNDLE.md#cache-trimming-opt-in)).
- **Before any research stress test:** cache trimming (maintenance cursor), worker
  replica release with the ACK outbox, workspace checkpoints to Garage, and the GUI
  through the load balancer with Authentik.
- **Later:** job sandboxes (D93) and a second instance (D94).

It counts as deployed after three live proofs:

1. Egress only through OpenShell: a git clone from GitHub, pip through the cache
   and MCP work; an unlisted host fails with a policy denial; a raw socket to an IP
   fails; the LAN and other pods are unreachable.
2. Kata in effect on the workload pod with tier 3 recorded; a runc-scheduled
   sandbox is recorded at tier 1 through `node_kernel_releases`. Where OpenShell
   cannot start a sandbox under runc at all, as on the first cluster (D43), the
   runc case fails closed and is closed by that refusal (D92, amended 2026-10-27).
3. Manager cycle: bootstrap; after the app and manager pods are killed, reconnect
   to the same sandbox ID; explicit replace; control history intact. The manager's
   requests, its `request status` notes (with their kind and since time, cleared when
   the condition ends) and its wait for a gateway that does not answer are in
   [bootstrap the agent runtime](KUBERNETES-BUNDLE.md#bootstrap-the-agent-runtime).
