# Worker service

The API can serve HTTPS with a `[tls]` table containing `certificate` and
`private_key` paths. Relative paths resolve against the settings file. The key must be
a private regular file, not a projected symlink; cluster init copies it into a
mode-600 memory-backed file. So must the pool's `token_file` be, as
`sandbox-science-worker token --out` and the launcher make it: the worker refuses a
symlink, anything but a regular file, and a file its group or others may read. Scoped
bearer authorization and worker protocol checks still apply. Existing local HTTP
behavior is unchanged. Control settings accept `worker_ca_file`; the workspace accepts
`--worker-ca-file`. A custom worker CA requires HTTPS, adds to system trust and never
disables certificate/hostname verification or changes a borrowed HTTP session.

The worker service runs research code for the orchestrator. It is trusted infrastructure, one per worker pool, outside every research sandbox. It starts an executor inside each sandbox and talks to it. The orchestrator reaches it only through the worker API, so the harness has no local execution path ([architecture](ARCHITECTURE.md)). [Execution tools](specs/tools.md) defines the behavior. The code is in `packages/worker` (`sandbox_science.worker`), the shared types in `packages/contracts`, and the orchestrator's client in `packages/orchestrator`.

Contents:
- [Components](#components) and the [worker API](#worker-api), with [clients limited to projects](#clients-limited-to-projects) and [compatibility](#compatibility)
- [Behavior worth knowing](#behavior-worth-knowing), [background jobs](#background-jobs) and [leftover processes](#leftover-processes)
- [Monitor figures](#monitor-figures) for the workspace's Monitor view
- Isolation and OpenShell: [isolation tiers](#isolation-tiers), [running under OpenShell](#running-under-openshell), [environments](#environments), [admission on demand](#admission-on-demand), [idle suspension](#idle-suspension)
- Data and packages: [shared data across environments](#shared-data-across-environments), [package commands](#package-commands), [provisioning operations](#provisioning-operations), [PDFs](#pdfs), [bounded artifact capture](#bounded-artifact-capture), [worker-local output observations](#worker-local-output-observations)
- The sandbox side: [executor protocol](#executor-protocol), [sandbox daemon and recovery](#sandbox-daemon-and-recovery)
- [Offline complete workspace checkpoints](#offline-complete-workspace-checkpoints)
- [Settings](#settings), [conformance suite](#conformance-suite), [not built](#not-built), and the parked [document catalog prerequisite](#document-catalog-prerequisite)

## Components

```mermaid
flowchart LR
  O[Orchestrator / harness] -->|worker API: HTTP + bearer token| W[Worker service]
  W -->|JSON lines over the sandbox bridge| E[Executor in the sandbox]
  E --> K[Jupyter kernels]
  E --> S[Shell commands]
  W --> D[(SQLite: executions, events, kernels, artifacts)]
  W --> A[(Artifact blobs by SHA-256)]
```

- **Worker service** (`app.py`, `manager.py`, with `dispatcher.py`, `job_restarts.py`, `connections.py`, `usability.py`, `publication.py`, `kernels.py`, `package_admission.py`, `recovery.py`, `journal.py`, `files.py`, `package_changes.py`, `live.py` and `replies.py` beside the manager): the HTTP API, idempotent submission, event numbering and persistence, cancellation, watchdogs, file operations and publication. `manager.py` is the facade the HTTP app, the provisioner and the environments call; the modules beside it do the work. `dispatcher.py` admits each execution once, sends it to its environment's executor, watches its deadline, applies what the executor sends back and cancels it. `connections.py` opens each environment's executor, checks its `hello` and isolation, counts requests in flight, reports activity for idle suspension and closes the executor on release. `publication.py` publishes files as artifacts under durable capture leases ([bounded artifact capture](#bounded-artifact-capture)). `kernels.py` maps executor kernel generations onto ones that never go back, records kernel births and answers kernel status, explicit or passive. `package_admission.py` checks each environment's package gate before admitting work and brings its executor's acknowledgement in step. `recovery.py` reattaches daemon executions after a lost bridge or a restart, polls each bridge, and fences an environment whose daemon was replaced until its sandbox is recycled ([sandbox daemon and recovery](#sandbox-daemon-and-recovery)). `journal.py` stores each execution and its events, ends each exactly once with a result that survives storage, and answers reads, event streams and waits. `job_restarts.py` starts a lost background job that asked for `restart` again, as its next attempt ([restarting a lost job](BACKGROUND-JOBS.md#restarting-a-lost-job)). `files.py` handles file requests and the shared files' sync around them and around each call ([shared data across environments](#shared-data-across-environments)). `package_changes.py` counts each environment's revisions from what its executor reports and keeps their lockfiles. `live.py` holds the record of an execution in flight. `replies.py` checks and bounds values read from executor replies. `usability.py` keeps, for each environment, what stands in the way of using it: a daemon recovery, a fence until its sandbox is recycled, a release of its executor, sessions closing.
- **Provisioning** (`provisioner.py`, with `provision_stages.py`, `provision_permissions.py`, `provision_reconciliation.py`, `provision_types.py`, `resolution.py`, `permissions.py`, `catalog.py` and the catalog `capabilities.toml`): operations that install a capability or packages into an environment on an agent's request, one at a time in each environment ([provisioning operations](#provisioning-operations)).
- **Executor** (`executor.py`, `executor_lifecycle.py` and `executor_admission.py`, with `daemon.py`, `sandbox_files.py`, `sandbox_search.py`, `sandbox_processes.py`, `sandbox_setup.py` (the isolation probe's facts and `configure`'s files), `sandbox_confine.py` (the Landlock ruleset that holds a delegated run's processes to its write area, [below](#a-delegated-runs-processes)), `capture.py`, `pdfhelper.py` and `provisioning.py` beside it): files that depend only on the standard library and, for kernels, `jupyter_client` and `ipykernel` (the PDF helper also needs pdf_oxide), so the worker can copy them into any sandbox that has Python. `SANDBOX_FILES` in `backends.py` lists them, and `test_sandbox_payload.py` checks that each imports nothing else and loads its siblings by path. The OpenShell backend uploads them to `executor_dir` and selects a native scheduler shim `libsandbox-science-sched.so`, built from `shim/sched_self.c`, when `sched_shim` is on ([running under OpenShell](#running-under-openshell)), and the signal shim `libsandbox-science-signal.so`, built from `shim/signal_self.c`, when `signal_shim` is on ([a delegated run's processes](#a-delegated-runs-processes)). `daemon.py` keeps the executor alive across worker restarts ([sandbox daemon and recovery](#sandbox-daemon-and-recovery)), `capture.py` reads files for publication ([bounded artifact capture](#bounded-artifact-capture)) and `pdfhelper.py` runs [PDF operations](#pdfs). The executor runs shell commands in sessions of their own and kernels through the Jupyter protocol (D41), ends what a command leaves running, which `sandbox_processes.py` finds and signals ([leftover processes](#leftover-processes)), and handles the file operations, which `sandbox_files.py` confines to the session workspace and the shared area. A glob or grep runs in a helper process of its own (`sandbox_search.py`), which gets the searched directory as a descriptor the executor opened through no symlink, stops itself after 20 seconds with what it found, and is ended at 30 whatever it is doing. An executor that edits and searches says `file_tools: 1` in `hello`; to an older one the worker answers those requests `unsupported`. Each kernel's channels are Linux abstract Unix sockets with random names: over TCP, Jupyter picks free ports that the kernel binds only later, and kernels started together could take each other's ports. It offers each language whose kernelspec its interpreter's Jupyter installation finds: `python3` for Python and `sagemath`, SageMath's own kernel, for Sage. When Python is not among them, `hello` also carries `kernel_reason`, one printable line of at most 300 characters that the worker keeps (bounded again), logs as a warning and reports in the capabilities; the harness names it in the run's progress and its own warning. Platform code never imports Sage; Sage's kernel preparses Sage syntax itself. `provisioning.py` makes package commands take turns and records what they change ([package commands](#package-commands)).

  `Executor` coordinates protocol requests and results. `Lifecycle` owns accepted
  work, kernels, retirement, control tasks and shutdown; `Admission` owns package
  gate generations, launch permits and ordered revision observations. File request
  adapters remain beside the bounded filesystem implementations. Admission timestamps,
  polling and process grace periods share the injected clock. See the
  [lifecycle contract](specs/executor-lifecycle.md) for lock order and cancellation
  ownership; these boundaries do not change the executor protocol.

- **Backends** (`backends.py`) start executors:
  - **`openshell`** copies the executor and its helpers into a configured sandbox with `openshell sandbox upload`, and runs its daemon bridge through isolated OpenShell-generated SSH configuration, without a PTY or login shell. `ssh` runs with forwarding and local commands off (`ClearAllForwardings=yes`, `ForwardAgent=no`, `ForwardX11=no`, `PermitLocalCommand=no` on its command line, which the generated configuration cannot override), and neither it nor the CLI inherits the worker's `SSH_AUTH_SOCK`, `DISPLAY` or `XAUTHORITY`. Since OpenShell 0.1.11 that configuration, generated anew for each bridge, makes `ssh` trust one host key only (`StrictHostKeyChecking yes` and a pin file of the sandbox's own under the CLI's config home): the key whose fingerprint the gateway publishes for the sandbox, which the CLI's proxy checks before it relays the handshake, as `sandbox upload` does too (`sandbox exec` runs over the gateway's gRPC, without SSH). The worker turns none of that off (no `OPENSHELL_*` variable the worker inherited reaches the CLI or `ssh`, `OPENSHELL_SSH_REQUIRE_HOST_KEY` included), so the CLI's config home (`XDG_CONFIG_HOME` in `[openshell] env`) must be writable by the worker, and the worker removes a sandbox's pin once it has deleted the sandbox, since OpenShell keeps one for every name it ever reached. Its [bounded stop-and-wait request transport](specs/worker-stream-transport.md) avoids OpenShell's cumulative stdin cap (0.1.7 to 0.1.12); OpenShell requires `daemon=true`. Its required `isolation_tier` setting declares the tier the gateway's driver gives: 3 for the VM driver on babbage (D43).
  - **`local`** runs the executor as a plain subprocess of the worker. It has **no isolation**: it declares tier 0, and its probe shows why. It exists for development and tests, and the harness refuses it unless told otherwise (`--allow-unisolated`).
- **Other worker modules**: `cli.py` (the `sandbox-science-worker` commands), `settings.py` (the settings file), `state_lock.py` (one worker per state directory), `build.py` (`build_worker`, which builds the worker from its settings for `serve`), `lifecycle.py` (what the manager needs from the sandboxes the worker manages, given when it is built), `store.py` (the SQLite state) with `schema.py` and `baseline.sql` (its version and migrations), `identity.py` (the request digests that bind operation IDs), `channel.py` (one executor connection), `timeouts.py` (the manager's grace periods, deadlines and polling intervals, as constructor parameters), `environments.py`, `admission.py` and `suspend.py` (sandboxes the worker manages), `isolation.py` (the tier probe), `shared_sync.py` (shared data), `revisions.py` and `package_gate.py` (package revisions and the recovery fence), `artifacts.py` (artifact blobs), `artifact_retention.py` (durable capture acknowledgements and offline replica release), `package_clients.py` (package-cache configuration), the read-only views `provision_observations.py`, `lockfile_diffs.py`, `kernel_revisions.py` and `output_observations.py`, the provisioning records `installer_records.py` and `provision_events.py`, and the parked `documents_catalog.py`.

Environment lifecycle commands run through `OpenShellCli`. On timeout or caller
cancellation, cleanup tolerates a CLI process that has already exited and retains
its actual wait through repeated cancellation. The original caller interruption
is preserved; a CLI timeout remains `unavailable`. Reaping the CLI does not prove
that a gateway mutation had no effect, and does not authorize an automatic retry.

## Worker API

Every route needs `Authorization: Bearer <token>`: the pool's own token, which acts for every project, or a client's, which acts only for the projects its settings list ([clients](#clients-limited-to-projects)). Bodies are the JSON forms of the `sandbox_science.contracts` models. Errors return a `WorkerErrorResponse` carrying an error kind from the spec, with status 400, 403, 404, 409, 422, 500, 503 or 504 as the kind implies; a missing or wrong token gets 401 (`policy_denied`). The routes that name an execution, an artifact or a provisioning operation take an optional `project_id` query parameter; when it is given, one of another project is `not_found`. The table lists every route the worker registers, but the [document catalog's](#document-catalog-prerequisite); `test_docs_inventory.py` checks that.

| Route | Request → response |
| --- | --- |
| `GET /v1/capabilities?environment_id=…` | → `Capabilities`: kernel languages, `kernel_reason` (when no Python kernel is offered, the executor's bounded reason: `jupyter_client` or `ipykernel` not importable, `jupyter_client` unable to list kernelspecs, or no `python3` kernelspec), features (`jobs`, and `pdf` where the environment has pdf_oxide) and the location (pool, backend, sandbox, host, and the [isolation tier](#isolation-tiers) in effect, declared and probed). The ID must be an identifier |
| `POST /v1/recovery/fence` | `RecoveryFence` → `RecoveryFence`: trusted recovery-control clients advance durable work/attempt authority; stale epochs cannot admit effects. The model runtime has no recovery-control grant |
| `POST /v1/operations/lookup` | `OperationLookupRequest` → `OperationLookup`: authenticated exact-context passive lookup of an admitted execution/provisioning operation; never submits or wakes work |
| `POST /v1/executions` | `ShellRequest`, `JobRequest`, `CellRequest` or `PdfRequest` ([PDFs](#pdfs)) → `Execution`. Status is 201 when created, 200 when the project already has the operation ID with the same request, and 409 when it has it with a different one. Operation IDs are kept per project. A shell, job or cell whose context names a `write_area` is a delegated run's, and its processes are held to it ([a delegated run's processes](#a-delegated-runs-processes)) |
| `GET /v1/executions/{id}` | → `Execution`, with its result once terminal |
| `GET /v1/executions/{id}/events?after=N` | → NDJSON stream of `Event`s after sequence number `N`, ending with a `result` event, or at once if the execution has ended and `N` is its last event. While nothing happens, an empty line comes every 15 seconds. No line is longer than `MAX_EVENT_BYTES` (32 MiB) |
| `POST /v1/executions/{id}/cancel` | `EffectControl` (exact execution context) → `Execution`. A running shell call gets SIGTERM, then SIGKILL; a running cell is interrupted; a queued cell is dropped |
| `GET /v1/jobs?project_id=P&session_id=S&environment_id=E&after=ID&limit=N` | → `JobListing`: jobs in that session, oldest first, at most `N` (default 100, maximum 500); `next_after` is the last returned execution ID, and `truncated` says there is another page |
| `GET /v1/jobs/{id}` | → `JobStatus`: execution, bounded current stdout/stderr head and tail, observed process CPU seconds and resident-memory bytes; finished jobs use their stored result. The optional `project_id` query has the same meaning as on execution routes |
| `POST /v1/job-sandboxes/{id}/release` | `JobSandboxRelease` (`context`, `operation_id`) → `JobSandboxReleased`: the user's "release now" for a retained job sandbox (JS-24), `{id}` being the job. Deletes the sandbox by its recorded identity, as the retention sweep would; the first success is the receipt, so the same `operation_id` again answers the same result. An operator client only (`policy_denied` otherwise); a job of another session, project or environment than `context` names, or one with no sandbox, is `not_found`; a sandbox that is not retained (still running, or already released) is `conflict`; a deletion the gateway did not confirm is `unavailable` and the sandbox stays retained for the sweep |
| `POST /v1/child-environments` | `ChildEnvironmentRequest` (the session's `context`, `delegation_id`, `profile`, `project_profile`, `inputs`, `retained`, `min_isolation_tier`) → `ChildEnvironment`, 201 when admitted, 200 for the delegation's existing one: a delegated run's own environment ([child environments](#child-environments)). Refused at once with a definite (4xx) error, creating nothing: a pool without child profiles (`unsupported`), a profile not granted or below the minimum tier, `child_environments_max` 0, or a count reached (`policy_denied`; `limit_reached: …` naming the limit, as a job sandbox's), a session environment without a ready policy (`conflict`), inputs over the profile's `stage_max_bytes` (`invalid_request`, `inputs_too_large: …` naming the file). It is made in the background |
| `GET /v1/child-environments?project_id=P&session_id=S&environment_id=E` | → `ChildEnvironmentList`: the session's child environments made from `E`, ended ones included, oldest first |
| `GET /v1/child-environments/{id}?project_id=P&session_id=S&environment_id=E` | → `ChildEnvironment`: phase (`creating`, `preparing`, `ready`, `collecting`, `released`, `retained`), failure and message, tier, inputs, replayed packages, the inputs from control's retained content it plans (`retained`), `ready_by`, `expires_at`, `retained_until` and the hand-back's manifest. Another session's is `not_found` |
| `POST /v1/child-environments/{id}/inputs` | `InputPart` (the session's `context`, `index` in the planned `retained`, `offset`, `content_b64` of at most 8 MiB) → `InputStaged` (`size`: where the input's received bytes end, `accepted`, and once whole and checked, `staged`): part of an input from control's retained content, written to `inputs/<path>` of a ready child environment by a ranged write (protocol 17). A part not sent where the received bytes end is not written; the last part's write checks the SHA-256 and size admission planned, and one that differs is `conflict`, its parts discarded. A staged input answers `staged` again |
| `POST /v1/child-environments/{id}/hand-back` | `HandBackRequest` (the session's `context`, `delegation_id`, `files`, `retained`, and `write_area` when the files go to another delegation's area, a Resume continuation's research work's) → `ChildHandBack`: copies the files into the session's `work/<delegation_id>/`, or `write_area` (a file already in that write area keeps its path) and stores the manifest once. The first request is recorded: the same one again answers the stored manifest, another is `conflict` |
| `POST /v1/child-environments/{id}/returned` | `ReturnCopyRequest` (the session's `context`, `delegation_id`, `result`, the result's number from 1, `files`, `retained`, and `write_area` for a Resume continuation's research work) → `ChildHandBack`: copies the files of a returned task's result into the session's `work/<delegation_id>/.handback/returned/<result>/`, a file of the write area at its path below the area and any other at its whole path, under the hand-back's bounds, each return's on its own (protocol 22). Only a `ready` child environment copies one, and it stays `ready`: its hand-back is still to come. The first request for a result is recorded: the same one again answers the stored manifest, another is `conflict` |
| `POST /v1/child-environments/{id}/end` | `ChildEnvironmentEnd` (`context`, `reason`: `delegation_ended`, `session_closed` or `abandoned`) → `ChildEnvironment`: released after a complete hand-back, a session close, or when abandoned (nothing will use it), otherwise stopped and retained; one that ended already answers its record |
| `POST /v1/kernels/status` | `KernelStatusRequest` → `KernelListing`: only that session's running kernels, its own and its delegated runs' ([kernels per run](#behavior-worth-knowing)), and retained start/current revisions. Uses the normal managed connection lifecycle; starts no kernel or research command |
| `POST /v1/kernels/observe` | `KernelStatusRequest` → `KernelObservation`: existing healthy connection only, with a worker receipt timestamp. No open/wake/reconnect, activity touch or busy count; unavailable is distinct from a connected empty session. Immediate global 8/per-environment 1 admission (a refused caller gets `unavailable`, "kernel observation capacity is busy", `KERNEL_OBSERVATION_BUSY`; the workspace panel treats it as no failure) and a whole-RPC two-second deadline ([kernel observations](KERNEL-REVISIONS.md#existing-connection-observations)) |
| `POST /v1/kernels/restart` | `KernelRestartRequest` → `KernelInfo`, with the new generation: the session's kernel of the language, or with `run` that run's own. A cell running on the kernel ends, `cancelled`. A context naming a `write_area` restarts the run's kernel held to it, and needs `run` |
| `POST /v1/sessions/close` | `SessionCloseRequest` → `SessionClosed`: stops the session's kernels in that environment and lists them, and, without `run`, releases the session's child environments made from it that are not released or retained, without retention. Running cells end `cancelled` ("the session was closed"), queued ones never start, and the next cell starts a new generation that reports `state_lost`. Jobs are cancelled and reaped; files and foreground shell calls are untouched, and an environment without an executor starts none. With `run`, only that run's own kernels stop, and the session's kernels and jobs stay: the harness sends it when a delegated run ends |
| `POST /v1/files/read` | `ReadFileRequest` → `FileContent` |
| `POST /v1/files/write` | `WriteFileRequest` → `WriteFileResult`. A context that names a delegated run's `write_area` (`work/<delegation_id>`) writes only below it and in `shared/`; any other path is `policy_denied` (`outside_write_area: …`, naming both) before the environment is reached ([DA-19](specs/delegated-agents.md#files)) |
| `POST /v1/files/list` | `ListFilesRequest` → `FileListing` |
| `POST /v1/files/edit` | `EditFileRequest` → `EditFileResult`: replaces an exact string in a UTF-8 text file of at most 8 MiB, under a write's preconditions, write area and shared-files sync ([tools spec](specs/tools.md), Files 7) |
| `POST /v1/files/glob` | `GlobRequest` → `GlobListing`: paths matching a pattern, newest first, at most 200 (Files 8) |
| `POST /v1/files/grep` | `GrepRequest` → `GrepResult`: a regular-expression search of text files, bounded in results, bytes and time (Files 9) |
| `POST /v1/skills/check` | `StageCheckRequest` → `StageCheck`: whether a skill pack is staged as expected; with `seal`, made read-only once it is ([skills](SKILLS.md#helper-staging)) |
| `POST /v1/skills/put` | `StagePutRequest` → `StagePutResult`: a batch of a pack's files where its snapshot is staged; with `reset`, after removing what is there |
| `POST /v1/artifacts` | `PublishRequest` → `ArtifactRef` (201). A `media_type` must be `type/subtype`, with optional `; name=value` parameters |
| `GET /v1/artifacts/{id}` | → `ArtifactRef` |
| `POST /v1/artifacts/{id}/retention` | `ArtifactRetentionAcknowledgement` → exact echo (protocol 11); explicit `artifact_retention` control permission, project scoped, body at most 16 KiB |
| `GET /v1/artifacts/{id}/content` | → the bytes, with `X-Content-SHA256`, as a download (`Content-Disposition: attachment`, `nosniff` and a sandboxing content security policy), so no media type turns them into a page |
| `GET /v1/ready` | Authenticated passive protocol readiness; creates no environment or executor |
| `POST /v1/environments` | `EnvironmentRequest` → `EnvironmentInfo`: 201 when created, 200 when the same environment exists, 409 when it exists with another project, profile or policy ([environments](#environments)) |
| `GET /v1/environments` | → `EnvironmentList`: the environments of the client's projects (every project's for the pool token), deleted ones left out |
| `POST /v1/environment-claims` | `EnvironmentClaim` → `EnvironmentClaimResult`: retain a ready sandbox for bounded active research, renew the same identity, or release that holder's claim |
| `GET /v1/environments/{id}` | → `EnvironmentInfo` |
| `POST /v1/environments/{id}/policy` | `PolicyRevisionRequest` → `EnvironmentInfo` under the new revision |
| `DELETE /v1/environments/{id}` | → `EnvironmentInfo` in state `deleted` |
| `POST /v1/environments/{id}/suspend` | → `SuspendResult`: stops the environment's sandbox now, as [idle suspension](#idle-suspension) would. `suspended` is OpenShell's word that the sandbox is stopped, by this request or already: a sandbox recorded stopped whose stop failed or was cut short is stopped again. One in use keeps running, as for idle suspension: running jobs, a publication, a request in flight, or kernels using more than 2% of a core over two samples a second apart. So does one being created |
| `POST /v1/runtime-sandboxes` | `RuntimeSandboxRequest` → `RuntimeSandboxBinding`: binds the agent runtime's sandbox (the launcher's, not the worker's, labelled `sandbox-science.io/project` with its project, which a project-scoped client's bind checks through the gateway) to its project's policy revision in the policy store, as `revise` binds an environment's, so that the policy middleware decides its MCP requests. The revision is the one the store binds to the project (`projects/<project>.json`), else the one granted to it last; `not_found` when it has none. A connector sandbox's bind (`kind: connector`, protocol 28, [connector sandboxes](specs/connector-sandboxes.md) CS-5) names the revision its fence was compiled from (`policy`, required for a connector and refused for the runtime), and is a `conflict` when the project's revision in force is another, so that no sandbox is bound to a revision its fence was not compiled from. An operator client for the project only, or a `binding_only` one; `conflict` for a sandbox ID that is a research environment's |
| `DELETE /v1/runtime-sandboxes/{id}` | → `RuntimeSandboxUnbound`: removes that sandbox's binding. An operator or `binding_only` client only; `conflict` for a research environment's sandbox. A client limited to some projects unbinds only a runtime sandbox bound for one of them (the binding records its project): one bound for another project is `policy_denied`, naming only the client's projects, and one with no runtime binding `not_found`; the pool's own token unbinds any, and none is no error for it |
| `GET /v1/runtime-classifications?project=P&server=S…` | → `RuntimeClassifications` (protocol 16): for each named server (1 to 64, distinct), the project's classification revision in force and its file exactly as stored, nothing when none is bound, or why the binding or revision cannot be read; and (`policy`, protocol 28) the project's policy revision in force, as a bind above takes it, with its file exactly as stored, none when the project has none, or why the binding or the file cannot be read. What the Kubernetes runtime manager compiles the agent runtime's fence with at each creation of its sandbox, and a connector sandbox's owner its fence ([connector sandboxes](specs/connector-sandboxes.md), CS-28). An operator or `binding_only` client, for its own project only; read-only, and it shows no draft, acceptance record or drift (the operator's `/v1/classifications` routes do) |
| `POST /v1/environments/{id}/admissions` | `AdmissionRequest` (up to 32 hosts and ports) → `AdmissionResult`: each host admitted or refused with the reason, and the environment ([ahead of use](#admission-on-demand)) |
| `GET /v1/environments/{id}/revisions?after=N&limit=M` | → `RevisionHistory`: a page of the environment's revisions after revision `N` (default -1), oldest first, each with how its change came and its lockfile ([package commands](#package-commands)): at most `M` (1 to 100, the default) and 4 MiB of JSON. `next_after` is the `after` of the next page, while there is one. It works for any environment that ran something; a client limited to projects sees only its projects' environments, and none of the revisions recorded under an ID before the worker created its environment |
| `GET /v1/environments/{id}/revisions/{n}/lockfile` | → the revision's `Lockfile` as JSON, at most 8 MiB, with `X-Content-SHA256`; `not_found` while it has none |
| `GET /v1/environments/{id}/provisioning?project_id=P` | → `ProvisioningQueue`: the environment's provisioning operations that have not finished, in request order, and whether its packages are `ready`, `changing` or `needs_recovery` ([provisioning operations](#provisioning-operations)). The same access as the revisions route; with `project_id`, an environment that is not that project's is `not_found`, as the harness asks |
| `GET /v1/environments/{id}/provisioning/observations?project_id=P` | → `ProvisionObservation`: the package admission gate (`ready`, `hold` or `needs_recovery`), the current revision and summaries of the unfinished operations (at most 32). The observation routes need `project_id` and read only the worker's records: they start, wake or ask nothing of a sandbox or the provisioner. They see only records made since the environment was created, answer at most 64 KiB of JSON with `Cache-Control: no-store`, and return 409 when a pinned selection changed ([provisioning observations](PROVISIONING-OBSERVATIONS.md)) |
| `GET /v1/environments/{id}/provisioning/observations/operations/{provision_id}?seq=N` | → `ProvisionDetail`: the operation's current retained record; with `seq`, exactly that sequence |
| `GET /v1/environments/{id}/provisioning/observations/operations/{provision_id}/files?seq=N&offset=O&limit=L` | → `ProvisionFilePage`: the operation's resolved files at sequence `seq`, with their declared licenses and policy decisions, at most 8 a page |
| `GET /v1/environments/{id}/provisioning/observations/revisions?after=N&limit=L&target=T` | → `RevisionSummaryPage`: a window of retained revision summaries, at most 8 a page; the first read picks the newest revision as `target` |
| `GET /v1/environments/{id}/provisioning/observations/revisions/{revision}/probes?pin=SHA&offset=O&limit=L` | → `RevisionProbePage`: the probes of the revision record whose SHA-256 is `pin`, at most 8 a page |
| `GET /v1/environments/{id}/provisioning/observations/lockfile-diff?before=N&before_pin=SHA&after=M&after_pin=SHA&offset=O&limit=L` | → `LockfileDiffPage`: the differences between two exactly pinned retained lockfiles, at most 8 a page ([lockfile differences](LOCKFILE-DIFFERENCES.md)) |
| `GET /v1/environments/{id}/provisioning/observations/revisions/{revision}/packages?pin=SHA&offset=O&limit=L` | → `RevisionPackagePage`: the packages recorded at one pinned revision, unchanged, base and unmanaged ones included, with declared Conda and pip [licenses](PIP-LOCKFILE-LICENSES.md); a missing or ambiguous pip declaration stays unknown. At most 8 a page ([revision packages](REVISION-PACKAGES.md)) |
| `POST /v1/provisioning` | `ProvisionRequest` → `ProvisionOperation`: 201 when created, 200 for an operation ID the project used with the same request, 409 with another. A capability the catalog lacks is `invalid_request`; an environment the worker does not govern, `unsupported` |
| `GET /v1/provisioning/{id}?after=N&wait=S` | → `ProvisionOperation`. With `after`, it answers once the record's `seq` passes `N`, the operation finishes, or `S` seconds (at most 60) pass |
| `POST /v1/provisioning/{id}/cancel` | → `ProvisionOperation`: a waiting operation ends at once; a running step is cancelled like any execution |
| `GET /v1/permission-requests?project=P` | → `WorkerPermissionListing`: the project's permission requests that wait for an answer in the policy middleware's event store, holds first, then the others, each oldest first, at most 256, with `truncated`, how many more wait (protocol 20); one that timed out is not listed, since its timeout decided it and no answer reaches it: research code's escalated HTTP and git requests, package-cache downloads and provisioning file sets, each with its environment, and the agent's escalated MCP calls straight to a server (D98, `kind: mcp`, with its server, method, tool, effect class and significant arguments, no environment), and the detection rules' holds of a sandbox's or session's outward calls (D103, `kind: hold`, with what the rule saw, answered with the scope `session`: an approval clears it), each with its session, caller kind, ceiling and the summary its card shows (D97). An operator client only (the workspace); others get `policy_denied` |
| `POST /v1/permission-requests/{seq}/answer` | `WorkerPermissionAnswer` (`approve`, `scope`, `hours`, `grants`, `by`) → `WorkerPermissionAnswered`, 201: the user's answer, recorded from the source `workspace`, naming the grants it comes from (protocol 18) and the user who gave it (`by`, protocol 21: `kind` `user`, `user` as the workspace's records name them, `user` or `authentik:<username>`, and `sub`, the Authentik token's, or null), which the answer's record keeps and the middleware's `pending --request` shows; `by` is null for an answer the workspace gives on its own, from the grants it names or for a call its delegating run withdrew. An operator client only; a request of another project's sandbox is `not_found`; a network request takes `request` or `host`, a file set `files`, an MCP call `call`, and a package-cache download `request` only (`conflict` otherwise). A request ends one way only: one answered already, refused for its delegating run, withdrawn or superseded is `conflict`, saying how it ended, an operator's answer from the middleware's command line included, since each ending is decided again in the store transaction that records it |
| `POST /v1/permission-grants/withdraw` | `GrantWithdrawal` (`project_id`, `grant`, `by`) → `GrantWithdrawn` (`requests`): withdraw the project's answered HTTP and MCP requests whose live approval names the grant, which the user revoked: a denial marked `withdrawn` for each, from the source `worker`, naming the user who revoked it (`by`, protocol 21), which ends its approvals and denies nothing ([policy middleware](POLICY-MIDDLEWARE.md#permission-requests)). Repeating it withdraws nothing more. An operator client only, for its own projects (protocol 18) |
| `GET /v1/classifications?project=P` | → a JSON array of `ClassificationInForce` (`contracts/classifications.py`): for each server the project's policy declares with a classification, the classification in force (the project's accepted revision in the policy store, else the checked-in catalog's) with its source, digest, and each tool's class, reason, rules, significant arguments, pin and pin state against the newest unaccepted `mcp-tools-drift` record from that pin (else the newest), and that record (`drift`, with whether the server's non-read calls are held for the project, and in `drift.drifts` every listing the project has not accepted from the pin, newest first, at most 64, each with its time, its source, `middleware` or `runtime`, and its added, removed and changed tools). The project's policy is the revision the policy store binds the project to (`projects/<project>.json`), else the one granted to it last. An operator client only, for its own projects (`policy_denied` otherwise) ([MCP connectors](MCP-CONNECTORS.md#project-revisions)) |
| `GET /v1/classifications/{server}/drafts?project=P` | → a JSON array of `ClassificationDraft`, newest first, at most 64: the drafts `classify-draft --project` stored for the project's server, each tool beside its class in force, with its pin state and whether and why accepting it widens (`widening`, `widening_reasons`: a call that would pass without asking, a wider grant ceiling, or a class a session or project grant would cover). An operator client only; a server the policy lacks is `not_found` |
| `POST /v1/classifications/{server}/drafts` | `DraftRequest` (`project`, `source`: `hints`, `by`) → `ClassificationDraft`, 201 (protocol 29): a draft of the project's server's classification made from the latest listing a check or a canary of the project reported through its connector (`reporter` `connector`), never a run's nor the agent runtime's word (on the direct path the runtime's client reports every listing, so none drafts), and only one listed by a connector whose registration was made under the project's policy revision in force (`policy`), from its hints alone, with no model call ([managed connectors](specs/managed-connectors-and-skills.md), MC-32): each tool pinned by the digest the report gave it, `read` where its hint is and `unclassified` for any other hint, outside the server's `tool_prefix` or with a name no classification holds left out. It is stored as `classify-draft --project` stores one, with no `model`, and beside it the listing (`listing`, a `DraftSource`: its digest, `reported_at`, `scope` `check` and the policy revision) and who asked (`by`, as the workspace names the admin), which the draft answers as `source` `hints`, `listing` and `requested_by`; it is listed and accepted as any draft, but accepted only while the project's policy still classifies the server `accepted`. A server the project's policy does not classify `accepted` (one with no classification, or the catalog's, which keeps the catalog's word), a latest listing that is the runtime's or a run's, and one listed by a connector made under another policy revision than the one in force are `conflict`; one with no reported listing yet is `not_found`; a listing with no tool a classification can hold, or more than 1,024, is `invalid_request`. An operator client only |
| `POST /v1/classifications/{server}/drafts/{draft}/accept` | `ClassificationAcceptance` (`project`, `operation_id`, `yaml`, `reason`, and from protocol 29 `by`, the user as the workspace names them, which the revision's record (`accepted_by`) and its event (`actor`, with the Authentik `sub`) keep; without it, `user`) → `ClassificationAccepted` (`revision`, `accepted_at`, `widenings`), 201: the user's acceptance of a draft, edited or not. The YAML is read as the loader reads a classification file and must classify `server`, name only tools the server is known to have and pin them only to digests a listing gave (`invalid_request` otherwise); a server whose policy entry names no classification is `conflict`. It becomes the project's revision in force, with its acceptance record, and an `mcp-classification-accepted` record from the source `workspace`; if that record cannot be written, the revision it replaced is put back (`unavailable`). The first answer is kept in the store's `classification_receipts` by project and `operation_id` (`^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`): a retry with the same ID gets it unchanged and accepts nothing again, and the same ID with another request, on either acceptance route, is `conflict`. A refused acceptance keeps no receipt. An acceptance made but not yet kept when the worker stops is made again by a retry (the same revision, recorded twice). An operator client only |
| `GET /v1/classifications/{server}/revisions/{revision}/export?project=P` | → the project's accepted revision `revision` (hex) of the server's classification, its YAML exactly as stored, as `application/yaml`, with `X-Classification-Server`, `X-Classification-Revision` and `X-Classification-Accepted-At`, to check in (CL-3); its SHA-256 is `revision`, which the client checks. A revision the project has not accepted is `not_found`. An operator client only |
| `POST /v1/classifications/{server}/drift/accept` | `DriftAcceptance` (`project`, `operation_id`, `reason`, `listings`, and from protocol 29 `by`, whom its record names) → `DriftAccepted` (`accepted_at`), 201: the user's re-acceptance of a drifted tool list, an `mcp-tools-accepted` record naming the project and every listing it accepts. `listings` are the digests of the drifted listings the review showed (`drift.drifts`); unless they are exactly those the project has not accepted from the pin in force, it is `conflict` ("the drift changed; review again"), so nothing the user did not see is accepted. The record comes from the source `workspace`, which ends the middleware's hold for that project (`conflict` when the server has no drift), kept by `operation_id` as a draft's acceptance is. An operator client only |
| `POST /v1/permission-requests/{seq}/confirm` | `PermissionConfirmation` (`reason`, `project_id`, `server`, `method`, `tool`, `arguments`) → `PermissionConfirmed` (`confirmed`): whether MCP request `seq` is that call's, by project, server, method, tool and the parameters' digest, and stands as the refusal `reason` said (`Approvals.confirms`, D98). Any client, for its own projects (`policy_denied` otherwise); the harness asks before it trusts a refusal that names a request, since an MCP server can write one. The answer is yes or no, never the request's record: a missing request, another kind, or another call's is `false` |
| `POST /v1/permission-requests/{seq}/supersede` | `PermissionSupersession` (`project_id`, `by`) → `PermissionSuperseded` (`seq`, `by`): withdraw MCP request `seq` for request `by`, the request a held call's retry made of the same call under another policy revision of the project ([connector sandboxes](specs/connector-sandboxes.md), CS-37), so that the card shown is the request the call waits on: a denial marked `withdrawn`, as a revoked grant's. Only when both are unanswered MCP requests of `project_id`, with the same caller, server, method, tool and arguments under different revisions, `by` recorded later (`conflict` otherwise; another project's, or none, is `not_found`). Any client, for its own projects (`policy_denied` otherwise; protocol 28) |
| `POST /v1/permission-requests/{seq}/refuse` | `PermissionRefusal` (`project_id`) → `PermissionRefused` (`seq`): deny MCP request `seq`, one call's, for the run that delegated its caller and withdraws it (D99), so the child's call ends as a denied one. A request ends one way only: the refusal, the user's answer and a supersession take one lock, and each is decided again in the store transaction that records it, so whichever comes second, an operator's answer from the middleware's command line included, is refused (`conflict`, saying how the request ended), and the parent and the call see the same end; another project's request, or none, is `not_found`. Any client, for its own projects (`policy_denied` otherwise; protocol 28) |
| `POST /v1/mcp-listings` | `ListingReport` (`project_id`, `server`, `session`, `run`, `tools`: each `name`, `digest`, `hint`, at most 2,048; `listing`; `reporter` and `policy`, protocol 29) → `ListingReported` (`drifted`, `record`): a complete listing the agent runtime's direct MCP client read, which the policy middleware let pass unread (an event stream, D98). The worker compares it with the pin of the project's classification in force with the library's code (`policy.mcp_listings`) and appends the `mcp-tools-drift` record the middleware would, with the source `runtime`, unless a drift of that listing was recorded already (`record` none), and records every report it takes (`mcp-tools-listing-reported`), which answers the middleware's unread listing; the middleware's drift ledger holds the server's non-read calls as for its own reads, and a report never ends a hold. A report of a listing the project accepted while another drift of the server holds it is `conflict`, with no record, as is a caller's eleventh report of a project's server within a minute, counted apart for reports naming a session or run (runs') and for those naming neither (the canaries' and the user's availability checks). Any client, for its own projects (`policy_denied` otherwise); a server the project's policy lacks is `not_found`; a listing whose digest is not its tools', or that names a tool twice, is `invalid_request`. The control service forwards the runtime's reports, naming the project, session and run itself, and its connectors' (connector sandboxes, CS-10): it names whose client listed each (`reporter`: `connector` for a project's connector through its hub, `runtime` for anything the agent runtime reports), and for a connector's check or canary the policy revision of the registration whose token the connection holds (`policy`), which the worker takes as control names them. The worker keeps the latest report it took of each project's server, with the time it took it and whether it drifted, in its store (`mcp_listing_reports`, store version 12), for the read below, so the MCP services view survives a restart: one report per project and server, the newest replacing the last, and at most 4,096 projects' servers, the least recently reported forgotten |
| `POST /v1/mcp-tool-classes` | `ToolClassQuery` (`project_id`, `server`, `tools`: each `name` and `digest`, at most 1,024) → `ToolClasses` (`policy`, the policy revision answered under; `classification`, the digest of the classification in force, else null; `tools`: each `name`, `effect`, `escalates`, `asks`, `state`): the class the project's classification in force gives each listed tool, for the host's connectors (DA-7, [effect classes of listed tools](MCP-CONNECTORS.md#effect-classes-of-listed-tools)). The answer is under the policy revision every agent runtime sandbox bound for the project is bound to (`PolicyStore.runtime_bindings`), which the policy middleware decides their calls under; while none is bound or they are bound to different revisions, `policy` is null and every tool `unbound`. Only a tool the classification in force names with a pin equal to `digest` has an `effect` (`state` `classified`): the class a call of it by name without arguments resolves to, `read` only when no argument rule can make a call more. `escalates` says every call of it asks the user: the policy escalates a call by name and every class an argument rule can resolve a call to is escalated or denied; `asks` then names those escalated classes with their grant ceilings, against which the host checks the user's grants. The others have no class and `escalates` false, with `state` `unclassified` (not named, or named only by the policy's `classify`), `unpinned`, `changed` (another digest) or `denied` (the policy denies it by name); a server whose policy entry names no classification has none for any tool. Read-only; any client, for its own projects (`policy_denied` otherwise); a server the project's policy lacks is `not_found`, a tool named twice `invalid_request` |
| `GET /v1/mcp-listings?project=P` | → a JSON array of `ReportedListing` (`contracts/classifications.py`), one per server of the project with a report kept: `server`, `reported_at`, `session`, `run`, `listing`, `drifted` and its `tools`, each `name`, `hint`, `effect` (by the classification in force when it names the tool, else the hint; `read` only when no argument can make a call of it more), `classified` and `action` (`allow`, `escalate` or `deny`: a call of it by name without arguments, as the policy middleware decides one, under the project's policy, the pool's ceiling and floor and the classification in force). For the workspace's MCP services view (D98); an operator client's, for its own projects (`policy_denied` otherwise); a server the policy no longer declares is left out |
| `GET /v1/monitor?project=P&window=24h\|7d` | → `WorkerMonitor` (`contracts/monitor.py`): the project's [monitor figures](#monitor-figures) for the last 24 hours or 7 days, counted from the policy middleware's event store, and its environments with their isolation tiers. An operator client only, for its own projects (`policy_denied` otherwise); another window, or another query parameter, is `invalid_request`. Served when the worker manages environments; without an event store, `records` is null with `unavailable` saying why |
| `GET /v1/mcp-traffic?project=P[&session=S][&run=R][&tool=T][&after=N]` | → `WorkerMcpTraffic` (`contracts/mcp_traffic.py`): a page of the project's MCP traffic on the direct path, oldest first after record `N`: its calls, each with its decision, its recorded arguments and its answer (head, excerpt, findings, what inspection did with it) when the answer is in the same page, and the answers to earlier pages' calls (`late_answers`, matched by `request_id`), at most 20 of the two together, as the policy middleware recorded them, redacted ([MCP traffic inspection](POLICY-MIDDLEWARE.md#mcp-traffic-inspection)). A page covers the records it reads, at most 100,000, and ends at the last of them (`next_after`, the next page's `after`), so every call and every answer comes in exactly one page. An operator client only, for its own projects (`policy_denied` otherwise), like the permission requests, since the records hold other clients' calls and servers' words; another parameter, or a malformed one, is `invalid_request`. Without an event store, `calls` is empty with `unavailable` |

The harness can copy a published artifact into the control store's separate [immutable
inventory](ARTIFACTS.md), keeping the worker reference beside its pinned control
revision. The transfer checks the exact project, hash and size, and keeps an unknown
publication outcome held. A worker's `produced_by` is only an unproven last-writer hint;
reading mutable source ranges establishes no atomic snapshot and no writer closure.

### Clients limited to projects

A pool can serve several orchestrators, each with a token of its own that acts only for some projects (D78). The settings name each client's token by its SHA-256 in a `[[clients]]` entry, never the token itself. `sandbox-science-worker token --out FILE` writes a new token and prints the line the entry takes; `token --sha256 FILE` prints it for an existing token. The pool's own token acts for every project, and no client may have it.

For such a client:

- A request that names another project, in its context or body, is `policy_denied`.
- An execution, artifact, provisioning operation or environment of another project is `not_found`, whatever the route: its state, events, results, files and policy are out of reach, and so is cancelling it.
- The client may use only the environments the worker created for its projects, and not once they are deleted. An environment of another project, or a sandbox made by hand, is `not_found`. Clients therefore need `[openshell.environments]`: only the environments the worker creates are known to belong to a project.
- Its projects may have at most `max_environments` environments at once (8 unless the entry says otherwise), deleted ones aside, since each is a sandbox, a VM with the VM driver. Beyond that, creating one is `policy_denied` until one is deleted. Concurrent requests cannot pass the limit together. On Kubernetes the site file's `[worker] max_environments` sets it for control's and the workspace's clients ([bundle](KUBERNETES-BUNDLE.md#generate-the-secrets)).
- It may create or revise environments only under the policy revisions an operator granted to the project: `sandbox-science-worker policy add --settings worker.toml --project p1 policy.yaml`. A revision not granted gets the same `not_found` as one never stored, so a client learns nothing of other projects' revisions, and cannot borrow another project's credential providers by naming its revision.

An environment ID stays with the project that first created it, even once the environment is deleted: creating it for another project is a `conflict`, from any token, with the same answer as for a sandbox made by hand, which names no project. Before an executor runs in an environment's sandbox, the worker checks that the sandbox is still the one it created (its OpenShell ID), and gives the environment up otherwise. OpenShell's commands name a sandbox, not its ID, so just before each command that changes one (stop, start, delete, a policy change) the worker reads the sandbox under that name and refuses (`unavailable`, naming both IDs) when it is another: a name another sandbox took after the original went is never stopped, deleted or given a new policy by the worker. Idle suspension, a suspension on request, a job sandbox's or child environment's retention and admission on demand all keep to this; a retention refused so is logged, and the record is retained for its deletion, which refuses the same way. Whatever a request was checked against therefore belongs to the same project when it runs, however long it waits for the environment (a revision, a resume, a deletion). For the same reason, the worker never creates an environment under an ID the settings map to a sandbox made by hand, and an ID the worker created never falls back to that map. Only the pool's own token may use sandboxes made by hand; with it, a request that names a worker's environment with another project is a `conflict`. Operation IDs are kept per project, so no project meets, or takes, another's.

Environment IDs are still shared by the whole pool, so a client can take an ID before the project that would use it, and then keep it. It learns nothing of that project and reaches nothing of it: the ID never moves. The harness ends its environment IDs with a random tag (`p1-default-3f9c0a1b2d4e`), so no other orchestrator can predict one. Keeping environment IDs per project is in the backlog, as are limits per client on executions and requests.

Every request that may change something (all but `GET` and the file reads) is logged with the route it matched, the caller's name and the answer's status, never with the path it sent. Closing a session where no environment of the project is left stops nothing and answers with no kernels.

### Compatibility

Releases are lockstep: the orchestrators, the workspace and the workers are upgraded together ([compatibility](COMPATIBILITY.md)). Every response carries the worker's `PROTOCOL_VERSION` (29) in the `X-Worker-Protocol` header, and the clients refuse another version as `unsupported` ("version mismatch"). A request that names another version in the same header gets that error from the worker (422) before anything runs; a request without the header is served.

The worker binds an operation ID to the digest of its request's non-default fields (`contracts/canonical.py`), so a field added later with a default changes no stored identity. Operations stored before protocol 2 keep their older digest, which the worker still accepts.

## Behavior worth knowing

- **Durability.** An execution is stored before it is dispatched, and each event before it is delivered. A client that loses its stream asks again with `after`, and receives each event once; a replay reads the store a page at a time. An execution's last two events (its terminal state and its result) and its final record are checked and stored in one transaction.
- **Restarts.** OpenShell uses a sandbox executor daemon by default. Worker shutdown detaches its bridge; research jobs, calls and kernels continue within their existing limits. A restarted worker reconnects to the same daemon incarnation and reconciles the same execution and attempt IDs, replaying numbered events without submitting commands again. The source cursor, worker event numbering and terminal result commit together; a crash during the shared files' final sync replays the end and retries that sync. Saved cancellation intent is sent again. If the sandbox or daemon incarnation is gone, or no execution record remains in its bounded history, the outcome is explicitly `lost`. Unreadable worker records do not block startup; their daemon work is cancelled during reconciliation. The development stdio transport still stops its executor and reports unfinished attempts `lost` on worker shutdown. The one exception to never submitting a command again is a background job that asked for `restart` (`job_restarts.py`): a loss records the attempt in the job's record and queues the same execution's next attempt, with a new attempt ID, which the worker dispatches from the stored request once the environment is usable, at most three times ([restarting a lost job](BACKGROUND-JOBS.md#restarting-a-lost-job)). Its recovery record's daemon incarnation and source cursor are cleared first, so the next attempt's daemon numbers its events from one, while the worker's event numbering goes on. The executor puts a later attempt's logs in `.jobs/<ID>/attempt-<N>/`, sets `SANDBOX_JOB_ATTEMPT` in every job's environment, reports in the attempt's `running` event the files changed since the lost attempt was queued (`survived`, at most 100, which the daemon keeps in its bounded state event), and says `job_attempts: 1` in `hello`; the worker refuses a restartable job on an executor without it. The executor also notes each job's session (its leader's pid and start time) in its state directory while the job runs, and forgets it when the job ends; a daemon that starts ends the processes in a noted session whose leader still runs as the process noted, by pid and start time, beside those carrying its old incarnation's owner mark, so a job's process that dropped its mark does not outlive the daemon that ran it. It accepts a bridge only once that is done, since a job it took meanwhile would note its session there too, and be ended with the old ones. A process that also left the session escapes both; where the platform recycles the sandbox's VM on a new incarnation, that recycle ends it. Restarts need this daemon transport and that recycle: the stdio transport refuses `restart`, and the local backend does unless `job_restarts_unisolated` allows it.
- **Untrusted executors.** Research code shares the executor's sandbox and can take it over, so the worker trusts nothing it sends:
  - Each line is decoded on its own: at most 16 MiB and 100,000 objects and arrays, invalid UTF-8 and lone surrogates replaced, non-finite numbers made null. A line that does not decode is dropped and the connection carries on. Events count only from the executor an execution was sent to.
  - Results are checked and bounded by the attempt's output limit (stream texts, outputs, errors, `written_files`), and must survive a round trip through JSON in one event line, or they are shrunk. Malformed replies to file operations are `internal` errors.
  - Each execution may store stream text and rich output up to four times its output limit, and 100,000 events. Past the event count, further events are dropped; past the byte budget, which an honest executor never reaches, the attempt is also cancelled.
  - Whatever happens, an execution ends: an unexpected failure while dispatching it fails it as `internal`, and the watchdog ends one whose executor goes quiet. When reading from an executor ends, for any reason, the worker stops the executor (closing its stdin, then killing it after 15 seconds), as it does every executor when it closes.
- **Event streams.** A stream that fails once it has started is dropped, so the client reconnects; a client leaving a stream is not an error. A stopping worker ends its open streams without a result, rather than waiting for their clients, and the clients ask again with `after`. The harness's client accepts event lines up to `MAX_EVENT_BYTES`, counts a stream with nothing, not even an empty line, for 60 seconds as dropped, and gives up on an execution 300 seconds after its own limit.
- **Output.** A stream event carries at most 65,536 characters. A cell returns at most 10,000 rich outputs, within its output limit; one note stands for those left out. An executor keeps each line under 16 MiB: an end event too large for one line keeps less of its output, marked as truncated. The executor reads a command's streams to their end whatever pace the worker takes their live output at; the live text waits in the executor, at most each stream's head, and comes before the end. A stream not read to its end 5 s after the command and what it left running ended is kept as far as it was read, marked as truncated with a note.
- **Environment revisions** (W3). An environment's installed packages have a revision: `0` when the worker first sees them, one more for each change.
  - Before and after every attempt the executor takes a fingerprint of the packages installed for its interpreter: Conda's `conda-meta` records and pip's `dist-info` and `egg-info` directories, in the prefix's and the user's site-packages. `conda-meta`'s `history` and `pinned` record requests, not packages, and do not count: an install that links nothing makes no revision.
  - A different fingerprint counts the revision up. Each revision records whether a package command made it through the environment's wrappers (managed) or not (unmanaged), the attempt behind it, and a lockfile ([package commands](#package-commands)).
  - Every execution's location gives the revision it started under, after any wait for a package command, and its result the revision it ended under; `overlapping_change` marks an attempt the packages changed under. The harness tells the model either way.
  - Files the packages own, and installs into other Conda environments under `envs/`, do not count.
- **Kernel generations.** A kernel's globals and generation survive worker and bridge restarts in the same daemon incarnation. A new daemon, sandbox restart, explicit kernel restart or lifecycle shutdown loses that state. The next result reports `state_lost`, and the generation keeps counting up from the last one the worker reported.
- **Kernels per run.** A cell with `run` runs in that delegated run's own kernel of its language, which shares no state with the session's kernel or another run's ([plans and delegation](specs/plans-and-delegation.md), PD-37); a cell without it runs in the session's, which the session's main runs share. The executor keys kernels by session, run and language. A session has at most 63 runs with live kernels of their own at once (`MAX_RUN_KERNELS`; a kernel that never started or has stopped takes no place): a cell for another run is `unavailable` until one ends. A close naming a run, or the session's close, stops the runs' kernels, retires them and remembers the runs as ended (the last 4,096 a session), so a later or racing cell or restart for such a run is refused (`conflict`) rather than starting a kernel nobody tracks, at generation 0 and without `state_lost`. A close naming a run leaves the session's kernels, its jobs and its other runs' kernels alone, and refuses none of the session's starts while it runs. A run's kernel ID is a digest of the session, run and language after `krn.r`, which no session's kernel ID (`krn-…`) begins with. Its generations are kept in the store's `run_kernels` table and dropped when the run's kernels are closed. Its births are not recorded (the session's kernels' are, for [kernel revisions](KERNEL-REVISIONS.md)), so its start revision is unknown. The executor's `hello` says `run_kernels: 1`; the worker refuses a cell, restart or close naming a run, as `unsupported`, on an executor without it, such as a reattached daemon's from before protocol 4, which would use the session's kernel. Recovery restarts with `only_if_absent` also require `conditional_kernel_restart: 1` in that `hello`. The worker rejects a reattached older executor before dispatch rather than let it ignore the condition and replace a kernel that became live after recovery observed it.
- **Kernels.** An interrupted cell ends `cancelled` (or `timed_out`), with the kernel's own error, `KeyboardInterrupt` for Python. A cell cancelled while its kernel starts never runs. A restart does not wait for the running cell: that cell ends `cancelled`, and queued cells run on the new kernel.
- **Watchdog.** An execution still running 30 seconds past its own limit is cancelled by the worker. If no result follows within another 60 seconds, it is reported `lost`.
- **Written files.** The executor lists regular files in the session workspace and shared area before/after each attempt. The result names stat differences (`written_files`, at most 1,000), preserving its existing API, and the files there before and not after (`deleted_files`, at most 1,000; protocol 5). Deletions are reported only when both walks covered both areas whole; otherwise, or beyond 1,000, `deleted_files_truncated` says the list is incomplete. An executor from before protocol 5 reports none, and its results say the list is incomplete. Concurrent attempts, and for `shared/` the sync of another environment's deletions, can contribute them; this is neither all mutation history nor producer proof.
- **Whose files.** All the sessions of a project can share its default environment, and the platform writes into an environment while calls run there, so the worker sorts an attempt's changed files before its result is stored (`attribution`; protocol 24). Each session has its own workspace directory, `sessions/<session_id>/`, and its uploads arrive in `shared/uploads/<session_id>/`; the worker notes every write and edit a file request makes (an upload, a hand-back or per-return copy, a job's copy back, a saved output, the agent's `write_file`) and every attempt of every session in the environment. A file in another session's upload area is left out of both lists. A file a file request wrote while the attempt ran, and a file in `shared/` while an attempt of another session ran in the environment, go to `unattributed_files` instead of `written_files` or `deleted_files`: the attempt may have written it too, and the worker cannot tell, since processes of two sessions in one environment write the same `shared/`. A delegated run's shell call, cell or job, whose processes its write area holds (DA-20), has a file outside that area unattributed, its job's logs (`.jobs/<execution_id>/`, which the executor writes) aside; and a file in the write area of a delegated run's attempt, or in the logs of a job, that ran beside an attempt is unattributed in that attempt's lists. The rest is the attempt's. The worker cannot see which process wrote a file, so a session's own workspace is attributed to that session's attempts (another session's process would have to name its directory), and attempts of the same session running together share each other's files, as before. What the worker knows lasts while it runs and holds 4,096 writes and ended attempts for each environment: for an attempt that began before the worker restarted, or one past that many, every `shared/` file is unattributed. The harness never records an unattributed file as the call's artifact; it counts them in the call's report (`not_attributed`) and the job view lists up to 20 (`unattributed_files`). It also leaves out a file in another session's upload area whatever a worker reports. A separately bounded raw-byte sidecar also feeds the [worker-local terminal journal](#worker-local-output-observations).
- **Publication** reads the file through the executor in ranges. The executor hashes the whole file once, with the first range. The ranges must start where asked and add up to exactly the size first reported, within the size limit, the size must not change between ranges, and the stored bytes must hash as first reported. `produced_by` is an unproven recent scoped last-writer hint, never actual-producer lineage. Session files consider only that session's attempts; shared files consider the project's scoped attempts. A file written through the file API has no proven producer. (Modification times could not do this: in lab 4, the guest kernel's coarse clock gave a cell and the next shell call the same time.)
- **Paths.**
  - Session workspaces are `<project root>/sessions/<session>`; the shared area is `<project root>/shared`.
  - The file tools refuse absolute paths, `..` and paths through symlinks. They open one directory at a time, relative to the last, without following a symlink, the workspace and the shared area themselves included.
  - Reads refuse anything but a regular file without waiting for it (a FIFO, say), and hash in a thread, so a large file does not hold up other sessions.
  - Writes to the shared area need `expected_sha256` or `create_only`.
  - A write or edit whose context names a `write_area` (a delegated run's, DA-19) is made only below that directory of the session workspace or in the shared area. The worker checks the path as the request gives it, exactly (case counts), after the contract has refused absolute paths and empty, `.` and `..` segments; a symlink the run's code put in its write area is refused by the executor, which follows none. Only the harness sets the field, on the agent's `write_file` and `edit_file` requests, and on its shell, job, cell and kernel restart requests, whose processes are held to the area ([below](#a-delegated-runs-processes)); the platform's own writes (saved output, hand-backs, staged inputs, job deliveries) carry none. Reads take no write area.
  - Skill packs are staged at `<project root>/.skills/<source>/<snapshot>`, one folder a snapshot, outside the session workspaces and the shared area, so no attempt's written files list them. A check reads every file without following a symlink and names each one that differs, is missing or is more than expected; a symlink or file in the folder's place is not staged. A put with `reset` removes the folder first, through no symlink. A sealed pack's files are 0444, or 0555 if executable, and its folders 0555; the modes are advisory, since sandbox code runs as the same user. The check opens files without blocking, hashes only a regular file of the size expected, and stops at 32 folders deep or 8,192 entries. A put first removes a symlink or file at `.skills` or `.skills/<source>`.
- **Bindings.** A shell, job or cell request may carry `bindings`, at most 64 variables, each a name of capitals, digits and `_` and a value without whitespace, control characters or `;`; the execution's environment gets them beside the environment's own. A binding of a variable the environment sets itself is left out, the environment's value standing, and the result's notices name it (`skill bindings not set, as the environment has its own of each: ...`); the execution runs with the rest. A cell's bindings are the whole set its kernel's next start takes; a running kernel with others keeps them, and the result's notices say to restart it. Only an executor of protocol 2 or more takes bindings: the worker refuses them for an older one ("predates skill bindings; recycle the environment"). A staging check may name `commands`, and the reply names those on the environment's `PATH`.

## Background jobs

A `JobRequest` (`kind: job`) supplies a shell script or argv, a purpose and expected
progress. Submission returns its `Execution` immediately. Its ID, numbered events,
idempotency, cancellation and written files use the same lifecycle as calls. It can run
beside foreground tools and outlive the initiating HTTP connection, turn and orchestrator.
The `jobs` capability advertises this support. Kernels do not run background cells.

`Execution.job` stores the purpose, expected progress, actual time limit and whole-log
paths, `.jobs/<execution ID>/stdout.log` and `stderr.log`, in the session workspace.
Inline and live status output stay bounded; the file API reads whole logs in ranges.
The executor writes chunks in threads through held regular-file descriptors, creating
parents without following symlinks and logs exclusively. A write failure such as a full
disk terminates and reaps the job and reports failure with bounded output and an explicit
warning that whole logs may be incomplete. Logs share the workspace's disk limits;
separate filesystem quota enforcement is still part of the resource-limit work.
Like all session files, research code can change these files; they are research output,
not trusted audit records.

Job limits come from the project's policy and pool ceiling ([policy](POLICY.md#background-job-resources)):
24 hours by default, seven days at most, four active jobs per project/session and eight
per environment. Queued accepted jobs reserve slots before any dispatch waits. A request
above a concurrency bound is refused with active job IDs; explicit time limits above the
maximum are refused. A `timeout_seconds` of `null`, the default, selects the policy's
default when the job is submitted; the job record holds the limit chosen.
Retrying an operation with the same original request returns its execution even after
policy changes; the policy's default and an explicit limit of the same length are
different requests.

Closing a session cancels its jobs in that environment, including queued jobs, and refuses
the session's new jobs there while it runs. A close naming a delegated run stops that run's
own kernels only: a job names no run, so it cancels none, not even one that run started, and
holds no start of the session. A cancelled job's error says who asked: `cancelled on request
(asked by cancel_job)`, or by its session's close, the release of its environment's executor,
its environment's deletion, or the worker, as it overran its time limit or sent more output
than its limit; after a worker restart, the executor's own `cancelled on request`. The job
notices the harness gives show that error. Deleting
an environment cancels its jobs before dropping its executor, and an environment with
accepted jobs is busy and cannot be suspended as idle. Every direct job cancel has a completion watchdog of its own; session close and deletion
also bound cancel acknowledgment and completion together. In both paths, an executor that cannot confirm them within 30 seconds is disconnected
and affected outcomes become `lost`, rather than blocking lifecycle operations for days.
Package commands take their existing environment turns, and shared files sync before and
after jobs as they do calls. The sandbox daemon lets in-flight jobs survive worker and
bridge restarts; whole logs stay at their recorded paths. A lost daemon incarnation
reports an unknown outcome and retains any partial log files. `wake_session` records completion intent for the
harness; the worker itself does not start model turns or implement a wake scheduler.

## Leftover processes

A shell call may not leave processes running (tools spec, Shell 8). The executor finds a call's processes through `/proc` and signals them one by one, since OpenShell refuses signals to process groups:
- **Marks.** Every command and kernel runs with `SANDBOX_SCIENCE_OWNER` in its environment, naming the call or kernel. Children inherit it, and `/proc/<pid>/environ` keeps it even after a process unsets it.
- **Adoption.** The executor makes itself a child subreaper (`prctl(PR_SET_CHILD_SUBREAPER)`), so a process whose parent exits stays below the executor instead of going to the sandbox's init. It reaps the adopted processes it kills, and, whenever a call or kernel's processes are ended, collects the adopted processes that have exited, such as the intermediate processes of a double fork, so none stays a zombie until the executor exits. It collects none while it is starting a command or kernel, or running a capture helper, since one of those could be its own child, whose status asyncio or jupyter_client collects.
- **Attribution.** A process belongs to a call if it is in the session the call's command began, carries the call's mark, or descends from such a process without a mark of its own. Below the executor, a process with no mark at all has replaced its environment to get away; the next call to end takes it.

A call ends when its command exits, whatever its leftovers still hold open: they are ended then, and its output is read for at most 5 s more; a stream that a process which escaped them still holds is kept as far as it was read and marked as cut. When a call ends, times out or is cancelled, everything that belongs to it gets SIGTERM (on a timeout or cancel), then SIGKILL, in a few rounds that catch processes forked meanwhile. Each process's start time is checked again just before its signal, so a process ID reused since the scan is left alone. Kernels and their processes carry their own marks and survive other calls; when a kernel stops or restarts, what it started ends with it. An explicit daemon shutdown ends everything below it. Closing a bridge only detaches; in the development stdio transport, stdin EOF also shuts the executor down.

What is guaranteed, and what is not:
- **Guaranteed:** processes that stay in the call's session or keep its mark, wherever in the sandbox's `/proc` they are, including those that left its process group with `setsid` or job control (`set -m`), and orphans of the call.
- **With a subreaper:** also processes that replaced their environment and left the session, as long as they are below the executor. The executor reports in its `hello` whether `prctl` let it become a subreaper, and the worker logs a warning if not.
- **Not guaranteed:** a process that research code deliberately disguises, by copying another owner's mark or, without a subreaper, by clearing its environment and leaving the session. Research code controls its sandbox; these checks catch accidents and ordinary daemons, not a determined attacker, whom only the sandbox contains.

## Monitor figures

`GET /v1/monitor` gives the workspace's Monitor view ([workspace](WORKSPACE.md#views), D103) one project's figures, counted by code (`monitor.py`). The worker reads the policy middleware's event store newest first (`StoreReader.newest`): records of the kinds `mcp-call`, `escalation`, `approval`, `denial`, `approved`, `alert`, `mcp-answer-alert` and `mcp-inspection-dropped` among the newest 100,000 records (`MAX_SCANNED`), and no further back than the window's start. `scanned` says how many it examined, and `truncated` that the cap stopped it inside the window. A record of another project, or one that does not read as its kind, is skipped; research code's requests name a sandbox, not a project, and count for the project whose environment owns the sandbox, as the [permission listing](POLICY-MIDDLEWARE.md#permission-requests) attributes them.

- **Calls**, one row per effect class and destination, the busiest first, at most 500. An MCP server's rows count its `mcp-call` records, the middleware's (and the retired MCP proxy's, where an older store has them) alike (class `none` for a message that is not a classified tool call): **allowed** when the call went through (allowed, alerted or approved), **held** when a hold refused it (`session_held`), **denied** for any other refusal (the policy, a denial, an unanswered request, a check), and its escalations as **escalated**, each request once whatever the run service's retries; a detection's escalation (`detect.*`: a drifted tool list, an action-like URL) counts as held. Research code's HTTP and git requests have rows by host (`network`, or `packages` for a download from the package cache) with only what the middleware records of them: escalations, detections' holds, and requests that went through on an approval or with an alert; it records nothing of the ones it allows plainly or denies.
- **Approvals**, for each kind (`mcp`, `network`, `packages`, `hold`), the requests recorded in the window by how they stand now: waiting, approved or denied by their first answer, or expired (unanswered past their timeout, or withdrawn by the worker as their operation ended), with the median wait from a request to its first answer.
- **Holds**: every hold of the project nobody has answered, however old, by rule (`detect.<rule>`), with the sessions held and the oldest's time, from the ledger's own fold.
- **Drift**: the servers whose tool list drifted and is not accepted again for the project, as the classification review reads them (`held`).
- **Inspection**: by server, the busiest first, the MCP answers in which [traffic inspection](POLICY-MIDDLEWARE.md#mcp-traffic-inspection) found a pattern (`mcp-answer-alert`): passed with an alert (`alerts`), blocked or cut (`blocks`), or passed unread for want of capacity (`uninspected`); whether inspection is on (`inspection_enabled`), from the newest `mcp-inspection-state` record, whatever its age; and the project's answers whose records the middleware dropped (`inspection_dropped`, from `mcp-inspection-dropped`).
- **Environments**: the project's environments that are not deleted, with their kind, profile and state, the tier the backend declares, and the tier in effect as the [probe](#isolation-tiers) measured it when the environment's executor last opened (`manager.measured_tier`, read without connecting; null when none has opened since the worker started).
- **Child environments' seeding** (`child_environments`, [CE-13](specs/child-environments.md); null when the pool offers no child profiles): the project's [child environments](#child-environments) admitted within the window, each a new sandbox whose workspace is seeded from the session environment's image: how many, how many became ready, failed before they were ready or are still being made; how long their sandboxes took to be placed, seeded and started (the `created` step a child environment records once its sandbox is ready) and from admission to ready, each as a count, median, longest and total in seconds; and how many are alive now and kept stopped. They are read from the child environments' rows, the newest 1,000, on a read-only connection off the event loop; released rows go after `child_retention`, so a window reaching past that, or past the newest 1,000, says from when its counts are complete (`counted_since`).

The agent's MCP calls are the middleware's records since the MCP proxy, which kept its own store in its sandbox, retired (2026-10-26). Network-policy drops are not counted: OpenShell's logs carry none yet. Tests: `packages/worker/tests/test_monitor.py`.

## Isolation tiers

Each backend declares an isolation tier ([threat model](THREAT-MODEL.md#isolation-tiers), D43): `local` declares 0, and `openshell` declares its `isolation_tier` setting, which has no default. Whenever the worker starts an executor, it checks the declared tier against evidence (`isolation.py`):
- The executor reports what it sees in the sandbox, reading files only: the kernel release, the boot ID, the host name, `/etc/machine-id`, `Seccomp`, `NoNewPrivs` and `CapEff` from `/proc/self/status`, its uid, the CPU's `hypervisor` flag, and the DMI vendor and product name. A value it cannot read is unknown.
- The worker reads the same facts on its own host. It also writes a file with a random name in its state directory, and the executor looks for it at the same path.

Evidence only lowers the declared tier, never raises it:
- **Kernel.** The worker host's boot ID means the same running kernel: tier 1 at most, and 1 only if the executor runs under a seccomp filter with no-new-privs and no effective capabilities (the threat model's hardened container), else 0. A boot ID that either side cannot read counts the same way, so tiers 2 and 3 need a kernel of their own.
- **Node kernels.** On Kubernetes the worker and its sandboxes usually run on different nodes, so a plain container's boot ID differs from the worker's. The optional `node_kernel_releases` setting lists the operator's patterns for the nodes' own kernel releases (case-sensitive fnmatch, such as `*-talos`; a Kata guest kernel is Kata's own build and matches none). A sandbox whose kernel release matches one runs on a node's kernel, and the kernel rule above applies: tier 1 at most, 0 without the hardened container. A release that is missing or not a plausible one (more than 64 characters, or characters other than letters, digits and `._+~-`) counts the same way while patterns are set. Without patterns the release is not evidence. The `kernel` field still reports the boot-ID comparison; the findings name the matched release and pattern.
- **Files.** A sentinel file the sandbox can see, or one it cannot check for, means tier 0.
- **Failure.** If the probe fails, the tier is 0, never the declared one.

Results and capabilities report the tier in effect (`isolation_tier`), the declared tier and the evidence, so a lowered tier says why; the worker also logs a warning. The harness compares only the tier in effect with `--min-isolation-tier`, and refuses a worker that reports no evidence.

What the probe cannot do:
- **Prove tier 3.** Nothing seen from inside one sandbox shows that it has a VM to itself rather than sharing one with other sandboxes. A declared tier 3 stands when nothing contradicts it.
- **Withstand a hostile sandbox.** A compromised sandbox can give the answers a well-isolated one would. Since answers only lower the tier, the probe catches a misconfigured backend, such as a container driver declared as a VM, not a hostile sandbox.
- **See beyond the worker's host.** It compares the sandbox with the worker's host only, plus, where the operator lists them, the node kernel releases. A node whose kernel matches no pattern, or a VM whose guest kernel imitates a node's release, goes unnoticed.

## Running under OpenShell

Labs 4 and 5 ran the worker against a real gateway ([lab 4](../.agents/docs/agent-reports/babbage-openshell-lab-4-2026-10-11.md), [lab 5](../.agents/docs/agent-reports/babbage-openshell-lab-5-2026-10-11.md)). OpenShell's seccomp filter (v0.1.3 there, unchanged through v0.1.7) refuses two kinds of call that ordinary software makes. The worker works around both:
- **Scheduler calls on a thread.** libzmq aborts when `pthread_setschedparam` fails, so no Jupyter kernel or client could start.
  - The research images ship a native shim built from `shim/sched_self.c`, under `/usr/local/lib/sandbox-science/shim/<source-sha256>/`. The worker checks its Linux ELF architecture, embedded source SHA-256 and loadability with the sandbox's Python before preloading it with `LD_PRELOAD`. Every process the executor starts inherits it. A macOS or amd64 worker can therefore use an arm64 Linux sandbox without compiling its code on the worker.
  - Older or custom images without the matching library get the worker's own when the worker runs Linux on the sandbox's architecture. The trusted worker image ships the same libraries under `shim_dir` (default `/usr/local/lib/sandbox-science/shim`), built for its architecture, and has no compiler: the worker checks that its copy is a Linux ELF library for that architecture carrying the source SHA-256 and the symbol that returns it, uploads it, and the sandbox's Python validates it as for an image's. Only a worker with no copy of its own builds one with `cc`, logging a warning once per source revision, since that is a configuration gap; a worker with neither fails with an error that names the sandbox's missing shim, the worker's `shim_dir` and the compiler's failure. A copy that fails the worker's check is refused, not rebuilt. Either way the library installs at a source/architecture-specific path under `executor_dir/shim/`, validated there. Installation never overwrites an existing library, including one used by a running daemon. A missing native image library on a different worker platform/architecture fails with instructions to rebuild the research image; a broken library fails validation instead of being silently skipped.
  - The shims' revision is the SHA-256 of the C source, comments included, and `test_shim_revisions.py` pins it. Changing a shim's source, even a comment, therefore means rebuilding every research image and the trusted worker image, and rolling the deployment's environments onto the new research images before the new worker runs; until then, a sandbox whose image carries only the old revision depends on the worker's own copy.
  - For the calling thread, the shim makes the equivalent `sched_setscheduler(0, …)`, which the filter allows. It uses glibc's pthread and syscall interfaces.
  - Since OpenShell 0.1.10 a sandbox process may set its own thread group's affinity, scheduler, priority and resource limits and signal it, and is refused (`EPERM`) only for another thread group: `pthread_setschedparam` on the calling thread and libzmq's sockets work without the shim, and as before with it (babbage lab, 2026-11-25). The shim stays for sandboxes on earlier releases.
  - The `sched_shim` setting turns it off explicitly. Native image builds and local compatibility tests do not establish OpenShell ARM64 or Kubernetes runtime acceptance; those live qualifications remain open.
- **Signals to process groups.** `kill(0)`, `kill(-pgid)` and `kill(-1)` are refused (OpenShell refuses them on purpose, from 0.1.7 through 0.1.14). The executor never signals a group: it signals each process of a call, found through `/proc` ([leftover processes](#leftover-processes)).

OpenShell, from 0.1.7 through 0.1.14, also carries out some of a sandbox process's calls itself, in its supervisor, through seccomp user notifications: a `kill` or `rt_sigqueueinfo` it allows for another thread group (its own `pidfd_send_signal`; one for the caller's own thread group runs natively since 0.1.10), and the process's sockets (it makes them and passes the descriptor in). They happen outside the calling process's Landlock domain, so a ruleset the process added itself does not apply to them. A delegated run's wrapper refuses the signal calls before the supervisor sees them, and the run's TCP rules do not hold there ([a delegated run's processes](#a-delegated-runs-processes)); the description for upstream is in `.agents/upstream/`.

The executor also calls `prctl` twice at startup:
- **Subreaper.** It becomes a child subreaper. OpenShell allows this (lab 8).
- **Not dumpable.** It tries to make itself not dumpable, which closes its `/proc` files (`fd`, `environ`, `mem`) and ptrace to research code running as the same user, so research code cannot write into the protocol or read other sessions' requests.
  - OpenShell's filter allows the call, but its supervisor then refuses every socket call from the process, even a loopback or Unix socket. That stops kernels from starting, since the executor is their client (lab 8).
  - So the executor checks that it can still bind a Unix socket, and otherwise becomes dumpable again.
  - Under OpenShell v0.1.3 it therefore stays dumpable, and under v0.1.5 to v0.1.14 too: its network broker reads a calling process's memory and descriptors to decide `bind`, `connect`, `listen` and sends, Unix sockets included, and refuses them with `EACCES` for a process that is not dumpable (its support matrix, "Task-memory access"; from the source, not yet seen in a lab). Research code in the same environment can reach its file descriptors. The worker treats everything the executor sends as untrusted, and sessions that share an environment are not isolated from each other anyway ([projects and sessions](PROJECTS-AND-SESSIONS.md)).
  - Its `hello` reports both results (`subreaper`, `not_dumpable`), and the worker logs when either is missing.

Other things to know:
- **Providers.** A sandbox compiled from a policy that names providers needs those providers attached; OpenShell refuses the policy otherwise.
- **Devices.** OpenShell's Landlock baseline does not include pseudo-terminals or `/dev/shm`, so without them Sage's pexpect interfaces and Python's `multiprocessing` fail. The compiled sandbox policy adds them ([policy](POLICY.md), "Mapping to enforcement"; [lab 5](../.agents/docs/agent-reports/babbage-openshell-lab-5-2026-10-11.md)).
- **Tools on `PATH`.** The executor puts its interpreter's directory first on `PATH` for commands and kernels, behind only the [package wrappers](#package-commands), and sets `CONDA_PREFIX` for a Conda environment, so an environment's programs (`gp`, `gap`, compilers) are found.
- **Kernel environment.** The sandbox's Python environment needs `ipykernel` and `jupyter_client`. In lab 4 they came from conda-forge through the package cache, in 16 s. For Sage, the same environment needs SageMath, which installs the `sagemath` kernelspec. In lab 5, SageMath 10.9 (386 packages, 1.45 GB) installed in about 30 s and its kernel started in 2.3 s; a kernel gets 120 s to start.
- **Latency.** Median round trips through the worker API were 14 ms for a shell call, 20 ms for a Python cell and 36 ms for a Sage cell.
- **Performance.** Single-threaded mathematics (PARI, FLINT, M4RI, Singular, fpylll and plain Python) ran 0–7% slower in the VM sandbox than on the host, typically 3% (lab 5).

Both restrictions are described for upstream in `.agents/upstream/`.

## A delegated run's processes

A delegated run's shell commands, its jobs in its own environment and its kernels are held to its write area ([delegated agents](specs/delegated-agents.md), DA-20). The request's context names the area (`write_area`, `work/<delegation_id>`), which only the harness sets, and the worker passes it to the executor as the request's `write_area`.

- **How.** The executor makes the area below the session workspace and the run's scratch directory, `<project root>/.executor/runs/<digest of session and area>/` with `tmp`, `ipython`, `matplotlib`, `cache` and `sage` in it, opening each directory through no symlink. It then starts the command as `python -I -S sandbox_confine.py --rw <area> --rw <scratch> [--connect <port>]... -- <command>`, the ports being those of an egress proxy in `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` where the executor's environment or its configuration sets them (OpenShell sets none: it brokers each socket itself); for a kernel, jupyter_client's command is prefixed the same way at every start and restart. `sandbox_confine.py` (uploaded beside the executor) adds a Landlock ruleset to itself, nested in OpenShell's, then becomes the command. The ruleset handles every right that changes the file system and allows them below the two directories and on `/dev/null`, `/dev/zero`, `/dev/full`, `/dev/tty`, `/dev/ptmx`, `/dev/pts` and `/dev/shm`; it leaves reading to the sandbox. Its scopes (ABI 6) refuse a connection to an abstract Unix socket made outside it (another run's kernel, the sandbox daemon) and a signal to a process outside it. It refuses binding a TCP port (though `listen()` on an unbound socket still takes an ephemeral one) and TCP connections to other ports than the `--connect` ones, on any address (ABI 4), where the kernel makes the process's sockets: not under OpenShell, whose supervisor makes them, so there a held run binds, listens and connects over TCP as the sandbox's policy lets it, other runs' loopback servers included. It also refuses ioctls on devices other than `/dev/tty`, `/dev/ptmx` and `/dev/pts` (ABI 5). After the ruleset it installs a seccomp filter with `prctl(PR_SET_SECCOMP)` (x86_64 and aarch64; another machine is refused): `prlimit64`, `setpriority` and `ioprio_set` on any process but the caller named by pid 0 are `EPERM` (its own pid included, which may name an outside process once the run's first process has exited); the scheduling calls on another process or thread, `flock` and `fcntl`'s record locks succeed doing nothing; `F_SETLEASE` is `EPERM`; `kill` and `rt_sigqueueinfo` are `EPERM` whatever they name, as are `fcntl`'s `F_SETOWN`, `F_SETOWN_EX` and `F_SETSIG` and the `FIOSETOWN` and `SIOCSPGRP` ioctls, since a supervisor may carry those out outside the run's domain (the filter's `EPERM` takes precedence over OpenShell's notification), while `tkill`, `tgkill`, `rt_tgsigqueueinfo` and `pidfd_send_signal` pass to Landlock's check; sockets are only `AF_UNIX`, `AF_NETLINK`, and `AF_INET` or `AF_INET6` streams and datagrams of TCP, UDP or ICMP (MPTCP, SCTP and `AF_SMC` would carry TCP past Landlock); io_uring is `ENOSYS`; a call of another architecture ends the process. Each held kernel has its own `IPYTHONDIR` below the scratch directory (`ipython/<language>`), since the run's locks do nothing. It opens the directories without following a symlink and fails closed: a ruleset it cannot make in full runs nothing, with exit status 126 and a line on standard error.
- **Signals.** The executor preloads the signal shim in every held process, after the sandbox's own `LD_PRELOAD` (the scheduler shim), from the path the worker names in `SANDBOX_SCIENCE_SIGNAL_SHIM`. It gives the process's programs `kill` back through the calls Landlock checks: `kill(pid > 0)` is `tgkill(pid, pid)`; `kill(0)`, `kill(-pgid)` and `killpg` send to each member of the group in `/proc`, the caller last, reading again until no new member appears; `kill(-1)` to every process but the caller and init; `sigqueue` is `rt_tgsigqueueinfo`. Each reaches the processes of the same execution (every held shell command, job and kernel starts in a Landlock domain, session and process group of its own) and is `EPERM` outside it. A program that makes the system call itself, or is linked statically, cannot signal its own children (`EPERM`). What a held process can still cause outside its run, through the kernel's own signals, is in DA-20's *Not covered* list: another run's terminal's `SIGINT`, `SIGQUIT`, `SIGTSTP` and `SIGWINCH` through its settings, and `SIGBUS` to a process that maps a file or shared-memory segment the held process truncates. The research images ship the shim under `/usr/local/lib/sandbox-science/shim/<source-sha256>/`, and the OpenShell backend checks and falls back to the worker's compiler for it as for the scheduler shim ([running under OpenShell](#running-under-openshell)), except that where it can neither find nor build a valid one it logs a warning and starts the executor without it (`own_signals: false`) rather than failing; the `local` backend uses the worker's own from `shim_dir` on Linux, or else builds it with `cc` into its state directory, and without either logs a warning and runs held processes without it.
- **What the process sees.** Its working directory is the area unless the request names another (`cwd`, relative to the session as before); `RUN_WORK` names the area; `TMPDIR`, `TMP` and `TEMP`, `IPYTHONDIR`, `MPLCONFIGDIR`, `XDG_CACHE_HOME`, `DOT_SAGE` and `JOBLIB_TEMP_FOLDER` point into the scratch directory (every other run's `JOBLIB_TEMP_FOLDER`, unless set, is `<project root>/.executor/joblib`, not `/dev/shm`, which a held run can write); `SESSION_WORKSPACE` and `PROJECT_SHARED` are unchanged. A package command fails, since the prefix is read-only to it, and its wrapper or Python's hook adds that a delegated run installs packages with the `provision` tool (when `RUN_WORK` is set and the refusal is `EACCES`, `EPERM` or `EROFS`); `provision`'s steps are the platform's executions and are not held.
- **Kernels.** A cell naming a write area must name its run (`invalid_request` otherwise), since the session's kernel is not held. A run's kernel keeps the area it was made with; a cell or restart naming another, or none, is `conflict` (`kernel_confinement: …`).
- **Refusals.** The executor's `hello` reports `confinement`: `protocol` 2, `landlock_abi`, and `unavailable` with the reason when it cannot hold a run: no Landlock, below ABI 6, a ruleset or filter its probe (`sandbox_confine.py --probe`, in a process of its own) could not apply, or a signal the probe sent the executor after applying them that went through. The probe tries `kill`, `tkill`, `tgkill`, `rt_sigqueueinfo`, `rt_tgsigqueueinfo` and `pidfd_send_signal` with 0, `SIGCONT` and `SIGURG`, `kill` of its group, the executor's group and every process with 0, and `F_SETOWN`, `F_SETOWN_EX` and `FIOSETOWN` naming the executor; any that succeeds makes the executor refuse every held request. Where it can hold, `hello` also says `tcp_held` (whether the probe's bind of a loopback TCP port was refused) and `own_signals` (whether held processes get the signal shim); both only inform. The worker refuses a shell, job, cell or restart naming a write area, with `unsupported`, when the executor says why it cannot, says nothing (one from before executor protocol 4, which would ignore the field) or reports a confinement protocol other than 2 (protocol 1's filter left the supervisor's signal calls open); the executor refuses it again on its own. A `PdfRequest` is the platform's and is not held; a job with a job profile runs in a job sandbox and may not name a write area (`invalid_request`).
- **Where.** Every OpenShell sandbox qualifies: OpenShell requires Landlock, its VM guest kernel (6.12) has ABI 6 and Kata's ABI 7; its TCP is not held (`tcp_held: false`). The `local` backend holds a run where its host's kernel does (Linux 6.12 or later), and elsewhere refuses a delegated run's code. The image checks run a held shell and cells in each research image, as a container and under an OpenShell-like ruleset (`held-run`, [images](IMAGES.md)).

## Environments

With an `[openshell.environments]` table, the worker creates the sandboxes behind logical environments itself (D73). The orchestrator holds no gateway credentials (threat model, Z2), so it asks the worker, naming an environment, a project, a base profile (D46) and a policy revision. The standard profiles' images, the interpreter they provide and the filesystem paths the targets file must list for them are in [base profile images](IMAGES.md).

- **Policy revisions** come from the pool's policy store, the policy middleware's state directory. Only an operator adds them, on the pool host:

  ```bash
  sandbox-science-worker policy add --settings worker.toml [--project p1] policy.yaml
  ```

  The command compiles each file to check it, then prints its revision (`sha256:…`) and the compiler's findings. The API cannot add a revision, so a compromised orchestrator can only choose among the stored ones, and a client limited to projects only among those granted to its projects (`--project`, [clients](#clients-limited-to-projects)).
- **The helper policy** (`policy add --settings worker.toml --helpers helpers.yaml`) is the operator's list of hosts the runtime manager's helper sandboxes may reach ([managed connectors and skills](specs/managed-connectors-and-skills.md), MC-35): a project policy that denies by default and allows only git upload-pack (skill sources) or HTTPS `GET` and `POST` (OAuth endpoints) to exact hosts on port 443, with no packages, MCP servers, credentials or data. `--helpers` refuses any other file and a host listed for both kinds, prints the hosts of each kind, and grants the revision to `ss-helpers` alone, the project its helper sandboxes are labelled and bound for, checking and storing the bytes it read once; `--helpers` beside `--project`, and `--project ss-helpers`, are refused, and no project may be made with that name. The manager's `binding_only` client reads the revision in force with `GET /v1/runtime-classifications?project=ss-helpers`, naming no server, which reads a project's policy alone.
- **Creating** an environment:
  1. The worker compiles the revision under the pool ceiling, with the deployment's targets file. Its findings say, for each compute limit the revision sets or the ceiling caps (`cpu`, `memory`, `pids`, `workspace_disk`), whether the pool applies it. A Kubernetes placement (`[openshell.environments.kubernetes.PROFILE]`, [Kubernetes](KUBERNETES.md)) applies `cpu` and `memory` by narrowing its profile's Pod limits to them, and keeps the profile's own ephemeral-storage limit, which bounds the container's writable layer and logs, not the workspace. Nothing applies `pids` or `workspace_disk` (for the provisioning disk, CP-14 is open): OpenShell's driver configuration has no process limit, a Kubernetes node's PID limit is the kubelet's `podPidsLimit`, alike for every Pod on it, and the workspace is a claim the gateway sizes alike for every sandbox ([Kubernetes](KUBERNETES.md#persistent-research-prefix-increment)): a placement sets no size of its own, which OpenShell takes for one sandbox since 0.1.13. Without a placement (the VM driver, or a gateway's defaults) the sandbox gets none of the four. A `wall_time` the revision sets or the ceiling caps is a finding of its own: the worker applies it on any pool, to each package install and to each shell call or cell, whose time limit it cuts to `wall_time` at submission, not to jobs or the sandbox's lifetime. When it admits the environment, the worker logs a warning naming each limit the pool cannot apply.
  2. It checks the providers. Every provider in `credentials.providers` must be registered in the gateway under the profile the policy names, and that profile must name no endpoints (D57). Otherwise it reports `unavailable`.
  3. It records the environment as `creating`, then creates a sandbox with a new random name, `ss-` and 16 hex digits, which the record keeps; no two records name one sandbox. (OpenShell takes at most 19 characters, too few for a name derived from the ID to be unique: a client could have chosen an ID whose name was another project's sandbox.) Creating an environment again deletes only the sandbox its own record left behind in a crash. The sandbox comes from the profile's image, with exactly those providers (`--no-auto-providers`) and the compiled document, filesystem section included.
  4. It waits until the sandbox is ready, then binds it to the revision in the middleware's store.

  If creation fails, the worker retains the original `creating` record until cleanup is confirmed. Readiness polling saves the first observed sandbox ID before accepting or rejecting its phase. A retry deletes only that original identity, verifies absence, and then allocates a replacement name. Delete failure, pending deletion or an identity change leaves the record and cleanup obligation intact across restart.

  If the creation response was lost and no sandbox identity has appeared yet, one read of absence is inconclusive: upstream work could still create it later. The environment stays `creating` and counts against the environment limit until absence is **confirmed**, which takes all of these, checked against the gateway:

  - `creation_grace` (default 420 s: OpenShell's 300 s bootstrap grace, the default through 0.1.14, after which its driver rolls a sandbox back, plus 120 s; never less than 300 s) has passed since the `sandbox create` command ended, whatever its result. The worker records that end; while the command runs, the environment's lock keeps every read away. A record without one, left by a worker that stopped while the command ran, is refused by the offline command, and the running worker counts it as ended when it started serving (a stopped worker's commands end with it under systemd or Kubernetes) or at `create_timeout`, whichever is later;
  - the gateway has no sandbox by the environment's original name, and `openshell sandbox list`, read page by page (100 a page, at most 32 pages), shows none by that name and, with `label_environments` on, none under another name that carries the label the worker then gives every sandbox it creates, `sandbox-science.io/environment=<environment ID>` (when the ID is a valid Kubernetes label value), unless another of the worker's records names that sandbox. A listing must also show every sandbox of the worker's other environments that have an identity: one that misses any came from another gateway or workspace, or from a gateway still rebuilding its index, and confirms nothing. So do a longer listing and one the worker cannot read. The CLI's own `OPENSHELL_*` settings come only from `[openshell] env`: the worker drops those it inherits;
  - that absence was seen on two reads at least `creation_recheck` apart (default 30 s), both past the grace, by the wall clock and, within one process, by the monotonic clock as well, so a step of the system clock cannot shorten the gap. Each such read is recorded on the environment (when, and what was listed) in the worker's environment records.

  Since OpenShell 0.1.11 `sandbox create` tries again by itself when the gateway's mutation lock was busy (up to 60 s, and the gateway's 10 s wait of the try in flight; five tries at most), under the same name, of which the gateway keeps one sandbox at most. `create_timeout` and a job profile's `schedule_timeout` bound those tries with the rest of the command, and a create that gives up on them ends without a refusal's status, so its outcome is unknown, as a busy gateway's was before.

  A creation the gateway **refused** needs none of the waiting: when `sandbox create` ends with an InvalidArgument, FailedPrecondition, PermissionDenied or Unauthenticated status (`code: 'Client specified an invalid argument', message: "…"` and the like at the head of the report, as OpenShell's CLIs from 0.1.3 to 0.1.12 print them on babbage, and 0.1.14's by its source; a status a message quotes does not count), the gateway checked the sandbox's spec, driver configuration and admission and recorded nothing, so the worker records the refusal with the command's end, and one read of the name and of the complete listing, by the rule above, that finds no trace confirms absence at once. A failed job sandbox creation is thus released as soon as the job fails, instead of staying `retained` through the grace.

  On confirmed absence the environment is marked `deleted` with the reason `creation_rolled_back` and its deletion confirmed, so its record is forgotten by the ordinary path and its ID may be created again. Anything less is refused with the unknown-outcome message, naming what is missing ("seen absent once, at …; a second read after … confirms it", or "the record is younger than the creation grace"). If any read shows the sandbox, the environment takes its identity and continues as any creation with an identity does: deleting the environment, or creating it again, deletes that sandbox by identity. Reconciliation itself never deletes a sandbox.

  Three paths apply the rule. The running worker checks every `creating` environment without an identity past the grace once per `creation_recheck`, so most unknown outcomes clear themselves within a minute of the grace; it skips an environment whose creation or deletion is under way. Deleting the environment, or creating it again, through the API succeeds by the same rule instead of being refused. With the worker stopped, an operator lists and reconciles them:

  ```bash
  sandbox-science-worker environments list --settings worker.toml --state creating
  sandbox-science-worker environments reconcile --settings worker.toml [--no-wait] env-1
  ```

  `reconcile` makes the reads itself, waiting for the second one when one absence is recorded (`--no-wait` refuses instead), and prints what it did (`rolled_back`, `adopted`) or why it refused (`inconclusive`, `skipped`), exiting 1 on a refusal. Like `captures`, it takes the state directory's lock, so it refuses while a worker runs and points at the worker's own pass (on Kubernetes it runs as a Job: [offline worker commands](KUBERNETES-BUNDLE.md#offline-worker-commands)). The running worker's deletion hooks (forgetting the environment's revisions, package gate, provisioning records and capture leases) are not registered in the command, so it records them as pending on the environment, and the worker runs them when it next starts, before it serves; an ID created again meanwhile ran them on reuse. Each read holds only that environment's lock, the one creation and deletion hold, and never sleeps under it. One case is outside the rule: a `sandbox create` command that outlived the worker that ran it (a worker not run under a service manager that ends its processes), whose sandbox the gateway receives after the worker's restart and the grace.
- **Revising:**
  1. The worker compiles the new revision, deciding again every host it decided on demand under the old one ([admission on demand](#admission-on-demand)). It refuses a revision whose providers differ, since OpenShell attaches providers only when it creates a sandbox.
  2. It reads the sandbox's live filesystem section (`openshell policy get --base`), because OpenShell refuses a revision that removes any path from it.
  3. It applies the new document with `openshell policy set --wait`, then rebinds. Between those two steps the middleware denies the sandbox's requests as `policy_stale`, so the change fails closed.
- **Deleting:** the worker stops the environment's executor (running attempts end as `lost`), deletes the sandbox and removes its binding. OpenShell may accept a deletion and finish it after the command returns ("deletion accepted; cleanup is pending"), so the worker reads the sandbox every `poll_seconds` until the gateway reports it gone, for at most `DELETE_TIMEOUT` (120 s); only then is the deletion confirmed and the binding removed. A sandbox still there at the bound, or another sandbox under its name, leaves the environment as it was and the request `unavailable`, and a retry confirms a deletion that finished meanwhile without deleting again; a delete the gateway refuses fails at once. A cancelled request does not stop the wait: the deletion finishes, or fails, as it would have. A session environment's [job sandboxes](BACKGROUND-JOBS.md#job-sandboxes) end first: their jobs are cancelled (never reported lost) and their sandboxes released, retained ones too; the same happens, in the background, when the worker gives an environment up because its sandbox went.

Sandboxes made outside the worker still work through the static `sandboxes` map.

### Job environments

A job that names a job profile runs in a job environment of its own ([job sandboxes](BACKGROUND-JOBS.md#job-sandboxes), D93): an environment of kind `job` (`EnvironmentInfo.kind`, with `job_id`), ID `<project>-job-<12 hex>`, which no client can create, name, list or count against `max_environments`. Every route that takes an environment, and the reads of its executions and provisioning operations, answers `not_found` for it; operation IDs `jsb-<24 hex>.<step>` are the worker's own.

- **Creating.** The worker records the environment, then creates its sandbox as it does any other, from the session environment's recorded image, policy revision and providers, compiled with the session's admitted hosts, and binds it in the middleware's store under that revision. The job profile's Kubernetes settings are its driver configuration, not narrowed by the policy's CPU and memory caps, with only keys OpenShell's Kubernetes driver accepts; the sandbox itself is labelled `sandbox-science.io/job-sandbox=true` (`sandbox create --label`), which OpenShell does not copy onto its Pods. A sandbox not ready within the profile's `schedule_timeout` (OpenShell's phase stays pending while no node has room) is deleted by identity, as any failed creation. The timeout bounds the whole wait, the create command's included: OpenShell's `sandbox create` waits for provisioning even with `--detach`, until its own idle deadline (`OPENSHELL_PROVISION_TIMEOUT`, 300 s by default, renewed by each progress event), so the worker gives the command the schedule timeout as that deadline and ends it at the schedule timeout if it waits on (the profile's timeout replaces the pool's `create_timeout` for these creations, longer or shorter); either end is the job's `capacity_unavailable` (a child environment's `environment_unavailable`).
- **Using.** The worker opens an executor there like in any environment it created; a job environment's start does not compare its pinned size with the policy, since its profile is the grant.
- **Retaining and releasing.** Retention stops the sandbox (disk kept, executor gone); release deletes it by its recorded identity; a sandbox no record names is never deleted. A job environment is disposable: the package guard, which refuses to stop or delete an environment whose package gate is held without proof of its original binding, does not apply to it, and its gate is forgotten without that proof once its deletion is confirmed. Session and child environments keep the guard.
- **Across a worker restart.** The job's own execution in the job environment is a daemon job, which [recovery](#sandbox-daemon-and-recovery) reattaches or reports lost like any other. The job itself, in the session's context, is never dispatched, so a stopping worker leaves it unfinished, the restarted one does not report it lost, and `JobSandboxes.start` resumes it once recovery has run: it finds the command's execution by its operation ID without submitting one, fails the job (`worker_restarted`) and releases the sandbox when there is none, and otherwise waits, collects and ends the job ([background jobs](BACKGROUND-JOBS.md#job-sandboxes)). Each job's progress is recorded once per step in the store's `job_progress` (version 9): what preparation found, when collection began, each file collection copied back or left out, a session close's early release, and the deletion of the session environment, which stops collection; a resumed collection skips the files recorded, and a stored manifest is the job's outcome. A job whose session environment's record says deleted when the worker starts is cancelled and released as a deletion seen while it ran would be.

Job profiles live in `[openshell.environments.job_profiles.NAME]` ([settings](#settings), [example](../examples/kubernetes/job-profiles.toml)); each is a Kubernetes profile, whose `runtime_class_name` must be `kata` or `kata-*`, plus a description, `wall_time_max`, `schedule_timeout`, `max_concurrent`, `stage_max_bytes` and `collect_max_bytes`. A project's policy grants profiles with `resources.job_profiles` and a concurrency with `resources.job_sandboxes` ([policy](POLICY.md#background-job-resources)). The capabilities of an environment whose project has both list the granted profiles (`job_profiles`) and the `job_sandboxes` feature.

**Node drains do not wait for job sandboxes.** OpenShell 0.1.14 puts no label the worker chooses on a sandbox's Pods, so no PodDisruptionBudget can select a job's Pod, and a planned drain evicts it like an unplanned loss: the job ends `lost`. Before draining a node, `openshell sandbox list --selector sandbox-science.io/job-sandbox=true` lists the job sandboxes ([job sandboxes and node drains](KUBERNETES-BUNDLE.md#job-sandboxes-and-node-drains)). The selector over the sandbox's own label works (first cluster, 2026-11-01, d760b3f4: it listed a running job's sandbox and none after its release). Not verified on a cluster: what `talosctl upgrade` does to a running job.

### Child environments

A delegated run whose project gives it an environment of its own works in a child environment ([child environments](specs/child-environments.md), CE-1): an environment of kind `child` (`EnvironmentInfo.kind`, with `delegation_id` and `session_id`), ID `<project>-child-<12 hex>`, which no client can create (`invalid_request`), list among the environments or count against `max_environments`. Unlike a job environment it is a working environment: the executor, kernels, file tools and recorder work in it as in a session environment, for contexts of its own session only (another session's context gets `not_found`). The environment routes (`GET`, `DELETE`, `/policy`, `/suspend`, …) answer `not_found` for it: the child environment routes are its own. Operation IDs `chd-<12 hex>.<step>` are the worker's own.

- **Admission** (`ChildEnvironments.admit`) checks the pool's child profiles, the grant (the policy's `resources.child_profiles`, or without one the request's `project_profile` or the pool's default only), the profile's tier (the lower of its `isolation_tier` and the pool's) against the request's minimum, the architecture, the policy's caps, and the inputs' sizes (the session's files, then each input from control's retained content whose path the session's files do not give, by the size the request names, against `stage_max_bytes`), then counts and inserts the row under one lock, with no await between: the project's `child_environments_max` (policy, default 2, 0 turns them off), the profile's `max_concurrent` and the pool's `max_child_environments` count the child environments creating, preparing, ready or collecting; retained ones do not.
- **Preparation**, in the background under the child environment's own lock: the environment's record, then its sandbox, made as a job environment's is (`Environments.create_child`), with the child profile's driver configuration narrowed by the policy's CPU and memory caps; the probe, which fails it below the request's or the session environment's tier, or at a tier of 2 or 3 without the probe's evidence (`isolation_insufficient`); the session's packages replayed (`package_replay_failed`, `environment_mismatch`); the session's inputs copied to `inputs/`, and the request's seeds, a reopened task's write area, to their own paths, within `stage_max_bytes` less what the planned inputs from control's retained content take (`inputs_too_large`, `staging_failed`), a file over 100 MiB by a ranged write (below). All within the profile's `schedule_timeout` from admission (`environment_unavailable`). A failure releases it. Ready, it waits for its run.
- **Inputs from control's retained content** (CE-7): the worker cannot read control's store, so control sends them once the child environment is ready and before its run starts, part by part (`ChildEnvironments.stage_input`, under the child environment's own lock), each a ranged write to `inputs/<path>` with the upload's ID derived from the environment and the input's index, and refused once the child's run has begun (an execution in the environment); each staged input is recorded once (`retained-<n>` in `child_progress`) and joins the record's `inputs` with its digest. An input the session's files give is copied from them instead, and a missing path one of them gives is not missing.
- **Hand-back** (`ChildEnvironments.hand_back`): each file the request names is copied from the child environment to the session's `work/<delegation_id>/<path>`, within 1,000 files, the profile's `collect_max_bytes` and a 30-minute deadline from when copying began; past them it is left out with the reason and the hand-back is incomplete. A file within 100 MiB is read whole and written by one file write; a larger one by a ranged write (below). A file past the bytes left of `collect_max_bytes` is refused by its size: its reason gives its size and the limit ("1.5 GiB (1610612736 bytes) is over the 1 GiB (1073741824 bytes) left of the child profile's hand-back bytes (collect_max_bytes); …"), and the retained environment's message names the files left out for their size, the five largest first, with their sizes; such a file stays in the retained child environment for an operator. A file that changed while it was copied is left out ("it was not copied: …"). The request, when copying began and each file's outcome are recorded once in `child_progress`; the manifest is stored once in `child_hand_backs` (store version 11) and copied, untrusted, to `work/<delegation_id>/.handback/manifest.json` (one atomic file write, before the manifest is recorded; a request repeated after it writes the copy again). No handed-back file is copied under `.handback/`. A hand-back a restart cut short goes on from the steps recorded and copies none twice. A return's copy (`ChildEnvironments.copy_returned`) copies with the same code and bounds into `work/<delegation_id>/.handback/returned/<result>/`, so the final hand-back, which copies nothing under `.handback/`, never writes over it; its request, its start, each file's outcome and its manifest are steps of `child_progress` named by the delegation's digest and the result (`ret-<10 hex>-<result>…`), so it is recorded once a result and goes on after a restart as the hand-back does, and it changes neither the phase nor the hand-back. `inputs/` and `work/<id>/` are not read-only: the file calls set no mode, and a sandbox's code runs as its files' owner.
- **Ranged writes** (`ranged_copy.py`): a copy of a file over 100 MiB between two of the worker's environments, for the hand-back and for inputs. It reads the file in parts of 8 MiB without hashing it again each time (the first read gave its SHA-256 and size), and sends each to the target's executor (`write_range`, said in its `hello` as `ranged_write`), which appends it to a part file under `.parts/` at the sandbox's root, outside every workspace, so no listing, search or record of written files sees it. A part sent at another offset than where the part ends is not written, and the reply says where it ends. The last part names the whole file's SHA-256 and size: the executor hashes the part and gives it the file's name only when both match, otherwise it removes the part and the copy fails (`conflict`). An upload's ID is derived from what is copied (the child environment, the file's place in the hand-back and its destination, or the input's path), so a copy a worker restart cut short goes on from the bytes its part holds; one resumed over another version of the file starts once more from the beginning. A part's read or write is tried once more after a transient failure (`unavailable`), and a target that took a part must then hold exactly the bytes sent. A hand-back copy that gives up after that, or that the hand-back's 30-minute deadline ends, has its parts discarded at once, and the file is left out with the reason. The digest of a file over 100 MiB is checked in sandboxes: the source's executor reports it as it reads the file, and the target's executor hashes the parts against it; both run beside their sandboxes' research code, so it is the source executor's claim checked by the target's (a file within 100 MiB the worker reads and hashes itself). The file then takes its name by a rename in a directory opened without following symlinks, after a check that the name holds no directory or symlink: code in the target sandbox could put another file at the name in between, and may change the file afterwards, as any file there. A part is made fresh (never one already in its place) and must be a file with one link; one with more is refused. A commit whose reply was lost finds the file named with that content. A part nothing has written for a day is removed when another ranged write starts there. Ranged writes go to the session workspace only, never to `shared/`, and a delegated run's are held to its write area as its writes are (DA-19); the platform's own carry none. An executor that predates them is sent none: the copy fails `unsupported`, naming the environment's recreation.
- **End**: released (deleted by its recorded identity) after a complete hand-back, a session close, or when it never became ready; otherwise stopped and retained until `child_retention` (default 3 days), at most `child_retention_per_project` (2) a project, the oldest released early. A deletion the gateway did not confirm leaves it retained and due at once.
- **Research authority.** Every call names the session's context with the research authority of the run it acts for, and admission, staging, the hand-back and the end check it against the session's [recovery fence](specs/worker-recovery-authority.md) before anything else, as the effects in its environments do: once a run has fenced the session, a call without the current epoch's authority, or with an earlier run's, is refused (`policy_denied`, "missing or superseded research authority"); an operator client is exempt, as everywhere. The orchestrator sends the authority of the run whose delegation it is (the parent's at admission, the delegated run's at its end, a Resume's for a continuation's environment), and `session close` the session's current one. Preparation keeps the admitting run's authority (recorded with the planned inputs) for its replay and copies, so a newer epoch installed meanwhile fails it. A hand-back is the same whichever run of the session asks for it: the recorded request is compared without its authority, and one cut short is finished with the authority of the call that ends it, or, at the sweep, with the one it was asked with while that is still current. A fence refusal during a hand-back is no outcome of a file: the hand-back stops there, refused, records nothing for that file and stores no manifest, and stays `collecting` for a caller with the current authority to finish; the sweep does not finish one asked for by a run since superseded, and retains the environment, saying so.
- **Life-cycle events**, one a phase change: `child_environment_created`, `_ready`, `_collecting`, `_released` and `_retained`, each a log record with the environment, delegation, session and project.
- **Sweep**, hourly and at start, while the pool has child profiles or keeps any child environment's row (a pool whose profiles were removed still releases what is left, and refuses admission): released rows past `child_retention` are pruned with their steps and manifest (their delegations' outcomes keep the account); every count, sweep and close reads the rows of its phases through an index, however many released rows there are; retained ones past their deadline are released, recording that their retention ended (step `expired`, as for one released early beyond `child_retention_per_project`), which the checkpoint inventory reports as the environment's end (`ended: retention_ended`) so cleanup may delete its volume without a checkpoint; ready or collecting ones past their profile's `wall_time_max` and an hour's grace, which the orchestrator did not end, are ended as if their delegation had (`wall_time`): a hand-back cut short is finished, and one never made leaves the environment retained.
- **An operator's release**, with the worker stopped (it takes the state directory's lock, as `environments reconcile` does):

  ```bash
  sandbox-science-worker child-environments list --settings worker.toml [--phase retained]
  sandbox-science-worker child-environments release --settings worker.toml [--superseded] p1-child-0123456789ab
  ```

  `list` prints each row: phase, project, session, delegation, profile, when it was made, its retention deadline and its message. `release` releases a retained one now, or, with `--superseded`, a ready one whose run was superseded and that no Resume continues in, which would otherwise live until its wall time: the session's recovery epoch must be newer than every authority it was used with (its admission's, and its executions', since a Resume continuing in it runs there with the newer one). It first runs the deletion's guards as the running worker does (a restore writing into it, a package gate not `ready`), so a refusal changes nothing; then it records the deletion hooks the running worker owes (it runs them as it next starts, before it serves) and the release on the row (`release` step, `operator`), and deletes the sandbox by its recorded identity (a sandbox under its name with another identity is refused). One already released answers so; any other is refused; a deletion the gateway did not confirm leaves it retained, due at once, and exits 1. Its volume is then not disposable: cleanup needs `--without-checkpoint` for it.

  On Kubernetes `sandbox-science-kubernetes worker-job … child-environments release [--superseded] ID` (also `child-environments list` and `environments reconcile`) renders a one-shot Job that runs the command with the pool's volume, the worker's Secret and the gateway reachable, to create by hand with the pool scaled to zero ([offline worker commands](KUBERNETES-BUNDLE.md#offline-worker-commands)). The Pod carries the pool's component label, which the pool's NetworkPolicy admits to the gateway, where the release Job's `worker-release` label gets the default-deny policy alone and no network. On the first cluster (2026-11-01, 7500b912) the operator got the same effect by editing a `release-job --preview` Job by hand (its command, and the label on the Job and its Pod), ran it with the pool at zero, deleted it and scaled the pool back: the release took 9 s, the next worker start ran the deletion hooks it owed.
- **Locks**, outermost first: admission's; the child environment's own (preparation, hand-back, end, sweep, session close); inside it, the per-environment lock `Environments` takes for the child environment's create, stop and delete. The hand-back's reads and writes go through the execution manager, which takes the child's or the session's environment lock itself, one at a time. Ending one being prepared cancels its preparation before taking its lock; retaining one never waits for another child environment's lock (one in use is left to the sweep).
- **Across a worker restart.** Rows are written before their environment records, and environment records before their sandboxes. A child environment still creating or preparing fails (`worker_restarted`) and is released, deleted by identity (a creation with an unknown outcome stays retained, due at once, until [reconciliation](#environments) confirms it); a ready one is an environment like any other, its executor reattached by its record; one collecting finishes its hand-back when the orchestrator asks again or ends it, or at the sweep.

Child profiles live in `[openshell.environments.child_profiles.NAME]` ([settings](#settings)): a Kubernetes profile with `description`, `isolation_tier` (1 to 3; 2 and 3 need a `runtime_class_name`), `wall_time_max` (at most 7 days), `schedule_timeout` (1,800 s unless set, at most 24 hours), `max_concurrent`, `stage_max_bytes` (2 GiB) and `collect_max_bytes` (4 GiB). `default_child_profile` names the one a request that names none gets; without it, the only one. The capabilities of a session environment whose project may have child environments carry the `child_environments` feature.

## Admission on demand

A sandbox resolves only the host names its compiled policy names. A policy with `*` rules or a non-deny default reaches hosts nobody names in advance, so the worker admits them as they are needed (D69; [policy](POLICY.md), "Mapping to enforcement"):

1. Research code connects to a host the policy does not name. The lookup returns a placeholder address and OpenShell refuses the connection, which fails with `Permission denied`.
2. OpenShell drafts a proposal for that program, host and port. Drafts reach the gateway about every 10 s.
3. Every `admission_interval`, the worker lists each ready environment's pending drafts (`openshell rule get --status pending`) and decides each host and port with the policy library (`admission_refusal`):
   - the policy must reach hosts it does not name, or the port must be another port of a host that a `ports: any` rule reaches;
   - the host must be public and not a platform service host;
   - the port must be one every compiled endpoint admits (80, 443 and the ports rules name), or, under a `ports: any` rule (D95), any port but OpenShell's control-plane ports;
   - some HTTP or git request to the host there must be allowed or escalated, after the hard floor (with the settings' `admin_hosts` and `owner_addresses`), the pool ceiling and the reserved hosts.
4. It names the admitted hosts in one new compilation of the environment's revision, and applies the result with `openshell policy set --wait`. The policy middleware still decides every request. An entry is a host, or `host:port` (`[address]:port` for IPv6) for another port, which only that host's endpoint gets.
   - Each admitted host gets an endpoint limited to the public address ranges, less the addresses the library always denies ([policy](POLICY.md), "Names, not addresses"). So a name that resolves to a private, metadata or administration address, or to one of the deployment's own addresses, stays refused.
   - Hosts already in use keep their place, so a new batch or a revision never displaces them.
5. It rejects every draft it read, giving its decision as the reason, and records the decisions. It never approves a draft: a draft's rule is raw TCP for one program, which the fail-closed middleware could not inspect.

**Ahead of use.** The orchestrator can name hosts before code contacts them, so that the first connection does not fail and the reload comes before any transfer starts. `POST /v1/environments/{id}/admissions` decides up to 32 hosts and ports the same way, in one compilation, after starting a suspended environment, and answers with each decision. A host the policy names already is admitted without a reload. Capabilities list the `admission` feature for environments where this works, and the harness then offers the agent the `admit_hosts` tool ([execution tools](specs/tools.md#network)).

The environment's `admitted_hosts` lists the hosts admitted so far, and `sandbox-science-worker admissions --settings worker.toml --environment ID` prints every decision with its reason. A revision decides every recorded host again. Hosts the new policy no longer reaches are dropped, and hosts it now reaches are admitted.

Things to know:
- **Timing.** In [lab 10](../.agents/docs/agent-reports/babbage-openshell-lab-10-2026-10-11.md), a host was reachable 9 to 20 s after the first refused connection. OpenShell's 10 s draft flush and the sandbox's 10 s policy poll account for most of it. Research code, or the agent, retries. The example policy names common research and source hosts (arXiv, ePrint, Zenodo, Hugging Face, GitHub, GNU and others), so they need no admission (D95, D97).
- **Notices.** Each result carries what admission decided for its environment since the session's previous result (`notices`): which hosts were admitted, and which were refused and why. The harness passes them to the model as `platform_notices`. A host admitted again for another program is no news.
- **Reloads and open connections.** Since OpenShell 0.1.11 a sandbox that loads a new compilation keeps a connection open when the new rules treat it exactly as the old ones did: the same endpoint and the same middleware configuration, which names the policy revision. An admission adds endpoints for other hosts under the same revision, so it no longer cuts downloads in progress from the hosts already reached, as it did through 0.1.10; a new policy revision still closes every connection the middleware decides, and a connection whose endpoint a compilation drops or changes closes too.
- **Limits.**
  - The compiled policy's size is the bound that matters. Each admitted host adds an endpoint of about 4 KiB of YAML, and OpenShell limits a sandbox's policy to 256 KiB, so once it would pass 320 KiB of YAML new hosts are refused: at about 80 hosts beside a policy that names none, about 45 beside the example's named hosts. Another port of a host adds no endpoint.
  - `max_admitted_hosts` (128 by default, at most 1,024) caps the entries as well. The default is above what fits, so that size decides: D95 leaves the names a sandbox looks up out of scope, so the count no longer bounds a threat.
  - One check of an environment handles at most 32 drafts and 64 endpoints; real drafts beyond that wait for the next check.
  - The worker keeps at most 512 decisions per environment: every admitted one, then the newest refusals. It forgets them when the environment is deleted.
- **Failures.**
  - If an environment's check fails, the worker leaves its drafts pending and skips it for a minute. A failure in one environment never stops the others.
  - If the same batch fails three times because OpenShell refuses the revision, its hosts are refused with the error as the reason. A later revision of the policy decides them again.
- **Untrusted text.**
  - Through 0.1.14 `openshell rule get` has no JSON output, so the worker reads its text. Since 0.1.11 an endpoint without HTTP rules reads `host:port [L4, no HTTP method/path filter]`, which the worker reads as it read `[L4]`.
  - The sandbox chooses the host names and program paths in it. A crafted path can add hosts to decide, which the sandbox could have tried anyway, or hide its own draft.
  - Such text is made printable before it reaches records, logs or the reasons OpenShell stores.
- **Leave OpenShell's approval mode manual.** With `proposal_approval_mode` set to `auto`, OpenShell would approve drafts itself and add its own raw-TCP rules. The fail-closed middleware would deny their traffic, but the policy would no longer be the worker's alone.

## Idle suspension

Environments persist, but need not keep running ([projects and sessions](PROJECTS-AND-SESSIONS.md), "Provisioning and persistence"). Idle suspension is off by default (D100): suspension discards kernel state, which a long investigation may still need. With `suspend_after` set, the worker stops the sandbox of an environment nobody is using, and starts it again on the next use (W3):

- **Active research claims:** a stored root run retains its environment while it and its children run, including model-only work and waiting. `POST /v1/environment-claims` takes an execution context, holder, duration (120 seconds by default, at most 300; a root asks for 300 every 30 s, so that a claim outlives the orchestrator's outage window, [research continuity](specs/research-continuity.md)), and the sandbox ID for renewal/release. Zero seconds releases only that holder's session and sandbox claim. The worker validates project ownership and policy, limits an environment to 32 live claims, and keeps expiry across restart. Renewals cannot silently protect a replacement sandbox. An unmanaged backend reports `unmanaged`; claims never start a VM or prevent explicit deletion.
- **Idle** also requires no unexpired research claim, plus these three conditions for `suspend_after` seconds:
  - no execution ran there, and no other request was in flight (file operations, publication, kernel restarts, closing a session);
  - the environment did not change: it was not created, resumed, revised or given admitted hosts;
  - its kernels used almost no CPU: under 2% of one core, sampled from the executor (`usage`), so a computation left running in a kernel thread keeps the environment up. Two samples from the same executor are needed, and a counter that went down tells nothing.
- **Not seen as use:** work that waits rather than computes (a download, a remote job being polled), and the CPU of children a process reaps automatically by ignoring `SIGCHLD`. Such work ends with the suspension; the next cell reports the lost kernel state.
- **Suspending:**
  1. Under the environment lock, the worker checks research claims again, then checks under the execution manager's lock that nothing started meanwhile. It forgets the executor before closing it, so a request arriving during the close starts afresh instead of using an executor nobody tracks.
  2. It records the environment as `stopped`, then runs `openshell sandbox stop`.
  3. OpenShell keeps a stopped sandbox's writable disk: the session workspaces, the shared area and installed tools survive. Its identity and policy survive too, including hosts admitted on demand and the middleware's binding.
  4. Kernels do not survive. The next cell in a session that had a kernel reports `state_lost`, as after any executor restart.
- **On request.** `POST /v1/environments/{id}/suspend` suspends an environment now, by the same steps, if nothing is in use there by the same measure, its kernels' CPU taken as two samples a second apart. It then asks OpenShell whether the sandbox is stopped, and stops it again if not, since the record says `stopped` before the stop runs; `sandbox-science down` suspends its projects' environments this way ([quickstart](QUICKSTART.md#stopping)).
- **Resuming.** Any use of a stopped environment first resumes it: an execution, a file operation, capabilities, `create` with the same request, or a policy revision.
  - The worker reads the sandbox's phase. If a stop failed or was cut short, the sandbox is still ready, and it carries on. Otherwise it runs `openshell sandbox start` and waits up to three minutes for the sandbox to be ready.
  - Phases that cannot lead there (`Error`, `Deleting`, `Completed`) fail at once, and after a failed start the next minute's uses fail at once too.
  - A request that arrives while a suspension is stopping the sandbox waits for it, then starts it again.
  - If the sandbox is gone, or comes back with another ID, the worker stops it, records the environment as `deleted` and asks for it to be created again.
- **Cancelling.** A cancel goes only to the executor its execution was sent to, so it never starts a sandbox or an executor.
- **Trust.** The executor reports the CPU time, and research code may take the executor over. It can keep its own environment running, or let it be suspended, and nothing else:
  - each sample has a 15 s limit, and environments are sampled eight at a time;
  - a request waits at most 30 s to be written, so an executor that stopped reading its requests holds up no other environment.

## Shared data across environments

Each environment is its own sandbox, so the `shared/` area of a project's sessions is a separate directory in each of the project's environments. File requests name it `shared/…`; code, which starts in the session's workspace, reaches it at `$PROJECT_SHARED`, and the agent's shell, Python and Sage tools say so. The worker keeps them in step (D79): it holds the project's copy of every shared file, in a blob store of the project's own, and syncs each environment with it.

- **After every call** in an environment (a shell call, a cell, a PDF operation), it copies the files that changed in that environment's `shared/` into the project's copy, before the call's result is reported. A later call anywhere in the project then sees them. Files the call deleted are deleted in the project's copy.
- **Steps are bounded.** A step starts no transfer 40 seconds after it got its locks, or after 1 GiB read, and all of one sync's steps stop starting transfers after 100 seconds, within the manager's 120. A step records what it copied in batches as it goes, so a large change arrives over several calls instead of never, and environments that wait for one another take turns.
- **Before every call**, it brings the environment's own unsynced changes up first, then writes into it the files whose project version is newer than its copy, and removes the ones the project deleted.
- **File requests** in `shared/` sync the same way. Reads and listings bring the environment up to date first. A write is made under the project's lock, after the environment was brought up to date, and goes up at once, so its `expected_sha256` names the project's version: of two writers in different environments expecting the same version, the second gets `conflict`. If the sync before a write fails, or leaves that file out of date, the write is not made (`unavailable`). What these syncs find is passed on with the results of the calls running in the environment, or with the requesting session's next result there.
- **Conflicts.** Every change to the project's copy takes the next value of a counter as its version, and each environment's record says which version its copy matches. A change an environment makes to a file another environment changed since is a conflict. The project's file keeps the version that arrived first, and the later one is kept beside it as a conflict copy named after its environment, `results.conflict-<environment>.csv` (shortened to fit 255 bytes). The environment's own file is renamed to that name in place, keeping its inode, so a call still writing to it goes on writing into the conflict copy; the project's version then takes the name at once. The call's result tells the agent (`notices`, which the harness passes on as `platform_notices`). A deletion that meets a change loses to it.
- **Files in use.** A file that a process in the environment has open for writing, or maps writable, is not replaced or removed until it is closed; the agent is told once, and a file request's write to it is refused with the reason. Readers do not hold a file back. The executor checks through `/proc` just before replacing or removing a file and again just after, putting it back if a writer appeared in between. Processes it may not inspect, such as non-dumpable ones, are not seen. The swap uses `renameat2` with `RENAME_EXCHANGE`, which the VM driver's overlay file system supports. Checked on OpenShell in [lab 17](../.agents/docs/agent-reports/babbage-openshell-lab-17-2026-10-11.md).
- **What an executor reports is checked.** Research code controls `shared/`, so paths must be plain paths below it, stamps and digests must be well formed, and a digest is never used as a path. Content is read from the environment and kept only if the bytes received hash to the digest it reported, unless the same project already holds that content: a digest of another project's file gets nothing.
- **An environment's directory is recognized by a mark**, `.sandbox-science-sync` beside `shared/`, which the worker writes. A sandbox made again under a known ID, or a mark removed, makes the environment's records unverified: nothing in it reads as deleted, files it lacks are written into it, the files it has are hashed again, and the deletions the project made still apply, so nothing deleted comes back. An environment's `shared/` is synced for the first project that uses it; another project using the same sandbox made by hand (with the pool's own token) is told it is not synced, and its sync leaves the directory alone.
- **Scans that miss files prove nothing.** A scan cut short (past 20,000 files or 4 MiB of paths) or with parts it could not read infers no deletions, and the agent is told once. A deletion the project made still reaches such an environment, since a file is removed only if its content is the one synced there. Names that cannot be synced (not text, a name over 255 bytes, a path over 4096 bytes) are left out and named once; they stop nothing else.
- **Cost.** The executor reports each file's stamp (change time, size, inode); only files whose stamps changed are hashed and copied, and the executor gives a digest only for a file still as scanned. A file recorded within two seconds of its last change is hashed again at the next scan, since a clock coarser than a rewrite could leave a stamp unchanged. A scan hashes up to 256 MiB, and the rest waits for the next. A call that changes nothing in `shared/` costs two scans.
- **Limits.** Files under `shared/uploads/` may be up to 100 MiB; other shared files retain their 32 MiB limit. Files above their limit are not copied, and are not hashed again until they change. Changes that would take the project's copy past 2 GiB or 10,000 files are not copied either, and are not read: the size a scan reports is checked first, and a file larger than reported is dropped as soon as it is read. The agent is told once for each. Publish large files as artifacts.
- **Failures.** A file that cannot be written into an environment, such as one whose name is a directory there or one in a read-only directory, is tried again after ten minutes, and the agent is told once; the other files go on. Only a failing executor or a full disk stops a step. Files the sync writes into an environment while a call runs there, and that the call leaves as they were, are not counted among its `written_files`.
- **Transfer memory.** The worker admits one HTTP file-write body/dispatch and one shared-blob encoding/transfer at a time across projects, bounding bulk allocations to those two paths. Separate gates avoid a cycle between HTTP admission and the project sync locks. JSON parsing and large frame encoding run outside the event loop; HTTP writes have a configurable 300-second whole-request deadline. Already-started thread work drains before admission is released, even after timeout or cancellation; the deadline cannot forcibly stop disk I/O. Ranged shared reads remain 8 MiB.
- **Storage.** Blobs are on disk before they are recorded, and checked against their digest whenever they are read; a damaged or missing one is not copied, and is read again from an environment that has the content. One that cannot be read for the moment (too many open files, say) is tried again later and kept. Blobs that no shared file uses any more are deleted at once; one that a cut-short step left is deleted at the project's next step, or when the worker next starts. The records are in `shared.sqlite3` in the state directory, and each project's blobs in `shared/<hash of the project ID>/`.
- **What it does not do.** It copies at call boundaries, so a file another session in the same environment is still writing can be copied in part, and is copied again when that session's call ends. The executable bit travels with a file's content; a change of the bit alone is not synced. Removing a file also removes the directories it leaves empty.

Apart from file requests' writes, a failed sync never fails the call: the call runs with `shared/` as it is, and its result says the sync failed and why (the error, or the 120-second limit it passed). A repeat of the same failure in that environment is not told again; a different one is, and the first result whose sync succeeds after it says `shared/ is synced again`. The worker's log has every failure with its reason. The sync after a call is checked against the call's own [research authority](specs/worker-recovery-authority.md), as the call was, not against that of whatever request opened the environment's executor, which may be an earlier run's: a call whose run was superseded while it ran has nothing synced after it, and says so. If the executor goes away while the shared files sync after a call, the call keeps the result it reported. The setting `shared_sync = false` turns the sync off.

## Package commands

Package managers run from a shell call or a kernel take turns in their environment, executions wait while one changes it, and each change becomes a revision with a lockfile ([Conda provisioning](specs/conda-provisioning.md), CP-4, CP-11, CP-12, CP-16, CP-18). The sandbox's side is `provisioning.py`, beside the executor; the worker's is `revisions.py`.

- **Wrappers.** The executor writes a wrapper for each of `pip`, `pip3`, `pip3.X`, `uv`, `conda`, `mamba` and `micromamba` that is on `PATH`, and puts the wrappers first on `PATH` for commands and kernels. It does so when it starts and again before each attempt, so a manager installed meanwhile gets one and a manager that went loses its own: `command -v` still tells whether a manager is there. `CONDA_EXE` and `MAMBA_EXE` name the wrappers unless they are set, since IPython's `%conda`, `%mamba` and `%micromamba` run what they name.
  - The wrappers are in `bin` of a directory laid out like the environment's prefix, in the executor's state directory (`<project root>/.executor/provisioning/prefix`). Each of the prefix's other entries is a link to the prefix's own. `bin` also holds a link to each of the prefix's programs but the package managers and the Pythons, which have stand-ins that run the prefix's own; a link whose target is gone goes, and a program a package command installs gets its link when the command ends. So what scripts look for beside a manager or its Python is there: `. "$(dirname "$(command -v conda)")/../etc/profile.d/conda.sh"`, `"$(dirname "$(command -v pip)")/python"` and `"$(dirname "$(command -v python)")/jupyter"`.
  - The Pythons stay stand-ins, short shell scripts: a Python started by a link would take the link's directory for its own, and record it as `sys.executable` in what it installs. So `command -v python` names a script, which `readlink -f` resolves to itself, and `$(dirname "$(dirname "$(command -v python)")")` names the directory around the wrappers, not the prefix: its `bin` is the wrappers', and a `--prefix` install there would put programs beside them. `$CONDA_PREFIX`, or `python -c 'import sys; print(sys.prefix)'`, names the prefix.
- **The hook.** A `sitecustomize.py` first on `PYTHONPATH` sees the environment's Python start with `-m pip`, `-m uv` or `-m conda`, as `python -m pip` and IPython's `%pip` and `%uv` do. That process then stands in for a wrapper: it runs the same command line as its child and ends as the child did. It never runs the module itself, since `python -m uv` replaces its process with the `uv` program. The environment's own `sitecustomize`, if any, still runs. Each Python start pays about 0.4 ms for the hook.
- **What takes a turn.** A command that may change the environment: one with an argument `install` or `uninstall` for pip; `pip` and one of `install`, `uninstall` or `sync` for uv; `install`, `update`, `upgrade`, `remove` or `uninstall` for conda, mamba and micromamba. An option's value that happens to be one of these words costs a turn, never a missed change. Any other command (`pip list`, `pip --version`, `uv sync` of a project's own `.venv`, `conda info`) runs at once, without the lock, for about 0.2 ms more than without the wrapper, and so does a dry run (`--dry-run`), which only reports what it would change, as the provisioning tool's resolve step does.
- **Turns.** A turn holds an exclusive lock (`flock`) on the state directory's `lock`. A command that finds it held prints `sandbox-science: waiting for a package command to finish in this environment: pip install sympy (pid 812, for 4 s)` on stderr and waits; waiters go in the order they came, as far as the kernel's file locks keep it. A command started inside a turn, such as `python -m pip` run by pip's build isolation, runs within that turn instead of waiting for itself. A turn costs some 40 ms besides the command.
  - The wrapper runs the real command as its child, with the same arguments, standard streams, signal mask and signal dispositions, and exits with its exit code, or by the signal that ended it, SIGKILL included.
  - It passes on the signals it gets (hangup, interrupt, quit, terminate, the user signals, alarm and window size). Off a terminal, the command has a process group of its own, so a signal sent to the wrapper's group, as a kernel interrupt is (`killpg`), reaches the command once, from the wrapper. On a terminal, the command stays in the foreground group, to read from the terminal, and the wrapper does not pass on what the kernel sent to the whole group, as a terminal does, which reached the command already.
  - When the executor stops a shell call (a cancellation, its time limit), it sends SIGTERM to each of the call's processes but a command whose wrapper is among them, so the command gets one SIGTERM, from its wrapper, and its clean-up (conda's rollback) is not cut short by a second. The 2 s before SIGKILL count for all of the call's processes, not only its shell, which may end at once and leave the others; a package command still in its turn gets 10 s.
  - The command dies with its wrapper (`PR_SET_PDEATHSIG`): a wrapper killed with SIGKILL, as `subprocess.run` kills its child on a timeout or an interrupt, leaves no command running outside its turn. What the command started, such as pip's build backend or conda's post-link script, carries the turn's mark (`SANDBOX_SCIENCE_PACKAGE_LOCK`): the next turn, or the executor's next look, ends what a killed wrapper's turn left running, and a turn that ends normally gives what its command left 2 s, then ends it. The lock's descriptor stays with the wrapper, since a process the command left running in the background would otherwise hold the lock for as long as it ran.
- **Executions wait while packages link** (CP-12). Before an attempt starts, the executor waits while a turn is held: the shell call or cell stays `queued`, and can be cancelled. The wait does not count against the attempt's time limit, which starts when it runs. The wait ends at the latest limit among the attempts running beside it, one of which runs the package command, or at the attempt's own limit when none runs; an attempt still waiting then ends `timed_out` without running, and its error names the command it waited for. The worker's watchdog and the harness count the limit from the attempt's start too; the harness follows a call that has not started for at most its limit plus `result_grace` (300 s). Attempts already running are not held up.
- **Revisions.** A turn ends with a record in the state directory's journal: the command, the mark of the call or kernel that ran it (`SANDBOX_SCIENCE_OWNER`), when it got its turn and ended, its exit status, and the packages' fingerprint before and after, with a lockfile when they changed. When an attempt starts and when it ends, the executor reads the journal and the packages under a shared lock, and sends the worker a `revision` event for each change, in order, before any event that reports its fingerprint.
  - The records of one attempt's commands, one after another, make one managed revision, set against that attempt, with its last 8 commands and the number of those before (a loop of 70 `pip install` makes one revision).
  - A change that no record accounts for is unmanaged (CP-4), set against the attempt after which it was seen; at an attempt's start, against none. Research code running `/opt/sandbox-science/bin/pip` by its full path makes one, and so does a change a command finds before it runs.
  - A record leaves the journal once the worker has its event, so the next look reports the records of an attempt cancelled while it looked. A look reads at most 256 records, the oldest first, and an attempt's start or end looks up to 8 times; records beyond wait for the next attempt.
  - A result's `overlapping_change` says that the revision changed while the attempt ran, or that a package command was still running when it ended. While a turn is held, an attempt that ends reports the revision as it was before that turn.
  - A command line is kept as the record has it, credentials replaced by `***`: the user information of URLs (`--index-url=https://***@private.example/simple`), which runs to the `@host` after a password with a `/`, `?` or `#` in it; anaconda.org's token (`/t/***/`) and the token that Cloudsmith's and Gemfury's index URLs take as their first path segment; and the values of URL parameters and options that name a token, key, secret or password. Control characters become `?`; at most 32 arguments of 512 characters and 4,096 in all are kept, and a note for any beyond. The worker bounds and redacts it again. What runs is never changed.
  - The executor reads records and package metadata as `op_read` reads files: regular files only, without following a symlink or waiting for a FIFO.
- **Lockfiles** (CP-18) are JSON (`Lockfile` in `packages/contracts`):
  - each Conda package, from `conda-meta`, by name, version, build, channel, subdir, file name, SHA-256, MD5 and license. Channels are named, never addressed: `https://conda.anaconda.org/conda-forge` and the package cache's `<cache>/conda/conda-forge` ([URL layout](PACKAGE-CACHE.md#url-layout)) are both `conda-forge`. Any other channel keeps its URL, laid out like the cache or not, without user information, an anaconda.org token, query or fragment, and with its host in ASCII: a look-alike host shows as the `xn--` name it is;
  - each distribution pip or uv installed, from `dist-info` and `egg-info`, by name, version, installer and place (the prefix or the user's site-packages); for a direct-URL install also its URL, cleaned the same way, and its SHA-256 where the installer recorded it. A file that came through the cache is named by its files.pythonhosted.org URL. Distributions a Conda package installed are left out, since its Conda entry stands for them;
  - `skipped`, the records left out because their name, version or build cannot be held.
  - Every field has a pattern: printable ASCII, without the spaces, line breaks or path separators a value could use to pass for another.
  - The executor names conda.anaconda.org's channels; the worker names the cache's, from its `package_cache` setting, whatever the executor wrote. Hosts compare in one spelling: lower case, without a trailing dot, an IP address in its one form (`167772165` and `0xa.0.0.5` are `10.0.0.5`). It refuses a lockfile that fails a pattern, holds a URL that does not parse, or names the cache's host in any other way, and, when the cache's URL has a port, one that holds its `host:port` anywhere.
- **Storage.** The worker checks, names and hashes a lockfile in a thread, never on its event loop, and stores it in a store of its own (`<state_dir>/lockfiles`) by the SHA-256 of its JSON, up to 8 MiB.
  - Its shape comes first: known keys only, at most 20,000 entries in each section, each an object of known keys. Only then are values checked, an entry at a time, so that a hostile lockfile costs little memory to refuse and holds the interpreter (CPython's GIL) only briefly at a time. A failure is logged by the entry, its count of errors and the first. Canonical JSON is assembled one bounded entry at a time, enforcing the exact 8 MiB byte cap including framing before appending each fragment; unchanged lockfiles retain their existing JSON bytes and SHA-256.
  - The executor sends a lockfile with each attempt's last change. The worker keeps one for each attempt and checks at most 4 for each execution, those it asks for when the execution starts and ends included. A revision left without one gets the current lockfile asked for, in the background (`lockfile`), while it is current; revision 0 gets its own when the first execution starts.
  - Each environment keeps its newest 500 revisions, and lockfiles for its newest 50 in 64 MiB at most. A lockfile no revision names is deleted, and a worker deletes those a crash left when it starts.
  - Deleting an environment, or the worker giving one up because its sandbox is gone or came back as another, deletes its revisions and their lockfiles; and when the worker creates an environment, it forgets the revisions recorded under its ID before (D78): a sandbox made by hand, or an earlier environment of the ID, had them. The store thus holds at most an environment's share for each environment the worker keeps. There is no quota across environments: one would let an environment's executor push out, or shut out, another project's lockfiles.
- **On babbage.** Checked in OpenShell VM sandboxes with the real pip and micromamba through the package cache in [lab 17](../.agents/docs/agent-reports/babbage-openshell-lab-17-2026-10-11.md).

What it does not do:
- **Bypasses.** A manager run by its full path, from a `PATH` without the wrappers, by a Python started with `-I` or `-E` (which ignore `PYTHONPATH`), or as the `conda` shell function of a sourced `conda.sh` (which points `CONDA_EXE` at the real binary), takes no turn. Its change shows as unmanaged after the attempt. Only the prefix's own Python is hooked: a venv's Python changes its venv, not the environment.
- **Attribution.** With attempts running side by side, an unmanaged change counts against the first attempt to see it. A record names the attempt from the mark of its call or kernel, which research code can copy, and research code can write records itself. The lock serializes cooperating commands within one sandbox; it is no boundary, and the records are as trustworthy as the sandbox. The worker bounds what it accepts: 64 revisions an execution, past which the state it leaves is one revision of unknown cause, and lockfiles that validate.
- **Kernel revisions** (CP-12). [Kernel start tracking](KERNEL-REVISIONS.md) records each observed birth under the managed package lock, retains exact start pins through worker restart and discloses stale kernels in ordinary tool results and the retained GUI transcript. Explicit scoped status starts no research command or kernel; the separate existing-connection observer also avoids waking, reconnecting or refreshing idle activity, with bounded client transport and read-only birth/generation mapping. The workspace shows them in its [kernels panel](WORKSPACE-KERNELS.md). Checked on OpenShell in [Lab25](../.agents/docs/agent-reports/babbage-openshell-lab-25-2026-10-12.md) and [Lab26](../.agents/docs/agent-reports/babbage-openshell-lab-26-2026-10-12.md). Durable cross-session agent notification is not built.
- **Kernel births.** The worker records each kernel's original birth (managed VM, daemon incarnation, birth ID and raw generation), from which observations report its start revision. No route reports the birth itself; the harness's [kernel check](KERNEL-REVISIONS.md#kernel-check-before-each-turn) reads the ordinary observation route.
- **Not built.** Rebuilding an environment from a lockfile (W3). Keeping every lockfile that a recorded result's lineage names, whatever the caps, once results record their lineage (the user's decision of 2026-10-11). The provisioning tool is the next section's.

## Provisioning operations

`Provisioner` is the operation coordinator: submission, queue order, durable state,
waiters, cancellation, startup classification and final task drain stay together.
`ProvisionStages` executes the requested work; `ProvisionPermissions` handles
exact-file approval and withdrawal; `ProvisionReconciliation` classifies installer
results and recovery. They return explicit completion and install results and request
record updates through the coordinator. Permission decisions retain their identity
in the operation record. A terminal operation releases its
queue turn before its final observation finishes, but keeps task and store ownership
until the append drains. If saving the terminal record fails, the operation remains
owned beyond normal retention so a later environment-removal request can retry the
write ([ownership contract](specs/provisioning-lifecycle.md)).

An agent asks for a capability or for packages, and the worker decides, installs in the environment's turn, records and probes, telling the agent what happened ([Conda provisioning](specs/conda-provisioning.md), CP-1 to CP-25). The code is `provisioner.py`, with `resolution.py` (commands, parsing and decisions), `permissions.py` (permission requests) and `catalog.py`; the harness's tools are `provision` and `provision_status` (`packages/orchestrator`, `provision.py`), the `provisioning` tool group a run loads when it needs it ([tool groups](specs/tools.md#tool-groups)). Checked on OpenShell, with real micromamba and pip, the policy middleware and the package cache, in [lab 18](../.agents/docs/agent-reports/babbage-openshell-lab-18-2026-10-12.md).

- **Which environments.** The worker provisions the environments it created ([environments](#environments)), under their stored policy revision. Their capabilities list the `provisioning` feature, and the harness then offers the tools. An environment of a sandbox made by hand is `unsupported`.
- **The request** (`ProvisionRequest`) names the target environment (the session's, unless the agent names another of the project's), the purpose, and either a capability of the catalog or package specs: Conda specs, or pip specs only with the reason conda-forge lacks them (CP-15), and system packages, which are always refused. Conda and pip specs come in separate requests, the Conda ones first: pip then resolves against the Conda packages as installed, and brings its own copy of one only where a version constraint demands it, never as an unseen dependency of a package installed beside them. A pip name that a Conda package installed counts as installed. A spec is a channel, a name and a version constraint, or a PEP 508 requirement without a URL or markers: nothing that a package manager could read as an option, a file or a URL, and nothing ending like a package file (`.conda`, `.whl`, `.tar.gz` and the like). Operation IDs are kept per project, as for executions. An environment of another project is `not_found`, whatever the token, so that an agent naming one learns nothing of it.
- **The catalog** (`capabilities.toml`, CP-3) maps each capability to conda-forge specs and probes: a command run as an execution, which passes only on its expected output. It ships with the worker and is reviewed like code; only the platform extends it for now (open question 6). Each operation records its version and the file's SHA-256. Run on babbage outside any sandbox, in a conda-forge environment with SageMath 10.9, PARI 2.17.3, GAP 4.15.1 and fpylll 0.6.4, the probes of gp, gap, sage, sympy, fpylll, networkx, numpy and pandoc pass; python-flint's also passed in the later sandbox [Lab18](../.agents/docs/agent-reports/babbage-openshell-lab-18-2026-10-12.md).
- **One at a time.** Operations on an environment run in the order they were requested, each waiting its turn in `queued`, with its place in the queue (CP-11). An operation waiting for permission keeps its turn, so the ones behind it wait too; cancelling it lets them go. An environment has at most 32 operations that have not finished; more are `unavailable` until some end. Operations on different environments are independent. Shell installs still take the sandbox's own turn (CP-4); the install step takes it too.
- **The steps** are ordinary executions in the operation's context, with operation IDs of the worker's own (`prv-<hex>.<step>`, which clients may not use) and `origin` naming the operation, so the harness can read and cancel each like any other:
  1. **Check** (a capability): if its probes passed at the current revision, the operation ends `already_satisfied`, citing those records; otherwise the probes run now, and pass or not (CP-2).
  2. **Refusals before any dry run**: system packages (`base_image_change_required`, CP-5), before the check too; a channel the policy does not list, or an ecosystem whose index reads it denies (CP-6, CP-F4).
  3. **Resolve** (CP-7): `micromamba install --dry-run --json`, or `pip install --dry-run --only-binary :all: --report -`, in the sandbox, through the package cache, under the environment's policy. pip takes wheels only, whose metadata the index serves, so no source distribution is built, which would run its code; a package with no wheel cannot be installed through the tool. A dry run (`install --dry-run`, as its first words) takes no turn. The worker reads the files to link, each with channel (named as lockfiles name it, never by the cache's address), subdir, file name, version, build, SHA-256 and declared license, and its path at the cache, in a thread, at most 2,000 files. Names and paths must agree, since the permission request grants the paths while people read the names: a Conda file at the cache is `/conda/<channel>/<subdir>/<name>-<version>-<build>.conda` (or `.tar.bz2`), and a wheel is `/pypi/files/<project>/<sha256>/…` with its own project and SHA-256; anything else fails the resolve. Nothing to install ends `already_satisfied` with a version check of each requested package, or `failed` at `probe` when a check does not pass or a capability's probes fail.
  4. **Decide** (CP-6, CP-9): each file's path at the cache is classified and evaluated with the policy library, as the policy middleware will decide its download; a path that is not the package file its record names is denied. A package declaring the GNU Affero GPL is refused, naming the package and its license, unless the policy's `packages.agpl_exceptions` names it (open question 5). A file the policy denies is refused with the reason.
  5. **Permission** (CP-8): when the policy escalates any file, the worker records one permission request for the whole resolved set in the policy middleware's event store, and waits in `awaiting_permission`. The operator reviews it with `sandbox-science-policy-middleware pending --request N`, which shows what the agent asked for and why, and every file, and answers it like any other (D76): `approve --request N`. The middleware then lets exactly those files download to the environment's sandbox under that policy revision; anything else escalated is still refused. A denial, or no answer within the escalation timeout (counted by the worker, whether or not it can read the store), ends the operation `denied`, and nothing has downloaded. However an operation ends, the worker then withdraws its request: a denial marked `withdrawn`, built from the request's key, after which nothing grants its files again (a late approval neither, which the command line refuses). A withdrawal that fails is owed: the next operation to end tries it again, and a starting worker withdraws every open request of the operations it knows, those a crash or a stop left before the operation noted its request included. In any case the request names its own deadline (`valid_until`: the wait, the install's time limit and 30 minutes), after which it grants nothing. A grant therefore lasts until its operation ends, the approval expires or that deadline passes, whichever comes first.
  6. **Install** (CP-10, CP-14): `micromamba install` with the request's specs, pinned to exactly the decided files, or `pip install --require-hashes --no-deps --only-binary :all:` with exactly the resolved distributions, in the environment's turn, under the policy's wall time (its `resources.wall_time`, under the pool's cap; one hour when it names none; at most a day). The pins are `channel/subdir::name==version=build`, one for each decided file, in `MAMBA_PINNED_PACKAGES`: micromamba 2.10, the images' (ARG `MICROMAMBA_VERSION`), reads them there as `pinned_packages`, so the solve links those versions and builds, and the environment's history records the request's specs, not the pins. A pin holds a package to its name, version and build, not to its channel, so the channel each package came from is checked after the install. Checked offline with mamba 2.9, over HTTP in the cache's layout: the worker's own command installed the pinned builds, real dry-run output passed the strict parser, and a pinned build the index no longer offers failed the solve, at `resolve`, with nothing changed. The change is a managed revision whose `operation` names the operation. A file beyond the decided set (another version, build or channel) is still refused at its download if the policy escalates it, noted in the result if the policy allows it, and, if it declares the AGPL, ends the operation `needs_recovery` (`agpl_license`).
  7. **Probe** (CP-21 to CP-24): a capability's probes, or for packages a version check of each in the new revision's lockfile, recorded as `import_check`. Results belong to the revision they ran at (`probes` in its history entry). A probe that fails leaves the revision standing (CP-23).
- **Records** (CP-16, CP-17): the operation (`ProvisionOperation`) keeps the request, the catalog revision, the revision when it was requested and those before and after its install, the policy revision, each resolved file with the policy's action and rule, the permission request, the package changes (from the two lockfiles), the probes, its executions, timings, and, short of completion, the stage where it stopped (`queue`, `check`, `resolve`, `permission`, `download`, `link`, `post-link` or `probe`), a reason, the error and what to do next. A revision is the operation's only when its install's own package commands made it (managed): a change seen only after a step, or made by another execution meanwhile, is no operation's. A probe that ran at no revision the worker could tell has none. The tool's result reports from these records (CP-25).
- **Installer observations.** [Original step records](INSTALLER-ARTIFACTS.md) retain accepted execution/attempt identities, nullable self-reported installer versions and bounded sanitized partial JSON artifacts through existing project-scoped artifact reads. Legacy or unavailable observations stay unknown. These are neither complete raw logs nor executable attestation; retention failure never authorizes repeating an installer.
- **Provisioning observations.** The worker attempts three bounded [event kinds](PROVISION-EVENTS.md): requested, awaiting permission and finished. Their separate event-store writes may be absent or acknowledgment-unknown and confer no approval authority; canonical operation records remain authoritative. Terminal queue turns release before late event writes while actual append tasks stay owned through cleanup. Checked on OpenShell in [Lab35](../.agents/docs/agent-reports/babbage-openshell-lab-35-2026-10-13.md), which had no permission wait.
- **Named Conda updates** (bounded CP-20): the main agent's `provision` tool and the API accept explicit `action="upgrade"` for named targets in the current retained Conda lockfile. An omitted action means install. Update solving and decided-build pins reuse the original policy, permission, AGPL, queue, revision, recovery and observation paths. See [provisioning upgrades](PROVISIONING-UPGRADES.md); checked on OpenShell in [Lab36](../.agents/docs/agent-reports/babbage-openshell-lab-36-2026-10-14.md). There is no upgrade-all, pip or capability upgrade, uninstall or restoration.

Unsupported copied provisioning actions are refused before store or fence access, encoding or replay; validation never silently selects an install path.
- **Failures** (CP-13, in part): a failed install with a proved unchanged revision ends `failed`. A changed or uncertain install ends `needs_recovery`, preserving the earliest owner and last known good revision/lockfile. Matching package lists are not restoration proof. The [sticky recovery admission fence](RECOVERY-FENCE.md) persists and acknowledges an exact install hold before dispatch, then refuses new ordinary executions, provisioning and kernel restart after recovery is required. Already running calls/kernels, status, cancellation and files remain available. Ordinary work waiting behind a live install is rechecked at actual launch, and only exact registered internal steps can use that install's exemption. Failed hold persistence or synchronization prevents installation. Unknown effects, worker restart, stale ownership and malformed retained state never silently reopen admission. Checked on OpenShell in [Lab21](../.agents/docs/agent-reports/babbage-openshell-lab-21-2026-10-12.md). Restoring packages and an operator clear command are not built; `Restorer` is the seam for them, not an enabled capability.
- **Restarts.** Before readiness, canonical recovery/unfinished-operation state closes admission, all unfinished operations are classified, and the final guest gate is synchronized. Legacy live daemons without the gate refuse new protected work while keeping healthy kernels and status/file access; prior legacy waiters are not claimed fenced. Operations do not survive a worker restart: a stopping worker ends those still running (`worker_restarted`), and a starting one ends any a crash left, withdrawing their permission requests. Each ends `failed`, or `needs_recovery` if its install had started and nobody saw it end: it may have changed the packages, and nothing looked.
- **Trust.** The dry runs run in the sandbox, whose code can forge their output. The decision is the worker's forecast of the middleware's, made with the same library and checked against it in the tests; the middleware's decision on each download is what holds, and the grant is for exact paths at the cache, to one sandbox and policy revision, while the operation lasts. A forged dry run can only ask for other files, which the request lists by path for the operator to see; names that disagree with their paths fail the resolve. The AGPL check reads the licenses packages declare; it keeps honest installs within the licensing policy, not a hostile sandbox.

Still open: restoring a revision and clearing recovery state (CP-13 and CP-20's return), policy disk-limit enforcement (CP-14), uninstalling through the tool, pip upgrades, GUI operator permission answers and broader effect controls (CP-26), source-only PyPI distributions, local test channels for CP-F5/CP-F6, and catalog extension by skill packs or project profiles. The read-only views of packages, history and lockfile differences are the [observation routes](#worker-api); bounded installer observations and the three provisioning event kinds are built, as above.

## PDFs

A `PdfRequest` runs one operation of the [PDF sources spec](specs/pdf-sources.md): `info`, `pages`, `search` or `render`; or `draw` (protocol 7), which makes a recorded figure a PNG for `view_image` ([figures](specs/figures.md#view_image-as-built), FG-35).
- **Where it runs.** The executor runs the PDF helper (`pdfhelper.py`) as a process of its own, with its own interpreter, through the same path as a shell call's argv. Time limits, output limits, cancellation and leftover-process cleanup therefore apply as they do to shell calls. PDFs are untrusted, and nothing parses them outside the sandbox.
- **The helper.** The OpenShell backend uploads it beside the executor. It needs only the standard library and pdf_oxide (D59).
- **Results.** The result's stdout is the helper's JSON. On an error the exit code is 3, and stdout holds `{"error": {"kind", "message"}}`.
- **Renders.** A render writes its PNG into the session workspace, so it appears in `written_files` and can be published like any output.
- **Drawings.** `draw` takes a file of the session workspace or the shared area: a PDF's page, with an optional region, drawn with pdf_oxide at the dots per inch that make its longer side 1,600 pixels (at most 300 dpi); an SVG, through `rsvg-convert` (librsvg) or cairosvg; or a PNG or JPEG scaled down with Pillow. It writes no file: its JSON holds the PNG in base64, at most 4 MiB, beside the source's SHA-256, which the harness checks against the revision it pinned. A renderer the environment lacks makes it `unsupported`, naming it; these are runtime packages (tier 3), imported only when present. It needs the `pdf` feature only for a PDF.
- **The feature.** The executor offers the `pdf` feature only when its interpreter can import pdf_oxide. Without it, a `PdfRequest` fails as `unsupported`. The harness offers its PDF tools (`pdf_info`, `pdf_pages`, `pdf_search`, `pdf_render`) only for an environment with the feature.

## Bounded artifact capture

`POST /v1/artifacts` requires executor `artifact_capture_protocol=1`; ordinary file
reads retain their existing protocol. Internal `capture_read` carries a fresh
`cap-` ID, scoped path/session, exact offset/range/byte cap, hash flag and remaining
budget. `capture_cancel` addresses only that owned helper. Both successful protocol
replies carry the exact ID and explicit `cleaned: true` only after actual cleanup
or a no-helper pre-admission refusal. Capture-specific failure data is bounded;
generic executor errors confer no cleanup proof. Active duplicate IDs cannot claim
cleanup. Recent cancellation tombstones are bounded and IDs are never retry tokens.

The fixed sandbox Python `-I -S` helper streams the initial hash under a preflight
and growth byte cap, reads only regular nofollow sources, retains at most 8 MiB and
checks its opened file identity. Publication verifies all range stamps/sizes and
the final copied-byte hash. No rich code/import/renderer or researcher environment
is loaded. Source paths remain mutable; this is exact retained content, not proof
of writer closure, a producer, an atomic path snapshot or complete output inventory.

Four FULL-durable publication leases globally, two per environment, reserve before
dispatch; two actual helpers per executor have no queue. The default 30-second
operation budget includes waits and host blob work. It is distinct from the one-second
cleanup-ACK attempt and actual TERM/KILL/drain lifetime. Unkillable filesystem waits
retain guest ownership/capacity. Host threads remain owned before FD close/reuse.
Temporary helpers cancel on daemon bridge detach; research jobs/kernels retain their
existing survival semantics. Environment release and worker shutdown drain host work.

Unknown cleanup persists a bounded held lease across restart. Exact same-incarnation
ACK may reconcile a host-drained hold: when an executor connects, and again on the
running executor whenever a publication finds admission full, so that an ACK that missed
its deadline does not hold admission until the bridge reconnects. Confirmed original-VM
deletion or the existing verified recycle fence can mark matching guest ownership clean.
Neither a logical environment deletion, observed replacement, blank legacy binding nor a
new incarnation is proof. Active host leases remain counted until their actual work ends.

One worker runs for each state directory: `serve` holds an exclusive lock on
`worker.lock` there (decision 9), and a second worker on the same directory refuses to
start. So at startup no lease's host work can still run: a lease left `active` that was
never dispatched, or whose VM is proven gone, goes, and one that was dispatched becomes
`held` until its executor confirms the cleanup. A running worker settles an `active`
lease of its own the same way once its publication has ended, when the store failed to
record its completion: the next publication that finds admission full does it, before it
asks the executors. Capture never triggers a VM recycle. Each lease records when it was
reserved, and the worker logs `event: scarce_slot_held` with `kind: capture_lease`
every minute while it holds any, with the age of the oldest stale one (`held`, or older
than ten minutes), for the operator's alert
([held reservations](ARTIFACTS.md#held-reservations)). A lease whose sandbox the
operator knows cleaned up or is gone, but whose executor will never say so, is cleared
with the worker stopped:

```bash
sandbox-science-worker captures --settings worker.toml                 # list the leases
sandbox-science-worker captures --settings worker.toml --clear pub-...  # forget one
```

The listing gives each lease's phase, helper, executor, sandbox and how long it has held
admission, since when. The command takes the same lock, so it refuses while a worker runs. Run it as the worker's user, on a state directory that has a store (it refuses one without, and brings an older store to this worker's version, as `serve` does). `--clear` prints the lease it forgets, logs a warning and records it in `capture_clears`; clearing a lease that is already gone succeeds. Never delete `worker.lock`: the lock is on its inode, so a second worker could lock a new file. Keep the state directory on a local file system, where `flock` holds between processes (not NFS). See [capture limits and recovery](ARTIFACTS.md#bounded-worker-capture-prerequisite)
for exact bounds and client-disconnect semantics. Checked on OpenShell in
[Lab22](../.agents/docs/agent-reports/babbage-openshell-lab-22-2026-10-12.md); lost
transport, blocked host work and corrupt state are covered by local tests only.

## Offline capture replica retention

An authenticated control service with `artifact_retention = true` in its `[[clients]]`
entry may acknowledge that it durably retained an exact worker snapshot and matching
control revision. The pool token has this permission; ordinary clients default to
false. Every original metadata field must match. The worker retains the complete ACK
and timestamp: identical retry succeeds, changed reuse of its ID conflicts. This ACK
is separate from capture-helper cleanup and does not itself delete bytes.

With the worker stopped, the operator may inspect or apply a bounded page:

```bash
sandbox-science-worker artifact-retention --settings worker.toml --limit 10
sandbox-science-worker artifact-retention --settings worker.toml --apply --limit 10
sandbox-science-worker artifact-retention --settings worker.toml --apply --after HASH
```

The default is dry-run; `--apply` releases eligible CAS replicas. The command holds
the same exclusive `StateLock` as `serve`, and refuses an active worker. `--limit`
is 1–100 distinct hashes (default 10); `next_after` names the next page's `--after`
cursor, or `none` at the end. Start again without `--after` for another full sweep.
Opening the store applies pending worker schema migrations, as `serve` does.

Every reference sharing a hash, including other projects, needs an exact ACK.
Installer-log references always pin their shared bytes. Invalid references pin their
hash; an unreadable, oversized or unclassifiable hash reference conservatively pins
all candidates. More than 1,000 references for one hash also retains it. The command
examines only hash-named blobs referenced by worker metadata. It preserves metadata,
workspaces, capture helpers, staging, orphan files and PVCs.

Release commits a FULL-synchronous intent before unlink, fsyncs the blob directory,
then records settlement. A crash leaves the same intent available to reconcile on
the next offline run. New identical captures may install the bytes again: every
release rechecks all current references and starts a new intent after a previously
settled release. Artifact metadata remains available; a missing content download
returns 404 and never recaptures a mutable source path. Direct library callers must
provide the same exclusive state lease. Online deletion still needs reader and
writer fences and is outside this command.

## Worker-local output observations

`contracts/output_observations.py` and `worker/output_observations.py` retain only
already-observed regular stat differences, regular observations and `not_seen_after`
omissions, independently of `Result.written_files`. Raw byte paths are tagged by root
before printable aliases. Each scan's added raw bookkeeping is capped at 256 entries
and 64 KiB; normalized reports at 64 entries/16 KiB. The legacy stat walk and its
pending directory lists remain unchanged; no complete mutation or hard I/O bound is
claimed. Links/special files are unavailable and absence is not a deletion.

The accepted request and exact original dispatch incarnation/known immutable VM pair
are pinned before send. Missing or corrupt derived bindings cannot suppress canonical
daemon recovery or borrow today's endpoint. Terminal detail/gap, final execution/events
and source acknowledgement share one FULL-synchronous transaction. Invalid sidecars,
detail quotas or damaged derived counters retain honest gaps without changing healthy
completion. Untrustworthy sequence state leaves an unsequenced invalid marker and makes
that scoped history unavailable; whole-store SQLite I/O failure remains a durability
failure. The trusted host receipt timestamp is separate from untrusted source-monotonic
scan intervals and execution end time.

Internal `Store.observation_page(OutputScope(...), after=..., target=..., stream_id=...)`
returns at most 32 records/64 KiB using clipped typed SQL projections. Sequences/floors
are local to project/session/environment, target pins support bounded replay and stream
identity detects resets. One fixed marker/binding follows each execution. Detail has
4,096-report/32 MiB global and 8 MiB project caps with at most 64 evictions per finish;
markers preserve quota/eviction gaps. The explicit feature baseline excludes old
terminal history; no startup backfill is attempted. Logical detail quotas do not bound
existing execution history, SQLite/WAL allocation or RSS. Original producer and observed
inputs remain unknown; accepted actor is informational.

There is no public journal route, capability, capture or automatic artifact or reviewer
consumer. Checked on OpenShell in
[Lab24](../.agents/docs/agent-reports/babbage-openshell-lab-24-2026-10-12.md); corruption,
quota and namespace races are covered by local tests only. See [the full boundary and
remaining prerequisites](ARTIFACTS.md#worker-local-terminal-observations).

## Executor protocol

The worker sends one JSON object per line; each carries an `id` and an `op`. The executor's operations (`Executor.handle` in `executor.py`) are:
- **Setup:** `hello`, `probe` (the [isolation probe](#isolation-tiers)), `configure` and `package_gate` (the [recovery fence](#provisioning-operations)'s admission state, acknowledged once earlier launches are admitted).
- **Executions:** `shell`, `job` ([background jobs](#background-jobs)), `cell`, `pdf` ([PDFs](#pdfs)), `cancel` and `job_status`. A `shell`, `job`, `cell` or `restart` with `write_area` is held to it ([a delegated run's processes](#a-delegated-runs-processes)); `hello` reports `confinement`. An executor of protocol 4 or more does both.
- **Kernels and sessions:** `restart`, `kernels` (a session's kernels), `close_session` and `usage` (CPU time below the executor, for [idle suspension](#idle-suspension)).
- **Files:** `read`, `write`, `write_range` (a file of the session in parts, for [child environments](#child-environments)), `list`, and `capture_read` and `capture_cancel` for [publication](#bounded-artifact-capture).
- **Packages:** `lockfile` (the packages' fingerprint and lockfile at that moment, after waiting up to 30 s for a package command).
- **Shared files' sync:** `shared`, `remove` and `move`.

The [sandbox daemon](#sandbox-daemon-and-recovery) adds `replay`, `latest`, `active` and `daemon_shutdown`, passes every other operation to its executor, and adds its `daemon_incarnation` and `daemon_push` (it pushes events) to the `hello` reply. An unknown operation is `invalid_request`.

- **Lines.** UTF-8 JSON, one object per line. The executor's lines stay under 16 MiB (`MAX_LINE`, the worker's limit too); its incoming request bound fits a base64-encoded 100 MiB file plus 64 KiB of metadata. The file-write HTTP route has that same bound; other routes retain the 16 MiB body limit. A daemon advertises `max_request_bytes` in its hello; a large write to an older daemon is refused before sending, with an instruction to recreate that environment. Writes over 8 MiB encoded have separate 120-second write and 240-second reply deadlines; ordinary requests retain their 30-second write and 120-second reply deadlines. An ordinary caller timing out while waiting behind a large frame fails as busy without closing the executor; only a timeout after writing begins can close it.
- **Replies.** Each request gets exactly one reply: `{"type": "reply", "id": …, "ok": true, …}`, or `ok: false` with `{"error": {"kind", "message"}}`. The `hello` reply says whether the executor became a subreaper (`subreaper`). A `read` with `"hash": false` leaves out the whole file's SHA-256, for publication's later ranges.
- **Configuration.** `configure` writes files into the executor's configuration directory (`<project root>/.executor/config`) or the home directory. It adds variables to the environment of every later shell command and kernel: its `env`, and for each file with a `variable`, that variable set to the file's path. It records what it wrote, keeps a file that changed since or that it did not write, and names each one it kept in its reply (`skipped`). The OpenShell backend sends the package clients' configuration this way, right after `hello`.
- **The shared files' sync** ([above](#shared-data-across-environments)). `shared` lists the regular files below `shared/`, each with its change time (the later of its modification and status-change times, so that a process that sets a modification time back still changes the stamp), size, inode and executable bit; hashes the files asked for, within a size limit per file and a budget per scan, giving a digest only for a file still as scanned; and writes the worker's mark when given one and reports it. `remove` deletes a file in `shared/` only if its SHA-256 is the one expected, then the directories it leaves empty. `move` gives a file a free name in `shared/`, keeping its inode. A `write` may set a file's executable bit, and reports the stamp the written file has; a write that names the expected SHA-256 swaps the new file in at once (`renameat2` with `RENAME_EXCHANGE`) and swaps it back if the old one changed after its check. With `if_unused`, a `write` or `remove` leaves alone a file another process is writing and replies `busy`. Errors on the file itself come back as `invalid_request` or `policy_denied`; a full disk or an exhausted executor (no file descriptors or memory) as `unavailable`.
- **Events.** `shell` and `cell` reply when they are accepted, then send events: `{"type": "event", "execution": …, "event": "state" | "stream" | "output" | "revision" | "end", …}`. The `end` event carries the terminal state and the result fields of `Result`.
- **Packages.** The `running` state event carries the packages' fingerprint as the attempt starts (`environment`), and the `end` event's result their fingerprint as it ends and whether a package command was still running (`environment_changing`). A `revision` event, sent before either of those shows its change, carries a fingerprint, `managed`, the execution that caused the change (`cause`), the package commands (`commands`, the last 8, and `omitted_commands`) and the lockfile ([package commands](#package-commands)).
- **Hygiene.** The executor keeps the protocol on its own file descriptor and sends anything else that writes to stdout to stderr. Where the sandbox allows it, the executor is not dumpable, so research code cannot open that descriptor through `/proc` (not under OpenShell v0.1.3 to v0.1.14; see "Running under OpenShell").
- **Shutdown.** A stdio executor stops its commands and kernels on stdin EOF. A daemon bridge instead detaches on EOF; environment deletion or idle suspension requests explicit `daemon_shutdown`, which reaps commands and kernels before acknowledging. Cancellation has its own 30-second deadline; a daemon that cannot confirm it is shut down and affected outcomes become `lost`. A new daemon reaps marked processes belonging to its endpoint's old incarnation, checking process start times against PID reuse. Research code that deliberately disguises its process ownership remains within the sandbox and outside the process hygiene guarantee above.

### Persistent research prefix continuity

Trusted Kubernetes profiles default `require_workspace_prefix` to true. The strict
boolean is pinned with sandbox ownership on initial allocation; later deployment
settings do not change an existing allocation. Explicit false is an escape for old
or custom images outside this guarantee; non-Kubernetes and migrated allocations
retain their prior behavior.

Required executors report prefix protocol 1, canonical path
`/sandbox/.sandbox-science-prefix`, a nonsecret `prefix-` identity stored inside
that real prefix, its current metadata fingerprint and a pending-journal boolean.
Marker creation is opt-in and follows fixed-layout validation; ordinary/local
executors never write a marker into the developer's Python prefix. Images never
ship a marker. In images of the B11 layout the prefix is a layer over the image's
read-only base environment; the layout check then requires the layer's marker to name
that base and the interpreter to run over it, and in a whole prefix seeded from an
earlier image it checks the frozen links ([images](IMAGES.md#the-environment-outside-the-workspace-b11)). The provisioning mirror under `.executor/provisioning/prefix` is a
collection of symlinks/wrappers, not retained package bytes.

Before the ready package gate is acknowledged, a replacement daemon must match
the retained identity and latest known revision, with no unconsumed package
journal, active turn or interrupted holder. Completed reported changes remove
their journal entries; surviving daemons preserve pending records and reconcile
through their ordinary event replay. No equality-based journal trimming occurs.
Missing, malformed or changed prefix evidence keeps a durable `workspace-prefix`
recovery hold and the last good revision; there is no automatic reinstall or
unmanaged revision masking package loss. A job environment's hold does not keep its
sandbox: it is disposable, and its job fails and releases it
([job environments](#job-environments)). A positive shell preflight distinguishes
a missing layout from an uncertain transport failure when the prefix Python cannot
start. Metadata fingerprints detect continuity, not every installed byte's integrity.

A rebuilt image under a retained workspace is a change of packages the worker
accounts for, not drift: the base it reports matches the fingerprint's second half,
and the layer's own half of the fingerprint is unchanged, or is one the executor's
report of the layer's move names (`layer_rebase`, its `before`), or that report says
the layer has moved onto the very base this start reports (its `base`)
([images](IMAGES.md#the-environment-outside-the-workspace-b11)). The last is the only
evidence a move can offer for a half the worker never recorded, which a seed that kept
no file times leaves behind, and the executor reports a move only while the layer's
own packages are as the move found them. Research code shares the sandbox and can
write the marker: the claim buys it a revision over the new base in place of a hold
for a change of its own packages, and no more — not the prefix identity, not a
revision undone, not what the lockfile then lists, and no other hold. The alternative
is a hold no rollback can clear. A report of a move onto another base than the start
runs over is no evidence at all, wherever it is read: the gate that attaches the
move's notes to the change takes the same base as the one that accounts for the
fingerprint, so a stale or forged report buys nothing where the prefix is not
required either. The worker counts one revision for it, whose notes
are the move's, and counts it once however many starts report the same move. Where such a start meets a `workspace-prefix` hold, the
revision is counted first and the hold ends against it, in one transaction, so the
restoration the executor must acknowledge names the packages there are. A move that
failed is logged with the path in the way and keeps a `workspace-prefix` hold of its
own: the move is unfinished, so the environment would otherwise report through its
lockfile and binding inventory a layer that is settled on this image's base when it
is not. Which records it holds depends on how far the move got — a failure at its
last step, writing the notes, has already written this image's records, and one
before any record is written leaves an older image's — but neither is accounted for
by a move the layer can report. The
layer is the workspace's to write, so the move clears what it can and holds for what
it cannot ([images](IMAGES.md#the-environment-outside-the-workspace-b11)). The hold
keeps the workspace, and the way out of it is to clear what the logged reason
names: the start that moves the layer then counts the revision and ends the hold
against it. Putting the image the layer is on back does not end a hold whose move
had already begun: the layer's marker says a move began, so the start under that
image moves the layer again and ends on the same path. Where the workspace prefix
is not required there is no continuity record to hold, and the warning is all the
worker says.

After the operator restores the original prefix, an explicit capabilities/files
reconnect can recheck even a surviving held daemon. Only exact original identity,
the held/current known revision and a clean journal clear the prefix-specific
hold, transactionally advancing the package gate. The executor revalidates those
facts before aligning its settled baseline and acknowledging ready. The exact
restored revision remains durably pending until the worker validates that ACK and
its post-alignment epoch, so worker loss cannot lose retry authority. Unrelated
provisioning recovery, unfinished operations and unknown-effects outcomes remain
held. An environment without any accepted original identity/revision cannot use
this restoration path. No revision, journal or operation is deleted to clear it.

### Sandbox daemon and recovery

The uploaded `daemon.py` uses only the standard library and runs inside the sandbox;
the trusted worker never runs research commands. Its bridge connects through
an isolated SSH process to a Linux abstract Unix socket, so no workspace socket path,
symlink, FIFO or stale PID file is followed. A private token in the worker's state
(`daemon-tokens/<environment>`, mode 0600) selects the endpoint and authenticates both
peers with fresh HMAC nonces. Bootstrap passes it on stdin, never in argv, environment
variables or across the Unix socket. Only one bridge may be active; a second is refused.
A new daemon binds its endpoint and then ends what a dead one left before it serves, so
that it takes no job it could mistake for a leftover; the bridge that started it waits up
to 15 seconds for that, while it runs.
Worker event callbacks are fenced to their current bridge. A `revision` event's waits
while its lockfile is checked; when its attempt was lost and started again meanwhile, it
leaves the next attempt's source cursor and its daemon's package epoch alone. Keep this
state directory with the worker's database when moving or restarting that worker.
Confirmed deleted, stopped or replaced sandboxes become `lost` and their stale endpoints
are forgotten.
A lost bridge starts a live recovery of its environment. Each attempt reattaches every
unfinished execution of the environment that no open bridge carries, including one
whose bridge was lost while the recovery ran. A failed attempt, such as a transient
gateway failure, is repeated after 0.2 s, doubling up to 30 s, until none is left.
The daemon pushes each execution's events to the active bridge as they come, marked
`pushed`, once that bridge has every earlier one, so it never sends an event ahead of a
gap. A new bridge gets pushes for an execution once a `replay` (up to 32 events a page,
which the worker asks for again while the daemon says there are `more`, up to 64 pages)
has brought it to the latest, or from the start for an execution it started itself.
A push never waits for the bridge: past 1 MiB unsent, the daemon stops pushing and a
replay brings the rest, so a bridge that stops reading cannot hold up job output or
deadlines. Every 2 s, the worker asks each bridge for its executions' `latest` event
numbers, one request for all, and replays those it is behind on; that catches an event
a push left out, such as one too large for its line or trimmed from the daemon's
history, which arrives with its gap marked. A pushed event ahead of what the worker
stored, after one the worker failed to store, starts that pass at once (at most every
0.1 s); a replayed one ahead loses its execution, since only a broken daemon sends it.
A daemon from before pushing says nothing of `daemon_push` in its `hello`, and the
worker replays its executions every 0.1 s, as it did then. An unexpected failure
while polling or recovering, such as one of the worker's database, is logged, and polling
or recovery goes on; the poller then waits longer, doubling up to 10 s, while it lasts. Startup tries five times, then refuses readiness
until remembered live daemons can be reconciled and unknown installers quiesced. Each
attempt that does not reach the daemon is logged as an error with the environment, the
attempt's number, the seconds waited and why, such as the executor's failure to open.
One unreachable live environment therefore delays availability for the pool, rather
than exposing an API while its control-created tasks may still be running.
Disabling daemon transport while remembered endpoints remain also refuses startup.
Explicitly release those environments or recycle their sandboxes through the daemon
transport first, so an old installer cannot continue beside a new stdio executor.

An authenticated new daemon incarnation in an existing OpenShell environment fences
the whole managed sandbox before replacement work can run. OpenShell may deny a peer's
`/proc/<pid>/environ` after the ancestor daemon dies, so owner-mark scans cannot prove
escaped children stopped. The worker persists recycle intent, refuses new submissions,
stops the same sandbox, confirms its unchanged identity and `Stopped` phase, then starts
it and waits for `Ready`. Stop/start preserves its writable disk, packages and policy
binding; attempts with unknown outcomes and kernel state are lost. Concurrent opens
share that lifecycle fence. The endpoint records the original sandbox name and immutable
ID; recycle intent copies that binding, and the lifecycle lock checks it again before
touching the VM. A concurrent delete/recreate cannot redirect cleanup to another healthy
sandbox. Its intent survives worker crashes and is cleared only after the lifecycle
fence completes or the original VM is independently confirmed stopped or absent;
intent alone never proves processes already died. Failure keeps replacement work refused.
An unmanaged static binding has no managed lifecycle hook: an operator must confirm
cleanup of its original sandbox and retire its obsolete worker recovery records before
replacement work resumes. Same-incarnation
worker or bridge reconnects do not stop the sandbox. Transport/authentication failures
alone do not establish incarnation loss and never initiate this recycle.
Legacy endpoints can learn their original binding on a same-incarnation reconnect.
If their incarnation changed before that binding was recorded, automatic replacement
refuses until an operator confirms cleanup of the original sandbox and removes its
obsolete worker recovery records; the current environment binding is insufficient proof.

The worker's store, `worker.sqlite3` in the state directory, has a version (SQLite's `user_version`, with its own `application_id`). Version 1 is the baseline, `baseline.sql`. Each later change is a step in `schema.py`'s `MIGRATIONS`, which the worker runs once, in one transaction that reads the version again, when it opens an older store. Version 2 adds checks to the capture leases, package gates, recovery marks and provisioning steps, so their values are checked when they are written and read as they are (decision 3). The tables are STRICT, so a value stored with the wrong type, such as a BLOB in a TEXT column, is refused like a value out of range. Version 3 refuses a NUL in their identifiers too, and adds `capture_clears`, the record of the leases an operator cleared. Version 4 adds `run_kernels`, the generations of delegated runs' own kernels (protocol 4). Version 10 adds `classification_receipts`, the first answer to each classification acceptance by project and operation ID. Version 12 adds `mcp_listing_reports`, the latest listing the agent runtime's client reported of each project's server (`POST /v1/mcp-listings`). Version 13 adds `job_attempt_dispatches`, each dispatch of a restartable job's attempt with the sandbox it went to, and version 14 whether the executor took it ([restarting a lost job](BACKGROUND-JOBS.md#restarting-a-lost-job)). Version 15 records when each capture lease was reserved (`reserved_at`; a lease from before has the time of the upgrade). A store holding a row a check refuses stays at its version, with a message that names the table and the row's key: repair or delete that row with the worker stopped. Before it opens a store to write, the worker checks it through a read-only connection and refuses, leaving every file as it was: an unversioned store from before version 1 (decision 6), a store in a newer version, one holding the executions of a removed feature, and a file that is not a worker store. `serve` prints the refusal as one line. To discard a refused state directory, release or recycle its sandboxes first, since it holds their daemons' endpoints.

An older state directory may still hold the tables and executions of delegated runs, a removed feature ([archive](../.agents/docs/archive/README.md)). The worker leaves those tables alone, and the store refuses to open a state directory with any execution whose `kernel_scope` is not `legacy`; the operator discards that state directory.

The daemon adds `source_seq` to each execution event. `replay` reads bounded pages after
a source cursor; `active` lists at most 128 accepted unfinished requests. Admission
reserves capacity before asynchronous dispatch. A definite refusal has a retained
terminal outcome, including when the reply connection is lost. Unknown control-created
requests are cancelled during startup. Known provisioning-origin requests are cancelled
and reaped before startup completes because their operation and grants do not survive
a worker restart; ordinary research jobs can continue.

The memory journal has a 64 MiB aggregate budget, a 2 MiB stream allowance per
execution, at most 128 active and 4,096 retained execution records. Running lifecycle
state and terminal snapshots are pinned separately from removable output chunks.
Rollover produces an explicit omitted-output stream marker and preserves the same
attempt; it does not rerun or lose a running job. Final output normally keeps the
caller's approved limit. Under aggregate pressure a terminal result may use a compact
snapshot (up to 64 KiB), with a recovery notice and truncation markers; full job logs
remain in the workspace. Old ended records can eventually be evicted. Recovery of a
worker-unacknowledged execution after that bounded retention reports `lost`, naming the
limitation. Daemon memory and kernels do not survive daemon or sandbox death.

Local tests cover restart, bridge loss, cancellation, refusal, journal rollover,
authentication, admission bursts and incarnation cleanup. Same-attempt restart, offline
completion and timeout, kernel continuity, whole logs and the managed VM fence after
daemon loss were checked on OpenShell in
[lab 20](../.agents/docs/agent-reports/babbage-openshell-lab-20-2026-10-12.md).

## Settings

The worker is deployed with the [policy middleware](POLICY-MIDDLEWARE.md) and the [package cache](PACKAGE-CACHE.md) as one [unit](UNIT.md): these settings go in the unit config's `[worker]` section, or in a file it names, and `sandbox-science-unit serve` runs the worker. `sandbox-science-worker serve --settings worker.toml` keeps working, as what the unit runs; starting it as a unit of its own is deprecated for one release.

```toml
listen = "127.0.0.1:8100"
token_file = "worker.token"          # the pool's own token: sandbox-science-worker token --out worker.token
state_dir = "state"
pool_id = "babbage"
max_artifact_size = 1073741824       # bytes a published artifact may have (the default, 1 GiB)
kernel_idle_timeout = 28800          # optional: stop kernels unused for 8 hours
shared_sync = true                   # keep each project's shared/ in step across its environments (D79)
job_restarts = true                  # default: start a lost job that asked for restart again; false refuses restart and ends waiting attempts
job_restarts_unisolated = false      # local backend only: allow restart for development, where a detached process can outlive its daemon

[openshell]
daemon = true                        # default: reconnect to a sandbox-lifetime executor
cli = "~/.local/opt/openshell-0.1.12/bin/openshell"
python = "/opt/sandbox-science/bin/python"   # default: the base images' interpreter, with ipykernel and jupyter_client; set it only for another image
project_root = "/sandbox/project"
executor_dir = "/sandbox/.sandbox-science"   # where the executor and its helpers are uploaded (the default)
isolation_tier = 3                   # required: the tier the driver gives (D43); the probe can lower it
node_kernel_releases = ["*-talos"]   # optional: the nodes' own kernel releases (fnmatch); a sandbox on one is tier 1 at most
sched_shim = true                    # validate and preload the sandbox's native scheduler shim
signal_shim = true                   # validate the signal shim a delegated run's processes preload (DA-20)
cc = "cc"                            # same-architecture Linux fallback compiler for older images
shim_dir = "/usr/local/lib/sandbox-science/shim"  # the worker's own prebuilt shims, used before cc
package_cache = "http://host.openshell.internal:8090"   # the package cache, as sandboxes reach it
env = {XDG_CONFIG_HOME = "~/.local/state/openshell-lab/config"}
sandboxes = {"env-1" = "research-1"}   # sandboxes made by hand

[openshell.environments]             # optional: the worker creates sandboxes (D73)
policy_store = "/var/lib/sandbox-science/middleware"   # the policy middleware's state_dir
targets = "targets.yaml"             # OpenShell targets for the compiler
ceiling = "pool-ceiling.yaml"        # the same pool ceiling the middleware applies
profiles = {minimal = "sandbox-science/minimal:<sha>", crypto-base = "sandbox-science/crypto-base:<sha>"}   # base profile -> image (IMAGES.md)
create_timeout = 600                 # seconds for a sandbox to become ready
creation_grace = 420                 # seconds before a creation with an unknown outcome may be found absent (at least 300)
creation_recheck = 30                # seconds between the two reads that confirm it absent, and between the worker's passes
label_environments = false           # label each sandbox sandbox-science.io/environment=<ID>; turn it on after the first create on a gateway has been seen to accept the key; the cluster's test instance is the place
event_store = "/var/lib/sandbox-science/middleware/events.db"   # optional: where provisioning writes its permission requests, withdrawals and provision.* records; this is the default
admission = true                     # admit hosts on demand (D69)
admin_hosts = ["10.0.0.2", "gateway.lab.internal"]   # the policy middleware's admin_hosts
owner_addresses = ["192.0.2.7", "2001:db8:5::/48"]     # the policy middleware's owner_addresses: the deployment's own public addresses
admission_interval = 3               # seconds between checks of each environment's drafts
max_admitted_hosts = 128             # hosts (and other ports) admitted on demand per environment
# suspend_after = 3600               # optional, off by default (D100): stop sandboxes idle for an hour (W3)
max_job_sandboxes = 2                # job sandboxes (D93) creating, preparing, running or collecting at once in the pool
job_retention = 259200               # seconds a failed job's stopped sandbox is kept (3 days)
job_retention_per_project = 2        # retained job sandboxes per project; one more releases the oldest
max_child_environments = 2           # child environments creating, preparing, ready or collecting at once in the pool
child_retention = 259200             # seconds a child environment whose hand-back was incomplete is kept stopped (3 days)
child_retention_per_project = 2      # retained child environments per project; one more releases the oldest
# default_child_profile = "standard" # the child profile a request that names none gets; without it, the only one

[openshell.environments.child_profiles.standard]   # optional: sizes a delegated run's own environment may have
description = "4 cores, 16 GiB memory"
isolation_tier = 3                   # 2 or 3 need a runtime class
node_selector = {"kubernetes.io/arch" = "amd64"}
runtime_class_name = "kata"
requests = {cpu_millicores = 2000, memory_mib = 8192, ephemeral_storage_mib = 16384}
limits = {cpu_millicores = 4000, memory_mib = 16384, ephemeral_storage_mib = 16384}
# schedule_timeout = 1800            # seconds to be ready, placement and preparation, at most 24 hours
# wall_time_max = 604800             # seconds kept for its run, at most 7 days (the default)

[openshell.environments.job_profiles.large]   # optional: sizes a job may ask for its own sandbox in (D93)
description = "12 cores, 32 GiB memory, up to 7 days"   # what the agent is told
node_selector = {"kubernetes.io/arch" = "amd64"}
runtime_class_name = "kata"          # required: kata or kata-* (D92)
requests = {cpu_millicores = 12000, memory_mib = 32768, ephemeral_storage_mib = 32768}
limits = {cpu_millicores = 12000, memory_mib = 32768, ephemeral_storage_mib = 32768}
# wall_time_max = 604800             # seconds, at most 7 days (the default)
# schedule_timeout = 1800            # seconds waiting for a node with room, at most 24 hours
# max_concurrent = 1                 # of this size across the pool
# stage_max_bytes = 2147483648       # inputs copied in (2 GiB)
# collect_max_bytes = 4294967296     # files copied back (4 GiB)

[[clients]]                          # optional: tokens limited to some projects (needs [openshell.environments])
name = "orchestrator-p1"
token_sha256 = "<64 hex digits>"     # printed by sandbox-science-worker token --out client.token
projects = ["p1"]
max_environments = 8                 # live environments across its projects
document_catalog = false             # the default; true lets it use the document catalog routes
# binding_only = true                # only the runtime-sandbox routes and GET /v1/runtime-classifications
```

A `binding_only` client reaches the two runtime-sandbox routes and `GET /v1/runtime-classifications` for its projects and nothing else: every other route, the permission requests' answers, classification acceptance, job-sandbox release and the recovery fence among them, refuses it (`policy_denied`, 403), and it may have no other permission (`operator`, `recovery_control`, `artifact_retention`, `document_catalog`). It is the Kubernetes runtime manager's on the direct MCP path, which binds the agent runtime's sandbox and compiles its fence with the project's classification revisions in force ([KUBERNETES-BUNDLE](KUBERNETES-BUNDLE.md#the-direct-mcp-path-opt-in)), and with connector sandboxes it is the manager's for every connector project, whose connector sandboxes it binds and whose fence inputs it reads ([connector sandboxes](KUBERNETES-BUNDLE.md#connector-sandboxes-opt-in)). It unbinds only a runtime sandbox bound for its own project: the policy store's binding records the project (`{"policy": …, "project": …}`), and another project's is refused (`policy_denied`), an unknown one `not_found`. Binding is scoped the same way: a client limited to some projects cannot bind a sandbox already bound for another project (or with no project recorded), `policy_denied` naming only its own, and may bind its own runtime sandbox again to a newer revision. A sandbox with no binding yet is bound for a client limited to some projects only when the gateway shows it as that project's agent runtime sandbox: the worker finds the sandbox by its ID in the gateway's listing, reads it with `sandbox get -o json`, and requires the label `sandbox-science.io/project` to name the project, as the launcher's runtime owner and the Kubernetes runtime manager create it (`sandbox create --label`, which OpenShell accepts and shows on `sandbox get`). An unlabelled sandbox, one labelled for another project and one the gateway does not list are refused (`policy_denied`, naming only the client's project); a research environment's sandbox stays a `conflict`. The pool's own token binds any sandbox it names.

A settings file has exactly one backend table. For development, `[local]` replaces `[openshell]`: `python` (default: the worker's own interpreter), `daemon` (default `false`; `true` uses the reconnectable executor, still with no isolation), `signal_shim` (default `true`: the signal shim for delegated runs on Linux, from `shim_dir` or else built), `cc` (default `cc`) and `shim_dir` (default `/usr/local/lib/sandbox-science/shim`). The optional `[document_catalog]` table bounds the parked [document catalog](#document-catalog-prerequisite).

Run it with `sandbox-science-worker serve --settings worker.toml`. The sandbox's environment needs Python with `ipykernel` and `jupyter_client`. On babbage they come from conda-forge through the [package cache](PACKAGE-CACHE.md), like any other tool.

`package_cache` is optional. With it, the worker points pip, uv, conda, mamba, micromamba, Cargo, Go and npm in each sandbox at the cache whenever it starts an executor there ([client configuration](PACKAGE-CACHE.md#client-configuration)). Without it, nothing is written. It is one setting for the whole backend: sandboxes made by hand and those the worker creates reach the cache at the same address, whatever their profile. With an `[openshell.environments]` table, the worker refuses to start unless `package_cache` names the host and port the targets file gives the package cache, since the policies it compiles admit the cache only there. The local backend has no such setting, since its executor shares the worker user's home.

The harness's command line runs a task through the worker. A JSON script of model turns can stand in for the model:

```bash
sandbox-science-harness run --worker http://127.0.0.1:8100 --token-file worker.token --project p1 --session s1 --environment env-1 --script turns.json "the task"
```

## Offline complete workspace checkpoints

The trusted operator CLI captures a complete, explicitly mounted `/sandbox` tree
without a new worker API or agent permission:

```bash
sandbox-science-worker workspace-checkpoint create --settings worker.toml \
  --environment env-1 --architecture arm64 --workspace /mnt/offline-sandbox \
  --checkpoint /archives/env-1-checkpoint --exclusive-offline-mount
sandbox-science-worker workspace-checkpoint verify --settings worker.toml \
  --environment env-1 --architecture arm64 --checkpoint /archives/env-1-checkpoint
sandbox-science-worker workspace-checkpoint restore --settings worker.toml \
  --environment env-1 --architecture arm64 --checkpoint /archives/env-1-checkpoint \
  --workspace /mnt/restored-sandbox --exclusive-offline-mount
```

Stop the worker first. Independently stop the original OpenShell sandbox and mount
its full workspace exclusively; the command verifies its original ID and `Stopped`
phase before and after create/restore, and holds the worker's state lock throughout.
`--exclusive-offline-mount` declares that there are no other writers, including
administrative processes. It is not a Kubernetes writer fence. The command never
stops a sandbox itself, and stopping only the worker does not stop its research
daemons or jobs. Paths and settings are trusted operator configuration, never agent
tool arguments. The token file is not read by these commands.

The receipt states how its copy was made in `capture`, which says how consistent it
is: `offline_mount` (this command: the operator declared the mount exclusive),
`suspended_pvc` (a checkpoint Job read a stopped, held sandbox's volume), and, reserved
for later work, `clone_pvc` (a crash-consistent copy of a running sandbox's volume) and
`sandbox_stream` (what a running sandbox presented). Receipts of format v2 carry it and
the skipped special files; v1 receipts, which carry `exclusive_offline_mount_declared`
instead, stay readable and keep their original bytes.

The new checkpoint directory contains `archive.bin`, an incomplete `intent.json`
and, only after full verification and the final stopped check, immutable
`receipt.json`. Failures preserve partial bytes and a failure record; a crash leaves
the original intent incomplete. Existing checkpoint directories are never replaced.
The receipt binds the exact project, environment, sandbox ID, image, launch settings,
declared native architecture, required prefix identity and known package fingerprint.
The architecture must match any original Kubernetes placement pin. Verification
requires the exact archive and receipt; it never reconstructs missing source files.

The framed format streams 512 KiB content blocks and uses disk-backed path/inode
indexes. Explicit limits are one million members, 256 MiB of member metadata,
16 TiB of file contents, 16 KiB per member header and 256 path components. Whole
content and provenance are checksummed. Regular files, directories, modes, symlink
text and existing hardlink topology survive; links are never followed out of the
tree. Sockets, FIFOs and devices are left out and listed in the receipt (at most
1,000; more fail the capture), since they hold no data a restore could recreate, and so is
a `lost+found` directory at the root that another user owns (the filesystem's, kind
`other`), which a restore also leaves in place; a regular file the reader cannot open fails
the capture, naming it. Restores never set set-user-ID or set-group-ID bits on a file; a directory keeps its set-group-ID bit, which only passes its group on to new entries. Ownership becomes the invoking operator's;
timestamps, extended attributes and ACLs are outside this format. The required native
prefix marker must match the retained state, and a workspace at its claim's root must have
OpenShell's initialized sentinel. A sandbox made by OpenShell 0.1.13 or later has its
workspace in the claim's directory `sandbox`, without a sentinel: name that directory as the
`--workspace` of `create`, and give both `create` and `restore` `--subdirectory`.
Source metadata is checked during reads and again after the whole capture.

Restore requires a destination that does not yet exist and an adjacent new
`<destination>.checkpoint-restore` journal directory. It verifies the entire archive,
extracts into a private staged tree, verifies its hash again, and publishes with
Linux's atomic no-overwrite directory rename. The journal commits its receipt last.
Interrupted or failed staging remains explicitly incomplete. Existing workspaces,
including mount roots, cannot be merged or overwritten: restore to a new directory
on the offline volume. Restrictive original directory modes are applied after their
children. An archive cannot write through a symlink parent or select an absolute
extraction path.

This proves **local checkpoint completion** only. The CLI reports that remote
retention and a complete recovery set are not established. Preserve control/worker/
policy/event stores, bindings, retained artifact bytes and backing settings
separately. Checkpoint restoration does not rebind environments, clear package or
operation holds, replay interrupted work, restore interpreter memory, or delete any
source, PVC or remote object. Coordinate Resume through the orchestrator after
restoring the original binding. Actual Kubernetes-volume and native ARM64 recovery
qualification remain separate from local filesystem tests. See the
[operations contract](specs/kubernetes-operations.md#offline-workspace-checkpoints).

### Durable checkpoint transport

Install the optional `sandbox-science-worker[s3]` extra for these operator commands.
Keep a private, owner-only regular `checkpoint-storage.toml` outside the repository:

```toml
bucket = "example-research-checkpoints"
prefix = "sandbox-science"
region = "us-east-1"
# endpoint = "https://s3.example.invalid"  # omit for AWS S3
addressing_style = "path"                 # auto or virtual also accepted
```

This file contains destination settings only; unknown fields, including credential
fields, are rejected without echoing their values. Authentication uses the SDK's
standard credential chain. Agents never receive bucket credentials. Credentials,
bucket policy, encryption, versioning and retention rules remain operator settings.

```bash
sandbox-science-worker workspace-checkpoint upload --settings worker.toml \
  --environment env-1 --architecture arm64 --checkpoint /archives/env-1-checkpoint \
  --storage checkpoint-storage.toml
sandbox-science-worker workspace-checkpoint fetch --settings worker.toml \
  --environment env-1 --architecture arm64 --checkpoint /archives/fetched-checkpoint \
  --storage checkpoint-storage.toml --manifest EXACT_PRINTED_MANIFEST_SHA256
```

These commands hold the worker state lease and check the retained original binding;
they only read/write checkpoint files and immutable objects, so no sandbox stop/start
is performed. Upload verifies the complete local archive first, then streams
16 MiB chunks through temporary disk files with 512 KiB buffers. It conditionally
creates hash-named objects and independently reads every object back to check its
full hash and length. Existing objects and lost PUT replies take the same exact
readback path; an unverified result never creates a completed manifest. The final
bounded NDJSON manifest, including the original receipt values, is published last
and independently verified. An identical upload retry produces the same manifest
identity and never replaces remote bytes with different ones. On a store that ignores
`If-None-Match: *`, such as Garage, a retry rewrites identical bytes and a conflicting
write is detected by the read-back instead of refused, so keep the checkpoint bucket's
write key to the operator's checkpoint Job ([stores without conditional
writes](ARTIFACT-S3.md#stores-without-conditional-writes)).

The transport supports archives up to 1 TiB, 65,536 chunks and an 8 MiB manifest,
independently of local checkpoint and scientific artifact limits. It keeps no full
archive or chunk array in memory. Each transfer reuses one SDK connection pool;
SDK retries are disabled. `--timeout` sets an operation deadline (3,600 seconds by
default, 1–86,400 allowed), checked around bounded I/O and chunk reads. Connection
and socket-read timeouts are at most 5 and 15 seconds respectively, narrowed for
shorter operation budgets; admitted I/O drains before reporting a timeout.

Fetch requires the exact printed manifest hash, verifies the complete manifest
before requesting chunks, then verifies every chunk and the reconstructed archive.
It publishes a new local checkpoint directory by atomic no-overwrite rename only
after complete validation. The adjacent `<destination>.checkpoint-fetch` journal
retains incomplete staging and failure evidence. Existing destinations or journals
are never replaced; retry an incomplete fetch with the same manifest identity at
a new destination, preserving the earlier attempt. Fetch does not extract research
files or change environment bindings. A subsequent offline `restore` still needs
the original sandbox and the normal stopped/exclusive checks.

No transport command deletes remote objects, source data, worker records or PVCs.
Remote checkpoint retention still does not establish a complete recovery set or
permission to release a volume. Deterministic SDK-stub tests qualify these paths;
Garage/AWS endpoint compatibility and cluster-volume restore require separate live
acceptance. The SDK operation semantics are documented in
[PutObject](https://docs.aws.amazon.com/boto3/latest/reference/services/s3/client/put_object.html),
[GetObject](https://docs.aws.amazon.com/boto3/latest/reference/services/s3/client/get_object.html)
and [botocore Config](https://docs.aws.amazon.com/botocore/latest/reference/config.html).

### Checkpoint jobs

On Kubernetes the workspace volume and the worker's state are in different namespaces, so
a checkpoint Job reads the volume and the worker verifies the result in the store
([workspace checkpoints](KUBERNETES-BUNDLE.md#workspace-checkpoints)). The operator runs
the worker's part in its container, beside the serving worker, with
`sandbox-science-worker checkpoint`:

| Command | Where | What |
| --- | --- | --- |
| `plan --environment E --architecture A --by WHO` | worker container | Holds the environment, suspends it through the worker's own API if it runs (`POST /v1/environments/{id}/suspend` with the pool token; the TLS peer must present exactly the worker's certificate), confirms OpenShell says `Stopped`, prints the plan JSON |
| `capture-upload --workspace DIR [--subdirectory]` | the Job | Streams the tree into the upload bucket from `SS_CHECKPOINT_PLAN` and `SS_CHECKPOINT_STORAGE`; prints and writes to `/dev/termination-log` `checkpoint_manifest=<sha256>`. `--subdirectory`, here and for `restore-write`: the workspace is [a directory of its claim](KUBERNETES-BUNDLE.md#workspace-checkpoints), not its root |
| `verify --checkpoint-id ID --manifest H --storage F --stage upload\|kept --by WHO` | worker container | Reads every byte back against the plan's binding and records `verified` (upload) or `kept`; prints the workspace's prune candidates |
| `promote --from F --to F --manifest H` | operator's machine | Copies a checkpoint into the kept bucket inside the store, chunks first, manifest last; never overwrites a kept object that reads back exactly, and copies only the version it hashed (`CopySourceIfMatch`), then hashes the copy |
| `delete-objects --storage F --manifest H [--chunks-file F]` | operator's machine | Removes the chunks no other manifest in the bucket names, then the manifest last; with the worker's recorded list it finishes even once the manifest is gone |
| `chunks --manifest H` | worker container | Prints the chunk list the worker recorded when it verified the checkpoint |
| `inventory [--keep N]` | worker container | JSON: every environment the worker has a record of (deleted ones too), hand-backs, checkpoints, holds |
| `forget --manifest H --by WHO [--volume-gone [--retire ENV]] [--done]` | worker container | Journals a checkpoint's deletion; refuses the last kept checkpoint of a workspace unless its volume is gone. With `--retire`, one of the latest checkpoints of that environment, refused unless the worker records it deleted with no hand-back or hold; the journal's detail names it |
| `record-volume --phase intent\|done\|failed --volume PV [--sandbox S] --by WHO` | worker container | Journals a volume's deletion; the intent is refused for a live or paused environment, a hand-back, a hold, or without a kept checkpoint unless `--without-checkpoint` |
| `release-hold --checkpoint-id ID --reason R --by WHO` | worker container | Lifts a hold early, recording who and why |
| `restore-plan --manifest H --target ENV --storage F --by WHO` (or `--resume ID`) | worker container | Reads the kept checkpoint back in full and computes its tree digest, creates the target environment (new, or recorded deleted) through its own API, records the restore, which holds the sandbox stopped with no expiry, suspends it and checks nothing has run in it (an execution that ended failed or cancelled without reaching an executor, such as one the held target refused, does not count); prints the restore plan. `--resume` prints an unfinished restore's plan again |
| `restore-attempt --restore-id ID --by WHO` | worker container | A new Job attempt's nonce; only the latest attempt, with no failure after it, is verified |
| `restore-write --workspace DIR [--subdirectory]` | the restore Job | Empties the target volume (OpenShell's seed, or this restore's earlier attempt) and writes the checkpoint from the kept bucket (`SS_RESTORE_PLAN`, `SS_RESTORE_ATTEMPT`, `SS_CHECKPOINT_STORAGE`), checking every chunk, never setting set-user-ID or set-group-ID bits on a file, and never changing the volume root's owner, group or mode; a volume already holding the plan's tree is only reported. Refuses a root it can write neither as its owner nor through its group (a root-owned root must have the Job's group, group write and the set-group-ID bit, as the sandbox Pod's fsGroup makes it), and a directory of the claim that belongs to root. Prints `restore_tree=<sha256> restore_attempt=<nonce>` |
| `restore-verify --restore-id ID --attempt N --tree H --by WHO` | worker container | Accepts only the current attempt, once its Job is journaled (`restore-record --phase job` naming the attempt); compares the Job's digest with its own and that the target is still the fresh, stopped sandbox; records `restored` (the sandbox may start) or `failed` (it stays held, the attempt void) |
| `restore-record --restore-id ID --phase job\|failed --detail JSON --by WHO` | worker container | Journals a restore Job, or a failure outside the worker's checks (the target stays held) |
| `restore-discard --restore-id ID --reason R --by WHO` | worker container | Ends an unfinished restore, deleting its target environment through its own API only if the environment is still bound to the sandbox the restore created |
| `upload-expiry --phase intent\|done\|failed --older-than-hours N --by WHO` | worker container | Journals an upload-bucket expiry; the intent is refused while a checkpoint hold or another expiry is open and prints what unpromoted checkpoints still need there; until its end (6 hours at most) checkpoint plans and upload verifications are refused; an end needs its open intent |
| `expire-objects --storage F --older-than-hours N --protected-file F` | operator's machine | Removes the upload bucket's objects older than N hours that the list does not name, manifests first; the list's first line is the intent's time, and it stops 10 minutes before the intent's lease ends |
| `sdk-check` | operator's machine | Whether this program's interpreter has the S3 SDK the keeper steps need |

The records are `checkpoints.sqlite3` in the worker's state directory (WAL, synchronous
commits): **holds** (one active per environment; the serving worker refuses to start a
held sandbox until the hold is released or expires, 6 hours by default), **checkpoints**
(`verified`, `kept`, `deleting`, `deleted`; only `kept` counts, and a kept checkpoint
needs a verified upload of the same manifest first), each checkpoint's chunk list, the
last **start** of each environment's sandbox (recorded in the transaction that checks for a
hold; any records error refuses the start) and the **deletion journal**, whose
rows triggers make append-only. Holds record who placed and who released them (`placed_by`,
`released_by`; an expired hold has none), checkpoints who verified and who kept them.
**Restores** (`planned`, `failed`, `discarding`, `restored`, `cancelled`) keep their plan,
the tree digest the worker computed, the current Job attempt's nonce and who placed and
finished them; an unfinished restore makes the serving worker refuse to start its target
sandbox, with no expiry, and refuses a checkpoint plan of it and the deletion or retirement
of the checkpoint it reads; a `planned` or `failed` one refuses the target's deletion
through the API (the discard moves it to `discarding` first). The **operations journal**, append-only like the deletion journal,
records each restore step and upload expiry with who ran it. The tree digest is one line
per path in byte order (kind, mode, size, content SHA-256 or link text, hardlink group; set-user-ID and set-group-ID bits and the root's own mode, which belongs to the volume, left out),
computed from an archive by the decoder and from a volume by a walk that never follows a
link, so a restored tree compares with its checkpoint whatever order the disk lists it in
(`checkpoint_tree.py`). Verification checks the manifest's hash, each chunk's hash
and length before decoding it, the whole archive through the decoder (paths, links,
bounds, the binding), the receipt's counts, the planned capture mode, and that the capture
finished within the hold (and before an early release) (five minutes' clock skew allowed); the binding must still be the
environment's. A Job's word is only the manifest's name. The upload key cannot touch the
kept bucket, and the worker's key only reads; the operator's keeper key, which writes the
kept bucket, stays off the cluster. The latest two kept checkpoints per workspace stay
(`keep`) until the operator retires a deleted environment's, and nothing is removed
automatically.

## Conformance suite

`packages/worker/tests/test_conformance.py` runs the [execution-tools fixtures](specs/tools.md#acceptance-fixtures) through the worker API alone, so it checks any backend without the harness (D52). It covers shell calls, the location and the isolation probe, kernels (state, interrupt, restart, death, streaming, reconnection), output bounds, cancellation, the file tools' confinement and publication. A backend passes only if the probe leaves its declared tier standing. CI runs it twice against a worker with the local backend that the suite starts from `tests/harness.py`: once with the executor over stdio (`local-stdio`) and once through the sandbox daemon (`local-daemon`), whose daemons it stops at the end. To check a worker that is already running, such as one with the OpenShell backend in a lab, set:

| Variable | Value |
| --- | --- |
| `SS_CONFORMANCE_WORKER_URL` | The worker's base URL, such as `http://127.0.0.1:8100` |
| `SS_CONFORMANCE_TOKEN_FILE` | The file holding its bearer token |
| `SS_CONFORMANCE_ENVIRONMENT` | The logical environment to run in, which the worker maps to a sandbox. The suite acts for the project `conformance`, so a worker's own environment must have been created for that project; a sandbox made by hand needs the pool's own token |

```bash
SS_CONFORMANCE_WORKER_URL=http://127.0.0.1:8100 SS_CONFORMANCE_TOKEN_FILE=worker.token \
  SS_CONFORMANCE_ENVIRONMENT=env-1 uv run pytest packages/worker/tests/test_conformance.py
```

The local runs are then skipped; setting only some of the variables is an error. The suite passed against both linux/amd64 OpenShell research profiles, testing Python only, in [Lab23](../.agents/docs/agent-reports/babbage-openshell-lab-23-2026-10-12.md). Each test works in a new session (`conformance-…`) of the project `conformance`. Its files stay in the sandbox, and its kernels run until the executor ends. Tests that need the local backend's internals, such as a killed executor or a crashed store, are in `test_service.py`; those for the adversarial review of 2026-10-11, some with a stand-in for an executor that research code took over (`hostile_executor.py`), are in `test_robustness.py`.

## Not built

- **Survival across sandbox or daemon loss.** Recovery uses the sandbox daemon's bounded in-memory journal. Jobs, calls and kernel globals survive worker and bridge restarts, but a new daemon incarnation reports unknown outcomes as `lost`. There is no disk journal that survives daemon death.
- **Environment lifecycle.** The worker creates, revises, suspends and deletes sandboxes ([environments](#environments)), and provisions them ([provisioning operations](#provisioning-operations)). Restoring a revision after a failed install, and rebuilding an environment from a lockfile, are not built (W3). Policy revisions enter the store only through the operator's command; there is no approval path from the GUI, with re-authentication for widening (D54).
- **Data grants.** Scoped grants of project data. (A session can have an environment of its own: the harness opens it with `--dedicated`.)
- **Large outputs.** A rich output over the limit is replaced by a note; the spec's spill to a referenced file is not built.
- **Authentication.** Bearer tokens only: the pool's own, and [clients' limited to projects](#clients-limited-to-projects). Environment IDs are shared by the whole pool (see there). The outbound, worker-initiated channel for hosted control (architecture) is not built.
- **Monitoring.** No connection to the monitor. The worker keeps its own records in its SQLite store; it writes to the policy middleware's event store, with its hash chain, only for provisioning: permission requests (`escalation`), their withdrawals (`denial`) and the `provision.*` records ([provisioning operations](#provisioning-operations)).
- **Independent upgrades.** The worker and its clients refuse each other's other versions; nothing lets them differ ([compatibility](COMPATIBILITY.md#before-independent-upgrades)).
- **Probes across sandboxes.** Two sandboxes with the same boot ID share a kernel, so neither is tier 3; the worker does not compare sandboxes with each other.

## Document catalog prerequisite

This is parked code: the worker serves these routes, but no production caller uses them. The control-side client and delivery code that fed it were removed with the document sync, and are kept on the tag `archive/document-sync-2026-10` ([archived pages](../.agents/docs/archive/README.md)). LD-49 to LD-52 are not built.

The worker can receive a control-owned document catalog in `documents-catalog.sqlite3` (`documents_catalog.py`; shared messages in `contracts/documents.py`). This is durable staging and catalog validation only. It writes no environment files, advances no environment's written revision, and advertises no mirror capability.

Catalog routes require the pool token or a project-scoped client with the explicit boolean `document_catalog = true`. Existing clients default to denial, including status reads. An enabled client sees only its configured projects; other projects return `not_found`. No deployed configuration enables a client automatically. Permission and project checks precede body reads. Metadata requests are limited to 64 KiB and content requests to 352 KiB, including chunked requests, before JSON decoding. All counters are exact JSON integers, digests are lowercase 64-character SHA-256, and unknown fields are refused.

The worker registers these routes when it has a catalog, as `sandbox-science-worker serve` always gives it. Each returns `CatalogStatus`:

| Route | Request and behavior |
| --- | --- |
| `GET /v1/document-catalog/{project_id}` | Current committed cursor, target digest and counts, plus explicitly pending staging progress |
| `POST /v1/document-catalog/{project_id}/snapshots` | `CatalogSnapshot`: reserve one pending generation for this project without changing membership |
| `POST /v1/document-catalog/{project_id}/pages` | `CatalogSnapshotPage`: contiguous metadata pages, at most 64 live entries, ordered strictly by document ID |
| `POST /v1/document-catalog/{project_id}/deltas` | `CatalogDelta`: at most 64 contiguous project sequence changes against the exact current cursor, including tombstones; declares the complete resulting target |
| `POST /v1/document-catalog/{project_id}/content` | `CatalogContentChunk`: canonical base64 for a declared target digest, in aligned contiguous 256 KiB chunks, with only the final chunk shorter |
| `POST /v1/document-catalog/{project_id}/commit` | The exact `CatalogSnapshot` target: verify the complete target and atomically replace the catalog, retain a receipt and discard staging |

An entry names its document ID, immutable revision, project/session scope, session where applicable, name, digest and UTF-8 byte length. Its path is derived as `documents/<name>.md` or `documents/sessions/<session_id>/<name>.md`; callers cannot supply paths. Content is at most 1 MiB per document, valid UTF-8 without NUL. Empty content uses SHA-256 of the empty byte string and requires no chunk. Content already retained for the same project/digest can be reused; there is no cross-project content lookup.

The version-one manifest is UTF-8 bytes: one compact JSON header with sorted keys and a terminating newline, then the same encoding of each complete live `PublicationEntry`, in strictly increasing document-ID order. All entry fields, including null/default fields, are present. The header contains `protocol: 1`, `project_id`, `catalog_seq`, `entry_count` and `total_content_bytes`. Paths must be unique. `manifest_sha256()` and `canonical_entry()` provide this encoding. The generation ID must be `catalog-<catalog_seq>-<manifest_sha256>`. Catalog sequence orders publication independently of immutable document revision; a promotion may change scope/path without changing the revision's bytes. Deltas carry their own contiguous changes and must produce the declared complete live manifest. Tombstones never appear in a snapshot's target.

Only a complete, verified commit changes membership. Missing pages/chunks, wrong counts or aggregate bytes, digest mismatches, revision rollback, an immutable revision with different bytes, an inexact delta base, and path collisions all leave the previous catalog intact. An omitted document is removed from current catalog membership only at commit. Its durable identity high-water record survives removal, so a later live reintroduction needs a newer revision; delta tombstones retain their actual revision. History has an explicit identity quota and is never silently evicted. These catalog removals delete no sandbox files.

SQLite `FULL` transactions commit the catalog, content membership, revision high-water records and receipt together. Pending pages/chunks survive worker restarts. Identical pending page/chunk retries return `replayed`; altered retries conflict. The most recent 32 committed generation receipts per project retain the original acknowledgement. Status always reports the actual current catalog, while `acknowledged` identifies the committed target a replay refers to, which may be older. Snapshot/delta retries must use the original payload; commit retries use the exact target. After receipt eviction an old generation remains stale and is never reapplied. Page/chunk routes address pending staging only, and return `not_found` after completion or expiry; retry the original begin/delta or commit to recover its receipt.

The optional `[document_catalog]` settings configure logical retained-data bounds:

| Setting | Default |
| --- | --- |
| `max_entries`, `max_project_bytes` | 10,000 current entries/project, 256 MiB declared content/project |
| `max_total_entries`, `max_total_bytes` | 100,000 current entries and 4 GiB declared content across the worker |
| `max_staged_entries`, `max_staged_bytes` | 20,000 declared target entries and 512 MiB declared content across pending generations |
| `max_projects`, `max_retained_identities` | 1,024 project catalogs and 100,000 revision high-water identities across the worker |
| `staging_seconds`, `receipts_per_project` | 900-second fixed staging lifetime, 32 committed receipts/project |
| `max_pending_requests` | 8 admitted catalog operations, including queued/running SQL |

Reservation is transactional across connections. Stage expiry releases metadata and chunks even when the next request is refused. Tightened limits hold over-budget staging rather than allowing a continued upload or commit; current status stays readable, and a replacement must fit current aggregate quotas. Historical identity capacity is retained; there is no retirement mechanism. These bounds cover logical content/counts, not filesystem high-water usage, WAL size or process RSS; SQLite may retain freed pages. The protocol ceilings are 10,000 entries and 1 GiB declared content per target. Delta staging additionally retains at most 64 changed revision records for tombstones. Catalog SQL uses one private thread with bounded admission, so lock waiters do not consume the worker's default I/O thread pool. A disconnected caller does not cancel an admitted transaction; application cleanup drains it before closing the database.
