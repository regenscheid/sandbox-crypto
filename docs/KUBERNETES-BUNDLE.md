# Offline Kubernetes deployment bundle

The `sandbox-science-kubernetes check|render` command prepares a deterministic JSON
Kubernetes List. It reads only its explicit, bounded site-private TOML file. It does
not read kubeconfig or referenced Secrets, call `kubectl`, apply resources, build or
publish images, or create an OpenShell runtime. No actual cluster or native ARM64
deployment is qualified by rendering or schema validation.
Its `site` subcommand generates the Secrets' contents the bundle names, from a second
private file ([generate the Secrets](#generate-the-secrets)).

The trusted application image runs control and workspace in one Pod over one block
PVC; each container mounts only its own directories of it (`control/`, which the
workspace also reads as the harness's state, and its managed home/config
directories). A second Pod, the [worker-side unit](UNIT.md), runs worker and policy middleware over their shared block
PVC; package cache is optional there. Its containers too mount only their own directories of it: the worker its state
(`worker/`), its OpenShell CLI tree with the gateway client's key (`worker-config/`) and the
policy and event stores it writes for the middleware (`middleware/`); the middleware
`middleware/`; the cache, which sandboxes reach, `package-cache/` and, read-only,
`worker/`, whose records pin what environments use. Each also mounts the managed
home/config directories its environment selects. Each of its containers runs `sandbox-science-unit serve --config /etc/sandbox-science/unit.toml --only <service>`, on one unit config the renderer makes as a ConfigMap `<name>-pool-unit` (no credential in it): a section for each service naming the settings file that service's Secret projects at `/private`, and the container's variables as the service's `pass_env`. The local launcher's unit uses the same file shape. The containers stay apart so that each keeps its own credentials, limits and probes; the Pod is ready when all are. A third Pod, the
[runtime manager](specs/kubernetes-runtime-bootstrap.md), runs the same
`trusted-app` image as `sandbox-science-runtime-manager serve` over a small PVC of its
own (the image carries the OpenShell CLI and the OpenSSH client that its
`openshell sandbox upload` needs). It alone holds an OpenShell gateway credential outside the worker, and it alone
creates, attaches to, replaces or deletes the agent runtime's Kata sandbox; it has no
Service, listener or probes and runs no agent loop or model call. Deployments use one
replica and Recreate strategy,
retain PVCs independently of Deployment ownership, and rely on the existing service
state locks. All containers run as UID/GID 1000 with fsGroup 1000, no added Linux
capabilities, no privilege escalation, a read-only root filesystem and default
seccomp. No service account token or RBAC is generated but the runtime manager's, and its
only with the opt-in `[runtime_manager.volumes]` ([the runtime's workspace
volumes](#the-runtimes-workspace-volumes)); no privileged Pod, host path, runtime agent loop
or research process is generated. Install and qualify OpenShell
separately with its own required gateway authority and isolation tier. The gateway
needs `allow_driver_config = true` with resource admission on, and each RuntimeClass
and PVC a profile names must carry the `openshell.ai/sandbox-attachable` labels
([gateway settings](KUBERNETES.md#gateway-settings-for-profile-placement)).

A first UID-1000 init container mounts only that Pod's data PVC and creates the
fixed missing state directories: `control` for the application, `worker`,
`worker-config` and `middleware` for the pool, plus `package-cache` when enabled, and
`runtime` for the runtime manager, so that each of these directories a service mounts
exists, owned by UID 1000, before the service starts. A managed home/config directory a
service's environment selects (such as the worker's `HOME`) is not among them: the kubelet
creates it at the container's first mount of its `subPath`, owned by root with the Pod's
`fsGroup` and the volume root's mode, so the service writes it through its group. This breaks the cold
volume startup dependency: workspace can initialize its empty control database
before any runtime has connected. Initialization is create-only, preserves existing
directory modes and all content, refuses symlink/non-directory collisions and does
not reset databases, recursive permissions, policies, ownership or runtime state.
The PVC mount root must already be writable through the configured fsGroup; this
helper does not repair volume-driver ownership or substitute for operator bootstrap.

## Prepare private configuration

Copy [the template](../examples/kubernetes-bundle.toml) outside Git. Set `images.app`
and `images.worker` to approved registry URLs pinned with their exact nonzero
SHA-256 digests, using the `trusted-app` and `trusted-worker` build recipes. Published
older images do not contain this increment; publication is deferred by the owner.
The template deliberately omits runnable pins. No renderer option resolves a tag,
downloads an image or substitutes a placeholder. Match both image platform coverage
and the explicit `app.architecture` / `pool.architecture` (`amd64` or `arm64`).

Set an existing namespace, bundle name, each `storage_gib` and optional
`storage_class`. `image_pull_secret` (default `ghcr-pull`) names the registry Secret in
that namespace that every rendered Pod lists in `imagePullSecrets` (the app, the pool, the
runtime manager, the maintenance CronJob's, the release and worker-command Jobs' and the checkpoint Jobs' Pods,
init containers included), since the images are private; checkpoint Jobs run in the sandbox
namespace, so the Secret must exist there too ([preparation, step 1](KUBERNETES-PREP.md#1-namespaces-and-the-pull-secret)). Use block-backed SQLite-compatible storage; RWX/NFS does not make
independent SQLite writers safe. An omitted class uses the cluster default. The
renderer cannot verify its type, binding behavior, capacity or reclaim policy.
Inspect the actual StorageClass/PV and choose Retain behavior before real data.
Do not delete the generated PVCs or run `kubectl delete -f` on the entire bundle as
ordinary shutdown. A PVC is not a backup and moving artifacts to S3 does not archive
the complete workspace or metadata recovery set.

Each of `control`, `workspace`, `worker`, `middleware`, optional `cache` and
`runtime_manager` accepts these integer bounds; missing fields use the defaults below. Requests must fit
limits and scratch must fit the ephemeral storage limit. These are per-container
trusted-service resources, independent of OpenShell research profile resources.

| Field | Default | Units |
| --- | ---: | --- |
| `cpu_request_millis`, `cpu_limit_millis` | 250, 1000 | millicores |
| `memory_request_mib`, `memory_limit_mib` | 256, 1024 | MiB |
| `ephemeral_request_mib`, `ephemeral_limit_mib` | 128, 1024 | MiB |
| `scratch_mib` | 128 | MiB for that container's `/tmp` emptyDir |

Tune these to the measured workload and node capacity. The kernel enforces resource
limits; a request alone reserves scheduler capacity. Service data must use the PVC
layout below; the image root and credential mounts are read-only. `/tmp` is scratch,
not retained state. Credentials have a separate 4 MiB memory emptyDir per service.

`[runtime_manager]` also takes the manager Pod's `architecture` (`amd64` or `arm64`;
the `trusted-app` image must cover it), `storage_gib` and optional `storage_class`
for its own `ReadWriteOncePod` PVC (attachable from any node of that architecture;
the class's CSI driver must support that access mode, so a second manager Pod, even on
the same node, can never mount its state), and
`openshell_gateway`, the gateway name of its OpenShell CLI profile. Its `/tmp` is a
memory volume, since the runtime token passes through a private file there before
upload, so its `scratch_mib` must also fit its memory limit. It accepts no
`environment` table.

## Configure the workspace model catalog

`models.main` and `models.delegated` are required. Each selects a nonsecret `alias`,
an optional `api` (`responses`, `chat` or `messages`) and an optional `effort`; the
optional `models.reviewer` selects the reviewer role. These become the workspace CLI's
`--agent-model`, `--agent-api` and `--agent-effort` options, enabling the project
model settings GUI instead of leaving it unavailable. A role without `api` gets the run
service's choice: the agent runtime asks the gateway's model information when it starts,
and calls an alias whose provider the gateway lists as `anthropic` through `messages`
(Claude's Messages API), any other through `responses`
([context management](specs/context-management.md), CM-41). The renderer sets the site's
`model.default_api` to `responses` for this unless the site file sets it. A research
role without an `effort` defaults to `high` on the Messages API (Anthropic's advice for
agentic work; `max` is Claude Opus 5.5's costliest level) and to `max` on the others; a
configured reviewer defaults to `medium` on every API. For a role whose API the run
service chooses, the renderer gives both (`model.reasoning_effort` and
`model.messages_reasoning_effort`, and the workspace's `--agent-effort` and
`--agent-messages-effort`), and the run service applies the one for the API it chose;
the workspace shows it as the deployment default, with both values. An explicit
`effort` applies on every API. Set the reviewer's alias to the site's approved cheaper
reviewer model. One shared alias must have the same
API in every role, or none in every role, though effort is per role, and the site file's
`model.api` may not name a catalog alias. The site file's `model.refusal_fallback` names a
Claude alias's fallback for a call its model declines, such as
`{ research = "claude-opus-4-8" }` ([context management](specs/context-management.md),
CM-42a); the runtime manager passes it to the agent runtime, whose Messages adapter asks
the fallback. None by default.

The example names generic research/reviewer aliases, not real gateway routes. This
catalog contains no model endpoint, API key or credential and makes no LLM calls.
Keep the control settings and separately installed runtime's model allowlists,
adapters and effort defaults aligned with this catalog. The renderer cannot inspect
the private `control.json` or verify gateway availability. Configuring the GUI does
not itself start the runtime or enable math-repair model calls in the workspace.

## Prepare existing Secrets and recovery state

The operator creates the named Secrets through the site's existing secure workflow.
The renderer generates no Secret contents, tokens, settings or model credentials;
`sandbox-science-kubernetes site` generates them as files, with these bindings
([generate the Secrets](#generate-the-secrets)), and the operator creates the Secrets
from those files.
Each service receives a different private memory volume mounted at `/private`.
Only its init container mounts that service's projected Secret at `/source`; the
narrow image helper copies selected files to regular mode-600 files owned by UID
1000. Main containers cannot mount the Secret projection or another service's
private credential volume. Identical init retries preserve files, while changed
credentials require an intentional Pod recreation. Existing credential checks stay
enabled. Kubernetes still exposes the original Secret to administrators with the
corresponding cluster authority; this is not a replacement for cluster Secret policy.

| Secret setting | Required keys copied to `/private/<key>` |
| --- | --- |
| `secrets.control` | `control.json`, `runtime-manager-token.sha256`, `worker-token`, `control.crt`, `control.key`, `worker-ca.crt`; with `[mcp_direct]` also `mcp-check-token.sha256`, and with `[connectors]` too `managed.toml` |
| `secrets.workspace` | `worker-token`, `worker-ca.crt`; with `[mcp_direct]` also `mcp-check-token`, which no other Secret may project |
| `secrets.worker` | `worker.toml`, `worker.crt`, `worker.key` |
| `secrets.middleware` | `middleware.toml`, `middleware.crt`, `middleware.key` |
| optional `secrets.cache` | `cache.toml` |
| `secrets.runtime_manager` | `runtime-manager.json`, `control-models.json`, `manager-control.token`, `model.key`, `control-ca.crt`, and the OpenShell CLI profile `active-gateway`, `gateway-metadata.json`, `gateway-ca.crt`, `gateway-tls.crt`, `gateway-tls.key`; with `[mcp_direct]` also `manager-worker.token`, `agent-mcp-project-policy.yaml`, `agent-mcp-ceiling.yaml` and `agent-mcp-targets.yaml` ([the direct MCP path](#the-direct-mcp-path-opt-in)), and with `[connectors]` too `sealing-key.json`, the registrar's private key ([connector sandboxes](#connector-sandboxes-opt-in)) |

The runtime manager's Secret is its own (no other service may name it) and takes no
`extra_files`. No other service's `extra_files` may name `manager-control.token`,
`model.key` or a gateway profile key. Its copy init places the profile keys as the
pinned CLI's tree under `/private/xdg`: `openshell/active_gateway` (the key
`active-gateway`, holding exactly the `openshell_gateway` name),
`openshell/gateways/<openshell_gateway>/metadata.json` and that directory's
`mtls/ca.crt`, `mtls/tls.crt` and `mtls/tls.key`. Every other key keeps its name
under `/private`. The profile's client certificate is the manager's own, issued by the
gateway's client CA; without OpenShell OIDC roles it has platform-admin authority on
the gateway, and revoking it means replacing the client CA
([R1](specs/kubernetes-runtime-bootstrap.md#decisions-2026-10-22)).

Beside the profile, at `/private/xdg/openshell/known_hosts`, the manager's container
mounts a 4 MiB memory volume of its own (`runtime-manager-host-keys`), the one place
under `/private` it may write. Since 0.1.11 OpenShell's CLI checks a sandbox's SSH host
key at every `sandbox upload`, which is how the manager installs the runtime's settings
and credentials, against the fingerprint the gateway publishes. It keeps the key it
admitted in a file there (`<gateway>/openshell-<sandbox>.<workspace>`) for its `ssh` to
read, and fails the upload when it cannot write it (`sandbox exec`, which runs over the
gateway's gRPC, makes no SSH connection). The copy init
makes the mount point (`--directories`), since a container runtime makes none in a
read-only mount. A pin is a cache of what the gateway publishes, not a credential; the
manager removes a sandbox's when it has deleted the sandbox, since OpenShell never does
and each runtime sandbox is named anew.

`name` selects the pre-existing Secret. `extra_files` may list up to 24 additional
unique leaf keys (up to 64 characters, letters/digits/dot/dash/underscore), such as
pool tokens, policy ceiling, targets, gateway CLI configuration, public verification
keys, S3 configuration or a standard credential-chain file. Required keys are always
copied. Every listed key must exist; unrelated Secret keys are not projected. Keep
all absolute paths in private settings aligned with `/private` and the PVC layout.
Do not put token or key values in TOML, shell arguments or the rendered JSON.

Each service's `environment` table can select standard SDK discovery paths. File
values for `AWS_SHARED_CREDENTIALS_FILE`, `AWS_CONFIG_FILE` and `AWS_CA_BUNDLE` must
be exact `/private/<key>` paths projected for that same service. `AWS_PROFILE` and
`AWS_REGION` accept bounded names; explicit application S3 settings still determine
the configured endpoint/region. Metadata credentials remain disabled through
`AWS_EC2_METADATA_DISABLED = "true"`, which cannot be changed to false. No inline
access-key/session-token variables, arbitrary process/code-path environment,
proxy configuration or TLS-verification bypass is accepted.

For example, grant the workspace a separate object-store principal and create its
private credential/config keys through the site's Secret workflow. The workspace reads
evicted content (cold downloads) and also **writes the originals of user uploads
itself**: once the backing is configured, an upload succeeds only after its verified
remote copy, so a read-only workspace principal makes every upload fail as unavailable
(the store answers 403). Give it write access to the artifact bucket if uploads are
used; a read-only principal suits a deployment that accepts no uploads:

```toml
[secrets.workspace]
name = "workbench-workspace"
extra_files = ["s3-credentials", "s3-config"]

[workspace.environment]
AWS_SHARED_CREDENTIALS_FILE = "/private/s3-credentials"
AWS_CONFIG_FILE = "/private/s3-config"
AWS_PROFILE = "artifact-reader"
```

Only paths and the profile name appear in the rendered manifest. The credential
file holds the actual keys; do not put them in this TOML. Select a suitable writer
profile separately under `control.environment` (control and the workspace both need
write on the artifacts bucket: control for publications, the workspace for upload
originals), and use another prefix-limited
principal for checkpoints ([workspace checkpoints](#workspace-checkpoints)). The
renderer validates file selection, not the permissions, certificate contents or SDK
profile correctness.

OpenShell CLI state may need a persistent home/config tree prepared by the trusted
operator on the pool PVC. The optional `worker.environment.HOME` value is exactly
`/var/lib/sandbox-science/worker-home`; `XDG_CONFIG_HOME` is exactly
`/var/lib/sandbox-science/worker-config`. Other roles can select their corresponding
`<role>-home` / `<role>-config` paths. Prepare those owned, private directories and
the CLI's real directory structure before use; selecting a directory does not
initialize a gateway identity or populate it from flat Secret keys. A standalone
`gateway.toml` extra file is not automatically a complete OpenShell CLI profile.
The pinned CLI's XDG tree includes `openshell/active_gateway` and
`openshell/gateways/<name>/metadata.json` plus the gateway's
`mtls/ca.crt`, `mtls/tls.crt` and `mtls/tls.key`; preserve that actual tree through
the trusted operator's existing secure configuration workflow.
The worker's UID must be able to write under that tree's `openshell/` directory, as it
can on the pool PVC: since 0.1.11 the CLI keeps the SSH host key of each sandbox it
reaches over SSH in `openshell/known_hosts/<gateway>/`, and fails a `sandbox upload` or
an executor connection whose pin it cannot write. The worker removes a sandbox's pin
when it has deleted the sandbox.
Default HOME is the existing per-container `/tmp` scratch volume. Engine/gateway
credentials belong only in the worker's trusted state/private settings and the
runtime manager's Secret, never in the application containers. The renderer still does not mount kubeconfig or an engine
socket or grant cluster authority to any application.

Configure the actual service settings using the existing
[worker](WORKER.md), [control architecture](ARCHITECTURE.md) and
[policy middleware](POLICY-MIDDLEWARE.md) documentation. Important cluster bindings:

* `control.json`: `state_dir` is `/var/lib/sandbox-science/control`, `listen` is
  `0.0.0.0:8443`, `tls.certificate` is `/private/control.crt`, `tls.private_key`
  is `/private/control.key`. Control mints the runtime's generation and token itself
  (KRB-6): `runtime_token_file` is
  `/run/sandbox-science/runtime-credentials/runtime.token`, a memory volume only
  control mounts; `generation_file` is
  `/var/lib/sandbox-science/control/runtime-generation`; `generation` is a placeholder
  never issued; `manager_listen` is `0.0.0.0:8444` and `manager_token_sha256_file` is
  `/private/runtime-manager-token.sha256`, the lowercase SHA-256 hex of the manager's
  bearer token. There is no static runtime token.
  `worker` is `https://<name>-worker.<namespace>.svc:8100`, `worker_ca_file` is
  `/private/worker-ca.crt` and `worker_token_file` is `/private/worker-token`.
  Record the trusted runtime image revision, permitted projects, model
  aliases/effort and other required settings; the renderer cannot infer them.
* `runtime-manager.json` ([settings](specs/kubernetes-runtime-bootstrap.md#the-manager-as-built)):
  `state_dir` is `/var/lib/sandbox-science/runtime`; `control_url` is
  `https://<name>-control.<namespace>.svc:8443` and `manager_url` the same host at
  `8444`; `control_ca_file` is `/private/control-ca.crt`, `manager_token_file`
  `/private/manager-control.token` (whose digest is control's
  `runtime-manager-token.sha256`), `control_models_file` `/private/control-models.json`
  (a copy of `control.json`, or its model part) and `model_key_file`
  `/private/model.key`. `openshell.env.XDG_CONFIG_HOME` defaults to `/private/xdg`,
  where the profile is mounted; the manager passes the CLI only `openshell.env` and
  its standard environment. `image`
  and `revision` are the `orchestrator` runtime image's digest and source revision
  (matching `control.json`'s `image_revision`), `policy` the runtime sandbox's
  OpenShell target (control's runtime Service, the model gateway) and `runtime` its
  Kata, amd64 Kubernetes profile; `recover_infrastructure` opts into bounded
  automatic replacement. The container sets
  `SANDBOX_SCIENCE_RUNTIME_MANAGER_SETTINGS=/private/runtime-manager.json`.
* `worker.toml`: `listen = "0.0.0.0:8100"`, `[tls]` certificate/private key point at
  `/private/worker.crt` and `/private/worker.key`. Use state under
  `/var/lib/sandbox-science/worker`; OpenShell policy and event stores point at
  `/var/lib/sandbox-science/middleware` on the same pool PVC. Configure the actual
  OpenShell backend, CLI configuration, ceiling, target addresses, trusted profile
  image pins and project-scoped client tokens. The control client gets only its
  approved project operations, including artifact retention; the workspace token
  remains a separate observation/cancellation principal without retention authority.
* `middleware.toml`: `listen = "0.0.0.0:50051"`, state under
  `/var/lib/sandbox-science/middleware`, with its TLS certificate/key at
  `/private/middleware.crt` and `/private/middleware.key`. Configure the actual
  gateway verifier/audience and targets; listener TLS alone does not authenticate
  supervisor requests. OpenShell must trust this certificate and send tokens.
* Optional `cache.toml`: `listen = "0.0.0.0:8090"`, retained cache under
  `/var/lib/sandbox-science/package-cache`, bounded storage/temp settings, explicit
  package upstreams and `public_url` matching the reachable cache Service. The
  package cache uses its existing HTTP protocol; it is reachable only from approved
  sandbox peers under the rendered NetworkPolicy.

Certificates must cover their Service DNS names: `<name>-control.<namespace>.svc`,
`<name>-worker.<namespace>.svc`, `<name>-middleware.<namespace>.svc` and any exact
names selected by the operator. Runtime callback URL is
`https://<name>-control.<namespace>.svc:8443/control`, with its trusted CA supplied
through the runtime's private settings. Certificate and hostname verification must
remain enabled in clients. Kubelet HTTPS probes do not verify the server certificate;
validate client trust independently before claiming an encrypted working deployment.

If using [S3 artifacts](ARTIFACT-S3.md), both trusted control and workspace servers
open the artifact store: control needs its scoped retention/write access and the
workspace needs read-only GET/HEAD access to the same artifact prefix for cold
downloads. Give each its own standard-chain credential file/profile as above; no
credential is exposed to the browser. Workspace checkpoints use buckets and keys of
their own, independently of scientific artifacts.
No S3 key belongs in research sandboxes. Coordinate metadata, backing settings,
retained blobs, worker ownership/bindings and complete workspace checkpoints as a
recovery set. This bundle does not initialize project policy/bindings or restore it.

## Generate the Secrets

```sh
sandbox-science-kubernetes site --config /path/to/private-site.toml --output /path/to/new-directory
```

`site` reads a second private file, [the site template](../examples/kubernetes/site.toml),
which names the bundle TOML (the renderer's own loader and checks read it, so the bundle's
name, namespace, Secrets and `[models]` catalog are given once) and adds what only the
Secrets hold. Like the bundle TOML it holds no secret value, only paths, relative to the
file:

| Key | What |
| --- | --- |
| `bundle`, `worker_policy`, `targets`, `ceiling` | The bundle TOML; the project policy granted to every project; the OpenShell targets file (`sandbox.middleware` must be `openshell.registration`, and with the cache its `package_cache` must be `<name>-cache.<namespace>.svc.<cluster_domain>:8090`); the pool ceiling. The policy library parses all three |
| `pool_id` | The worker's pool, the bundle's name by default |
| `cluster_domain` | The cluster's DNS domain, `cluster.local` by default (CoreDNS's `kubernetes <domain>` line: `kubectl -n kube-system get configmap coredns -o yaml`). OpenShell's sandbox DNS ignores the Pod's search domains, so a sandbox resolves only fully qualified names: every name a sandbox reaches is `<service>.<namespace>.svc.<cluster_domain>`: the package cache in `worker.toml`'s `package_cache`, the cache's `public_url` and the targets file, and, since the agent runtime runs in a sandbox, `runtime-manager.json`'s `control_url` (and `manager_url`, which must name the same host) and the runtime policy's control, worker and model hosts. Other trusted Pods keep the `.svc` names their search domains complete |
| `[[projects]]`, `[skills]` | As in the launcher's config (`id`, at most 63 characters, [see projects](PROJECTS-AND-SESSIONS.md#as-built-the-harnesss-project-records); `profile`, `sessions`, `skills`; `embedding_model`, `metadata_model`, `packs`); each profile must be one of `[profiles]` |
| `[model]` | The launcher's `[model]` without `name`, `delegated` and `reviewer`, which come from the bundle's catalog with its APIs and its efforts defaulted as the workspace's options default them (`max`, reviewer `medium`): `url`, `api_key_file` (the runtime manager's key), `watcher`, and `api`/`reasoning_effort` for aliases and roles outside the catalog. Its run service settings (`review_token_budget`, `review_calls_per_hour`, `final_review`, the watcher's limits) are control's defaults in `control.json`, as the launcher's are its run service's: `final_review = "hold"` holds every run's final answer for its review in the projects that set none of their own (`project review`). `url` is https, or http to an in-cluster Service (`*.svc`, `*.svc.<cluster_domain>`), whose key then crosses the Pod network unencrypted. The agent runtime reaches it from its sandbox, so an in-cluster name must be fully qualified (`http://litellm.litellm.svc.<cluster_domain>:4000/v1`); a bare `*.svc` name is refused |
| `[runtime]` | The `orchestrator` image by digest, its full source `revision`, `recover_infrastructure`, and its Kata placement |
| `[worker]` | `max_environments` (1 to 1000; the worker's default, 8, when unset): the most session environments, not job sandboxes or child environments, that the projects of control's worker client and of the workspace's may have at once, rendered into each of those two clients' `[[clients]]` entries in `worker.toml` (the runtime manager's binding-only client makes none). The worker keeps this limit per client, so that one cannot fill the pool's host with sandboxes ([clients limited to projects](WORKER.md#clients-limited-to-projects)); a client at it is refused with `policy_denied` ("this client's projects have N environments, its limit; delete one first"). Raise it when a site's projects keep more than eight session environments alive, such as scratch environments beside the sessions'; a change reaches the worker with the regenerated `worker.toml` Secret and a pool restart. `label_environments` (default `false`): `worker.toml`'s `openshell.environments.label_environments`, which gives each sandbox the worker creates the label `sandbox-science.io/environment=<environment ID>` and lets reconciliation of an unknown creation look for it. Confirmed on the test instance's OpenShell 0.1.5 gateway on 2026-10-26: the label appears on the OpenShell sandbox, not on the Kubernetes Sandbox object or its Pod, so select by it through `openshell sandbox list`, not `kubectl`; `[worker.job_profiles.<name>]`, the job sandbox sizes ([job sandboxes](WORKER.md#job-environments)): a placement (below) plus `description` and, optionally, `wall_time_max`, `schedule_timeout`, `max_concurrent`, `stage_max_bytes` and `collect_max_bytes`, rendered into `worker.toml`'s `openshell.environments.job_profiles`, so a `site` run keeps them; and `max_job_sandboxes`, `job_retention`, `job_retention_per_project` (the worker's defaults when unset). A project's policy grants the sizes; `[worker.child_profiles.<name>]`, the sizes of delegated runs' own environments ([child environments](WORKER.md#child-environments)): the same keys as a job size plus `isolation_tier` (3 unless set; 2 or 3, since the placement is Kata), rendered into `worker.toml`'s `openshell.environments.child_profiles`, with `default_child_profile`, `max_child_environments`, `child_retention` and `child_retention_per_project` (the worker's defaults when unset); a project's policy grants them (`resources.child_profiles`, `resources.child_environments_max`) |
| `[profiles.<name>]` | Each research base profile's image by digest and Kata placement |
| `[openshell]` | The gateway `endpoint` (`https://host:port`; only the trusted manager and worker use it, so `https://openshell.openshell.svc:8080` works on any cluster domain, and the chart's server certificate covers `openshell.openshell.svc`), `gateway_id` (`openshell`), the middleware's `registration` (`sandbox-science-policy`), optional `audience` and `admin_hosts` (the deployment's own public addresses are the bundle's `network.owner_addresses`, [below](#explicit-network-authority)), `jwt_public_key` (the gateway's extension-token public key, from OpenShell's own Secrets), and the `manager` and `worker` client identities, each `ca`, `certificate` and `key` PEM paths issued by the gateway's client CA (prep step 5.1) |
| `[cache]` | Exactly when the bundle has `secrets.cache`: the package cache's settings besides its listener, URL and directories (`cache_dir`, and `worker_state_dir`, the worker's state on the same PVC, whose environments' lockfiles pin files against eviction). It must enable at least one ecosystem (`pypi`, `conda`, `cargo`, `go`, `npm`, `opam`, `hackage`; `{}` takes that ecosystem's defaults): a cache with none answers 404 to every request, so `site` refuses it |
| `[extra_files.<service>]` | A file for each other key the bundle's `extra_files` names, such as `s3-credentials` |
| `sealing_key` | With `[connectors]`: a private file for the registrar's key pair, which the first render makes there (mode 600) and each later render reads, so that the credentials sealed to its key stay good; without it each render makes a new pair ([connector sandboxes](#connector-sandboxes-opt-in)) |

A placement is `runtime_class_name` (`kata` or `kata-*`, default `kata`), the
`node_selector` labels the site's Kata nodes carry, and `requests` and `limits`
(`cpu_millicores`, `memory_mib`, `ephemeral_storage_mib`); `kubernetes.io/arch = amd64` is
always added, since arm64 nodes cannot run Kata.

It writes into a new directory, or an empty one of the user's (it refuses a non-empty
one, as the renderer never overwrites its output), every file mode 600 and directory 700:

- `secrets/<service>/`: for each Secret, exactly the required keys and the bundle's
  `extra_files`. The worker's `extra_files` must name `pool-token`, `ceiling.yaml` and
  `targets.yaml`, the middleware's `ceiling.yaml` and `gateway-public.pem`; only the
  worker may name `pool-token`. `ceiling.yaml`, `targets.yaml` and `gateway-public.pem`
  are the site's files wherever a Secret names them; any other key comes from
  `[extra_files]`.
- `pool/worker-config/`: the worker's OpenShell CLI tree for the pool PVC
  (`openshell/active_gateway`, `openshell/gateways/<gateway>/metadata.json` and its
  `mtls/`), as `openshell gateway add` writes it, with `runtime_manager.openshell_gateway`
  as the gateway's name. The manager's profile keys are the same tree from its identity.
- `gateway/`: `middleware-ca.crt`, the CA the gateway must trust for the middleware, and
  `openshell-values-middleware.yaml`, OpenShell chart values that mount it from a
  ConfigMap `<name>-middleware-ca` at `/etc/openshell-middleware/<name>/ca.crt` and
  register the middleware under `gatewayConfig."openshell.supervisor"` (the chart takes
  literal dotted keys there; a nested `openshell:` map renders invalid TOML). The gateway
  reads `tls_ca_cert_path` itself and ships the PEM to the supervisors inside their
  configuration, so only the gateway's Pod needs the CA. The README gives the
  `kubectl create configmap` and `helm upgrade` commands; the gateway restarts and
  connects to the middleware at startup, exiting if it cannot, so apply the bundle first.
- `bootstrap/policy.yaml`, with `[fetches]` `bootstrap/helpers.yaml` (the first helper
  policy, [fetch sandboxes](#fetch-sandboxes-opt-in)), `secrets.sh` (one `kubectl create
  secret generic` per Secret, `--from-file` only, no value inline) and a `README.md` with the
  remaining steps and every `TODO(operator)`.

What it generates: a private CA (ECDSA P-256) and server certificates for
`<name>-control`, `<name>-worker` and `<name>-middleware` at `.<namespace>.svc` and
`.<namespace>.svc.<cluster_domain>`; a 32-byte random token for each link, without a
newline (control's `worker-token`, the workspace's, the worker's `pool-token` and the
manager's `manager-control.token`, whose lowercase SHA-256 hex is control's
`runtime-manager-token.sha256`); with `secrets.cache`, one more such key,
`cache-attribution.key`, written into both the middleware's and the cache's Secret, which
`middleware.toml`'s `cache_attribution_key_file` and `cache.toml`'s `attribution_key_file`
name at `/private/cache-attribution.key`, so the cache serves only requests the middleware
attributed ([package cache](PACKAGE-CACHE.md#logging-and-limits)); and the settings with the bindings above, through the
launcher's own builders (`control.json`'s model part and run settings, the worker's
client entries, the runtime's OpenShell target) and models (`RuntimeManagerSettings`).
`control-models.json` is `control.json`'s model part. The worker declares
`isolation_tier = 3`, `node_kernel_releases = ["*-talos"]` and a Kubernetes profile for
each base profile; `control.json` names the `trusted-app` image's Node and math checker
(`/usr/local/bin/node`, `/usr/share/sandbox-science/math`). The
middleware verifies the gateway's tokens with the given public key. The CA's key is
never written: renewing a certificate or rotating a token means generating a new
directory, replacing every Secret and recreating the Pods. A deployment generated before
the attribution key gets it the same way: replace the middleware's and the cache's
Secrets together, since a key on one side only refuses every package request, and
restart the pool Pod. The tests load each settings
file through the model its service starts with.

What it cannot generate, each a `TODO(operator)` in the README: applying the gateway's
values (merged by hand if the site's own OpenShell values already set
`server.extraVolumes`, `server.extraVolumeMounts` or `"openshell.supervisor"`, since Helm
does not merge lists), and the gateway's signing of extension tokens with the key whose
public half is `jwt_public_key`; the client identities, which the gateway's CA issues;
and the project initialization (`policy add`, `project create`, `session open`), whose
commands the README lists. `runtime-manager.json`'s `policy.worker_api` names the worker
Service only because `OrchestratorTarget` requires one; the runtime never calls it and
the pool's NetworkPolicy refuses it. Skill packs are not imported. With the bundle's
`[mcp_direct]` it also generates the [direct MCP path](#the-direct-mcp-path-opt-in)'s files;
the provider's Secret is the operator's.

## Explicit network authority

Default-deny policies select only this bundle's trusted Pods. Additive allow rules
permit app-to-worker TCP 8100, approved `network.runtimes` to control TCP 8443,
the runtime manager's Pod (and nothing else) to control's manager port TCP 8444, and
approved `network.supervisors` and the `network.gateway` peer to middleware TCP 50051
(OpenShell 0.1.14's gateway connects to each registered middleware at startup and exits,
"middleware registration failed", if it cannot). The runtime manager accepts
no connection; it reaches only DNS, control's TCP 8444 and the required
`network.gateway` peer and ports (the OpenShell gateway). The pool Pod reaches the same
gateway peer and ports, since the worker creates every research sandbox through the
gateway with its own client identity; the app Pod does not. Cache TCP 8090 requires both
`secrets.cache` and nonempty `network.sandboxes`. With `[mcp_direct]`, the runtime manager
also reaches the worker's TCP 8100, and the pool admits it there, to bind the runtime's
sandbox, or with `[connectors]` each connector sandbox; with `[connectors]` the app Pod
also admits `network.runtimes` to control's connector listener, TCP 8445
([connector sandboxes](#connector-sandboxes-opt-in)). These are approved peer selectors,
not a promise that arbitrary OpenShell Pods have the template's labels. Sandbox traffic leaves through each sandbox's OpenShell supervisor Pod, so
`network.runtimes` must select supervisor Pods; their labels are fixed by OpenShell, so
the rule admits every supervisor of the gateway, and the runtime token decides which
connection control accepts ([runtime bootstrap](specs/kubernetes-runtime-bootstrap.md)).
A selector peer in `network.runtimes`, or in `network.sandboxes` (the research sandboxes
that reach the cache, whose traffic leaves through their supervisors too), must therefore
carry the pod labels `openshell.ai/component = "supervisor"` and this gateway's
`openshell.ai/gateway-id`.

Every peer uses either a canonical non-default CIDR or explicit namespace labels
with optional Pod labels. Empty selectors and `0.0.0.0/0` / `::/0` are refused. DNS
uses the explicit `network.dns` peer for TCP/UDP 53. Configure the actual CNI's DNS
labels/address; the example assumes conventional CoreDNS labels, which may differ.
Each `network.app_egress` or `network.pool_egress` entry names a peer and up to 16
TCP ports. Supply gateway, S3 and package upstream destinations explicitly:

```toml
[[network.pool_egress]]
ports = [443]
peer.cidr = "192.0.2.20/32" # documentation-only; replace with the approved private site value
```

With `[network.cluster]`, the renderer refuses an `app_egress`, `pool_egress` or
`checkpoint.object_store` CIDR that overlaps the cluster's own Pod or Service CIDRs or
its API server's address, naming both fields: the cluster's own Pods, Services and API
server are reached through selectors, and a CIDR over them would open far more than its
one destination. The fields are optional; without the table, `check`, `render` and
`site` say the check was skipped:

```toml
[network.cluster]
pod_cidrs = ["10.42.0.0/16"]        # up to 8; a dual-stack cluster has one per family
service_cidrs = ["10.43.0.0/16"]    # up to 8
api_server = "192.0.2.50"           # optional: the API server's address outside the Service range
```

`network.owner_addresses` lists the deployment's own public addresses and prefixes, as IP
addresses or CIDRs without host bits (at most 16), such as the nodes' global IPv6 prefix,
the site's WAN address and the ingress addresses. `site` writes it into the worker's and
the middleware's settings, where the hard floor denies every address within them and the
public ranges compiled into sandbox policies leave them out ([policy](POLICY.md)), so
research code allowed a public `GET` cannot reach the owner's own services. It is empty
by default, and its values stay in the private bundle file. An invalid entry or an
overlap is reported by its location, never its value.

```toml
[network]
owner_addresses = ["198.51.100.7", "2001:db8:5::/48"]   # documentation values; replace privately
```

No public/default egress, host/node authority or DNS-name-based network permission
is inferred. Dynamic external addresses need an operator-managed IP set or CNI
policy outside this renderer. CNI enforcement, Service DNAT ordering, node-local DNS,
host-network supervisors and OpenShell's independently scheduled supervisors need
live qualification. NetworkPolicy cannot authenticate a permitted IP/label, and
does not replace middleware token verification or OpenShell sandbox policy.

## The direct MCP path (opt-in)

Without it the agent has no connectors. With it, the agent's connector calls take the
direct path (D98, [MCP connectors](MCP-CONNECTORS.md#the-direct-path)): control's run
service admits each call and the agent runtime's own client makes it from its sandbox,
through OpenShell's native `protocol: mcp` rules and the policy middleware. It is the only
MCP path since the MCP proxy retired (2026-10-26). Nothing of the proxy is rendered.

```toml
[mcp_direct]
project = "crypto"                        # a site project: the policy the middleware applies
provider = "crypto-research-mcp"          # the OpenShell provider (the default)
provider_secret = "research-mcp-provider" # the Secret the operator creates (below)
# index = ["crypto-research-mcp/e-print-mcp"]
# [mcp_direct.canaries]                   # on by default, as below
# enabled = true
# interval = 900                          # seconds, 60 to 86400
[mcp_direct.servers.crypto-research-mcp]
credentials = { "CF-Access-Client-Id" = "CF_ACCESS_CLIENT_ID", "CF-Access-Client-Secret" = "CF_ACCESS_CLIENT_SECRET" }
[mcp_direct.about]
"crypto-research-mcp" = "Cryptography research servers"
```

Each server must be one of the site policy's, whose URL it takes, and one the floor and the
pool ceiling admit. The servers' tools reach the runs of `project` only, since the runtime's
sandbox is bound to that project's policy revision: with other `[[projects]]` in the site
file, `site` and `check --site` say on standard error which project gets the connectors
and which do not (`notice:` lines). With it:

- **The renderer** gives the runtime manager's Pod an init container,
  `register-mcp-provider`, after its copy init: it runs
  `python3 -I -m sandbox_science.launcher.access_provider --from-environment` with the
  manager's OpenShell CLI profile, and the Secret `provider_secret`'s two keys,
  `CF_ACCESS_CLIENT_ID` and `CF_ACCESS_CLIENT_SECRET`, as its environment (each by name, with
  `secretKeyRef`: never any other key of the Secret) and no other container's, and creates the
  provider in the gateway when the gateway lacks it, before the manager starts. An existing
  provider it updates only on the manager's `request refresh-provider`, which it finds on the
  manager's volume and answers (`--refresh-marker`): an update closes every connection of every
  sandbox the provider is attached to. The Secret holds those two
  keys only; the operator makes it from a file
  ([prep](KUBERNETES-PREP.md#the-direct-mcp-paths-provider)). The manager's NetworkPolicy
  adds the worker's TCP 8100, and the pool's admits the manager there.
- **The site generator** compiles the runtime sandbox's egress from the site's policy, pool
  ceiling and targets (`launcher.direct_mcp`, as `sandbox-science up` does) to refuse a
  bundle whose files do not compile: one inspected `protocol: mcp` endpoint per server,
  bound to the provider's credentials and admitting only the runtime's interpreter, and the
  policy middleware (the targets file's registration) for their hosts, with the project and
  the caller `agent-runtime`. It writes the three files into the manager's Secret
  (`agent-mcp-project-policy.yaml`, `agent-mcp-ceiling.yaml`, `agent-mcp-targets.yaml`),
  from which the manager compiles the egress itself, and a token for the worker,
  `manager-worker.token`, generated apart from the manager's control token (which control sees
  on every manager request), whose client (`manager`) the worker knows as `binding_only` for
  that project alone: it may bind and unbind the runtime's sandbox and read the project's
  classification revisions in force (`GET /v1/runtime-classifications`), and reach no other
  route ([worker](WORKER.md)).
  `runtime-manager.json` gets the `worker` link (the worker Service, verified with the
  private CA in `control-ca.crt`) and `mcp` (the three files, the servers with their
  credential headers, and the provider);
  `control.json` gets `direct` (the run service's servers, `about` and `index`),
  `canaries` (the direct path's project and servers, every `[mcp_direct.canaries]` `interval`
  seconds, 900 by default, as the host launcher writes them; control refuses the
  workspace's listing report without it, so "Check availability" would return
  `unavailable`; `enabled = false` omits it) and
  `check_token_sha256_file`, the digest (`mcp-check-token.sha256`) of the workspace's token
  for the user's availability check (`mcp-check-token`, in the workspace's Secret alone); and
  `middleware.toml` gets `mcp_listings = true` and `[inspect]` at the middleware's defaults
  (on; 16 KiB of arguments, 64 KiB of each answer and 8 MiB a run recorded; the shipped
  patterns), which the operator may change ([MCP traffic
  inspection](POLICY-MIDDLEWARE.md#mcp-traffic-inspection)).
- **The workspace** gets the MCP services view as `sandbox-science up` wires it: the
  project and its servers with their `about` purposes (`--mcp-project`, `--mcp-service`), and
  the user's **Check availability**, which asks control's `POST /mcp-check` by control's
  Service name, `https://<name>-control.<namespace>.svc:8443`, with its own token
  (`--mcp-check-token-file`) and the site's private CA (`--mcp-check-ca-file`, its
  `worker-ca.crt`, which signs control's certificate too). The app Pod's NetworkPolicy
  admits the app Pod itself to TCP 8443, and lets it reach it, for that call alone.
- **The runtime manager** compiles the egress at each creation of the runtime's sandbox,
  bootstrap and replacement alike (`runtime_manager.fence`), with the project's
  classification in force: it reads each server's revision through the worker (the file as
  stored, which it checks against its digest) and compiles with it where one is bound, else
  with the checked-in file, as the host launcher does. It merges the egress into the
  sandbox's policy beside its platform services, attaches the provider to the sandbox
  (`--provider`), labels it with its project (`sandbox-science.io/project`, which the worker
  checks before binding), binds the sandbox to the project's revision through the worker
  once it is Ready, and gives the runtime its servers in `runtime.json`, with the tools that
  sandbox's fence admits (kept as `runtime-mcp.json` in its state, for every attach to the
  sandbox). It never reads the provider's values.

The egress is compiled from the site's policy file: after a new policy revision, generate the
Secrets anew. A classification revision accepted while the runtime runs reaches its fence at
the next replacement (`sandbox-science-runtime-manager request replace`, or an automatic one);
the middleware decides each call by the revision in force meanwhile, so the stale fence
refuses a widening and never admits more than the middleware allows. A binding the worker
cannot read leaves the servers concerned on the checked-in file with a warning in the
manager's log, and the middleware refuses their calls; a worker that does not answer, a file
that does not check against its digest, or a revision that does not compile into a fence
leaves them on the checked-in file too, while the middleware decides by the classification
in force. The manager compiles before it deletes the old sandbox
([project revisions](MCP-CONNECTORS.md#project-revisions)).

## Connector sandboxes (opt-in)

Off by default: without `[connectors]`, `[mcp_direct]` serves its one project on the direct
path, as above. With it, each connector project of the managed records gets a connector
sandbox of its own, which makes that project's MCP requests under that project's policy, and
the agent runtime's sandbox makes none; `[mcp_direct] projects` and its servers are the
records the site's file makes first, and the app, the CLI or another file can make any
project of the site a connector project, or assign it a server, without a render
([managed connectors](specs/managed-connectors-and-skills.md#m2-as-built), MC-25 to MC-28) ([connector sandboxes](specs/connector-sandboxes.md),
[MCP connectors](MCP-CONNECTORS.md#connectors-for-every-project-proposed)). It needs
`[sandboxes]`. Keep it off until the lab on a cluster has run: the connector sandboxes the
manager makes have not run on one yet. Each project's page then shows its own services in
the states control's status gives them, a project the manager fences being one whose
connector is down, its services unavailable, never one whose policy leaves them out
([connector sandboxes](specs/connector-sandboxes.md), CS-20, CS-34).

```toml
[mcp_direct]
projects = ["crypto", "lattice"]          # the projects that get connector sandboxes
provider = "crypto-research-mcp"
provider_secret = "research-mcp-provider"
[mcp_direct.servers.crypto-research-mcp]
credentials = { "CF-Access-Client-Id" = "CF_ACCESS_CLIENT_ID", "CF-Access-Client-Secret" = "CF_ACCESS_CLIENT_SECRET" }
# projects = ["crypto"]                   # this server for some of them only

[connectors]
# max = 8                                 # at most 32 projects
# runtime_class_name = "kata"             # by default the agent runtime's class and node labels
# node_selector = { "example.org/kata-capable" = "true" }
# requests = { cpu_millicores = 100, memory_mib = 256, ephemeral_storage_mib = 256 }
# limits = { cpu_millicores = 1000, memory_mib = 768, ephemeral_storage_mib = 512 }
[connectors.anchor]
openshell_workspace = "default"           # the instance's OpenShell workspace
# storage_class = "YOUR_REPLICATED_CLASS" # by default the cluster's default class
# size = "64Mi"
# mode = "pairs"                          # the one layout built
```

With `[connectors]`, `site` also writes `[mcp_direct]` and the site's `[skills.packs]` as
the managed file `site` (`managed.toml` in control's Secret, `control.json`'s
`managed_file`), which control applies as records at each start: the same projects,
servers and provider, owned by the file, each credential `external`, read-only to the
`sandbox-science-harness managed` commands (run in the control container with
`--state-dir /var/lib/sandbox-science/control`) until detached. A server whose entry in
the site's policy is a `bearer` one, with one credential header, is a `bearer` record.
`site` checks the file as it makes it against what the records take: a server they could
not take, such as one with two credential headers that differ only in case, is named with
the rule it breaks, and nothing is rendered. Control serves runs by the
records, and the runtime manager reads them from control at each poll (`GET
/managed/connectors` on the manager listener, with its token), so a change takes effect
within a poll and a connector's replacement; a file control cannot apply is logged, and
control starts with the records as they were ([M1 as
built](specs/managed-connectors-and-skills.md#m1-as-built), [M2 as
built](specs/managed-connectors-and-skills.md#m2-as-built)). `control.json` keeps the
connector listener, the canaries, `max` and where it keeps each project's token and
registration (`connectors.directory`, `/run/sandbox-science/runtime-credentials/connectors/
<project>/`), and the operator's command forms (`approval_commands`), which control's status
fills in for a server a project's policy does not declare yet. The manager's `binding_only`
worker client acts for every project of the site, the connector projects of `mcp_direct`
first, so that a project made a connector project needs no new worker client (MC-27).

The runtime manager is also the **registrar** of the managed servers' credentials ([M3 as
built](specs/managed-connectors-and-skills.md#m3-as-built)): `site` makes its key pair, the
private half `sealing-key.json` in the manager's Secret alone (no other service's
`extra_files` may name it), the public half in `control.json`'s `sealing`, which control
records at its start and `managed key` prints. Name a private file for the pair in the site,
such as `sealing_key = "secure/sealing-key.json"`: the first render makes it there, mode
600, and each later render reads it, so that what is sealed to it stays good. Without
`sealing_key` each render makes a new pair, which fails the credentials still pending under
the old one, to be entered again, and has the next `managed apply` seal each file's
credential again; `site` says so in a notice. Once the Secrets are created, delete the
rendered `secrets/runtime-manager/sealing-key.json`, or the whole rendered `secrets`
directory, as the generated README says. A credential is sealed to the key where it is
entered and stored only as an envelope; at each poll the manager reads the envelopes pending
(`GET /managed/credentials` on the manager listener), opens each in a hardened process of
its own, creates or updates the server's provider with the gateway CLI profile it already
holds, reports the outcome, and attaches again each connector that attaches that provider.
It deletes the `ss-mcp-<name>` provider it made for a server once no server uses it and no
connector sandbox attaches it, and never another provider. Only the CLI and a file adopt a
provider for a server, or set the credential of a server that adopts one: the app's admins
cannot write the operator's providers, and `[mcp_direct] provider` may not be named
`ss-mcp-…`, the registrar's own. The manager remembers, on its volume
(`/var/lib/sandbox-science/runtime/registrar-writes.json`), the newest credential it took
for each server, and applies none sealed earlier, so that a restored control store puts no
old value back. On a new volume, or with that file lost, it takes nothing sealed before its
first poll: set credentials once the runtime manager runs, after its log says so (`kubectl
-n <namespace> logs deploy/<name>-runtime-manager | grep 'registrar memory begun at'`), and
set again any it refuses. A refusal for an envelope's time names the sealer's clock and the
manager's; if the manager's clock ran ahead when its memory was begun, it refuses what is
sealed after its clock is put right and says so: delete the file (`kubectl -n <namespace>
exec deploy/<name>-runtime-manager -- rm
/var/lib/sandbox-science/runtime/registrar-writes.json`), then set those credentials again.
A file's `credential_file` is for a host, since in the cluster it would put the value in the
control container. To set a credential, a file's server's too, without its value entering
the control container, seal it on your own machine and pass the envelope in:

```bash
kubectl -n <namespace> exec deploy/<name>-app -c control -- sandbox-science-harness managed key \
  --state-dir /var/lib/sandbox-science/control > key.json
kubectl -n <namespace> exec deploy/<name>-app -c control -- sandbox-science-harness managed show server \
  notes --state-dir /var/lib/sandbox-science/control > server.json
sandbox-science-harness managed seal notes --key key.json --server server.json \
  --from-file secure/notes.env \
  | kubectl -n <namespace> exec -i deploy/<name>-app -c control -- sandbox-science-harness managed \
    credential set notes --envelope - --state-dir /var/lib/sandbox-science/control
```

`key.json` can be checked against the rendered `secrets/control/control.json`'s `sealing`
before it is trusted: control serves the key, and a compromised control could serve its
own.

An older `[mcp_direct] project = "<p>"` is read as `projects = ["<p>"]`, and `site` and
`check --site` say so in a notice: write `projects`. Without `[connectors]`, `projects` and a
server's `projects` are refused, and the render and the Secrets are the direct path's as they
were before connector sandboxes, so that an earlier manager reads them. `site` compiles each
connector project's egress from the site's policy, refuses a bundle whose files do not
compile, and says which projects get which servers; each project's revision in force in the
cluster decides its calls. With `[connectors]`, `site` also puts control's Service on the
research sandboxes' hard floor, beside the gateway's, in each spelling of its name: no
research policy may name the connector listener by name. By address one may, where a
project's policy names it exactly and the pool ceiling admits it: add the Service's address
to `[openshell] admin_hosts` once the bundle is deployed (`kubectl -n <ns> get svc
<name>-control -o jsonpath='{.spec.clusterIP}'`) and run `site` again, and the connector
listener still takes a connector's token alone. It makes the workspace's check token as on
the direct path, and recommends `[runtime_manager.volumes]` when it is off.

**Turning connectors on.** At its first start with `[connectors]`, the manager replaces a
runtime sandbox the direct path made, which holds its provider, project label and MCP
endpoints as the gateway reports them: it says so in its log and in the status note
(`replacing`), and the new runtime sandbox holds none of them. A project dropped from
`mcp_direct.projects`, or every one once `[connectors]` is off again, loses its connector
sandboxes at the manager's next start, and at `request stop --delete`, deleted by identity,
tried again with backoff, and unbound; `kubectl apply` prunes nothing, so delete its anchor
claims then: `kubectl -n <sandbox namespace> delete pvc -l
sandbox-science.io/connector-project=<project>,sandbox-science.io/connector-namespace=<namespace>`.
A project the records no longer make a connector project, or give no server, is fenced
at the manager's next poll, its connector retired and its sandboxes deleted, and its slot
freed once none is left. **Upgrading to the managed records:** the earlier `control.json`
and `runtime-manager.json` are refused, so run `site` again and deploy; and if control
cannot apply the site's `managed.toml` at that first start (logged at error), the records
name none of `mcp_direct.projects`, and the manager retires every connector at its first
poll: read control's log for the apply's line. `[mcp_direct]`'s server names, credential
headers and their variables now take only what the records do (a-z, 0-9 and `-`, at most
56; A-Z, a-z, 0-9 and `-`; A-Z, 0-9 and `_`, led by a capital), and a bundle outside them
is refused at load. A `bearer` server is served again only once each project's policy
entry for it names `key`, the provider's key that holds its token (and `header`, when not
`Authorization`): until then it is left out, `awaiting_policy`, the status's `approval`
the entry with `key` added. A stored record that no longer reads is held back alone,
`invalid_record` in the status, for the operator to remove or disable with the `managed`
commands ([MCP connectors](MCP-CONNECTORS.md#managed-records-lanes-m1-to-m3)). An anchor
slot record (`slot.json`) the manager cannot read holds every slot until it is mended or
removed, said once in its log; one of a project whose connector runs is written again
from the claim that connector mounts. The first start with anchor slots replaces each connector, which holds no state; the
earlier per-project claims are left to delete by hand with the same command, naming
`sandbox-science.io/connector-project` without a value.

- **The anchor claims.** OpenShell 0.1.10 gives every sandbox a workspace claim of the
  gateway's default size in its one class, which a replacement leaves Released with a
  retaining class, unless the sandbox's driver config mounts a claim of its own at or under
  `/sandbox`. A connector needs no persistent workspace, and is replaced at every new policy
  or classification revision of its project, so each connector sandbox mounts one of the two
  anchor claims of a slot instead, read-only at `/sandbox/.anchor`, and OpenShell makes it
  no workspace claim. The renderer makes `[connectors] max` slots (MC-28), each two claims in
  the sandbox namespace, `<name>-anchor-<10 hex>-<slot>-a` and `-b`, the hex hashing the
  bundle's namespace, the OpenShell workspace and the slot together, so that two instances
  sharing a sandbox namespace never name the same claim; their labels
  `sandbox-science.io/connector-slot` and `sandbox-science.io/connector-namespace` say whose
  they are. The manager gives a connector project a free slot when its first connector is
  made, records it on its volume (`connectors/<project>/slot.json`), and frees it once the
  project has no connector and every sandbox of its is confirmed deleted; a project that
  finds every slot held waits, its servers `awaiting_slot` in control's status and its runs
  told so, until one frees or the operator raises `max` and renders. Each is read-write-once, `size` (16Mi to 1Gi) in `storage_class`, and
  labelled `openshell.ai/sandbox-attachable: "true"` and
  `openshell.ai/sandbox-attachable-workspace: <openshell_workspace>`, which OpenShell's
  resource admission requires of a claim a sandbox names; with `[runtime_manager.volumes]`
  its `openshell_workspace` must be the same. A read-write-once claim a sandbox holds on one
  node cannot be attached on another, so a project's connectors mount the two in turn: each
  record's name says which claim its sandbox mounts, a record stays until the gateway
  confirms its sandbox gone, and a replacement mounts the claim no record names. While both
  are held, by a connector still draining or not yet deleted and its successor, a further
  replacement waits, at most the drain and the stop and deletion after it and a minute more,
  and `request status` says what for. The class should be an ordinary replicated one that any node
  can attach, with immediate binding (Longhorn's `longhorn`, with three replicas and no
  strict locality, is one), not one that keeps a claim's data on its node; a claim just freed
  may take a moment to detach from its node. One read-write-many claim could serve every
  connector, but Longhorn serves one through a share-manager Pod that every connector would
  then depend on; with two claims for each slot, a claim's failure stops that slot's project's
  connector alone. The bundle is refused without the anchor, and the manager makes no
  connector sandbox without a slot's claims; it never creates or deletes them. With
  `[runtime_manager.volumes]` on, each look flags any connector sandbox's own workspace claim
  (`workspace-<workspace>--ss-conn-<10 hex>`) as an error, in its log, `request status` and
  the status note, and touches none.
- **A connector's files.** Without the workspace claim `/sandbox` is the image's, which
  OpenShell's sandbox user cannot write (it is uid 1000's, and OpenShell runs the sandbox as
  uid 10001), and nothing in the image depends on OpenShell's user. So a connector's
  settings, its token and control's CA go into `/tmp/connector`, made mode 700 before
  anything is uploaded, which the connector's policy lets it write (OpenShell's baseline
  `/tmp`). They are lost with the container, and every attach uploads them again.
- **Control** gets `connectors` in place of `direct`: its connector listener on the Pod
  network, TCP 8445 with control's TLS, which the control Service names too, and each
  connector project, whose token control mints for the runtime manager
  (`POST /connectors/credentials` on the manager listener, whose bound fits a project of the
  most servers the config allows) and keeps with its registration in its memory volume beside
  the runtime's token. A restart of control unregisters every project until the manager asks
  again, and the manager's fence, `request stop --delete` and `request replace-connector`
  have control unregister a project (`POST /connectors/unregister`): its runs are then offered
  its servers and wait for its connector, as for one that is down, never told its policy
  leaves every server out, and its connection closes as soon as its relays in flight end.
- **The network.** The app Pod admits TCP 8445 from the `network.runtimes` peers alone: a
  sandbox's traffic leaves through its supervisor Pod, whose labels OpenShell fixes, so no
  NetworkPolicy can tell a connector sandbox from the runtime's or a research one. The runtime
  is kept off the listener by its own OpenShell policy, which names control's 8443 alone and
  which OpenShell enforces before anything leaves the sandbox, and by the token, which control
  compares in constant time with the project's registered one and answers 404 to otherwise;
  research sandboxes' policies name no control endpoint. The app Pod admits itself to TCP 8443,
  and may reach it, as on the direct path, for the workspace's reads of control's status and
  its checks.
- **The workspace** gets every `[mcp_direct.servers]` server with its `about` purpose
  (`--mcp-service`) and control's address by its Service name with its own check token and
  the site's private CA (`--mcp-check`, `--mcp-check-token-file`, `--mcp-check-ca-file`), and
  no project: control's status (`GET /mcp-status`) names each project's servers and their
  states, and the user's check names its project and lists through that project's connector
  ([workspace](WORKSPACE.md)). While the manager fences a project, at a new revision, `request
  stop --delete` or `request replace-connector`, control has it unregistered, so its page
  shows its connector down and its services unavailable since when, and its runs wait for
  its next connector (CS-34).
- **The runtime manager** owns the connector sandboxes, as it owns the runtime's, through the
  OpenShell gateway: no Kubernetes right is added, and without `[runtime_manager.volumes]` it
  makes no Kubernetes API call. It makes each project's connector without an operator command
  while the runtime has a record, and never otherwise, compiled at each creation from the
  project's policy revision and classification revisions in force that its worker client
  reads, labelled for the project, with the providers its endpoints bind, and bound through
  the worker to that revision once Ready. A connector is current only while everything it
  was made from equals what the manager wants: the image, the servers and their settings,
  the providers, the pool ceiling and targets, control's URL, the placement, the revisions in
  force and its claim. Any difference, at a poll, at the manager's start or in a recovery,
  fences first: before anything that can fail, its record goes and control unregisters the
  project, tried again at every poll until control answers, and the old connector is retired,
  draining first; a revision that does not compile then gives the project no connector, its
  runs' calls `connector_unavailable`, and one that leaves every server out has control
  register it with none, so that its runs are told so. A blocked project, and one not yet
  attached again since the manager's start, is fenced too. A connector whose process ends, or
  that runs under an earlier control, is attached again with a new token, and one whose
  sandbox is gone, dead or made from other inputs made anew, within ten attempts, whatever
  `recover_infrastructure` says; the worker, control or the gateway being away uses none, and
  a teardown, `request replace-connector` and a project's new inputs begin them anew. Each
  start attaches every current connector again first, and deletes the other recorded
  sandboxes in the background. A deletion the gateway does not confirm is tried again with
  backoff for 30 minutes, then kept, shown in status, and tried again by the next adopt,
  `request replace-connector` or `request stop --delete`; an unbind the worker could not make
  is tried at every poll. `request stop --delete` deletes every connector sandbox by identity
  and unbinds it; replacing the runtime leaves them alone, and deletes the binding a runtime
  sandbox of the direct path kept. A record without an ID is looked up: present, it takes the
  gateway's ID; absent, it is cleared once no sandbox can come up under it any more, 7
  minutes after the create's bound, and holds its claim until then; and each start, and each
  recovery with no connector held, deletes by its ID any connector sandbox the gateway lists
  with the manager's labels (`sandbox-science.io/project`,
  `sandbox-science.io/connector-claims`, its anchor claims' digest, and
  `sandbox-science.io/connector-claim`, the claim it mounts) that no record names; a
  listing the manager cannot read skips that sweep, said once, and never stops a connector
  being made. A recovery that finds nothing can be decided now (no policy revision in force
  yet, a worker answer it cannot use) spends no attempt, backs off, says so once, and
  status says what it waits for. While the worker does not answer the manager's calls for a
  project, refuses them or answers what it cannot use, the manager notes
  `connector_waiting`, naming the project and why, and `SandboxScienceManagerUnreachable`
  fires once that has held 10 minutes ([alert rules](#alert-rules)); a project with no
  policy revision yet is not noted. A
  name the gateway reports under another ID blocks that project's connector alone: `request
  replace-connector --project <project>`, answered at once and carried out in the project's
  own task, fences it, drops that record, leaving the sandbox alone, deletes the project's
  other connector sandboxes and has it made again. `request status` shows each project's
  connector under `manager`'s `connectors` (running in its sandbox, or attached again shortly
  under a control that restarted; recovering, with its attempt and why; gave up and why;
  replaced at the operator's request, or why that stopped; waiting for an anchor claim or an
  old sandbox's deletion; blocked and why; or no connector and why; then any sandbox of its
  kept after its deletion's bound), and each project's recovery journal under `connectors`.
- **The provider** is created when the gateway lacks it and updated only on `request
  refresh-provider` and a restart of the manager's Pod, after which every connector is
  attached again and takes the new value; the registering init container mounts only the
  marker's directory of the manager's PVC (`runtime/provider`), which the state helper makes
  first, mode 700: kubelet would make a missing one as root, which the manager refuses, so
  the helper makes an empty one that is not the manager's own again, and leaves a file or
  a link there, saying so with its path, for the manager to warn about. Check it by number,
  since the images name uid 1000 `sandbox`: `kubectl -n <ns> exec
  deploy/<name>-runtime-manager -- stat -c '%u:%g %a' /var/lib/sandbox-science/runtime/provider`
  shows `1000:1000 2700` (`700` on a storage driver that applies no `fsGroup`). Without
  `[connectors]` the init container creates or updates the provider at each start of the
  Pod, as before
  ([prep](KUBERNETES-PREP.md#the-direct-mcp-paths-provider)).
- **Resources.** Each connector sandbox's workload Pod requests 0.1 CPU, 256 MiB of memory and
  256 MiB of ephemeral storage, limited to 1 CPU, 768 MiB and 512 MiB unless `[connectors]`
  says otherwise: its client holds at most 64 MiB of answers. With Kata's declared Pod
  overhead (0.25 CPU and 130 MiB in the example RuntimeClass) a project costs about 0.35 CPU
  and 390 MiB of requests on the Kata nodes, besides the supervisor Pod OpenShell sizes, and
  its two anchor claims of 64 MiB, each times its class's replicas. Measured on the cluster on
  2026-11-29 (OpenShell 0.1.10 under Kata): a sandbox went from create to Running in 7 to 28 s,
  the first image pull on a node being the slow end, and at rest its agent container's process
  held 11 to 18 MiB and its supervisor Pod 13 to 51 MiB.

Run on the cluster on 2026-11-29, with a sandbox made by hand: the gateway admits a driver
config that mounts a labelled claim read-only at `/sandbox/.anchor`, and the sandbox's Pod then
runs under Kata with no workspace claim, no `workspace-init` container and no
`volumeClaimTemplates`; a write into the anchor fails as read-only, and an upload into
`/sandbox/connector` fails where one into `/tmp/connector` works. The connector sandboxes the
runtime manager makes have not run on a cluster yet.

## Fetch sandboxes (opt-in)

With `[fetches]` (it needs `[connectors]`), the runtime manager fetches the managed skill
sources in sandboxes of their own ([managed connectors and skills](specs/managed-connectors-and-skills.md#skill-sources),
MC-35 to MC-37; [skills](SKILLS.md#managed-sources)):

```toml
[fetches]
profile = "crypto-base"   # a site profile whose image has git and /opt/sandbox-science/bin/python
# requests = { cpu_millicores = 100, memory_mib = 256, ephemeral_storage_mib = 256 }
# limits = { cpu_millicores = 1000, memory_mib = 1024, ephemeral_storage_mib = 512 }
```

and, in the site file, the hosts they may reach:

```toml
[skills]
source_hosts = ["github.com"]
```

- **What renders.** The bundle renders one more claim in the sandbox namespace,
  `<name>-fetch-<10 hex>` (the hex hashing the bundle's namespace and the OpenShell workspace),
  the anchor claims' size and class, read-write-once, labelled
  `sandbox-science.io/connector-namespace` and attachable for `connectors.anchor`'s
  workspace. Every fetch sandbox mounts it read-only at `/sandbox/.anchor`, as a connector
  mounts its anchor, so that OpenShell gives it no workspace claim; fetches are made one at a
  time, and a sandbox's deletion is confirmed before the next is made, so one claim serves.
  It is read-write-once: a fetch whose Pod lands on another node than the last one's waits
  for the claim to detach there, and a detach slower than the manager's `start_timeout`
  fails that fetch, which is then asked again. Read-only-many would suit a claim that holds
  nothing, if the class provisions one; that is not checked here.
  `site` gives `runtime-manager.json` its `fetches`: the profile's image, its Kata class and
  node labels with the fetches' requests and limits, the claim, and the pool ceiling and
  targets, which the manager's Secret already holds beside connector sandboxes. The manager's
  `binding_only` worker client acts for `ss-helpers` besides the connector projects: beside
  connector sandboxes it binds no runtime sandbox, which is why `[fetches]` needs
  `[connectors]`.
- **The helper policy.** `site` writes `bootstrap/helpers.yaml` from `[skills]
  source_hosts`: deny by default, and git upload-pack to those hosts on 443 alone, checked
  as `policy add --helpers` checks it; with no hosts it has no rule, and `site` says every
  fetch will wait. Step 3 of its README stores it, which is the operator's approval (MC-13):

  ```sh
  kubectl -n <namespace> exec -i deploy/<name>-pool -c worker -- sandbox-science-worker policy add \
    --settings /private/worker.toml --helpers /dev/stdin < bootstrap/helpers.yaml
  ```

  A later list is a new file stored the same way, never a render: the manager reads the
  revision in force at each fetch. Until one is stored, every fetch waits as
  `awaiting_source_host`. With `[mcp_direct] auth_hosts`, the same file has an
  `auth-endpoints` rule, HTTPS `GET` and `POST` to those hosts on 443, for the auth
  sandboxes below; a host is a skill source's or an auth host, never both, and auth hosts
  need `[fetches]`.
- **A fetch** is a sandbox `ss-fetch-<10 hex>`, labelled `sandbox-science.io/project=ss-helpers`
  and `sandbox-science.io/fetch=<id>`, with no provider, its policy the helper policy compiled
  under the floor and the pool ceiling and narrowed to the source's host on 443, bound to that
  revision; git runs there with the import's limits, and the manager reads its result, at most
  48 MiB, deletes and unbinds the sandbox, and hands the result to control, which checks it
  against its commit before keeping anything. Public repositories only: no git credential
  reaches a fetch sandbox.
- **An auth job** of a managed `oauth` server's connection (a discovery and registration, an
  attempt's exchange, a refresh of its access token or a revocation of its grant, [managed
  connectors](specs/managed-connectors-and-skills.md#m7-as-built))
  is a sandbox `ss-auth-<10 hex>`, labelled `sandbox-science.io/project=ss-helpers` and
  `sandbox-science.io/auth=<job>`, made as a fetch's is, from the helper policy's auth rules
  narrowed to its auth hosts on 443, mounting the same claim, one helper sandbox at a time:
  the fetches take the helpers' lock one fetch at a time, at most 4 a poll, so that an auth
  job (a refresh before its token's expiry) waits for one fetch at most.
  The registrar's job process (`oauth_job`, a process of its own beside the manager's)
  makes its requests there through `openshell sandbox exec`, so that the manager's own
  process holds no code or token; the sandbox is deleted and unbound after. Until the
  helper policy lists a server's hosts its connection waits, `awaiting_auth_hosts`, naming
  the host. An authorization server's endpoints must be on its issuer's own host, and the
  auth hosts are the deployment's, not a server's: an authorization server on a listed host
  may serve as any server's. The registrar refreshes each connection's token itself, from
  an auth sandbox made before the quiet moment's pause, and pushes it with `provider update`
  onto its stable placeholder; the gateway's own egress needs no token endpoint (MC-57's
  option C, the owner's decision of 2026-12-15).
- **Not run on a cluster yet** (lane M8, fixture F15): whether the gateway admits the fetch
  and auth sandboxes' labels, claim and narrowed policy under Kata, whether the profile's
  image runs the fetch program and the auth program, whether the policy middleware decides
  their requests by the `ss-helpers` binding, and whether a running connector takes the
  registrar's `provider update` of its stable placeholder on the Kubernetes driver as lab
  F22 found it does on the VM driver, with several connector sandboxes attached to one
  provider.

## Job sandboxes and node drains

An optional `[sandboxes]` section names the namespace in which OpenShell creates sandboxes
(`namespace`, the chart's `server.sandboxNamespace`; the renderer cannot derive it from the
`network.*` peers, which select it by label), for the objects the bundle puts there (the
checkpoint Jobs' NetworkPolicy, with `[checkpoint]`).

The bundle renders no PodDisruptionBudget for job sandboxes. OpenShell 0.1.14 puts no label
the worker chooses on a sandbox's Pods ([gateway settings](KUBERNETES.md#gateway-settings-for-profile-placement)),
so a budget would select none of a job's Pods, and a planned `kubectl drain` evicts a running
job's Pod like any other: the job ends `lost` ([job sandboxes](specs/job-sandboxes.md),
JS-20). The worker labels each job sandbox itself, `sandbox-science.io/job-sandbox=true`, so
before draining a node list them with `openshell sandbox list --selector
sandbox-science.io/job-sandbox=true` and wait for the jobs on that node, or accept losing
them. Any node with a running sandbox drains only with `kubectl drain --force`: OpenShell's
`os-supervisor-*` Pods in the sandbox namespace declare no controller, so without it the
drain stops before evicting anything ([preparation, step 8](KUBERNETES-PREP.md#8-render-dry-run-apply)). `job_budget = false` is still accepted in `[sandboxes]`; `true` is refused. A bundle
rendered before this left a budget `<name>-job-sandboxes` in the sandbox namespace that
selects no Pod: delete it.

## Render, inspect, then qualify separately

```sh
sandbox-science-kubernetes check --config /path/to/private-kubernetes.toml [--site /path/to/private-site.toml]
sandbox-science-kubernetes render --config /path/to/private-kubernetes.toml --output /path/to/new-bundle.json
```

With `--site`, `check` also loads the site file, which must name the same bundle, and
prints its notices. Output is deterministic, atomically created mode 600 and never overwrites an existing
file. Parse/type/cross-setting errors do not print configuration values. Offline
validation checks only the renderer's configuration contract. Independently inspect
the JSON, service DNS/certificates, copied settings, node/resource/storage capacity
and NetworkPolicies before an operator chooses a cluster context and applies it.
`kubectl diff`/server dry-run can provide cluster admission evidence, but neither is
executed by this tool. The operator must also prepare the exact project policies
and recorded ownership.

Control readiness `/ready` is independent of runtime connectivity so that its
Service can accept the first authenticated runtime connection. `/live` is separate
process liveness. Control listens only once its store is at the new version's schema,
and a migration at an upgrade can take minutes on a large store: a `startupProbe` on
`/live` gives the start 30 minutes before liveness and readiness are checked, so the
liveness probe does not end a migration and start it again. Control and the workspace
each wait up to 25 minutes for a store the other holds while it migrates it, with a log
line every minute, instead of failing after a change's ten seconds. The application
Deployment's progress deadline (40 minutes) covers that start, so `kubectl rollout
status` waits it out. A stop request during the start ends it rather than waiting out the
Pod's grace period: while it waits for the store, within one try (ten seconds); while it
migrates the store, once the migration has committed, so that the migration is not thrown
away and made again. A migration still running when the grace period ends is killed, as
before. Worker/middleware/cache readiness uses a TCP probe without a bearer
token in the manifest; it proves only a listener. Perform passive authenticated
worker health/protocol checks with its scoped credential and CA, and inspect runtime
connection/drain state separately. Never treat a TCP probe, Pod restart or failed
runtime handshake as authority to create replacement work or replay an operation.

By default (no `[ingress]` section) workspace and preview listen only at
`127.0.0.1:8200` and `127.0.0.1:8201` inside the application Pod. No UI Service,
ingress or forwarding-header trust is generated. After deployment, select the exact
application Pod and forward both ports directly:

```sh
kubectl -n research port-forward pod/EXACT_APPLICATION_POD 8200:8200 8201:8201
```

Open the workspace's current login URL (its token is visible only through the
trusted operator's logs/workflow; each URL works once, and the workspace prints the next
after each login); retain the separate preview origin. Do not expose
this loopback login by other means or add `--allow-remote` to work around it: the
only supported route off loopback is the opt-in
[ingress](#workspace-through-the-clusters-ingress-opt-in).
Stop/replace Pods only through a recovery-aware operator procedure, preserving PVCs,
original identities and unfinished effects. This offline increment does not qualify
cluster isolation, S3 durability, crash recovery, PVC deletion or either architecture.

## Workspace through the cluster's ingress (opt-in)

An `[ingress]` section serves the workspace and its preview origin through the cluster's
Traefik, over TLS, behind Authentik, instead of `kubectl port-forward` (D92). Without it
nothing in this section is rendered and the Pod keeps its loopback listeners. The
renderer makes objects only; the operator creates the Authentik provider, the forward-auth
`Middleware`, DNS and the issuer ([preparation, step 12](KUBERNETES-PREP.md#12-workspace-through-the-load-balancer-optional)).

```toml
[workspace]
allow_remote = true               # required with [ingress], refused without it

[ingress]
workspace_host = "workspace.example.org"   # documentation-only names
preview_host = "preview.example.org"       # a separate origin: a name of its own
issuer = "YOUR_CLUSTER_ISSUER"             # cert-manager issuer; issuer_kind defaults to ClusterIssuer
authentik_middleware = "authentik-forward-auth"  # a Traefik Middleware in this namespace
# entry_point = "websecure"       # the HTTPS entry point (default); "web" and "http" are refused
# ingress_class = "traefik-public" # sets kubernetes.io/ingress.class on the routes, to pick one controller

[[ingress.traefik]]               # the controller's Pods, the only peers let in (1 to 4)
namespace_labels = { "kubernetes.io/metadata.name" = "traefik-public" }
pod_labels = { "app.kubernetes.io/name" = "traefik" }
```

**Validation.** Host names are lowercase DNS names of at least two labels (no wildcard, IP
address, trailing dot or quote, since the name goes into a route rule); the two differ; the
issuer and middleware are Kubernetes names; the entry point may not be `web` or `http`
(TLS required: every route has a `tls` block and its certificate); each controller peer
selects Pods by namespace labels and Pod labels, never a bare namespace or a CIDR;
`workspace.allow_remote` is refused without `[ingress]`, and `[ingress]` is refused without
it (the explicit acknowledgement that the plain-HTTP listener leaves loopback). The
section has no field that turns authentication off.

**What changes.** The workspace container listens on `0.0.0.0:8200` and `0.0.0.0:8201`
and gets `--allow-remote --public-origin https://<workspace_host> --preview-public-origin
https://<preview_host>`; it declares those two ports. For
each host name the renderer adds:

* a `ClusterIP` Service, `<name>-workspace` (8200) and `<name>-preview` (8201), selecting
  the application Pod; control's ports are in no Service the ingress reaches;
* a cert-manager `Certificate` of the same name for that one host, into the Secret
  `<name>-workspace-tls` or `<name>-preview-tls`;
* a Traefik `IngressRoute` (`traefik.io/v1alpha1`) of the same name: the HTTPS entry point,
  a `Host(...)` rule, the Authentik `Middleware` by name and that Secret as its TLS;
* one additive NetworkPolicy, `<name>-ingress`, on the application Pod: from the
  `[[ingress.traefik]]` peers to TCP 8200 and 8201, and nothing else. The default-deny and
  the application policy stay as they are, so no other Pod reaches those ports and nothing
  else is opened.

**Why `IngressRoute`, not `Ingress`.** The Authentik check is a Traefik `forwardAuth`
`Middleware`. An `IngressRoute` names it (and the TLS Secret) as fields and sets the entry
point directly; an `Ingress` can only name it in a `router.middlewares` annotation as
`<namespace>-<name>@kubernetescrd`, an untyped string. cert-manager's annotation shortcut
works only on `Ingress` and `Gateway` objects, so the bundle renders the `Certificate`
explicitly, which also names the Secret the route reads. The cost is a dependency on
Traefik's CRDs (a cluster that moves to another controller needs another renderer).

**What the workspace does behind the route** ([workspace: behind a reverse
proxy](WORKSPACE.md#behind-a-reverse-proxy)). Told its two public origins, the workspace:

* answers only to a `Host` naming `<workspace_host>` (the viewer only `<preview_host>`), so
  a `kubectl port-forward` to the Pod's listener is refused; Traefik passes `Host` through;
* takes a change only with `Origin: https://<workspace_host>`. Traefik must not rewrite
  `Origin`;
* sets the session cookie Secure, HttpOnly, SameSite=Strict and host-only, named
  `__Host-sandbox_science_workspace-8200`, so the preview host cannot set or shadow it.
  Redirect the `web` entry point to HTTPS at Traefik and consider HSTS on the routes'
  hosts, which a `Headers` middleware can add;
* announces the preview as `https://<preview_host>` in its CSP and links and the viewer's
  frame ancestors, so the PDF viewer and figure frames work through the ingress.

The renderer passes no `--trust-proxy-from`: Traefik's Pods have no fixed addresses, and
with `Host` passed through no forwarded header is needed. Authentik is checked before
the workspace's own login token, which the workspace still needs unless
[login through Authentik](#login-through-authentik-opt-in) is on
(`kubectl logs deploy/<name>-app -c workspace` prints the login URL on the public origin, the last one printed being the current one, since each works once; with login through Authentik it is not in the log, and `kubectl -n <namespace> exec deploy/<name>-app -c workspace -- sandbox-science-workspace login-url --login-url-file /run/sandbox-science/workspace-login/login-url` prints the current one);
Authentik's plain headers open no workspace session. Nothing here is qualified on a cluster.

### Login through Authentik (opt-in)

Owner decision 2026-10-28 (D104). `[ingress.forward_auth]` lets a user Authentik admits
into the workspace without the login URL, by the token Authentik's proxy outpost signs
([workspace: login through Authentik](WORKSPACE.md#login-through-authentik)). Absent, or
with `enabled = false`, nothing of it is rendered. `algorithm` is required and pinned:

* **`HS256`** (Authentik's proxy providers): the token's MAC under the provider's client
  secret. Authentik 2026.8 gives a proxy provider no signing key it keeps:
  `ProxyProvider.set_oauth_defaults` (`authentik/providers/proxy/models.py`) sets
  `signing_key` to None whenever the server starts, so the outpost's token is always
  HS256, whatever the provider's settings say. The site generator puts the secret into
  the workspace's Secret, and the workspace reaches nothing.
* **`RS256`**: a signature by a provider's signing key, checked against its JWKS
  (`jwks_url`), fetched from the `authentik` peer: for a provider whose signing key stays.

```toml
[ingress.forward_auth]
# enabled = true
algorithm = "HS256"
issuer = "https://auth.example.org/application/o/cryptoatlas/"
audience = "PROVIDER_CLIENT_ID"    # the client ID: public, not the client secret
user_group = "atlas-users"
admin_group = "atlas-admins"       # optional: absent, every user may take the admin-only actions
# header = "X-authentik-jwt"
# RS256 instead:
# algorithm = "RS256"
# jwks_url = "http://authentik-server.authentik.svc/application/o/cryptoatlas/jwks/"
# authentik_ports = [9000]         # the server Pods' HTTP port, the Service's target
# authentik = { namespace_labels = { "kubernetes.io/metadata.name" = "authentik" }, pod_labels = { "app.kubernetes.io/name" = "authentik", "app.kubernetes.io/component" = "server" } }
```

With HS256, the site file names the secret's file
(`forward_auth_secret = "secure/authentik-forward-auth-client-secret"`, mode 600).

**Validation.** `algorithm` is `HS256` or `RS256`; HS256 takes no `jwks_url` or
`authentik`, and RS256 needs both. `jwks_url` is `https`, or `http` to an in-cluster
Service (`*.svc` or `*.svc.<domain>`), with no credentials or query; `issuer` is a URL; the
groups are names without control characters; `header` is letters, digits and hyphens;
`authentik` selects Pods by namespace and Pod labels (or a CIDR), never a bare namespace.
Unknown keys are refused, so no secret can be put in the bundle; no service's
`extra_files` may name `authentik-client-secret`. The site generator refuses an HS256
bundle without `forward_auth_secret`, a missing file, one open to other users or one
shorter than 32 bytes, and a `forward_auth_secret` without HS256.

**What changes.** The workspace gets `--forward-auth-algorithm`, with HS256
`--forward-auth-secret-file /private/authentik-client-secret` (the workspace's Secret's key
`authentik-client-secret`, which only its copy init projects, mode 600) or with RS256
`--forward-auth-jwks-url`, and `--forward-auth-issuer`, `--forward-auth-audience`,
`--forward-auth-user-group`, `--forward-auth-header` and, with an admin group,
`--forward-auth-admin-group`. With HS256 no NetworkPolicy changes. With RS256 the
`<name>-ingress` NetworkPolicy gains an egress rule, its only one: the application Pod to
the `authentik` peer's Pods on `authentik_ports`, for the JWKS. A NetworkPolicy selects
Pods, not containers, so that rule admits every container of the application Pod,
`control` (zone Z2) included, to Authentik's server on that port, with no credential of
Authentik's; narrowing it to the JWKS path would need a proxy in front of Authentik. The
JWKS crosses the Pod network in plain HTTP, as every request from Traefik to the workspace
does, so this adds no new exposure ([threat model](THREAT-MODEL.md)). The workspace no
longer prints its login URL, which logs in as the operator, an admin: it writes it to
`/run/sandbox-science/workspace-login/login-url` (`--login-url-file`), on a 1 MiB memory
volume only the workspace container mounts, not in the state directory on the app PVC,
which is backed up and which control mounts too. The link works once: each login with
it, and the operator's logout, replaces the file's URL with a new one, and
`kubectl -n <namespace> exec deploy/<name>-app -c workspace -- sandbox-science-workspace login-url --login-url-file /run/sandbox-science/workspace-login/login-url` prints the current one.

**Who can mint a login.** With HS256, whoever holds the client secret can make a token for
any user and group: Authentik's administrators, and whoever can read the workspace's
Secret, the site's `secure/` file or the workspace container's `/private`. That is the
same reach as the login link's, which logs in as the operator.

**The operator's side** (the site generator's README lists it too):

* with HS256, write the provider's client secret into the site's private file once,
  straight from `ak shell`, so that it is never printed or kept in shell history:

  ```sh
  umask 077 && mkdir -p secure
  printf '%s\n' 'from authentik.providers.proxy.models import ProxyProvider' \
    'print("CLIENT_SECRET=" + ProxyProvider.objects.get(name="PROVIDER_NAME").client_secret)' |
    kubectl -n authentik exec -i deploy/authentik-server -- ak shell 2>/dev/null |
    sed -n 's/^CLIENT_SECRET=//p' > secure/authentik-forward-auth-client-secret
  test -s secure/authentik-forward-auth-client-secret && wc -c < secure/authentik-forward-auth-client-secret
  ```

  `wc -c` shows its length only (129 for Authentik's 128-character secrets and the
  newline). Then generate the Secrets and apply them (`secrets.sh`). Rotating the secret
  in Authentik means doing this again; the workspace reads the file at start and when it
  changes, and refuses every token while it is unusable;
* with RS256, give the provider a **Signing Key** (*Advanced protocol settings*); on
  Authentik 2026.8 a proxy provider does not keep it (above);
* add `X-authentik-jwt` to the forward-auth middleware's `authResponseHeaders`;
* create the admin group, if one is configured, and add the admins to it directly: the
  token lists a user's direct groups only.

The issuer is `https://<Authentik host>/application/o/<slug>/`, as the provider's discovery
document `https://<Authentik host>/application/o/<slug>/.well-known/openid-configuration`
says (with `jwks_uri`, whose path an in-cluster RS256 `jwks_url` keeps; use the cluster's
DNS domain there if search domains do not resolve `*.svc` in the Pod).

**Both host names behind Authentik.** The preview is framed by the workspace page, so its
requests carry the Authentik session too. Put both names under one parent domain and use
one Authentik proxy provider in domain-level mode; names on unrelated domains make the
frame a third-party context and the browser may drop the cookie. Same-site names are still
separate origins, which is all D54 needs; the viewer's frames may share the workspace
page's thread (FG-17, [preview](WORKSPACE.md#the-pdf-viewers-origin)).

## Adding a project

A deployment acts only for the projects its site file lists in `[[projects]]`: `site`
writes them into `control.json`'s `projects`, which the control service admits work for,
and into each of the worker's `[[clients]]` in `worker.toml`, which the worker lets each
client act for. A project recorded with `project create` but not listed never runs:
control queues no work for it, and the worker refuses its environments with
`policy_denied` ("this client may not act for project ..."). To add one:

1. Add a `[[projects]]` entry to the site file (with its `sessions`, as the others).
2. Run `site` again into a new directory and deploy from it as the first time, the new
   README's steps 1 and 2: a new directory has a new CA and new tokens, so every Secret
   is replaced, the gateway's middleware CA too, and the Pods are recreated. Control and
   the worker read their settings only when they start.
3. Grant the policy to the new project and create it as the new README's step 3 shows
   (`policy add --project <id>`, `project create`, `session open`).

The control service records its `projects` in its state directory when it starts
(`deployment-projects.json`). `project create` reads that list: for a project it does not
name, the project is still recorded and the command succeeds, but it prints a warning on
standard error that names the listed projects and this section. It warns rather than
refuses because the host launcher creates the projects of a new config before its
control service restarts with that config. A missing list (no control service has started
with this state directory) gives no warning; a damaged one says the answer is unknown.
The workspace creates no projects.

## Maintenance

Workspace checkpoints to object storage, the third item on D92's list, run as Jobs in the
sandbox namespace ([workspace checkpoints](#workspace-checkpoints)).

Two maintenance workloads from D92's list before a research stress test: scheduled
control-cache trimming, rendered into the bundle by an opt-in `[maintenance]` section, and
the offline worker replica release, a Job the operator creates by hand. Neither Pod mounts
a service-account token or has any cluster authority, and both run the app's or pool's
image with the same security context and JSON logs (`SS_LOG_FORMAT=json`) as the
Deployments. Neither is qualified on a cluster yet. The worker's other offline commands, those that
reach the OpenShell gateway, have a Job of their own ([offline worker
commands](#offline-worker-commands)).

### Policy revisions after an upgrade

A policy setting the loader has retired is refused in a new file but read without it in
a revision the pool's policy store already holds ([policy](POLICY.md#mcp-calls)), so a
deployment keeps running on such a revision, and only a later `policy add` of the same
file, for another project say, is refused. After each upgrade, as one of the checks once
the pool runs the new image:

```sh
kubectl -n <namespace> exec deploy/<name>-pool -c worker -- sandbox-science-worker policy check \
  --settings /private/worker.toml
```

For each project it reads the revision granted last and those its environments are on, as
`policy add` would, and names each it would refuse with the reason and the retired keys to
remove from the policy file (`warning:` lines). It rewrites nothing. It exits 1 only when
a revision in force does not load at all.

### Cache trimming (opt-in)

```toml
[maintenance]
# schedule = "@daily"          # five cron fields or a macro (@hourly, @daily, ...), controller time zone
# at_use_percent = 70          # pass only once the app volume is at least this full (1-100)
# max_references = 25          # the retention policy's bounds per pass (1-100 hashes)
# max_bytes = 1073741824       # (1 B to 64 GiB)
# min_age_seconds = 86400      # keep local copies younger than this
# deadline_seconds = 3600      # the Job's activeDeadlineSeconds (60 to 86400)
storage_credentials = "s3-reader-credentials"  # key of control's Secret: a read-only store key
# storage_profile = "artifact-reader"          # that key's profile; the SDK default without it
```

With the section, the bundle adds three objects in its namespace:

* the ConfigMap `<name>-maintenance-policy`, `artifact-retention.toml`: the
  [example policy](../examples/kubernetes/artifact-retention.toml) with the section's
  bounds, `archive_before_evict = false`;
* the CronJob `<name>-maintenance` (`batch/v1`), `concurrencyPolicy: Forbid`,
  `backoffLimit: 0`, the section's `activeDeadlineSeconds`, three finished Jobs of each
  outcome kept. Its Pod runs
  `sandbox-science-artifacts maintain --database /var/lib/sandbox-science/control/control.sqlite3 --policy /etc/sandbox-science/maintenance/artifact-retention.toml --apply --cursor-file /var/lib/sandbox-science/control/maintenance-apply-<policy digest>.json --at-use-percent <N>`
  on the app image, with the app PVC's `control` directory mounted. The PVC is
  ReadWriteOnce, so the Pod has a required Pod affinity to the app Pod's node, and waits
  (until the deadline) while the app Pod is down. The cursor's name carries the policy's
  digest: the cursor is bound to one policy, so changing the section starts a new progress
  file instead of failing every pass;
* the NetworkPolicy `<name>-maintenance`: nothing may connect to the Pod; it reaches DNS
  and the `network.app_egress` flows, where the object store is. Without the store the
  pass reports `unavailable` and keeps every local copy.

The Pod gets no control credential. It verifies remote copies with a read-only key on the
artifact store: `storage_credentials` names the key of control's Secret (one of
`secrets.control.extra_files`) that holds that key's SDK credentials file, and
`storage_profile` its profile. When control's `environment` names its own
`AWS_SHARED_CREDENTIALS_FILE` and the section names no `storage_credentials`, `check` and
`render` print a warning and leave the section's three objects out, rendering the rest:
the cache is not trimmed until the section names a read-only key, and never with
control's writer key. A deployment rendered with the job before carries on running it,
with control's writer key, since `kubectl apply` prunes nothing: after applying, delete the
CronJob `<name>-maintenance`, the ConfigMap `<name>-maintenance-policy` and the
NetworkPolicy `<name>-maintenance` (the CronJob's Jobs and Pods go with it). They refuse a `storage_credentials` that is not one of
`secrets.control.extra_files`, or that names a file control's environment names. A `copy-storage` init container copies that file,
and the files of control's `AWS_CONFIG_FILE` and `AWS_CA_BUNDLE`, into the Pod's memory
volume; the container gets `AWS_SHARED_CREDENTIALS_FILE` naming the read-only file,
control's `AWS_CONFIG_FILE`, `AWS_CA_BUNDLE` and `AWS_REGION`, and `AWS_PROFILE` only from
`storage_profile`. Control's config file is shared with the pass, so it holds the store's
settings, never a key. `control.key`, control's credentials file, the tokens and
`control.json` stay in the app Pod.

`--at-use-percent` makes the schedule implement "trim at about 70% use" without a
controller: each pass measures the control volume (`statvfs` of the database's directory,
as `df` counts it) and exits 0, reading and writing nothing, below the threshold
([bounded cache maintenance](ARTIFACT-S3.md#bounded-cache-maintenance)). A pass above it
trims at most `max_bytes` of verified, remotely retained content, so a volume filling
faster than that needs a tighter schedule or a larger bound. Check it with
`kubectl -n <namespace> get cronjob,jobs -l app.kubernetes.io/component=maintenance` and
the Job's log, one JSON report per pass; `kubectl create job --from=cronjob/<name>-maintenance <name>-maintenance-now`
runs one pass at once.

To see a pass evict on a volume that is still nearly empty, the lowest threshold is 1%:
render a one-off with `at_use_percent = 1` (and a short `min_age_seconds`), raise the
volume's use past 1% with a temporary file on the app PVC if needed, run one Job from the
CronJob, then remove the file and render the section back.

### Offline worker replica release

The worker's offline replica release
([offline capture replica retention](WORKER.md#offline-capture-replica-retention)) unlinks
CAS replicas that control durably retained and acknowledged through its outbox. It needs
the worker stopped, so it is never part of `render` or any schedule:

```sh
sandbox-science-kubernetes release-job --config private.toml --output release-preview.json --preview
sandbox-science-kubernetes release-job --config private.toml --output release.json
sandbox-science-kubernetes release-job --config private.toml --output release-2.json --after NEXT_AFTER
```

Each file is one Job (`batch/v1`) with `generateName: <name>-worker-release-`, so
`kubectl create -f` makes a new one each time and `kubectl apply` refuses it. It runs
`sandbox-science-worker artifact-retention --settings /private/worker.toml --limit 100`
(`--apply` unless `--preview`; `--after` for the next page) on the worker image, with the
worker container's directories of the pool PVC and the worker's Secret copied as in the pool Pod, `backoffLimit: 0`, a one-hour
deadline and a week before the finished Job is deleted. Its Pod is labelled
`app.kubernetes.io/component: worker-release`: only the default-deny NetworkPolicy selects
it, so it has no network, and no Service selects it.

The sequence:

1. Optionally drain pending acknowledgements first, a page per project, with
   `sandbox-science-artifacts acknowledge` in the app Pod's control container
   ([acknowledging durable worker copies](ARTIFACTS.md#acknowledging-durable-worker-copies)).
   A hash without an exact acknowledgement for every reference is kept, so skipping this
   releases less, never more.
2. Scale the pool to zero and wait for its Pod to go:
   `kubectl -n <namespace> scale deploy/<name>-pool --replicas=0`, then
   `kubectl -n <namespace> wait --for=delete pod -l app.kubernetes.io/component=pool --timeout=300s`.
3. Create the preview Job, `kubectl -n <namespace> create -f release-preview.json`, wait
   for it (`kubectl -n <namespace> wait --for=condition=complete job/<generated name> --timeout=3600s`)
   and read its report: `kubectl -n <namespace> logs job/<generated name>`, one line per
   hash with its status and reason, then `next_after=<hash>` or `next_after=none`.
4. Create the apply Job the same way, and read its report. While `next_after` names a
   hash, render and create the next page with `--after`.
5. Scale the pool back: `kubectl -n <namespace> scale deploy/<name>-pool --replicas=1`.

**The guard** is the worker's own: the command takes the exclusive `StateLock`
(`worker.lock` in the pool's state directory) and refuses, exiting 1 with "another worker
uses the state directory", while a worker holds it. That lock holds between Pods on one
node, which share the volume's file system. On another node the pool PVC, ReadWriteOnce,
cannot be attached while the pool Pod has it, so the Job's Pod waits (and fails at its
deadline) instead of running beside a worker; a pool Pod started while the Job runs is
refused the same way. The Job has no preflight that lists Pods, which would need a
service account with authority to read them. Online release, beside a serving worker,
is not built: it still needs the reader and writer fences
([Kubernetes work](KUBERNETES.md)).

### Offline worker commands

Two of the worker's operator commands ([WORKER](WORKER.md#child-environments),
[environments](WORKER.md#environments)) delete or confirm sandboxes through the OpenShell
gateway, with the worker stopped: `child-environments release` (and `child-environments
list`, which opens the same records) and `environments reconcile`. The release Job above
has no network, so it cannot run them. This renders a Job that can:

```sh
sandbox-science-kubernetes worker-job --config private.toml --output list.json child-environments list [--phase retained]
sandbox-science-kubernetes worker-job --config private.toml --output release.json child-environments release [--superseded] ENVIRONMENT_ID
sandbox-science-kubernetes worker-job --config private.toml --output reconcile.json environments reconcile [--no-wait] ENVIRONMENT_ID
```

Only these three commands, with the flags the worker documents for them, are rendered;
the environment ID is one name of letters, digits, `.`, `_` and `-`. Each file is one Job
with `generateName: <name>-worker-operation-` (so `kubectl create -f` makes a new one and
`kubectl apply` refuses it), never part of `render`. It runs
`sandbox-science-worker <command> --settings /private/worker.toml …` on the worker image
with the same pool PVC, copied worker Secret, security context, JSON logs, `backoffLimit: 0`
and one-hour deadline as the release Job, and an hour before the finished Job is deleted
(read its log first). The
gateway client identity is the worker's own: the OpenShell CLI tree on the pool PVC that
`openshell.env` in `worker.toml` names, and `HOME`/`XDG_CONFIG_HOME` from the worker
container's environment, so the Job reaches the gateway as the running worker does.

**Network.** The Job's Pod is labelled `app.kubernetes.io/component: pool`, so the pool's
NetworkPolicy selects it beside the default-deny one: DNS, the gateway and the pool's other
approved egress, and no ingress anything can use. A second label,
`sandbox-science.io/offline-job: worker-operation`, names it for `kubectl` and is in no
selector. The pool's Services select the `pool` label too, which is harmless while the pool
is at zero and is why the pool must be: with it running, the Pod would be a second endpoint
that serves nothing. The Job itself carries the label `app.kubernetes.io/component:
worker-operation`.

**The guard** is the one of the release Job: each command takes the exclusive `StateLock`
on the pool's state directory and refuses (exit 1, "another worker uses the state
directory") while a worker holds it, and the ReadWriteOnce volume keeps a Pod on another
node from mounting it beside the pool Pod.

The sequence:

1. Scale the pool to zero and wait for its Pod: `kubectl -n <namespace> scale
   deploy/<name>-pool --replicas=0`, then `kubectl -n <namespace> wait --for=delete pod -l
   app.kubernetes.io/component=pool --timeout=300s`.
2. `kubectl -n <namespace> create -f list.json`, wait (`kubectl -n <namespace> wait
   --for=condition=complete job/<generated name> --timeout=600s`), read
   `kubectl -n <namespace> logs job/<generated name>`.
3. Create and read the release or reconcile Job the same way. The release also records
   the deletion hooks the worker owes; the next worker start runs them before it serves.
4. Delete each finished Job by name, `kubectl -n <namespace> delete job/<generated
   name>`: its Pod carries the pool's label, so until it goes (an hour after it ends) a
   `wait --for=delete pod -l app.kubernetes.io/component=pool` waits for it too. Then scale
   the pool back: `kubectl -n <namespace> scale deploy/<name>-pool --replicas=1`.

A Job still running when the pool is scaled up holds the volume and the lock, so wait for
it or delete it first. To find an environment's ID without stopping the pool,
`kubectl exec` into the worker container: `environments list --settings
/private/worker.toml` does not take the lock.

## Workspace checkpoints

A checkpoint is a verified full copy of one research workspace in the object store (D92):
the worker's checkpoint format, streamed in 16 MiB content-addressed chunks with a manifest
whose SHA-256 is the checkpoint's identity ([checkpoint Jobs](WORKER.md#checkpoint-jobs)).
The workspace volume lives in the sandbox namespace and the worker's state in the bundle's,
and a Pod mounts claims of its own namespace only, so a short-lived **checkpoint Job** reads
the volume beside it, and the worker checks the result in the store:

1. **Plan** (the worker, online): it holds the environment stopped, suspending it through its
   own API if it runs (refused while it is in use: a job, a publication, busy kernels), and
   prints the plan: the retained binding to write into the archive, a checkpoint ID and the
   hold's expiry (6 hours by default). While held, the worker refuses to start the sandbox:
   each start checks for a hold and records itself in one transaction, a plan refuses while
   a start is under way, and records it cannot read refuse the start.
2. **The Job** (`checkpoint-job`, created by the operator): `sandbox-science-worker
   checkpoint capture-upload` on the trusted worker image, the workspace claim mounted
   read-only, run as the sandbox user (`run_as_user`) so that a file the sandbox made
   unreadable fails it by name, pinned to the volume's node. A `lost+found` directory at
   the volume's root that another user owns (ext4 makes it for root) is the filesystem's:
   it is left out and listed in the receipt (`skipped`, kind `other`). It streams to the **upload bucket** with
   the upload key, re-sending only chunks that do not already read back exactly, and prints
   `checkpoint_manifest=<sha256>`. Sockets, FIFOs and devices are left out and listed in the
   receipt. No local archive: its scratch holds one chunk and the path index.
3. **Verify** (the worker): it reads the manifest and every chunk back through its decoder,
   against its own binding, the planned capture mode and the hold's time window (ending at
   an early release), records the checkpoint as `verified` with its chunk list and lifts the
   hold. It holds only a read key.
4. **Promote** (the operator's machine, keeper key): the manifest's chunks, then the manifest,
   are copied into the **kept bucket** inside the store (`CopyObject`). Chunks are shared
   between checkpoints of a workspace, and Garage ignores `If-None-Match`, so a kept object
   that already reads back with its hash is never overwritten; any other is read and hashed
   in the upload bucket, copied only as that version (`CopySourceIfMatch` on its ETag) and
   hashed again in the kept bucket. A chunk swapped in the upload bucket after verification
   therefore fails the promotion, and cannot reach an older kept checkpoint.
5. **Verify again** (the worker): the kept copy, byte for byte; the checkpoint is now `kept`,
   the only state that counts. The latest two kept checkpoints of a workspace stay; older
   ones are listed by [cleanup](#cleanup) and removed only when named there, and the latest
   two go only when the operator retires a deleted environment's checkpoints there.

```toml
[checkpoint]                           # needs [sandboxes]
upload_secret = "research-checkpoint-upload"   # in the sandbox namespace: credentials, config
upload_bucket = "research-checkpoint-upload"
kept_bucket = "research-checkpoints"
endpoint = "http://garage.garage.svc.cluster.local:3900"
run_as_user = 10001        # required, no default: who owns the workspace's files (`ls -ln`),
run_as_group = 10001       # and the sandbox Pod's fsGroup; for checkpoint and restore Jobs alike
# region = "garage", prefix = "sandbox-science", addressing_style = "path"
# upload_profile = "checkpoint-upload", verify_profile = "checkpoint-verify"
# restore_secret = "research-checkpoint-restore"   # restore Jobs only; absent, no restore
# standing_restore_secret = false   # true keeps that Secret for good (secrets.sh makes it)
# restore_profile = "checkpoint-restore"
# keep = 2, deadline_seconds = 7200, hold_seconds = 21600 (longer than the deadline)
# job_ttl_seconds = 600 (how long Kubernetes keeps a finished Job; 0 to 604800)
# [checkpoint.job]: cpu/memory/ephemeral requests and limits, scratch_mib (default 1024)

[checkpoint.object_store]              # the store's Pods and port
ports = [3900]
peer.namespace_labels = { "kubernetes.io/metadata.name" = "garage" }
peer.pod_labels = { "app.kubernetes.io/name" = "garage" }
```

With the section the bundle renders the NetworkPolicy `<name>-checkpoint` in the sandbox
namespace (nothing connects to a checkpoint Pod; it reaches DNS and the store only, never
the gateway, a sandbox or the internet) and adds the store to the pool's egress. The worker's
Secret then also projects `checkpoint-upload.toml` and `checkpoint-kept.toml` (destinations,
no credential) and `checkpoint-s3-credentials`, `checkpoint-s3-config` (its read-only key);
`site` generates them from the site file's `[checkpoint]` paths, writes the upload key's
Secret files and its `kubectl create secret` line for the sandbox namespace (and the restore
key's files, with `restore_secret`, for `restore --restore-key`; its `kubectl` line only
with `standing_restore_secret`), and writes
`operator/checkpoint-upload.toml` and `operator/checkpoint-kept.toml`, the buckets as the
operator's machine reaches them through `kubectl port-forward`. The keys and buckets are in
[preparation, step 6](KUBERNETES-PREP.md#6-garage-artifacts).

The Job, as rendered: `generateName: <name>-checkpoint-` (so `kubectl apply` refuses it),
`backoffLimit: 0`, the section's deadline, removed by Kubernetes `job_ttl_seconds` (600 s)
after it ends (`ttlSecondsAfterFinished`: its finished Pod still names the workspace claim,
which keeps a deleted claim `Terminating`); no service-account
token, no service links, no `fsGroup` (the kubelet would otherwise change the workspace's
group), a read-only root, no capabilities, `RuntimeDefault` seccomp; the claim and the upload
Secret (its `credentials` and `config` keys only) read-only and a bounded `/tmp`. The plan
and the upload bucket's settings are its environment (`SS_CHECKPOINT_PLAN`,
`SS_CHECKPOINT_STORAGE`); it never sees the kept bucket. NetworkPolicies add up, so a sandbox
Pod with the Job's labels would get the same egress; the worker never sets
`app.kubernetes.io` labels on sandboxes.

Where a workspace is in its claim depends on the OpenShell release that made the sandbox.
Until 0.1.12 it is the claim's root, with the `.openshell-initialized` file OpenShell writes
once it has copied the image's files. From 0.1.13 on it is the claim's directory `sandbox`,
which belongs to the sandbox user alone (mode 0700) and has no such file. A sandbox keeps its
place for good, so a cluster can hold both. Checkpoint and restore Jobs mount what the
sandbox's own container mounts: the commands read it from the `Sandbox` (`subPath` of that
container's `workspace` mount), never from the volume, whose content is the
sandbox's, and tell the worker's command with `--subdirectory`. A checkpoint of either place
restores into a sandbox made by 0.1.13 or later. A checkpoint of a directory has no such file
and does not restore at a claim's root: the Job fails, and the target stays held.

One command does it all. The promotion runs on the operator's machine with the keeper key,
so that machine's checkout needs the S3 SDK: `uv sync --extra s3` (or `--all-extras`); with
keeper files given, the command asks the local `sandbox-science-worker` that will run the
promotion (`checkpoint sdk-check`) and refuses before anything runs when boto3 is missing.

```sh
sandbox-science-kubernetes checkpoint --config private.toml --environment ENV          # prints the steps
kubectl -n garage port-forward svc/garage 3900:3900 &
AWS_PROFILE=checkpoint-keeper sandbox-science-kubernetes checkpoint --config private.toml \
  --environment ENV --apply \
  --keeper-upload operator/checkpoint-upload.toml --keeper-kept operator/checkpoint-kept.toml
```

With `--apply` it runs, with the operator's kubeconfig: the plan (`kubectl exec` into the
pool's worker container), the claim and its node (`volume.kubernetes.io/selected-node`),
refusing while any Pod mounts the claim, and the workspace's place in it; `kubectl create` of
the Job; polling until it succeeds or fails; its log for the manifest; the worker's
verification; then it prints the Job's log (`job <name>: …` lines, the manifest and any
skipped files) and deletes the Job, whose finished Pod would otherwise hold the claim (a
failed deletion is reported and the
run goes on; the Job's TTL removes it later); the promotion (locally, `sandbox-science-worker
checkpoint promote`); the worker's second verification. The claim is found by its owning
`Sandbox`, whose name OpenShell prefixes with its workspace (see [cleanup](#cleanup)).
A failure before the first verification succeeds deletes the Job and lifts the hold; if
that cleanup fails too, the error says so after the run's own error. Without the keeper files it
stops after the first verification and prints the two remaining commands. `--operator`
names who runs it in the worker's records (by default `kubectl auth whoami` and the local
account); `--context` picks the kubeconfig context. Step by step, `checkpoint-job --plan
plan.json --claim CLAIM [--node NODE] [--sub-path "SUB_PATH"] --output job.json` renders one Job
from a plan; the printed steps show how to read `SUB_PATH`, which is empty for a claim's root,
as every sandbox made by OpenShell 0.1.12 or earlier has. The printed steps quote it, so that
an empty value still gives the option its argument; `--sub-path ""` and leaving the option out
render the same Job. `--node` is the opposite case: it is checked against a node name, so an
empty one is refused and quoting does not help. A claim bound before its first consumer carries
no `volume.kubernetes.io/selected-node` annotation; the printed steps read that annotation, and
where it is empty the option is left out of the command altogether, which renders a Job with no
node affinity.

The operator needs the rights in [preparation, step 13](KUBERNETES-PREP.md#13-workspace-checkpoints-and-cleanup-qualification);
the worker and every bundle Pod keep none. Creating a Job in the sandbox namespace amounts to
creating Pods there, which can mount any Secret of that namespace, which is why no service
holds that right: a later checkpoint controller would need its own service account and an
admission policy that pins what its Jobs may contain.

Not built yet: checkpoints of running sandboxes without suspending them (Longhorn clones,
`clone_pvc`), and of volumes whose environment the worker no longer binds (a static claim on
a Released PV).

### Restoring a checkpoint

A kept checkpoint is restored into a **fresh environment** of its project: one the worker
creates for the restore, never one that already holds research. The target is either a new
environment ID (a drill, or a copy to look at), or the ID of an environment the worker
records as deleted, such as a session's environment lost with its volume: the worker creates
it again under the same ID with a new sandbox, and the session finds its files back on its
next use. A restore never writes into an existing environment, so it cannot overwrite work.

1. **Plan** (the worker, `restore-plan`): the checkpoint must be `kept`; the worker reads
   the kept copy back in full against its recorded receipt (a damaged copy is refused before
   anything is created) and computes its **tree digest**: one line per path in byte order
   with its kind, mode, size, content SHA-256 or link text and hardlink group, which does
   not depend on the order a disk lists a directory in (set-user-ID and set-group-ID bits,
   which a restore never writes on a file, are left out of it, and so is the root's own
   mode, which belongs to the volume); a checkpoint with a root entry named
   `.sandbox-science-restore` is refused. It creates the target through its own API with
   the checkpoint's project, profile and policy revision (only a new environment counts: an
   existing one returned instead is refused; the project's current policy replaces the
   revision on first use, as for any environment), records the restore, which
   **holds the target's sandbox stopped with no expiry**, suspends it, confirms OpenShell
   says `Stopped`, and checks that nothing has run in it: no prefix identity, no package
   revision, no execution since the plan began that may have reached an executor (one that
   ended failed or cancelled with no executor location and no start, such as a request
   the held target refused to start for, does not count; one still under way does). The
   same check is made again by `--resume` and before the verification. If that check fails nothing was written
   yet, so the restore is cancelled and the hold goes with it. While the restore is
   unfinished, the worker also refuses to delete the target (except through the restore's
   discard), a checkpoint plan of it, and the deletion or retirement of the checkpoint it
   reads.
2. **The Job** (`restore-job`, created by the operator): first the worker gives the attempt
   a nonce (`restore-attempt`, journaled); only the latest attempt's report, with no failure
   recorded after it, is ever verified. The Job runs `sandbox-science-worker checkpoint
   restore-write` on the trusted worker image, hardened as the checkpoint Job (no
   service-account token, no service links, no `fsGroup`, read-only root, no capabilities,
   `RuntimeDefault` seccomp, pinned to the volume's node), as the same `run_as_user` and
   `run_as_group` as the checkpoint Job, with the
   checkpoint Jobs' labels so the same NetworkPolicy gives it DNS and the store only. A
   workspace that is a directory of its claim belongs to the sandbox user, whom the Job runs
   as; one that belongs to root is refused, since OpenShell did not make it. A claim's root
   belongs to root, with the sandbox Pod's `fsGroup` as its group, group-writable and
   set-group-ID (mkfs made it for root; the kubelet's
   `fsGroup` did the rest), and every file under it to the sandbox user: the Job writes
   such a root through its group, so `run_as_group` must be that `fsGroup`, and never
   changes the root's owner, group or mode. It also accepts a root its user owns, and
   refuses any other owner, a root-owned root of another group or one without group
   write and the set-group-ID bit, so a wrong setting fails before anything is removed. It
   mounts the target's claim **read-write** and the **restore key**'s Secret, read-only on
   the kept bucket; it never sees the upload bucket. It refuses a volume that is neither
   OpenShell's seed of a fresh workspace (no prefix identity and, at a claim's root, the
   `.openshell-initialized` file) nor its own restore's earlier attempt (a
   `.sandbox-science-restore` marker with
   the restore's ID, written first), unless the volume already holds exactly the plan's tree
   (an earlier attempt finished writing; it then only reports it). It then empties the
   volume (keeping a root `lost+found` another user owns, which the digest also leaves
   out), writes the checkpoint from the kept bucket, checking every chunk's hash and length
   before a byte of it is written and giving every member its archived mode, except
   set-user-ID and set-group-ID bits on a file (a directory keeps its set-group-ID bit), checks
   the archive's counts and the prefix identity, walks the volume back from disk to compute
   its tree digest, removes the marker and prints `restore_tree=<sha256>
   restore_attempt=<nonce>`.
3. **Verify** (the worker, `restore-verify`): the report must carry the current attempt's
   nonce, whose Job the operator journaled (`job`), the Job's digest must equal the one the worker computed from the kept copy, the
   target must still be the stopped, fresh sandbox it created, and only then is the restore
   `restored` and the sandbox free to start. Its first
   executor adopts the restored prefix identity as the environment's baseline. A mismatch
   records the restore `failed`, which keeps the target held.

OpenShell creates every sandbox Pod with `fsGroup` set to the sandbox's group and
`fsGroupChangePolicy: OnRootMismatch`, so on each start the kubelet gives every file of the
volume the group and group read and write (and every directory the set-group-ID bit) only
when the root's group, group bits or set-group-ID bit are not what `fsGroup` makes them. The
restore never changes the claim's root, so the kubelet leaves the restored files as written: a
file the sandbox made `600` stays `600`. OpenShell's driver configuration has no field for
the Pod's security context, so the policy is OpenShell's. The tree digest keeps the group
bits: the worker compares it before the sandbox ever starts on the restored volume, so no
later `fsGroup` pass can make a verified restore fail, and ignoring them would let a restore
that wrote wrong group permissions pass.

```sh
sandbox-science-kubernetes restore --config private.toml --checkpoint MANIFEST --target ENV   # prints the steps
sandbox-science-kubernetes restore --config private.toml --checkpoint MANIFEST --target ENV \
  --restore-key site-output/secrets/checkpoint-restore --apply
sandbox-science-kubernetes restore --config private.toml --resume RESTORE_ID \
  --restore-key site-output/secrets/checkpoint-restore --apply                         # after a failure
sandbox-science-kubernetes restore --config private.toml --discard RESTORE_ID --apply    # give the target up
```

With `--apply` it runs the plan (`kubectl exec` into the pool's worker container, under the
worker's read-only key), finds the target's claim, its node and the workspace's place in it
(refusing while a Pod mounts the claim),
checks first, before planning, that the `--restore-key` files can be read and that no Secret
of the restore Secret's name exists (a server-side dry run of its create, which the API
server refuses with AlreadyExists, so the operator needs no right to read Secrets; a
Secret that appears before the real create is refused the same way and left alone); then it gets the attempt's nonce, creates the restore
Secret from `--restore-key` (the directory
`site` writes, with `credentials` and `config`), creates the Job, journals it, waits, reads
the digest from its log, deletes the Secret and the Job and has the worker verify the
digest, printing the Job's log. The restore key reads every project's kept checkpoints and
the sandbox namespace runs untrusted sandboxes, so by default its Secret exists only while a
restore Job runs, and `site`'s `secrets.sh` does not make it. Keeping one there for good is
the bundle's explicit opt-in, `standing_restore_secret = true` in `[checkpoint]`: `secrets.sh`
then makes it and `--standing-secret` uses it (refused without the opt-in). A Secret
the command cannot delete is reported, to be deleted by hand. A failure prints the Job's
log, deletes the Job and the Secret, journals the failure and leaves the target held:
`--resume` rechecks that the target is still the stopped, fresh sandbox, then runs another
Job attempt (it empties the volume again, since the marker says it is that restore's, or
only reports a volume that already holds the tree), and `--discard` ends the restore after a
typed confirmation, deleting the target environment only if it is still bound to the sandbox
the restore created (one created again since, or gone, is left alone, so a stale restore
never blocks an ID). Nothing in a restore needs the keeper key, so the operator's machine
needs no S3 SDK for it; the bundle needs `restore_secret` (`site` writes the key's files from
the site file's `restore_credentials` and `restore_config`). The operator's rights are those
of a checkpoint plus creating and deleting Secrets in the sandbox namespace
([preparation, step 13](KUBERNETES-PREP.md#13-workspace-checkpoints-and-cleanup-qualification)).

What a restore does not do: it brings back the workspace's files, installed packages and
prefix, not kernels' memory, the control store's runs and documents, or a deleted session
(the control store must still name the environment for a session to use it); timestamps,
ownership beyond the sandbox user, extended attributes and special files are outside the
checkpoint format. Run it while no session uses the target's ID: a session that creates the
environment first wins, and the plan then refuses. The target's volume must be large enough
for the checkpoint (the gateway's default workspace size); a full volume fails the Job by
name. While a restore is unfinished, a checkpoint of its target is refused and cleanup
refuses its volume (its environment is live).

The worker journals each restore in `checkpoints.sqlite3`'s append-only operations journal
with who ran each step: `intent` (with the checkpoint and the target), `attempt` (its
nonce), `job` (its name, claim, node and attempt), `retry`, `verified` or `failed`,
`discarding` and `cancelled`.

After a restore that created a deleted environment's ID again, the old sandbox's kept
checkpoints are listed for retirement like a deleted environment's (`--retire-checkpoints
ENV`): the environment is bound to another sandbox now, so their workspace is gone from it.
When the checkpoint a restore wrote is the only copy of that environment's tree (it has no
kept checkpoint of its own yet), cleanup's listing adds a `WARNING` to it: take a
checkpoint of the restored environment before retiring or deleting it. Once the worker
records that environment deleted, or its ID bound to another sandbox, its restored tree is
gone and the warning is left out.

When restoring by hand from the printed steps, verify only with the digest and attempt the
latest Job printed: the worker refuses a report of an earlier attempt, and one whose Job was
not journaled (`restore-record --phase job` with its attempt).

As seen on the first cluster (2026-10-28):

* an environment the worker has created but never run anything in has no recorded prefix
  baseline yet, and the plan refuses it ("checkpoint required prefix has no known retained
  baseline"); its first execution records the baseline;
* a finished checkpoint Job's Pod still names the workspace claim, and Kubernetes keeps a
  claim that a Pod names (`kubernetes.io/pvc-protection`), so deleting the environment
  while the Job was kept (a week then) left its claim `Terminating` and the volume `Bound`.
  Since then `checkpoint` deletes its Job once the worker verified it, keeping its log in
  the operator's output, a Job left behind goes `job_ttl_seconds` after it ends, and cleanup
  deletes a finished checkpoint Job that still names a claim before the claim itself;
* OpenShell names a sandbox's Kubernetes objects after its workspace: the `Sandbox` and the
  claim's owner are `default--ss-…` and the claim `workspace-default--ss-…`, while the
  worker records `ss-…`. Cleanup compared them as they were, so a claim that still existed
  showed "owner unknown; no verified checkpoint" and its checkpoints "volume gone"; it now
  drops the workspace first (below).

## Cleanup

`sandbox-science-kubernetes cleanup --config private.toml` lists, without changing anything:

- **workspace volumes left behind by deleted sandboxes**: Released PVs whose claim was in the
  sandbox namespace, and claims whose owning `Sandbox` is gone, each with size, age, phase,
  owner (project, session and environment, from the worker's records, deleted ones
  included) and how many verified checkpoints it has. A job sandbox's or child
  environment's volume names its owner by kind ("job sandbox environment …", "child
  environment …"): OpenShell 0.1.14 gives every sandbox's workspace the gateway's one
  storage class, so with a class that retains volumes each one leaves its volume
  behind. The worker's inventory gives each one's phase and how it ended (`phase`,
  `ended`): the volume needs no checkpoint (no `--without-checkpoint`; the worker's
  journal checks the same) only once the environment is deleted and its end was
  `complete` (collection or hand-back), `never_ran` or `retention_ended` (a child kept
  after an incomplete hand-back, released at the end of its retention); an
  `incomplete` end, or one the worker no longer keeps, may hold the only copy of work
  and needs the flag;
- **checkpoints beyond the kept count**: kept checkpoints of a workspace older than its
  latest `keep`, and deletions that began and did not finish;
- **retirable checkpoints**: the latest `keep` checkpoints of an environment the worker
  records as deleted, or bound to another sandbox since a restore created it again, which
  no candidate list ever offers. Each is `retirable
  (--retire-checkpoints ENV)` once its volume is gone and nothing references it, otherwise
  `REFUSED retirement` with the reasons.

Owners are matched exactly by the worker's sandbox name. OpenShell names a sandbox's
Kubernetes objects `<OpenShell workspace>--<sandbox>` (the `Sandbox` and the claim's owner
reference; the claim `workspace-<workspace>--<sandbox>`), and the worker's names never
contain `--`, so cleanup takes what follows the last `--` (`worker_sandbox` in
`kubernetes_operations.py`, the rule of `new_sandbox_name` in the worker), for any
workspace name. A Released PV whose claim is gone is traced by its claim's name the same
way, and only to a sandbox the worker records or that exists.

Each line says `candidate` or `REFUSED` with the reasons. Then it deletes only the items
named on its command line, with `--apply`, after a typed confirmation (`--yes` skips it):

```sh
sandbox-science-kubernetes cleanup --config private.toml --volume PV --checkpoint MANIFEST     # prints the commands
AWS_PROFILE=checkpoint-keeper sandbox-science-kubernetes cleanup --config private.toml \
  --volume PV --checkpoint MANIFEST --keeper-kept operator/checkpoint-kept.toml --apply
AWS_PROFILE=checkpoint-keeper sandbox-science-kubernetes cleanup --config private.toml \
  --retire-checkpoints ENV --keeper-kept operator/checkpoint-kept.toml --apply
AWS_PROFILE=checkpoint-keeper sandbox-science-kubernetes cleanup --config private.toml \
  --expire-uploads 168 --keeper-upload operator/checkpoint-upload.toml --apply
```

The keeper key's steps (deleting checkpoint objects, expiring uploads) run
`sandbox-science-worker` on the operator's machine, whose environment needs the S3 SDK
(`uv sync --extra s3` in the checkout); with `--keeper-kept` or `--keeper-upload` given,
cleanup first asks that program (`checkpoint sdk-check`) and refuses before anything runs
when boto3 is missing.

Refusals, checked against a fresh survey and again by the worker:

- a volume whose sandbox exists, which a Pod mounts, which the worker records for a live
  or paused environment, a hand-back under way or retained, or a checkpoint hold;
- a claim that a checkpoint Job still running, or any Job that is not a checkpoint Job,
  names (the line names the Job). A *finished* checkpoint Job that names it is listed
  with the volume and deleted first, with the UID the survey saw as a precondition
  (`kubectl delete --raw …/jobs/<job> -f -`, propagation `Background`): its Pod would
  otherwise keep the claim `Terminating`;
- a volume or claim annotated `sandbox-science.io/keep` (with a reason as its value): the
  operator's mark for a volume a recovery set still needs;
- a volume without a current verified checkpoint, unless `--without-checkpoint VOLUME`
  names it (repeatable; it covers only the volumes it names): none, or the newest predates
  the last time the worker started its sandbox (recorded from this version on, at each
  resume; the start at creation is not recorded), since work after a checkpoint would be lost.
  The listing shows the newest checkpoint's age and the last start;
- the last verified checkpoint of a workspace whose volume still exists, and any checkpoint
  that is not a candidate. Only checkpoints beyond a workspace's latest `keep` are
  candidates for `--checkpoint`, which refuses a retirable one;
- retiring, `--retire-checkpoints ENVIRONMENT` (repeatable; all of that environment's
  remaining kept checkpoints or none), unless the worker records the environment as
  deleted or bound to another sandbox than the checkpoints', its volume is gone (no PV or
  claim of its sandbox, or a PV already being deleted with reclaim policy Delete) and
  nothing references it (no hand-back, no hold, no unfinished restore reading it); a
  checkpoint an unfinished restore reads is never deleted either. The worker
  checks the same records again (`checkpoint forget --volume-gone --retire ENV`) and
  journals each intent with the environment it retires (`"retire"` in the detail); the
  deletion then runs as any checkpoint's below.

A volume's deletion: the worker journals the intent (refusing it if its records forbid it),
finished checkpoint Jobs that name the claim are deleted (each by its UID), the PV's reclaim
policy becomes Delete so its provisioner frees the storage (a JSON patch that first tests
the claim UID and phase the survey saw), the claim is deleted if it remains
(with its UID as a precondition), and the worker journals it done; a failed step is
journaled as failed and stops the run. A checkpoint's deletion: the worker marks it
`deleting` (it stops counting at once) and journals the intent; the chunk list the worker
recorded at verification is copied to a private directory of the operator's; the keeper key
removes the chunks no other kept manifest names and then, last, the manifest, a missing
object counting as removed; the worker journals it done. A failure leaves it `deleting`,
listed again next time, and the next run finishes it even if the manifest is already gone. Every journal row names who ran it and is
never changed or removed (`checkpoints.sqlite3`, beside the worker's state). Run cleanup
when no checkpoint is being promoted: a chunk two checkpoints share is kept only if the other
manifest is already in the kept bucket.

### Upload expiry

The upload bucket keeps what checkpoint Jobs wrote until something removes it: uploads that
were promoted (the kept bucket has its own copy) and uploads that never were (a Job whose
checkpoint failed, a run interrupted before promotion). `--expire-uploads HOURS` (1 to 8760;
a week, 168, is a sensible value) removes the upload bucket's objects older than that which
no unpromoted checkpoint needs, and never touches the kept bucket:

1. the worker journals the intent (`upload-expiry`, with the age) and refuses while any
   checkpoint hold is active or another expiry is open, since a capture under way may reuse
   an old chunk without rewriting it; it prints what it protects: the manifest and recorded
   chunks of every checkpoint it verified in the upload bucket and that is not yet kept,
   after a first line with the intent's time.
   Until the expiry's end is journaled (at most 6 hours), the worker refuses new checkpoint
   plans and upload verifications, so nothing can come to need an object the expiry
   removes;
2. the keeper key (`sandbox-science-worker checkpoint expire-objects`, locally) lists the
   upload bucket with each object's time and deletes the older unprotected ones, manifests
   first, so no manifest is left naming a removed chunk; an object whose time the store
   does not give is kept; it prints how many it removed and kept. It stops 10 minutes before
   the intent's lease ends (the intent's time plus 6 hours), and refuses to start after
   that, so it never deletes while checkpoints may run again;
3. the worker journals it done, with those counts, or failed if the deletion failed or was
   interrupted (Ctrl-C, or a termination signal, which the command turns into an
   interruption of the step under way); an end without its open intent is refused.

A bucket holding only leftovers, with no checkpoint under way, is emptied of everything
older than the age except the uploads of checkpoints verified and never promoted: those stay
until they are promoted (the `promote` and `verify --stage kept` commands that `checkpoint`
prints when it stops before promotion; `inventory` lists them as `verified`). The keeper
key needs write (which in Garage includes delete) on the upload bucket for this
([preparation, step 6](KUBERNETES-PREP.md#6-garage-artifacts)). This replaces a Garage
lifecycle rule, which Garage supports (`Expiration` only) but which needs an owner key and
expires by age alone: a chunk a recent checkpoint reused keeps its old time and would go
before that checkpoint is promoted.

## The runtime's workspace volumes

The agent runtime's sandbox, like every sandbox, gets its workspace claim from the gateway's
one storage class, so with a class that retains volumes each `request replace` leaves the
replaced runtime's volume Released on the node it ran on, until Longhorn cannot place the
next runtime's volume there and its create hangs. With `[runtime_manager.volumes]` (opt-in;
it needs `[sandboxes]` and Kubernetes 1.30 or later) the runtime manager looks after them
itself, through the Kubernetes API (D106):

```toml
[runtime_manager.volumes]
# The API server as the manager's Pod reaches it, one address each: its endpoints, and for
# a CNI that matches before the Service's address is translated, the Service's own.
kubernetes_api = [{ peer = { cidr = "192.0.2.10/32" }, ports = [6443] }]
openshell_workspace = "default"        # the instance's OpenShell workspace (in its claims)
# keep = 1                             # previous runtime volumes kept, newest first (0 to 16)
# size = "20Gi"                        # the gateway's workspace size; by default the current one's
# longhorn_namespace = "longhorn-system"   # where room is counted from
```

- **After each runtime it creates** is running and Ready, the manager deletes every
  previous runtime volume but the newest `keep`, for rollback and inspection, and looks
  again every 10 minutes (30 s while a replaced runtime's claim is still there) until a look
  has done so. Its first look after it starts with the section does the same. With
  `openshell_workspace` set, that look takes in the runtime volumes left behind before the
  manager's history began, so those go then too; without it, it adopts none of them, and
  they stay the operator's (`cleanup`, below).
- **Before each create** (`request bootstrap`, `request replace`, an automatic replace) it
  counts room for one more runtime volume on every node the runtime may land on: the Ready,
  schedulable nodes that the runtime's node selector and its RuntimeClass's select and
  whose taints the RuntimeClass tolerates, counted as Longhorn's replica scheduler counts it
  (available storage above `storage-minimal-available-percentage` of the maximum, scheduled
  storage plus the volume within the maximum less the reserved, times
  `storage-over-provisioning-percentage`). Where a node has no room the old runtime volumes
  go first and the create waits up to 60 s for Longhorn to free their space; where one still
  has none, the request is refused at once, before anything is stopped or deleted, naming
  the node, what it can still schedule, the runtime volumes kept there and what to do. Room
  it cannot count never refuses a create; without Longhorn, the old volumes go first
  whenever any are left.
- **A runtime volume** is a PV whose claim, in the sandbox namespace, is OpenShell's claim of
  a runtime sandbox, `workspace-<workspace>--ss-orch-<10 hex>`, in `openshell_workspace`
  when it is set: of a sandbox in the manager's own history (`runtimes.json` on its PVC,
  each name recorded before its create), under the claim it recorded; or, only with
  `openshell_workspace`, one made before the manager began that history. Without the
  setting no volume left from before is adopted, and the admission policy below takes any
  workspace's runtime claims: set it where instances share the sandbox namespace (D94).
- **Never deleted:** a volume that is not Released; one a claim or Sandbox still names;
  one marked `sandbox-science.io/keep`; any volume that is not a runtime volume, research
  environments' among them; the current runtime's and the kept ones; and anything while the
  record of the runtime is uncertain (a create whose outcome is unknown or that the gateway
  rolled back), while the gateway does not confirm the recorded sandbox Ready under its ID,
  or while the admission policy is not confirmed (below).
- **No checkpoint first.** A runtime volume holds only replaceable scratch and
  configuration ([orchestrator confinement](specs/orchestrator-confinement.md#authority-and-storage)):
  the four files each attach uploads from the manager's PVC and Secret (`runtime.token`,
  revoked at the next issue, `model.key`, `control-ca.crt` and `runtime.json`) and each
  attempt's paged cache under `/sandbox/runtime/scratch`, deleted when its attempt ends.
  Control holds every durable record.
- **Each deletion** is the [cleanup](#cleanup)'s own change, the PV's reclaim policy set to
  Delete after a JSON-patch test of its claim UID and phase, journaled on the manager's PVC
  (`volume-journal.json`): its intent first, then done or failed. The next look settles an
  intent a crash left open: done when the volume is gone or its reclaim policy is Delete,
  else failed and decided again.
- **The policy, confirmed.** Before each look that deletes, with a runtime or before a
  bootstrap, the manager sends a patch that changes nothing (the reclaim policy, tested and
  replaced by its current value) as a dry run (`dryRun=All`) on its own data volume, the PV
  of `<name>-runtime-manager-data`: always Bound and never a runtime volume, so the policy
  refuses every update of it. It deletes only if this instance's admission policy refuses
  it: HTTP 422 with the API server's message, whole, `persistentvolumes "<PV>" is forbidden:
  ValidatingAdmissionPolicy '<N>' with binding '<N>' denied request: <the policy's
  message>` (`N` below). Admitted (an API server without the policy, or a deleted binding),
  refused in other words or by another policy, or not answered, it deletes nothing, and says
  why under `volumes` in `blocked`; an API server that made the dry run for real would
  change nothing. Confirmed, it logs `runtime volumes: the admission policy <N> is in
  force`, and `confirmed` under `volumes` is that look's time.
- **What it reports:** its log names each volume deleted and kept and why, and each node's
  room when it changes; `request status` shows the last look under `volumes`; and
  `status.json` notes `volumes` (logged as `runtime_manager_note` with kind `volumes`, every
  5 minutes while it holds) while a node the runtime may run on has room for fewer than two
  more runtime volumes, a look fails, old volumes are left by a block, or a replaced
  runtime's claim is still there.

**Authority.** The section gives the manager's Pod a service account,
`<name>-runtime-manager`, whose token is projected into the manager's container alone (the
Pod still mounts none by default), and these, each named `<namespace>.<name>.runtime-volumes`
so that no two instances share one:

| Object | Grants |
| --- | --- |
| `ValidatingAdmissionPolicy` and its binding (cluster-wide) | Refuse each of the account's writes to a PV (updates, status updates and deletions) but one: the update of a Released PV whose claim is a runtime claim of the sandbox namespace (and of `openshell_workspace`), whose reclaim policy was Retain and becomes Delete, that is not marked to keep, and that changes nothing else (labels, annotations, finalizers, owners, access modes, class, mount options, node affinity, CSI source, attributes class, claim and capacity, absent included) |
| `Role` and `RoleBinding` in the sandbox namespace | `get`, `list` on PVCs and Sandboxes |
| `Role` and `RoleBinding` in `longhorn_namespace` | `get`, `list` on Longhorn's nodes; `get` on its two settings above, by name |
| `ClusterRole` and `ClusterRoleBinding` | `get`, `list` and `patch` on PVs; `get`, `list` on nodes; `get` on RuntimeClasses |

RBAC cannot narrow a patch of PVs to some of them; the policy does, which is why the manager
confirms it before it deletes. It reads no Pod or Job: one names a volume only through its
claim, and their specs carry literal values. Applying these needs the right to create
cluster-wide RBAC and admission policies. The manager's NetworkPolicy reaches the API server
only at the addresses `kubernetes_api` names.

**Before the manager runs with the section**, since its first look deletes (`B=new-bundle.json`,
`AS=system:serviceaccount:<namespace>:<name>-runtime-manager`, `N=<namespace>.<name>.runtime-volumes`):

1. The server is 1.30 or later and serves both policy kinds at v1: `kubectl version`, and
   `kubectl api-resources --api-group=admissionregistration.k8s.io` lists
   `validatingadmissionpolicies` and `validatingadmissionpolicybindings` as `v1`.
2. Apply the policy and its binding alone, and check them: `observedGeneration` equals the
   generation and type checking found nothing.
   ```sh
   jq '.items |= map(select(.kind | startswith("ValidatingAdmissionPolicy")))' "$B" | kubectl apply -f -
   kubectl get validatingadmissionpolicy "$N" -o jsonpath='{.metadata.generation} {.status.observedGeneration} {.status.typeChecking}'
   ```
3. Apply the account and its rights, and check that they are only those above:
   `kubectl auth can-i --list --as="$AS"` (and with `-n` for the sandbox and Longhorn
   namespaces) lists only those verbs, and every other one answers no, such as
   `kubectl auth can-i delete persistentvolumes --as="$AS"`, `kubectl -n <sandbox namespace>
   auth can-i list pods --as="$AS"` and `kubectl -n <sandbox namespace> auth can-i get secrets --as="$AS"`.
   ```sh
   jq '.items |= map(select(.kind | IN("ServiceAccount", "Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding")))' "$B" | kubectl apply -f -
   ```
4. Server dry runs as the account (they change nothing): the release is denied for a
   research PV and for the current runtime's Bound PV, admitted for a Released runtime PV, and
   denied there too with a label, a keep mark or a different capacity added; and the manager's own check, a patch
   that changes nothing on its data volume, is denied.
   ```sh
   R='[{"op":"replace","path":"/spec/persistentVolumeReclaimPolicy","value":"Delete"}]'
   kubectl patch pv <PV> --type=json -p "$R" --dry-run=server --as="$AS"
   kubectl patch pv <released runtime PV> --type=json --dry-run=server --as="$AS" \
     -p '[{"op":"replace","path":"/spec/persistentVolumeReclaimPolicy","value":"Delete"},{"op":"add","path":"/metadata/labels","value":{"x":"y"}}]'
   kubectl patch pv <released runtime PV> --type=json --dry-run=server --as="$AS" \
     -p '[{"op":"replace","path":"/spec/persistentVolumeReclaimPolicy","value":"Delete"},{"op":"replace","path":"/spec/capacity/storage","value":"1Ki"}]'
   OWN=$(kubectl -n <namespace> get pvc <name>-runtime-manager-data -o jsonpath='{.spec.volumeName}')
   P=$(kubectl get pv "$OWN" -o jsonpath='{.spec.persistentVolumeReclaimPolicy}')
   U=$(jq -cn --arg p "$P" '[{op: "test", path: "/spec/persistentVolumeReclaimPolicy", value: $p}, {op: "replace", path: "/spec/persistentVolumeReclaimPolicy", value: $p}]')
   kubectl patch pv "$OWN" --type=json -p "$U" --dry-run=server --as="$AS" -v=9 2>&1 \
     | awk '/"Response Body" body=<$/ {getline; print; next} /Response Body: / {sub(/.*Response Body: /, ""); print}' \
     | jq -rR 'fromjson? | if type == "string" then fromjson? else . end | select(.kind? == "Status") | .message' \
     | tee own-denial.txt
   [ "$(cat own-denial.txt)" = "persistentvolumes \"$OWN\" is forbidden: ValidatingAdmissionPolicy '$N' with binding '$N' denied request: the runtime manager may only set a Released runtime workspace volume's reclaim policy to Delete, changing nothing else" ] && echo "the manager's match recognises it"
   ```
   - **The capacity.** The rule reads `spec.capacity` through `dyn`, because the API
     server's schema types it as a map of quantities (each a string or a number), which
     CEL's type checker does not resolve; every other field is read typed, which is what
     catches a misspelt name. The checker cannot catch one in the capacity clause, so the
     release that also changes only the capacity (the `1Ki` above, which must differ from
     the volume's size) being denied is what shows that the clause enforces.
   - **The whole denial.** Keep each Bound PV's denial as the API server gives it: the
     `message` of the `Status` it answers, which `-v=9` prints as the `Response Body`
     (kubectl's own error line rewords it), as the pipeline above keeps the manager's own
     volume's. The manager takes nothing short of that message, whole, as the policy's
     refusal, so the comparison above must say that its match recognises it. Once it runs
     with the section (step 7), its log line `runtime volumes: the admission policy <N> is
     in force` and `confirmed` under `volumes` in `request status` say that it did; if it
     did not, `blocked` there quotes the answer it got, to set beside the kept one.
   - **The keep mark.** As yourself, mark a Released runtime PV to keep (a real change);
     the account's plain release of it is then denied; then remove the mark:
     ```sh
     kubectl annotate pv <released runtime PV> sandbox-science.io/keep="pre-enable check"
     kubectl patch pv <released runtime PV> --type=json -p "$R" --dry-run=server --as="$AS"
     kubectl annotate pv <released runtime PV> sandbox-science.io/keep-
     ```
   - **The runtime's claim.** `kubectl -n <sandbox namespace> get pvc -o name | grep -- '--ss-orch-'`
     shows the current runtime's claim as `workspace-<openshell_workspace>--ss-orch-<10 hex>`,
     with the workspace `openshell_workspace` names. A wrong setting leaves the current
     runtime's volume unfound, which blocks every look, and pins the policy to claims that
     are not the runtime's.
   - **No webhook with side effects.** A dry run goes through every admission webhook that
     matches it, and the API server refuses it if one of them may have side effects: no
     webhook that matches PV updates declares `sideEffects` other than `None` or
     `NoneOnDryRun`, so this prints nothing.
     ```sh
     kubectl get mutatingwebhookconfigurations,validatingwebhookconfigurations -o json | jq -r '.items[] | .metadata.name as $c | .webhooks[]? | select(.sideEffects | IN("None", "NoneOnDryRun") | not) | select(any(.rules[]?; any(.apiGroups[]?; IN("", "*")) and any(.resources[]?; IN("persistentvolumes", "*", "*/*")) and any(.operations[]?; IN("UPDATE", "*")))) | "\($c) \(.name) \(.sideEffects)"'
     ```
5. No literal credential sits in the environment of any Sandbox, Pod or Job of the sandbox
   namespace:
   `kubectl -n <sandbox namespace> get sandboxes,pods,jobs -o json | jq '[.. | .env? // empty | .[] | select(.value) | .name] | unique'`
   lists no secret's name.
6. `kubernetes_api` names what the CNI sees: the endpoints
   (`kubectl get endpointslices -n default -l kubernetes.io/service-name=kubernetes -o wide`)
   and, for a CNI that matches before translation, the Service's address
   (`kubectl get service kubernetes -n default`).
7. Apply the whole bundle and the site's Secrets. Then `request status` shows under
   `volumes` a `confirmed` time and neither `error` nor `blocked`, and under `manager` no
   `volumes` note (`note_kind`); the manager's log has `runtime volumes: the admission
   policy <N> is in force`; and `kubectl get pv -o custom-columns=NAME:.metadata.name,CLAIM:.spec.claimRef.name,PHASE:.status.phase,POLICY:.spec.persistentVolumeReclaimPolicy`
   shows the runtime's current volume Bound and the kept one Released with Retain, and no
   other runtime volume.

**Turning the section off** stops the manager's care and its API use at its next start, but
leaves the nine objects above in the cluster (seven without Longhorn). Delete them by hand,
the rights first and the policy last:

```sh
kubectl delete clusterrolebinding,clusterrole "$N"
kubectl -n <sandbox namespace> delete rolebinding,role "$N"
kubectl -n <longhorn namespace> delete rolebinding,role "$N"
kubectl -n <namespace> delete serviceaccount <name>-runtime-manager
kubectl delete validatingadmissionpolicybinding,validatingadmissionpolicy "$N"
```

**Without the section**, and whenever the manager refuses a create for want of room, the
runtime's old volumes are the operator's: `sandbox-science-kubernetes cleanup --config
private.toml` lists them (claim `workspace-<workspace>--ss-orch-…`, owner unknown, no verified
checkpoint), and `cleanup --volume PV --without-checkpoint PV --apply` deletes one, journaled
by the worker.

## Two instances on one cluster

D94 gives each trust group a complete instance: its own bundle, normally its own namespace.
The renderer is shown to keep two bundles apart (tests render pairs with different `name`s in
one namespace, the same `name` in two namespaces, and names that are prefixes of each other,
with and without ingress): every object name is `<name>-<role>`, so two names never produce
one object (`name` is at most 40 characters); every Pod, Deployment selector, Service
selector and NetworkPolicy carries and selects `app.kubernetes.io/part-of: <name>`, so the
default-deny, the application, pool and manager policies and the ingress policy select only
their own instance's Pods, and an in-namespace peer is always the same instance's Pods; the
PVCs, the pool ConfigMap, the TLS Secrets and the Certificates are named by instance. Two
bundles with the same `name` in different namespaces differ only by namespace, which
Kubernetes separates.

What the renderer cannot make distinct, the operator does, per instance:

| Per instance | Why |
| --- | --- |
| Namespace (recommended), `name`, the Secrets named under `[secrets]` | The bundle references Secrets by name and cannot see another bundle's; two instances naming one Secret share its credentials. Separate namespaces also keep Secret access and the pull secret apart |
| `ingress.workspace_host` and `ingress.preview_host`, and an Authentik application and forward-auth `Middleware` | Host names are cluster-wide: two routes with one name make Traefik pick one. The Authentik application's group decides who may log in |
| An OpenShell workspace on the shared gateway and the instance's own CLI client identity (`runtime_manager.openshell_gateway` and the profile keys in its Secret) | One OpenShell workspace per user (D94) keeps one instance's sandboxes and policies from the other's |
| Garage buckets and keys (`<instance>-artifacts`, `-checkpoint-upload`, `-checkpoints`; keys `-control`, `-workspace`, `-checkpoint-upload`, `-checkpoint-verify`, `-checkpoint-keeper`) | A bucket and key per user ([preparation, step 6](KUBERNETES-PREP.md#6-garage-artifacts)) |
| A LiteLLM key and budget (the runtime manager's `model.key` and the keys control's settings use) | The model gateway enforces each instance's budget and shows its spend by key |
| Worker tokens, CAs and certificates for the `<name>-worker`, `-control` and `-middleware` Service names | Certificates cover one instance's Service DNS names |

One limit is the network's. `network.runtimes` admits the supervisors of one gateway
(`openshell.ai/gateway-id`) to control's port 8443, so two instances on one gateway whose
sandboxes share a namespace admit each other's supervisors at the network; only the
runtime token (KRB-6) then decides which connection control accepts. Give each instance its
own sandbox namespace (and select it in `network.runtimes`) where OpenShell allows it.

## Log collection

The first deployment collects every service's logs into Loki through Alloy (D103). The bundle renders nothing for Loki or Alloy: the operator installs both ([preparation, step 11](KUBERNETES-PREP.md#11-log-collection)). The bundle makes the logs collectable.

- **JSON on the container's output.** Every container sets `SS_LOG_FORMAT=json`, so each service writes one JSON object per line on standard error, which the kubelet keeps with standard output as the container's log. The shared setup is `sandbox_science.contracts.logs`: `ts` (UTC), `level`, `service`, `logger`, `msg`, `event` when the call names one, and, when known, `project`, `session`, `run`, `environment` and `request`; an exception is one `exc` field. A message, field or traceback passes the redaction first (URL user information, `Authorization` and `Bearer` values, `name=value` where the name ends in `token`, `secret`, `password`, `api_key`, `credential` or `cookie`, and a few credential formats), and a field named like a secret is never written. Local runs keep the text line unless `SS_LOG_FORMAT=json` is set ([the unit](UNIT.md#how-it-runs)).
- **`service`** is `control`, `workspace`, `harness`, `agent-runtime`, `worker`, `middleware`, `cache`, `runtime-manager` or `unit` (`mcp-proxy` in older lines, before the proxy retired). In the pool Pod each container runs one service of the unit (`--only`), so a line's `service` is the container's; a line a service wrote that is not a record of its own (a traceback, a library's output, a record naming another service) becomes a record of its service. The runtime manager passes on every line of the agent runtime's output as a record of the service `runtime`, whatever the line holds: the runtime is research-facing, so a line it writes as another service's record is only text in one of `runtime`'s. The manager's own lines, its automatic replacement attempts' included, are records of `runtime-manager`.
- **Pod labels.** Every Pod the renderer makes (`app`, `pool`, `runtime-manager`) carries `app.kubernetes.io/name: sandbox-science`, `app.kubernetes.io/instance: <name>` (the bundle's `name`), `app.kubernetes.io/part-of: <name>` and `app.kubernetes.io/component: app|pool|runtime-manager`; the container name (`control`, `workspace`, `worker`, `middleware`, `cache`, `runtime-manager`) tells the service apart within a Pod. The log labels are on the Pods and objects only: selectors and NetworkPolicies keep to `part-of` and `component`. Alloy reads logs through the Kubernetes API or the nodes' files, so no NetworkPolicy needs an ingress rule for it.
- **OpenShell's events.** The gateway's and the sandbox supervisors' OCSF events are OpenShell's to export, from its own configuration: `ocsf_json_enabled` makes the supervisors write `OCSF-JSON` lines on their Pod's standard error and the gateway write JSONL (`[openshell.gateway.ocsf_log]`), and `[openshell.gateway.otlp]` with `[openshell.gateway.otlp.ocsf]` sends the events, and the traces, to an OTLP/gRPC collector that the sandboxes can reach too. OpenShell's pages on [observability](https://github.com/ai-openshell/openshell/blob/v0.1.14/docs/observability/overview.mdx), [OCSF events](https://github.com/ai-openshell/openshell/blob/v0.1.14/docs/observability/ocsf-events.mdx) and [telemetry](https://github.com/ai-openshell/openshell/blob/v0.1.14/docs/observability/telemetry.mdx) (its anonymous usage data, separate from these signals) name every setting. The gateway's Prometheus listener (`metrics_bind_address`) is scraped, not logged.
- **A sample Alloy configuration** is [alloy-config.alloy](../examples/kubernetes/alloy-config.alloy): the bundle's Pods selected by `app.kubernetes.io/name`, the JSON fields `level` and `service` as labels and the identifiers as structured metadata (a project, session, run or request is a filter, not a stream), an optional pipeline for the supervisors' `OCSF-JSON` lines, and an optional OTLP receiver. It has not run on a cluster. Retention, the Loki URL and Alloy's own access are the operator's.

## Alert rules

The first alerts over the structured logs (D103), nine rules, are rendered only with an `[alerts]` section: one ConfigMap, `<name>-alert-rules`, whose key `sandbox-science-alerts.yaml` is a rule file in the Prometheus rule format that Loki's ruler reads, with LogQL expressions. Without the section, nothing is rendered. How to load it into the ruler is [preparation, step 11](KUBERNETES-PREP.md#11-log-collection).

```toml
[alerts]
# namespace = "monitoring"          # where the ConfigMap goes (Loki's); by default the bundle's
# tenant = "fake"                   # the Loki tenant: "fake" for a single-tenant Loki
# configmap_labels = { loki_rule = "true" }   # what Loki's rules sidecar selects (the default)
# error_threshold = 10              # errors from one service within 5 minutes that alert
# canary_window_minutes = 20        # every canary in it failed: longer than the canaries' interval
```

The ConfigMap carries `configmap_labels` and the annotation `k8s-sidecar-target-directory: /rules/<tenant>`, the directory per tenant the ruler reads. Every rule selects only this instance's lines, `{namespace="<namespace>", instance="<name>"}`, the labels the [sample Alloy configuration](../examples/kubernetes/alloy-config.alloy) sets. A rule over one service's events also selects that service's `container` with its `service` (`container="control", service="control"` for the canaries, `runtime-manager`, `worker` and `middleware` for the others): `service` is a field of the line, while Alloy takes `container` from the Pod, so a line another container's process wrote in the service's name cannot raise or silence the alert. A rule finds an event by its compact JSON text (`` |= `"event":"…"` ``), so the rule does not depend on how a pipeline labels `event`. `project` and `environment` come from the lines' structured metadata, as the sample keeps them; the other fields are parsed from the line (`| json kind="kind"`). Each alert has the labels `severity`, `namespace` and `instance`, and those it is grouped by:

| Alert | Fires when | Grouped by |
| --- | --- | --- |
| `SandboxScienceServiceErrors` | One service logged more than `error_threshold` records at `error` or `critical` within 5 minutes | `service` |
| `SandboxScienceManagerUnreachable` (critical) | The runtime manager has noted `gateway_unreachable`, `control_unreachable` or `connector_waiting` (a project's connector waiting for the worker, which does not answer the manager's calls for the project, refuses them or answers what it cannot use) for over 10 minutes: it logs `event: runtime_manager_note` with the note's `kind` and `since` when the note starts and every 5 minutes while it holds, and the rule asks for a record within each 8 minutes, held for 10 (`for: 10m`). It resolves up to 8 minutes after the note clears | `service`, `kind` |
| `SandboxScienceCreationUnknown` | The worker's reconciliation read a creation with an unknown outcome past `creation_grace` and could not yet confirm the sandbox present or absent: it logs `event: environment_creation_unknown` at each pass (every `creation_recheck`, 30 s by default), with the environment and project. The window is 15 minutes, longer than `creation_recheck`, so a creation unknown at every pass stays in it from one pass to the next; with a `creation_recheck` over 15 minutes, widen it. A creation it settles is `environment_creation_reconciled` instead | `service`, `project`, `environment` |
| `SandboxScienceMcpCanaryChanged` | A scheduled [MCP canary](MCP-CONNECTORS.md#canaries) changed from `listed` (or no earlier result) to `unavailable`, `denied` or `timeout` (`event: mcp_canary_changed`): the notification. It resolves 20 minutes after the change | `service`, `server`, `status` |
| `SandboxScienceMcpCanaryFailing` | Every canary of a server within `canary_window_minutes` (20) failed (`event: mcp_canary`, `status` not `listed`, and no listed one): it holds while the server keeps failing and resolves at its first listed result. The window must exceed the canaries' interval (15 minutes by default). With `[mcp_direct]` the bundle's control runs the canaries (`[mcp_direct.canaries]`): both canary rules fire from their logs where Alloy collects them | `service`, `server` |
| `SandboxSciencePolicyHold` | A detect-and-hold rule opened a hold: the middleware's `event: detect_finding` with `outcome` `hold` (a session's outward calls held, [detect and hold](POLICY-MIDDLEWARE.md#detect-and-hold-d103)) or `hold_call` (one call held for approval). Not grouped by project: a held call's record, and an HTTP detection's, carry none | `service`, `rule`, `outcome` |
| `SandboxScienceSlotHeld` | A scarce slot has been held for over 10 minutes (`HELD_SECONDS`) by a reservation that will not free by itself: an artifact transfer whose run no longer holds its session's lease (however long a live one's transfer takes, it does not alert), an upload transfer, or a capture lease whose guest cleanup is unknown. Control logs `event: scarce_slot_held` for its transfers and the worker for its capture leases, each every minute while it holds any, with the oldest stale one's age in `oldest_seconds`. The rule takes the largest `oldest_seconds` within 3 minutes from each service's own container (`max_over_time … \| unwrap oldest_seconds`), so it needs no `for`, and resolves up to 3 minutes after the reservation goes. Orphaned reservations hold bytes, not slots: the records count them, and they do not alert. Release a transfer with `sandbox-science-artifacts transfers` in the app Pod's control container, a capture lease with `sandbox-science-worker captures --clear` with the pool stopped ([held reservations](ARTIFACTS.md#held-reservations)) | `service`, `kind` |
| `SandboxScienceSlotHung` | A run whose lease still renews has held a transfer slot for over 2 hours (`LIVE_HELD_SECONDS`), longer than any transfer's deadline (30 minutes, `TRANSFER_DEADLINE_SECONDS`), so its transfer is stuck: a write or fsync the kernel never finishes, or a stuck run. Such a reservation is never stale, so `SandboxScienceSlotHeld` does not fire on it, the release command refuses, and closing the run waits for its transfer. The rule takes the largest `oldest_live_seconds` of control's `event: scarce_slot_held` records within 3 minutes. Restart the app Pod; once the run's lease has lapsed, a minute later, release the reservation as for `SandboxScienceSlotHeld` ([held reservations](ARTIFACTS.md#held-reservations)) | `service`, `kind` |
| `SandboxScienceRuntimeBlocked` (critical) | No agent runtime, and the runtime manager will not bring one up: it has noted `blocked` for over 10 minutes (its automatic actions exhausted or refused, or the runtime exited with `recover_infrastructure` off), until an operator requests `replace` or `bootstrap`. The manager logs a held note's `runtime_manager_note` every 5 minutes, whether or not it noted it again, and the rule asks for a `blocked` record within each 8 minutes, held for 10 (`for: 10m`). It resolves up to 8 minutes after the block clears; `request status` says why it holds | `service`, `kind` |

**When `SandboxScienceSlotHeld` fires** for a transfer, list the reservations and release the one it names (`oldest`), first as a preview, in the control container, where the store is:

```sh
kubectl -n research exec deploy/<name>-app -c control -- sandbox-science-artifacts transfers \
  --database /var/lib/sandbox-science/control/control.sqlite3 --list
kubectl -n research exec deploy/<name>-app -c control -- sandbox-science-artifacts transfers \
  --database /var/lib/sandbox-science/control/control.sqlite3 --release transfer-...
kubectl -n research exec deploy/<name>-app -c control -- sandbox-science-artifacts transfers \
  --database /var/lib/sandbox-science/control/control.sqlite3 --release transfer-... \
  --apply --reason "<why>"
```

The release refuses while the reservation's transfer may still be in progress, its run still holding its session's lease; it completes the reservation's publication when it still can, and otherwise deletes only the reservation and marks failed the publications pinned to its bytes whose session has no live run, leaving a live run's publication of the same bytes, its own included, to go on ([held reservations](ARTIFACTS.md#held-reservations)). A capture lease is the worker's: `sandbox-science-worker captures` lists the leases with how long each has held admission, and `--clear` forgets one, with the pool stopped, since it takes the worker's state lock; the bundle renders no Job for it, unlike the [offline worker commands](#offline-worker-commands).

**When `SandboxScienceSlotHung` fires**, the reservation it names (`oldest_live`) belongs to a run that still renews its lease, so the release refuses it, and closing that run waits for its transfer. Restarting the app Pod is the last resort: it stops every run of every project in the deployment at once, not only the stuck one. First list the reservations, as above, and check that the one named is still held and its age still growing. Then restart:

```sh
kubectl -n research rollout restart deploy/<name>-app
```

Once the old Pod is gone and the run's lease has lapsed, a minute later, list and release the reservation as above. The case the alert names, a write or fsync stuck in the kernel, can keep the old Pod from terminating: a process in uninterruptible sleep outlives even the kill that follows the Pod's 120 s grace period, so the Pod stays `Terminating`, and as the app Deployment recreates its Pod only once the old one is gone (its volume is ReadWriteOnce), the app stays down meanwhile. Then the storage under the app volume must recover: look at the node (its kernel log, the volume's mount, the storage behind the PersistentVolumeClaim); if it does not, cordon and drain the node, or reboot it. Do not force-delete the Pod: `kubectl delete pod --force` removes only its record, while its process may still hold the volume.

**Network-policy drops are not alerted on.** The services' logs do not carry them: a Kubernetes NetworkPolicy drop is the CNI's to report, and OpenShell's sandbox network denials reach Loki only as OCSF events through the sample's optional OCSF pipeline, whose `class_uid` and `action` values have not been seen on a cluster. The rule file ends with that rule commented out, for once they have. None of the rules has run in a Loki ruler yet.

## Bootstrap the agent runtime

The runtime manager starts the agent runtime only on an operator's command. After
the bundle is applied, control is ready and the manager is running:

```sh
kubectl -n research exec deploy/<name>-runtime-manager -- \
  sandbox-science-runtime-manager request bootstrap
kubectl -n research exec deploy/<name>-runtime-manager -- \
  sandbox-science-runtime-manager request status
```

Bootstrap requires that the manager's PVC holds no `sandbox.json`. It compiles the
runtime's policy, records a fresh `ss-orch-<10hex>` name, creates the sandbox from the
pinned `orchestrator` image under the configured Kata profile, records its ID before
waiting for Ready, asks control for a fresh generation and token, uploads them with
the model key, control CA and `runtime.json`, and runs the runtime in an exec session.
An empty PVC, failed handshake or missing record never creates a runtime. After that
the manager reconnects to the same recorded sandbox at its own start and after a
control restart; `request replace` replaces it explicitly, and `request stop --delete`
is the teardown. `request forget` clears a record whose create never happened (no ID,
and the gateway answers that the name is absent); it is the operator's decision. When
the gateway rolls a create back (the create returned, then the sandbox vanished, as
OpenShell does with one not ready within its bootstrap grace), the request's answer
and `request status` say so, the record carries `outcome: create_rolled_back` with the
gateway's reason when it gave one, and the next `request bootstrap` clears that record
itself, once the gateway confirms the name absent, and creates a new sandbox: no
`forget` first. Deleting the manager Pod stops the runtime without deleting its
sandbox.

The manager waits for what it cannot reach instead of exiting. If the OpenShell gateway
does not answer, at start or later, it keeps running, takes no automatic action and
uses none of its ten recovery attempts, and asks the gateway again after 5 s, doubling
to 60 s, until it answers; then it reconnects as usual. It exits (status 1, with
`error: …` in its log) only on bad settings, an unusable state directory, another
OpenShell release or a second manager on the same volume.

`request status` shows the serving process under `manager`. Its `note` says what needs
attention now, and only now: `note_kind` is `blocked` (automatic action needs the
operator), `gateway_unreachable`, `control_unreachable`, `action_failed` or, with
`[connectors]`, `connector_waiting` (a project's connector waits for the worker, which
does not answer the manager's calls for the project, refuses them or answers what the
manager cannot use; the note names the project and why), the first of these that holds,
and `note_since` when it began. A note clears itself when its
condition ends, such as control or the gateway answering again or an action that
succeeds after a failed one. A failed request's answer, and the note, name what failed:
for an OpenShell command, its name, exit code and the last line it wrote (`openshell
sandbox create failed (exit 1): …`, or `no error text from openshell`). The `orchestrator` image's OCI digest is distinct from its source revision,
which must match `control.json`'s `image_revision`.

Do not run `sandbox-science up` against this bundle as a bootstrap workaround: it
creates a local control instance, rotates generation/token and creates a new
runtime, breaking the cluster's intended original identity. Likewise, a failed
handshake or empty PVC never authorizes inventing a replacement runtime or clearing
ownership/recovery state. The manager and the bundle are not yet qualified on a live
Kata cluster ([KRB-27](specs/kubernetes-runtime-bootstrap.md#delivery-and-tests)).
