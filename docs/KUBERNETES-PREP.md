# Cluster preparation checklist

For the operator of the first Kubernetes deployment ([D92, amended 2026-10-23](DECISIONS.md), [scope and proofs](KUBERNETES.md#first-deployment-scope-and-proofs); isolation from [D43](KUBERNETES.md#sandbox-isolation); logs from D103). The steps run in order; each says what to verify and how to back out. The commands and manifests are skeletons: private values (endpoints, node names, bucket names, keys) are placeholders and stay out of Git. A first test deployment on the cluster (2026-10-24) ran steps 1 to 9 and part of step 10; what it verified is said where it applies. It does not qualify the deployment, and a command may still differ on your versions, which the verify line will show.

The cluster this describes: Talos 1.13 with the `kata-containers` extension (3.32.0) on the amd64 nodes, Kubernetes 1.36, Flannel with kube-network-policies, Longhorn v1.12, MetalLB, Traefik, cert-manager, Authentik, an in-cluster model gateway, and Garage S3 outside the cluster. Arm64 Raspberry Pi nodes host trusted pods only.

## Verify before use

This checklist was written from the repository, OpenShell 0.1.5's documentation and
source (rechecked against 0.1.7's, 0.1.10's, 0.1.12's and 0.1.14's), and general Kubernetes practice, then corrected by the first test deployment,
which confirmed the OpenShell chart's value keys and `--version` form, the Agent Sandbox
release, the chart's CA issuer and the client profile's `metadata.json`. Confirm these
against the live tools before relying on them:

- Longhorn 1.12's backup-target and recurring-job resource shapes;
- the `garage` CLI commands;
- the bundle's container names (`control`, `workspace`, `worker`) and the exact proof
  commands in step 10; the test deployment ran 10.1 except its MCP row.

Every Pod the bundle renders names the pull secret in `imagePullSecrets`
(`image_pull_secret`, default `ghcr-pull`); step 1 creates it.

## Placeholders

| Placeholder | Meaning |
| --- | --- |
| `<name>` | The bundle `name` (for example `research-workbench`); the Deployments are `<name>-app`, `<name>-pool` and `<name>-runtime-manager`, the PVCs `<name>-app-data`, `<name>-pool-data` and `<name>-runtime-manager-data` |
| `research` | The bundle's namespace (`namespace` in the bundle TOML) |
| `openshell` | The OpenShell gateway's namespace |
| `research-runtimes` | The sandbox namespace (`server.sandboxNamespace`); the bundle's `network.runtimes` and `network.supervisors` peers select it |
| `<gateway>` | The runtime manager's `openshell_gateway` name (CLI profile name) |
| `<kata-node>` | An amd64 node that runs Kata |
| `<cluster-domain>` | The cluster's DNS domain, `cluster.local` unless the cluster was set up with another: the `kubernetes <domain> ...` line of CoreDNS's Corefile (`kubectl -n kube-system get configmap coredns -o jsonpath='{.data.Corefile}' \| grep kubernetes`) |

Tools on the operator's machine: `kubectl` (cluster-admin context), `talosctl`, `helm` 3, the OpenShell 0.1.14 CLI, and this repository's `uv` environment (`uv sync --extra s3`). On a machine that also runs Sandbox Science itself, put this CLI in a folder of its own: that installation stays on the release its microVMs need ([OpenShell on babbage](PERSONAL-BABBAGE.md)).

## Images

Pin every image by digest from the publish run of the manual image workflow ([images](IMAGES.md#arm64)); a tag is not a pin. All are under `ghcr.io/regenscheid/sandbox-crypto/` and private.

| Image | Used in |
| --- | --- |
| `trusted-app` | Bundle `images.app` (control, workspace and the runtime manager) |
| `trusted-worker` | Bundle `images.worker` (worker, middleware, optional cache) |
| `orchestrator` | The runtime manager's `runtime-manager.json` `image`, with its source revision matching `control.json`'s `image_revision` |
| `minimal`, `crypto-base` | The worker's `[openshell.environments] profiles` |

Verify: each digest resolves for both `linux/amd64` and `linux/arm64` (`docker buildx imagetools inspect <image>@sha256:...`). Record the six digests and the source revision in the private site file.

## 1. Namespaces and the pull secret

```sh
for ns in research openshell research-runtimes; do kubectl create namespace "$ns"; done

# One pull secret per namespace that pulls a private image, made from the registry config `docker login` writes.
# The token goes in from a file (or the prompt), never on a command line or into shell history; the config is
# written to an empty directory of its own, so that no credential helper keeps the token in place of the file.
export DOCKER_CONFIG="$(mktemp -d)"
docker login ghcr.io --username <github-user> --password-stdin < ghcr-token.txt
for ns in research research-runtimes; do
  kubectl -n "$ns" create secret docker-registry ghcr-pull \
    --from-file=.dockerconfigjson="$DOCKER_CONFIG/config.json"
done
rm -r "$DOCKER_CONFIG"; unset DOCKER_CONFIG

# The bundle's Pods name it themselves (bundle image_pull_secret, default ghcr-pull). Optionally attach it to the
# default ServiceAccount too, for Pods made by hand (the throwaway pull test below):
kubectl -n research patch serviceaccount default -p '{"imagePullSecrets":[{"name":"ghcr-pull"}]}'
```

The sandbox images (`minimal`, `crypto-base`, `orchestrator`) are pulled in `research-runtimes`; the gateway's `server.sandboxImagePullSecrets` (step 5) names the same secret. The OpenShell gateway and supervisor images are public and need no secret. The `trusted-app` and `trusted-worker` images are pulled in `research` with the same secret. Every sandbox-science package on ghcr must be private (the publication workflow refuses to push to a public one, [IMAGES.md](IMAGES.md#arm64)), and a private package cannot be pulled without the `ghcr-pull` Secret, so a Pod that cannot pull with `ErrImagePull` or `ImagePullBackOff` usually lacks the Secret in its namespace, or its token lacks `read:packages`.

Verify: `kubectl -n research get sa default -o jsonpath='{.imagePullSecrets}'`; a throwaway pod from the `trusted-app` digest in `research` pulls (delete it afterwards).

Rollback: `kubectl delete namespace` removes only empty namespaces you just created. Do not delete `research` once PVCs exist (step 2 sets Retain, but the data would be orphaned).

## 2. Storage

### 2.1 A Retain class for research volumes

The bundle needs block-backed SQLite-compatible storage; its PVCs are not to be deleted as shutdown, and the sandbox workspace PVCs must survive an Agent Sandbox cleanup ([storage lifecycle](KUBERNETES.md#storage-lifecycle)). All Longhorn classes on the cluster are `Delete`, so add one with `Retain` and the recurring jobs of 2.2.

```yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: research-retain
provisioner: driver.longhorn.io
reclaimPolicy: Retain
allowVolumeExpansion: true
volumeBindingMode: Immediate        # or WaitForFirstConsumer; the app, pool and manager Pods are pinned to a node architecture
parameters:
  numberOfReplicas: "2"             # per the nodes you can spare; 3 if three nodes have room
  staleReplicaTimeout: "30"
  fsType: ext4
  dataLocality: best-effort
  recurringJobSelector: '[{"name":"research-snapshot","isGroup":false},{"name":"research-backup","isGroup":false}]'
```

Use `research-retain` for `app.storage_class`, `pool.storage_class` and `runtime_manager.storage_class` in the bundle TOML (the manager's PVC is `ReadWriteOncePod`; Longhorn supports it).

The sandbox workspaces need a faster class of their own. OpenShell copies the image's `/sandbox` tree into every new workspace PVC, and the copy must finish within OpenShell's 5-minute bootstrap grace (the Kubernetes driver's `runtime_bootstrap_grace_seconds`, 300 by default since 0.1.9 and fixed before; these steps leave it at the default), or the gateway rolls the sandbox back. `crypto-base` seeds its 5.2 GB, about 100,000-file prefix that way: on a 2-replica Longhorn class it took over 4 minutes in the test deployment, and the gateway rolled sandboxes back; a single-replica `strict-local` class brought it to about 2.5 minutes, of which the copy itself (`workspace-init`) took 111 s. With the slimmed images (2.7 GB, about 62,000 files; [prefix layout](IMAGES.md#prefix-layout)) the copy takes 69 s on the same class; a 2-replica class is not yet measured with them:

```yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: research-workspace
provisioner: driver.longhorn.io
reclaimPolicy: Retain
allowVolumeExpansion: true
volumeBindingMode: WaitForFirstConsumer
parameters:
  numberOfReplicas: "1"
  dataLocality: strict-local          # the one replica on the sandbox's node
  staleReplicaTimeout: "30"
  fsType: ext4
  recurringJobSelector: '[{"name":"research-snapshot","isGroup":false},{"name":"research-backup","isGroup":false}]'
```

Use it for the gateway's `server.workspaceStorageClass` (step 5). The trade-off: a workspace has no second replica, so losing its node's disk loses the workspace back to its last backup; the recurring snapshots and backups of 2.2 still apply. The research images keep their Python environment out of `/sandbox` (B11, decided by the owner on 2026-10-26): a new workspace receives only a small layer over the image's read-only base, so nothing large is seeded ([the environment outside the workspace](IMAGES.md#the-environment-outside-the-workspace-b11)).

Size: about 100 GiB for the app and 200 GiB for the pool ([D92](KUBERNETES.md#first-deployment-scope-and-proofs)), 1 GiB for the manager, and the workspace default for the research data and runtime installs: the base's 2.65 GB stay in the image and the layer is 3.3 MB, so the default no longer carries the environment (a workspace seeded from an earlier image keeps its whole prefix, about 5.2 GB before headroom, and its own claim size).

Verify: a 1 Gi test PVC reaches `Bound`; `kubectl get pv -o custom-columns=NAME:.metadata.name,RECLAIM:.spec.persistentVolumeReclaimPolicy` shows `Retain` for it. Delete the PVC, confirm the PV stays `Released`, then remove the PV and the Longhorn volume by hand.

### 2.2 Recurring snapshot and backup off the cluster

Longhorn's backups go to a target outside the cluster (D92, amended 2026-10-27): an NFS export or an S3 store on another machine. Not to a Garage that runs in this cluster on Longhorn volumes: losing the cluster's storage would lose the backups with the data. Garage holds the artifacts and checkpoints (step 6). If you already have a backup target, check it (`kubectl -n longhorn-system get backuptargets.longhorn.io` shows it `AVAILABLE`) and reuse it; otherwise set one in the Longhorn UI under Backup and Restore, or through the Helm `defaultBackupStore` values:

- NFS: `nfs://<backup-host>:/<export>/longhorn`.
- S3 outside the cluster (a Garage elsewhere, for example): a bucket and key for backups alone, a credential Secret in `longhorn-system` (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_ENDPOINTS`, and `AWS_CERT` only for a private CA; created from files, not literals), and the target `s3://<bucket>@<region>/` (the trailing `/` is required). Garage needs path-style access: leave `VIRTUAL_HOSTED_STYLE` unset.

A backup is not encrypted unless the volume is (Longhorn volume encryption) or the target is. The control volume holds the runtime's credential file and the research volumes hold research data: decide whether the target may hold them in the clear, and record the decision.

```yaml
apiVersion: longhorn.io/v1beta2
kind: RecurringJob
metadata: {name: research-snapshot, namespace: longhorn-system}
spec: {task: snapshot, cron: "0 */6 * * *", retain: 8, concurrency: 2}
---
apiVersion: longhorn.io/v1beta2
kind: RecurringJob
metadata: {name: research-backup, namespace: longhorn-system}
spec: {task: backup, cron: "30 2 * * *", retain: 14, concurrency: 1}
```

The schedule is a starting point (snapshots every six hours, one backup a night); tune it to the write rate and the target's capacity. The class applies the jobs to volumes created from it, so create the bundle's PVCs after this step. A volume created earlier needs the jobs added to it in the Longhorn UI.

Verify: the target shows `Available` in Longhorn; after the first run, `kubectl -n longhorn-system get backups.longhorn.io` lists a backup per volume; restore one into a scratch volume and mount it before relying on it (the restore drill belongs in the backup runbook, backlog). A backup is crash-consistent, not application-consistent: for SQLite it relies on the database's journal. Take a manual snapshot before each migration or image change.

Rollback: remove the jobs with `kubectl delete recurringjob`; backups already on the target stay until you delete them in Longhorn. Never delete a backup target that holds the only copy.

## 3. Kata on the amd64 nodes

```sh
talosctl -n <kata-node> get extensions                 # kata-containers 3.32.0 listed
talosctl -n <kata-node> ls /dev/kvm                    # KVM present (VM nodes need nested virtualization)
talosctl -n <kata-node> read /sys/kernel/security/lsm  # informational: Landlock on the host kernel
kubectl get nodes -L kubernetes.io/arch -o wide
```

Label the Kata-capable amd64 nodes (the label must match the RuntimeClass `scheduling.nodeSelector`), and the large node for the `crypto-base` profile's selector:

```sh
kubectl label node <kata-node> example.org/kata-capable=true
kubectl label node <large-node> research.example.org/capacity=large
```

Apply [the RuntimeClass](../examples/kubernetes/runtimeclass-kata.yaml) after replacing its placeholder node label and checking `overhead.podFixed` against what Kata uses on these nodes. It must carry `openshell.ai/sandbox-attachable: "true"`, or OpenShell refuses it at sandbox creation.

```sh
kubectl apply -f examples/kubernetes/runtimeclass-kata.yaml   # a copy with your label
kubectl get runtimeclass kata -o jsonpath='{.metadata.labels}{"\n"}{.handler}{"\n"}'
```

Smoke pod (pull the `minimal` image by its digest; any amd64 image with `uname` works):

```yaml
apiVersion: v1
kind: Pod
metadata: {name: kata-smoke, namespace: research-runtimes}
spec:
  runtimeClassName: kata
  restartPolicy: Never
  nodeSelector: {kubernetes.io/arch: amd64, example.org/kata-capable: "true"}
  imagePullSecrets: [{name: ghcr-pull}]
  containers:
    - name: smoke
      image: ghcr.io/regenscheid/sandbox-crypto/minimal@sha256:<digest>
      command: ["sh", "-c", "uname -r; grep -m1 hypervisor /proc/cpuinfo >/dev/null && echo hypervisor-flag"]
```

Verify: `kubectl -n research-runtimes logs kata-smoke` prints a kernel release that does not end in `-talos` (a Kata guest kernel), and `hypervisor-flag`; the Pod's node is `<kata-node>`. Repeat on every Kata node. A `-talos` release means the pod ran on plain runc: stop and fix the handler or the extension before going on. The Cloud Hypervisor handler `kata` is the only one on Talos 1.13. This host-side check does not prove the guest has the Landlock ABI 3 and seccomp notification that OpenShell requires; the first sandbox in step 9 does, because OpenShell fails closed without them ([isolation](KUBERNETES.md#sandbox-isolation)).

Verified in the test deployment on four amd64 nodes: the smoke Pod printed the guest kernel `6.18.35` (no `-talos` suffix) and `hypervisor-flag`. The namespace's PodSecurity `restricted` level only warns about the smoke Pod; it runs. An OpenShell sandbox under Kata then passed the runtime bootstrap, so the guest has what OpenShell 0.1.5 needs; its process ran as uid 10001 with `no_new_privs`, a seccomp filter and no capabilities, and the worker recorded tier 3 with the kernel `separate`.

Rollback: `kubectl delete pod kata-smoke`; `kubectl delete runtimeclass kata` (no sandbox may exist); `kubectl label node <node> example.org/kata-capable-` removes a label.

### 3.1 Guest kernel override (while the extension ships Kata 3.32.0)

Kata 3.32.0's guest kernel 6.18.35 has CVE-2026-53381, a virtio-fs use-after-free that an OpenShell sandbox trips at startup: the VM's agent dies and the shim stops the VM about 35 s after it boots, deterministically on some hosts and intermittently on others (found 2026-10-25 with Kata's console; `virtiofsd` without `--announce-submounts` does not avoid it). Kata 4.3.1's guest kernel (6.18.56) fixes it, with the extension's runtime, agent and rootfs unchanged: 9 of 9 sandboxes started where 0 of 13 had. Until a Talos release ships Kata 4.3 or newer, boot that kernel instead:

1. **Deliver the kernel.** Extract `opt/kata/share/kata-containers/vmlinux-6.18.56-208` from `kata-static-4.3.1-amd64.tar.zst` (the Kata release asset; no checksum file is published, so record the SHA-256 you downloaded), put it in a small private image, and run a DaemonSet on the Kata nodes that copies it to `/var/lib/kata-kernel/` through a `hostPath` (its namespace needs `pod-security.kubernetes.io/enforce=privileged`, as Longhorn's does). Verify: `talosctl -n <node> ls /var/lib/kata-kernel`.
2. **Point the `kata` handler at a copy of the configuration.** The extension's `/usr/local/share/kata-containers/configuration.toml` is read-only. Write a copy with one changed line, `kernel = "/var/lib/kata-kernel/vmlinux-6.18.56-208"`, to `/var/lib/kata-containers/configuration.toml` through `machine.files`, and set the handler's `ConfigPath` to it in `/etc/cri/conf.d/20-customization.part`:

   ```toml
   [plugins."io.containerd.cri.v1.runtime".containerd.runtimes.kata.options]
     ConfigPath = "/var/lib/kata-containers/configuration.toml"
   ```

   **Replace `machine.files` as a whole**, with a JSON patch (`[{"op": "replace", "path": "/machine/files", "value": [...]}]`, integer `permissions`), keeping the node's other entries: Talos's strategic merge appends `machine.files` entries, and a second entry for the same path makes `writeUserFiles` fail at boot (`EtcFileSpecs ... already exists`), after which the node comes up NotReady with no `cri` service. Apply with `--mode=reboot` (the CRI part needs one); dry-run first.
3. **Verify** with the smoke Pod above (`uname -r` prints `6.18.56`), then an OpenShell sandbox (step 9 or a throwaway `openshell sandbox create`), which must reach `Ready` in under a minute.
4. **Remove the override** (restore `machine.files` without the two entries, delete the DaemonSet) when the extension's Kata is 4.3 or newer; a frozen copy of its configuration would otherwise outlive its defaults.

Kata's console, for the next guest-side problem: a second handler whose configuration sets `enable_debug = true` in `[hypervisor.clh]`, `[agent.kata]` and `[runtime]`, selected by its own RuntimeClass, plus containerd at `[debug] level = "debug"` on that node (the shim writes the guest console only when started with `-debug`); the lines appear in `talosctl logs cri` as `vmconsole=`, and at that volume the log wraps within minutes, so stream it (`talosctl logs cri -f`) while reproducing.

## 4. The Agent Sandbox controller

OpenShell 0.1.14 needs the Agent Sandbox controller and its CRDs before the chart; the chart installs neither ([OpenShell setup](https://docs.nvidia.com/openshell/kubernetes/setup)). Pin **v1.0.3**, the release OpenShell 0.1.14's own e2e scripts use (as those of 0.1.5 to 0.1.12 did); its controller image is multi-arch, so it runs on either kind of node. Apply it server-side:

```sh
kubectl apply --server-side -f https://github.com/kubernetes-sigs/agent-sandbox/releases/download/v1.0.3/sandbox.yaml
kubectl -n agent-sandbox-system get pods
kubectl get crd sandboxes.agents.x-k8s.io
```

A `kubectl apply --dry-run=server` of the manifest fails on a first install, because the manifest's own namespace does not exist yet; skip it or create the namespace first.

Verify: the controller Pod is `Running` and the CRD is `Established`. After any in-place upgrade of Agent Sandbox, restart the OpenShell gateway so it detects the served API again.

Rollback: `kubectl delete -f` the same manifest, only while no `Sandbox` exists: deleting the CRD deletes every Sandbox object and may garbage-collect its workspace PVC.

## 5. OpenShell 0.1.14

The cluster's CNI must enforce ingress and egress NetworkPolicy in every sandbox namespace (Flannel with kube-network-policies does; step 10 proves it). Use cert-manager for the chart's PKI so you can issue client certificates from its CA ([managing certificates](https://docs.nvidia.com/openshell/kubernetes/managing-certificates)). The values carry [the gateway fragment](../examples/kubernetes/gateway-driver.toml); the test deployment confirmed these keys on chart 0.1.5 (`oci://ghcr.io/nvidia/openshell/helm-chart`, appVersion 0.1.5), and chart 0.1.14, named `openshell` and published at `oci://quay.io/ai-openshell/charts/openshell` since 0.1.10, keeps every one of them (with these values and step 7's, it renders the `gateway.toml` charts 0.1.10 and 0.1.12 did, the image tags apart):

```yaml
# openshell-values.yaml (private)
certManager:
  enabled: true
  serverDnsNames: [openshell.openshell.svc.<cluster-domain>]   # only on a cluster domain other than cluster.local
global:
  image: {tag: "0.1.14"}              # one release for gateway, supervisor and sandbox runtime; registry quay.io (the chart default)
server:
  grpcEndpoint: https://openshell.openshell.svc:8080   # what supervisors dial; see below
  dataStorageClass: research-retain   # the gateway's own PVC
  dataStorageSize: 1Gi
  sandboxNamespace: research-runtimes
  sandboxImagePullSecrets: [{name: ghcr-pull}]
  workspaceDefaultStorageSize: 20Gi
  workspaceStorageClass: research-workspace
  defaultRuntimeClassName: kata
  drivers:
    kubernetes:
      allowDriverConfig: true
      resourceAdmission: {enabled: true}
```

The supervisors dial `server.grpcEndpoint`, whose chart default is `https://openshell.openshell.svc.cluster.local:8080`. On a cluster whose domain is not `cluster.local` that name does not resolve and the supervisors cannot reach the gateway (their log says `log push connect failed`). The `.svc` form resolves through the supervisor Pod's search domains on any cluster, and the chart's server certificate covers `openshell.openshell.svc`; adding `openshell.openshell.svc.<cluster-domain>` to `certManager.serverDnsNames` covers the fully qualified name as well. The `dataStorageSize` above is illustrative.

```sh
helm show chart oci://quay.io/ai-openshell/charts/openshell --version 0.1.14     # confirm appVersion
helm template openshell oci://quay.io/ai-openshell/charts/openshell --version 0.1.14 -n openshell \
  -f openshell-values.yaml --set agentSandbox.preflight.enabled=false \
  | grep -n -i 'allow_driver_config\|runtime_class\|resource_admission\|enable_gateway_service_routing\|image:'
helm upgrade --install openshell oci://quay.io/ai-openshell/charts/openshell --version 0.1.14 \
  -n openshell -f openshell-values.yaml
kubectl -n openshell rollout status statefulset/openshell
```

These commands are the first install's. On a release that already runs, follow the upgrade's own order below: by step 8 its values also hold the middleware's registration, which `openshell-values.yaml` alone would drop.

Leave the gateway's `allowed_pod_labels` empty (0.1.14's default): the worker sets no label on a sandbox's Pods, and a job sandbox's label is on the OpenShell sandbox itself ([why](KUBERNETES.md#gateway-settings-for-profile-placement)).

The gateway refuses to start without user authentication (since 0.1.6): OIDC, mTLS user or operator authentication, or `gateway_jwt`. The chart always renders `[openshell.gateway.gateway_jwt]`, and with the chart's client CA and no OIDC the gateway turns mTLS user authentication on by itself, so these values need no auth setting; never set `server.auth.allowUnauthenticatedUsers` or `[openshell.gateway.auth] allow_unauthenticated_users` on this cluster. A sandbox's workload Pod opens the control connection to its supervisor Pod (since 0.1.6), through a per-sandbox Service `os-supervisor-<id>` and a NetworkPolicy `os-control-<id>` that the gateway creates in the sandbox namespace and deletes with the sandbox; the bundle's NetworkPolicies there select only its checkpoint Jobs' Pods, and since NetworkPolicies add up, OpenShell's admits the flow beside any default-deny in that namespace. The CNI must also let the kubelet's readiness probes reach the supervisor Pods.

The chart's other defaults suit the platform as they are. The gateway's Prometheus listener stays on (`metrics.enabled`, default `true`, with `service.metricsPort` 9090; the port is no longer the switch, and `0` or `false` there fails to render). Gateway-mediated sandbox service URLs and HTTP/WebSocket forwarding stay off, the chart's default (`gatewayConfig."openshell.gateway".enable_gateway_service_routing: false`): the worker and the runtime manager reach sandboxes only through `sandbox exec`, `upload` and the SSH configuration (`sandbox ssh-config`), which the setting does not govern, and nothing in the platform exposes a sandbox service. The images are pulled from `quay.io/ai-openshell/<name>`; a mirror set in `global.image.registry` serves them as `<mirror>/ai-openshell/<name>`. The Kubernetes driver's `supervisor_runtime_class_name` (the RuntimeClass of the supervisor Pods, set only by the gateway's administrator and never inherited from the workload) stays unset: the supervisor Pods run under the cluster's default runtime, as before. Kubernetes 1.33 is the oldest release OpenShell 0.1.14 is tested on.

Since chart 0.1.11 the gateway's container has a read-only root filesystem. The chart mounts what the gateway writes (its database's PVC at `/var/openshell`, and an `emptyDir` each at `/var/lib/openshell-state` and `/tmp`), and the middleware's CA is only read, from its ConfigMap, so these values need nothing more; a site value that makes the gateway write elsewhere (an `[openshell.gateway.ocsf_log] path` of its own, say) needs a volume there (`server.extraVolumes`, `server.extraVolumeMounts`). The chart sets no CPU or memory requests or limits (0.1.11's defaults were withdrawn in 0.1.12): set `resources` for a gateway that should have them. The gateway merges `*.toml` drop-ins from a `gateway.d` directory beside its `--config` file since 0.1.12; the chart mounts `gateway.toml` alone, and none should be added beside it, since a list in a drop-in replaces the middleware's registration whole. The Kubernetes driver's warm pools (0.1.12) serve only sandbox templates that ask for one (`--ready-within` and `--max-burst`; 0.1.14 took the gateway's switch away), and the worker and the manager create every sandbox without a template. A gateway that stops waits up to 30 s for open streams, such as the worker's connections to its kernels, and the chart gives its Pod 60 s to end (0.1.13).

<a id="upgrading-from-0112"></a>**Upgrading from 0.1.12.** Run once, on the test cluster on 2026-12-26: the gateway was down 58 seconds, every check below held, and all six sandboxes moved to 0.1.14's supervisor within 40 seconds each. It is for a gateway on 0.1.12; an older one goes there first. Two things are new:

- **The security fixes are in the supervisor.** 0.1.13 closes two ways past a policy's rules ([what changed](OPENSHELL-EVALUATION.md#v0114-2026-12-25)), both in the supervisor that checks a sandbox's traffic. A sandbox has them once it runs on a 0.1.14 supervisor, not once the gateway is upgraded. The agent runtime and the connector sandboxes need them, since only they have MCP endpoints (step 6).
- **A new sandbox keeps its files in another place**: in the directory `sandbox` of its claim, no longer at the claim's root ([workspace checkpoints](KUBERNETES-BUNDLE.md#workspace-checkpoints)). A sandbox made earlier keeps its place for good. 0.1.12 cannot start a sandbox made under 0.1.14, so create nothing that matters until the upgrade is accepted.

Before the day, show that Kata keeps files in such a place. OpenShell mounts the directory with `subPath`, which [Kata's documentation](https://github.com/kata-containers/kata-containers/blob/3.32.0/docs/Limitations.md) calls unsupported. By its source, Kata 3.32.0 shares the directory the kubelet hands it, as it shares a whole claim, and the test cluster bore that out on 2026-12-26: the Pod below ended `Succeeded` both times and the second log had two lines, with the Kata and Cloud Hypervisor of Talos v1.13.12. Run it again on a cluster of your own, since no test of it was found in either project; with the sandboxes' storage class and a research image:

```yaml
# subpath-check.yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: subpath-check, namespace: research-runtimes}
spec:
  accessModes: [ReadWriteOnce]
  storageClassName: research-workspace                # the release's server.workspaceStorageClass
  resources: {requests: {storage: 1Gi}}
---
apiVersion: v1
kind: Pod
metadata: {name: subpath-check, namespace: research-runtimes}
spec:
  runtimeClassName: kata
  restartPolicy: Never
  automountServiceAccountToken: false
  imagePullSecrets: [{name: ghcr-pull}]
  securityContext: {runAsUser: 10001, runAsGroup: 10001, runAsNonRoot: true, fsGroup: 10001, fsGroupChangePolicy: OnRootMismatch, seccompProfile: {type: RuntimeDefault}}
  volumes: [{name: workspace, persistentVolumeClaim: {claimName: subpath-check}}]
  initContainers:
    - name: seed                                      # as OpenShell's workspace-init: the sandbox user, group 0
      image: <minimal>@sha256:...
      command: [sh, -c, "test -d /volume/sandbox || mkdir -m 0700 /volume/sandbox"]
      securityContext: {runAsGroup: 0, allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}}
      volumeMounts: [{name: workspace, mountPath: /volume}]
  containers:
    - name: agent
      image: <minimal>@sha256:...
      command: [sh, -c, "echo kept >> /sandbox/kept && sync && cat /sandbox/kept"]
      securityContext: {allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}}
      volumeMounts: [{name: workspace, mountPath: /sandbox, subPath: sandbox}]
```

```sh
try() {
  kubectl apply -f subpath-check.yaml
  kubectl -n research-runtimes wait pod/subpath-check --for=jsonpath='{.status.phase}'=Succeeded --timeout=300s
  kubectl -n research-runtimes logs subpath-check -c agent
}
try                                                          # one line, "kept"
kubectl -n research-runtimes delete pod subpath-check
try                                                          # two lines
kubectl patch pv "$(kubectl -n research-runtimes get pvc subpath-check -o jsonpath='{.spec.volumeName}')" \
  -p '{"spec":{"persistentVolumeReclaimPolicy":"Delete"}}'    # the class would keep the volume
kubectl delete -f subpath-check.yaml
```

If the Pod does not end `Succeeded`, or the second log has one line, do not upgrade. 0.1.13 is no way out: it has the same layout, and no setting brings the old one back. An admission policy of your own in the sandbox namespace must let the init container run with group 0 (Pod Security's `restricted` level does).

Then, in this order:

1. **Values.** `helm -n openshell get values openshell -o yaml > openshell-values-live.yaml`, with `global.image.tag: "0.1.14"` set in it. The chart and the tag move together: chart 0.1.14 with the tag left at 0.1.12 runs 0.1.12's images. Render with exactly that file (`helm template openshell oci://quay.io/ai-openshell/charts/openshell --version 0.1.14 -n openshell -f openshell-values-live.yaml --set agentSandbox.preflight.enabled=false`) and compare its `gateway.toml` with the live one (`kubectl -n openshell get configmap openshell-config -o yaml`): only the tags of `sandbox_runtime_image` and `supervisor_image` differ. The gateway's Pod differs in its image and its `terminationGracePeriodSeconds` (60, from 30). Never apply the rendering: it carries a new random credential-storage key.
2. **A quiet time.** No agent run is under way, and `$OPENSHELL_EXEC sandbox list` (the helper of step 10) shows no sandbox `Starting`, `Stopping` or `Suspending`: the gateway repeats such a step when it starts, and a sandbox that was starting gets new Pods. Kernels and background jobs may run on, since steps 3 to 5 leave their sandboxes alone, **but only for about ten minutes without a gateway**. Only the gateway renews a sandbox's session tokens (`ttl_secs = 3600` in both releases' `gateway.toml`, renewed at about 80 % of their life), and a supervisor cannot renew a token that has run out: its runtime then freezes the workload and kills its processes 30 s later. By that renewal code a sandbox has between 12 and 60 minutes left when the gateway stops, so after about 12 minutes the first of them can lose its work and after an hour all of them have (read in the source of 0.1.10, 0.1.12 and 0.1.14; not reproduced). Files, installed packages and the sandbox itself are not affected. So keep steps 3 and 4 short: render and compare the values before the stop, and, unless the gateway's node has run 0.1.14 already, read the image onto it first, since that pull would otherwise fall inside the outage. The Pod below only prints the release and ends; it mounts nothing, and the node is where `openshell-0` runs now, which its data volume keeps it on (`kubectl -n openshell get pod openshell-0 -o jsonpath='{.spec.nodeName}{"\n"}'`).

   ```yaml
   # gateway-image-pull.yaml
   apiVersion: v1
   kind: Pod
   metadata: {name: gateway-image-pull, namespace: openshell}
   spec:
     nodeName: <the node openshell-0 runs on>
     restartPolicy: Never
     automountServiceAccountToken: false
     containers:
       - name: pull
         image: quay.io/ai-openshell/gateway:0.1.14           # the image's own entrypoint
         args: ["--version"]
         securityContext: {allowPrivilegeEscalation: false, runAsNonRoot: true, capabilities: {drop: [ALL]}, seccompProfile: {type: RuntimeDefault}}
   ```

   ```sh
   kubectl apply -f gateway-image-pull.yaml
   kubectl -n openshell wait pod/gateway-image-pull --for=jsonpath='{.status.phase}'=Succeeded --timeout=600s
   kubectl -n openshell logs gateway-image-pull                # openshell 0.1.14
   kubectl delete -f gateway-image-pull.yaml
   ```

   From here until the upgrade is accepted, create and delete no environment and start no agent run but the checks'.
3. **Stop and snapshot the gateway.** Stop the runtime manager (`kubectl -n research scale deploy/<name>-runtime-manager --replicas=0`), keep the pool running (the 0.1.5 paragraph below says why), and stop the gateway (`kubectl -n openshell scale statefulset/openshell --replicas=0`). Once its Pod is gone, snapshot its data volume (`openshell-data-openshell-0`) — that one alone, since every minute here is a minute of the outage above; the platform's own volumes are snapshotted in step 5, the step that changes its images. An upgrade given up here needs the gateway and the manager back at `--replicas=1`. 0.1.14 leaves the database's tables as they are, so the gateway's snapshot is for a damaged database, not the way back.
4. **The gateway.** `helm upgrade openshell oci://quay.io/ai-openshell/charts/openshell --version 0.1.14 -n openshell -f openshell-values-live.yaml`, without `--reuse-values`, then `kubectl -n openshell rollout status statefulset/openshell --timeout=5m`. Do not wait longer than that: the sandboxes' tokens are running down. If the Pod is not `Ready` by then, roll the gateway back at once ([a gateway that does not serve](#a-gateway-that-does-not-serve)) and find the cause with the sandboxes safe. Otherwise check that its log shows no `middleware registration failed`, that every sandbox that was `Ready` is `Ready` again (they read `Provisioning` for about 20 s in the last upgrade), and that a command runs in one sandbox of each supervisor release (`$OPENSHELL_EXEC sandbox exec -n <sandbox> --no-tty --no-login-shell -- true`). They still run their old supervisors; by the source, 0.1.14 serves 0.1.10's and 0.1.12's. Go on only when all of this holds: the new worker does not become ready while it cannot reach a sandbox it left running.
5. **The platform.** Snapshot the platform's volumes now, as before every change of images ([rollback points](#order-of-the-rollback-points)); the sandboxes have their gateway back, so this takes as long as it needs. Then render and apply this revision's bundle with its trusted images (`trusted-worker`, `trusted-app`), whose CLI is 0.1.14, together, as in step 8; that starts the runtime manager again. An earlier worker image cannot checkpoint or restore a workspace in its new place. The new worker finds the running kernels and jobs again. While the pool's Pod restarts there is no middleware, so the sandboxes' web requests are refused, and a download that starts then fails.
6. **The agent runtime**, the first sandbox made under 0.1.14: `request replace` in the manager's Pod ([bootstrap](KUBERNETES-BUNDLE.md#bootstrap-the-agent-runtime)) makes it anew; research an agent had not finished waits for the user's Resume. With `[connectors]`, `request replace-connector --project P` does the same for each project's connector. Check that `request status` shows it connected, that its supervisor is 0.1.14's (the command below), and that the agent answers and calls an MCP tool. A sandbox that ends in `Error` with `WorkspaceInitFailed` could not prepare its workspace: its Pod's `workspace-init` container logged why. Then make a throwaway environment in a throwaway project, write a file in it, suspend it as in step 7, and find the file at its next use; with `[checkpoint]`, also checkpoint it and restore that into a second one. Delete both.
7. **The research sandboxes**, one at a time, each when it suits its work. A sandbox takes the gateway's supervisor and runtime when it is stopped and started; until then it runs on with its old ones. One still on 0.1.10's supervisor moves to 0.1.14's in the same single step. (On the test cluster, on 2026-12-25, these are five sandboxes, four of them on 0.1.10's.) The stop ends every process in the sandbox: background jobs, shell calls, and kernels with all they hold in memory. Its files and installed packages stay, and so do its ID, its host key and the place of its workspace. So let its jobs end, save what only a kernel holds, and ask the worker to suspend the environment (the command below). It answers `"suspended":true`; with `false` the environment is in use and still runs, so try again later. Its next use starts the sandbox, or `$OPENSHELL_EXEC sandbox start <sandbox>` does. Check then that it is `Ready`, that its supervisor is 0.1.14's, and that its files are there. A research sandbox has no MCP or GraphQL rules, so neither of the two weaknesses reaches it while it waits for its turn.

The upgrade is accepted when these checks have passed. Then environments may be created again. The commands of steps 6 and 7:

```sh
# Each supervisor's release. The Pod's name is os-supervisor-<sandbox ID>.
kubectl -n research-runtimes get pods -l openshell.ai/component=supervisor \
  -o custom-columns='NAME:.metadata.name,IMAGE:.spec.containers[*].image'

# Each environment's ID beside its sandbox: `sandbox list` gives names (ss-...), the suspend
# below takes IDs. This reads without taking the pool's lock, so it runs while the pool runs.
kubectl -n research exec deploy/<name>-pool -c worker -- \
  sandbox-science-worker environments list --settings /private/worker.toml

# Suspend an environment through the worker, which leaves one in use alone.
kubectl -n research exec -i deploy/<name>-app -c workspace -- python3 - <environment> <<'EOF'
import ssl, sys, urllib.request
ctx = ssl.create_default_context(cafile="/private/worker-ca.crt")
req = urllib.request.Request(
    f"https://<name>-worker.research.svc:8100/v1/environments/{sys.argv[1]}/suspend", data=b"",
    headers={"Authorization": "Bearer " + open("/private/worker-token").read().strip()})
print(urllib.request.urlopen(req, context=ctx).read().decode())
EOF
```

<a id="a-gateway-that-does-not-serve"></a>**Going back from a gateway that does not serve** (it crashes at start, cannot pull its image, or is not `Ready` within step 4's five minutes). Then the platform is still the earlier one, so none of the numbered steps below are needed: only the gateway goes back, and the pool keeps running throughout, as in step 3.

```sh
helm -n openshell history openshell                      # the revision before the upgrade
helm -n openshell rollback openshell <revision>
kubectl -n openshell get pod openshell-0 \
  -o jsonpath='{.spec.containers[?(@.name=="openshell-gateway")].image}{"\n"}'
# Still 0.1.14? Then delete the Pod, which Kubernetes does not replace by itself while it
# is not Ready (a "forced rollback"; kubernetes/kubernetes#67250).
kubectl -n openshell delete pod openshell-0
kubectl -n openshell rollout status statefulset/openshell --timeout=5m
```

Then repeat step 4's checks, with the image reading `0.1.12`. The sandboxes' tokens are running down all this while (step 2), so do this before looking for the cause.

**Going back from a gateway that works.** Not tried either. By its documentation and source, OpenShell allows it on the live database, and only the sandboxes made under 0.1.14 are lost. Keep this order, which never has the gateway and the pool down together: the earlier bundle restarts the pool while the 0.1.14 gateway still serves it, and the gateway is replaced afterwards, with the pool up. (A 0.1.12 gateway exits at start while the pool's middleware has no ready endpoint, so with both down neither comes up, seen on the cluster on 2026-11-08; the 0.1.5 paragraph below has the remedy.) In this order:

1. Copy what you need out of every sandbox made under 0.1.14, then delete those environments. 0.1.12 has no command to start them, and a checkpoint of one restores only into a sandbox made by 0.1.13 or later.
2. Apply the earlier bundle with its trusted images, by the rules for the platform's own volumes ([rollback points](#order-of-the-rollback-points)).
3. `helm -n openshell rollback openshell <revision>`, the revision before the upgrade (`helm -n openshell history openshell`), then the checks of step 4. Do not restore the gateway's snapshot for this: supervisors renew their tokens, and a gateway restored to an earlier time refuses the new ones (`reason:stale_identity`; the 0.1.5 paragraph below has the remedy).
4. Replace the agent runtime (`request replace`) and each connector.
5. A research sandbox that was only stopped and started under 0.1.14 kept its Pod template, so 0.1.12 can start it. Suspend and start it once more, as in step 7, to put it back on 0.1.12's supervisor.

<a id="5-openshell-0112"></a>**Upgrading from 0.1.10.** Run on the test cluster on 2026-12-13 in this order, which comes from the two releases' source and notes, the chart rendered with the values above, and the upgrade as babbage's lab ran it ([qualification](OPENSHELL-EVALUATION.md#v0112-qualification-2026-12-12)). It is for a gateway on 0.1.10 (the StatefulSet's image tag tells): from an earlier release the paragraphs below go one release at a time, and a direct step to 0.1.12 has been run only on babbage's VM driver. Upgrade the chart (`--version 0.1.12`, `global.image.tag: "0.1.12"`) together with the bundle and trusted images of a revision that pins 0.1.12, in this order:

1. Start from the values the release runs with: `helm -n openshell get values openshell -o yaml > openshell-values-live.yaml`, with `global.image.tag: "0.1.12"` set in it. `openshell-values.yaml` alone lacks what step 8 added from the generated `gateway/openshell-values-middleware.yaml` (the middleware's registration and its CA's mount), and that directory is deleted by now. Render with exactly that file (`helm template openshell oci://quay.io/ai-openshell/charts/openshell --version 0.1.12 -n openshell -f openshell-values-live.yaml --set agentSandbox.preflight.enabled=false`) and compare its `gateway.toml` with the live one (`kubectl -n openshell get configmap openshell-config -o yaml`): only the tags of `sandbox_runtime_image` and `supervisor_image` differ, and the middleware's registration is there as before (the chart writes it as `middleware = [{ ... }]` under `[openshell.supervisor]`). Beside the image tags, the gateway's workload differs in the container's `readOnlyRootFilesystem: true` and its `/tmp` volume (`gateway-tmp`) alone. The rendering is for reading: `helm template` cannot look up the release's Secrets, so it carries a new random credential-storage key, which must never be applied.
2. Check that each running sandbox has an SSH identity: `openshell sandbox get <name> -o json` shows a `host_key_fingerprint` that is not empty (`SHA256:...`; the field is printed empty for a sandbox without one). The 0.1.12 CLI in the new trusted images checks a sandbox's host key against it at every upload and executor connection, and refuses a sandbox that has none (`SSH refused: the gateway published no host key fingerprint ...`). A sandbox started under 0.1.10 has one; one still on a supervisor from before (never stopped since 0.1.7, say) gets one when it is stopped and started, which ends its kernels: do that now, at a time of your choosing, instead of finding it refused after step 5.
3. Keep the pool running, and snapshot the gateway's data volume (`openshell-data-openshell-0`) with the gateway stopped (`kubectl -n openshell scale statefulset/openshell --replicas=0`; step 4 starts it again, and an upgrade given up before step 4 needs `--replicas=1` by hand), immediately before the upgrade: 0.1.12 applies migration `011` (two indexes on `objects`, and a rewrite of the shared supervisor's retired assignments, of which this deployment has none), and 0.1.10 then refuses the database (`migration 11 was previously applied but is missing in the resolved migrations`, as babbage's lab saw), so going back means `helm rollback` and restoring that snapshot. From the snapshot until the upgrade is accepted, create and delete no environment and start no job: a restored 0.1.10 gateway does not know a sandbox made since (it is missing from `sandbox list`) and refuses a supervisor whose token was refreshed since (`reason:stale_identity`), whose remedy is the 0.1.5 paragraph's below.
4. `helm upgrade openshell oci://quay.io/ai-openshell/charts/openshell --version 0.1.12 -n openshell -f openshell-values-live.yaml`, without `--reuse-values`, which would keep chart 0.1.10's computed defaults; then `kubectl -n openshell rollout status statefulset/openshell`, and the gateway's log shows no `middleware registration failed`. Only the gateway's Pod restarts; a running sandbox keeps its 0.1.10 supervisor and runtime until it is next stopped and started. Until step 5 the worker and the manager still run the 0.1.10 CLI, which the 0.1.12 gateway serves: its API gained calls and fields and lost none.
5. Then render and apply that revision's bundle with its trusted images (`trusted-worker`, `trusted-app`), whose CLI is 0.1.12, together. The bundle gives the manager's Pod the writable volume in which the CLI has kept host keys since 0.1.11, and has its copy init make the mount point with an option its images have (`--directories`): an earlier image fails that init, and under an earlier bundle the new CLI's upload of the runtime's files fails (`SSH known-hosts file: ...: Read-only file system`, as an emulation of the manager's mounts on babbage saw). The worker's CLI tree on the pool PVC needs no change.
6. Check, as after the earlier upgrades, that a new sandbox gets its `os-supervisor-<id>` Service and `os-control-<id>` NetworkPolicy and that the agent runtime reconnects to control; and that after the runtime's first start `kubectl -n research exec deploy/<name>-runtime-manager -- ls /private/xdg/openshell/known_hosts/<gateway>` lists the pin of its sandbox.

   What the cluster showed (2026-12-13): the snapshot and its off-cluster backup took about a minute; the 0.1.12 gateway was Ready 30 s after `helm upgrade`, logged no migration line, and once at start `warm template inventory unavailable error=supervisor pool is not ready` (warm pools stay off; it does not recur); every running sandbox's 0.1.10 supervisor reconnected within seconds, the sandboxes read `Provisioning` for about 20 s and then `Ready`; the worker's and manager's 0.1.10 CLI worked against the new gateway until step 5. After step 5 the manager pinned the runtime's key in its volume at its first upload, and after `request replace` held only the new runtime's pin; the worker's bridge reached sandboxes still on 0.1.10 supervisors, a fresh sandbox got the per-sandbox objects and a 0.1.12 supervisor, a deletion through the worker removed its pin, and a sandbox made under 0.1.10, stopped and started, came back on the 0.1.12 supervisor with its workspace, ID and host key.

**Upgrading from 0.1.7.** Upgrade the chart (`--version 0.1.10`, `global.image.tag: "0.1.10"`) together with the trusted images, whose CLI is 0.1.10, in this order:

1. Render first (`helm template` above) and check that the gateway, supervisor and sandbox images come from `quay.io/ai-openshell` at `0.1.10`, that `enable_gateway_service_routing = false` and the driver settings are rendered, and, with step 8's values file added (`-f`), that the middleware registration is too. Do not pass `--reuse-values`: it would keep the old `global.image.registry` (`ghcr.io/nvidia`) under the chart's new repositories (`ai-openshell/<name>`).
2. Keep the pool running, as below, and snapshot the gateway's data volume with the gateway stopped, immediately before the upgrade: 0.1.10 applies migration `010` (two indexes on the `objects` table, which block writes while they are built; on SQLite with a test deployment's few objects that takes no noticeable time), and 0.1.7 then refuses the database, so going back means `helm rollback` and restoring that snapshot, as from 0.1.7 to 0.1.5 below.
3. `helm upgrade` the release in place; the release keeps its name, and the chart's rename does not change it or its objects' names.
4. Then replace the trusted images (`trusted-worker`, `trusted-app`), whose CLI is 0.1.10. The provider profiles the gateway already holds keep their placement: `cloudflare-access`'s two credentials declare their headers (`auth_style: header`), which 0.1.8 and later require for any header but `Authorization`.
5. Check that a new sandbox gets its `os-supervisor-<id>` Service and `os-control-<id>` NetworkPolicy, as with 0.1.7, and that the agent runtime reconnects to control. The 0.1.10 gateway logs no migration line at info level, as 0.1.7 did not. It serves the 0.1.7 supervisors of running sandboxes, which reconnect at once; a sandbox gets the 0.1.10 supervisor when it is next stopped and started (`request replace` does this for the agent runtime), and the gateway refuses the retiring 0.1.7 supervisor once with `reason:stale_identity`, which needs nothing done.

**Upgrading from 0.1.5.** Upgrade the chart (`--version 0.1.7`, `global.image.tag: "0.1.7"`) together with the trusted images, whose CLI is 0.1.7: the gateway, supervisor and sandbox runtime images must be one release, since a 0.1.7 supervisor and an older runtime refuse each other's descriptors. Sandboxes created under 0.1.5 keep their old connection direction while they run and move to the new one when they are next stopped and started. Keep the pool running while the gateway restarts: the gateway exits "middleware registration failed" when the middleware Service has no ready endpoint, and the pool Pod is not Ready until its worker reaches the gateway, so with both down neither starts (seen on the cluster, 2026-11-08). Before the upgrade, snapshot the gateway's data volume with the gateway stopped (`openshell-data-openshell-0`, `sqlite:/var/openshell/openshell.db`): 0.1.7 migrates the database, and 0.1.5 then refuses to start ("migration 9 was previously applied but is missing in the resolved migrations"), so going back means `helm rollback` and restoring that snapshot. A sandbox whose supervisor token the 0.1.7 gateway refreshed after the snapshot is then refused by the restored gateway (`reason:stale_identity`, "gateway token does not match the active sandbox identity") and stays `Provisioning`; delete only that sandbox's supervisor Pod (`os-supervisor-<id>` in the sandbox namespace, never the Sandbox, the workload Pod or the workspace PVC): OpenShell suspends the sandbox, and its next start brings it back with a fresh identity and its workspace kept (seen on the cluster, 2026-11-08). Take the snapshot immediately before `helm upgrade`, so that as few renewals as possible fall between them. The 0.1.7 gateway logs no migration line at info level; after the upgrade, check that the sandboxes it starts have their `os-supervisor-<id>` Service and `os-control-<id>` NetworkPolicy (a sandbox moved from 0.1.5 keeps its old `os-boundary-<id>` Service as well). Check that every running environment's research image carries the worker's current native scheduler shim before replacing the trusted worker (the trusted-worker image has no compiler; [WORKER](WORKER.md)).

The rendered `gateway.toml` must show `allow_driver_config = true`, `default_runtime_class_name = "kata"` and resource admission enabled, as in the example fragment. `server.workspaceStorageClass` and the size are creation defaults for each sandbox's PVC. Keep the Helm values and the chart version with the site file. The middleware's registration is added to the gateway later, from the values file that step 7 generates, once the bundle runs (step 8).

**Copy the supervisors' client Secret into the sandbox namespace.** With `server.sandboxNamespace` other than the release namespace, chart 0.1.5 (and every later one to 0.1.14, whose PKI templates are the same) creates the supervisors' client Secret `openshell-client-tls` only in the release namespace, but the supervisor Pods mount it in the sandbox namespace and fail with `secret "openshell-client-tls" not found`. Copy it after the install, and again after each cert-manager renewal of it (yearly by default):

```sh
kubectl -n openshell get secret openshell-client-tls -o json \
  | jq '{apiVersion, kind, type, data, metadata: {name: .metadata.name}}' \
  | kubectl -n research-runtimes apply -f -
```

The gateway's `gateway-id` (default: the chart's fullname, `openshell`) is the label value that the bundle's `network.runtimes` peer must name: `openshell.ai/component = "supervisor"` and `openshell.ai/gateway-id = "<id>"`. Confirm it after the first sandbox (step 9).

### 5.1 The gateway CA and two client identities

The runtime manager and the worker each hold their own OpenShell CLI profile with a client certificate of their own. Without OIDC every certificate that chains to the gateway's client CA is platform admin on the gateway, and there is no revocation list; revoking one means replacing the CA ([R1](specs/kubernetes-runtime-bootstrap.md#decisions-2026-10-22)). Issue each with a distinct common name and no `operator` organizational unit:

```yaml
apiVersion: cert-manager.io/v1
kind: Certificate
metadata: {name: ss-manager-client, namespace: openshell}      # and ss-worker-client
spec:
  secretName: ss-manager-client-tls                            # and ss-worker-client-tls
  commonName: sandbox-science-manager                          # and sandbox-science-worker
  usages: [client auth]
  duration: 8760h
  renewBefore: 720h
  privateKey: {algorithm: ECDSA, size: 256}
  issuerRef: {name: openshell-ca-issuer, kind: Issuer}         # the chart's CA issuer (namespaced)
```

A renewed certificate changes the Secret, and the bundle copies Secret files only at Pod start (changed credentials need an intentional Pod recreation), so renew on a date you choose and recreate the Pod then.

Assemble one CLI profile per identity, with the keys the bundle expects ([Secrets](KUBERNETES-BUNDLE.md#prepare-existing-secrets-and-recovery-state)):

| Key | Content |
| --- | --- |
| `active-gateway` | exactly `<gateway>` |
| `gateway-metadata.json` | `{"name":"<gateway>","gateway_endpoint":"https://openshell.openshell.svc:8080","is_remote":false,"gateway_port":0,"auth_mode":"mtls"}`, the fields `openshell gateway add --local` writes (`gateway_port` 0 when the URL carries the port; `site` writes this file) |
| `gateway-ca.crt` | the `ca.crt` of the client Secret (`kubectl -n openshell get secret openshell-client-tls -o jsonpath='{.data.ca\.crt}' \| base64 -d`) |
| `gateway-tls.crt`, `gateway-tls.key` | the identity's own `tls.crt` and `tls.key` |

Step 7's `site` command writes these from each identity's `ca.crt`, `tls.crt` and `tls.key` (it checks that the certificate is signed by that `ca.crt` and the key is its own), so they need not be assembled by hand. The endpoint name must be one the gateway certificate covers. Use `https://openshell.openshell.svc:8080`: only the trusted manager and worker Pods use it, their search domains complete `.svc` on any cluster domain, and the chart's server certificate covers `openshell.openshell.svc` (confirm the Service name with `kubectl -n openshell get svc`, and add any other name to `certManager.serverDnsNames`). Keep the files on the operator's machine only until the Secrets are created (step 7). The manager's files go into its Secret (step 7); the worker's profile is not expanded from Secret keys, so its tree is placed on the pool PVC (step 7).

Verify, from the operator's machine with the chart's own admin client bundle over `kubectl -n openshell port-forward svc/openshell 8080:8080`: `openshell status` shows `Authenticated (mTLS transport)`. Test each new identity the same way against a copy of its profile. Both must authenticate; both did in the test deployment.

Rollback: `helm uninstall openshell -n openshell` leaves the PVCs of existing sandboxes and the Agent Sandbox objects; delete sandboxes through `openshell sandbox delete` first. Removing a client identity means replacing the client CA, which invalidates every identity.

## 6. Garage artifacts

Garage may run on another machine or in the cluster. In the cluster, give it a namespace of its own, one Pod per node with its data on a single-replica local class (Garage replicates; Longhorn should not again), its S3 port (3900) on a ClusterIP Service only, and a NetworkPolicy that admits the bundle's Pods (`app.kubernetes.io/part-of: <name>` in the bundle's namespace) to 3900 and the Garage Pods to each other on the RPC port. Two things to check on Longhorn: a volume with no recurring-job label joins Longhorn's `default` group, so if a default job backs up to a target that may not hold artifacts in the clear, give the class's `recurringJobSelector` an empty group of its own; and an in-cluster Garage needs its own copy outside the cluster (step 2.2 does not cover it), for example a nightly `rclone copy` (never `sync`, so a deletion does not propagate) through an rclone `crypt` remote, with the crypt passwords kept off the cluster.

One bucket and distinct keys per application (D94), with checkpoints in buckets of their own so that no checkpoint key can write artifact objects, and no key with the owner right (which includes lifecycle rules). The workspace writes the originals of user uploads itself, so its key needs write access too unless the deployment takes no uploads ([bundle](KUBERNETES-BUNDLE.md#prepare-existing-secrets-and-recovery-state)). Checkpoints use two buckets and three keys, four with restores ([workspace checkpoints](KUBERNETES-BUNDLE.md#workspace-checkpoints)): checkpoint Jobs write only the upload bucket, so a key leaked from the sandbox namespace cannot touch kept checkpoints; the worker only reads; restore Jobs only read the kept bucket (a leaked restore key can read every kept checkpoint, so create its Secret only for a restore if that matters); the operator's keeper key copies verified checkpoints into the kept bucket, removes old ones and expires old uploads, and never enters the cluster. In Garage "write" includes delete:

```sh
garage bucket create <instance>-artifacts
garage bucket create <instance>-checkpoint-upload
garage bucket create <instance>-checkpoints
garage key create <instance>-control            # read and write, the artifact writer
garage key create <instance>-workspace          # cold downloads, and user upload originals
garage key create <instance>-checkpoint-upload  # checkpoint Jobs, in the sandbox namespace
garage key create <instance>-checkpoint-verify  # the worker
garage key create <instance>-checkpoint-keeper  # the operator's machine only
garage key create <instance>-checkpoint-restore # restore Jobs, in the sandbox namespace (optional)
garage bucket allow --read --write <instance>-artifacts --key <instance>-control
garage bucket allow --read --write <instance>-artifacts --key <instance>-workspace  # --read alone refuses uploads
garage bucket allow --read --write <instance>-checkpoint-upload --key <instance>-checkpoint-upload  # read for the read-back
garage bucket allow --read <instance>-checkpoint-upload --key <instance>-checkpoint-verify
garage bucket allow --read <instance>-checkpoints --key <instance>-checkpoint-verify
garage bucket allow --read --write <instance>-checkpoint-upload --key <instance>-checkpoint-keeper  # write: upload expiry
garage bucket allow --read --write <instance>-checkpoints --key <instance>-checkpoint-keeper
garage bucket allow --read <instance>-checkpoints --key <instance>-checkpoint-restore
```

`garage key create` prints the secret key: send its output to a private file, not the terminal. A quota on each checkpoint bucket (`garage bucket set-quotas <instance>-checkpoints --max-size ...`) keeps checkpoints from filling the store: chunks are fixed 16 MiB windows of the archive, so two checkpoints of a workspace share the chunks of any unchanged leading part of the archive and nothing after the first change; a workspace that changed early costs its full size again, one that changed little at its end costs little more. Shared chunks belong to several kept checkpoints, which is why promotion never overwrites a kept chunk and deletion keeps any chunk another manifest names. Never a lifecycle rule on the artifact or kept bucket. The upload bucket's old objects are removed by `cleanup --expire-uploads HOURS` with the keeper key, which keeps what unpromoted checkpoints still need ([upload expiry](KUBERNETES-BUNDLE.md#upload-expiry)); no lifecycle rule there either, since it needs an owner key and expires a chunk a recent checkpoint reused. The off-cluster copy (the nightly `rclone copy`) should read the kept bucket too; it also protects against a keeper key that deletes too much.

**Garage has no conditional writes**: it ignores `If-None-Match: *` and overwrites. The hash-named keys and the read-back check of every write take the place of the 412, and immutability rests on the keys above ([stores without conditional writes](ARTIFACT-S3.md#stores-without-conditional-writes)).

Each key goes into its own standard-chain credential file (an `s3-credentials` and `s3-config` pair per service) in step 7. After the app Pod is running (step 8), configure the control database once, inside the control container, so the owner-only `control.sqlite3.artifacts/storage.toml` lands on the PVC ([S3 artifact backing](ARTIFACT-S3.md)):

```sh
kubectl -n research exec deploy/<name>-app -c control -- sandbox-science-artifacts configure \
  --database /var/lib/sandbox-science/control/control.sqlite3 \
  --bucket <instance>-artifacts --prefix artifacts \
  --endpoint <garage-s3-endpoint> --addressing-style path --region garage
```

The endpoint is `https://<garage-host>` for a Garage elsewhere, or `http://garage.<garage-namespace>.svc.<cluster-domain>:3900` in the cluster (plain HTTP inside the cluster: SigV4 keeps the keys off the wire, the object bytes are not encrypted on the Pod network). Use the cluster's real domain: `cluster.local` resolves only where it is the cluster domain. Run it before any research data exists. Repeating the same configuration is safe; a different destination is refused.

Egress: add the Garage address to the bundle as an explicit entry for the app Pod, which runs control and the workspace and whose flows the maintenance CronJob shares. With the bundle's `[checkpoint]` section, its `object_store` peer gives the pool (where the worker verifies checkpoints) and the checkpoint Jobs their egress; Garage's own NetworkPolicy must then also admit port 3900 from the sandbox namespace's Pods labelled `app.kubernetes.io/part-of: <name>` and `app.kubernetes.io/component: checkpoint`. Longhorn's own backup traffic leaves `longhorn-system`, outside this bundle. For a Garage elsewhere, its address:

```toml
[[network.app_egress]]
ports = [443]
peer.cidr = "<garage-ip>/32"
```

For a Garage in the cluster, its Pods by namespace and label, no address:

```toml
[[network.app_egress]]
ports = [3900]
peer.namespace_labels = { "kubernetes.io/metadata.name" = "<garage-namespace>" }
peer.pod_labels = { "app.kubernetes.io/name" = "garage" }
```

Verify: the SDK check `SS_INTEGRATION=1 SS_ARTIFACT_S3_TEST_BUCKET=<test bucket> SS_ARTIFACT_S3_TEST_ENDPOINT=<garage-s3-endpoint> SS_ARTIFACT_S3_TEST_REGION=garage uv run --extra s3 pytest -q packages/orchestrator/tests/test_artifact_s3.py::test_opt_in_compatible_endpoint` against a dedicated test bucket (in the cluster, through `kubectl port-forward` to the Service; the first run right after `garage layout apply` can fail while the layout settles); a second `PutObject` with `If-None-Match: *` on one scratch key, to record whether the store refuses it; then, after step 8, `sandbox-science-artifacts archive --database ...` on a first artifact. The artifact bucket is part of the recovery set with the control PVC.

Rollback: the configuration is write-once; a different destination needs an explicit migration that keeps archived content. Do not delete the bucket once it holds a referenced artifact.

## 7. The bundle's Secrets

Create each Secret through the site's secure workflow, with exactly the keys the renderer copies ([KUBERNETES-BUNDLE](KUBERNETES-BUNDLE.md#prepare-existing-secrets-and-recovery-state)). Do not put a value in the bundle TOML, in shell arguments or in the rendered JSON.

| Secret (bundle setting) | Required keys | Notes |
| --- | --- | --- |
| `secrets.control` | `control.json`, `runtime-manager-token.sha256`, `worker-token`, `control.crt`, `control.key`, `worker-ca.crt` | `runtime-manager-token.sha256` is the lowercase SHA-256 hex of the manager's bearer token (the file `manager-control.token` in the manager's Secret). With the bundle's `[mcp_direct]` also `mcp-check-token.sha256`, the digest of the workspace's `mcp-check-token`, which `site` generates, and with `[connectors]` too `managed.toml`, the managed file control applies at each start. Add `extra_files` `s3-credentials`, `s3-config` for the writer key |
| `secrets.workspace` | `worker-token`, `worker-ca.crt` | With the bundle's `[mcp_direct]` also `mcp-check-token`, the workspace's token for the availability check, which `site` generates. `extra_files` `s3-credentials`, `s3-config` for the read-only key; `[workspace.environment]` names them |
| `secrets.worker` | `worker.toml`, `worker.crt`, `worker.key` | `extra_files` `pool-token`, `ceiling.yaml`, `targets.yaml` (required by `site`); with `[checkpoint]` also `checkpoint-upload.toml`, `checkpoint-kept.toml` (the buckets, generated) and `checkpoint-s3-credentials`, `checkpoint-s3-config` (the verify key); the OpenShell CLI tree goes on the PVC |
| `checkpoint.upload_secret`, in the sandbox namespace | `credentials`, `config` | With `[checkpoint]`: the upload key's SDK files, which only checkpoint Jobs mount. `site` writes them under `secrets/checkpoint-upload/` and `secrets.sh` creates the Secret |
| `secrets.middleware` | `middleware.toml`, `middleware.crt`, `middleware.key` | `extra_files` `ceiling.yaml` and `gateway-public.pem`, the gateway verifier's public key (both required by `site`), optionally `targets.yaml` |
| `secrets.cache` (optional) | `cache.toml` | Needs `network.sandboxes` peers |
| `secrets.runtime_manager` | `runtime-manager.json`, `control-models.json`, `manager-control.token`, `model.key`, `control-ca.crt`, `active-gateway`, `gateway-metadata.json`, `gateway-ca.crt`, `gateway-tls.crt`, `gateway-tls.key` | The model key is the manager's, issued by the in-cluster model gateway for this instance; the profile files are from 5.1. With the bundle's `[mcp_direct]` also `manager-worker.token`, `agent-mcp-project-policy.yaml`, `agent-mcp-ceiling.yaml` and `agent-mcp-targets.yaml`, and with `[connectors]` too `sealing-key.json`, the registrar's private key, which `site` generates |
| `mcp_direct.provider_secret` (optional) | `CF_ACCESS_CLIENT_ID`, `CF_ACCESS_CLIENT_SECRET`, and no other key | The direct MCP path's provider: not generated, made from the owner's file ([below](#the-direct-mcp-paths-provider)) |

Generate every file with one command, from a private site file beside the bundle TOML ([the template](../examples/kubernetes/site.toml); its keys are in [generate the Secrets](KUBERNETES-BUNDLE.md#generate-the-secrets)): the cluster's `cluster_domain`, the projects, the model gateway and its `model.key` for the manager, the `orchestrator` image's digest and full source revision, the `minimal` and `crypto-base` digests with their Kata placements (the site's Kata node labels as `node_selector`), the project policy, targets and pool ceiling, the gateway's extension-token public key, and the two client identities of 5.1 as `ca.crt`, `tls.crt` and `tls.key` paths:

```sh
uv run sandbox-science-kubernetes site --config /path/private-site.toml --output /path/new-secrets
sh /path/new-secrets/secrets.sh        # one kubectl create secret generic per Secret, --from-file only
```

The table above is what it writes, under `secrets/<service>/`: a private CA and the control, worker and middleware certificates for `<name>-<service>.research.svc` (and `.svc.<cluster-domain>`), a 32-byte token per link (`runtime-manager-token.sha256` is the digest of `manager-control.token`, which has no newline), and `control.json`, `control-models.json`, `runtime-manager.json`, `worker.toml` (`isolation_tier = 3`, `node_kernel_releases = ["*-talos"]`, a Kata, amd64 profile for each base profile) and `middleware.toml` with the bundle's cluster bindings. A sandbox resolves only fully qualified names (OpenShell's sandbox DNS ignores the Pod's search domains), so the package cache's URL in `worker.toml` and `cache.toml` is `<name>-cache.research.svc.<cluster-domain>` (the targets file must name it so), and so are the agent runtime's control URL and policy hosts in `runtime-manager.json`, since the runtime runs in a sandbox too; an in-cluster `[model] url` must be fully qualified as well (`http://<service>.<namespace>.svc.<cluster-domain>:<port>/v1`); a `[cache]` table must enable at least one ecosystem. Model aliases come from `[models.*]` in the bundle TOML. It refuses a non-empty output directory. Read its `README.md`: it gives the commands that register the middleware with the gateway (a ConfigMap from `gateway/middleware-ca.crt` in `openshell`, and `gateway/openshell-values-middleware.yaml` as a second values file to `helm upgrade`; only the gateway needs the CA, since it ships the PEM to the supervisors itself), each `TODO(operator)` and the project initialization commands. Delete the directory once the Secrets exist; its CA key was never written, so renewal means generating anew.

The pool's OpenShell CLI tree (the worker's profile from 5.1) is not projected from Secret keys. The command writes it under `pool/worker-config/` (`openshell/active_gateway`, `openshell/gateways/<gateway>/metadata.json` and `mtls/{ca.crt,tls.crt,tls.key}`, mode 600); `worker.toml` names it as the CLI's `XDG_CONFIG_HOME`, `/var/lib/sandbox-science/worker-config`. Place it on the pool PVC once the pool Pod runs (step 8), as the README shows.

### The direct MCP path's provider

Only with the bundle's `[mcp_direct]` ([KUBERNETES-BUNDLE](KUBERNETES-BUNDLE.md#the-direct-mcp-path-opt-in)). The MCP servers' credential (crypto-research-mcp's Cloudflare Access service token) is the owner's, and no tool generates it. Keep it in a private env file with one `KEY=VALUE` line each for `CF_ACCESS_CLIENT_ID` and `CF_ACCESS_CLIENT_SECRET` and nothing else (env-style keys; the init container is given those two by name, so the Secret should hold those two only), and make the Secret from that file by its path, so that no value reaches a shell argument or history:

```sh
kubectl -n research create secret generic <provider_secret> --from-env-file=<path>
```

The manager Pod's `register-mcp-provider` init container gets the two keys, by name, as its environment and creates the OpenShell provider `mcp_direct.provider` in the gateway, or updates it, at each start of the Pod; the manager then attaches it to the agent runtime's sandbox, whose processes see only placeholders. With [connector sandboxes](KUBERNETES-BUNDLE.md#connector-sandboxes-opt-in) it only creates a provider the gateway lacks, and updates an existing one only when the manager's `request refresh-provider` asked, which it finds in the one directory of the manager's volume it mounts (`provider/provider-refresh.json`) and then answers, since an update closes every connection of every sandbox the provider is attached to; the manager attaches it to each connector sandbox whose endpoints bind it. The gateway must have the provider's profile once (it is not secret): `openshell provider profile import -f examples/openshell/profiles/cloudflare-access.yaml` with the operator's CLI, after `profile lint`; without it the init container stops with "the gateway has no cloudflare-access provider profile". To rotate the token, replace the Secret from the new file (`kubectl … create secret generic … --dry-run=client -o yaml | kubectl apply -f -`) and restart the manager's Pod, then replace the runtime (`request replace`), whose processes keep the placeholder of the revision they started with. With connector sandboxes, run `sandbox-science-runtime-manager request refresh-provider` in the manager's Pod before the restart (`kubectl -n research rollout restart deployment/<name>-runtime-manager`): the init container then updates the provider, and the manager attaches every connector again at its start, each new process taking the new value.

Verify: `kubectl -n research get secret <provider_secret> -o json | jq '.data | keys'` shows the two keys, and the init container's log says "created", "updated the OpenShell provider" or "it is updated only on the runtime manager's request refresh-provider", and nothing else.

Verify: `kubectl -n research get secret <each> -o json | jq '.data | keys'` matches the table; the renderer's `check` (step 8) finds every key.

Rollback: delete a Secret only while no Pod mounts it; a Pod re-reads credentials only at start.

## 8. Render, dry-run, apply

The private bundle TOML starts from [the template](../examples/kubernetes-bundle.toml): the six digests, `storage_class = "research-retain"` for app, pool and manager, `app.architecture` and `runtime_manager.architecture` for the arm64 nodes (the `trusted-app` image covers both), `pool.architecture = "amd64"`, the `network.*` peers (DNS labels of the cluster's CoreDNS, the OpenShell gateway's Pods at port 8080, which the runtime manager and the worker reach and which reach the middleware on 50051, the supervisors of `<gateway-id>` in `research-runtimes`), the egress entries of step 6 and the gateway, Garage and package-upstream destinations, and `[sandboxes] namespace = "research-runtimes"` (the chart's `server.sandboxNamespace`), where the bundle puts the checkpoint Jobs' NetworkPolicy.

```sh
uv run sandbox-science-kubernetes check  --config /path/private-kubernetes.toml
uv run sandbox-science-kubernetes render --config /path/private-kubernetes.toml --output /path/new-bundle.json
kubectl diff -f /path/new-bundle.json
kubectl apply --dry-run=server -f /path/new-bundle.json
kubectl apply -f /path/new-bundle.json
kubectl -n research rollout status deploy/<name>-app deploy/<name>-pool deploy/<name>-runtime-manager
```

Inspect the JSON before applying: image digests, `kubernetes.io/arch` selectors, the storage class and size, the NetworkPolicies, and no Secret value. The renderer never overwrites an existing output file.

Verify: all three Deployments are `Available`; `kubectl -n research get pvc` shows three `Bound` claims on `research-retain` with the recurring jobs attached (Longhorn UI, volume details); the control Service accepts the first connection (`/ready`). Check the runtime manager: `kubectl -n research logs deploy/<name>-runtime-manager` reports waiting, not creating. Reach the GUI by port-forward to the exact application Pod, as [the bundle](KUBERNETES-BUNDLE.md#render-inspect-then-qualify-separately) says (or, later, through the load balancer: step 12).

No PodDisruptionBudget protects job sandboxes: OpenShell 0.1.14 puts no label the worker chooses on a sandbox's Pods ([job sandboxes and node drains](KUBERNETES-BUNDLE.md#job-sandboxes-and-node-drains)). An earlier bundle rendered `<name>-job-sandboxes` in the sandbox namespace, which selects no Pod; delete it (`kubectl -n research-runtimes delete pdb <name>-job-sandboxes`). Before draining a node, list the running job sandboxes (`$OPENSHELL_EXEC sandbox list --selector sandbox-science.io/job-sandbox=true`, step 10) and find which of their Pods run there. A node with any running sandbox drains only with `--force` (`kubectl drain <node> --ignore-daemonsets --delete-emptydir-data --force`): OpenShell's `os-supervisor-*` Pods in the sandbox namespace declare no controller, and without `--force` `kubectl drain` refuses to evict such Pods and stops before evicting anything. With it, the node's sandboxes lose their Pods, and a job running there ends `lost`; not yet recorded on the cluster: how a session environment's sandbox comes back after that.

Rollback: set the three Deployments to zero replicas (`kubectl -n research scale deploy --all --replicas=0`). Never `kubectl delete -f` the whole bundle, and never delete the PVCs.

Now run the artifact `configure` command of step 6 and place the worker's CLI tree of step 7, then restart the pool Pod (`kubectl -n research rollout restart deploy/<name>-pool`). Then register the middleware with the gateway as the generated README's step 1 shows (the ConfigMap, then `helm upgrade` with `gateway/openshell-values-middleware.yaml`). The gateway restarts, and it connects to each registered middleware at startup and exits (`middleware registration failed: ... could not connect`) if it cannot, so the pool Pod must be ready first. Verify: `kubectl -n openshell rollout status statefulset/openshell` completes and the gateway's log shows no registration failure.

## 9. Bootstrap the agent runtime

Only when control is ready and the manager is running, and the manager's PVC holds no `sandbox.json`:

```sh
kubectl -n research exec deploy/<name>-runtime-manager -- sandbox-science-runtime-manager request bootstrap
kubectl -n research exec deploy/<name>-runtime-manager -- sandbox-science-runtime-manager request status
```

Verify:
- `request status` shows a recorded `ss-orch-<10hex>` name and sandbox ID, and a connected runtime.
- `kubectl -n research-runtimes get pods -o custom-columns=NAME:.metadata.name,RUNTIMECLASS:.spec.runtimeClassName,NODE:.spec.nodeName` shows two Pods for the sandbox: the workload Pod with `kata` on an amd64 node, and the supervisor Pod under the default runtime. Its labels give the `openshell.ai/gateway-id` to check against `network.runtimes` (`kubectl -n research-runtimes get pods --show-labels`).
- Control's `/health` (through `kubectl -n research exec deploy/<name>-app -c workspace` or a port-forward) reports `runtime_ready`.

Never run `sandbox-science up` as a workaround, and never clear the manager's PVC to retry. A failed create with no ID and an absent name is cleared only by the operator's `request forget`; a create the gateway rolled back (`request status` says so) is cleared by the next `request bootstrap`. A manager whose gateway or control does not answer keeps running and says so in `request status`'s `note`. See [bootstrap](KUBERNETES-BUNDLE.md#bootstrap-the-agent-runtime).

Rollback: `request stop --delete` is the teardown; `request replace` replaces the sandbox explicitly. Deleting the manager Pod stops the runtime without deleting the sandbox.

## 10. The three live proofs

The deployment counts as deployed after all three ([D92](KUBERNETES.md#first-deployment-scope-and-proofs)). Make a throwaway project for the sandbox tests, with a policy that lists `github.com` for git, the package cache for pip and one reviewed MCP server, and no other host. A policy that names a credential provider (`credentials.providers`) makes environment creation fail with `provider '<name>' is not registered in the gateway` until that provider is registered with the gateway: leave providers out of the throwaway policy, or register them first. Record each result.

Operator-side helper (a research sandbox's name is in the worker environment record or `openshell sandbox list`):

```sh
export OPENSHELL_EXEC='kubectl -n research exec deploy/<name>-pool -c worker -- env XDG_CONFIG_HOME=/var/lib/sandbox-science/worker-config openshell'
$OPENSHELL_EXEC sandbox list
$OPENSHELL_EXEC sandbox exec -n <sandbox> --no-tty --no-login-shell -- <command>
```

### 10.1 Egress only through OpenShell

In the throwaway project's shell (through the workspace GUI or the agent). The `minimal` image has no `git` or `curl`: run the git check in a `crypto-base` project, and the others with Python as shown:

| Check | Command | Expected |
| --- | --- | --- |
| git | `git clone --depth 1 https://github.com/<owner>/<small-repo> /tmp/g && echo ok` (`crypto-base`) | `ok` |
| pip through the cache | `pip download --no-deps -d /tmp/p <small-package>` | succeeds; the package cache's log shows the request |
| MCP | call the reviewed server's read tool from the session | answer returned; an MCP event in the event store (not configured in the test deployment; open) |
| unlisted host | `python3 -c "import urllib.request; urllib.request.urlopen('https://<unlisted-host>/', timeout=10)"` | fails with a policy denial; the denial is in the middleware events and the supervisor's logs (`kubectl -n research-runtimes logs -l openshell.ai/component=supervisor`) |
| raw socket to an IP | `python3 -c "import socket; socket.create_connection(('<public-ip>', 443), 5)"` | exception (the test deployment got `EACCES`) |
| LAN | the same with a LAN address, port 22 or 443 | exception |
| other pods | the same with a pod IP from `kubectl get pods -A -o wide` (the app Pod, the control Service on 8443, the gateway on 8080, the Kubernetes API Service on 443) | exception |

What the test deployment saw: a sandbox's DNS answers with synthetic `198.18.0.x` addresses and a transparent proxy enforces the policy, so a direct `connect` to any public, LAN or in-cluster address fails with `EACCES`. Denials appear in the supervisor's OCSF lines as `NET:REFUSE ... DENIED <host> [reason:policy_dns_ineligible]` and `NET:OPEN ... [reason:transparent_tcp_policy_denied]`; an allowed request shows `engine:middleware`.

Also confirm NetworkPolicy enforcement independently of OpenShell: from a plain pod in `research-runtimes` carrying the sandbox workload labels, a new outbound connection must fail. Rendering and the CNI's behavior are separate facts ([enforcement](KUBERNETES.md#sandbox-isolation)). kube-network-policies on this kind of cluster may run with `--fail-open=true` and its NRI integration off: a new Pod's first packets pass before the agent has learned the Pod. In the test deployment a Pod with the workload labels reached a public IP in its first seconds and was blocked after about 20 seconds. So start the test Pod, wait at least 30 seconds, then test. OpenShell's in-guest fence covers that window for sandboxes (the `EACCES` above), but not for other Pods: enabling kube-network-policies' NRI integration, which learns a Pod before it starts, is recommended.

### 10.2 Kata in effect and tier 3 recorded

```sh
kubectl -n research-runtimes get pods -o custom-columns=NAME:.metadata.name,RUNTIMECLASS:.spec.runtimeClassName,NODE:.spec.nodeName
$OPENSHELL_EXEC sandbox exec -n <sandbox> --no-tty --no-login-shell -- uname -r      # not *-talos
kubectl -n research exec deploy/<name>-app -c workspace -- python3 - <<'EOF'
import json, ssl, urllib.request
ctx = ssl.create_default_context(cafile="/private/worker-ca.crt")
req = urllib.request.Request(
    "https://<name>-worker.research.svc:8100/v1/capabilities?environment_id=<environment>",
    headers={"Authorization": "Bearer " + open("/private/worker-token").read().strip()})
print(json.load(urllib.request.urlopen(req, context=ctx))["location"])
EOF
```

Expected: the workload Pod's `RUNTIMECLASS` is `kata` on an amd64 node; the guest kernel is not `-talos`; the location shows `isolation_tier` 3 with the declared tier 3.

The runc case, once: add a test-only RuntimeClass with handler `runc` (the label `openshell.ai/sandbox-attachable: "true"`), a temporary worker profile that names it, create an environment on it, and read its location: the guest reports a `-talos` kernel, matches `node_kernel_releases`, and is recorded at tier 1. Remove the profile and the RuntimeClass afterwards.

### 10.3 Manager cycle

```sh
M="kubectl -n research exec deploy/<name>-runtime-manager -- sandbox-science-runtime-manager request"
$M status                                            # note the sandbox name and ID
kubectl -n research delete pod -l app.kubernetes.io/part-of=<name>,app.kubernetes.io/component=app
kubectl -n research delete pod -l app.kubernetes.io/part-of=<name>,app.kubernetes.io/component=runtime-manager
kubectl -n research rollout status deploy/<name>-app deploy/<name>-runtime-manager
$M status                                            # same sandbox ID, runtime connected again
$M replace && $M status                              # a new name and ID
```

Expected: after the kill, the manager reconnects to the same sandbox ID without creating one; control revokes the old token and issues a new one; after `replace`, the old sandbox is gone and a new one is recorded; the projects, sessions and events from before are present in the GUI, and the event store's chain verifies:

```sh
kubectl -n research exec deploy/<name>-app -c control -- python3 -c \
 "import sqlite3; print(sqlite3.connect('file:/var/lib/sandbox-science/control/control.sqlite3?mode=ro', uri=True).execute('pragma integrity_check').fetchone())"
```

Orphan survival after an abrupt gateway loss (restart the gateway Pod during a run) is a separate case: confirm that the next start revokes first and no second runtime connects ([fencing](specs/kubernetes-runtime-bootstrap.md#process-model-exec-session-not-main-process)).

## 11. Log collection

D103: structured JSON logs from every service, OpenShell's OCSF events and the proxy and middleware records go to Loki through Alloy. The bundle already makes each container log JSON lines and labels each Pod ([bundle: log collection](KUBERNETES-BUNDLE.md#log-collection)); this step installs the collector. Do it before the live proofs of step 10, so their denials are kept.

1. **Install Loki** (3.x, for structured metadata) with storage and retention you choose; the proofs' evidence needs at least the length of the qualification (a month is a start), and the bundle sets none. Note the push URL. With the Loki Helm chart in single-binary mode, set `global.clusterDomain` to the cluster's domain (otherwise its memberlist name uses `cluster.local` and never resolves on another domain), and `rbac.namespaced: true`: the chart's default for the rules sidecar is a ClusterRole that reads every ConfigMap and Secret in the cluster.
2. **Install Alloy** where it can read the namespace's Pod logs: `get`, `list` and `watch` on `pods` and `get` on `pods/log` for its ServiceAccount, in the bundle's namespace and the sandboxes' namespace. It needs no NetworkPolicy ingress rule on the bundle's Pods; it needs egress to Loki. The Alloy Helm chart's own RBAC is broader (and cluster-wide by default): turn it off (`rbac.create: false`) and bind a Role with exactly those verbs in each namespace it reads.
3. **Configure it from the sample.** Copy [alloy-config.alloy](../examples/kubernetes/alloy-config.alloy) outside Git; set the namespaces (the sample has `research` and `research-runtimes`) and the Loki URL.
4. **OpenShell's events.** Turn the supervisors' OCSF JSON on (`openshell settings set --global --key ocsf_json_enabled --value true`) and, if you export over OTLP, add `[openshell.gateway.otlp]` and `[openshell.gateway.otlp.ocsf]` to the gateway's configuration with the Alloy listener's address (the sample's OTLP receiver) as the endpoint; the listener must be reachable from the sandboxes, which the sandbox network policy and a NetworkPolicy must allow. The gateway's metrics listener (`metrics_bind_address`) is for Prometheus, if you run one.
5. **Check it.** `kubectl -n research logs deploy/<name>-pool -c worker --tail 3` shows JSON lines; in Loki, `{service="worker"} | json` returns the same lines, and `{service="middleware"} | json | event != ""` finds the middleware's records. Trigger the denial of 10.1 and find it by its OCSF line. A container that logs text (no `service` field) is a bundle rendered before this change.
6. **Keep the proofs' results** (steps 10.1 to 10.3) with the deployment record, and the dashboards and alerts (D103's later steps) wait until the three proofs have passed.
7. **Load the alert rules** (optional, after the proofs). Add `[alerts]` to the bundle's TOML ([bundle: alert rules](KUBERNETES-BUNDLE.md#alert-rules)) and render again; the bundle then holds the ConfigMap `<name>-alert-rules`. Loki's ruler must be on, with an Alertmanager to send to (`ruler.alertmanager_url`) and a rule store it reads from local files. Then either:
   - **with the Loki chart's rules sidecar** (`sidecar.rules.enabled`), which loads every ConfigMap carrying its label (`sidecar.rules.label`, `loki_rule` by default) into the ruler's directory: set `[alerts] configmap_labels` to that label, `namespace` to the namespace the sidecar watches (`sidecar.rules.searchNamespace`) and `tenant` to the tenant (`fake` for a single-tenant Loki), and apply the bundle as usual; the annotation `k8s-sidecar-target-directory` puts the file in `/rules/<tenant>`; or
   - **by hand**: take the file out, `kubectl -n <namespace> get configmap <name>-alert-rules -o jsonpath='{.data.sandbox-science-alerts\.yaml}' > sandbox-science-alerts.yaml`, check it if you have Loki's `lokitool` (`lokitool rules lint`; `promtool` cannot, since it parses PromQL, not LogQL) and put it where the ruler reads rules for the tenant, `<ruler_storage.local.directory>/<tenant>/`, by the ConfigMap mounted there or with `lokitool rules load`.

   Check it: the ruler's `/loki/api/v1/rules` lists the group `sandbox-science-<name>`; stopping the control container for over 10 minutes makes `SandboxScienceManagerUnreachable` fire, and starting it again resolves it. The rules assume the sample Alloy labels (`namespace`, `instance` and `container` from the Pod, `service` and `level` from the line); with another pipeline, adjust the selectors, keeping a label from the Pod beside `service`. Run on the first cluster (2026-10-27 and 2026-10-31, the app Deployment scaled to 0): the rule went pending at the manager's first note, fired 10 minutes later, Alertmanager sent the firing email and, about 10 minutes after control was back (the rule's 8-minute window, then Alertmanager's group interval), the resolved one (`alertmanager_notifications_total{integration="email"}` +2, no failures).

## 12. Workspace through the load balancer (optional)

Serves the workspace and its preview origin at two host names through Traefik, over TLS and behind Authentik, instead of `kubectl port-forward` ([bundle: ingress](KUBERNETES-BUNDLE.md#workspace-through-the-clusters-ingress-opt-in), D92). Do it after step 8 works through the port-forward, and before any stress test. The workspace is told its two public origins ([bundle: what the workspace does behind the route](KUBERNETES-BUNDLE.md#workspace-through-the-clusters-ingress-opt-in)), so writes and the PDF viewer work through the ingress, and the port-forward of step 8 is refused once it is on.

1. **Choose the names and the controller.** Two host names under one parent domain you control (`workspace.<domain>`, `preview.<domain>`), and the Traefik that serves them: the one in `traefik-public` for names reached from outside, the one in `traefik` for names reached only inside. Note its Pods' namespace and labels (`kubectl -n traefik-public get pods --show-labels`) for `[[ingress.traefik]]`, its entry point for HTTPS (usually `websecure`), and whether it filters routes by `kubernetes.io/ingress.class`.
2. **DNS.** Point both names at the controller's MetalLB address (`kubectl -n traefik-public get svc`, the `EXTERNAL-IP`) with A (and AAAA) records. Use no wildcard; the bundle renders no name it was not given.
3. **The issuer.** The bundle asks an existing cert-manager issuer for one certificate per name. Pick (or create) a `ClusterIssuer`, with HTTP-01 through the controller or DNS-01, and put its name in `ingress.issuer` (`issuer_kind = "Issuer"` for a namespaced one in the bundle's namespace). Verify: `kubectl get clusterissuer` shows it `Ready`.
4. **Authentik.** In Authentik's admin interface:
   - Create a *Proxy Provider* in *Forward auth (domain level)* mode, authentication URL `https://<authentik-host>` and cookie domain `<domain>`, so one provider covers both names (single-application mode needs one provider and application per name, and the preview frame must carry the session).
   - Create an *Application* using it, and bind a policy or group so only the intended people pass. Per D94, an instance has its own application, group and middleware.
   - Add the application to an *Outpost* (the embedded one or a dedicated one) and note its Service name and port in the Authentik namespace.
5. **The forward-auth `Middleware`.** Create it in the bundle's namespace (a route reads only its own namespace's middleware unless Traefik allows cross-namespace references). The address and header list are Authentik's documented Traefik form; check them against your Authentik version:

   ```yaml
   apiVersion: traefik.io/v1alpha1
   kind: Middleware
   metadata:
     name: authentik-forward-auth        # ingress.authentik_middleware
     namespace: research
   spec:
     forwardAuth:
       address: http://<outpost-service>.<authentik-namespace>.svc.<cluster-domain>:<port>/outpost.goauthentik.io/auth/traefik
       trustForwardHeader: true
       authResponseHeaders: [X-authentik-username, X-authentik-groups, X-authentik-email, X-authentik-name, X-authentik-uid, X-authentik-jwt]
   ```

   `X-authentik-jwt` is what [login through Authentik](KUBERNETES-BUNDLE.md#login-through-authentik-opt-in) reads (D104), with the provider's client secret in the workspace's Secret (HS256; RS256 needs a *Signing Key* the provider keeps). Listing a header here also makes Traefik drop a client's own header of that name.

   `<port>` is the outpost Service's HTTP port: 9000 on a dedicated outpost's Service; for the embedded outpost, the Authentik server Service's HTTP port (80 in the Helm chart, which forwards to the server's 9000). With domain-level forward auth the callback runs on the authentication URL's host, so that host must reach the outpost too (the embedded outpost answers there already). Traefik must be able to reach the outpost; that path, and Traefik's own NetworkPolicy, are the cluster's, not the bundle's.
6. **The bundle.** Add `[workspace] allow_remote = true`, `[ingress]` and `[[ingress.traefik]]` to the private TOML (see [the template](../examples/kubernetes-bundle.toml)), then `check`, `render`, `kubectl diff` and `apply` as in step 8. The workspace Pod restarts onto the Pod network; the rest of the bundle is unchanged. cert-manager issues the two certificates into `<name>-workspace-tls` and `<name>-preview-tls`.

Verify:

```sh
kubectl -n research get certificate,ingressroute,svc,networkpolicy -l app.kubernetes.io/part-of=<name>
kubectl -n research wait certificate/<name>-workspace certificate/<name>-preview --for=condition=Ready --timeout=300s
curl -sI https://workspace.<domain>/ | head -3        # a redirect to Authentik, never the workspace
kubectl -n research logs deploy/<name>-app -c workspace | grep 'login?token' | tail -1   # without [ingress.forward_auth]; each URL works once
kubectl -n research exec deploy/<name>-app -c workspace -- sandbox-science-workspace login-url --login-url-file /run/sandbox-science/workspace-login/login-url   # with it
```

Log in to Authentik in a browser, then open `https://workspace.<domain>/login?token=<token from the log>` (with `[ingress.forward_auth]`, `https://workspace.<domain>/` alone, and the sidebar names the Authentik user); the app should load, a document should save and a PDF open in the viewer. Negative checks: `curl -sk --resolve workspace.<domain>:443:<controller-ip> https://other.<domain>/` is not served (404); from a throwaway Pod in `research` (an approved image with `curl`, outside the bundle's labels), `curl -m 3 http://<app-pod-ip>:8200/` times out, since only the controller's Pods are admitted. The browser's developer tools show the session cookie as `__Host-…-8200`, Secure.

Rollback: remove `[ingress]` and `workspace.allow_remote` from the TOML, render and apply (the workspace returns to loopback). Apply does not prune: `kubectl -n research delete ingressroute/<name>-workspace ingressroute/<name>-preview certificate/<name>-workspace certificate/<name>-preview service/<name>-workspace service/<name>-preview networkpolicy/<name>-ingress`, then the two TLS Secrets, and remove the DNS records. The PVCs are untouched.

## 13. Workspace checkpoints and cleanup (qualification)

Also confirm on the cluster's Garage that `CopyObject` honours `x-amz-copy-source-if-match` (promotion pins each copy to the ETag of the bytes it hashed; Garage's source implements the copy preconditions, but this was not run): copy a scratch object with a wrong ETag and expect 412.

Before the research stress test (D92), qualify checkpoint Jobs and the cleanup command on the cluster ([workspace checkpoints](KUBERNETES-BUNDLE.md#workspace-checkpoints), [cleanup](KUBERNETES-BUNDLE.md#cleanup)). Nothing here is verified offline beyond rendering and the scripted tests. Run it in a quiet window, after the snapshot of the rollback points below, and record each result.

Prepare:

1. The buckets and keys of step 6, the bundle's `[checkpoint]` section and the site's `[checkpoint]` paths; regenerate and replace the worker's Secret, create the upload Secret (`secrets.sh`), apply the bundle (the Jobs' NetworkPolicy and the pool's egress) and restart the pool so it projects the new keys.
2. Garage's NetworkPolicy admits the checkpoint Jobs (step 6). The trusted-worker image is pullable in the sandbox namespace: `image_pull_secret` must exist there too (copy it, or check the existing one can read the private package).
3. The operator's machine: the S3 SDK in the checkout (`uv sync --extra s3`, or `--all-extras`: the keeper key's steps, promotion, checkpoint deletion, retirement and upload expiry, run locally with boto3, and the commands refuse before doing anything without it), the keeper key in an SDK profile (`AWS_PROFILE`), the `operator/` storage files from `site`, and `kubectl -n <garage-namespace> port-forward svc/garage 3900:3900` while promoting or deleting. The keeper steps run the checkout's `sandbox-science-worker`; the commands ask it (`checkpoint sdk-check`) before running anything. A restore needs none of these: it runs in the cluster with the restore key, needs the bundle's `restore_secret`, and creates that Secret from the key's files (`site` writes them from the site file's `restore_credentials` and `restore_config`) only for the time its Job runs.
4. Grant the operator the Role below if it is not cluster-admin.

The operator's rights, which neither the worker nor any bundle Pod gets:

| Where | Resources and verbs | For |
| --- | --- | --- |
| the sandbox namespace | `batch/jobs`: create, get, list, watch, delete; `pods`: get, list; `pods/log`: get; `persistentvolumeclaims`: get, list, delete; `agents.x-k8s.io/sandboxes`: get, list; `secrets`: create, delete | creating, watching and deleting checkpoint and restore Jobs; cleanup's survey and claim deletion; the restore Secret for the time of its Job (`restore --apply` first checks that none exists with a server-side dry run of its create, `kubectl create secret … --dry-run=server`, which the API server refuses with AlreadyExists; no right to read Secrets is needed) |
| cluster | `persistentvolumes`: get, list, patch | cleanup's survey, and setting a leftover PV's reclaim policy to Delete |
| the bundle's namespace | `pods`: get, list; `pods/exec`: create; `apps/deployments`: get | running the worker's checkpoint commands in the pool Pod |
| Garage's namespace | `services`: get; `pods/portforward`: create | reaching the store with the keeper key |

Creating a Job in the sandbox namespace is the right to create Pods there, which can mount any Secret of that namespace (the upload key, the supervisors' TLS): keep it with the operator.

Qualify, in order:

1. **A suspended environment.** Use one that has run at least one execution (the plan needs its recorded prefix baseline). `sandbox-science-kubernetes checkpoint --config ... --environment <env>` prints the steps; with `--apply --keeper-upload operator/checkpoint-upload.toml --keeper-kept operator/checkpoint-kept.toml`, check: the hold appears (`checkpoint inventory`), the Job lands on the volume's node with the claim read-only, it runs as the sandbox user and finishes, its log names the manifest, the worker records `verified` then `kept`, and the hold is lifted. After the first verification the command prints the Job's log (`job <name>: …`) and deletes the Job (`kubectl -n <sandbox-namespace> get jobs` no longer lists it); a Job left by an interrupted run is gone `job_ttl_seconds` (600 s) after it ended. The sandbox then resumes on use and its prefix check passes.
2. **A running environment.** The same command suspends it first (its kernels end, as with idle suspension); one in use (a job, busy kernels) is refused and stays running. During the hold, a request that would start it is refused with "held stopped for a workspace checkpoint".
3. **Size and time.** The largest workspace: time the Job and both verifications, watch the Job's scratch and memory, the bucket quota and Garage's free space, and that the next off-cluster copy carries the kept bucket.
4. **Negative checks.** The upload key cannot read or write the kept bucket or the artifact bucket; the verify key cannot write either checkpoint bucket; the Job cannot reach the gateway, a sandbox or the internet; a sandbox Pod still cannot reach Garage; a Job without its Secret fails cleanly; a tampered object in the upload bucket (replace one chunk with the keeper key) makes the worker's verification fail and records nothing.
5. **Special and unreadable files.** A socket or FIFO in a workspace is listed in the receipt (`skipped=`) and does not fail the Job; a file the sandbox made unreadable (`chmod 000`) fails it, naming the file. Record any file OpenShell itself seeds that `run_as_user` cannot read; a root-owned `lost+found` at the volume root is listed as skipped (`other`), not read.
6. **Rotation.** After a third kept checkpoint of one workspace, `cleanup` lists the oldest as a candidate and not the other two.
7. **Cleanup, listing.** `sandbox-science-kubernetes cleanup --config ...` lists the Released workspace volumes with size, age, owner and checkpoint coverage, and marks refusals: a live or suspended sandbox's volume never appears as a candidate; one annotated `sandbox-science.io/keep` is refused. A claim that still exists (its `Sandbox` deleted, the claim owned by `<workspace>--ss-…`) shows its project, environment and checkpoints, and its checkpoints show `volume exists`, never "owner unknown" or "volume gone".
8. **Cleanup, deletion.** On one disposable leftover volume (a scratch sandbox made and deleted for the test; keep one finished checkpoint Job naming its claim, made with a long `job_ttl_seconds`, to see it listed with the volume and deleted first), `--volume <pv> --apply` asks for confirmation, journals the intent naming the operator, deletes the finished Job, sets the PV to Delete (a JSON patch whose `test` operations check the claim's UID and the phase: confirm the API server applies a `test` on `/status/phase`), deletes a remaining claim with its UID as a precondition (`kubectl delete --raw … -f -`), and Longhorn removes the volume (`kubectl -n longhorn-system get volumes.longhorn.io`); without a checkpoint it is refused until `--without-checkpoint`. Then delete one old checkpoint with `--checkpoint <manifest> --keeper-kept ...`: its manifest goes, chunks another kept checkpoint names stay (`checkpoint verify --stage kept` of the other still passes), and the journal records intent and done. Once the volume is gone, its environment's remaining checkpoints are listed `retirable`; `--retire-checkpoints <env> --keeper-kept ... --apply` removes them, the journal's intents carry `"retire": "<env>"`, and the same option for a live environment, or before the volume is gone, is refused.
9. **Restore drill.** First confirm who owns a workspace's files: `ls -ln` of a suspended sandbox's volume (from a checkpoint Job's Pod, or `kubectl exec` into a running sandbox and `id`). The research images declare uid 1000 (D77), but the test deployment's OpenShell sandbox ran as uid 10001 (step 3 above). The bundle's `[checkpoint]` requires `run_as_user` and `run_as_group`, with no default, for checkpoint and restore Jobs alike: set them to the owner seen and record it (`run_as_group` is the sandbox Pod's `fsGroup`, which OpenShell sets to the sandbox's group). A workspace volume's root is `0:<fsGroup>` mode 2775, a fresh one too: mkfs made it for root, and the kubelet's `fsGroup` gave it the group, group write and the set-group-ID bit; every file under it belongs to the sandbox user. That root is the workspace of a sandbox made by OpenShell 0.1.12 or earlier; later releases make the workspace a directory `sandbox` in it, mode 0700 and the sandbox user's ([where checkpoints find it](KUBERNETES-BUNDLE.md#workspace-checkpoints)). The restore Job writes such a root through its group, never changing its owner, group or mode; it accepts a root or directory it owns too, and refuses any other owner, a root-owned directory, a root-owned root of another group, or one that is not group-writable and set-group-ID, before anything is removed. Note whether the volume root holds a root-owned `lost+found` (ext4): checkpoints list it as skipped and restores leave it in place. Then restore one kept checkpoint into a new environment ID of its project: `sandbox-science-kubernetes restore --config ... --checkpoint <manifest> --target <new env>` prints the steps; with `--apply --restore-key <site output>/secrets/checkpoint-restore`, check: the restore Secret exists only while the Job runs (`kubectl -n <sandbox-namespace> get secrets`); the worker reads the kept copy and creates the environment, which shows `stopped` and refuses to start ("held stopped while a workspace checkpoint is restored into it"); the Job lands on the new volume's node with the claim read-write, runs as the sandbox user, removes OpenShell's seed (record any seeded entry the Job's uid cannot remove, which fails the Job by name; a root-owned `lost+found` at the root stays), and prints `restore_tree=` and its attempt; the worker records `restored`; the Job and the Secret are deleted; a set-user-ID file comes back without the bit. Then use the environment (through a session that names it, or the worker API) and compare: its files, modes, links and installed packages match the source (`sha256sum` over both trees), and its first executor accepts the restored prefix. Negative checks: a target that exists is refused; a tampered chunk in the kept bucket is refused by the plan before anything is created; a Job made to fail (delete its Pod) leaves the target held, its log in the output, and `--resume <restore id>` finishes it; deleting the target through the worker API meanwhile is refused; `--discard` deletes the target. A restore into a deleted session environment's ID brings the session's files back on its next use. After the restored sandbox's first start, check again that the root is still `0:<fsGroup>` mode 2775 and that the modes still match the source (a `600` file stays `600`): the restore leaves the root as the kubelet made it, so OpenShell's `fsGroupChangePolicy: OnRootMismatch` finds nothing to change. As found on the first cluster (2026-10-31, 49be9ab7), with the root chowned by hand since that revision refused a root-owned root: the rest of the restore passed (content, links, hardlinks, prefix identity equal; set-user-ID bit dropped), but that revision cleared the root's set-group-ID bit, so the kubelet's pass on the next start added group write to every file (600 → 660, 644 → 664). A request to the held target (an execution through the worker API) is refused and does not count as having run: `--resume` still works after it (49be9ab7 counted it, which refused `--resume` for good). Check that `site`'s `secrets.sh` has no line for the restore Secret (it has one only with the bundle's `standing_restore_secret = true`; 49be9ab7 always wrote it, which made `restore --restore-key` refuse). As found on the first cluster on 2026-11-01 (d760b3f4): the drill passed with no hand change: the restore Job wrote the root-owned `0:10001` 2775 root through its group and left it as it was; after the first start every file's content, mode and owner matched the source (a `600` file stayed `600`, no group write added) but for the dropped set-user-ID bit and the skipped FIFO; a request refused by the held target did not stop the verification; the restore Secret existed only while the Job ran; `secrets.sh` had no line for it. Send the held-target request only once the restore Job exists: a request that reaches the target between its creation and the hold runs in it, and the plan then cancels the restore ("the new environment is in use; something else is using its ID"), as it should.

10. **Upload expiry.** After the runs above, `cleanup --expire-uploads 168 --keeper-upload operator/checkpoint-upload.toml --apply` with no checkpoint under way: the journal records intent and done, uploads of promoted checkpoints older than a week go, and the kept bucket is unchanged (`checkpoint verify --stage kept` of a kept checkpoint still passes). While a checkpoint holds an environment the intent is refused.

Rollback: delete the Jobs (`kubectl -n <sandbox-namespace> delete job -l app.kubernetes.io/component=checkpoint`, which takes restore Jobs too), release any hold (`checkpoint release-hold`), discard an unfinished restore (`restore --discard`), remove `[checkpoint]` and re-apply. Checkpoint objects and the journals stay.

## 14. Job sandboxes on Kata (qualification)

Before big jobs are used ([job sandboxes](specs/job-sandboxes.md), JS-30), qualify them on the cluster with a disposable project whose policy grants the job profiles of [the example](../examples/kubernetes/job-profiles.toml) (`job_profiles: [medium]`, `job_sandboxes: 1`). The fake-CLI tests, the process test over a worker restart included, are not this evidence. Record each result.

As found on the first cluster (2026-10-31, 49be9ab7): every job sandbox was refused at creation ("invalid kubernetes driver_config: unknown field labels"), since that revision put the job-sandbox label in `driver_config.kubernetes.pod.labels`, which 0.1.5's driver configuration does not have. The worker now sends only the keys 0.1.5 accepts and labels the OpenShell sandbox instead (`sandbox create --label sandbox-science.io/job-sandbox=true`, as the direct MCP path labels its runtime sandbox with its project); that label does not reach the Pods, so no PodDisruptionBudget can select them.

Prepare: the site file's `[worker.job_profiles.*]`, from [the example](../examples/kubernetes/job-profiles.toml) sized from the real nodes ([site keys](KUBERNETES-BUNDLE.md#generate-the-secrets)); run `site`, replace the worker's Secret and restart the pool. A short job for each check, such as `python -c "import time; [time.sleep(10) for _ in range(90)]; open('out.txt','w').write('ok')"`.

1. **Admission and placement.** `start_job` with `profile: medium`: `$OPENSHELL_EXEC sandbox list --selector sandbox-science.io/job-sandbox=true` lists the job's sandbox; its workload Pod (`kubectl -n research-runtimes get pods -o wide | grep <sandbox name>`) has `RUNTIMECLASS` `kata`, an amd64 node and the profile's requests and limits (`kubectl -n research-runtimes get pod <pod> -o jsonpath='{.spec.containers[*].resources}'`). `job_status` shows phase `running`, then the manifest with `isolation_tier` 3.
2. **Bigger than the session.** A job allocating more memory than the session environment's limit but less than the profile's completes; the same in the session environment fails with an out-of-memory signal.
3. **Collection and release.** After success, `.jobs/<ID>/files/out.txt` is in the session, the manifest's `collection` is `complete`, and the job's sandbox and its Pods are gone (the selector above no longer lists it; no Pod named after it remains).
4. **Worker restart mid-job.** `kubectl -n research rollout restart deploy/<name>-pool` while a job runs: afterwards it is still `running`, ends `succeeded`, and its command ran once (the job's log shows one start).
5. **Pod loss.** Delete a running job's workload Pod: the job ends `lost` with `sandbox_lost`, its command is not run again, and its sandbox record is released.
6. **No room.** A profile no node can place (its requests above any node's allocatable) with a short `schedule_timeout`: the job ends `failed` with `capacity_unavailable` after it, and no sandbox is left. On the first cluster (2026-11-01, d760b3f4) a `schedule_timeout` below OpenShell 0.1.5's own provisioning wait (300 s) was not honoured: `openshell sandbox create` blocked until that wait ended ("sandbox provisioning timed out after 300s"), so the job ended `sandbox_unavailable` after about 5 minutes instead of `capacity_unavailable` after 120 s; no sandbox was left. The worker now gives the command the schedule timeout as that wait (`OPENSHELL_PROVISION_TIMEOUT`) and ends it at the schedule timeout ([job environments](WORKER.md#job-environments)): check again that the job ends `capacity_unavailable` after the profile's `schedule_timeout`. Checked again on the first cluster on 2026-11-01 (7500b912): a `noroom` job (`schedule_timeout = 120`) ended `failed` with `capacity_unavailable` ("the sandbox was not placed within 120 s; no node had room") 121 s after its sandbox was created; the sandbox was deleted, the selector listed none, and its never-bound claim left no volume.
7. **Egress.** A job that fetches a host the policy denies is still denied; an admitted one still works.
8. **Retention and early release.** A failing job leaves its sandbox stopped with a deadline (`job_status`, the GUI card); "Release now" deletes it. Deleting the session environment releases a running job's sandbox and a retained one.
9. **Planned drain.** With a job running, the selector above lists its sandbox before the drain. `kubectl drain <node> --ignore-daemonsets --delete-emptydir-data` on its node stops at once, naming the `os-supervisor-*` Pods it will not evict without a controller; with `--force` it evicts them and the job's Pod (no budget protects it), and the job ends `lost` with `sandbox_lost`, as an unplanned loss would. Record what happens to a session environment's sandbox on that node (whether its next use starts it again elsewhere) and what `talosctl upgrade` does on such a node. Recorded on the first cluster (2026-11-01, d760b3f4, server dry run only): the selector listed the running job's sandbox; its workload Pod is `default--<sandbox name>` in the sandbox namespace on the profile's node, and its supervisor Pod `os-supervisor-<sandbox ID>` may run on another node (here an arm64 one); `kubectl drain --dry-run=server` stopped on the `os-supervisor-*` Pods, and with `--force` it listed the job's Pod for eviction.
10. **Nothing left.** After the checks, every job's `job_status` shows its sandbox `released`, and `$OPENSHELL_EXEC sandbox list` (step 10) lists no `ss-` sandbox beyond the disposable project's session environments, and the selector above lists none. Each job sandbox leaves a Released workspace volume of the gateway's `workspace_default_storage_size` (20 GiB on the first cluster, 2026-11-01, d760b3f4): OpenShell 0.1.5 gives every sandbox's workspace the gateway's one class, the Retain class of 2.1, and no request can choose a Delete class or an ephemeral workspace ([job sandboxes](specs/job-sandboxes.md), JS-26). Child environments leave theirs the same way. `sandbox-science-kubernetes cleanup` lists them as the job sandbox's or child environment's ("job sandbox environment …", "child environment …"); a job whose collection was complete or whose command never ran, and a child environment whose hand-back was complete, that was never ready or whose retention ended, show "no checkpoint needed (disposable)" and are deleted by name without `--without-checkpoint`; any other (a lost job, a child released before a complete hand-back) still needs the flag. Delete them after each round of checks. Seen on the first cluster on 2026-11-01 (7500b912): a job whose collection was complete, and two child environments released after complete hand-backs, were listed "no checkpoint needed (disposable)" and deleted without the flag; a child environment released by the operator's `child-environments release` (its hand-back incomplete) was refused without `--without-checkpoint`, as the rule says. That release, and `environments reconcile`, need the gateway with the worker stopped: render a Job for them with `sandbox-science-kubernetes worker-job` (`… child-environments release ID`, `… environments reconcile ID`; [offline worker commands](KUBERNETES-BUNDLE.md#offline-worker-commands)), scale the pool to zero, `kubectl create -f` the file, read its log, delete it, and scale the pool back.

Rollback: delete the disposable project's environments (their job sandboxes go with them), and remove the profiles from the worker's settings if they are not to stay.

## Order of the rollback points

A snapshot before each of: step 8's first apply, the bootstrap, and every image or schema change. Before restoring, stop the Pods that use a volume. The coordinated recovery set is the control PVC, the pool PVC, the manager PVC, the Garage artifact bucket and the Longhorn backups together; one alone does not authorize deleting a research PVC ([storage](KUBERNETES.md#storage-lifecycle)).
