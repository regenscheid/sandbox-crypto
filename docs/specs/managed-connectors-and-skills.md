<!-- SPDX-License-Identifier: MIT -->
# Managed connectors and skills: servers, sources, projects and pins from the app, a CLI or a file

Status: Proposed design (2026-12-15), not decided. It answers the owner's request of
2026-12-14 and 2026-12-15 for "a coherent interface for adding connectors and skills,
globally and per-project", where "the servers and sources [are] addable from the app, too".
It carries two owner decisions of 2026-12-15, marked where they apply: the app adds and
stores, and anything that widens policy waits for the operator's approval
([MC-12](#approval-what-the-app-does-alone-and-what-waits-for-the-operator)); and the app,
a CLI and a declarative file are three equal ways to make every change
([MC-5](#three-ways-to-make-a-change)). It proposes amendments to the [connector
sandboxes](connector-sandboxes.md) and [skills](skills.md) specs and to D104, listed
[below](#amendments-to-other-specs). Requirements are numbered MC-n. A reference such as
`orchestrator/harness.py:2279` names a file under `packages/<member>/src/sandbox_science/`
and a line at `c219b2f8`.

## Context

What a deployment's connectors and skills are made from today is the operator's
configuration, read once at a start:

- **Servers.** A server is an entry of the project policy (`mcp.servers`, its URL and its
  credential headers as `${provider:NAME.KEY}`) and of the launcher's or the site's
  `[mcp_direct.servers]` (`launcher/config.py:556`, `launcher/kubernetes_config.py:835`).
  The projects that get connector sandboxes are `[mcp_direct] projects` (CS-21), written
  into control's `connectors` (`orchestrator/confinement/server.py:142-195`) and the
  runtime manager's settings (`launcher/runtime_manager/settings.py:214-260`), so a new
  project or server needs `up` again on a host and a new render and deploy in Kubernetes
  ([connector sandboxes](connector-sandboxes.md), open questions 6 and 11, CS-27).
- **Credentials.** A provider in the OpenShell gateway holds each server's values; the
  sandboxes see placeholders only (D57, CS-6). On a host the launcher registers it from the
  owner's file in a process of its own (`launcher/access_provider.py:416`). In Kubernetes
  the runtime manager's init container `register-mcp-provider` registers one provider,
  from a Secret the operator makes with two fixed keys (`launcher/kubernetes_bundle.py:129`,
  `:561-605`), and the manager never sees the values.
- **Bounds.** The floor, the pool ceiling (`mcp_servers`, `allow_hosts`, `deny_hosts`) and
  the project's policy revision in force decide whether a server is compiled at all
  (`policy/openshell.py:1779-1781`, `launcher/direct_mcp.py:158-189`). A policy revision
  enters the policy store only through the operator's `sandbox-science-worker policy add`
  (D73); the ceiling and the targets are the operator's files.
- **Classifications.** A policy names a checked-in classification for a server
  (`policy/model.py:522-526` refuses any other name), and an admin accepts a project's own
  revision in the workspace (CL-3, D104), through the worker (`worker/app.py:1626-1633`).
- **Skills.** Packs are imported and pinned with the harness CLI on the user's machine, or
  by the launcher's `[skills.packs]` at `up` (SK-1, SK-2, SK-28); "platform services and
  sandboxes never fetch a pack" (SK-2). The Kubernetes site imports none
  (`launcher/kubernetes_site.py:1292`). The workspace shows pins and changes only the
  skill settings (`workspace/skills.py:128-130`), a member's action.
- **Who may.** With an admin group, the admin-only actions are D104's list
  (`workspace/identity.py:115`); the workspace has one Settings page, the project's.

## The owner's requirements

From the workspace, by an admin: (R1) add an MCP server for the deployment, with its URL,
its credentials (Cloudflare Access client id and secret headers, or a bearer token), a
purpose and its tools' effect classes; (R2) choose which projects get connectors and which
servers each gets, taking effect without a redeploy; (R3) add a skill-pack source (a git
repository at a URL and ref), fetch it and its new revisions, and pin or unpin a revision
in a project; (R4) see it all on one deployment-wide page under Settings, "Connectors &
skills", and per project on its Connectors and Skills pages. (R5) The owner is still
testing: nothing is enabled in bulk on existing projects.

## The design in brief

```text
 web app (admin) ─┐                     ┌─► control: serves runs, status, the owners' reads
 CLI (operator) ──┼─► managed-records ──┤
 file (operator) ─┘   API, one store    ├─► registrar (manager / launcher): provider per server
   same checks,       (control store)   ├─► owners (manager / launcher): connector sandboxes,
   audit, states                        │   fetch sandboxes, at each poll
                                        └─► states shown back: "awaiting policy approval" …
 operator: policy add / ceiling / source hosts ──► the bounds the owners compile under
```

The app stores what an admin adds. A server, its credential and its projects, and a skill
source with its fetched revisions and pins, are **managed records** in the control store,
written only through one **managed-records API** that the web app, a CLI and a declarative
file share. The owners of the sandboxes (the runtime manager in Kubernetes, the launcher
on a host) read the records at their poll and reconcile, as they already reconcile fence
inputs (CS-28), so an assignment takes effect without a redeploy. Every bound stays the
operator's: a server reaches a project's runs only once that project's policy revision in
force declares it and the floor and the pool ceiling admit it, which no managed record can
change. Until then the app shows the record as awaiting approval, with the exact change
that approves it.

## Managed records

- MC-1. **Where they live.** In the control store, beside the skill imports and pins it
  already keeps (`orchestrator/skills/store.py:164`), in tables of a new schema version,
  owned by a new module, `orchestrator/managed/`. No managed record holds a secret value.

| Record | Holds | Who reads it |
| --- | --- | --- |
| Server | Name (a policy server name, a label value), URL, MCP revision, auth mode (`headers`, `bearer`, `none`), each credential header with the provider key it takes, provider name (`ss-mcp-<name>` unless adopted, MC-50), purpose (at most 200 characters), whether the index lists its tools one by one, revision, owner (MC-8) | Control (index, status), owners (fence inputs), workspace |
| Credential | Server, the key names, state (`pending`, `applied`, `failed`, `external`), the sealed envelope while pending (MC-19), its digest, the sealing key's ID, who set it and when, when it was applied and the provider's revision | Registrar (envelope), everyone else (metadata) |
| Connector project | A deployment project that gets a connector sandbox, its anchor slot in Kubernetes (MC-28), owner | Control, owners |
| Assignment | Project and server: the servers named for a project, as `[mcp_direct.servers.NAME] projects` names them today | Control, owners |
| Skill source | Source name, kind (`git` or `archive`), origin, ref, path in the pack, whether imports run the model pass, owner | Control, fetch owner |
| Fetch | Source, ref asked, state, resolved commit, the import it made, who asked, cost | Control, fetch owner |
| Import and pin | As now (`orchestrator/skills/store.py:175`, `:266`); an import is a fetched revision; a pin can now be removed (MC-41) | As now |
| Event | The audit record of every change (MC-43) | Workspace, CLI |

- MC-2. **Policy and classifications stay in the policy store.** Policy revisions, the
  pool ceiling and the targets stay the operator's files and the worker's store;
  classification revisions stay the worker's (CL-3). A managed record never names or
  changes a policy revision; the states of MC-15 are computed against them.
- MC-3. **Revisions and conflicts.** Each record has a revision; every change names the
  revision it read (`expected`), as the skill settings do (SK-33), and a stale one is a
  conflict that changes nothing. A removed record is kept as a tombstone with its last
  revision, so that its events, and the runs that named it, still resolve.
- MC-4. **Bounds on counts.** At most 64 servers (`MAX_SERVERS`, as today's 64), 16
  credential keys a server, the operator's `max_connectors` connector projects (CS-1, 8 by
  default, at most 32), 64 skill sources and one fetch running at a time per source.

## Three ways to make a change

- MC-5. **Owner's decision (2026-12-15): three equal ways.** "I'd want to be able to add
  them through a CLI or separate config, too, so not just through the webui." Every change
  of a server, its credential, a connector project, an assignment, a skill source, a fetch
  and a pin can be made from the web app, from the CLI, or by applying a declarative file.
  All three call the same operations of `orchestrator/managed/`, which check the change,
  write the record and its event in one store transaction, and compute the same states. No
  way can do what another cannot; who owns a record decides which way changes it (MC-8),
  and the bounds are none of theirs (MC-10).
- MC-6. **The web app.** The workspace's admin routes (`/api/v0/managed/…`, MC-42) call
  the operations in the workspace process on the store it shares with control, as its skill
  and connector settings do now (`workspace/skills.py:200-219`,
  `orchestrator/connector_settings.py:47`).
- MC-7. **The CLI.** `sandbox-science-harness managed …` calls the same operations on the
  control store's state directory, as `skills import` does now
  (`orchestrator/cli_skills.py:329`): `list`, `show`, `server
  add|change|disable|restore|remove`, `credential set|withdraw`, `project add|remove`,
  `assign`, `unassign`, `source add|change|remove`, `fetch`, `pin`, `unpin`, `detach`,
  `events`, `undo`, `key` (the public sealing key), `apply`. On a host the operator runs it
  as `sandbox-science managed`, which finds the state directory. In Kubernetes
  `sandbox-science-kubernetes managed --site DIR` runs it in the app Pod's control container
  through `kubectl exec`, with the operator's own cluster rights, as `policy add` is run in
  the pool's worker container now; no Pod gains a right for it. Every CLI change is
  attributed to the operator: the login name the command runs under, as `cli:<name>`.
- MC-8. **The declarative file and who owns a record.** A file (TOML, below) lists
  servers, credentials by reference, connector projects, assignments, sources and pins, and
  names a `label`. `managed apply FILE --dry-run` prints the changes it would make (added,
  changed, removed, unchanged, each with its record and revision) and changes nothing;
  `managed apply FILE` makes them, refusing when a record changed since a dry run whose
  plan digest it is given (`--plan`). Applying the same file twice changes nothing the
  second time. Each record the file creates or adopts is **owned by the file**
  (`file:<label>`); the others are owned by the app and the CLI (`interactive`).
  - The app and the CLI show a file-owned record read-only, with the file's label and the
    digest of its last apply, and refuse to change it (409, naming the label), save one
    change: **detach**, an admin's or the operator's explicit action, logged, which makes
    it interactive. A
    later apply of the file reports the detached record as diverged and leaves it alone,
    unless the file is applied with `--adopt NAME`, which takes it back.
  - An apply changes only records its label owns or adopts. It refuses to create a record
    whose name an interactive record has (naming it and `--adopt`), and never changes or
    removes another label's records.
  - **Removal:** in the app and the CLI, `remove` (MC-45) on an interactive record; by a
    file, a record its label owns that the file no longer lists is removed at the apply,
    shown first by the dry run. Removing a file-owned record from the app means detaching
    it, then removing it, and the next apply reports it gone rather than making it again,
    until the file drops it or adopts it.
- MC-9. **Credentials are never arguments.** The CLI and the file take a credential from
  a file of `KEY=VALUE` lines (read as `access_provider` reads the owner's file,
  `launcher/access_provider.py:226-307`, with its checks of the file's owner and mode) or
  from named environment variables, never from a command-line argument, and seal it in the
  operator's own process before anything leaves it (MC-19): on a host the launcher's
  command seals, and in Kubernetes `sandbox-science-kubernetes managed` seals on the
  operator's machine with the deployment's public sealing key, which it first reads from
  control (`managed key`, through the same `kubectl exec`), and passes the envelope over
  `kubectl exec`'s standard input. A file
  names its credential files; `apply` seals them and stores only the envelopes; the file
  itself never holds a value, and one that does is refused.
- MC-10. **What only the operator's ways can do.** Nothing a managed record holds: the
  three ways are equal for records. The bounds of MC-12 are not records, and stay the
  operator's commands and files whichever way a server or source was added.
- MC-11. **The file's form**, for a server, a project and a source:

```toml
label = "atlas-test"

[servers.crypto-research-mcp]
url = "https://research-mcp-api.npages.org/mcp"
revision = "2025-11-25"
auth = "headers"
headers = { "CF-Access-Client-Id" = "CF_ACCESS_CLIENT_ID", "CF-Access-Client-Secret" = "CF_ACCESS_CLIENT_SECRET" }
credential_file = "secure/cloudflare.env"   # sealed on the operator's machine, never stored here
about = "Cryptography research servers"

[projects.crypto]
connectors = true
servers = ["crypto-research-mcp"]
pins = { crypto-analysis = "4089e99415f3" }   # a fetched revision, 12 or more hex digits

[sources.crypto-analysis]
git = "https://github.com/OWNER/crypto-analysis-skills"
ref = "main"
model_pass = false
```

## Approval: what the app does alone and what waits for the operator

- MC-12. **Owner's decision (2026-12-15).** "yes, I want to be able to add them through
  the app. If policy updates are necessary to use a MCP server, then those policies might
  need to be approved through CLI or another config change." So the app (and the CLI and
  the file, MC-5) adds a server or a source and stores it; anything that widens a bound
  stays a proposal until the operator approves it with a command or a configuration change
  and render; the app never widens a bound itself, and nothing it adds reaches an agent
  before that approval. This keeps D73: policy revisions enter the store only by the
  operator's command.
- MC-13. **What needs the operator**, and how each is approved:

| Change | Why it widens | The operator's approval |
| --- | --- | --- |
| A server a project's policy revision in force does not declare, or declares at another URL, or whose headers do not name the server's provider | The policy decides which hosts and tools a project's connector reaches (CS-22) | A new revision of that project's policy with the entry the app gives, stored and granted: `sandbox-science-worker policy add --project P` (Kubernetes: `kubectl exec -i deploy/<name>-pool -c worker -- … /dev/stdin < P.yaml`; a host: the same command, or the `[worker] policy` file, which `up` grants to every project, `launcher/parts.py:226-233`) |
| A server the pool ceiling's `mcp_servers` does not list, or a host its `allow_hosts` does not admit or `deny_hosts` denies | The ceiling is the pool's (`policy/ceiling.py:90`, `policy/openshell.py:1779-1781`) | The ceiling file; in Kubernetes `site`, the Secrets and a restart of the pool, the middleware and the manager |
| A server on the floor (an owner address, an admin host, a non-public host) | Never: the floor is not editable at runtime | None: the record stays refused, and says so |
| A skill source on a git host the source policy does not list (MC-35) | A fetch sandbox reaches only listed hosts | A new revision of the source policy: `sandbox-science-worker policy add --skill-sources` (a host: `[skills] source_hosts` and `up`) |
| More connector projects than `max_connectors` | Each costs a sandbox and, in Kubernetes, an anchor slot pair (MC-28) | `[connectors] max` and a render (a host: `[mcp_direct] max_connectors` and `up`) |
| A server's auth mode or header names | The policy's `auth.headers` name them | A policy revision, as the first row |

  The targets file needs no change for a server: it names the middleware's registration
  and the platform's endpoints, not servers. Declaring a server also puts its host on the
  floor for research code's generic egress ([policy](../POLICY.md)), which the app's
  proposal says.
- MC-14. **What the app does alone**, since it widens no bound: assign to a connector
  project a server its policy in force declares and the floor and ceiling admit, and
  unassign one; make a deployment project a connector project within `max_connectors`, or
  stop one; set or rotate a credential of a server; change a server's purpose and index
  listing; draft a classification and, as now, accept it (MC-32); turn a server off or on
  for a project (as now, `orchestrator/connector_settings.py:1-7`); add a source on a
  listed host, fetch it and its new revisions, pin a fetched revision in a project, unpin
  one; disable or remove a record.
- MC-15. **States, computed, never set.** For each server and assigned project the owner's
  compile already says why it leaves a server out (`launcher/direct_mcp.py:173-189`). The
  owner reports a reason code for each server it leaves out with the project's
  registration (CS-10), control keeps it in its status (CS-20), and the app shows it:
  `awaiting_policy` (undeclared, another URL, headers not naming the provider),
  `awaiting_ceiling`, `refused_floor`, `awaiting_credential` (no credential applied),
  `awaiting_classification` (MC-33), `off` (the project's user turned it off), `served`,
  and CS-20's `connector_unavailable`; a connector project waiting for an anchor slot is
  `awaiting_slot` (MC-28). A source is `awaiting_source_host` until the source policy lists
  its host. A record is never marked approved by anyone: it is served once the
  inputs the owners compile admit it.
- MC-16. **The exact change.** An `awaiting_policy` state comes with the policy entry the
  server needs (`mcp.servers.<name>` with its URL, revision, `auth.headers` naming
  `${provider:<provider>.<KEY>}`, `classification: accepted`, MC-32, and no tool rule), the
  project, the policy revision in force it was compared with, and the command to approve it,
  filled in from the deployment's command forms, which the site generator and the launcher
  write into control's settings (`approval_commands`). The other states say which file or
  setting to change. The app offers them to copy; it runs nothing.
- MC-17. **Nothing reaches an agent before approval.** A run is offered a server's tools
  only when its project's connector serves it (`served`), which needs its policy, the floor
  and the ceiling to admit it, a credential applied and a classification in force (MC-33).
  A source's skills reach a run only through a pin of a fetched revision; a source awaiting
  its host has none.

## Credentials

- MC-18. **The path.** A credential is typed once into the app's form, or read from a
  file or the environment by the CLI (MC-9); it is sealed where it is entered, stored only
  as an envelope, opened only by the **registrar**, which puts it into the gateway's
  provider store, and then the envelope is deleted:

```text
browser form ──seal (WebCrypto)──► workspace ──► control store: envelope, pending
operator CLI ──seal (its process)─────────────►      │ registrar reads it
                                                     ▼
registrar (manager / launcher) ─ open in memory ─► openshell provider create|update
   └─ reports applied ──► envelope deleted; metadata kept     (values in that one
                                                               command's environment)
```

- MC-19. **Sealing.** Each envelope is ECDH P-256 with an ephemeral key, HKDF-SHA-256 and
  AES-256-GCM, which both WebCrypto and the `cryptography` package the launcher already
  uses provide, to the registrar's public key; its associated data binds the deployment,
  the server, the credential's write ID and the key names, so an envelope cannot be moved
  to another server or replayed as another write. The browser seals before the form is
  sent and clears the fields; the workspace and control see only the envelope. The key
  pair is the registrar's: in Kubernetes the site generator makes it, the private half in
  the runtime manager's Secret alone and the public half in control's settings, which
  `managed key` prints (MC-9); on a host the launcher makes it under its state directory,
  mode 600. A new key pair fails the envelopes still pending under the old one, which are
  entered again.
- MC-20. **The registrar** is the runtime manager in Kubernetes, which already holds the
  gateway's CLI profile and attaches providers (`launcher/runtime_owner.py:312`), and the
  launcher on a host. It reads pending envelopes at its poll (in Kubernetes `GET
  /managed/credentials` on control's manager listener, beside the routes of
  `orchestrator/confinement/server.py:510-512`), opens each in memory, and for a server's
  first credential imports a provider profile it generates (each key with `auth_style:
  header` and its `header_name`, or `bearer`; no endpoints, D57), then runs `openshell
  provider create`, or `update --wait`, with the values in that command's environment alone,
  as `access_provider.register` does now, in a process that writes no core file and cannot
  be traced. It reports the outcome and the provider's revision (`POST
  /managed/credentials/{id}`), and control then deletes the envelope. A provider update
  disconnects every sandbox it is attached to (CS-31), so the registrar then attaches each
  connector of the server's projects again, as after `request refresh-provider`.
- MC-21. **Who can read a value.** The person typing it, in their browser until it is
  sealed; the operator's file or environment the CLI read; the registrar's memory and the
  environment of the one `openshell provider` command, readable meanwhile by the same
  user's processes in `/proc` (the residual `access_provider` already has); the gateway's
  credential store; and OpenShell's proxy, which substitutes it toward the bound hosts
  only. Not the workspace, control or the store's backups (an envelope, then nothing), not a
  log or an event (no route or command logs a request body or an envelope), not the agent
  runtime, a connector sandbox (placeholders only, CS-6) or a research sandbox.
- MC-22. **Never echoed.** No route, command or page answers a value or an envelope: a
  credential shows its key names, its state, who set it and when, and when it was applied.
  Setting it again is a rotation. A `failed` state shows the registrar's reason, which
  names no value.
- MC-23. **Rotation is not revocation** (CS-31): a running sandbox may keep the old value
  for connections it opens, and a copied placeholder keeps resolving. The app says so at
  each rotation and removal, and that a credential that must stop working is revoked
  upstream.
- MC-24. **Modes.** `headers` (Cloudflare Access: two keys) and `bearer` (one key, sent as
  `Authorization: Bearer`, which the generated profile declares) and `none`. OAuth stays the
  connector auth service's, not built ([MCP connectors](../MCP-CONNECTORS.md#not-built-yet)).
  One provider per server, shared by its projects' connectors (CS-6, open question 3 there).

## Connector projects and servers without a redeploy

- MC-25. **The owners follow the records.** The runtime manager and the host launcher take
  each connector project and its servers (with their URLs, header maps and providers) from
  the managed records at every `FENCE_POLL` (30 s), in place of `ManagerConnectors.projects`,
  `servers` and `providers` (`launcher/runtime_manager/settings.py:224-232`) and the
  launcher config's `[mcp_direct]`: in Kubernetes through control's manager listener
  (`GET /managed/connectors`, one answer naming the records' revision), on a host from the
  store. Those become fence inputs: a change is a change of what a connector is made from
  (`MadeFrom`, `launcher/runtime_manager/connectors.py:193-229`), which fences first and
  replaces the connector (CS-28, CS-29), so an assignment applies within a poll and a
  connector replacement. A read that fails changes nothing. A project removed as a
  connector project loses its connector as a project dropped from `projects` does now
  (CS-25).
- MC-26. **Control follows them too.** Control's `connectors` keeps the listener, the
  canaries and `max`; the servers, `about`, `index` and the connector projects come from the
  managed records, read at each run's start (`McpAccess`, CS-23), each status and each
  registration, in place of `ConnectorAccessSettings.servers` and `projects`
  (`orchestrator/confinement/server.py:166-195`). In Kubernetes control keeps each
  project's token file under one directory of its memory volume, named by the project. The
  workspace reads the servers and purposes from the store, in place of `--mcp-service`.
- MC-27. **Within the deployment's projects.** A connector project must be one of control's
  `projects`, the deployment's list (`ControlSettings.projects`,
  `orchestrator/confinement/server.py:281`); adding a deployment project still needs the
  redeploy CS-27 describes (its open question 11). The site renders the manager's
  `binding_only` worker client for every deployment project, not only the connector
  projects, so that a project made a connector project needs no new worker client.
- MC-28. **Anchor slots** (amends CS-39). The bundle renders `[connectors] max` pairs of
  anchor claims named by slot (`<name>-anchor-<10 hex>-<slot>-a` and `-b`, the hex hashing
  the namespace, the OpenShell workspace and the slot), labelled with their slot, not a
  project. The manager gives a connector project a free slot, records it on its PVC, and
  frees it once both of its sandboxes are confirmed deleted. The manager still creates and
  deletes no claim, and gains no Kubernetes right; a project beyond the slots waits,
  `awaiting_slot`, until the operator raises `max` and renders.
- MC-29. **Rights.** No Pod gains a Kubernetes right:

| Write | By | Kubernetes | Host |
| --- | --- | --- | --- |
| Managed records and events | `orchestrator/managed/`, called by the workspace, the harness CLI and `apply` | None: the control store on the app PVC; the CLI through the operator's own `kubectl exec` | The state directory, the launcher's user |
| Providers and their profiles | Registrar | None: the gateway, through the manager's existing CLI profile | `access_provider` in a process of its own |
| Connector sandboxes, slots | Owners | None: the gateway; slots are rendered claims | The launcher |
| Fetch sandboxes (MC-36) | Runtime manager | None: the gateway, and the worker's `binding_only` route to bind | The launcher fetches itself (MC-36) |
| Policy, ceiling, source policy, `max` | The operator | The operator's `kubectl exec` and the render | Files and `up` |
| Classification drafts and acceptances | Workspace, through the worker's operator client | None | The same |

  Giving the app Pod a right to write Secrets, so that it could keep credentials in
  Kubernetes Secrets, was weighed and is not proposed: Kubernetes cannot narrow `create`
  to names, and the app Pod faces the browser.
- MC-30. **No bulk enabling** (R5). A new server is assigned to no project and a new
  source is pinned in none; no operation names "every project"; the migration (MC-50)
  keeps today's assignments and pins exactly. Each assignment and pin names its project.

## Classification of a new server

- MC-31. **The listing comes first.** A server can be classified only from a listing of
  its tools, which needs its project's connector to reach it, so after the operator's
  approval. Until a classification is in force the server is `awaiting_classification`:
  its connector's fence admits it for listings only (the discovery methods, no tool name,
  in place of CS-22 leaving out a server whose rules admit no tool), the canaries and the
  user's check list it, the listing is reported to the worker as now
  (`report_mcp_listing`), and no run is offered its tools. Lane M4 first checks that
  OpenShell takes a `protocol: mcp` endpoint that admits no tool name; if it does not, the
  server stays left out until it is classified, from a listing the operator takes as now
  ([MCP connectors](../MCP-CONNECTORS.md#classification-files), "Refreshing the pins").
- MC-32. **`classification: accepted`.** A server added through the managed records has no
  checked-in classification, and a policy may name only checked-in ones today
  (`policy/model.py:522-526`). The policy entry of MC-16 says `classification: accepted`
  instead: the project's accepted revision in force decides, the same project revisions
  CL-3 keeps, and while there is none the server serves listings only (MC-31). An admin
  makes the draft from the worker's latest listing either from its hints alone (every tool
  `unclassified` unless its hint says read, no model call) or with the drafting model
  (`classify-draft`'s pass, run by control through the runtime's model connection as it
  runs its folds, its output data checked as now), edits it, and accepts it per project,
  as now; "accept for every project the server is assigned to" makes one ordinary
  acceptance per project, each with its own widenings. The worker gains a route to store
  a draft for a project (`POST /v1/classifications/{server}/drafts`, operator client).
- MC-33. **What a class can do stays the operator's.** The policy's `effects`, grant
  ceilings, `browser_automation` and `lockdown.mcp` bound every class an admin accepts
  (D96, D97); acceptance is an admin's action, as it is now (D104).

## Skill sources

- MC-34. **A source** names a git URL and a ref (a branch, a tag or a full commit hash,
  by default the default branch) and optionally the pack's directory, as `skills import`
  takes them (SK-1). An archive source takes a `.tar` or `.zip` of at most 32 MiB, uploaded
  in the app, or named by path to the CLI and in the file, and read as `from_archive` reads
  one (`orchestrator/skills/sources.py:170`); it cannot be fetched again, and each new
  archive is a new revision. A source's name is its skills' source (SK-3); `builtin` stays
  reserved.
- MC-35. **The source policy.** The git hosts sources may be fetched from are the
  operator's **source policy**: a policy file of the strict dialect whose only rules are
  `operation: git`, `git_service: upload-pack`, for exact hosts, with `defaults.action:
  deny`, stored in the policy store by `sandbox-science-worker policy add
  --skill-sources` and compiled under the floor and the pool ceiling. In Kubernetes the
  site's `[skills] source_hosts` writes the first one; on a host `[skills] source_hosts`
  is the list, and `up` the approval (MC-13).
- MC-36. **The fetch** (amends SK-2: in Kubernetes the platform now fetches a pack, in a
  sandbox of its own, never in a trusted Pod). In Kubernetes the runtime manager makes a
  **fetch sandbox** for each fetch, `ss-fetch-<10 hex>`, recorded before it is created as
  its other sandboxes are, under Kata, labelled and bound through the worker to the source
  policy in force, so OpenShell and the middleware admit only git upload-pack to the listed
  hosts; no provider, no package cache, no platform service. Git runs there, with today's
  limits (`orchestrator/skills/sources.py:118`: one commit, no blobs over 1 MiB, no
  submodules, `GIT_ALLOW_PROTOCOL`, the size caps), and writes to standard output one
  bounded result: the commit object, the tree objects on the path and under the pack's
  directory, and the kept blobs. The manager reads it from the exec session, at most 48 MiB,
  deletes and unbinds the sandbox, and hands the result to control (`POST
  /managed/fetches/{id}` on the manager listener, whose byte bound grows for that route
  alone). On a host the launcher runs today's `from_git` itself, with the user's git, for a
  host `[skills] source_hosts` lists, as `up` imports now (SK-28). Private repositories are
  not supported in Kubernetes (no git credential reaches a fetch sandbox); on a host the
  user's git credentials apply as now.
- MC-37. **Integrity.** The fetch sandbox is untrusted: it runs git against a server.
  Control recomputes every object ID from the objects it is given (the commit's, each
  tree's, each kept blob's, SHA-1 or SHA-256 as the repository uses) and imports the pack
  only when they chain to the commit the result names; a ref is then resolved to that
  commit on the sandbox's word, which the import records as such, while a full commit hash
  given as the ref is verified. The pin is that commit (SK-1). Signatures are recorded when
  a commit or tag carries one and shown, not required (open question 7). The import then
  validates the files as `from_archive` and the import do now (SK-6, SK-13: limits, paths,
  front matter), so the trusted side never runs git on a fetched object.
- MC-38. **New revisions.** A fetch is asked for: an admin's **Fetch** or the CLI's
  `fetch`; nothing fetches on a schedule (open question 5). A fetch whose commit an import
  already has adds nothing (`"unchanged": true`, as now). A fetch never moves a pin.
- MC-39. **The import pass and its cost.** Embeddings and the model pass (SK-29, SK-30)
  run as now when the source enables them (`model_pass`, off by default): control asks the
  runtime's model connection for them as it does for its folds, and their cost counts
  against the deployment's managed-records usage, shown on the Settings page, since a
  source belongs to no project. The crypto pack's pass is about 14,000 input and 6,000
  output tokens, and its embeddings about 73,000 tokens per model, once per snapshot
  (skills questions 13 and 14). A fetch's pass is bounded at 100,000 tokens and refused
  past it, the import kept without derived metadata.
- MC-40. **Licensing.** No license check exists for packs today, and none gates a fetch:
  packs stay in platform storage and are not redistributed (D30). The import's report
  names the pack's license file (`LICENSE*`, `COPYING*` at its top or in its directory)
  and its first line, or that it has none, and the page shows it beside the source.
- MC-41. **Pin and unpin.** Pinning a fetched revision is SK-4's pin, collisions and
  built-in hint included, now an admin's action in the app (MC-42). **Unpin** (new) removes
  a source from a project's set for runs started afterwards (SK-5); the project's overrides
  for its skills are kept for a later pin (SK-33); running runs keep their set. A pin and
  an unpin show the skills added, removed and changed, as `skills pin` does.

## Permissions, audit, undo and removal

- MC-42. **Admins only.** Every write of a managed record, a draft from the model, a
  fetch, a pin and an unpin is admin-only in the workspace (`require_admin`,
  `workspace/identity.py:115`), refused 403 to anyone else; members see the Settings page
  and the project pages read-only, credential metadata included. This adds to D104's list:
  pinning moves from the CLI to an admin; the skill settings (exclude, load at start) stay
  members'. The CLI and the file are the operator's (MC-7, MC-8).
- MC-43. **Audit.** Every change, refusal by a check, apply, detach, credential outcome and
  fetch outcome is an event in the control store in the change's own transaction: when,
  the actor (the workspace user and their Authentik `sub`, `cli:<name>`, or `file:<label>`
  with the file's digest), the way (`app`, `cli`, `file`), the operation, the record and its
  revisions before and after, and what changed, never a value or an envelope. No route or
  command updates or deletes an event. Each is also a log line (`managed change: …`), which
  reaches Loki on the cluster. An approval is not an event of the app's: when a state turns
  `served` because a policy revision, the ceiling or the source policy changed, control
  records that it observed it, with the revision. Classification acceptances name their
  user, which the workspace now relays to the worker as it relays answers (worker protocol
  21; D94 notes they name none yet).
- MC-44. **Undo.** The app and the CLI offer, for a record's latest change, its inverse as
  a new change, attributed and audited (`managed undo EVENT`): an unassign for an assign, a
  pin of the revision left for a pin, a restore of a disabled server. A removal and a
  credential change have no undo: the value is gone (MC-45).
- MC-45. **Disable and remove.** **Disable** a server: it is unassigned from every project,
  which each connector takes as a change of its inputs (fence, then replacement without it,
  CS-29); calls in flight finish on the old connection (CS-30); its credential and record
  stay, and **restore** assigns it again. **Remove** a server: as disable, then once no
  connector sandbox attaches its provider the registrar deletes the provider, and the
  record becomes a tombstone; the app lists the projects and running sessions affected
  before it asks to confirm, and says the policy entries are the operator's to remove and
  the credential is to be revoked upstream (MC-23). **Remove** a source: refused while a
  project pins it, naming the projects, unless the unpins are part of the change; its
  imports are kept, since run records name their revisions (SK-23); fetches stop.
  **Remove** a connector project: its connector goes as a dropped project's does (CS-25).

## The UI

- MC-46. **Settings → Connectors & skills**, a deployment-wide page beside the project's
  settings in the sidebar's footer, for every user, its controls for admins:
  - **Summary line:** counts by state ("2 awaiting policy approval · 1 awaiting credential
    · 1 fetch failed"), each a link to its rows.
  - **Servers:** one row per server: name, purpose, URL's host, auth mode and header names,
    credential ("set 15 Dec by alice, applied", or "awaiting credential"), the projects it
    is assigned to with each one's state, its owner ("file atlas-test", read-only), and
    Edit, Set credential, Classify, Disable, Remove. **Add server** opens a form: name, URL,
    MCP revision, auth mode, header names and their values (password fields, sealed on
    submit, never shown again), purpose, whether the index lists its tools one by one, and
    no projects by default. Once added, its row shows the approval panel: for each project
    it is assigned to, the policy entry and the command (MC-16), with copy buttons.
  - **Projects:** a table of the deployment's projects by servers: whether each is a
    connector project (with "3 of 8 slots"), a checkbox per assignment, and each cell's
    state; changing a checkbox asks to confirm, naming the project.
  - **Skill sources:** one row per source: name, host and path, ref, the latest fetched
    commit and when, its license line, the projects that pin it and at which revision,
    and Fetch, Edit, Remove. **Add source**: name, git URL, ref, directory, model pass on
    or off. A fetch shows its progress and then its report (skills added, removed and
    changed, excluded, broken links, hidden characters), the pack's text shown as text.
  - **Awaiting approval:** every pending approval of MC-13 in one list, with its change.
  - **Activity:** the events, newest first, filtered by record, actor or way, with Undo
    beside a latest change that has one.
- MC-47. **A project's Connectors page** (`views/McpServices.svelte`) gains, above its
  services, **Servers for this project**: the assigned servers with their states and, for
  admins, Assign (a picker of the managed servers, each with its state for this project)
  and Unassign; and a link to the Settings page. The rest is unchanged: states, canaries,
  checks, grants, classification review, turning a service off.
- MC-48. **A project's Skills page** (`views/SkillsPage.svelte`) gains, for admins, **Pin
  a source** (a source and one of its fetched revisions, with what changes against the
  current pin) and **Unpin** on each pinned source; members see them disabled with the
  reason, as other admin buttons are.

## Trust

- MC-49. **What changes in the threat model** ([threat model](../THREAT-MODEL.md)):
  - **A3 and the admin session.** An admin, or whoever holds an admin's session, can now
    from the browser: give a project a server its policy already admits, replace an
    approved server's credential (so that a project's calls authenticate as another account
    at the same approved host), accept classifications (as now), add a source on a listed
    host, pin its packs into projects (skill text in every later run's context, which
    grants nothing, SK-14, but can steer, T2), and spend on import passes within MC-39's
    bound. They cannot add a host, a server to a policy, a class's action or ceiling, a
    ceiling entry or a source host, read a credential, or reach the agent runtime. D54
    keeps no re-authentication (open question 9).
  - **Credentials.** A new path and a new key: the sealing key's private half is the
    manager's (Kubernetes) or the launcher's (a host), beside the gateway credentials they
    already hold; the manager's process now holds values briefly, where before only its
    init container did. A compromised control or workspace can replace an envelope with one
    of its own, as an admin could, and cannot open one.
  - **The fetch sandbox** moves git's exposure to an untrusted server off every trusted
    process, under tier 3 and the source policy; what it returns is checked against the
    commit (MC-37). The manager's listener gains two routes and one larger bound, reachable
    only with the manager's token.
  - **Z2 holds the managed records.** Control and the workspace can write them, as they
    write the skill and connector settings now; what any record can do is bounded by the
    policy, the floor and the ceiling the owners compile under, which Z2 cannot change.
    The events are not hash-chained (as the event store's residual).
  - **T8 is unchanged:** the agent runtime reaches no managed record, envelope, registrar
    or fetch sandbox.

## Migration

- MC-50. **From today's configuration**, keeping every assignment and pin (MC-30):
  - **Kubernetes.** The site generator writes the site's `[mcp_direct]` (`projects`,
    servers, their `projects`, `about`, `index`) and `[skills.packs]` as a managed file,
    label `site`, into control's Secret, which control applies at each start, so the records
    are file-owned and shown read-only (MC-8). Today's provider (`provider`,
    `provider_secret`, the init container) is adopted: the server names it, and its
    credential is `external`, "managed by the operator's Secret", with no rotation in the
    app until the operator sets one through the managed records, after which the registrar
    updates the provider and the operator drops `provider_secret` and the init container. A
    pack the site names becomes a source, owned `site`, fetched once the source policy lists
    its host, and pinned in the projects whose `skills` name it after its first fetch, as
    `up` pins on a host. The per-project anchor claims are replaced by slots (MC-28): the
    first start with slots replaces each connector, which holds no state, and the site's
    README gives the command that deletes the old claims.
  - **A host.** `up` applies the launcher config's `[mcp_direct]` and `[skills.packs]` as
    the file `launcher`; `provider_env_file` keeps registering its provider, an `external`
    credential.
  - **CLI-pinned packs.** Each source name with imports becomes a source record (git with
    its recorded origin and ref, or archive), owned `interactive`, its imports its fetched
    revisions and its pins as they are; an archive source's next revision is a new
    archive (MC-34).

## Amendments to other specs

- [Connector sandboxes](connector-sandboxes.md): CS-21, the projects and their servers
  come from the managed records (MC-25), the configuration's keys being one file's records;
  CS-22, a server awaiting its classification is admitted for listings only (MC-31); CS-27,
  connector projects without a redeploy, within the deployment's projects (MC-27); CS-20,
  the reasons of MC-15 in control's status; CS-39, anchor slots (MC-28); open questions 6
  and 11 answered as MC-25 and MC-27 say.
- [Skills](skills.md): SK-2, the platform fetches packs in fetch sandboxes (MC-36); SK-28,
  the launcher's packs as the file `launcher`; pins become admin actions in the app, and
  unpin is new (MC-41, MC-42).
- [Kubernetes runtime bootstrap](kubernetes-runtime-bootstrap.md): the manager also owns
  fetch sandboxes (`ss-fetch-[0-9a-f]{10}`), is the registrar, and holds the sealing key.
- [Policy](../POLICY.md) and [MCP connectors](../MCP-CONNECTORS.md#classification-files):
  `classification: accepted` (MC-32).
- D104: the admin-only actions of MC-42. D73 is kept: policy revisions enter the store
  only by the operator's command.

## Acceptance fixtures

Scripted unless marked; fakes stand for OpenShell and the servers, and every credential is
synthetic.

| | Given | When | Then |
| --- | --- | --- | --- |
| F1 | An admin, a member and a server form | Each adds a server through the API | The admin's is stored, assigned to no project, with an event naming the user and `app`; the member's is 403 |
| F2 | The same server added by the app, the CLI and a file | Each is read back | One record shape, the same states and events but the way; the file's is owned `file:<label>` and read-only to the app and the CLI until detached |
| F3 | A file listing two servers, one already applied | `apply --dry-run`, then `apply`, then `apply` again | The dry run lists one addition and changes nothing; the apply adds it; the third changes nothing; dropping a server from the file removes it at the next apply, and never an interactive record |
| F4 | A credential typed in the app, and one read by the CLI from a file | Each is stored | The store, the workspace's and control's logs, the events and every answer hold no value; the envelope opens only with the registrar's key and only for its server and write ID; a CLI given a value as an argument is refused |
| F5 | A pending envelope | The registrar polls | The provider is created with a generated profile, the envelope deleted, the state `applied` with the provider's revision; each connector attaching it is attached again |
| F6 | A server assigned to project P whose policy does not declare it | The owner compiles P's fence | P's state is `awaiting_policy` with the entry and command; no run of P is offered its tools; after `policy add` with the entry the next poll serves it, and control records the observed approval |
| F7 | A server the ceiling's `mcp_servers` omits, and one on the floor | The owner compiles | `awaiting_ceiling` and `refused_floor`, nothing compiled for either |
| F8 | A served server | An admin assigns it to project Q, whose policy declares it | Q's connector is made within a poll and a replacement, with no restart of control, the manager or the workspace |
| F9 | A server approved, without a classification | Its connector runs | Canaries and the check list it; no run is offered its tools; after an admin accepts a hints draft for P, P's runs are offered the classified tools |
| F10 | A source on a host the source policy lacks | An admin adds it and asks a fetch | `awaiting_source_host`; no fetch sandbox is made |
| F11 | A fetch result whose kept blob or tree does not chain to its commit | Control verifies it | The import is refused and the fetch `failed`, nothing kept |
| F12 | A fetched revision | An admin pins it in P, then unpins it | Runs started after the pin get its skills, after the unpin not; a run started between keeps them; overrides survive |
| F13 | A server assigned to two projects with runs in flight | An admin removes it | Each connector is fenced and replaced without it, the calls in flight finish, then the provider is deleted; undo is not offered |
| F14 | The site's `[mcp_direct]` of today | Control starts with the generated file | The same projects, servers and provider as before, file-owned, the credential `external` |
| F15 (`worker`, cluster) | A fetch sandbox against a public repository, and the Kata nodes | A fetch | Only upload-pack to the listed host leaves the sandbox; the result is verified and imported; the sandbox is deleted and unbound |

## Lanes

Each lane leaves the tree working, with its tests and the docs it changes. Sizes are
product code without tests: S under 300 lines, M 300 to 600, L 600 to 800.

| Lane | What | Tests | Size |
| --- | --- | --- | --- |
| M1 | Managed records, operations, events and states (`orchestrator/managed/`, the store migration); the harness CLI and `apply` with dry runs and owners; migration from the configs (MC-1 to MC-11, MC-43, MC-44, MC-50); the owners still read their configs, so nothing changes yet but the records | F1 (API), F2, F3, F14 | L |
| M2 | Owners and control follow the records: control's connectors, the manager's and the launcher's polls, the reasons in the status, the manager's worker client, anchor slots (MC-25 to MC-28) | F6, F7, F8 with the fake CLI | L |
| M3 | Credentials: the sealing key, envelopes, the registrar on both owners, generated profiles, rotation and removal (MC-18 to MC-24, MC-45) | F4, F5, F13 | M |
| M4 | Classification of a new server: listings only, `classification: accepted`, drafts from hints or the model, per-project acceptance (MC-31 to MC-33) | F9 | M |
| M5 | Skill sources: the source policy, fetch sandboxes, verification, the pass's budget, the license line, unpin (MC-34 to MC-41) | F10, F11, F12 | L |
| M6 | The workspace: admin routes, WebCrypto sealing, the Settings page and the project pages (MC-42, MC-46 to MC-48) | F1 in the browser; vitest for states and the sealing | L |
| M7 | Labs: babbage, then the cluster | F15; a rotation on real OpenShell; a slot change on the cluster | Lab |

M1 first; M2 and M5 after it, independently; M3 and M4 after M2; M6 grows with each, its
first part (read-only page) after M1; M7 last. Until M2 the records change nothing a run
sees, so M1 can merge on its own.

## Open questions

Each is decided here as the safer option, to be confirmed:

1. **Sealing in the browser and the CLI** (MC-19), so the workspace and control never hold
   a value; sealing on receipt in the workspace would be simpler and leave the value in a
   Z2 process.
2. **The registrar is the runtime manager** (MC-20), which already holds the gateway's
   rights; a registrar of its own would hold the same rights in a second Pod.
3. **One provider per server**, shared by its projects (CS-6); a credential per project is
   later, with per-project providers.
4. **A new server serves no tool until a classification is accepted** (MC-31), rather than
   its hints deciding meanwhile.
5. **No scheduled fetches** (MC-38): an admin asks; a schedule would fetch from a server
   nobody is watching.
6. **The model pass is off by default** for a source (MC-39), its cost the deployment's,
   bounded per fetch.
7. **Signatures are recorded, not required** (MC-37); a source naming allowed signing keys
   is later.
8. **File-owned records are read-only** in the app and the CLI until detached (MC-8),
   rather than a warning before a change that the next apply would undo.
9. **No re-authentication** for credential changes and removals, as D54 decides for
   approvals; the audit and the session limits are the controls.
10. **Removal deletes the provider** after the drain (MC-45); disable keeps it, restorable.
11. **Anchor slots rendered ahead** (MC-28), rather than giving the manager a right to
    create claims.
12. **The fetch sandbox's image**: the `minimal` research image with conda-forge's git,
    called as a process (GPL-2.0, as research images carry it), rather than adding git to
    a trusted image.
13. **Public repositories only in Kubernetes** (MC-36); a source credential would be a
    provider bound to the source's host, later.
14. **Deployment projects still need a redeploy** (MC-27), the lane of CS-27 apart.

## Sources

[Connector sandboxes](connector-sandboxes.md), [skills](skills.md), [MCP
connectors](../MCP-CONNECTORS.md), [Kubernetes bundle](../KUBERNETES-BUNDLE.md) (the
direct MCP path, connector sandboxes, login through Authentik, adding a project),
[policy](../POLICY.md), [policy middleware](../POLICY-MIDDLEWARE.md), [threat
model](../THREAT-MODEL.md), [workspace](../WORKSPACE.md), [skills as built](../SKILLS.md),
[decisions](../DECISIONS.md) (D30, D47, D54, D57, D73, D94 to D99, D103, D104), the owner's
requests of 2026-12-14 and 2026-12-15 and decisions of 2026-12-15, and the code at
`c219b2f8` as referenced.
