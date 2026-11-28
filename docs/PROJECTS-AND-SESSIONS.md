# Projects, sessions, and persistent containers

The ownership model is confirmed by the user. The sections up to [As built](#as-built-the-harnesss-project-records) describe the design; that section says what is built: project records with a default environment, dedicated session environments, shared project data kept in step across environments ([worker](WORKER.md#shared-data-across-environments)), recorded package provisioning ([worker](WORKER.md#provisioning-operations)) and idle suspension ([worker](WORKER.md#idle-suspension)). Its last list names what is not built.

## Confirmed model

A project normally receives its own persistent execution container, provisioned from a base image. A session is a workbook belonging to that project. Sessions normally use the project container, and may instead receive a separate container. Sessions in either mode can share data with other sessions in the same project.

```mermaid
flowchart LR
  P[Project] --> C[Default persistent project container]
  C --> A[Workbook A: own kernels]
  C --> B[Workbook B: own kernels]
  P --> S[Optional container for workbook C]
  S --> K[Workbook C: own kernels]
  C <--> D[(Project data and published artifacts)]
  S <--> D
```

The orchestrator/harness remains in a separate service container. These containers hold research execution, not copies of the entire orchestrator.

## Ownership and state

| Object | Owner and lifetime | Contents |
| --- | --- | --- |
| Project | Durable research boundary | Base-image selection, default environment, shared data/artifacts, policies, session index |
| Default project environment | Project-owned, persistent | Execution container binding, Conda/tool state, environment revision |
| Session/workbook | Belongs to one project | Conversation, plan, notebook/cells, reviews, execution history, workspace, environment binding |
| Dedicated session environment | Optional; session-owned and linked to the project | Separate container and dependency state; persist for continued workbook use by default |
| Kernel | Session-owned inside its selected environment | Live Python/R/Sage variables and process state until reset or failure |
| Shared project data | Project-owned, independent of any single session/container | Reusable inputs, sources, code, datasets, and published results |
| Research knowledge and documents | Trusted project state, independent of execution containers | Shared board/ledger, living documents, comments, source anchors, evidence/review histories |

Sessions in the default container share installed tools and dependency changes, but have separate kernel namespaces. Coordinate Conda mutations and report the environment revision each execution used. A separate session container provides independent process/dependency state while project data access is granted separately.

Logical environment IDs survive replacement of a concrete container. Record both identities in execution and monitor events. Switching a workbook to another container requires an explicit kernel reset, replay, or supported checkpoint; do not silently claim that live variables followed it.

## Data sharing

Use a project data namespace with session workspaces and a shared area. The paths are logical paths inside execution environments, not paths on the orchestrator host; the worker implements `shared/` and `sessions/<session-id>/`:

```text
project/
  shared/                 reusable sources, inputs, code, and published results
  sessions/<session-id>/  workbook files, intermediate work, and outputs
  documents/              living documents, kept by the platform at their current revisions
```

In the design, the `documents/` area holds each living document as a Markdown file, in every environment of the project; its history stays in the control store, and edits made to the files are merged into it ([living documents](specs/living-documents.md), D65). This is not built: an earlier, unwired document sync was removed from main and is kept on the tag `archive/document-sync-2026-10` ([archived pages](../.agents/docs/archive/README.md)).

A separate session container can access project data through scoped mounts, a storage API, or explicit transfer; the worker built the transfer option, copying `shared/` between environments at call boundaries (D79). The same API should resolve project references on local and remote pools. Cross-host sessions cannot assume access to a host-local volume. Kubernetes storage access modes and the selected storage driver constrain which mounts can be shared. [Persistent volumes](https://kubernetes.io/docs/concepts/storage/persistent-volumes/)

Confirmed access model: each workbook has its own working directory plus shared project storage. Read shared inputs, write the session workspace, and publish versioned results into the shared area. Support deliberate edits of shared files/directories with atomic publication or conflict/version checks; avoid silent last-writer-wins overwrites. Data sharing within the project's existing grant should not require approval for every file.

Session directories in a shared container organize work; they are not automatically security boundaries between sessions. Strong session separation requires an independently governed container and appropriately scoped data access. Different projects have no implicit data or environment sharing.

Verification reproductions can receive read-only snapshots of selected project/session evidence and a fresh output workspace, avoiding hidden state or concurrent changes in the producing workbook. The ordinary consistency reviewer uses recorded evidence without computation. Shared ledger/document tools resolve project references for either container mode; an agent edit still requires a valid document revision and appropriate project scope.

## Provisioning and persistence

Record the base profile (`minimal` or `crypto-base`, D46) and its image digest at project creation. Automatic Conda installation evolves the project's tool environment within its grants. Keep project data and managed dependency prefixes in durable storage; capture environment specifications and any necessary derived image or reprovisioning steps for other filesystem changes. Docker volumes have a lifecycle independent of the container, whereas removing a container removes its writable layer. [Docker volumes](https://docs.docker.com/engine/storage/volumes/)

A newly created dedicated session container starts from the project's recorded base image, as confirmed by the user. Record its base-image digest; do not seed it from the default project container's evolved environment. It can access shared project data while installing its own needed tools. Do not share a mutable Conda prefix between containers while claiming they have independent dependencies.

Resuming an existing persistent session environment retains that environment's recorded state. Creating a new session container and resuming an existing one are distinct lifecycle operations. Environment snapshots remain useful for explicit reproduction and recovery, rather than the initialization source for new dedicated sessions.

Confirmed idle behavior: preserve project and dedicated-session containers, or preserve enough state to recreate their environments. Retain project/session files, installed tools/dependencies, configuration, environment identity and durable research records. Keeping every container continuously running is not required. Idle timeout and resource-retention settings can be configurable. The worker implements the first option for OpenShell environments: with `suspend_after`, it stops an idle environment's sandbox, which keeps its writable disk, and starts it again on the next use ([worker](WORKER.md#idle-suspension)).

A restoration record identifies the base-image digest, platform, changed filesystem/image state, durable volumes/data versions, environment configuration and installed-tool state. The proposed read-only root filesystem with declared writable volumes (D48, [architecture](ARCHITECTURE.md#storage-dependencies-and-relocation)) reduces "changed filesystem state" to those volumes. Capture changes outside managed Conda prefixes as well. A package list alone is insufficient when other files/configuration changed. Verify a restored environment before discarding its only complete source state; failed capture/restore leaves a visible preserved or recovery-needed environment.

Use one environment manager for creation, provisioning, capability probes and capture/restore. Keep new-environment creation and restoration as distinct operations. Optional reproduction jobs can consume a captured specification through this same manager; they do not need another lifecycle implementation. Shared writable mounts require a managed write/lease or explicit conflict copies where revision-checked publication cannot cover mutations. See [implementation W3](IMPLEMENTATION-PLAN.md#w3--make-projectsession-state-durable-m2).

Closing the GUI does not terminate active computations or discard state. Live kernel recovery remains best effort, with explicit restart/state-loss reporting; stopping or recreating a container does not itself preserve process memory. A new session container still starts from the base image, while restoring an existing logical environment restores that environment's captured state.

## As built: the harness's project records

The harness keeps a record of each project in the control store of its state directory, `control.sqlite3` (`packages/orchestrator`, `projects.py`; [living documents](LIVING-DOCUMENTS.md#the-control-store)). A record holds:
- the project's base profile and policy revision;
- its default environment, `<project>-default-<tag>`, where the tag is random, so that no other project's client of a shared worker can predict the ID and take it first (D78); records made before keep their untagged IDs;
- its sessions, each with the environment it runs in and when it was last closed.

A separate versioned USER macro setting lives in the shared control store. It
supplies bounded definitions for Markdown/KaTeX, beneath a document's front matter;
it does not change environment packages or grant agents settings authority. Read
it with `sandbox-science-harness project macros --state-dir state --project p1`.
Writing requires `--macros-file`, exact `--expected` revision and a stable
`--operation-id`; the project GUI offers the same guarded action. See
[project macros](PROJECT-MACROS.md) for bounds, recorded macro revisions,
lazy active-run refresh and held ambiguous finding contexts.

```bash
sandbox-science-harness project create --state-dir state --project p1 --profile minimal --policy sha256:...
sandbox-science-harness run --state-dir state --project p1 --session a ... "task"
sandbox-science-harness run --state-dir state --project p1 --session c --dedicated ... "task"
sandbox-science-harness session open --state-dir state --project p1 --session d [--dedicated]
sandbox-science-harness session close --state-dir state --project p1 --session a --worker ... --token-file ... [--worker-ca-file worker-ca.crt]
sandbox-science-harness session reads --state-dir state --project p1 --session a
sandbox-science-harness tool-mix --state-dir state [--project p1] [--session a] [--json]
sandbox-science-harness project revise --state-dir state --project p1 --policy sha256:... --worker ... --token-file ...
```

- **Project IDs.** A project's ID is 1 to 63 characters of letters, digits, `.`, `_` and `-`, starting and ending with a letter or digit: a Kubernetes label value, because the agent runtime's sandbox is labelled with it ([MCP connectors](MCP-CONNECTORS.md#the-direct-path)). One rule for every project: `project create` refuses a new ID that breaks it, and a launcher config or Kubernetes site that lists one in `[[projects]]` is refused when it is loaded, naming the project. A project made before the rule with a longer ID (up to 128 characters were allowed) therefore stops `up`. There is no rename tool: list a new project with a shorter ID instead (its data does not move over), and leave the old one out of the config.
- **The deployment's projects.** A deployment's control service and worker act only for the projects their settings list. `project create` warns, on standard error, when the list the control service recorded at its start does not name the project: it is recorded, but no run of it starts until the site configuration names it and the site is deployed again ([adding a project](KUBERNETES-BUNDLE.md#adding-a-project)).
- **Running a session.** A session runs in the default environment, with its own kernels and workspace. With `--dedicated`, a new session gets an environment of its own, `<project>-<session>-<tag>`, from the same base profile. A session keeps the mode it started with.
- **The final review.** `sandbox-science-harness project review --state-dir state --project p1 --final-review hold` sets when a run's final answer reaches the user in the project: `after`, when the agent gives it, its final review running after it, or `hold`, once the final review and the turn answering its findings end, at most 10 minutes: when the findings take a turn, the user sees that turn's answer, and the one first given stays in the run's record ([consistency review](CONSISTENCY-REVIEW.md), CR-48). Without `--final-review` it shows the project's setting. A project that sets none follows the deployment's (`[model].final_review` of the host launcher or the Kubernetes site file, the run service's `--final-review`), `after` unless that is set; the project's other review settings, unless it set them, follow the deployment's too.
- **An answer in the middle of a plan.** While the session's plan is active and has a step that can still be worked, a main run's answer with no tool call is a message to the user, shown at once, and the run goes on to its next turn with the plan in a notice, once per plan state; with no question or permission request waiting on the user. Its final review runs when the run really ends: the plan finished or has nothing left to work, the agent answers again before the plan changes, or a limit stops it. The automatic continuation of an answered root queues no new run for a plan state the run went on at ([plans and delegation](specs/plans-and-delegation.md), PD-4).
- **Environments.** Before a session runs, the harness has the worker create its environment, or revise it to the project's current policy revision (D73). A worker that does not manage environments, such as the local one, takes the ID as it is.
- **A session's read register** (`session reads`) prints, as JSON, how much of each source the session's tool calls read, observed from their results: `whole`, `partial` with the pages or ranges covered, `abstract_only`, `preview_only` or `unknown`, and the share of reads no descriptor could place ([context management](specs/context-management.md), CM-12).
- **A tool mix** (`tool-mix`) prints, per session and in total, how the kept runs computed: kernel cells by language, shell calls and those that ran Python or Sage on code, background jobs, kernel restarts and the cells that found their kernel's state lost, with `--json` as JSON, and where the runs' time went: model calls, tools by tool, waiting on the user or on approvals, and the rest, for main and delegated runs apart, with the reviewer's calls beside them and the session's wall clock ([tools](specs/tools.md), item 14). It reads the control store's runs and tool records through a read-only connection, with no service running, and classifies their shell scripts as the live summary does, so runs recorded before the summary existed are counted too, such as a copy of an archived state directory ([tools](specs/tools.md), Kernels 13).
- **Opening a session** without a run (`session open`) records it, so the [workspace](WORKSPACE.md#chat) can chat in it; its first run has the worker create its environment. A session already open is left as it is, and a closed one opens again.
- **Closing a session** stops its kernels; running it again opens it again. Files stay.
- **One run at a time.** A run with `--state-dir` holds its session's run lease from when its session is resolved until its record is saved; another run of the session, from the command line or the run service (`serve`), is refused while it does (`busy`), and the run service waits for it. A lease its holder stops renewing expires after a minute. The run delivers the user's chat messages to the session and writes its events as it goes ([workspace](WORKSPACE.md#chat)).
- **Run records.** The harness keeps each run of a session, the record `--transcript` writes, in the control store's `runs` table, named by its start time and run ID and written once. The [workspace](WORKSPACE.md#run-records) shows them.
- **Delegation.** A project enables delegation with `sandbox-science-harness project delegation --state-dir state --project p1 --depth 1`; depth 0 disables it, and depth 2 permits an authorized delegated task to delegate once more. The session concurrency cap defaults to 10. New check and task settings default to 20,000,000 cumulative tokens and 300 model turns. Explicit existing settings keep their values. A delegated child uses the same core tool loop with a role-specific system prompt and tool inventory, its own context and kernels, and the parent's session and environment. A check targets one ledger revision; a task receives the parent's written task, context and inputs. A child's `write_file` and `edit_file` write only in its write area, `work/<delegation_id>/`, which its brief names, and in `shared/`; elsewhere they are refused with `outside_write_area` ([DA-19](specs/delegated-agents.md#files)). Every run of the session reads the write area. With `--child-environments tasks` (or `all`, checks included; `off` is the default) each delegated task works in an environment of its own, made by the worker from the session's environment, image, policy and packages, placed by the worker's child profile (`--child-profile`, or the pool's default); a brief may keep a small task in the session's environment with `environment: shared`. Its files come back under `work/<delegation_id>/` in the session's environment when it ends, and the delegation's outcome says how its environment ended ([child environments](specs/child-environments.md)). A worker that offers the project none (no child profiles, or the policy's `child_environments_max` 0) leaves tasks in the session's environment, with a notice. A main run releases child environments nothing will use, at its start and at its turns at most every five minutes: one no delegation names after `--child-orphan-grace` (900 s), and a settled delegation's idle past `--child-idle-max` (off) or else `--child-orphan-idle` (86,400 s); one whose task awaits review is not idle. A task that returns awaits its parent's review ([PD-46](specs/plans-and-delegation.md#parent-review)): its kernels, its archive and its environment are kept; the parent accepts it with `accept_delegation`, which hands its files back and releases its environment or stops its kernels, or sends it feedback with `message_child`, which reopens it: the same delegation runs again from its own history, in the same kernels and environment, and its next result awaits review again. Every result is kept, numbered. A task left unreviewed is accepted when its parent's run ends, at the next main run's start if a process stopped first, after `--review-max` (86,400 s) from its latest return, or at `session close`, which hands its files back before the worker closes the session. `session close` acts with the session's current research authority (its research tree's root work, that work's current run and the session's epoch), which the worker's [recovery fence](specs/worker-recovery-authority.md) requires once a run has started there. It refuses while the session's research tree runs or waits (its root work `running` or `waiting`), naming the work and its run: that authority is the live run's, and closing would stop its kernels and child environments under it. A worker served over HTTPS under a private CA is trusted with `--worker-ca-file`, as the workspace's `--worker-ca-file` does.

  The parent can inspect status, wait, cancel, exchange messages, and act on durable resource check-ins. It cannot finish while responsible children remain unfinished. A child at a soft cap on its tokens, turns, active time or cost checks in, and its parent extends it by one bounded step, redirects it or stops it; after repeated extensions without new evidence it must stop or redirect (D102). Root Resume retains usage from earlier attempts. Spending controls, deadlines and unresolved tool effects remain separate checks. See [adaptive resources](specs/adaptive-research-resources.md) and [tree Resume](specs/tree-resume.md) for the current lifecycle.

  Model aliases and reasoning effort are configurable in the project's GUI for the
  main/orchestrator, delegated-agent and consistency-reviewer roles. The reviewer
  defaults to medium effort. Choices are restricted to the deployment's trusted agent
  aliases, and a new root snapshots all three profiles before admission. Its children
  and reviews inherit them, and ordinary Resume preserves them. A delegation's brief,
  original limits, selected model and final outcome are recorded with its parent
  relationship; later grant decisions remain separately auditable. See [plans and
  delegation](specs/plans-and-delegation.md) for role/tool contracts and historical
  implementation notes.
- **Model limits.** The model client tries a gateway's rate limit (429) or unavailable upstream (502, 503, 504, 529, or Cloudflare's timeout, 524, whose body is a web page) again, up to nine times, ten attempts in all, after the gateway's `Retry-After` in seconds or 2, 4, 8, 16, 32, then 60 seconds; a `Retry-After` over a minute, or over five minutes for a 429 or a 529, and other errors, end the run at once. A retry repeats only the HTTP call: the record's `usage` has one entry for it, naming the attempts before it (`retried`), with only the answer's tokens and cost. A call's time limit is 600 s and a second more for each 5,000 bytes of request ([run service](specs/run-service.md), RS-6e). A refusal because the gateway's spending budget is used up (LiteLLM's `budget_exceeded`, or a message such as "Budget has been exceeded"), even as a 429, is not tried again: the run stops with `gateway_budget` and exits 3 ([run service](specs/run-service.md), RS-6d). A call the model declines (Claude's `stop_reason: "refusal"`) goes once to the alias's `--refusal-fallback` alias when one is set, and the rest of the run stays on it; otherwise, or when the fallback declines too, the run stops with `model_refused` and exits 3, its record's `summaries.refusal` saying what declined and why, and its last `usage` entry the declined calls' cost ([context management](specs/context-management.md), CM-42a). A main run with a state directory folds its view within its ceiling in tokens (`--context-ceiling`, 600,000 by default; [context management](specs/context-management.md#as-built)), and stops with `context_limit` only when folding cannot make room. `--context-mode skeleton` folds without the enrichment call (`--skeleton-only-folds` is the same); `--context-mode provider_compaction` hands the condensing to Anthropic's server-side compaction instead, for Claude aliases called through the Messages API only, at `--compaction-trigger` input tokens (0.75 of the ceiling by default, at least 50,000): every run, delegated ones too, then never folds, and its record's `summaries.folds` lists the compactions ([context management](specs/context-management.md), CM-38b). Any other run, or any run given `--max-input-chars`, stops with `context_limit` before a call whose conversation is longer (by default 400,000 characters with the tool schemas, about 100,000 tokens), as does a gateway's context-length error it cannot fold past; the run has no answer and the command exits 3. Such a run first takes a report round once its conversation is within an eighth of that limit: its last call is asked for a report of what it found, which is its `final_text` ([run service](specs/run-service.md), RS-6f). A run with a state directory pauses at `--max-turns` model calls, 2,000 by default (at most 100,000), and asks the user to continue for another block of as many or to stop; a run without one stops there and takes a report round; and a run that repeats itself without progress, 25 tool calls in a row failing with the same error or repeating one call with the same result (whatever their purposes say), stops `runaway` after one. An answer stands, though, when only a closing round would pass the limit, such as a review's findings to respond to: the round is not taken, as at the turn limit. The record's `usage` lists each answered call's tokens, and its `cost` when the gateway reports one (LiteLLM's `x-litellm-response-cost` header, or the answer's `usage.cost`), in the gateway's currency, normally US dollars; a call it gave no cost for has none, and nothing is estimated. A run whose calls pass the record's 128 KiB inline bound has `usage: []`, as its messages and tools are: its stored history keeps every call, `stored_history.collections.usage` counts them, which readers take with the empty list, and the run's history route pages them ([run memory](specs/run-memory.md)). A failed run logs its exception to standard error; the record keeps only the phase, and an error's text never quotes the gateway key.
- **Explicit artifact publication.** With a state directory, `publish` additionally retains verified immutable bytes/revisions in the [control inventory](ARTIFACTS.md). Tool/run records keep the worker snapshot and control receipt separately. A successful worker snapshot can remain available when control ingestion is held. Publishing attribution describes the actual run/tool action, with resolved model only when the gateway reports it; actual writer and observed inputs remain unknown.
- **Revising a project** records the new revision. With `--worker`, it also revises the project's environments at once; otherwise each is revised when a session next runs there.
- **Concurrency.** Each change is one transaction of the control store, so concurrent harness processes and the workspace keep each other's sessions. A plan change checks its session in its own transaction, so a close cannot land between the check and the change.
- **Earlier records.** Projects were JSON files, `<state-dir>/projects/<project>.json`, and runs were files under `<state-dir>/runs/`, before they moved into the control store. Such files are not read: a lookup of a project recorded only in a file says so, and the project is created again with `project create` (refactoring plan, decision 6).
- **Shared files.** A write to the shared area names the version it replaces (`expected_sha256`, or `create_only` for a new file). So of two sessions that read the same version, the second writer gets `conflict`, rereads and tries again; nothing is silently overwritten. The conformance suite checks this with two sessions.

- **Environment revisions.** The worker counts changes to an environment's installed packages, and every execution reports the revision it started and ended under ([worker](WORKER.md#behavior-worth-knowing)).
- **Shared data across environments** (D79). The worker keeps the project's `shared/` in step across its environments, before and after every call, so a dedicated session sees the shared results of the project's other sessions. Concurrent changes to one file leave a conflict copy beside it, and the agent is told ([worker](WORKER.md#shared-data-across-environments)).
- **Serialized, recorded package installs** (the Conda provisioning spec). Shell and kernel installs take turns through wrappers and each change is a revision with a lockfile ([package commands](WORKER.md#package-commands)); the provisioning tool installs a capability or packages on an agent's request, one operation at a time per environment, decided by the project policy, recorded and probed ([provisioning operations](WORKER.md#provisioning-operations)). Each environment, dedicated ones included, has its own queue and history.

Not yet built:
- restoring a revision after a failed install, and rebuilding an environment from a lockfile (Conda provisioning, CP-13, CP-20);
- capture and restore with a read-only root filesystem (D48, deferred by the user);
- the `documents/` area in environments (see [data sharing](#data-sharing));
- scoped grants of project data beyond the shared-area sync, and read-only evidence snapshots for verification reproductions.

## Backend feasibility checks

Verify local and hosted pools support persistent data and dependency state, idle suspend/restore, multiple sessions/kernels in the project container, dedicated session provisioning, scoped same-project sharing, concurrent file publication, and truthful restart/reset behavior. Local Kubernetes is an accepted initial execution path. Test monitor attribution when two sessions share one sandbox: sandbox identity alone cannot identify the requesting workbook.

The illustrative [project/session record](../examples/project-sessions.json) contains two workbooks sharing the default container and a third with its own persistent environment. It is not an implemented API or deployment manifest.

## Files executions write

Each project has settings for the files its executions write ([research
artifacts](specs/research-artifacts.md), RA-29, RA-39; `orchestrator/file_settings.py`):

- `recording`: `all`, the default, records every file a call writes as an artifact
  revision; `results` records only delegated runs' declared results and published files.
- `ignore`: patterns, with the rules of `.gitignore`, for the files never recorded by
  themselves: by default `.jobs/`, `.cache/`, `__pycache__/`, `*.pyc`,
  `.ipynb_checkpoints/`, `.git/`, `.venv/`, `venv/`, `node_modules/`, `.mypy_cache/`,
  `.pytest_cache/`, `.ruff_cache/`, `build/`, `dist/`, `*.egg-info/`, `tmp/`, `*.tmp`,
  `*.swp`, `*~` and `.DS_Store`. A pattern is matched inside its area: the session
  workspace, or `shared/` without that prefix, segment by segment and without regular
  expressions, so no name makes matching slow; a path with a name over 255 bytes is never
  matched (the recorder leaves it out). Negation (`!`) is not supported. At most 200
  patterns of 256 characters and 64 KiB in all; a pattern that cannot mean anything, such
  as a backwards class `[z-a]`, is refused.

Only the user changes them, naming the revision read and an operation ID, in the GUI or
with the command line:

```bash
sandbox-science-harness project files --state-dir state --project p1
sandbox-science-harness project files --state-dir state --project p1 --expected 0 \
  --operation-id o1 --recording results --ignore-defaults --ignore '*.h5'
```

`--ignore` replaces the list (repeat it for several), `--ignore-defaults` starts from the
defaults, and `--no-ignore` empties it. The harness reads them for each call it records
the files of ([artifacts](ARTIFACTS.md#recording-the-files-calls-write)).
