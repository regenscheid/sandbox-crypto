<!-- SPDX-License-Identifier: MIT -->
# Managed connectors and skills: servers, sources, projects and pins from the app, a CLI or a file

Status: Decided by the owner on 2026-12-15 ("accept the defaults and build it"), with the open questions below as proposed; being built, lanes M1 to M8. Lane M1 is built ([as built](#m1-as-built)): the records, their operations, events and states, the harness CLI with `apply`, and the migration from the configurations. Lane M2 is built ([as built](#m2-as-built)): control and the owners of connector sandboxes follow the records, within the deployment's projects, with the reasons in control's status and anchor slots. Lane M3 is built ([as built](#m3-as-built)), with its three reviews' fixes: the sealing key, envelopes, the registrar on both owners, generated profiles, rotation and removal; the registrar has not run on real OpenShell (M8). Lane M4 is built ([as built](#m4-as-built)): `classification: accepted`, servers awaiting their classification held for listings only, drafts from a listing's hints and their acceptance per project, and the operator's approvals control observes as events; a draft by a model from the app is not built. Lane M5 is built ([as built](#m5-as-built)): the helper policy, fetches and fetch sandboxes, rendered by a site's `[fetches]`, the check of a fetch's result, the pass's budget, the license line, pin and unpin; the fetch sandboxes have not run on a cluster (M8). Lane M6 is built ([as built](#m6-as-built)): the workspace's admin routes, the browser's WebCrypto sealing (vectors Python makes and opens, which the browser's code makes byte for byte), Settings → Connectors & skills and the projects' Connectors and Skills pages, which, once M7 was built, show each OAuth server's connection and offer Connect, Reconnect and Disconnect (lane M6b, [wired](#m7-as-built)). Lane M7 is built ([as built](#m7-as-built)), with its three reviews' fixes and the owner's decision of 2026-12-15 that a disconnect revoke the grant (MC-57's option C): the connector auth service, its discovery and registration, a redirect URI a server, the attempt and its callback, bound to the session that began it, auth sandboxes, the registrar's refresh with the refresh token sealed in control, pushed at quiet moments onto a stable placeholder, the scope and reconnect states, and disconnect, which revokes the grant (RFC 7009); lab F22 confirmed the stable placeholder and the push on OpenShell 0.1.12 with the VM driver, and nothing else of it has run against a real authorization server or OpenShell (M8). It answers the owner's request of
2026-12-14 and 2026-12-15 for "a coherent interface for adding connectors and skills,
globally and per-project", where "the servers and sources [are] addable from the app, too".
It carries four owner decisions of 2026-12-15, marked where they apply: the app adds and
stores, and anything that widens policy waits for the operator's approval
([MC-12](#approval-what-the-app-does-alone-and-what-waits-for-the-operator)); the app,
a CLI and a declarative file are three equal ways to make every change
([MC-5](#three-ways-to-make-a-change)); OAuth with dynamic client registration is a mode of
its own, beside a token in a header; and each server has one connection for the whole
deployment ([MC-51](#oauth-connections)). It proposes amendments to the [connector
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
  `:561-605`), and the manager never sees the values. OAuth is not built: the connector
  auth service and its flow were designed for the retired MCP proxy (D66, [MCP
  connectors](../MCP-CONNECTORS.md#oauth-flow-mcp-2025-11-25), "Not built yet").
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
its credentials (Cloudflare Access client id and secret headers, a bearer token, or, "for
something like MCP servers, … Oauth flows, probably"), a purpose and its tools' effect
classes; (R2) choose which projects get connectors and which
servers each gets, taking effect without a redeploy; (R3) add a skill-pack source (a git
repository at a URL and ref), fetch it and its new revisions, and pin or unpin a revision
in a project; (R4) see it all on one deployment-wide page under Settings, "Connectors &
skills", and per project on its Connectors and Skills pages. (R5) The owner is still
testing: nothing is enabled in bulk on existing projects.

## The design in brief

```text
 web app (admin) ─┐                     ┌─► control: serves runs, status, the owners' reads
 CLI (operator) ──┼─► managed-records ──┤
 file (operator) ─┘   API, one store    ├─► registrar (manager / launcher): provider per server,
   same checks,       (control store)   │   OAuth exchange and refresh watch
   audit, states                        ├─► owners (manager / launcher): connector sandboxes,
                                        │   fetch and auth sandboxes, at each poll
                                        └─► states shown back: "awaiting policy approval" …
 admin's browser ─► authorization server ─► workspace callback ─► registrar (OAuth, MC-51)
 operator: policy add / ceiling / helper hosts ──► the bounds the owners compile under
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
| Server | Name (a policy server name, a label value), URL, MCP revision, auth mode (`headers`, `bearer`, `oauth`, `none`, MC-24), each credential header with its scheme and the provider key it takes, for `oauth` the scopes asked, provider name (`ss-mcp-<name>` unless adopted, MC-50), purpose (at most 200 characters), whether the index lists its tools one by one, revision, owner (MC-8) | Control (index, status), owners (fence inputs), workspace |
| Credential | Server, the key names, state (`pending`, `applied`, `failed`, `external`), the sealed envelope while pending (MC-19), its digest, the sealing key's ID, who set it and when, when it was applied and the provider's revision | Registrar (envelope), everyone else (metadata) |
| Connection | For an `oauth` server (MC-51): state (`awaiting_connection`, `connecting`, `connected`, `scope_needed`, `reconnect_needed`), the authorization server's issuer, the client ID registration gave, the scopes granted, the access token's expiry as the gateway reports it, who connected it and when; never a token | Registrar, control (status), workspace |
| Connection attempt | The `state` value's SHA-256, the PKCE verifier and later the code, sealed (MC-19), the authorization URL, who began it and by which way, and its expiry (10 minutes) | Workspace (callback), registrar |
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
  `kubectl exec`'s standard input. A file names its credential files; `apply` seals them
  and stores only the envelopes; the file itself never holds a value, and one that does is
  refused. An `oauth` server takes no credential from any way: it is connected by signing
  in, which `managed connect` starts from the CLI (MC-55).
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

[servers.example-oauth]                     # waits as awaiting_connection until connected
url = "https://mcp.example.org/mcp"
revision = "2025-11-25"
auth = "oauth"                               # scopes: as the server asks, unless listed
about = "An example server behind OAuth"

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
| A skill source on a git host the helper policy does not list (MC-35) | A fetch sandbox reaches only listed hosts | A new revision of the helper policy: `sandbox-science-worker policy add --helpers` (a host: `[skills] source_hosts` and `up`) |
| An `oauth` server whose discovery, registration, token or revocation endpoints are on hosts the helper policy does not list (MC-52) | An auth sandbox reaches only listed hosts | The same helper policy, its `auth` rules (a host: `[mcp_direct] auth_hosts` and `up`) |
| An `oauth` server's token endpoint, which the gateway must reach to refresh (MC-56) | The gateway's own egress | The OpenShell gateway's network rules, the operator's outside this bundle |
| More connector projects than `max_connectors` | Each costs a sandbox and, in Kubernetes, an anchor slot pair (MC-28) | `[connectors] max` and a render (a host: `[mcp_direct] max_connectors` and `up`) |
| A server's auth mode, header names or schemes | The policy's `auth` names them | A policy revision, as the first row |

  The targets file needs no change for a server: it names the middleware's registration
  and the platform's endpoints, not servers. Declaring a server also puts its host on the
  floor for research code's generic egress ([policy](../POLICY.md)), which the app's
  proposal says.
- MC-14. **What the app does alone**, since it widens no bound: assign to a connector
  project a server its policy in force declares and the floor and ceiling admit, and
  unassign one; make a deployment project a connector project within `max_connectors`, or
  stop one; set or rotate a credential of a server; connect, reconnect, re-consent or
  disconnect an `oauth` server once its hosts are approved (MC-51); change a server's
  purpose and index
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
  `awaiting_auth_hosts` (an `oauth` server's discovery stopped at a host the helper policy
  does not list, which it names), the connection's `awaiting_connection`, `scope_needed`
  and `reconnect_needed` (MC-51 to MC-58),
  `awaiting_classification` (MC-33), `off` (the project's user turned it off), `served`,
  and CS-20's `connector_unavailable`; a connector project waiting for an anchor slot is
  `awaiting_slot` (MC-28). A source is `awaiting_source_host` until the helper policy lists
  its host. A record is never marked approved by anyone: it is served once the
  inputs the owners compile admit it.
- MC-16. **The exact change.** An `awaiting_policy` state comes with the policy entry the
  server needs (`mcp.servers.<name>` with its URL, revision, its `auth` naming the server's
  provider, which the policy already takes (`policy/model.py:423-447`): `headers` whose
  values are `[<scheme> ]${provider:<provider>.<KEY>}`, `mode: bearer`, or `mode: oauth`
  with `registration: dcr` and `refresh: gateway`; `classification: accepted`, MC-32, and no
  tool rule), the project, the policy revision in force it was compared with, and the
  command to approve it, filled in from the deployment's command forms, which the site
  generator and the launcher write into control's settings (`approval_commands`). The other
  states say which file or setting to change. The app offers them to copy; it runs nothing.
- MC-17. **Nothing reaches an agent before approval.** A run is offered a server's tools
  only when its project's connector serves it (`served`), which needs its policy, the floor
  and the ceiling to admit it, a credential applied or a connection `connected`, and a
  classification in force (MC-33).
  A source's skills reach a run only through a pin of a fetched revision; a source awaiting
  its host has none.

## Static credentials

- MC-18. **The path.** For a `headers` or `bearer` server (MC-24), a credential is typed
  once into the app's form, or read from a file or the environment by the CLI (MC-9); it is
  sealed where it is entered, stored only as an envelope, opened only by the **registrar**,
  which puts it into the gateway's provider store, and then the envelope is deleted:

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
- MC-24. **Modes.** A server has one: `headers`, one or more headers each with the provider
  key it takes, as Cloudflare Access's two (crypto-research-mcp, the first server the owner
  uses, is one); `bearer`, an API key or token in one header the admin names,
  `Authorization` by default, with an optional scheme such as `Bearer`, which the generated
  profile declares and the connector's client sends as `<scheme> <placeholder>` (today it
  sends the placeholder alone, [MCP connectors](../MCP-CONNECTORS.md#not-built-yet));
  `oauth` (MC-51); and `none`. `headers` and `bearer` take static values by this section's
  path, `oauth` tokens by MC-51 to MC-60's. Each server has one provider, shared by its
  projects' connectors (CS-6), and one credential or connection for the whole deployment
  (MC-51).

## OAuth connections

- MC-51. **Owner's decisions (2026-12-15).** "initially, I'm going to use my mcp portal
  through cloudflare. I could imagine things like Github in the future. I think we can
  assume automatic registration for now, or an API key in a header (which might require
  admin-side configuration)." And: "yes, one connection/credential per server for the whole
  deployment." So a server that signs in is `oauth`, with dynamic client registration
  only; one with a static key is `headers` or `bearer`, its header named by the admin
  (MC-24); the owner's Cloudflare portal stays `headers` with its Access service token.
  Each server has **one connection for the whole deployment**, made by an admin and
  shared by every project given the server, through its one provider. Pre-registered
  clients (a client ID and secret an admin enters, as GitHub's OAuth apps need), client ID
  metadata documents, and connections per person or per project are later.
- MC-52. **The connector auth service** (D66's, carried from the retired proxy to connector
  sandboxes) has three parts. The workspace serves the start (`POST
  /api/v0/managed/servers/{server}/connect`, admin-only) and the callback (`GET
  /api/v0/managed/oauth/callback`) on its public origin, which is the redirect URI (on a
  host its loopback address, which MCP allows without TLS). The registrar (MC-20), the
  runtime manager in Kubernetes and the launcher on a host, opens the sealed verifier and
  code, has the token request made, hands the tokens to the gateway and watches their
  refresh. The requests to the server's and the authorization server's endpoints are made in
  Kubernetes by an **auth sandbox** per job (`ss-auth-<10 hex>`), which the runtime manager
  makes, binds and deletes as it does a fetch sandbox (MC-36), compiled from the helper
  policy's `auth` rules (HTTPS to the listed hosts only), since no trusted Pod reaches the
  internet ([bundle](../KUBERNETES-BUNDLE.md#explicit-network-authority)); on a host the
  launcher makes them itself, to hosts `[mcp_direct] auth_hosts` lists. Nothing runs in the
  browser but the authorization server's own sign-in page, and nothing in control.
- MC-53. **Discovery and registration** (MCP authorization 2025-11-25). Once the server's
  policy entry is approved, an auth job calls the server without a token and reads the
  resource metadata `WWW-Authenticate` names, else the well-known path (RFC 9728); reads
  the authorization server's metadata it names (RFC 8414, or OpenID discovery); and
  registers a client (RFC 7591) with the redirect URI, the `authorization_code` and
  `refresh_token` grants and, where the server allows, `token_endpoint_auth_method: none`.
  Every answer is untrusted JSON, bounded and checked; every URL is HTTPS; an
  authorization server counts only when the server's metadata names it. A host the helper
  policy does not list stops discovery as `awaiting_auth_hosts`, naming it. The client ID,
  and a client secret if one is issued (sealed, MC-19), are kept with the connection; a
  registration access token is dropped.
- MC-54. **The flow.** Starting a connection makes an attempt: a random `state`, kept as its
  SHA-256; a PKCE verifier, sealed to the registrar's key, and its S256 challenge; the
  scopes the server asks (`WWW-Authenticate`'s `scope`, else the metadata's
  `scopes_supported`) unless the record lists its own; and `resource`, the server's
  canonical URI (RFC 8707). The admin's browser opens the authorization URL, signs in and
  consents, and is sent back to the callback with `code` and `state`. The workspace takes
  a callback only in an admin's session, and only for an open attempt within its 10
  minutes, used once, whose issuer matches when the server sends `iss` (RFC 9207); it
  seals the code at once and answers a page that says the connection is being completed,
  never echoing the code. The registrar then opens verifier and code and has the auth
  sandbox (on a host, the launcher) make the token request (`authorization_code`,
  `code_verifier`, `redirect_uri`, `resource`): the exchange is never the browser's. It
  creates the server's provider with the access token and its expiry, and configures the
  gateway's refresh with the refresh token, the client ID (and secret), `resource` and
  `token_endpoint_auth_method`, every value in the commands' environments
  (`--secret-material-env`), then deletes the sealed verifier and code. The connection is
  `connected`, with the scopes granted. *As decided 2026-12-15 (MC-57's option C):* no
  gateway refresh is configured; the refresh token is sealed in the job to the registrar's
  key and kept by control, and the access token's expiry with it.
- MC-55. **Three ways.** The file and the CLI declare an `oauth` server like any other;
  signing in is a person's. `managed connect SERVER` makes the attempt and prints the
  authorization URL and its expiry; whoever opens it must be signed in to the workspace as
  an admin, since that browser carries the code to the callback; `--wait` waits for
  `connected` or the failure. A file-declared server waits as `awaiting_connection` until
  someone connects it from the app or the CLI; an apply never connects, reconnects or
  disconnects. The attempt records who began it and by which way, and the callback who
  completed it.
- MC-56. **Where tokens live.** The access token is the server's provider credential, in
  the gateway's store, a placeholder in connector sandboxes only. *Amended 2026-12-15 by
  the owner* (who asked that a disconnect revoke the grant, and chose, given the trade-off,
  that the platform hold the refresh token, sealed, and revoke it; MC-57's option C): the
  refresh token is sealed to the registrar's key in the auth job that got it and kept by
  control (`managed_connections.refresh`), as a client secret and M3's static credentials
  are: sealed, overwritten when cleared, its associated data binding the deployment, the
  server, the grant, the issuer, the client, the token and revocation endpoints, the
  redirect URI and the resource, and opened only in the registrar's hardened job process,
  to refresh and to revoke. A client secret is kept sealed alike. Each server's generated
  profile declares one credential (`auth_style: bearer` in `Authorization`) with a stable
  placeholder (`stable_placeholder: true`) and the external refresh strategy (`refresh:
  {strategy: external}`: OpenShell's lint refuses a stable placeholder with a refresh of
  the gateway's own, lab F22), and no endpoint, the policy binding its host (D57). Tokens are never in clear in the browser (it carries only the code,
  through the redirect), the workspace or control (the sealed verifier, code and refresh
  token; the code in the workspace's memory as it arrives), the store's backups, a log or
  an event, the agent runtime or a research sandbox. The auth sandbox holds one job's
  values, and is deleted after it. *Before the amendment:* the gateway held the refresh
  token as its refresh material and nothing here read it back (option A), which left
  nothing of ours able to revoke the grant.
- MC-57. **Keeping tokens fresh.** Access tokens often last an hour, and a provider update
  closes every established connection of every sandbox it is attached to (CS-31), so a
  refresh must not cost the connectors their calls every hour.
  - *What OpenShell 0.1.12 offers* (profiles doc, "Refresh Metadata", "Configure Credential
    Refresh", "Keep an Externally Updated Placeholder Stable", "Runtime Limitations"): the
    gateway mints with `oauth2_refresh_token` before expiry (`refresh_before`), stores a
    rotated refresh token itself, and takes `resource` and `token_endpoint_auth_method:
    none`; across its automatic refresh and `provider refresh rotate`, "running workloads
    keep the same opaque credential handle while the short-lived token changes", while
    `refresh configure` starts a new authorization epoch, after which handles in running
    processes fail closed. A failure carries a recovery action (`retry`, `reauthorize`,
    `fix_configuration`, `investigate`), and `reauthorize` is parked until a new grant. An
    external updater may use `provider update` on a credential with `stable_placeholder:
    true`, which keeps one placeholder across value-only updates; after an ordinary update
    a process must start again to use the new value.
  - *What is not known:* the lab of 2026-11-28 (0.1.10, VM driver) found the closing for
    `provider update`; whether a gateway refresh or rotation closes connections too is
    neither documented nor tested.
  - *Options.* (A) **The gateway refreshes** (recommended): nothing of ours holds a refresh
    token after the exchange, no process restarts at a refresh, and the gateway's status
    gives `reconnect_needed`. (B) The auth service refreshes and runs `provider update`,
    D66's external strategy, whose proxy-era answer was a new upstream process at each
    update (the "upstream-worker swap"); here that means attaching every connector of the
    server again each hour, its calls in flight lost (CS-34: a read sent once more, an
    effect stopping its attempt); kept for a token endpoint the gateway cannot use. (C) As
    B, with `stable_placeholder`: no restart, but the refresh token on our side and the same
    unknown as A. (D) A token injector of our own, the connector or a proxy holding the
    token: a real token in a sandbox or a new trusted hop, against the connectors' first
    goal ([MCP connectors](../MCP-CONNECTORS.md#goals)); rejected.
  - *Recommendation:* A; and, if the lab shows that a refresh closes connections,
    **quiet-moment rotation**: the profile's `refresh_before` is short (2 minutes), and from
    15 minutes before expiry the registrar asks control to pause new calls to the server's
    connectors (they wait within `CONNECTOR_WAIT`, CS-34) and waits up to 60 s for the
    relays in flight to end; if they do, it runs `provider refresh rotate --wait`, attaches
    again any connector that dropped and lets calls resume, a pause of seconds an hour; if
    not, it lets calls resume and tries again later in the window, rotating at its end
    whatever is in flight. Without a drop the gateway's own refresh is left alone.
  - *Decided 2026-12-15 by the owner: C.* A disconnect is to revoke the grant, which A
    cannot do: under A only the gateway holds the refresh token, OpenShell 0.1.12's
    `provider refresh delete` revokes nothing upstream, and a sealed copy of ours would go
    stale at the gateway's first rotation of it. So the registrar refreshes, at quiet
    moments: the server's new calls paused and those in flight drained; the
    `refresh_token` grant asked at the pinned token endpoint with the client's
    authentication, by its auth job; the new access token pushed with `provider update`
    onto a credential with `stable_placeholder: true`, its value in the command's
    environment alone, so that running processes keep one placeholder and resolve the new
    value; a refresh token the server issued in place of the old sealed and stored; the
    pause held until the sandboxes have applied the new value, then ended. Lab F21's
    findings and its corrections hold of this push as of the gateway's own refresh; the
    trade-off is that a refresh token now lives sealed on our side, as M3's static
    credentials do.
  - *Confirmed by lab F22* (OpenShell 0.1.12, VM driver, 2026-12-15,
    `.agents/labs/f22-stable-placeholder-2026-12-15.md`): `stable_placeholder: true` is a
    field of each credential in the profile, with no CLI flag, and lint refuses it with a
    refresh of the gateway's and takes it with `refresh: {strategy: external}`; the
    placeholder is one string in every process and survives updates, and a running
    process's new connections carry the new value from the sandbox's apply, with no restart
    and no attach again, for an endpointless profile bound by `credential_binding`, in
    `Authorization: Bearer` and in a header of its own, over REST and MCP. At the apply
    (2.8 to 5.7 s after the update there) the proxy closes the established connections that
    carried the old value, long calls and idle keep-alives alike, and a request racing it
    fails, dropped or its answer cut; connections that carried no such value stay open, the
    provider's other keys' too. `provider update --wait` returns 0.03 to 0.21 s after the
    apply, the old connections already closed. So the push is `provider update
    ss-mcp-<server> --credential OAUTH_ACCESS_TOKEN --credential-expires-at
    OAUTH_ACCESS_TOKEN=<expiry> --wait`, the refreshed key alone with its expiry, and the
    quiet moment is: new calls paused, those in flight drained, the push, and the calls let
    go as soon as `--wait` returns, which replaces a hold of 15 s past the settings poll.
    Option B's switch, each connector attached again after each update, is gone; the
    connectors' client still reopens a connection the proxy closed. Each push moves its
    provider's `resource_version` by one, which is not drift.
  - *Lab checks* (lane M8): whether a gateway refresh or rotation closes attached
    sandboxes' connections, on the VM driver and on Kubernetes; whether a running process's
    placeholder resolves the new token; whether refresh works for an endpointless profile
    bound by the policy's `credential_binding`; whether the gateway reaches the token
    endpoint in the cluster; and the Cloudflare portal's registration, `resource` and
    refresh-token rotation. *Labs F21 and F22 answered the first three on the VM driver;
    what remains is in [M7 as built](#m7-as-built).*
- MC-58. **Missing scope, expiry and revocation.** A call answered 403 with
  `WWW-Authenticate: Bearer error="insufficient_scope"` fails for the agent as the server's
  error (`insufficient_scope`) and is not retried; the connector reports the scopes asked (a
  new callback on its channel naming the relay, CS-12), and the connection becomes
  `scope_needed`, listing them. An admin re-consents in the app (Reconnect, asking the union
  of scopes): a new flow and a new `refresh configure`, whose new epoch has the owner attach
  each connector again. Nothing re-authorizes on its own (D66: step-up stays a person's). A
  refresh the gateway parks as `reauthorize` (a revoked or expired refresh token) or
  `fix_configuration` (the client refused) makes the connection `reconnect_needed`, which
  the registrar reads from `provider refresh status` at its poll and the app shows; the
  access token works until it expires, then calls fail closed and the run's index names the
  server unavailable. A 401 on a call has the registrar rotate once, and a failed rotation
  is `reconnect_needed`. Reconnecting is the flow again, with a new registration when the
  old client is refused. *As built, with MC-57's option C:* Reconnect asks the scopes an
  admin ticks, not the union of itself (the review's M4); its access token updates the
  provider onto its stable placeholder, with its expiry, so that no connector is attached
  again (lab F22), and the old
  grant is revoked once the new one is installed; it is the registrar's own refresh that a
  refused grant or client (`invalid_grant`, `invalid_client`) makes `reconnect_needed`,
  and a 401 asks one refresh of it.
- MC-59. **Disconnect.** An admin disconnects a server: the registrar has its refresh token
  revoked (RFC 7009) through an auth job when the metadata names a revocation endpoint, and
  says so when it does not; deletes the refresh configuration and, once no connector
  attaches it, the provider (MC-45); the connection returns to `awaiting_connection`.
  *As decided 2026-12-15 (MC-57's option C):* the server's calls paused and drained first,
  the refresh token revoked with `token_type_hint=refresh_token` at the pinned revocation
  endpoint with the client's authentication, the sealed token overwritten, and the outcome
  kept and shown, never silent ("not revoked: the authorization server has no revocation
  endpoint", or the error), so that the owner can revoke at the provider instead (the
  Cloudflare portal's Sign out, say). A reconnect revokes the old grant once the new one is
  installed, and a server removed or changed is revoked as a disconnect's.
- MC-60. **Audit.** Events (MC-43) record each attempt begun (who, which way), each
  callback (the session's user, the outcome), each exchange (issuer, client ID, scopes
  granted, expiry), each refresh failure the registrar reads (recovery action and failure
  code), each scope request, reconnect and disconnect; never a token, code, verifier,
  `state` or client secret. The authorization server keeps its own record of the grant.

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
| Auth sandboxes (MC-52) | Runtime manager | None, as fetch sandboxes | The launcher makes the requests itself |
| Policy, ceiling, helper policy, `max` | The operator | The operator's `kubectl exec` and the render | Files and `up` |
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
- MC-35. **The helper policy.** The hosts the runtime manager's helper sandboxes may reach
  are the operator's **helper policy**: a policy file of the strict dialect with
  `defaults.action: deny` and two sets of rules for exact hosts, `operation: git` with
  `git_service: upload-pack` for skill sources (MC-36), and HTTPS `GET` and `POST` for
  OAuth discovery, registration, token and revocation endpoints (`auth`, MC-52). It is
  stored by `sandbox-science-worker policy add --helpers` and compiled under the floor and
  the pool ceiling, each helper sandbox with its own kind's rules for the hosts its job
  needs. In Kubernetes the site's `[skills] source_hosts` and `[mcp_direct] auth_hosts`
  write the first revision; on a host those keys are the lists, and `up` the approval
  (MC-13).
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
  a commit or tag carries one and shown, not required (open question 10). The import then
  validates the files as `from_archive` and the import do now (SK-6, SK-13: limits, paths,
  front matter), so the trusted side never runs git on a fetched object.
- MC-38. **New revisions.** A fetch is asked for: an admin's **Fetch** or the CLI's
  `fetch`; nothing fetches on a schedule (open question 8). A fetch whose commit an import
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

- MC-42. **Admins only.** Every write of a managed record, a draft from the model, a fetch,
  a pin, an unpin, and connecting, reconnecting or disconnecting a server is admin-only in
  the workspace (`require_admin`, `workspace/identity.py:115`), refused 403 to anyone else;
  members see the Settings page and the project pages read-only, credential metadata
  included. This adds to D104's list: pinning moves from the CLI to an admin; the skill
  settings (exclude, load at start) stay members'. The CLI and the file are the operator's
  (MC-7, MC-8).
- MC-43. **Audit.** Every change, refusal by a check, apply, detach, credential outcome and
  fetch outcome is an event in the control store in the change's own transaction: when,
  the actor (the workspace user and their Authentik `sub`, `cli:<name>`, or `file:<label>`
  with the file's digest), the way (`app`, `cli`, `file`), the operation, the record and its
  revisions before and after, and what changed, never a value or an envelope. No route or
  command updates or deletes an event. Each is also a log line (`managed change: …`), which
  reaches Loki on the cluster. An approval is not an event of the app's: when a state turns
  `served` because a policy revision, the ceiling or the helper policy changed, control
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
  connector sandbox attaches its provider the registrar deletes the provider (for an `oauth`
  server after MC-59's disconnect), and the record becomes a tombstone; the app lists the
  projects and running sessions affected before it asks to confirm, and says the policy
  entries are the operator's to remove and the credential is to be revoked upstream (MC-23).
  **Remove** a source: refused while a project pins it, naming the projects, unless the
  unpins are part of the change; its imports are kept, since run records name their
  revisions (SK-23); fetches stop. **Remove** a connector project: its connector goes as a
  dropped project's does (CS-25).

## The UI

- MC-46. **Settings → Connectors & skills**, a deployment-wide page beside the project's
  settings in the sidebar's footer, for every user, its controls for admins:
  - **Summary line:** counts by state ("2 awaiting policy approval · 1 awaiting credential
    · 1 fetch failed"), each a link to its rows.
  - **Servers:** one row per server: name, purpose, URL's host, auth mode and header names,
    credential ("set 15 Dec by alice, applied", or "awaiting credential") or connection
    ("connected 15 Dec by alice; scopes read; token refreshed 14:02", or "reconnect
    needed: the refresh token was refused"), the projects it is assigned to with each one's
    state, its owner ("file atlas-test", read-only), and Edit, Set credential or Connect,
    Reconnect, Disconnect, Classify, Disable, Remove. **Add server** opens a form: name, URL,
    MCP revision, auth mode; for `headers` and `bearer` the header names, scheme and values
    (password fields, sealed on submit, never shown again); for `oauth` optional scopes;
    purpose, whether the index lists its tools one by one, and no projects by default. Once
    added, its row shows the approval panel: for each project it is assigned to, the
    policy entry and the command (MC-16), and for `oauth` the hosts to list (MC-53), with
    copy buttons. **Connect** opens the authorization server's page in a new tab; the
    callback page closes it and the row turns `connected`.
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
    grants nothing, SK-14, but can steer, T2), spend on import passes within MC-39's
    bound, and connect an `oauth` server to an account of their choosing, re-consent wider
    scopes or disconnect it. They cannot add a host, a server to a policy, a class's action
    or ceiling, a ceiling entry or a helper host, read a credential or token, or reach the
    agent runtime. D54 keeps no re-authentication (open question 12).
  - **One account for every project** (MC-51, the owner's decision). The agents of every
    project given a server act at that server as the one account that connected it, or
    whose key it holds, with whatever that account may do there within the scopes granted;
    the policy's tool rules and classes (D96, D97) gate the calls, but the account's reach
    is the limit, and the server cannot tell the projects apart. Connect an account made
    for the deployment, with the least access research needs.
  - **OAuth.** The auth sandbox talks to untrusted metadata, registration and token
    endpoints and holds one exchange's code, verifier and tokens; it is ours, under tier 3,
    reaching only listed hosts, and deleted after its job. The callback's URL, with its
    code, can reach the ingress's access logs; the code is single-use and useless without
    the sealed verifier (PKCE). The gateway holds the refresh tokens and refreshes them, as
    the secrets store of Z1 already holds every credential.
  - **Credentials.** A new path and a new key: the sealing key's private half is the
    manager's (Kubernetes) or the launcher's (a host), beside the gateway credentials they
    already hold; the manager's process now holds values briefly, where before only its
    init container did. A compromised control or workspace can replace an envelope with one
    of its own, as an admin could, and cannot open one.
  - **The fetch sandbox** moves git's exposure to an untrusted server off every trusted
    process, under tier 3 and the helper policy; what it returns is checked against the
    commit (MC-37). The manager's listener gains two routes and one larger bound, reachable
    only with the manager's token. A compromised fetch sandbox chooses the commit a branch
    or tag resolves to, can withhold files, and can claim a signature (`signed` is recorded,
    never verified); it cannot pass off other content as the commit of a full hash asked.
  - **On a host** the fetch owner runs git as the user, with their SSH keys, credential
    helpers and git configuration, on origins the managed records hold, which the
    workspace's admins and control can write: an admin can make the user's git fetch from
    any repository on a host `[skills] source_hosts` lists, with the user's access to it,
    and import what it reads into the control store, where a project's pin of it reaches
    runs. The list is the user's approval of those hosts.
  - **Z2 holds the managed records.** Control and the workspace can write them, as they
    write the skill and connector settings now; what any record can do is bounded by the
    policy, the floor and the ceiling the owners compile under, which Z2 cannot change.
    The events are not hash-chained (as the event store's residual).
  - **A server's purpose is the admin's text in the agents' context.** A server's `about`
    and its servers' `behind` reach every run of the projects given it, in the tool
    index, marked as the operator's: like a pinned pack's skill text, it grants nothing
    but can steer (T2).
  - **A hints draft is a connector's word.** A listing's hints are the server's own word
    as the project's connector listed it and reported it to control's hub (MC-32); a
    listing the agent runtime reports is the runtime's word, which a compromised runtime
    (T8) chooses, so none drafts, and on the direct path, where the runtime's client lists
    for the canaries and the check, no server drafts from hints. The worker takes whose
    listing it is, and the revision, as its caller names them: any worker client the
    project allows may report its listings, as before, and so name a connector; what it
    gains is a draft, which grants nothing until an admin accepts it, class by class (A3).
  - **T8 is unchanged:** the agent runtime reaches no managed record, envelope, token,
    registrar, fetch or auth sandbox.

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
    pack the site names becomes a source, owned `site`, fetched once the helper policy lists
    its host, and pinned in the projects whose `skills` name it after its first fetch, as
    `up` pins on a host. The per-project anchor claims are replaced by slots (MC-28): the
    first start with slots replaces each connector, which holds no state, and the site's
    README gives the command that deletes the old claims.
  - **A host.** `up` applies the launcher config's `[mcp_direct]` and `[skills.packs]` as
    the file `launcher`; `provider_env_file` keeps registering its provider, an `external`
    credential.
  - **OAuth.** No `oauth` server exists today, so nothing migrates.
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
  fetch and auth sandboxes (`ss-fetch-[0-9a-f]{10}`, `ss-auth-[0-9a-f]{10}`), is the
  registrar, and holds the sealing key.
- [MCP connectors](../MCP-CONNECTORS.md#oauth-flow-mcp-2025-11-25), the OAuth flow and
  the connector auth service written for the retired proxy: replaced by MC-51 to MC-60,
  which keep D66's modes, PKCE, `resource`, scope selection and step-up by a person, take
  dynamic registration only, and decide refresh as the gateway's (MC-57), so the proxy's
  upstream-worker swap is not carried over.
- [Policy](../POLICY.md) and [MCP connectors](../MCP-CONNECTORS.md#classification-files):
  `classification: accepted` (MC-32).
- D104: the admin-only actions of MC-42, connecting, reconnecting and disconnecting an
  `oauth` server among them. D66: refresh is gateway-managed (MC-57). D73 is kept: policy
  revisions enter the store only by the operator's command.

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
| F10 | A source on a host the helper policy lacks | An admin adds it and asks a fetch | `awaiting_source_host`; no fetch sandbox is made |
| F11 | A fetch result whose kept blob or tree does not chain to its commit | Control verifies it | The import is refused and the fetch `failed`, nothing kept |
| F12 | A fetched revision | An admin pins it in P, then unpins it | Runs started after the pin get its skills, after the unpin not; a run started between keeps them; overrides survive |
| F13 | A server assigned to two projects with runs in flight | An admin removes it | Each connector is fenced and replaced without it, the calls in flight finish, then the provider is deleted; undo is not offered |
| F14 | The site's `[mcp_direct]` of today | Control starts with the generated file | The same projects, servers and provider as before, file-owned, the credential `external` |
| F15 (`worker`, cluster) | A fetch sandbox against a public repository, and the Kata nodes | A fetch | Only upload-pack to the listed host leaves the sandbox; the result is verified and imported; the sandbox is deleted and unbound |
| F16 | An approved `oauth` server and a fake authorization server with registration | An admin connects from the app | Discovery, registration, the S256 challenge, `resource` and the scopes asked are recorded; the registrar, not the browser, exchanges the code; the provider holds the access token and control the refresh token, sealed (option C; before it, the gateway's refresh was configured); no token, code, verifier or `state` is in the store, a log, an event or an answer |
| F17 | `managed connect S` from the CLI | Its URL's callback arrives in a member's session, then an admin's, then again | The member's is refused; the admin's connects; the reused `state` is refused; the events name who began and who completed |
| F18 | A connected server whose fake answers 403 `insufficient_scope` | An agent calls a tool | The call fails `insufficient_scope` and is not retried; the connection is `scope_needed` with the scopes; after an admin reconnects, the call goes through (option C: the reconnect's token is pushed onto the stable placeholder, and no connector is attached again) |
| F19 | The fake CLI's refresh status turns `reauthorize` (option C: the fake authorization server refuses the registrar's refresh, `invalid_grant`) | The registrar polls | `reconnect_needed`, shown; once the token's expiry passes the run's index names the server unavailable |
| F20 | A connected server | An admin disconnects it | Revocation is asked when the metadata names an endpoint; the refresh configuration (option C: the sealed refresh token, once revoked) and, after the drain, the provider are deleted; the state is `awaiting_connection` |
| F21 (lab, babbage then cluster) | A provider with gateway-managed refresh, attached to a connector with a long call in flight | The gateway refreshes; then `provider refresh rotate` | Whether established connections close and whether the running process's placeholder resolves the new token, which decides MC-57's quiet-moment rotation |
| F22 (lab, babbage) | A provider made from a profile whose credential has `stable_placeholder: true`, attached to a running connector (the owner's decision of 2026-12-15, MC-57's option C) | The registrar's `provider update` of that credential | Whether the running process's new connections carry the new value, and what it does to established ones. *Run 2026-12-15 on 0.1.12 with the VM driver: they do, with no restart; the established ones that carried the old value close at the sandbox's apply, and `--wait` returns just after it (MC-57)* |

## Lanes

Each lane leaves the tree working, with its tests and the docs it changes. Sizes are
product code without tests: S under 300 lines, M 300 to 600, L 600 to 800.

| Lane | What | Tests | Size |
| --- | --- | --- | --- |
| M1 | Managed records, operations, events and states (`orchestrator/managed/`, the store migration); the harness CLI and `apply` with dry runs and owners; migration from the configs (MC-1 to MC-11, MC-43, MC-44, MC-50); the owners still read their configs, so nothing changes yet but the records | F1 (API), F2, F3, F14 | L |
| M2 | Owners and control follow the records: control's connectors, the manager's and the launcher's polls, the reasons in the status, the manager's worker client, anchor slots (MC-25 to MC-28) | F6, F7, F8 with the fake CLI | L |
| M3 | Credentials: the sealing key, envelopes, the registrar on both owners, generated profiles, rotation and removal (MC-18 to MC-24, MC-45) | F4, F5, F13 | M |
| M4 | Classification of a new server: listings only, `classification: accepted`, drafts from hints or the model, per-project acceptance (MC-31 to MC-33) | F9 | M |
| M5 | Skill sources: the helper policy, fetch sandboxes, verification, the pass's budget, the license line, unpin (MC-34 to MC-41) | F10, F11, F12 | L |
| M6 | The workspace: admin routes, WebCrypto sealing, the Settings page and the project pages (MC-42, MC-46 to MC-48) | F1 in the browser; vitest for states and the sealing | L |
| M7 | The connector auth service: discovery, registration, the flow and callback, auth sandboxes, gateway-managed refresh, the scope and reconnect states, disconnect and revocation, quiet-moment rotation if F21 needs it (MC-51 to MC-60) | F16 to F20 | L |
| M8 | Labs: babbage, then the cluster | F15, F21 and MC-57's checks; a rotation on real OpenShell; a slot change on the cluster | Lab |

M1 first; M2 and M5 after it, independently; M3 and M4 after M2; M7 after M3, whose
registrar and sealing it uses, and after F21 has run on babbage, which decides whether it
builds quiet-moment rotation; M6 grows with each, its first part (read-only page) after M1;
the rest of M8 last. Until M2 the records change nothing a run sees, so M1 can merge on its
own.

### M1 as built

Built on 2026-12-15: MC-1 to MC-11, MC-43, MC-44 and MC-50, and fixtures F1's API part,
F2, F3 and F14, under these limits.

- **Records** (`orchestrator/managed/records.py`, `store.py`; control store version 100):
  one table, `managed_records`, keyed by kind and name, for servers, credentials (named by
  their server), connector projects, assignments (`PROJECT/SERVER`) and skill sources, each
  with its revision, owner, status (`active`, `disabled` for a server, `removed` for a
  tombstone, which the store never deletes) and body; and `managed_events`, which the
  store refuses to update or delete. A server's `url` may be left out, as `[mcp_direct]`
  leaves it today: the project policy's. A URL that carries a password, or a user name
  other than an SSH login's, is refused, a server's or a source's, without the refusal
  saying it again: as a skill import, the launcher's file leaves them out of a pack's URL.
  So is one whose query has a parameter named as a credential, by its words (`api_key`,
  `accessToken`, `X-Amz-Signature`; not `author`): a server takes its key as a header.
  Its servers behind a portal (`behind`) keep what
  `about` and `index` say of `SERVER/BEHIND`. Connections (MC-51) and fetches (MC-38) have
  no records yet.
- **Operations** (`ManagedRecords`): `add`, `change`, `disable`, `restore`, `remove`,
  `detach` and `undo`, and `apply`'s steps, each one transaction with its event; every
  check's refusal is an event of its own, and every change that commits a log line
  `managed change: …`, its name quoted. The store refuses an update or deletion of an
  event, and an insert that would replace an event or reset a record's revision.
  An actor of the way `app` who is not an admin is refused (`policy_denied`, the
  workspace's 403), as is any operation as the way `migration`, which only the store's
  migration writes, in SQL; the workspace's routes are M6's. A refusal's event keeps
  its reason to 2,000 characters. The bounds are MC-4's, with the hard
  32 connector projects: the operator's `max_connectors` is the owners' to apply
  (`awaiting_slot`, M2), as whether a connector project is one of control's `projects`
  (MC-27) is. Removing a server takes its assignments and credential with it, and is
  refused when another owner holds one of them; removing a source a project pins is
  refused, naming the projects. Undo reverses an assign, an unassign, a connector
  project's add or removal, a disable, a restore and a change of fields.
- **States** (MC-15): the records alone tell `awaiting_credential`, `awaiting_connection`
  (every `oauth` server, until M7), `disabled` and `removed`, and a credential's own
  state; what needs the owners' report is `unknown` until M2.
- **Credentials** (MC-9): `credential set` reads a file of `KEY=VALUE` lines that is the
  operator's own, mode 600 and not a link, or named environment variables, never an
  argument, and then needs sealing (MC-19), lane M3's: until then it refuses and stores
  nothing, and a file's `credential_file` is refused the same way. The one credential M1
  stores is `external`, a provider the operator registers.
- **The file** (`orchestrator/managed/declared.py`): MC-11's form, with `credential =
  "external"` and a server's `provider` for an adopted one. A project's `pins` are refused
  until fetched revisions exist (M5). Its dry run and its apply both make the steps through
  the operations, the dry run in a transaction it rolls back, so that every check refuses
  in both and they agree on the plan and its digest; an apply refuses a plan with a
  refusal, so it applies all of a file or none of it. An adopted record keeps its status:
  a disabled server stays disabled, and the plan says so.
- **The CLI** (`sandbox-science-harness managed`, `orchestrator/cli_managed.py`): `list`,
  `show`, `events`, `server add|change|disable|restore|remove`, `credential set|withdraw`,
  `project add|remove`, `assign`, `unassign`, `source add|change|remove`, `detach`, `undo`
  and `apply [--dry-run] [--plan DIGEST] [--adopt NAME]`. `fetch`, `pin`, `unpin`, `key` and
  `connect` are M5's, M3's and M7's; `sandbox-science managed` and `sandbox-science-kubernetes
  managed` are not built, so the operator runs the harness's command with `--state-dir`
  (in Kubernetes through `kubectl exec` into the control container).
- **Migration** (MC-50): version 100 makes each source the control store has imports of an
  interactive source record from its latest import. While the migration's is its only
  change, the file `launcher` or `site` that lists such a source takes it (`adopt`, "made
  by the control store's migration"), so that the file naming the packs whose imports
  `up` or the operator made is applied, not refused; a file of another label takes it so
  only if it leaves the record as it is, and otherwise needs `--adopt`, so a pack the
  owner imported before the upgrade is not replaced unseen. A source changed since needs
  `--adopt` from any file. `up` writes the host config's
  `[mcp_direct]` and `[skills.packs]` as the file `launcher` and applies it; a refusal is
  said and `up` goes on. With `[connectors]`, the site generator writes the site's
  `[mcp_direct]` and `[skills.packs]` as the file `site` into control's Secret
  (`managed.toml`, `control.json`'s `managed_file`), which control applies at each start,
  logging a refusal and starting all the same; without `[connectors]` the Secrets stay as
  they were. Each server with credential headers adopts the configuration's provider (on a
  host, the one of `providers` when it names one) and its credential is `external`; packs
  are not pinned by the file.

### M2 as built

MC-25 to MC-28, MC-15's owners' reasons and MC-16's exact change, and fixtures F6, F7 and
F8, with the fake OpenShell CLI, under these limits.

- **What the owners read** (MC-25; `contracts/managed_connectors.py`,
  `orchestrator/managed/connectors.py`): `GET /managed/connectors` answers each connector
  project with the servers assigned to it that an owner may compile, each with its URL,
  credential headers and adopted provider, and the records' revision (the latest change's
  event). The Kubernetes runtime manager reads it on control's manager listener with its
  token; the host launcher on control's own listener with its fence token, not from the
  store as MC-25 says, since the launcher imports no orchestrator code (the members' rule):
  the answer is the same. Each owner reads it at most every half poll, bounded at 1 MiB and
  checked; a read that fails changes nothing, the last read standing, and so does an answer
  at an earlier revision than the one the owner follows (after a restore of control's
  store to an earlier state, the owners are restarted). Control answers 503, never an
  empty set, until its first good read of the records since its start; a read that fails
  as a whole keeps the last, said at error. One stored record that no longer reads as its
  kind, its body or its name outside what the records now take (an earlier version's
  looser checks could have let one in), is held back alone rather than failing the read:
  reads take it in the state `unreadable` (`managed.store.tolerant`), control logs it at
  error with its kind and name, its status says `invalid_record` for the server where it
  is assigned, with no approval, and every other server is served. An assignment that no
  longer reads holds its server back from its own project alone, `invalid_record` there,
  the server served to each project a sound assignment gives it. The operator repairs
  it: `managed show`, `server disable`, `restore` and `remove`, `unassign`, `credential
  withdraw` and `detach` take it by its stored name, a `server change` writes a sound body
  over one whose name still reads, and a file's next apply writes its own record over it.
  No store migration. A project's servers
  and their settings are part of what its connector is made from, so an assignment, an
  unassignment or a change of a server fences and replaces the connector as a new revision
  does (CS-28, CS-29). A project the records no longer make a connector project is fenced at
  the next poll, its connector retired and every sandbox of its deleted by its ID, not at the
  next start as a project dropped from the settings is; so is a connector project the
  records give no server (its last assignment removed, or each server held back), the
  worker not asked for fence inputs naming none.
- **Control** (MC-26; `confinement/connector_access.py`, `confinement/server.py`):
  `control.json`'s `connectors` keeps the listener, the canaries and `max`, and names the
  directory of each project's registration (`<directory>/<project>/registration.json`,
  beside its token in Kubernetes, `issued`); the servers, their purposes and index listings
  and the connector projects are read from the records at each run's start, each status and
  each token issue, at most once a second, a read that fails keeping the last. A run is
  offered the servers its project's registration serves that the records still assign, so an
  unassignment applies to the next run before the owner has replaced the connector, and
  the canaries and the user's check list only those; before control's first read, none
  (`{"offered": false, "reason": "records_unread"}`). A token
  issue that names a server, served or left out, the records do not assign to the project
  is refused. The workspace reads the servers and their purposes from the store, the
  launcher's `--mcp-service` naming only those the records lack.
- **Within the deployment's projects** (MC-27): control's hub, and so the connector
  listener, the fence and the status, cover every project of `projects`; a connector
  project the records name outside them is left out and logged, and the owners act for
  their own deployment's projects alone. The site renders the manager's `binding_only`
  worker client for every project, the site's connector projects first, so the manager may
  now bind connector sandboxes and read fence inputs for any project of the deployment.
  Adding a project to the deployment still needs the redeploy of CS-27.
- **Anchor slots** (MC-28): the bundle renders `[connectors] max` slots of two claims,
  `<name>-anchor-<10 hex>-<slot>-a` and `-b`, labelled `sandbox-science.io/connector-slot`.
  The manager gives a connector project the lowest free slot when its first connector is
  made, records it in `connectors/<project>/slot.json`, and frees it once the project has
  no connector (no connector project, or its inputs give it none) and no record of a
  sandbox of its is left, each confirmed deleted. A project that finds every slot held is
  registered with no server, each `awaiting_slot`, its runs told so (`{"offered": false,
  "reason": "awaiting_slot"}`), and is made at a poll once a slot frees. The first start with
  slots replaces each connector, since no record names a slot's claim; the per-project
  claims are left for the operator to delete, as the site's README says. On a host
  `[mcp_direct] max_connectors` bounds the projects that hold a connector the same way, in
  the launcher's memory, without claims.
- **Reasons** (MC-15): the owners' compile (`direct_mcp.compile_connector_egress`) gives
  each server it leaves out its reason: `awaiting_policy` (not declared, at another URL,
  its headers bound to a provider not the server's: its adopted one, else `ss-mcp-<name>`
  or one the owner's configuration names, or a credential header of the record's that the
  policy's `auth` does not name with the same key; a `bearer` entry now names its `header`,
  by default `Authorization`, and `key`, which a record must send exactly, and one that
  names no `key` approves no record's, so an operator adds `key` to a bearer server's
  entry before a managed record serves it), `awaiting_ceiling` (the pool ceiling's
  `mcp_servers` or hosts), `refused_floor` (the compile's hard floor), `provider_not_attached`
  for one whose provider the owner's configuration does not list (`[mcp_direct] providers`,
  the site's `provider`; both owners attach no other), its approval that setting, and `not_in_policy`
  for one whose rules admit no tool, which M4 will tell as `awaiting_classification`. The
  owner registers them with the policy revision it compared (`left_out`, `policy`), on a host
  in its registration file and in Kubernetes in its token request. Control's status keeps
  each server's `state` as CS-20 has it, so that the workspace and its pages read it
  unchanged until M6, `not_in_policy` for every reason, the records' own
  `awaiting_credential` and `awaiting_connection` included, and adds `reason`, and for
  `awaiting_policy` an `approval`: the entry `mcp.servers.<name>` (its URL, revision and
  `auth` naming the server's provider; no classification or tool rule, which stay the
  operator's until M4; a server whose record names no URL shows a placeholder for it), the
  revision compared and the command from `control.json`'s `approval_commands`, which the
  site generator and the launcher write; for the ceiling, the slots and an unattached
  provider (`provider`), what to change. A headers policy that binds a server's headers to
  more than one provider binds none of them, so the server is left out, `awaiting_policy`,
  rather than shown served while its calls fail. The status adds `max`.
- **The observed approval** (MC-43) is a log line of its own kind, `managed approval
  observed: PROJECT/SERVER served under the policy revision …`, at control's first read of
  the owner's registration that serves a server it left out awaiting its policy or the
  ceiling, and of no other reason; not an event in the store, since `managed_events` admits
  only the ways `app`, `cli`, `file` and `migration`, and an event of control's needs a
  migration that widens it, left for a later lane, which plugs in at the hub's `approved`
  seam. A control restart between the two registrations says nothing. (Lane M4 made it an
  event of the way `owner`, kept across restarts: [M4 as built](#m4-as-built).)
- **The records take only what the policy does** (MC-16): a server's name of at most 56
  characters, so that `ss-mcp-<name>` is a provider's; credential headers of letters,
  digits and `-`, never two that differ only in case (one name to HTTP, which a connector
  would send twice or in each other's place); provider keys of capitals, digits and `_`,
  led by a capital. A record, and control's answer to the owners, outside them is refused
  when written, rather than waiting for an approval the policy could not take. The
  patterns are kept in one place (`contracts.managed_connectors`), which the host
  config's and the bundle's `[mcp_direct]` take too, its server names, credential headers
  and variables and providers; and the managed file is checked against them where it is
  made: `site` renders nothing, and `up` writes and applies no file and says so, naming
  the server and the rule. The compile matches each of a record's headers with the one
  entry of the policy's that names it whatever its case, never folding two together, so a
  policy that names a header twice approves neither.
- **Bearer servers** (MC-16): the file makes a server whose entry in the deployment's
  policy (the site's, or `[worker] policy`) is a `bearer` one, with one credential header,
  a `bearer` record, so that its approval is that entry with `key` added rather than a
  change of mode. A server's mode, `bearer` or `headers`, follows the deployment's policy
  alone: a project whose own policy sends the server's credential the other way is
  proposed an entry in the deployment's mode, and what is served is unaffected, since
  each project's policy is matched as it stands.
- **An anchor slot record that cannot be read** (MC-28) may hold any slot, so the manager
  gives no other project a slot while one is there, and says so once. The project whose
  record it is keeps its running connector: the claim the connector mounts names its
  slot, and the manager writes the record again from it, unless another project's record
  holds that slot, which is a change of its anchor claim. A project with no connector
  waits, its record kept until the operator mends or removes it.
- **Upgrading.** Control's and the manager's settings of M1 are refused: render the site,
  or run `up`, again. The first M2 start then follows the records alone: if the site's or
  the launcher's file is refused then (logged at error by control, printed by `up`), the
  records name none of the connector projects the configuration does, and every existing
  connector is retired at the owners' first poll. Look at the apply's line before relying
  on the connectors. The config's `[mcp_direct]` names now take the records' patterns, so
  one outside them (a header with a character such as `.` or `_`, a lower-case variable, a
  server name with capitals, dots or underscores, or of more than 56 characters in the
  bundle) is refused at load: rename it in the config and the policy. A `bearer` server is
  served again only once each project's policy entry names `key` (and `header`, when not
  `Authorization`).
- **Fixtures**: F6 with the fake CLI, the owner's side on both owners
  (`test_runtime_manager_managed.py`, `test_connector_owner.py`) and control's status with
  the entry and the command and its observation (`test_connector_sandbox_runs.py`,
  `test_managed_connectors.py`); "no run of P is offered its tools" as control's offer of
  the registration's servers alone. F7 at the compile (`test_direct_mcp.py`), each reason
  registered by the owner as F6's. F8 on both owners: a project assigned a server gets its
  connector within a poll, with no restart, and loses it when unassigned.
- **Not yet**: the records' own states in `managed list` still say `unknown` for what the
  owners report, which is control's status per project; credentials other than `external`
  (M3), so a `headers` or `bearer` server added from the app waits as
  `awaiting_credential` and no owner is given it; listings for a server awaiting its
  classification (M4); the pages that show the reasons (M6). Neither owner has run this on
  real OpenShell or a cluster (M8). The lane's product code came to about 1,150 lines net
  with the review's fixes, past the L estimate, most of it the two owners' polls and the
  manager's slots.

### M3 as built

Built on 2026-12-15: MC-18 to MC-24, MC-45's credentials and providers, and fixtures F4, F5
and F13, with the fake OpenShell CLI; the page and the browser's sealing are M6's, and a
rotation and a removal on real OpenShell M8's. The lane's review found one high, five
medium and seven low findings and some notes, its re-check six low findings and more
notes, and its final check five low findings and notes; each is fixed as described here,
with a test that fails without it. These are the limits.

- **Sealing** (`contracts/sealing.py`, MC-19): ECDH on P-256 with a key made for the
  envelope alone, HKDF-SHA-256 (salt the envelope's then the registrar's uncompressed
  points, info `sandbox-science managed credential v1`) and AES-256-GCM with a random
  12-byte nonce, from the `cryptography` package: the contracts' optional `sealing` extra,
  imported only by the functions that seal, open and make keys, so that a process that
  reads envelopes alone, such as the orchestrator image's, needs none. The associated data
  is JSON with its keys sorted of the deployment, the sealing key's ID (the SHA-256 of its
  point), the server, the write ID, when the envelope was sealed (`sealed_at`,
  milliseconds since the Unix epoch by the sealer's clock, which the envelope carries
  too), the provider, each header with its key, and the scheme: more than MC-19's list,
  since the registrar takes the provider and the headers from control's answer, which only
  the envelope can vouch for, and orders a server's writes by `sealed_at`, which control
  can therefore neither change nor reorder; it is parsed as an integer and nothing else,
  no string, number with a fraction or boolean. The plaintext is the JSON object of each
  of the headers' keys and its value, 1 to 8,192 printable characters, with no spaces, as
  JavaScript's `JSON.stringify` makes it, and at most 32 KiB together as UTF-8
  (`MAX_PLAINTEXT`, a `SealingError` past it, so that whatever is sealed fits the
  envelope's own bound, and the registrar, which counts again, opens what the browser
  bounded). The write ID is 128 random bits the sealer chooses; control takes each once.
  The module documents the form for M6's WebCrypto, and a test pins its bytes: the
  associated data's keys in that sorted order, `"scheme": null` for a server with none
  (never left out), `sealed_at` as `Date.now()`, an integer, kept later than the page's
  last (`max(Date.now(), last + 1)`, as `sealed_now` does, since `Date.now()` can repeat
  within a millisecond), the headers sorted by code unit (JavaScript's default `sort()`,
  never `localeCompare`), and the sealing key's ID computed from the point served, never
  taken from the `id` served with it. A value is printable as Python's `str.isprintable`
  has it, which the registrar checks again: no character of Unicode's categories C
  (controls, formats such as ZWJ U+200D, unassigned ones) or Z (separators, such as NBSP
  U+00A0) but the space, by Python's own Unicode database, which may lack characters the
  browser's has; the browser applies the same rule (`/^(?:[^\p{C}\p{Z}]| )+$/u`), and a
  value with a character Python's database lacks is refused by the registrar, naming its
  key.
- **The key** (MC-19): in Kubernetes `site` makes the pair, for the deployment
  `<namespace>/<name>`, in the file the site's `sealing_key` names, mode 600, at its first
  render, and reads it there at each later one, refusing one open to other users or
  another deployment's, so that what is sealed to it stays good across renders. Without
  `sealing_key` it makes a new pair at each render, as it does its tokens, and says so: each
  render then fails the envelopes still pending ("sealed to another key"), which are
  entered again, and the next `managed apply` seals each file's credential again, an update
  of its provider. The private half is `sealing-key.json` in the manager's Secret alone, the
  public half `control.json`'s `sealing`; the README says to delete the rendered private
  half once the Secrets are made. On a host `up` makes one once,
  `<state_dir>/sealing/registrar.json`, mode 600 in a directory of mode 700 (the
  deployment `host-<16 hex>`), with its public half beside it (`registrar.public.json`),
  which is all the launcher's own process reads: only the registrar's process reads the
  private half. Control records the public half in its state directory at each start
  (`sealing-key.json`), or removes it when started without one, and the CLI (`managed key`)
  and the workspace (`GET /api/v0/managed/key`) read it there: the sealer trusts control
  for the key, as the spec's `managed key` does, so a compromised control could serve its
  own, and the bundle's README has the operator compare it with the rendered
  `control.json` ([threat model](../THREAT-MODEL.md)).
- **On a host** (MC-21, MC-49): control and the workspace run as the launcher's user, who
  owns the key file, so a compromised control or workspace there can read the private half
  and open every envelope. On a host, sealing keeps the values out of the control store,
  its backups and its logs, not out of a compromised control's reach. In Kubernetes only
  the manager's Secret holds the private half, which neither control's container nor the
  workspace's mounts.
- **Stored** (control store version 102): `managed_envelopes`, a row for each write, keyed
  by its write ID, with its server, its key's ID, its digest and the envelope while it is
  pending; the envelope is cleared, never deleted or set again, and the row kept, so that
  no write ID is taken twice, and one is pending a server at most, which a trigger keeps
  against an `INSERT OR REPLACE` as well. It is cleared under SQLite's `secure_delete`, so
  that its ciphertext is left in no free page of the store's file; once the change
  commits, the process that made it, control's, the CLI's or the workspace's, checkpoints
  the write-ahead log, whose frames held it, and truncates it. A reader holding the log
  then leaves that owed, in the store itself (`managed_wal_debt`: the changes that cleared
  one, against those the log was truncated after), so that control's next poll for the
  registrar makes it, whichever process cleared the envelope. It opens only with the
  registrar's key. And `managed_providers`, the registrar's providers that may hold a
  value: `ss-mcp-<server>` is recorded when an envelope for it is handed to the registrar,
  before the registrar can write it, and forgotten only once the registrar reports it
  deleted. The credential's record, whose body the events diff, holds its key names and
  state, the write ID, the key's ID, the envelope's digest, who set it and when, when the
  registrar last applied a value, the provider and its revision, and why it failed or
  waits; never the envelope. `set_sealed` (the CLI's `credential set`, the workspace's
  `POST /api/v0/managed/servers/{server}/credential` for M6's form, an admin's) refuses a
  server that is not `headers` or `bearer`, an envelope sealed to another key than the one
  recorded, a write ID taken before, and the app's for a server that adopts a provider; a
  new setting clears the one pending, as does making the credential `external` again.
  `managed_events`' ways are unchanged: the registrar's outcomes are events `applied`,
  `failed`, `waiting` and `deleted`, attributed to who set or removed the credential, as
  M5 attributes a fetch's end, their detail naming the registrar (`by: registrar`), and so
  is a report control refuses.
- **Adopted providers** (MC-8, MC-50): an adopted provider is the operator's, and the
  registrar writes into it, so only the CLI and a file name one. The app may not give a
  server a `provider`, change it or drop it (a server it adds gets `ss-mcp-<name>`), nor
  set the credential of a server that adopts one, which the CLI or a file rotates: so
  MC-50's rotation in the app, once the operator has set an adopted credential through the
  records, is not built; the app rotates a server's own `ss-mcp-<name>`. A record the app
  and the CLI own (`interactive`) may not newly name a provider that a file's record
  adopts; several servers of one owner may still share one. No provider the operator names
  (`[mcp_direct] providers` on a host, the site's `provider`) and no adopted one may be
  named `ss-mcp-…`, the registrar's own, so that no server's credential is written into
  one of the operator's providers by its name. An `external` credential, the operator's
  value, is one of a server that adopts a provider: one of a server that adopts none is
  refused, since its own provider, `ss-mcp-<name>`, is the registrar's alone to make.
- **States** (MC-15, MC-23): a server is `awaiting_credential` until its provider holds a
  value: the registrar's, in the provider it applied it to (the credential's `provider`),
  or the operator's (`external`); a setting pending or failed after one keeps it served, a
  rotation, and so does one that replaces an `external` credential (`inherited`), as
  MC-50's path to the managed records needs, though no value of the registrar's was
  applied: `applied_at` stays empty until one is. A value counts only in the provider it
  is in: a server the operator moves to another provider waits for its credential there,
  never served from one that holds none or an earlier value. Moved, an `external` or
  `inherited` credential names the provider it was in (`provider`, with an event), and
  counts again only if the server goes back to it.
- **The registrar** (MC-20; `launcher/registrar.py`, `sealed_provider.py`): the runtime
  manager with `connectors.sealing_key_file`, and `up` on a host, each at `FENCE_POLL`
  (`GET /managed/credentials`; on a host on control's own listener with the fence token,
  as the owner reads the connectors there). Each envelope is opened by `python -I -m
  sandbox_science.launcher.sealed_provider`, a process of its own hardened as
  `access_provider` is (no core file, not traceable, no `FAKE_*` or `LD_*` variable, a
  checked CLI, a key file of its user's that no one else may read, whose directory, in
  Kubernetes a volume's root, is not checked), so the manager's own process never holds a
  value, which MC-49 expected it would. On a host that process checks the private key
  against the public half beside it, which control was given, and waits, saying so, when
  they are not one pair. It refuses a provider that is neither `ss-mcp-<server>` nor one
  the owner's configuration names, and a key that names a variable of its own environment
  or one that changes how a program runs, since each value reaches `openshell provider
  create` or `update` as a variable of its key's name; the records refuse the latter too
  (`contracts/managed_connectors.py`: `RESERVED_KEYS` such as `PATH`, `SSLKEYLOGFILE`,
  `TERMINFO`, `SHELLOPTS` and `GOTRACEBACK`, `RESERVED_KEY_PREFIXES` such as `LD_`,
  `SSH_`, `NODE_`, `PERL`, `RUBY`, `JAVA_`, `OTEL_` and `MIMALLOC_`, and
  `RESERVED_KEY_SUFFIXES`, any `…PROXY` or `…PROXY_URL` and `…_CA_BUNDLE`: a denylist,
  since an allowed shape would refuse keys in use). An adopted provider that does not
  exist waits for the operator to register it; one that does is updated with `--wait`
  whatever its profile, and `ss-mcp-<server>` only if the gateway's listing names its
  profile, this shape's, else the credential fails, naming the way out (withdraw, wait for
  the deletion, set again). One that does not exist is created from a profile generated
  for the server, `ss-mcp-<24 hex>` of the server and its shape: each key a required
  credential, `auth_style: header` with its header, or `bearer` in `Authorization`, and no
  endpoint, linted and imported once. Before the create or update, the process says it
  opened the envelope and waits for the registrar's leave, given once the write is
  remembered (below). The provider's revision is what `provider list -o json` names
  (`revision`, `resource_version`, `generation` or `version`), or none. A create or update
  whose command fails is checked against the gateway's listing: a create whose provider
  now exists, or an update whose revision moved (an `update --wait` one stuck sandbox
  timed out), took, and is `applied` with the failure as its reason; otherwise, or when
  the listing does not answer then, it is tried at the next polls, `TRIES` (3) times for
  the write, the record told why it waits, then `failed`, since each try puts the values
  in a command's environment and an update closes connections. One that went through,
  whose last listing does not answer, is `applied`, its revision unknown and said so,
  never made again. After an update the owner attaches again in its sandbox, with a new
  token, each held connector that attaches the provider, whichever server it serves
  (several may adopt one, MC-50); one that does not attach is its recovery's. Trouble that
  is not the credential's (a gateway that does not answer, the CLI, the key file) fails
  nothing: the envelope stays pending, the registrar tells control why (`waiting`, the
  record's reason) in words that do not change from one poll to the next (the first line
  of what went wrong, without times, IDs and durations), once for each new reason, and
  control takes at most `MAX_WAITING` (8) waiting events for one write; it is tried at
  each poll; only what the credential itself causes (the envelope, the provider, a refused
  key, another shape) is `failed`. One credential's process may take `TIMEOUT`, its seven
  OpenShell commands' own bounds and a margin; past it the process and every command it
  started, the `openshell` command with the values among them, are killed together (it
  leads a session of its own).
- **Replay** (MC-19, MC-20): the registrar applies no envelope of a server sealed no later
  than the newest one it took for that server (`sealed_at`), whether it saw the older one
  before or not: neither a store of control's restored to an earlier state nor a control
  that kept an envelope back puts an old value back. It keeps, in a file of its own
  (`registrar-writes.json` on the manager's volume, `<state_dir>/sealing/written.json` on
  a host, made with the key), each server's newest write it took, its time and its
  provider. It takes a write only once the envelope opened, which alone vouches for its
  time, and before any command gets its values: its process says it opened the envelope
  and waits for the registrar's leave, which the registrar gives once the write is saved,
  so that an envelope that does not open moves no server's order, and while the memory
  cannot be saved nothing is applied and the record says why. A report that was lost is
  made again from it, the provider left alone, if the server's provider is still the one
  the value went to; a server moved since gets its envelope tried, which does not open for
  the other provider and fails. When the file is missing or cannot be read, the registrar
  begins it anew at the time it first found that, says so in its log (`registrar memory
  begun at …`), and takes no envelope sealed then or before: what it forgot is refused,
  `failed` ("not after the registrar's memory was begun anew"), never replayed, and the
  operator sets each such credential again. In Kubernetes that is also the manager's first
  poll on a new volume, so a credential is set once the runtime manager runs, after its
  log says `registrar memory begun at`. An envelope sealed more than `AHEAD` (2 minutes)
  ahead of the registrar's clock is refused, so that a clock running ahead holds a
  server's rotations back two minutes at most. The order is the sealers' clocks', and a
  refusal for an envelope's time names the sealer's clock and the registrar's, blaming
  neither alone: a clock behind gets a credential refused, to be set again from a machine
  whose clock is right; one that ran ahead by a margin when an envelope was sealed lets
  that envelope be put back over one sealed less than that margin later, which clocks kept
  by NTP make a fraction of a second. A memory begun while the registrar's own clock ran
  ahead refuses what is sealed after the clock is put right, saying so: delete the
  memory's file, which the running registrar notices at its next poll and begins anew,
  then set those credentials again.
- **Removal** (MC-45): removing a server, or withdrawing its credential, clears what is
  pending, and control lists `ss-mcp-<server>` for deletion while it holds no value the
  server takes now (its credential withdrawn or removed, its server removed or moved to an
  adopted provider, or moved back to its own after a value went elsewhere, which leaves an
  earlier one in it), whether or not a report of its writing reached control, until the
  registrar reports it deleted; an adopted provider is the operator's to delete, where the
  spec deletes "the provider". The registrar deletes only `ss-mcp-<server>` with a profile
  it generated, whatever control names: another, an adopted provider or one made by hand,
  is said once and left, and so is one whose profile the gateway's listing does not name.
  It deletes one once its owner says no connector sandbox may attach it (`attaching`):
  none held or retiring attaches it, and none is recorded whose making the owner does not
  hold (at its start, or a deletion that gave up), so the calls in flight finish first
  (CS-30), and a sandbox whose deletion gave up holds the provider until `request
  replace-connector`, `request stop --delete` or `down` settles it. Each provider is tried
  apart from the others, its trouble said once. Undo stays refused for a removal and for a
  setting (MC-44); disable is M1's and M2's, the record and its credential kept.
- **Never echoed** (MC-21, MC-22): no route, command, page or log line answers a value or
  an envelope; a route that cannot read a body refuses it with words of its own, never the
  validation's, which would repeat it, and `--from-env` refuses a variable's name it cannot
  take naming the key alone, since what was given may be the value; the registrar's reasons
  are its own, or OpenShell's for the commands that get no value; the CLI prints the
  record. In Kubernetes `managed seal SERVER --key --server` seals on the operator's
  machine, from what `managed key` and `managed show server` printed, and `credential set
  --envelope -` in the control container takes the envelope alone (MC-9's
  `sandbox-science-kubernetes managed` is not built). The CLI says at each rotation,
  withdrawal and server removal that it is no revocation (MC-23); the app's notice is M6's.
- **A file's `credential_file`** (MC-9) is for a host. It is read, the operator's own and
  mode 600, against the file's directory, as `access_provider` reads the owner's file
  (blank lines and `#` comments skipped, a value bare or within matching quotes, a `#`
  after spaces beginning a bare value's comment), and sealed by the operator's `managed
  apply`, at the dry run too; control's apply at its start seals nothing, so a file whose
  credential it would set is refused there. In Kubernetes it would mean copying the value
  into control's container, against MC-21: there a file's server's credential is set with
  `managed seal` and `credential set --envelope -`, as above. What was sealed cannot be
  compared with the file, so an apply sets it only when the file's credential has none,
  other keys, failed or was sealed to another key, or with `--rotate SERVER`; otherwise
  `unchanged`, and applying a file twice changes nothing.
- **The app's credential route** (D104): without an admin group every user is an admin,
  so the workspace then refuses the route to everyone (403), saying so, and M6's
  withdrawal is to do the same; the CLI is unaffected.
- **The owners' gate** (MC-13): each owner attaches, beside the operator's providers, the
  registrar's `ss-mcp-<name>` of each server the records give the project that adopts no
  provider; the project's policy must still bind the server's headers to it.
- **Modes** (MC-24): `headers` and `bearer` as M2 left them; a bearer server's `scheme` now
  reaches its connector (`ConnectorServer.scheme`, written into a connector's settings only
  with one, so that an earlier connector image reads the rest), which sends `<scheme>
  <placeholder>`.
- **Not yet**: the page and the WebCrypto sealing (M6), OAuth (M7). Not checked on real
  OpenShell (M8): the generated profile's lint and import, `bearer` with another header
  than `Authorization`, `auth_style: bearer` with the connector's own `<scheme>
  <placeholder>` (a provider that sent its own scheme too would send it twice), which
  field of `provider list -o json` names a provider's profile (the registrar reads `type`:
  a listing that names none leaves every `ss-mcp-<server>` undeleted and fails every
  rotation of one, failing closed), and which names its revision: a listing that names
  none makes an update that took though its command failed end `failed` after its three
  tries, since nothing shows it took; also whether `provider delete` refuses an attached
  provider, and the update's disconnect. The registrar's providers' names,
  `ss-mcp-<server>`, are not qualified by the deployment: two deployments on one gateway
  would share, and delete, each other's provider of a server they both name. The lane's
  product code came to about 2,050 lines of code net, 680 of them its three reviews' fixes
  (3,000 lines with docstrings and comments), past the M estimate, most of it the
  registrar and its process, the store's operations and the CLI's two ways to seal.

### M4 as built

Built on 2026-12-15: MC-31 to MC-33, fixture F9, and the observed approval of MC-43 as an
event, then mended after two rounds of adversarial review, under these limits.

- **`classification: accepted`** (MC-32; `policy/effects.py`, `policy/classification.py`):
  a policy entry may name `accepted` in place of a checked-in classification, a name no
  catalog directory takes. Only the project's accepted revision classifies such a server;
  while the project has none, it **awaits its classification** (`awaiting_classification`)
  and serves listings only (MC-31). Listings only means exactly these methods
  (`evaluate.LISTING_METHODS`): `initialize`, `ping`, the four `notifications/*` (initialized,
  cancelled, progress, roots/list_changed), `tools/list`, `resources/list`,
  `resources/templates/list` and `prompts/list`; never `tools/call`, `prompts/get`,
  `resources/read`, `resources/subscribe` or `unsubscribe`, `completion/complete` or
  `logging/setLevel`. That holds in three places: the fence compiles its endpoint with
  those methods and no tool name, whatever its tool rules say (`policy/openshell.py`); the
  policy middleware's decision denies every other method before its tool rules,
  `classify` entries or hints are read (`policy/evaluate.py`), so a read hint passes
  nothing; and the middleware's rewrite passes its listing pages whole
  (`policy/mcp_answers.py`), so that its client reports every tool for the draft, while
  the client shows none, its fence admitting none. MC-16's entry
  (`managed/connectors.entry`) now names `classification: accepted`; a server whose entry
  names a checked-in classification is unchanged.
- **The check MC-31 asks for:** OpenShell 0.1.12's `openshell policy lint` takes, offline,
  a compiled policy whose `protocol: mcp` endpoint admits no tool name, as it takes one
  that admits a tool, and refuses an unknown field in the same rules; so the server is
  held, not left out. Whether the proxy, the middleware's listing read and a real server
  behave so with it is lane M8's lab, as is everything on real OpenShell.
- **Held for listings only** (`launcher/direct_mcp.py`; both owners otherwise unchanged):
  the compile keeps a server awaiting its classification among a connector's servers,
  with an empty tool admission and `listed` in its client's settings, and gives it the
  reason `awaiting_classification` beside, where a server whose rules admit no tool is
  still `not_in_policy`. Both owners register it as they register any server they hold, so
  a registration names it both among the servers and as left out, which the hub's
  registration and control's token issue take for that reason alone
  (`contracts.managed_connectors.listed_apart`) and refuse for any other. Control's
  canaries and the user's check (`POST /mcp-check`) list it through the project's
  connector, and the listing is reported to the worker as any is (`report_mcp_listing`).
  No run is offered it, and no run's request reaches it, at four places:
  - the offer (`ConnectorRegistration.served`), its runs told `{"offered": false,
    "reason": "awaiting_classification"}` when no other server is served;
  - while its project's registration is missing (its connector down or being replaced,
    or control restarted, CS-34), the offer leaves out what the last registration held
    for listings only, as the hub read it or, after a restart, as control's observations
    of it recorded it (`View.listed`, below); a server never registered nor observed is
    offered as before, since CS-34 offers a down connector's servers to wait for it, and
    the next two places refuse its requests once its registration holds it so, so that
    neither its tools nor its text reach a run;
  - the hub relays no run's request for a server not in the registration's served set,
    refusing one held for listings only as `awaiting_classification`, nothing sent;
  - the client, the connector's and on the direct path the runtime's, makes no run's
    request of a server its settings hold for listings only (`RuntimeConnectorCalls`).
  On the direct path (one project, without connector sandboxes) the runtime's handshake
  names those servers (`Hello.listed`), which control offers no run; its word only
  narrows the offer. Control's status keeps such a server `not_in_policy`, with the
  reason, its canary and no approval, since the next step is an admin's; the workspace's
  check and canary view take that reason (`ServerState.listed`). A revision in force that
  cannot be read, or does not compile, leaves the fence admitting no tool as well (there
  is no checked-in file to fall back on), and the status says `awaiting_classification`
  beside the owner's warning; the middleware refuses the server's calls, and listings,
  while the binding cannot be read.
- **Drafts from hints** (MC-32): the worker's `POST /v1/classifications/{server}/drafts`
  (`DraftRequest`, `{"project", "source": "hints", "by"}`, operator client) drafts from
  the latest listing a check or a canary of the project reported through its connector,
  never a run's, and only one listed by a connector whose registration was made under the
  project's policy revision in force. Control names both with each report
  (`ListingReport.reporter` and `policy`, protocol 29): `connector` for a listing a
  project's connector reported to its hub, with, for a check's or a canary's, the policy
  revision of the registration whose token the connection holds; `runtime` for anything
  the agent runtime reports, which is its word. On the direct path the runtime's client
  lists for the canaries and the check too, so no listing there drafts from hints:
  classify such a server with `classify-draft --project`. The kept listing keeps the
  report as control named it; a row an earlier worker kept names neither, and drafts
  nothing. The draft pins each tool by its reported digest, `read` where the reported
  listing's hint is and `unclassified` for any other hint, a `write` hint included; a tool
  outside the server's `tool_prefix`, or named as no classification can hold, is left out;
  no model is asked (`classify_draft.hints_draft`). It is stored as
  `classify-draft --project` stores a draft, with no model named, at most 1,024 tools,
  with the listing it came from (its digest, when it was taken, its scope and policy
  revision) and who asked beside it, which the draft answers (`source: hints`, `listing`,
  `requested_by`). It is refused for a server its policy does not classify `accepted`, one
  with the catalog's or none, for a latest listing that is the runtime's, a run's or
  listed under another policy revision (`conflict`), and with no listing reported
  (`not_found`). The workspace relays an admin's request
  (`POST …/mcp-services/{server}/classification/drafts`, `{"source": "hints"}`,
  `require_admin`, MC-42) and answers the draft with its project. Its widenings count from
  what is in force while the server awaits, every call denied: every tool the draft lets
  pass unasked, or whose escalation a session's or the project's grant may answer, is
  marked, whatever the policy's `effects` make of `unclassified`.
- **Acceptance per project** is CL-3's: the edited draft must name only the draft's tools
  with the draft's pins (with no classification in force and no drift, the server's tools
  are known from that listing alone), and each project's acceptance is its own revision,
  with its own widenings. A hints draft is accepted only while the project's policy still
  classifies the server `accepted`. Each acceptance, and each re-acceptance of a drift,
  names the user the workspace relays (`by`, worker protocol 29), which the revision's
  record (`accepted_by`) and its event (`actor`, with the Authentik `sub`) keep; the
  worker's protocol moved to 29 for these fields and the new route (lane M5's change of
  `GET /v1/runtime-classifications`, which takes no server now, only relaxed a check, and
  is in it too). Once an acceptance is in force, the owner's next poll replaces the
  connector, whose fence admits the classified tools, and its registration serves the
  server. "Accept for every project the server is assigned to" is one such acceptance
  per project, which the app's page (M6) makes; no route takes several projects at once.
  Without an admin group configured, every workspace user may accept, as D104 has it for
  every admin action; M6's page should say when no admin group is set. A project's drafts
  of a server are kept to the newest 64 as each is added (`PolicyStore`), so that listing
  them reads no more.
- **What a class may do stays the operator's** (MC-33): a revision names classes only (the
  strict dialect refuses any other key), and the policy's `effects`, grant ceilings,
  `browser_automation` and `lockdown.mcp` decide each class, as for any server.
- **What control observes** (MC-43; `managed/approvals.py`): control's hub hands each
  changed registration it reads to `Observations`, which records, on a thread of its own,
  events of the way `owner` (actor `control`) on the assignment, each when its state there
  changes:
  - `awaiting`, with the reason and the policy revision compared, when the server is left
    out awaiting its policy or the ceiling, again under each new revision while it waits;
  - once a later registration holds it, served or for listings only, `approved` when the
    operator's side changed, else the neutral `held`. A record change ends a wait too (its
    URL or headers made those the policy names, or the server or assignment made again),
    and control cannot tell which change a registration shows, so a server whose record
    or assignment changed after the wait compared, by anyone but control (any way but
    `owner`), is `held`, under whatever policy revision: hidden across an unrelated
    revision and then made to match the policy, or changed within the poll that brings a
    new revision. Otherwise the ceiling decides by the policy's name and host of the
    server, so a server held after awaiting the ceiling was approved; one held after
    awaiting its policy was approved only under another policy revision than the one it
    last awaited under. A policy approved into `awaiting_classification` is the operator's
    approval; an admin's acceptance after it is not, and is the worker's
    `mcp-classification-accepted`;
  - `listed` when the server is first held for listings only otherwise, and `served` when
    one last held so is served: what the offer uses while a registration is missing.

  The latest observation of the assignment decides what is due, so polls and control's
  restarts write nothing again, and an approval made while control was down is recorded at
  its first read. An approval of the operator's made while a record change also took the
  server through its wait, or out of it, is recorded `held`: the observations err towards
  missing an approval, never towards crediting one. One race remains: a registration shows
  the records as its owner read them, so a record change made between that read and
  control's first read of the registration, before any event of the wait it shows was
  written, is not seen as one; it credits an approval only for a wait on the policy, and
  only if the project's policy revision also changed before the owner's next read. At most
  eight observations of one assignment are written an hour, approvals aside: the eighth is
  `paused`, with the state it saw, after which only an approval is written until the hour
  has passed. A pause that saw the server waiting is that wait, which an approval ends as
  it would an `awaiting`, so the cap loses no approval; and since no wait is written while
  paused, at most one approval is. A flapping owner grows the events by at most eight an
  hour per assignment, and the approvals by no more than the waits they end. Each approval
  is also the log line `managed approval observed: …` ("served", or "held for listings
  only"), said even when its event cannot be written; no observation is a
  `managed change:` line, and none moves the records' revision the owners follow. No
  operation may be made as the way `owner` (`policy_denied`), and none has an undo.
  **Version 100's own definition** now admits `owner` in `managed_events.way`, since
  versions 100 and 101 are unreleased: there is no migration of the lane's own. A store
  made at version 100 before this change keeps the old check and refuses these events:
  control logs that at error and keeps what it observes in memory until it restarts, each
  approval still said in its line, as M2 said them (but for a wait a record change may
  have ended), and nothing recorded.
- **Not built:** a draft by the drafting model from the app (MC-32's second way). Control
  makes model calls only within a run's attempt (`HostLoops.model_capability`), as lane M5
  found for a fetch's pass, and the tools' descriptions and schemas a model drafts from
  reach no trusted component (a reported listing carries names, digests and hints); the
  two are a lane of their own. `sandbox-science-harness classify-draft --project` remains
  the model's way, from a listing the operator takes. The app's pages (Classify, the
  reason shown) are M6's: until then the workspace's service list shows such a server
  `not_in_policy`. The existing draft view of the workspace's Classification tab says a
  hints draft is the reported listing's, which one and who asked, not a model's. Nothing
  here has run on real OpenShell or a cluster (M8). The lane's product code came to about
  1,220 lines added and 170 removed with the two review rounds' fixes, past the M
  estimate, most of the growth the observations, the listing-only offers and the hints
  drafts' provenance.

### M5 as built

Built on 2026-12-15: MC-34 to MC-41, and fixtures F10, F11 and F12, with the fake OpenShell
CLI and local repositories; F15, a fetch sandbox on the cluster, is lane M8's. These are
the limits.

- **Fetches** (`orchestrator/managed/fetches.py`; control store version 101): a table,
  `managed_fetches`, one row a fetch, with its source, the origin, ref and path it fetches,
  copied from the source when it is asked (a full hash in lower case), its state, its
  commit and import, who asked it (an `Actor`), and its detail (the owner's reason,
  `unchanged`, the license, the signatures, the files withheld, the pass); a unique index
  keeps one fetch of a source open (MC-4), and triggers keep a fetch's inputs as asked, a
  fetch that ended as it ended, and refuse any deletion. Asking one (`fetches.ask`, the
  CLI's `fetch`) goes through the operations' write: an app actor who is not an admin, a
  source there is not, an archive source, a ref, asked or the source's own, that is not a
  branch, tag or hash, and a second open fetch are refused, each refusal an event. An open
  fetch is ended by `fetches.cancel` (`managed fetch SOURCE --cancel`), `failed` as
  cancelled by its actor, which another ask needs first. A fetch of a file's source is
  allowed: it changes no record. The ask is an event `fetch` of the source, and its
  ending, or its first wait for the host, an event `fetched`, attributed to who asked, or
  to who cancelled it or removed its source; the source record's revision is unchanged by
  either. Removing a source fails its open fetch. A fetch's pass runs before its import,
  and the import and the fetch's ending `done` are one transaction that first finds the
  fetch still open. So a cancel, or the source's removal, at any time before that keeps
  no import, which no pin could then name: what stays is content no import names, the
  snapshot's files and skills, and what the pass derived and embedded for it, kept by
  snapshot as a cache, and only for a pass that ran (a pass its budget refuses keeps
  nothing first); what the pass cost is an event `pass` of the source, since the
  fetch that ended keeps nothing more. A cancel after that finds no open fetch. The host's
  owner goes on with its other fetches. A fetch never moves a pin. The owner's
  reasons lose their control characters. The import is recorded as made by who asked the
  fetch. The source record's own `state` stays `unknown`: `awaiting_source_host` is its
  fetch's state.
- **The helper policy** (`policy/helpers.py`, MC-35): a project policy that denies by
  default and has only allow rules for exact hosts on port 443 (or the default ports),
  `git` with `git_service: upload-pack` (skill sources) and `http` with `GET` and `POST`
  (auth, for lane M7), and no packages, monitors, MCP servers, credentials or data.
  A host is one kind's: the fetch sandbox is bound to the whole helper policy (it is not
  split into a revision of each kind), so a host listed for both would admit a fetch
  sandbox's `GET` and `POST` through the auth rules; such a file is refused, and M7, which
  writes auth rules, splits the policy by kind if a host must be both. `sandbox-science-worker
  policy add --helpers` checks that shape on the bytes it then stores, read once, and grants
  the revision to the project `ss-helpers` alone: it is refused beside `--project`, and
  `--project` may not name `ss-helpers`; no project of the control store may be made with
  that name. The worker's `GET /v1/runtime-classifications` now takes no server, for the
  policy alone.
- **Fetch sandboxes** (`launcher/runtime_manager/fetches.py`, MC-36): with
  `runtime-manager.json`'s `fetches` (the image git runs in by digest, its Python, a Kata
  placement, a claim, the ceiling, the targets and the deployment's floor, the worker's
  `admin_hosts` and `owner_addresses`, read when the settings are), the manager reads
  control's open
  fetches at each poll (`GET /managed/fetches`), and the helper policy in force through its
  worker client, checking its digest. A source not on an `https://` host the git rules
  list, or any while there is no helper policy, is reported `awaiting_source_host` and no
  sandbox is made (F10); so is one whose host the deployment's floor or the ceiling
  refuses, which compiles no endpoint. Otherwise the policy is compiled as a research
  sandbox's (`compile_sandbox`, under the same floor as `policy add`) and narrowed to the one host's egress endpoint on 443, dropping the
  package cache's; the sandbox is made with `create_owned` (recorded first, labelled
  `sandbox-science.io/project=ss-helpers` and `sandbox-science.io/fetch=<id>`, no
  provider, the claim mounted read-only at `/sandbox/.anchor`) and bound with the connector
  binding to the revision compiled; the fetch program (`fetch_program.py`, stdlib only)
  runs as `python -I -c` with git's transports limited to HTTPS, and lists the whole tree
  only under the pack's directory (the license files from the top's own entries); its
  output and its exit share one deadline of 600 s, past which it is killed, and its standard
  output is read to at most 48 MiB; then the sandbox is deleted and unbound by its record,
  and the result is posted to control (`POST /managed/fetches/{id}/result`), with 300 s for
  control's answer. A result control does not take, or does not answer for in time, fails
  the fetch rather than being made again; the line of the program's that the manager logs
  and reports loses its control and escape characters. A record whose
  deletion is not confirmed stays, and every poll deletes recorded sandboxes before it makes
  another, so fetches wait behind one. Fetches are made one at a time. The claim is
  read-write-once: when a fetch's Pod lands on another node than the last one's, the claim
  must first detach there, and a slow detach can keep the new sandbox Provisioning past
  `start_timeout` (300 s by default), which fails that fetch, to be asked again. The claim
  holds nothing and is mounted read-only, so read-only-many would suit it, but whether the
  usual replicated block classes (Longhorn's among them) provision an empty volume in that
  mode is not checked here, so it stays read-write-once. An unrecorded
  `ss-fetch-` sandbox is not swept, since the record is written before the create. That
  OpenShell admits the labels, the claim and the narrowed policy under Kata, that the
  profile's image runs the fetch program, and that the middleware decides a fetch sandbox's
  upload-pack by its `ss-helpers` binding, are lab checks (F15).
- **A site** ([bundle](../KUBERNETES-BUNDLE.md#fetch-sandboxes-opt-in)): the bundle's
  `[fetches]` (a site profile, whose image needs git and Python, and optional requests and
  limits) needs `[connectors]`, beside which the manager's worker client binds no runtime
  sandbox. The bundle renders one fetch claim, `<name>-fetch-<10 hex>`, in the sandbox
  namespace with the anchors' size, class and workspace labels; `site` gives the manager its
  `fetches` (the profile's image, Kata class and node labels with the fetches' sizes, the
  claim, the ceiling and targets its Secret holds with connectors, and the worker's floor),
  puts `ss-helpers` in its
  worker client's projects, and writes `bootstrap/helpers.yaml` from `[skills]
  source_hosts` (git upload-pack to those hosts on 443; no rule without hosts, which a
  notice says), with the README's `policy add --helpers` command that stores it. `[mcp_direct]
  auth_hosts` (M7) is not read yet. A site without `[fetches]` renders as before.
- **The check** (`orchestrator/skills/objects.py`, MC-37): the result is a JSON header
  (version, object format, commit, default branch, tag) and objects in `cat-file --batch`
  form. Every object's ID is computed (SHA-1 or SHA-256) and must be the ID it is sent
  under; every object must chain to the commit (its tree, the trees under it, the blobs
  they name, the tag naming the commit); a tree under the pack's directory that is
  missing, another commit than a full hash asked (in either case, as git reads one), a tree
  entry named with a `/` or nothing, a mode of anything but octal digits (no sign, space or
  underscore, as git reads one), a tree over 64 folders deep, more than 4 × 4,096 + 2
  objects, or more than 4 × 4,096 entries visited, trees and every revisit of a tree shared
  by several paths included (a few trees naming the next twice would otherwise make the walk
  exponential), an entry's mode over 7 bytes or name over 255 bytes, both bounded before
  either is sliced or decoded, or more than 16 Mi characters of paths built (every path
  below a folder repeats its name), refuse it; and so does any other failure in reading the
  result, which the check turns into its refusal rather than an error of control's, and
  logs by its kind, with where it was at debug, so that a fault of control's own stays
  seen. The
  visits count what the walk reads, not what `from_git` lists: the top's own entries, the
  siblings on the pack's path and the trees, as the fetch program's `ls-tree -r -t` counts
  trees too; so a repository with over 16,384 entries at its top, along the pack's path or
  under the pack's directory, trees included, is refused in Kubernetes, though `from_git`
  on a host may import it. Modes are read as git reads them (`040000` is a tree, `100664`
  a file). The fetch then fails with the check's reason and keeps nothing (F11). A blob a
  tree names that the result leaves out is left out of the pack as "over 1 MiB, or withheld
  by its sandbox", which the check cannot tell apart, and the fetch's detail counts them
  (`withheld`). The pack is selected by the import's own selection and checked by its own
  validation. Signatures are recorded as `signed` (`commit` for a `gpgsig` header, `tag`
  for an annotated tag with a signature block), never verified or required: a compromised
  fetch sandbox can make a commit of its own that says it is signed, so `signed` is no
  trust signal, and M6's page must not show it as one. SHA-1 is plain SHA-1, without git's collision
  detection. The manager listener's result route reads up to 48 MiB; aiohttp's bound is the
  listener's, so its other routes read as much before refusing a body past their own
  bound, still only with the manager's token.
- **On a host** (`orchestrator/managed/owner.py`, `launcher/fetches.py`): `up` runs
  `sandbox-science-harness managed fetch-owner` at a 30 s poll when the control store's
  files changed since they were before its last pass (a fetch asked during a pass is a
  change, and the pass's own writes cost one more pass, which writes nothing), with `[skills] source_hosts` and the pass's models; it
  fetches with `from_git` and the user's git a source whose `https://` or SSH host is
  listed, and any other, a local path included, waits. Its result is the user's git's, as
  `skills import`'s is, and is not checked as a sandbox's is.
- **The pass** (MC-39): with the source's `model_pass` and an owner's runner, the pass and
  the embeddings run after the import, within 100,000 tokens by an estimate (the catalog's
  messages and the embedded texts, ASCII at four bytes a token and every byte of any other
  character as a token, since text no tokenizer has seen, such as rare characters, can cost
  a token a byte; and the whole answer); past it, `refused`. The owner's crypto packs come
  to 92,580 and 93,564 tokens by it (`crypto-analysis-skills` and its `-general` sibling, at
  their default branches on 2026-12-15), near the 100,000 the owner accepted, so a pack that
  grows a little passes it. The budget is the operator's setting: `[skills] pass_budget` in
  the host's config, which `up` gives the fetch owner (`--pass-budget`), and in a site's
  file, which `site` writes into control's settings as `fetch_pass_budget` with
  `[fetches]`; 100,000 by default. The pass's
  call is made once: a fetch's budget counts it once, and the next fetch of the same commit,
  which keeps the import, runs a pass that failed again. Only the host's owner has a runner (the gateway, as `skills import`
  calls it, its calls for no project): control has no model connection for a fetch, so a
  Kubernetes fetch's pass is `skipped`. The import's report then has no `derived`: what
  the pass derived and its cost are in the fetch's `pass`, and the store keeps the derived
  metadata by snapshot as before; showing the deployment's managed usage is M6's.
- **License** (MC-40): every git and archive import's report has `license`, the file in
  the pack's directory, else at the repository's or archive's top, and its first line that
  is not blank, as plain text of 200 characters at most, or `{"file": null}`.
- **Pin and unpin** (`orchestrator/managed/pins.py`, MC-41): `SkillStore.pin` and the new
  `unpin` run in the operations' transaction with an event `pin` or `unpin` of the source
  naming the project, the revision, the import and the changes, at most 200 skills of each
  with how many more; the built-in skills are
  pinned first, as `skills pin` does. A pin's owner is the actor of its latest pin or
  unpin event; a pin with none (`skills pin`, `up`) is interactive, and `skills pin`, which
  `up` and `skills update` run and which keeps no event, refuses to move a file's pin. A
  file's `pins` name fetched revisions by their full hash, a commit's or a SHA-256 (the
  example in MC-11 abbreviates one): a file is applied again and again, and a prefix is no
  pin of a revision. Pins and fetches keep full hashes; `managed pin` takes a prefix of 12
  or more digits interactively, refused when it names imports of more than one snapshot,
  and shows the revision it pinned. Its apply adds, moves, keeps, adopts (with
  `--adopt PROJECT/SOURCE`, only an interactive pin) or removes the pins it owns, in its
  dry run too, and an interactive change of a file's pin is refused, naming the file. A
  pin cannot be detached, and undo of a pin or an unpin (MC-44) is not built. The built-in
  source cannot be unpinned.
- **The CLI**: `managed fetch SOURCE [--ref REF | --cancel]`, `fetches [--source S]`, `pin
  PROJECT SOURCE [REVISION]`, `unpin PROJECT SOURCE`, and the host's `fetch-owner`.

### M6 as built

Built on 2026-12-15: MC-42, MC-46 to MC-48, the browser's half of MC-19 and fixture F1 in
the browser, under these limits.

- **The routes** (`workspace/managed.py`, [workspace](../WORKSPACE.md#api-v0)): `GET
  /api/v0/managed` answers the records as the pages show them, for every user (MC-42: the
  member reads them, credential metadata included): each server with its credential's
  key names, state, who set it and when and when it was applied, and each project it is
  assigned to in its state there; the deployment's projects, whether each is a
  connector project, its open sessions and its connector; each source with its latest
  five fetches, its latest twenty fetched revisions (read so, by the store) with their
  license lines and the origin and ref each was fetched from, flagged when that is not
  the source's origin now, its host when this deployment's fetch owner fetches from it
  (an origin of the kinds serve's `--source-schemes` names, the overview's
  `source_schemes`: https and SSH on a host, https alone in Kubernetes, whose bundle
  says so beside `[connectors]`, a render without them staying as it was, MC-35), and
  the projects that pin it, each pin with its owner; each
  record's revision and owner, with the digest of its file's last apply; the removed
  records' last revisions; and the import passes' tokens and cost, summed by the store
  over the newest 1,000 fetches (MC-39). `GET …/events` pages the events by kind, name,
  way and actor as shown (`ManagedRecords.events` gained those filters and a `before`),
  each with whether the app's undo reverses it now: a record's latest change that has an
  inverse (`store.has_undo`), on a record the app may change, that the store's undo would
  not refuse the app (`store.undo_refusal`, which takes the way, `app`, and no actor of
  the reader's), and that makes no connector project or assignment again in a project
  the deployment has not.
  `GET …/sources/{source}/revisions/{revision}` is one fetched revision's import report.
  The writes are one route each, with the CLI's verbs: a server's add, change, disable,
  restore and remove, a credential's withdrawal,
  a connector project's add and remove, an assignment and its removal, a pin and an
  unpin, a source's add, change and remove, a fetch and its cancel, a detach and an undo.
  Every one calls `require_managed_admin` first, so that a member's write is a 403 that
  reads and writes nothing, not even an event (the store's own refusal of an `app` actor
  who is not an admin stays behind it); without an admin group it refuses every session
  but the operator's login link (`Identity.login`, set where the session opens: one
  Authentik's token opened is never the login link's), since every user Authentik admits
  would be an admin then (D104 as amended). Forward auth opens no session for a username
  the records could not name as an author (`contracts.model.UserName`: printable, so no
  separator but the space, such as a no-break space or a line separator, at most 128
  bytes as `authentik:<username>`), saying so at sign-in, so that every session's change
  is one the records can attribute; the withdrawal calls
  `require_credential_admin`, refused to everyone without an admin group, the login link
  included, as M3 left the setting. Each builds `Actor(way="app",
  name, sub, admin)` from the session the guard found, never from the body, and goes
  through the operations the CLI uses (`ManagedRecords`, `fetches`, `pins`), in the
  workspace's writer; the guard takes a write only with a session (its cookie, SameSite
  Strict, or the Authentik token its outpost adds) and the server's own `Origin`, which is
  the barrier against another site's page. A body is read within 16 KiB, strictly
  (`extra="forbid"`), and refused naming its fields and what is wrong with them, never
  what they held, nor a dictionary's key or a field the body made up (a value pasted as a
  header's name would be said again), a record's own field name excepted; a path's name,
  and a detach's, that no record could have is refused before anything is read, with no
  event. The app sets a server's fields but its adopted provider and the servers behind
  it, which a change keeps from the record as it reads it (MC-50; a conflict, MC-3, if it
  moved since the admin read it), and adds git sources only. An undo is the store's
  (`ManagedRecords.undo`), which refuses for everyone a removal that went with another
  record's (`with`: a server's assignments and credential, whose undo would put them on a
  server made again under the name), and refuses the app a change of a server's adopted
  provider or of the servers behind it, and one that would leave an archive source; the
  route refuses an undo that makes a connector project or an assignment again in a
  project the deployment has not, as the routes that make them do. The app pins a
  revision of a managed source alone (`pins.pinned`): one the records hold, have not
  removed and can read, so that every pin it makes is one the Settings page shows; a
  pack the CLI imported under a name no record holds is the CLI's to pin, and an unpin
  takes any. The credential route (M3's) takes the server's revision the envelope was
  sealed for (`server_revision`, which the page always sends): a server changed since,
  its headers, scheme or provider perhaps, is a 409 naming the revision it is at, and
  nothing is pending for the registrar, which would otherwise refuse it later.
- **Revisions** (MC-3): every write of a record names the revision it read; the
  overview's `removed` gives a tombstone's last revision, which a record made again
  under its name names, as the store requires. A form names the revision it opened with,
  and so does each confirmation (`ConfirmAction`), never the page's latest, which the
  page reads again every 30 seconds and after each change: a change another admin, the
  CLI or a file made meanwhile is a 409 that changes nothing, its `details.revision` the
  revision the record is at, and the page reads the records again, says that nothing was
  saved, and offers the form with the record as it is now (or asks the confirmation
  again). A credential's form is sealed for the server as it opened with it, and refuses
  to seal once the page shows the server changed. Pins and fetches are not records and
  name none: a fetch is one open at a time (MC-4), an undo is refused for a change that
  is no longer its record's latest, and two admins' pins of one source in one project end
  with the later one's.
- **Control's status** (MC-15, MC-16): the workspace now reads each left-out server's
  `reason` and `approval` (the entry, the revision compared, the command) and the slots'
  `max`; the project's service list names the reason (`McpServiceView.reason`). Without
  control's status (no `--mcp-check`, or the direct path) the pages show the records' own
  states and say why; a server whose record holds it back for no reason is `Active`, its
  state per project shown beside the project.
- **The sealing** (`web/workspace/src/lib/sealing.ts`): WebCrypto as `contracts/sealing.py`
  seals: ECDH P-256 with a key made for the envelope (its private half not extractable),
  HKDF-SHA-256 salted with the two points, AES-256-GCM with a random nonce and the
  associated data as Python makes it, keys in sorted order, `"scheme": null`, headers by
  code unit, `sealed_at` as `max(Date.now(), last + 1)`. The key's ID is computed from its
  point, and a key whose served `id` disagrees or whose point is not on P-256 is refused.
  The page knows no deployment of its own to check the key's against, so it seals for
  the deployment the key names, and trusting the key is trusting the workspace that
  serves it (the threat model's residual); the registrar opens only an envelope bound to
  its own. A bound the registrar would refuse is refused
  before sealing, and so is a value that is not 1 to 8,192 characters (code points, as
  Python counts them), not printable by `/^(?:[^\p{C}\p{Z}]| )+$/u`, or past 32 KiB of
  JSON together, each refusal naming the key, never the value. **Interoperability** is
  shown three ways: `sealing.fixtures.json` holds vectors that `test_sealing_browser.py`
  checks are what `sealing.seal` makes with each vector's key and nonce (derived from
  `test-secret-…` seeds) and opens with the registrar's key; `sealing.test.ts` makes each
  of them byte for byte with WebCrypto, the pinned associated data among them; and the F1
  check below sealed a credential in Brave's WebCrypto, whose envelope Python's `unseal`
  opened for its server and refused for another.
- **Where a value is in the browser**: in its field (`SecretField.svelte`) and the form's
  state while it is typed. The field is a text field masked as it is typed
  (`-webkit-text-security`), no password field, in no form, with `autocomplete="off"`
  and the marks the common password managers read (`data-1p-ignore`, `data-lpignore`,
  `data-bwignore`, `data-form-type="other"`), since browsers and password managers offer
  to keep what is typed into a password field whatever `autocomplete` says; it has no
  `maxlength`, so a pasted value is taken whole and one past 8,192 characters is refused
  naming its key, never cut and sealed. When a credential's form is sent, or once Add
  server's server is stored, the values are copied into one object and the fields are
  emptied, they are sealed, the plaintext's bytes are overwritten once encrypted and the
  object emptied, whatever the outcome; an addition refused (a name another admin took
  meanwhile, say) leaves the whole form, values included, for another name. Escape or
  Cancel removes the form with its state. No draft store, `sessionStorage` or log holds
  it, and only the envelope is sent (a DOM test and the browser check look for the value
  in every request, field and stored item). JavaScript's strings cannot be wiped, so the
  typed copies wait for the garbage collector; a browser or password manager that
  honours none of the marks may still offer to keep the value, and a browser that masks
  no text shows it as it is typed.
- **Settings → Connectors & skills** (`ManagedPage.svelte`, `#/settings/connectors`, in the
  sidebar's footer for every user, laid out as the project's Settings is, with its section
  links beside it): the summary line; server cards with every MC-46 fact and action, and
  for each project awaiting the operator its entry as YAML (`mcp.servers.<name>` nested,
  any string YAML could read as another type quoted) and its command, each to copy; the
  projects table, each change asking first and naming the project; source cards, with
  Pin in a project and Unpin beside each pin, each naming its project; the
  pending approvals, a source waiting for its host among them with the helper policy's
  command in words (its host through `visible()`; a source whose origin is of no kind
  the deployment's fetch owner fetches is fetched by none, which its card says, naming
  the kinds, and waits for no approval of the operator's), and,
  while control's status is not read, that what the servers wait for is not known, never
  that nothing waits; and the activity with Undo. Forms and confirmations open beside
  their button (`Popover`, `ConfirmAction`), never in a side panel. A header's name or a
  provider key that looks like a pasted value (`looksSecret`: 24 or more letters and
  digits, both, with no dash) is said before the server is saved, and saved only when
  asked again. A member sees every control disabled with the reason (`managedBlock`);
  without an admin group the page says that only the operator's login link changes these
  here, a user signed in through Authentik seeing them read-only with the reason, and
  that credentials are the operator's to set. Each fetched revision shows the origin and
  ref it was fetched from, flagged when another, on its card and in both pin pickers. A
  commit's word that it is signed is shown as recorded, never verified, and no reason to
  trust a pack (M5).
- **The projects' pages** (MC-47, MC-48): the Connectors page opens with **Servers for
  this project** (`ProjectServers.svelte`), assigned servers in their states with what
  the operator must approve, Assign and Unassign, or the action that makes the project a
  connector project, and the link to Settings; `#/projects/<project>/mcp/<server>` opens
  a server's Classification tab, as the Settings page's Classify links. The Classification
  tab of a server with no classification in force (one the records added, MC-31) said
  only that none is in force, and showed no drafts, so M4's hints draft had no way in
  from the page: the tab now says the server awaits one, shows its drafts, and offers an
  admin **Draft from the listing's hints**; `ClassificationDraft` labels a hints draft as
  M4 left it. The Skills page's Pinned sources offer **Pin a source** (a source, a
  fetched revision with its license line, the skills it adds and removes against the
  current pin, then the pin's own added, removed and changed) and **Unpin**, disabled for
  a member with the reason, for a file's pin and for the built-in skills.
- **Fixtures**: F1's API part (`test_routes_managed.py`: the admin's server stored with its
  event, the member's 403 with nothing written), and every write refused to a member
  whatever its body, a write from another origin or without a session refused, a stale
  revision a conflict that changes nothing, a file's record read-only until detached, the
  withdrawal's admin group, no value or envelope in any answer or log line, control's
  reasons and approvals, the events' filters, pages and undo, a source fetched,
  cancelled, pinned and unpinned, names refused before any event, a body refused without
  repeating it, a project of another deployment, an adopted provider kept, and the
  passes' usage; after the review, every write refused to an Authentik user without an
  admin group while the login link makes it, undo refused what the routes refuse, the
  app's pin of a source no record holds or one removed, a value pasted as a header's
  name never said again, a detach's bad name, and each revision's origin and a source's
  host. The store's tests: a cascaded removal's undo, the app's undo of the operator's
  fields and of an archive, the app's pins, the passes' usage summed by the store and the
  latest imports read alone. Vitest: the sealing's vectors and refusals, the states and
  their words, the summary, the approvals and the YAML, and the pages in a DOM (a
  member's view, no admin group for the login link and for an Authentik user, an admin's
  add and seal whose envelope the test opens, a file's record until detached, the
  projects table, the project's servers, a hints draft, pin and unpin; and after the
  review, an Edit form, a source's form, a confirmation and a credential's form each
  naming the revision it opened with and offering the record as it is now, a pasted
  value taken whole and refused past the bound, a header name that looks like a value,
  approvals not known, and a revision from another origin; after the re-check, a
  credential naming the server revision it was sealed for, a name taken meanwhile that
  keeps the form, and a source's host only for the origins the deployment fetches; and
  in the routes and at sign-in, the events read for a session named as no record could
  name it, a username with a no-break space or a line separator refused at sign-in, a
  credential sealed for a server changed since refused at once, and the hosts by the
  deployment's origins). **F1 in the browser**: a
  throwaway workspace (a temporary state directory with two projects, a test sealing key
  and a file's server) behind a local TLS proxy, with
  login through forward auth from HS256 tokens minted with a synthetic secret, an admin
  group set; in headless Brave the admin added a server and sealed its credential (no
  request or field held the value, and Python opened the envelope), found the file's
  server read-only until Detach, made a connector project and assigned the server; the
  member saw it all read-only with the reason, and each of the member's writes from the
  page's own origin was a 403.
- **Not built**: Connect, Reconnect and Disconnect of an OAuth server waited for M7, and are
  wired since (lane M6b, in [M7 as built](#m7-as-built)). "Accept for every project the server is
  assigned to" (M4) is not built: a hints draft is a project's, made from its own
  connector's listing, so each project's is accepted on its Connectors page. A draft by
  the model from the app stays unbuilt (M4). An archive source uploaded in the app
  (MC-34) is not built: archives stay the CLI's and a file's, and the app adds git
  sources. Editing the servers behind a portal is the CLI's and a file's. Undo of a pin
  (M5). A removal's confirmation lists each affected project's open sessions, not the
  runs in flight, which the workspace does not know. The passes' usage counts the fetches
  kept (the store's newest 1,000) and not a cancelled fetch's pass, which only its event
  keeps. The F1 check ran without control, so the owners' reasons were shown in the route
  tests and the DOM tests with a fake control, not in the browser. The lane's product code
  came to about 4,700 lines with its docstrings, comments, styles and markup (the
  workspace's module about 1,100 of them), well past the L estimate, most of it the pages.

### M7 as built

Built on 2026-12-15: MC-51 to MC-60, and fixtures F16 to F20, with the fake OpenShell CLI
(modelled on OpenShell 0.1.12's providers as lab F21, its CLI source and its profiles
documentation show them), a fake authorization server and the MCP server it guards,
reached through a test proxy by name over TLS; nothing has run against a real
authorization server, the owner's portal or real OpenShell (M8). M6's pages show each
connection and offer its buttons since lane M6b (below). Its adversarial review's findings
(one high, four medium, six low and their notes) are fixed as described here, and so are
its second review's (one medium, seven low
and six notes, marked "second review") and its third's (seven low and a note, marked
"third review"), and the owner's decision of the same day that a
disconnect revoke the grant: the registrar holds the refresh token sealed, refreshes the
access token and revokes the grant (MC-57's option C, MC-56 and MC-59 as amended), with lab
F22's findings on how OpenShell 0.1.12 takes the pushed token. These are the limits.

- **Records** (control store version 103, `orchestrator/managed/connections.py`): a row a
  server in `managed_connections`, its revision moving one at a time and never deleted,
  with the connection's state and what discovery found (`Connection`, never a token), the
  server URL its registration and grant were made for (`made_for`), the client secret a
  registration issued, sealed to the registrar's key, while that registration stands, and
  the grant's refresh token, sealed alike, while the grant stands (`refresh`); and a
  row an attempt in `managed_attempts`, kept: the SHA-256 of its `state`, taken once by a
  unique index and a trigger; its PKCE verifier and, once called back, its code, sealed,
  only ever cleared (under `secure_delete`, the write-ahead log truncated after, as M3's
  envelopes); who began it and who completed it, and for one the app began, the SHA-256 of
  its browser session's binding; one open a server. The state is `awaiting_connection`,
  `connecting` (no live connection while something is under way), `connected`,
  `scope_needed` or `reconnect_needed`; `step` says what is under way: `discovering`,
  `awaiting_auth_hosts` (naming the host), `ready`, `signing_in`, `exchanging` or
  `disconnecting`. A live connection keeps its state while a reconnect runs, so the server
  stays served. A server's state in `managed list` is its connection's while live, else
  `awaiting_connection`.
- **A server that changes** (review M1, L2): the change of a server record that names
  another URL than its connection was made for, or is no `oauth` server now, and its
  removal, retire its connection in the same transaction (`connections.retired`, called by
  `store.put` and `store.remove`): its attempt ended, `awaiting_connection` at once, so no
  project is given it; a grant revoked first, as a disconnect's, with the registration and
  client secret it was issued under, kept for that alone and made for no URL, so that
  nothing else takes them; then the registration dropped, its sealed client secret and
  refresh token overwritten, so that a server changed, or removed and added again,
  discovers anew; and the provider deleted only after the revocation (M3's deletion asks
  `connections.holds` first, whatever became of the record). The registrar's poll catches
  a connection made stale any other way.
- **Connect** (MC-54, MC-55): an admin's from the app, the operator's from the CLI, of an
  active `oauth` server whose record has an `https` URL on a host name (no IP address,
  fragment or user) and OAuth scope tokens, both checked at every write of the record too
  (review M2), and its own provider (one adopting a provider is refused: `ss-mcp-<name>` is
  the registrar's). Each server has a redirect URI of its own, the workspace's
  `/oauth/callback/<server>/<segment>` (review H1), its segment 22 random characters made
  for each registration, so that no server's is a prefix of another's for an
  authorization server that matches redirect URIs by prefix, and none is guessed (second
  review, note 3), on the origin the workspace records in control's
  state directory at its start (`oauth-callback.json`: its public origin, or on a host its
  loopback address over plain HTTP; any other `http` origin records none, and Connect is
  refused): the origin its sessions are on, which both ways use. The first Connect, or one
  whose registration is for another redirect URI or another URL, or whose client was
  refused, asks the registrar's discovery and answers `discovering`; the next makes an
  attempt: 32 random bytes of state, 64 of verifier (86 characters), its S256 challenge,
  the scopes (below), `resource` and the redirect URI, after the authorization endpoint's
  own query, none of whose parameters may be one of these. Its URL, with the state, is in
  that answer alone. A new attempt ends the open one. An attempt the app began is bound to
  the browser session that began it: the route sets a cookie of its own, 32 random bytes
  new at each Connect, never a value the browser sent (second review, note 1):
  `__Host-sandbox_science_oauth-<port>` over HTTPS, `Secure`, `HttpOnly`, `SameSite=Lax`,
  `Path=/`, no domain, so that a browser keeps it for this origin alone; on a host's
  loopback over plain HTTP the same without the prefix and `Secure`, which a browser may
  refuse there. The attempt keeps its SHA-256 (review L4).
- **Sealing** (`contracts/oauth.py`): M3's construction (`sealing.seal_bytes`,
  `open_bytes`), under a label of its own (`sandbox-science managed oauth v1`), so that no
  connection's envelope opens as a credential's or the other way round; its associated data
  binds the deployment, the server, the attempt's (or the registration's, or the grant's)
  ID, the kind (`verifier`, `code`, `client_secret`, `refresh_token`), when it was sealed,
  and the issuer, token and
  revocation endpoints, client ID, redirect URI and resource: a control that hands the
  registrar another token or revocation endpoint (review N1), client or redirect URI than
  the attempt's gets nothing opened, so no code, token or client secret goes where its
  registration did not say. The workspace and the CLI seal the verifier and the code with
  `cryptography`, which `pyjwt[crypto]` gives the workspace and the launcher's image
  already has.
- **The callback** (MC-54), **not as specified**: a cross-site redirect carries no
  `SameSite=Strict` session cookie, so each server's redirect URI is a page outside
  `/api/`, `GET /oauth/callback/<server>/<segment>`, served with no session, which echoes
  nothing, takes the parameters out of the address bar and history at once, and posts
  them, naming the path's server and segment, from the same origin to `POST
  /api/v0/managed/oauth/callback`, where
  the session is (behind Authentik the outpost's token opens one either way). As Connect,
  that route takes nothing while no admin group is configured (`require_credential_admin`:
  the operator's CLI completes it then, below). It takes the answer only in an admin's
  session (D104; a member's is refused, as an event), for an open attempt within its ten
  minutes, once, of the server whose callback it came back to (one for another server's
  attempt is refused, kept as a refusal of that server: an authorization server answered
  for a client that is not this server's, RFC 9700 4.4.2, review H1), at the segment of
  its registration's redirect URI (another is refused), whose server's registration is
  still the attempt's; one the app began only in the session that began it
  (its binding cookie's SHA-256 the attempt's); one the operator's CLI began only once the
  admin confirms it: the first answer, without `claim`, names the server, who began it and
  until when, and the page asks the admin to confirm, which posts again with `claim: true`
  (review L4). An `iss` that is not the issuer is refused, and so is none when the
  metadata says it is sent (RFC 9207); an `error` ends the attempt, named only when it is an
  OAuth code; the code is sealed at once, and the step is `exchanging`. When the workspace
  does not take an answer, the page shows the address it was sent back to, for the
  operator to paste into `managed connect --wait`, which completes an attempt the CLI began
  from the CLI. The attempt keeps who began it and who completed it.
- **The registrar** (`launcher/oauth_registrar.py`, at `FENCE_POLL`, beside M3's): it reads
  `GET /managed/connections` (the manager listener in Kubernetes, control's own listener
  with the fence token on a host) and runs each discovery, exchange, refresh and
  revocation in a process of its own, `python -I -m sandbox_science.launcher.oauth_job`,
  hardened as `sealed_provider` is, which reads the registrar's key and holds every value:
  the registrar's and the manager's own processes never hold a code, a verifier or a token
  in clear, only what is sealed. One server's job that cannot be
  made ends its own discovery with why, and every other's is made (review M2). Its requests
  (`oauth_http`, Python's own modules) go to `https` URLs on port 443 of the listed auth
  hosts only, with no IP address, user name or fragment, no redirect followed, at most
  64 KiB read, each request bounded as a whole (30 s, a trickling answer too) and all of one
  job's within 240 s (review L1): on a host from that process to `[mcp_direct] auth_hosts`,
  each a name the floor admits, resolved and checked first, one that resolves to an address
  that is not public refused unless `[mcp_direct] auth_private_hosts` lists it, and the
  request made to the address checked (review N2); an IPv6 address that carries an IPv4
  one (mapped, compatible, NAT64's `64:ff9b::/96`, 6to4) is judged by the IPv4 one, and a
  proxy the environment names (`https_proxy`) is not used, as it would resolve and connect
  out of the check's reach, but for a host `auth_private_hosts` lists, whose addresses are
  not checked (second review, note 4); and in Kubernetes from an **auth
  sandbox**, `ss-auth-<10 hex>` (`launcher/runtime_manager/auth.py`), made for the job as a
  fetch sandbox is, from the helper policy's `http` rules narrowed to its auth hosts on 443,
  through the sandbox's proxy, whose policy and the deployment's floor decide what a host
  resolves to, labelled for `ss-helpers` and the job, bound to the helper policy's revision,
  mounting the fetches' claim read-only (so it needs `[fetches]`, and one helper sandbox
  lives at a time, a lock shared with the fetches, which take it one fetch at a time, at
  most 4 a poll, so that an auth job waiting for it goes after the fetch under way, not
  after a batch: second review, L-4; each server's work runs apart from the others', so
  one server's job waiting for it holds no other server's back: third review, 7), with the
  job's process exchanging its
  requests with it over `openshell sandbox exec`, and deleted and unbound after. A server on
  no listed host waits, `awaiting_auth_hosts`, with no process or sandbox made; so does
  every connection while there is no helper policy. The site renders `[mcp_direct]
  auth_hosts` as the first helper policy's `auth-endpoints` rule (`GET`, `POST`, 443), a
  host being one kind's, and refuses auth hosts without `[fetches]`.
- **Discovery** (MC-53): the server asked without a token, its `WWW-Authenticate` read; its
  protected resource metadata from the challenge's `resource_metadata`, else the well-known
  paths; its `resource` the server's own origin and a prefix of its path on a segment's
  boundary, which is then the `resource` sent; the first of the authorization servers it
  names (at most four tried) whose RFC 8414 or OpenID metadata answers, with `issuer` the
  one it was asked as; S256, the `authorization_code` grant and (when listed)
  `refresh_token` and `code`; a registration endpoint; and the authorization, token,
  registration and revocation endpoints each on the issuer's own host (review H1), so that
  no server's metadata names another authorization server's endpoints as its own, and on
  listed hosts, the authorization endpoint too, though only the admin's browser opens it.
  The client is registered for the server's redirect URI, the two grants and `code`, with
  `none` where the server takes it, else `client_secret_basic`, then `client_secret_post`;
  an answer for another redirect URI, or whose secret does not fit its method, is refused; a
  refusal is named by its OAuth error code alone, never its description. Control refuses a
  registration whose endpoints are not on its issuer's host, or whose client ID or an
  endpoint is another server's under another issuer (review H1). An answer no model takes
  fails the discovery, said, rather than waiting at every poll (review L1). A client secret
  is sealed in the job's process to the registrar's key; a registration access token is
  dropped.
- **The exchange** (MC-54, MC-56): the gateway's listing first, so that no code is spent
  while it does not answer, which waits; a provider of another profile than the server's
  (or one not the registrar's) fails, with the way out (disconnect, wait for the deletion,
  connect again); the sealed values opened; then, just before the token request, the job
  asks the registrar on its standard output whether it may spend the code, and the
  registrar asks control at that moment: yes only while control still has the attempt
  exchanging, until a deadline (`ExchangeJob.until`, `EXCHANGE_SECONDS`, 30 minutes past the
  callback's) that leaves more than the job's own bound (900 s) to take its outcome, so no
  attempt expires, nor is disconnected unseen, while its code is spent (review L5); the
  token request (`authorization_code`, `code_verifier`, `redirect_uri`, `resource`, the
  client's authentication, form-encoded into a Basic header for `client_secret_basic`); a
  bearer access token (a response that names no type taken as one) and a refresh token
  required, the lifetime a number of seconds (an integer, a finite number or digits, as
  servers send it), the scopes granted those asked when the response names none. The
  refresh token is sealed in the job to the registrar's key, under a grant ID of its own,
  and handed to the registrar, which keeps it before the job does anything else with it
  (`{"keep": report}`, the report control is to be told should the job go no further; a
  registrar that does not keep it has what was issued revoked: second review, L-2); then
  reported to control, which keeps it (`managed_connections.refresh`); the access token
  goes into the provider
  `ss-mcp-<server>`, created from a profile generated for the server (`ss-mcp-<24 hex>`,
  which M3's deletion takes): one `OAUTH_ACCESS_TOKEN` credential, `auth_style: bearer` in
  `authorization`, `stable_placeholder: true` with `refresh: {strategy: external}`, no
  endpoint, its create naming no expiry (lab F22 gave one to `update` alone; the first
  refresh sets it); or, for a provider that exists (a reconnect, or a connect while the
  old provider awaits its deletion), updated with the token's expiry (`provider update
  ss-mcp-<server> --credential OAUTH_ACCESS_TOKEN --credential-expires-at
  OAUTH_ACCESS_TOKEN=<RFC 3339, UTC, to the second> --wait`), which its stable placeholder
  keeps for the running processes, so no connector is attached again (lab F22). Each value
  is in its command's environment alone. A reconnect's old grant is queued for revocation
  once the new one is in (below). A grant the gateway did not take, or a token response
  otherwise refused that holds a refresh token, is reported sealed and queued alike, the
  exchange failed, a reconnect's old grant kept, still connected; tokens issued that
  cannot be sealed (a refresh token over 8,192 characters, or none) are revoked at once
  where the metadata names a revocation endpoint on a listed host. An outcome is kept
  (`oauth-exchanged.json`, beside M3's memory) until control takes it, so that a report
  lost is told again rather than a code spent twice. A live connection whose registration
  no longer fits (another redirect URI, a client refused) is not reconnected: it is
  disconnected first, which revokes its grant with the client it was issued to.
- **Grants queued for revocation** (MC-59, second review M-1 and L-5): a grant the
  connection no longer holds is kept, sealed with the registration and client secret it
  was issued under, in `managed_revocations` until it is revoked or its revocation said to
  have failed: a reconnect's old grant, and a grant an exchange got that control could not
  take as the connection's, its attempt ended while the job ran (a disconnect, or the
  server's change, after the job asked to spend the code), or one the gateway did not
  take. Control hands each out as a retired revocation (`Revoke.retired`), which the
  registrar makes with no pause of calls, as no connector uses it, tried again at each poll
  for 30 minutes while it meets trouble that passes, then said failed; the outcome names
  the grant (`Revoked.retired`), and control deletes the row, overwritten, and says it
  beside the connection's own revocation: "the old grant was revoked …", or "the grant an
  exchange got that the connection did not take was …"; a disconnect's says its own first.
  `revoking`, on the connection, counts those still queued. An exchange's report told
  twice queues its grant once (`ON CONFLICT DO NOTHING`, which, unlike `INSERT OR
  IGNORE`, skips no broken check). A late exchange's grant is queued under the
  registration its attempt was begun under (the attempt keeps it), and refused (409) when
  that is no longer the connection's (the server changed, its registration dropped once
  revoked), as is a report of an attempt control does not know (409 is the listener's
  only refusal; the store's passing trouble is 503): the registrar then revokes the grant
  the report holds itself, with the registration and client secret it kept, and tells
  control what came of it (`Revoked.orphan`), which says it beside the connection's own
  ("a grant whose report control could not take was …"), with an event (third review, 5
  and 6).
- **Custody** (MC-56 as amended): the `state` is in the attempt's answer and the browser,
  kept as its SHA-256 alone; the CLI prints the authorization URL that holds it on standard
  error alone, saying it completes the attempt and is to be shared with no one, and none of
  its machine-readable output holds it (review L4); the verifier is made and sealed in the
  workspace's or the CLI's memory; the code passes the browser, the workspace's memory as
  it arrives, and is sealed at once; both are opened only in the job's process and sent to
  the token endpoint (in Kubernetes through the auth sandbox's exec), then cleared. The
  access token passes the token response, the job's process and one `provider create` or
  `provider update` command's environment to the gateway, and nothing of ours keeps it. The
  refresh token passes the token response and the job's process, which seals it: control
  keeps it sealed, the registrar's processes pass it sealed, and only a job's process opens
  it, to refresh (the token endpoint) or to revoke (the revocation endpoint); a refresh
  token the server issues in place of the old is sealed alike, the old overwritten, and a
  disconnect overwrites it once revoked. The registrar's memory keeps a report, with the
  sealed token it holds, only until control takes it, the file then replaced and its old
  bytes overwritten in place (as far as the file system writes in place: second review,
  L-6). That is the trade-off the owner chose for a
  revocation: a refresh token lives sealed on our side, as M3's static credentials do,
  rather than in the gateway alone. A client secret is kept sealed with the connection and
  reaches only the token, refresh and revocation requests. No route, command, page, event
  or log line holds any of them in clear; the fake CLI's journal and the test store dumps
  check it (F16). The binding cookie is the browser's alone; the attempt keeps its SHA-256.
- **Served** (MC-17, MC-24): a live connection's server is given to the owners as a bearer
  server sending `Authorization: Bearer <placeholder>` of `ss-mcp-<server>`'s
  `OAUTH_ACCESS_TOKEN` (lab F21 checked this shape resolves), with the scopes its grant
  holds (`ConnectorServer.scopes`); its policy entry, `mode: oauth` with that provider,
  approves exactly that header and key (`direct_mcp`), and a project whose entry names the
  scopes it may have (`OAuthAuth.scopes`) is not given a connection whose grant holds any
  other, left out `awaiting_policy` with the scopes named (review M4): one connection serves
  every project given the server (MC-51), so the operator's policy bounds what each project
  takes of it. The owners attach the provider as M3's. The provider is kept while the
  connection is live, exchanging or disconnecting (`connections.holds`), then listed for
  deletion with M3's.
- **Refresh and its states** (MC-57, MC-58): the registrar refreshes each live server's
  access token by its expiry, which control keeps from its token response (below), with
  the sealed refresh token control hands it (`Watched`): its job asks the `refresh_token`
  grant at the pinned token endpoint with the client's authentication and `resource`, and
  no scope (a refresh that names none keeps the scopes granted, RFC 6749 6); pushes the new
  access token with `provider update` onto its stable placeholder, that key alone with its
  expiry, as the exchange's update; and seals a refresh token the server issued in place
  of the old, which control stores over it (none issued, the old kept). That token is
  sealed and handed to the registrar to keep before anything else, whatever else of the
  answer is wrong (a lifetime that is no number, no access token, another type: second
  review, L-1), since the server may have spent the old one: such a refresh fails as
  trouble that passes, the new token reported all the same; one the platform cannot keep
  (over 8,192 characters) is revoked, and the grant is for a reconnect; and one the
  registrar does not keep is revoked with the grant's spent token, rather than left live
  with none knowing it (L-2): a registrar gone (its end of the job's pipes closed) is no
  keep, and the registrar answers `go` only once it saved the report handed over (third
  review, 1 and 2). While the registrar's memory cannot be saved at all (a file beside it
  written at each poll fails: a full or read-only disk), it spends no refresh token and no
  code: a refresh fails as trouble that passes and an exchange fails for a connect again,
  each saying why; a report control took that the memory cannot be rewritten without holds
  nothing back, and is forgotten once it saves. One window is left, and fails closed: a
  registrar that stops after it saved the report handed over and before the job read its
  `go` leaves the job to revoke the grant; started again, it tells control the report it
  kept, whose token is then revoked, so the next refresh is refused (`invalid_grant`) and
  the connection asks a reconnect (third review, 4). A job stopped once it handed the
  token over (its bound passed, the registrar stopping) is read for it before it is
  ended. Control must hold the grant's
  current refresh token whatever comes meanwhile, since a disconnect or a reconnect
  revokes what it holds, and revoking a token the server replaced could leave the grant
  live. So a refresh's outcome is kept until control takes it, and at each poll each
  report kept is told first, the server's jobs waiting for the next poll: not a spent
  token used, nor the provider checked, nor a revocation or a reconnect's exchange given
  the grant before it, for 30 minutes at most: a report control answers with trouble that
  long (a 400, a 500, a lasting 503) has the grant it holds revoked by the registrar, said,
  and the server's jobs, its revocation among them, go on (third review, 3); each report
  names the sealed token it was made with (`spent`), and
  control refuses one made with a token it no longer holds, changing nothing (told twice,
  it is taken once), and keeps the token issued in place of the one a refresh spent as a
  disconnect came, for the revocation. A
  connection that needs reconnecting is not refreshed, as no refresh mends it (past its
  expiry each poll would ask one, in Kubernetes from an auth sandbox), nor one whose
  reconnect is exchanging, whose poll installs the new grant and revokes the old. Every
  refresh moves the expiry without an event. A refresh refused for its grant
  (`invalid_grant`: revoked or expired at the authorization server) or its client
  (`invalid_client`), or a provider gone from the gateway's listing, or one of another
  profile than the registrar's (whose running processes would keep the old value, so no
  refresh token is spent for it), makes the connection `reconnect_needed`, with an event
  `refresh_failed` naming why, and nothing but a reconnect clears it; other trouble (no
  answer, a 5xx, the gateway not taking the token, a token endpoint no longer an auth
  host) is kept and shown (`refresh_failure`) while a later poll tries again, no sooner
  than a backoff of a minute, doubling at each failure in a row up to 15 minutes, past the
  token's expiry too, since each try pauses calls, makes an auth sandbox in Kubernetes and
  may rotate the refresh token (second review, L-3); a refresh whose push failed after the
  server issued a token keeps the gap of 5 minutes as a refresh made does; and a token
  endpoint that is no auth host fails before any sandbox is made or call paused. Past the
  token's expiry, refreshed or not, control relays none of the server's calls
  (`View.closed`): its listing fails, which the run's index names, for its reason (F19). A
  token response that names no lifetime (second review, note 6) leaves no expiry: such a
  token is refreshed by when it was obtained (`Watched.obtained_at`), at a quiet moment
  from 50 minutes after it, whatever is in flight from 61, and pushed with no
  `--credential-expires-at`, so the gateway places it until the next push, and no call is
  closed by time: one the server refuses once it lapses is a 401, which asks a refresh.
- **Quiet-moment refresh** (MC-57), with labs F21 and F22: from 15 minutes before the
  token's expiry, at each poll, the registrar has control's hub pause new calls to the
  server's connectors (`POST /managed/connections/{server}/calls`, at most 90 s a pause,
  which ends at its time whatever happens to the registrar; calls, and the canaries' and
  the user's listings (review L3), wait within their own bound), waits up to 60 s for those
  in flight to end (the hub counts each server's, and a request or listing that waited for
  a slot checks the pause again before it is sent), then runs the refresh (in Kubernetes
  its auth sandbox is made before the pause), whose `provider update --wait` returns once
  the sandbox has applied the new value, and lets the calls go on as soon as the job
  returns, the pause renewed every 30 s while the job runs, so that no call goes on before
  it returns however long the update waits (second review, L-7). Lab F22 measured
  `--wait` returning 0.03 to 0.21 s after the apply, and the
  proxy closing the connections that carried the old value 0.01 to 0.02 s after it, so a
  call that goes on then opens a connection with the new value; this replaced a hold of
  15 s past the settings poll. No margin is kept: in every sample the closing came before
  `--wait` returned, and a margin short of a settings poll (up to 6.2 s in F21) would not
  cover what F22 did not try, several sandboxes on one provider. If calls stay in flight,
  it lets them go and tries at its next poll; from 4 minutes before expiry it refreshes
  whatever is in flight; a server's token is refreshed no more than once in 5 minutes, but
  within 3 minutes of its expiry, or past it, whatever the gap, as nothing else refreshes
  it now (correction 4 no longer applies: there is no gateway sweep to leave it to). No
  connector is attached again for a refresh or a reconnect (corrections 2 and 6, and lab
  F22): the stable placeholder keeps the running processes on one placeholder, whose next
  connections carry the new value, and the registrar pushes onto its own profile's alone
  (option B's switch, `reattach_after_update`, is gone). The connectors' client opens a
  new connection when the proxy closed a pooled one (correction 3, F22's item 5): aiohttp
  drops a connection its peer closed, and the calls go on only after the closing; a call
  cut in the forced case is CS-34's. A call
  answered 401 asks one refresh, which the registrar makes at its next quiet moment as any
  other, drained; a 401 asks it no more often than once in 5 minutes, whichever project's
  connector met it, and one within 10 minutes after the refresh it asked was made, or a
  refresh refused, makes the connection `reconnect_needed` rather than refreshing again
  (review M3).
- **Scope** (MC-58): a 403 whose `WWW-Authenticate` says `insufficient_scope`, or a 401, is
  the server's refusal of the token, which made no call: the direct client fails it as
  `insufficient_scope`, with the scopes its challenge names, or `unauthorized`, not retried
  and not an unknown effect; the scopes ride the connector's answer (`McpFailure.scopes`,
  control protocol 14), and the hub has control record them, at most once a minute for one
  server, kind and scopes, as control's (`owner`) events, only when they change the
  connection, which is `scope_needed` with the scopes not granted (`wanted`, at most as many
  as fit a request of 32 with those granted). **Nothing asks them of itself** (review M4):
  an attempt asks the scopes an admin ticks (Connect's `scopes`, `--scope`) and the
  record's own, first; while live, those granted; and, when the record lists none, those
  the server asks; when the server's protected resource metadata lists its
  `scopes_supported`, a scope ticked, or one the server asks, is one of them; ticked and
  listed ones past 32 are refused, the others left out past it. The owners then give a
  project nothing beyond what its policy's oauth entry names, as above. Nothing
  re-authorizes on its own (D66).
- **Disconnect** (MC-59 as amended): the connection `awaiting_connection` at once, which
  holds the server back from every project (a disconnect asked again while one is under way
  is refused, so that its revocation is still made); then the registrar pauses the server's calls
  and drains those in flight, revokes the grant's refresh token at the pinned revocation
  endpoint (on its issuer's host, bound into what was sealed) with
  `token_type_hint=refresh_token` and the client's authentication (RFC 7009), the pause
  renewed while its job runs, resumes the calls, and reports what came of it: revoked;
  not revoked, as the authorization server
  names no revocation endpoint; not revoked, with the error; or none held. Control keeps it
  and shows it (`revocation`), never silent, with an event, and overwrites the sealed
  refresh token either way; trouble that passes (no answer, a 5xx) is tried again at each
  poll for 30 minutes before it is said as a failure, the provider kept meanwhile. Then M3's
  deletion removes the provider once no connector sandbox attaches it (the drain, F20). The
  disconnect's answer and the CLI say that the grant is being revoked, or, with no
  revocation endpoint named, that it stays valid at the authorization server until its
  owner revokes it there, in the account's own settings for connected apps (the Cloudflare
  portal's Sign out, say). The current access token is not ours to revoke: nothing of ours
  holds it, the provider holding it goes, and RFC 7009 lets an authorization server end a
  grant's access tokens with its refresh token. A reconnect queues the old grant for
  revocation once the new one is installed, and a server removed or changed is revoked as a
  disconnect's (MC-45). A disconnect that comes while an exchange's job runs, after it
  asked to spend the code, leaves the job's grant to no connection: it is queued and
  revoked beside the connection's own, and the connection says both (second review, M-1).
  The registration is kept for a later connect, unless the server changed or went.
  RFC 7592's deletion of the client at a disconnect is not built: the registration access
  token is dropped, as before.
- **Events** (MC-60): `connect` and `reconnect` (who, which way, the attempt or the
  discovery, the scopes asked, the issuer and client ID, whether a browser session binds
  it), `discovered`, `callback` (the session's user, refused or done, whether claimed, an
  answer for another server's attempt kept as that server's refusal, an OAuth error code),
  `exchanged` (issuer, client ID, scopes, expiry, a revocation, the old grant's
  revocation), `expired`, `refresh` (one that ended a refresh failure) and `refresh_failed`
  (why), `insufficient_scope` and `unauthorized` (control's, naming the project),
  `disconnect` (an admin's, or control's at a server's change or removal) and
  `disconnected` (what came of the revocation), `deleted` (the provider, on the server's
  record now, as an `oauth` server has no credential record), all on the server's record
  with the connection's revision; never a token, code, verifier, state, binding or client
  secret.
- **The CLI**: `managed connect SERVER [--scope S] [--wait] [--timeout T]`, `reconnect`, the
  same, `disconnect SERVER`, and `connection SERVER`. `connect` waits for the discovery,
  then prints the URL on its standard error with its expiry, for the operator to open, and
  the attempt as JSON without it; the browser comes back to the workspace's page, where an
  admin confirms it; with `--wait` it waits for the connection, and takes, on its standard
  input, the address the page shows when the workspace takes no answer (with no admin
  group), which completes the attempt from the CLI; an address of another server's
  callback is refused, said, and waited past.
- **The workspace's routes**: `GET /api/v0/managed/connections`, `GET
  /api/v0/managed/servers/{server}/connection` (every user; each person by name alone,
  review N4), `POST …/{server}/connect` and `POST …/{server}/disconnect` (an admin with an
  admin group configured, `{"expected"}`), `POST /api/v0/managed/oauth/callback` (an admin's
  session, an admin group configured, `{"server", "segment", "state", "code" | "error",
  "iss", "claim"}`), and the page `GET /oauth/callback/{server}/{segment}` with its
  script and stylesheet.
- **Wired in M6's pages** (lane M6b, 2026-12-15; what this bullet asked of them, as built):
  - **What shows**, for every user alike (`ConnectionFacts.svelte`, words in
    `lib/connections.ts`): on the Settings page's card of each `oauth` server, read with
    the records from `GET /api/v0/managed/connections`, its state as its pill (with
    `awaiting_auth_hosts` as "Awaiting the auth host"), and as rows of the card's facts
    what is under way (`step`, and why the last attempt ended, `reason`), the issuer and
    client ID (and that a disconnect cannot revoke where no revocation endpoint is named),
    the scopes granted and `wanted`, the token's `expires_at`, `refreshed_at` and a
    `refresh_failure` the registrar tries again (a `reconnect_needed`'s reason in its
    line), who connected it and when, an open attempt's initiator, way and expiry, and
    `revocation` ("not revoked" in the warning colour) with `revoking` as "revoking N old
    grants"; every value the server's text, through `visible()`, never markup. A project's
    Connectors page (`ProjectServers.svelte`) shows each assigned OAuth server's
    connection with the same rows, read-only, and links to its card
    (`#/settings/connectors/servers/<server>`, which the page scrolls to); its buttons are
    the card's alone. A sign-in waiting for an auth host is among the approvals, naming the
    host and the operator's command (`policy add --helpers`; on a host, `[mcp_direct]
    auth_hosts` and `up`), and the summary counts it, and a connection that needs a
    reconnect or a scope once beside its projects' states. A project's line names a
    connection's state without repeating what the facts say.
  - **Connect and Reconnect** (`ConnectionActions.svelte`) ask first, beside the button,
    saying what the sign-in is (one account for the whole deployment, completed only in
    this browser within ten minutes), the scopes it asks, an open sign-in it ends, and the
    scopes a call was refused for as boxes, none ticked: `wanted` that are OAuth scope
    tokens, within `scopes_supported` when the metadata lists them, less those granted
    and the record's own (asked anyway), at most 32, and no more ticked than 32 less the
    record's own. The body is `{"expected": <the connection's revision read>, "scopes":
    <those ticked>}`. A `discovering` answer is followed: the card reads `GET
    …/servers/{server}/connection` every 2 s, for 10 minutes at most, and once `step` is
    `ready` offers **Continue to sign in**, a deliberate click that posts again. An answer
    with `authorization_url` is opened at once, from the click that asked it, by
    `window.open(url, "_blank", "noopener,noreferrer")`, https alone and never the
    workspace's own tab; since `noopener` answers null whether or not a popup blocker let it
    open, the card offers Continue to sign in to open it again, keeping the URL (which
    holds the state) in memory only while that sign-in is open, never shown nor in a link.
    The binding cookie is the browser's (`HttpOnly`): the page's same-origin request takes
    it, the tab it opens is this browser's, and since each Connect replaces it a Connect
    says when it leaves another server's sign-in begun here unable to complete.
  - **Disconnect** asks first, saying that the server is held back from every project at
    once and that the registrar revokes its grant (RFC 7009) and deletes its provider, or,
    where no revocation endpoint is named, that the grant stays valid until its owner
    revokes it; posts `{"expected"}`; shows the answer's `upstream` while the registrar
    revokes, then `revocation` in the facts. It is not offered again while `disconnecting`
    (a second one would end the step), nor for a registration merely `ready`.
  - **Every write** is disabled with D104's reason while no admin group is configured,
    for the login link too, as `require_credential_admin` refuses it (which now names the
    operator's command for each action: `managed connect`, `managed disconnect`, `managed
    connect --wait`), and for a member with the admin group's. Connect and Disconnect's
    refusal of a revision the connection moved past now carries its revision in `details`,
    as a record's does, so that the page's `stale()` reads only it as "it changed": the
    page reads again, says that nothing was done, and asks again at the new revision;
    another 409 (a step under way, "disconnect it first") is said as it is.
  - **The callback page** is in the app's look, from a stylesheet of its own
    (`/oauth/callback.css`, as the Content-Security-Policy admits styles from the origin
    alone), and tells the admin to return to the workspace's tab or close this one; its
    checks are unchanged (the path's server and segment, the body it posts, the query
    taken out of the address bar and history first). No route of the app claims an attempt
    the CLI began, as the address alone holds its state: the card says who began it and
    until when, and that an admin completes it by opening the address the CLI printed and
    confirming it on that page, or the operator by pasting that page's address into
    `managed connect --wait`.
  - **Checked**: Vitest, `connections.test.ts` (16) and `connections.dom.test.ts` (31: each
    state for a member, each button and its body, the discovery followed to Continue to
    sign in, an address that is not https never opened, the scopes ticked alone and their
    bound, the stale and other 409s, the disconnect's outcome, D104, a read older than an
    answer, the project page and the deep link), each behaviour's test failing without it;
    the route tests for the conflict's revision, the commands named and the stylesheet. In
    headless Brave, two throwaway workspaces on loopback, seeded through the store with a
    connection in each state: `serve` with its login link and no admin group (every button
    disabled with D104's reason; the callback page refused, said in the app's look, the
    address for the CLI shown, the query gone); and the app with login through Authentik
    (HS256, a synthetic secret, an admin group) beside a fake registrar answering each
    discovery, exchange and revocation, and a fake authorization server routed inside the
    browser: Connect followed its discovery to Continue to sign in, whose new tab had no
    opener and came back to the callback page, which took the sign-in with the binding
    cookie the Connect had set and sent the admin back, the workspace's tab never moving,
    and the card turned connected; Reconnect asked the one scope ticked; Disconnect showed
    its answer, then the outcome; a revision moved meanwhile opened no tab and was said; an
    admin claimed the CLI's attempt on the callback page; the project page showed the
    connections and linked to the card; a member saw it all disabled.
- **Not yet**: nothing of the lane has run on real OpenShell or a cluster but what lab
  F22 tried of the push on 0.1.12 with the VM driver. M8's, which F22 did not try: the
  Kubernetes driver; several sandboxes attached to one provider (whether `--wait`, whose
  timeout they share, returns only once each has applied the update; a project's connector
  sandboxes share a server's provider); turning `stable_placeholder` on for an existing
  profile, or a profile updated, in a running sandbox (the docs say existing processes keep
  their revision-scoped reference; the registrar's profile is new with option C, and a
  provider of another profile is refused, never updated onto); `provider create` with
  `--credential-expires-at`; the expiry itself (the docs say the placeholder then fails
  closed); `refresh: {strategy: external}` beyond lint; and an update with no `--wait`. So
  are the auth sandboxes under Kata and the exec relaying the requests, and a search of the
  gateway's and the sandboxes' supervisor logs for the `test-secret` values, the
  synthetic tokens' own, after an exchange, after each refresh's push and after a
  revocation in Kubernetes (review N6, second review note 7). The helper sandboxes' lock
  stays shared: an auth sandbox mounts the fetches' claim because OpenShell 0.1.12 gives a
  sandbox that mounts none a workspace claim of its own, and a claim of the auth sandboxes'
  own would be another volume for the bundle and M8 to make sure of. In Kubernetes the
  quiet window opens sooner by the longest a fetch holds the helper sandboxes (its
  sandbox's start, the fetch program's 600 s and its deletion: 1,200 s with the default
  start bound), so that a refresh that waits behind one fetch is still made before expiry;
  what remains is several auth jobs queued at once (other servers' refreshes,
  revocations and exchanges, each up to its own bound), which can still push a refresh past
  its token's expiry, the server's calls closed until it is made (third review, 7). So the
  fetches take
  the lock one fetch at a time, at most 4 a poll, and an auth job waits for one fetch at
  most (second review, L-4). M3's generated profiles
  for static credentials are left as they were, each update followed by an attach again:
  giving them `stable_placeholder: true` needs a new profile ID (the gateway keeps an
  imported profile of the same ID), the existing providers of the old one taken and told
  apart from the new, since F22 did not try turning it on for an existing profile, and an
  adopted provider's keys stay ordinary; for a credential set by hand, rarely, an attach
  again is cheap. Auth hosts are the deployment's, not a server's
  (review N3): with every endpoint pinned to its issuer's host, a listed host serves as any
  server's authorization server, and an operator who lists two authorization servers
  trusts each with any server's sign-in; an authorization server whose endpoints are on
  other hosts than its issuer (Google's token endpoint, say) cannot be connected, until a
  server's own endpoint hosts are its record's or its policy's to approve. Pre-registered
  clients, client ID metadata documents, and connections per person or per project are later
  (MC-51). A client secret with an expiry is not watched. Each re-registration leaves the
  old client at the authorization server. A server's token endpoint or client
  authentication that changes needs a disconnect and its drain before a connect. The app's
  pages refuse Connect without an admin group, as its routes do. The lane's product code
  came to about 6,450 lines added (some 4,600 of them code, the rest docstrings and
  comments) and 6,100 of tests and test helpers, past the L estimate, most of it the job
  process, the store's operations and the registrar's loop.

## Open questions

Each was decided here as the safer option; the owner confirmed them all on 2026-12-15:

1. **Typed-in keys are sealed in the browser or the CLI** (MC-19). The workspace and control
   never see an API key or service token, at the cost of some encryption code in the page.
   This is for static keys only: OAuth tokens never pass through the browser at all.
2. **The runtime manager does the credential work** (MC-20, MC-52). It already has full
   rights on the OpenShell gateway, so it stores keys and completes OAuth sign-ins without
   adding a second component with those rights.
3. **One connection per server for the whole deployment** (MC-51, the owner's decision).
   Every project given a server acts as the account that connected it, so connect an
   account made for this purpose with the least access research needs; per-person or
   per-project accounts come later.
4. **OpenShell's gateway refreshes OAuth tokens** (MC-57). Nothing of ours keeps refresh
   tokens; the risk is that each refresh might briefly cut the connectors' connections, which
   a lab must check before long runs rely on it, and if so refreshes move to quiet moments,
   costing a pause of a few seconds about once an hour. *Revisited 2026-12-15 by the owner,
   who asked that a disconnect revoke the grant: the registrar refreshes instead, holding
   the refresh token sealed in control, at the same quiet moments, and revokes the grant
   (MC-57's option C). Lab F22 found that a running connector takes each pushed token on
   its next connection, with no restart.*
5. **Only servers that register clients automatically, for now** (MC-51). A server such as
   GitHub's, which needs an OAuth app made by hand with a client ID and secret, waits for a
   later option.
6. **More permissions always need a person** (MC-58). When a server says a token lacks a
   permission, the call fails and an admin must reconnect; nothing widens a connection by
   itself.
7. **A new server offers no tools until an admin accepts its classification** (MC-31).
   Agents cannot call it until then, rather than trusting the server's own labels for which
   tools only read.
8. **Skill packs are fetched only when someone asks** (MC-38). No new skill text arrives
   unattended; the cost is clicking Fetch to see a new revision.
9. **The import's model pass is off by default** (MC-39). Packs import without derived
   topics and short descriptions unless a source turns it on, and its cost is then the
   deployment's, capped per fetch.
10. **Signatures on pack commits are recorded, not required** (MC-37). Unsigned
    repositories still work; requiring signatures would need each source to name the keys
    it trusts.
11. **Records a config file owns are read-only in the app and the CLI until detached**
    (MC-8). An edit is never undone silently by the next apply; the cost is an explicit
    detach step.
12. **No second sign-in for sensitive admin actions** (D54). Changing a key, connecting an
    OAuth account or removing a server needs only an admin's session; the audit and the
    session limits are the controls.
13. **Removing a server deletes its stored key or OAuth grant** (MC-45, MC-59). Undoing it
    means entering the key or signing in again; disabling is the reversible choice.
14. **Connector slots are prepared in advance** (MC-28). The operator sets how many
    projects may have connectors, and raising it needs a render, so that no Pod gains the
    right to create storage.
15. **Skill fetches run git in a throwaway sandbox of the research image, public
    repositories only in Kubernetes** (MC-36). Git, a GPL tool, stays out of the trusted
    images; a private repository would need a git credential in that sandbox, later.
16. **Adding a project to the deployment still needs a redeploy** (MC-27). Among the
    deployment's projects, giving one connectors needs none.

## Sources

[Connector sandboxes](connector-sandboxes.md), [skills](skills.md), [MCP
connectors](../MCP-CONNECTORS.md), [Kubernetes bundle](../KUBERNETES-BUNDLE.md) (the
direct MCP path, connector sandboxes, login through Authentik, adding a project),
[policy](../POLICY.md), [policy middleware](../POLICY-MIDDLEWARE.md), [threat
model](../THREAT-MODEL.md), [workspace](../WORKSPACE.md), [skills as built](../SKILLS.md),
[decisions](../DECISIONS.md) (D30, D47, D54, D57, D66, D73, D94 to D99, D103, D104), the
owner's requests of 2026-12-14 and 2026-12-15 and decisions of 2026-12-15, and the code at
`c219b2f8` as referenced. Public: the [MCP authorization specification,
2025-11-25](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/docs/specification/2025-11-25/basic/authorization.mdx)
(RFC 9728, RFC 8414, RFC 7591, RFC 7636, RFC 8707, RFC 9207, RFC 7009), and OpenShell
v0.1.12's [providers](https://github.com/ai-openshell/openshell/blob/v0.1.12/docs/how-it-works/providers/overview.mdx)
and [profiles](https://github.com/ai-openshell/openshell/blob/v0.1.12/docs/how-it-works/providers/profiles.mdx)
documentation, read in its source tree at the tag.
