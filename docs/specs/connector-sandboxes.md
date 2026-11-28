<!-- SPDX-License-Identifier: MIT -->
# Connector sandboxes: connectors for every project

Status: Proposed design (2026-11-28, lane M1, phase 1); not decided and not built. It
proposes an amendment to D98 ([decisions](../DECISIONS.md)) and the amendments to other
specs [listed below](#amendments-to-other-specs). Requirements are numbered CS-n. A
reference such as `orchestrator/harness.py:2279` names a file under
`packages/<member>/src/sandbox_science/` and a line at `3ce927c8`.

## Context

A deployment's MCP servers serve the runs of one project ([MCP
connectors](../MCP-CONNECTORS.md#the-harnesss-client), "One project"). The agent runtime's
own client makes every connector request from the runtime's sandbox
(`orchestrator/confinement/connector_calls.py:107`). That sandbox carries one project's
native rules (`launcher/direct_mcp.py:124`), a middleware config naming that project
(`policy/openshell.py:1667-1670`), that project's label and binding
(`launcher/runtime_owner.py:249`, `launcher/runtime_binding.py:25`,
`worker/environments.py:1377`) and the providers' placeholders
(`launcher/orchestrator.py:352`); the host offers connectors to that project's runs alone
(`orchestrator/harness.py:2279`), and control refuses a direct project outside its scope
(`orchestrator/confinement/server.py:459`). OpenShell enforces one policy per sandbox, and
the policy middleware decides a sandbox's requests under the one revision its binding names
(`policy_middleware/evaluator.py:467-494`). So one sandbox cannot carry several projects'
policies, and a sandbox that chose the project per call would take the runtime's word for it.

## The design

The agent runtime serves every project, as now, and has no MCP egress, provider or
placeholder. Each project with connectors has a **connector sandbox**: a small OpenShell
sandbox that makes that project's MCP requests and nothing else, compiled from that
project's policy, labelled and bound for it, with the providers attached. Control, which
already admits each connector call in the host's toolbox and relays it
(`orchestrator/confinement/host.py:996`), sends the request to the connector sandbox of the
attempt's project, which it takes from the attempt's durable record. OpenShell's native
rules and the policy middleware decide the request there, under that project's policy,
approvals and records, as D98 has it. The runtime never names the project of a connector
call, never reaches a connector sandbox and holds no connector credential. Control makes no
MCP request itself: OpenShell's proxy, which applies the native rules, calls the middleware
and substitutes the credentials, works per sandbox, and the trusted side has no egress to a
server and holds no placeholder ([prototype](mcp-middleware-prototype.md#where-the-client-runs-binaries-and-canaries)).

```text
runtime sandbox            control (the host)                  connector sandbox of project P
every project's loops  ──► tool(attempt): toolbox gates;  ──►  DirectClient ─► OpenShell native rules
no MCP egress,             project from the attempt's          (P's policy) ─► policy middleware (P's
no placeholder             record; mcp_request(relay)          revision) ─► server; P's placeholders
```

## What a connector sandbox is

- CS-1. **One per project that gets connectors** (CS-21), at most `MAX_CONNECTORS` (32) in a
  deployment; a configuration that needs more is refused when it is loaded. It is named
  `ss-conn-<10 hex>` and recorded before it is created, then by its immutable ID, as the
  runtime's sandbox is (`launcher/runtime_owner.py:249-310`). Its owner is the host launcher
  on a host and the runtime manager in Kubernetes (CS-25).
- CS-2. **What runs in it: the MCP client side, nothing else.** `python -m
  sandbox_science.orchestrator.confinement.connector --settings
  /sandbox/connector/connector.json`, in an exec session its owner holds over `sleep
  infinity`, as KRB-10 runs the runtime. It keeps one `DirectClient`
  (`orchestrator/mcp_direct.py:177`) for each relayed attempt, made as the runtime makes them
  now (`orchestrator/confinement/connector_calls.py:107-171`), and a new client for each
  canary listing and availability check (`orchestrator/confinement/canaries.py:98-133`). It
  runs no model loop, no model adapter and no research code, and holds no model key, worker
  token, gateway credential or control token, only its connector token (CS-10). It is not a
  relay of the runtime's traffic: the runtime sends it nothing.
- CS-3. **Its image** is the `orchestrator` image the runtime runs (pinned by digest in
  Kubernetes), so control checks a connector's image revision at its handshake as it checks
  the runtime's (`orchestrator/confinement/server.py:330`), and no image, lock or license set
  is added.
- CS-4. **Its OpenShell policy**, compiled by its owner for its project at each creation
  (`compile_connector`, beside `compile_orchestrator`, `policy/openshell.py:1478`):
  - an inspected `protocol: mcp` endpoint for each server the project gets (CS-22), whose
    native rules come from the project's policy revision in force and its classification
    revisions in force (`compile_agent_mcp`, `policy/openshell.py:1626`, through
    `launcher/direct_mcp.py:124`), bound to its provider and admitting only the connector's
    interpreter;
  - the policy middleware for those hosts, its config naming that revision and `{"mcp":
    {"project": <project>, "caller": "agent-runtime"}}` (`policy/openshell.py:1667-1670`).
    The caller stays `agent-runtime` (`launcher/direct_mcp.py:68`,
    `worker/classifications.py:129`): the calls are the agent's, whichever sandbox sends
    them, so permission requests' keys, cards and grants are unchanged;
  - control's connector listener (CS-9), relayed as control's state service is
    (`policy/openshell.py:1510-1516`; with `relay_tls` in Kubernetes), and no other platform
    service: no worker API, model gateway or package cache;
  - the platform services' read-only filesystem and hard Landlock
    (`policy/openshell.py:1539-1543`).
- CS-5. **Its label, and its binding to exactly one project.** It is created labelled
  `sandbox-science.io/project=<project>` (`launcher/runtime_owner.py:37`, `:282`) and, once
  Ready, bound through the worker to the project's policy revision (`POST
  /v1/runtime-sandboxes`, `worker/app.py:880-898`), which binds a project-scoped client's
  sandbox only when the gateway shows that label (`worker/environments.py:1356-1375`) and
  records the binding's project (`policy/store.py:291-301`). The bind names the revision its
  fence was compiled from (`policy`, a new optional field of `RuntimeSandboxRequest`,
  `contracts/environments.py:52`); the worker refuses it (`conflict`) when that is no longer
  the project's revision in force, so a connector is never bound to a revision other than its
  fence's. The middleware refuses a request from an MCP sandbox whose binding names a project
  other than its compiled config's (`config_invalid`), beside its `policy_stale` check
  (`policy_middleware/evaluator.py:479-484`).
- CS-6. **Where the placeholders live.** The providers its compiled endpoints bind, of
  `[mcp_direct] providers`, are attached to it (`--provider`, `launcher/runtime_owner.py:281`)
  and to nothing else: its processes see placeholders only, which OpenShell resolves toward
  the bound hosts alone. The runtime's sandbox, control and the workspace hold none. A
  project whose policy binds a provider of its own for a server gets that provider when
  `[mcp_direct] providers` lists it, so per-project tokens ([later
  phases](../MCP-CONNECTORS.md#later-phases)) need nothing more.
- CS-7. **Its settings**, `connector.json`, uploaded with its token under `/sandbox/connector`
  (`launcher/runtime_owner.py:317-331`): control's connector URL (and CA in Kubernetes), the
  token's file, the project, and each server's URL, credential headers and the tool names its
  compiled endpoint admits (`DirectServerSettings`, `orchestrator/confinement/canaries.py:52`;
  `tool_admission`, `policy/openshell.py:1892`), by which its client filters every listing as
  the runtime's client does now.
- CS-8. **The runtime's sandbox** then has no `protocol: mcp` endpoint, no middleware and no
  provider (`launcher/orchestrator.py:219-227`, `:352-353`), no project label and no
  binding: the middleware decides none of its requests, and `runtime.json` has no `mcp`
  (`orchestrator/confinement/runtime.py:69`).

## How a call reaches its own project's connector sandbox

- CS-9. **Control's connector listener.** A listener of its own, `connector_listen`
  (`127.0.0.1:8203` on a host by default; TCP 8445 with TLS on the control Service in
  Kubernetes), whose one route is the `/connector` WebSocket. Only connector sandboxes'
  policies admit it; the runtime's admits the runtime's listener alone
  (`launcher/orchestrator.py:93-115`). A connection names its project
  (`X-Sandbox-Connector-Project`) and presents that project's connector token, which control
  compares in constant time with the one it holds for the project; anything else is 404. One
  connection per project is current: another with the current token is refused (409) while
  it is connected, as a second runtime is (`orchestrator/confinement/server.py:298-299`).
- CS-10. **Registration and tokens.** The owner registers each connector with control: its
  project's token, one per connector sandbox, and the servers its connector serves (CS-22);
  a project that gets no server is registered with none, and has no token.
  On a host the launcher writes the registration beside control's settings, as it writes the
  runtime's token (`launcher/orchestrator.py:209-210`); in Kubernetes control mints the token
  on the manager's `POST /connectors/credentials` (`{"request", "project", "servers"}`) on
  the manager listener, with the journal, replay and revocation of the runtime's credentials
  (`orchestrator/confinement/credentials.py:111-215`, KRB-6, KRB-7), one entry per project,
  so one project's issue never revokes another's. Control rereads a project's registration at
  the handshake and before each new relay: a new token fences the old connection for new
  relays, while the replies to its relays in flight, and their callbacks, are still taken for
  `DRAIN_SECONDS` (360 s: `CALL_SECONDS`, `orchestrator/connectors.py:146`, and a margin),
  after which control closes it.
- CS-11. **The handshake**, `ConnectorHello` (image revision, project, servers), is refused
  unless the project is the token's, the image revision is control's and the servers are the
  ones registered for the project.
- CS-12. **The channel's catalog** (CONTROL_PROTOCOL 12,
  `orchestrator/confinement/transport.py:31`, `:46-118`). Host to connector: `mcp_request`,
  `list_mcp_tools`, and `mcp_release` when an attempt's relay ends. Connector to host:
  `handshake`, `confirm_request`, `report_mcp_listing` and `publish_mcp_binary`. Every other
  capability is refused on it (`denied`), and the runtime's channel carries none of these
  (CS-8).
- CS-13. **The trusted host chooses the connector, by the attempt's record.**
  1. The runtime's loop asks the host to run one offered tool in an attempt it holds
     (`tool`). The host's toolbox for that attempt was built for the attempt's project when it
     was prepared (`orchestrator/harness.py:2279-2312`), and admits or refuses the call as
     now: offered to the model, the plan fence and the effect gates, a server the project's
     user turned off, a delegated narrowing.
  2. Its `Connectors` (`orchestrator/connectors.py:308`) call their client, made for the
     run's project (`ConnectorMcpClient`, in place of `RuntimeMcpClient`,
     `orchestrator/confinement/connector_calls.py:64-82`). The client takes the attempt from
     the host's own context (`orchestrator/confinement/host.py:820-843`) and refuses
     (`denied`) unless the attempt's durable owner is of that same project.
  3. The host's connector hub (`orchestrator/confinement/connector_hub.py`, new) sends
     `mcp_request` on the current channel of that project's connector, the one connection
     authenticated with that project's token. The request names a relay (CS-14), the server,
     method, parameters, session and run and the model's call ID, and no project: the channel
     is the project.
  4. The connector's client sends the request to the server's URL through its sandbox's
     OpenShell proxy. The native rules compiled from that project's policy refuse a tool not
     admitted by name, and the middleware, bound to that project's revision with that project
     in its config, decides the rest, holds an escalated call and records every request with
     the project, session and run.
  5. A held call's refusal is confirmed over `confirm_request`, a complete listing reported
     over `report_mcp_listing`, and a binary item kept over `publish_mcp_binary`, as now
     (`orchestrator/confinement/host.py:950-994`), on the connector's channel and naming the
     relay. The host takes each only for a relay in flight on that very channel, and binds
     the relay's attempt: its project, session and run, its servers, and the call it is
     relaying (`orchestrator/confinement/host.py:1028-1060`). A canary listing's or a check's
     report names no relay and is bound to the connector's own project and servers.
- CS-14. **Relays.** The hub gives each attempt an opaque relay ID on each connector channel
  it relays for (`relay-<24 hex>`), never the attempt's capability
  (`orchestrator/confinement/host.py:828`), and forgets it when the attempt ends, saying so
  with `mcp_release`. A relay names its channel, attempt and project; a callback naming a
  relay of another channel is refused. A connector carries at most `CONNECTOR_CALLS` (32)
  relayed calls at once; another waits for a slot within `CONNECTOR_WAIT` (CS-34).

## Trust

- CS-15. **What the design trusts:** control, which routes by the attempt's durable record as
  it already binds the attempt's project for every capability, `confirm_request` and
  `report_mcp_listing` among them (`orchestrator/confinement/host.py:950-993`); the owners,
  which compile, label, bind, provision and token each connector sandbox for its project;
  OpenShell, which enforces each sandbox's own policy, substitutes credentials only toward
  bound hosts, and names each request's sandbox to the middleware in a token from that
  sandbox's supervisor ([policy middleware](../POLICY-MIDDLEWARE.md#authentication)); the
  worker and the middleware. None of this is new trust. **What it does not trust:** the
  runtime (T8, [threat model](../THREAT-MODEL.md)), believed only for what a toolbox it was
  given admits; servers, whose answers are data; a connector sandbox, beyond its own project.
- CS-16. **A compromised runtime can**, in an attempt it holds of a project's run (a run a
  user started, or a child admitted under its parent's rules), do what that attempt's toolbox
  admits, under that project's policy, approvals, grants and records, as a misbehaving model
  can; and carry text between the projects whose runs it holds, since disclosure is not
  protected (D95). **It cannot** make an MCP request itself: its sandbox has no endpoint,
  provider, placeholder or gateway credential, and its channel no connector capability. It
  cannot name the project of a connector call; reach a connector sandbox, which listens
  nowhere, or the connector listener, which its policy does not admit and whose tokens it
  never holds; have one project's call decided by another project's policy, approvals or
  grants, sent with that project's placeholders or recorded as that project's; make a call no
  toolbox admitted; or change a fence or a decision.
- CS-17. **A compromised connector sandbox** (a server's answer exploiting its client, say)
  **can** make the calls its project's fence and middleware admit, naming any session and run
  of its project in the attribution headers; misreport its project's answers and listings,
  within the existing checks (a report can start or keep a hold, never end one; a hold needs
  the worker's confirmation; a binary item is checked against its digest and the relayed
  call); and deny its project's connectors. **It cannot** reach another project's connector
  sandbox, the runtime, the worker or the model gateway, act for another project, or be sent
  another project's calls.
- CS-18. **Why that is sound.** A call made in an attempt of project A is sent only by A's
  connector sandbox, decided only under A's policy, with A's placeholders, and recorded as
  A's, whatever the runtime does: the runtime's sandbox has no route to a server or a
  connector; the host alone sends connector requests, each on the channel of its attempt's
  project; that channel is authenticated by a token that, besides control and the owner,
  only A's connector sandbox holds, over a listener only connector sandboxes' policies admit;
  and that sandbox's requests are decided by OpenShell and the middleware under A's compiled
  config and binding.

## Per-project protections

- CS-19. Each protection D98 was confirmed for holds per project:

| Protection | With connector sandboxes | Pieces |
| --- | --- | --- |
| Native allow and deny by tool name | Each connector's endpoints carry its own project's rules and classification revisions in force | `policy/openshell.py:1626`, `launcher/direct_mcp.py:124`, `policy/store.py:323` |
| The middleware's holds and approvals | Keyed by the project in the connector's config and the caller `agent-runtime`; a held call confirmed through the worker for the relay's project | `policy_middleware/evaluator.py:831`, `orchestrator/confinement/requests.py:54`, `orchestrator/mcp_direct.py:150` |
| Listings without denied tools | The middleware rewrites JSON listings by the connector's project; the connector's client filters event-stream listings by its own fence | `orchestrator/mcp_direct.py:94`, `orchestrator/confinement/canaries.py:52` |
| Classification revisions | The fence per project, at each creation and when a revision is accepted (CS-29); the middleware reads the binding at every call; the host asks the worker for the run's project's classes (CS-23) | `policy_middleware/evaluator.py:877`, `orchestrator/confinement/listings.py:160`, `worker/classifications.py:499-542` |
| Credentials never in the agent's reach | Placeholders in connector sandboxes only, none in the runtime's (CS-6, CS-8) | `launcher/runtime_owner.py:281` |
| Drift pins | A connector's reports bind its project, and the worker compares them with that project's pins | `orchestrator/confinement/listings.py:79-127`, `worker/app.py:1569` |
| Canaries | Per project and server, each through its project's connector, against that project's pins; `mcp_canaries` gains `project` | `orchestrator/mcp_canaries.py:200-285`, `orchestrator/control/migrations.py:3713-3736` |
| Detection holds | By project and session, whichever sandbox sends the call, so a replaced connector keeps its project's holds | `policy/detection.py:113-125` |
| Grants, and services a user turned off | Already per project in the control store | `orchestrator/project_grants.py:158`, `orchestrator/connector_settings.py:47-59` |

- CS-20. **The workspace's views.** An instance's users see every project, as now (D94).
  Each project's Connectors page lists the services named for it (CS-21), each in its state
  from control (`GET /mcp-status`, with the workspace's check token): `served`, with its
  latest reported listing, canary and the user's check; `not_in_policy`, when the project's
  revision in force does not declare it or the floor or ceiling rules it out; or
  `connector_unavailable`, with since when. The user's check names the project and lists
  through that project's connector (`POST /mcp-check` gains `project`). Approvals, grants and
  the classification review stay per project. The Monitor view lists canaries by project and
  service. `elsewhere` and `--mcp-project` go (`workspace/mcp_services.py:139-141`,
  `:151-153`, `:249-278`, `workspace/cli.py:567`).

## Configuration

- CS-21. **Which projects.** By default every project of the deployment (`[[projects]]`)
  gets the deployment's servers (`[mcp_direct.servers]`) under its own policy. `[mcp_direct]
  projects` narrows the projects, and `[mcp_direct.servers.NAME] projects` one server's
  projects; both only narrow. `[mcp_direct] project`, the one project of today's
  configurations (`launcher/config.py:574-575`, `launcher/kubernetes_config.py:792`), is read
  as `projects = [<project>]`, with a notice to write `projects`, or to remove it to give
  every project connectors: an existing configuration keeps its one project, and none widens
  silently. The Kubernetes bundle's `[mcp_direct]` takes the same keys.
- CS-22. **Which servers a project's connector serves:** those named for it whose server its
  policy revision in force declares, at the URL the configuration names when it names one,
  whose compiled native rules admit at least one tool name, and that the floor and the pool
  ceiling admit. Any other is left out for that project alone, with a warning naming the
  project, the server and why, where today it refuses the start
  (`launcher/direct_mcp.py:146-154`). A project left with none has no connector sandbox: its
  runs get the no-connectors notice (`orchestrator/loop.py:320-330`,
  `orchestrator/delegation/prompt.py:200`), and their records and `started` events say
  `{"offered": false, "reason": "not_configured"}` when no server is named for it, or
  `"policy"` when its policy, the floor or the pool ceiling leaves them all out, in place of
  `other_project` (`orchestrator/harness.py:440-455`, `:2315-2325`).
- CS-23. **Control's settings.** `control.json`'s `connectors` (the servers, `about`, `index`,
  the connector projects, the listener and the canaries' interval) replaces `direct` and
  `canaries.project` (`orchestrator/confinement/server.py:99-116`). `McpAccess`
  (`orchestrator/harness.py:419-437`) names, per project, the servers its connector serves and
  the classes' source (`WorkerToolClasses`, `orchestrator/confinement/listings.py:160`, made
  for the run's project rather than once for `direct.project`,
  `orchestrator/confinement/server.py:462-473`); a delegated brief's narrowing is checked
  against the run's project's servers (`orchestrator/harness.py:2326-2329`).
- CS-24. **A host.** `[orchestrator] connector_listen` (CS-9) joins the listen addresses kept
  distinct (`launcher/config.py:709-718`); `[canaries]` keeps its keys and runs for every
  connector project (`launcher/config.py:630-638`). `sandbox-science replace-connector
  --project P` (or `--all`) replaces connectors, and `status` lists them. The workspace is
  given the services and control's status route, no longer one project
  (`launcher/parts.py:402-404`).
- CS-25. **Owners.** On a host the launcher owns the connector sandboxes
  (`launcher/connectors.py`, new), as it owns the runtime's (`launcher/orchestrator.py:340-375`).
  In Kubernetes the runtime manager does (`launcher/runtime_manager/connectors.py`, new),
  beside the runtime's sandbox (`launcher/runtime_manager/manager.py:629-664`), which amends
  KRB-1 and its non-goals; it creates them without an operator command, at its start and
  whenever one is missing, since a connector sandbox holds no state that a wrong creation
  could fork; its records are on its PVC under `connectors/<project>/`.
- CS-26. **Kubernetes.** The site file gets `[connectors]`, the connector sandboxes' Kata
  placement (`runtime_class_name`, `node_selector`, `requests`, `limits`; by default the
  runtime's class and selector and the sizes of CS-32). The site generator writes control's
  `connectors` in place of `direct` (`launcher/kubernetes_site.py:262-296`), gives the
  manager's `binding_only` worker client every connector project instead of one
  (`launcher/kubernetes_site.py:355-367`, `launcher/runtime_manager/settings.py:69-82`), adds
  TCP 8445 to the control Service and to the app Pod's ingress from `network.runtimes`
  (`launcher/kubernetes_bundle.py:187`), gives the workspace the services without
  `--mcp-project` (`launcher/kubernetes_bundle.py:597-604`), and says in its notices which
  projects get which servers (`launcher/kubernetes_site.py:571-583`). The manager compiles
  each connector's fence from the revision the worker answers (CS-28), so a new policy
  revision no longer needs the Secrets generated again for the connectors' sake.
- CS-27. **Adding a project.** A project gets its connector sandbox when the deployment lists
  it: on a host at the next `up` after `[[projects]]` names it, and in Kubernetes once the
  site is generated and deployed again, as every new project needs today, since control's
  `projects` and the worker's clients are the deployment's list ([adding a
  project](../KUBERNETES-BUNDLE.md#adding-a-project), `worker/app.py:662-670`). Connector
  sandboxes add no secret and no step of their own: the owner compiles the new project's fence
  from its revision in force, and registers its token. Making the deployment's list follow
  `project create` and `policy add --project` without a redeploy changes whom the worker and
  control act for, and is a lane of its own after this one ([open
  questions](#open-questions), 9); the owners then reconcile connector sandboxes against the
  new list unchanged.

## Lifecycle

- CS-28. **Fence inputs.** A connector's fence is compiled from the project's policy revision
  in force, as the worker binds a runtime sandbox (the store's project binding, else the
  revision granted last, `worker/environments.py:1398-1399`), with its file; each served
  server's classification revision in force; and the deployment's servers, providers and
  image. The owner reads the first two through the worker every `FENCE_POLL` (30 s) for each
  project named to get connectors, with a connector sandbox or not:
  `GET /v1/runtime-classifications` (`worker/app.py:910-929`,
  `contracts/classifications.py:399-405`) gains `policy`, the revision and its file as stored,
  which the owner checks against its digest as it checks a classification revision
  (`launcher/direct_mcp.py:303-327`); worker protocol 27 (`contracts/worker.py:20`). On a
  host the launcher's operator client reads it, in Kubernetes the manager's `binding_only`
  one. A read that fails changes nothing.
- CS-29. **Replacement**, when a connector's fence inputs change; nothing is pushed into a
  running sandbox, as for the runtime's fence ([project
  revisions](../MCP-CONNECTORS.md#project-revisions)):
  - a new **policy revision** fences first: the owner registers the project's next token
    (CS-10), so control sends the old connector no new call, then creates and binds the new
    one, and a call meanwhile waits within `CONNECTOR_WAIT`. No call goes out under a
    superseded revision once the owner has seen it, at most `FENCE_POLL` after the change;
  - a new **classification revision** creates first and switches when the new connector is
    connected: the old fence is never wider than the middleware's decision, which reads the
    binding at every call (`policy_middleware/evaluator.py:877`), so the switch only adds what
    an acceptance widened, now within `FENCE_POLL` rather than at the next runtime
    replacement;
  - a classification revision that does not compile into a fence leaves its server on the
    checked-in classification, as now (`launcher/direct_mcp.py:183-196`); a policy revision
    that leaves every server out (CS-22) retires the project's connector, and its runs get
    the no-connectors notice; one that does not compile at all (two servers on one endpoint,
    say) retires it too, its runs see `connector_unavailable`, and the owner's log and
    `status` say why.
- CS-30. **Calls in flight.** A replaced connector's calls finish on its old connection, whose
  replies and callbacks control takes for `DRAIN_SECONDS`. A call held for approval retries on
  the new connector, where the answer still applies, since an MCP permission request is keyed
  by project, caller, revision and call, not by sandbox (D98). A call whose answer is lost is
  `no_usable_answer`, and its attempt stops for reconciliation, as when the runtime is lost
  today (`orchestrator/confinement/host.py:1037-1046`). The old sandbox is then deleted by
  identity and unbound (`launcher/runtime_owner.py:140-238`). While two connectors of a
  project are bound to different revisions, the worker gives no tool a class
  (`worker/classifications.py:517-525`), which a delegated run's fence takes as the most
  restrictive; the calls are fenced then anyway.
- CS-31. **Recovery and teardown.** A connector whose process exits is attached again, and one
  whose sandbox is dead replaced, automatically within the ten-attempt bound of
  `InfrastructureRecovery` (`launcher/infrastructure.py:37`, KRB-16), whatever
  `recover_infrastructure` says, since it holds no state. When control restarts, in
  Kubernetes every connector token is revoked with the runtime's and the manager attaches each
  connector with a new one; on a host each connector's exec starts again. After a provider
  rotation (`--refresh-provider`) the connectors are attached again, so that new processes
  take the credential's new revision; the runtime is not replaced for it. `down` on a host and
  `request stop --delete` in Kubernetes delete every connector sandbox by identity and unbind
  it; replacing the runtime leaves the connectors alone.

## Cost and failure

- CS-32. **Resources.** In Kubernetes a connector sandbox is a workload Pod under Kata on the
  amd64 nodes and OpenShell's supervisor Pod ([two Pods per
  sandbox](../KUBERNETES.md#sandbox-isolation)). The workload requests 0.1 CPU, 256 MiB of
  memory and 256 MiB of ephemeral storage, limited to 1 CPU, 768 MiB and 512 MiB: its client
  reads at most 8 MiB of an answer (`MAX_ANSWER_BYTES`) for at most `CONNECTOR_CALLS` calls
  at once. With the [example RuntimeClass](../../examples/kubernetes/runtimeclass-kata.yaml)'s
  fixed overhead (0.25 CPU, 130 MiB), a project costs about 0.35 CPU and 390 MiB of requests
  on the Kata nodes, besides the supervisor Pod OpenShell sizes. On a host each is a microVM
  of the VM driver's default size beside the runtime's. The process runs the client alone.
  The middleware's share of response-stream threads per sandbox (`sandbox_streams`, [MCP
  traffic inspection](../POLICY-MIDDLEWARE.md#mcp-traffic-inspection)) becomes a share per
  project.
- CS-33. **Start time.** On babbage a sandbox was Ready in 6 to 11 s ([lab
  2](../../.agents/docs/agent-reports/babbage-openshell-lab-2026-10-10.md), [lab
  7](../../.agents/docs/agent-reports/babbage-openshell-lab-7-2026-10-11.md), [lab
  17](../../.agents/docs/agent-reports/babbage-openshell-lab-17-2026-10-11.md)), followed by
  the upload and the exec; under Kata on the cluster it is not measured, and the
  qualification measures it with the connector's memory (lane C8).
- CS-34. **What a run sees while its project's connector is down or starting.**
  - Before it lists its servers, a run waits for its project's connector once, within
    `CONNECTOR_WAIT` (120 s); each server's listing keeps its 15 s bound
    (`orchestrator/connectors.py:138`). Past the wait, as for a server whose listing failed
    today, `mcp_tools` is offered, its index names each server unavailable with the reason
    (`connector_unavailable`: the project's connector sandbox is not running), and the run's
    `started` event and record say so (`orchestrator/connectors.py:399-437`, `:596-610`).
    After a wait that ran out, later waits for that project end at once until it connects.
  - `mcp_tools` lists such a server again when it is called after the connector has
    connected, at most once a minute, where a listing that failed for another reason is
    listed again once a run (`orchestrator/tools.py:961-978`): a replacement or a restart
    costs a run no tools for longer than it lasts.
  - A call waits within `CONNECTOR_WAIT`, then fails `unavailable` with nothing sent; a call
    whose answer is lost after it was sent is `no_usable_answer`.
  - `load_tools` is unaffected. The no-connectors notice is only for a project that gets no
    server (CS-22), never for one whose connector is down.

## Pieces reused

| Piece | Where, at `3ce927c8` | In the design |
| --- | --- | --- |
| The direct client, its held-call check and listing filter | `orchestrator/mcp_direct.py:94`, `:150`, `:177`, `:522` | The connector's client, unchanged |
| The runtime's side of `mcp_request` and `list_mcp_tools` | `orchestrator/confinement/connector_calls.py:107-183`, `orchestrator/confinement/canaries.py:52-133` | The connector's handlers, keyed by relay instead of attempt |
| The host's relay and its held-call match | `orchestrator/confinement/host.py:765-775`, `:996-1061` | Sends on the project's connector channel (CS-13) |
| Attempt-bound callbacks | `orchestrator/confinement/host.py:950-994`, `orchestrator/confinement/requests.py:27-61`, `orchestrator/confinement/binaries.py:69-186`, `orchestrator/confinement/listings.py:54-127` | The same checks, bound to a relay on the connector's channel |
| Tool classes from the trusted side | `orchestrator/confinement/listings.py:137-221`, `worker/classifications.py:499-542` | Made per project (CS-23) |
| Control's runtime connection: token per frame, one owner, image check | `orchestrator/confinement/server.py:288-347` | The connector listener's (CS-9 to CS-11) |
| Control-issued credentials | `orchestrator/confinement/credentials.py:111-215`, `orchestrator/confinement/server.py:225-263`, `launcher/runtime_manager/control.py:126-144` | Connector tokens in Kubernetes (CS-10) |
| Canaries and the user's check | `orchestrator/mcp_canaries.py:200-285`, `orchestrator/confinement/canaries.py:136-162`, `orchestrator/confinement/server.py:596-701` | Per project, through its connector |
| The fence compile with revisions in force | `launcher/direct_mcp.py:124-209`, `:303-327`, `launcher/runtime_manager/fence.py:46-79`, `policy/store.py:323` | Per project; undeclared servers left out (CS-22) |
| The MCP endpoints and the middleware's config | `policy/openshell.py:564-579`, `:1626-1700`, `:1892` | Per connector, with its project |
| The platform service's relayed endpoint and filesystem | `policy/openshell.py:597-626`, `:1478-1543` | The connector's control endpoint (CS-4) |
| Sandbox ownership, upload and exec | `launcher/runtime_owner.py:140-336` | With the `ss-conn-` name and `/sandbox/connector` |
| Binding through the worker, with the label check | `launcher/runtime_binding.py:25-47`, `worker/app.py:869-929`, `worker/environments.py:1356-1409`, `policy/store.py:212-301` | Per connector; the bind names its revision (CS-5) |
| Bounded recovery | `launcher/infrastructure.py:37`, `launcher/runtime_manager/manager.py:413-487` | Per connector (CS-31) |
| The worker's project scope | `worker/app.py:195-210`, `:662-670`, `worker/settings.py:361-374` | Unchanged; the manager's client lists every connector project |
| Holds by project and session | `policy/detection.py:113-125`, `policy_middleware/evaluator.py:831-841` | Unchanged |
| The workspace's services view | `workspace/mcp_services.py:83-335`, `workspace/cli.py:567`, `:767-784` | Per project, from control's status (CS-20) |

## Amendments to other specs

- [Orchestrator confinement](orchestrator-confinement.md), capability operations:
  `mcp_request` and `list_mcp_tools` go from the host to a connector sandbox, and
  `confirm_request`, `publish_mcp_binary` and `report_mcp_listing` come from one, naming a
  relay (CS-12 to CS-14). "Only the scoped control capability and the runtime's model
  credential enter the sandbox" then holds with no placeholder. Acceptance adds the fixtures
  below.
- [Kubernetes runtime bootstrap](kubernetes-runtime-bootstrap.md): KRB-1, the manager alone
  also owns the connector sandboxes; the non-goal on MCP sandbox lifecycle keeps research
  sandboxes with the worker and gives connector sandboxes to the manager, created without an
  operator command (CS-25); KRB-4, control's TCP 8445 from `network.runtimes`; KRB-7, the
  manager listener also serves `POST /connectors/credentials`.
- [MCP middleware prototype](mcp-middleware-prototype.md), "Where the client runs": in each
  project's connector sandbox, no longer in the agent runtime's.

## Acceptance fixtures

Scripted unless marked; fakes stand for OpenShell and the servers, the real policy middleware
decides where a fixture names it, and every token is synthetic.

| | Given | When | Then |
| --- | --- | --- | --- |
| F1 | Control with connectors for A and B; a runtime holding an attempt of A and one of B | Both call a connector tool, interleaved | A's relays arrive only on A's connector channel and B's only on B's; the middleware's records name A for A's calls and B for B's |
| F2 | A runtime channel | It sends `confirm_request`, `report_mcp_listing` or `publish_mcp_binary` naming an attempt or a relay, or opens `/connector` with its own token, with A's project or with B's | Each is refused (`denied`, or 404), and no connector receives anything |
| F3 | A relay of A's attempt in flight on A's channel | B's connector names it in `confirm_request`, `publish_mcp_binary` or `report_mcp_listing` | Each is refused; nothing is confirmed, kept or reported for A |
| F4 | A's connector token | A connector presents it with project B, another image revision, or servers not registered for A | The handshake is refused |
| F5 | Any relayed request | It is read on the connector's side | It carries a relay ID, never the attempt's capability or a project |
| F6 | A's connector with a call in flight | A's token is rotated | A new call waits for the next connector and is sent on it; the reply in flight is taken on the old connection; after `DRAIN_SECONDS` the old connection is closed, and a call still unanswered is `no_usable_answer` |
| F7 | No connector of A connected | A run of A starts and calls a tool | The run waits once within `CONNECTOR_WAIT` (a fake clock); the index names A's servers `connector_unavailable`; the call is `unavailable` and nothing is sent; once A's connector connects, `mcp_tools` lists them again |
| F8 | Projects A and B, B's policy not declaring server S2 | `up` with a fake OpenShell CLI | Two connector sandboxes, each labelled for its project, bound with the revision its fence names, its middleware config naming its project, attaching only the providers its endpoints bind; B's has no S2 endpoint; the runtime's sandbox has no MCP endpoint, middleware, provider, label or binding |
| F9 | F8's deployment, with connector processes over a fake proxy and the real middleware | A scripted run of A calls a tool | The request leaves A's connector with A's placeholder; the `mcp-call` record names project A and A's sandbox; B's proxy sees nothing, and B's placeholder is in no request of A's |
| F10 | A's connector bound to R1 | R2 is granted to A; later a classification revision of A is accepted | Within `FENCE_POLL` A's connector is fenced, then one bound to R2 is created, and A's waiting call goes out under R2; the classification change creates first; B's connector is untouched |
| F11 | A sandbox bound for project B whose compiled config names A | It sends an MCP request | The middleware refuses it as `config_invalid` |
| F12 | A `binding_only` client for A and B | It binds with a revision other than A's in force, and reads C's fence inputs | The bind is `conflict`; C's read is refused; A's read answers A's revision with its file |
| F13 (`worker`, babbage) | Two projects against the owner's portal, the second's policy denying a tool the first allows | Each runs a call of that tool, and the runtime's sandbox tries the portal directly | The first's passes, the second's is refused by its own native rules; each card and approval shows in its own project; the runtime's attempt is refused by OpenShell |

## Delivery and tests

Each lane leaves the tree working, with its tests, the full suites run to the end, and the
docs it changes (MCP connectors, policy middleware, worker, the Kubernetes bundle, the
quickstart, the threat model's T8 row and provider residual, orchestrator confinement and the
runtime bootstrap, as each is built). Sizes are product code without tests: S under 300
lines, M 300 to 600, L 600 to 800.

| Lane | What | Files | Tests | Size |
| --- | --- | --- | --- | --- |
| C1 | Fence inputs per project | `policy/openshell.py` (`compile_connector`), `launcher/direct_mcp.py` (per-project servers, CS-22), `worker/app.py`, `worker/environments.py` (the bind's revision, `policy` in the fence inputs), `contracts/environments.py`, `contracts/classifications.py`, `contracts/worker.py` (protocol 27), `policy_middleware/evaluator.py` (CS-5's check), `launcher/config.py` (`projects`) | F11, F12; two projects' compiled policies, each naming its own project and revision; a server one project's policy lacks left out of that one only | S |
| C2 | Control's connector listener, the hub, relays by project, and the connector process | `orchestrator/confinement/connector.py`, `connector_hub.py` (new), `server.py`, `host.py`, `connector_calls.py`, `wire.py`, `transport.py` (protocol 12), `orchestrator/harness.py` (`McpAccess` per project) | F1 to F6, over the real transport and control service with fake connectors | L |
| C3 | Canaries, checks and status per project; the no-connectors reasons; the wait and the relisting | `orchestrator/mcp_canaries.py`, `orchestrator/control/migrations.py` (`mcp_canaries.project`), `orchestrator/confinement/canaries.py`, `server.py` (`/mcp-check`, `/mcp-status`), `orchestrator/connectors.py`, `orchestrator/tools.py`, `orchestrator/harness.py` | F7; a canary per project and server, each through its connector; the migration; `not_configured` and `policy` | M |
| C4 | The host launcher owns connector sandboxes; the runtime's sandbox loses its MCP egress | `launcher/connectors.py` (new), `launcher/orchestrator.py`, `launcher/runtime_owner.py` (name and directory), `launcher/config.py`, `launcher/cli.py`, `launcher/parts.py` | F8, F9, F10 with the fake CLI; recovery's bound; `down` deletes them; `test_up.py` end to end with two projects | M |
| C5 | The Kubernetes runtime manager owns connector sandboxes; site and bundle | `launcher/runtime_manager/connectors.py` (new), `manager.py`, `settings.py`, `control.py`, `orchestrator/confinement/credentials.py` and `server.py` (`/connectors/credentials`), `launcher/kubernetes_config.py`, `kubernetes_site.py`, `kubernetes_bundle.py` | Credentials per project (one project's issue never revokes another's; replay; supersede); the manager's reconcile, its attach after a control restart and its replacement, with the fake CLI; site and render: `connectors`, the clients' projects, port 8445 | L |
| C6 | The workspace's per-project views | `workspace/mcp_services.py`, `workspace/mcp_metadata.py`, `workspace/cli.py`, `workspace/app.py`, `web/workspace` (Connectors page, Monitor) | Each project's own services and states; a check names its project and reaches that project's connector; vitest for the states | M |
| C7 | Retire the runtime's MCP client | `orchestrator/confinement/runtime.py`, `canaries.py` (`RuntimeSource`), `server.py` (`direct`), `launcher/orchestrator.py`, the manager's `runtime-mcp.json`, `orchestrator/harness.py` (`other_project`) | The runtime refuses `mcp_request` and `list_mcp_tools`; a `control.json` with `direct` is refused, naming `connectors` | S, mostly deletions |
| C8 | Labs | An ops brief: babbage with two projects against the owner's portal, then the cluster | F13; on the cluster, a connector's start time and memory under Kata | Lab |

C1 to C3 have no production caller until C4 (working rule 1): they wait in stacked branches
and merge with it. C6 follows C3, beside C4; C5 follows C4; C7 follows C4 and C5; C8's
babbage part follows C4, and its cluster part C5.

## Open questions

Each is decided here as the safer option, to be confirmed:

1. **A policy revision fences first** (CS-29): calls wait up to `CONNECTOR_WAIT` while the new
   connector starts, and none goes out under the superseded revision; the alternative,
   creating first, keeps calls going under the old revision for the start time.
2. **A connector follows the revision the worker binds runtime sandboxes to**, the store's
   project binding else the latest grant (`worker/environments.py:1398-1399`), as the runtime
   does now; research environments follow the project record's revision (`project revise`).
   The two agree when an operator grants and revises together; whether one source should
   decide both is open.
3. **Always on**: a connector sandbox per project runs while the deployment runs, so canaries
   and first calls need no start; starting one on demand and stopping it when idle would save
   its resources (CS-32) for a quiet project.
4. **`[mcp_direct] project` keeps its one project** (CS-21); the owner removes it to give
   every project connectors.
5. **The Kubernetes manager creates connectors without an operator command** (CS-25), unlike
   the runtime's bootstrap, and **recovers them whatever `recover_infrastructure` says**
   (CS-31).
6. **The same image** as the runtime's (CS-3); a smaller image of the client alone would add
   a build, lock and license set.
7. **A listener of its own** for connectors (CS-9), so that the runtime's policy cannot reach
   it, beside the token; a route on the runtime's listener would save a port.
8. **`MAX_CONNECTORS` 32 and the sizes of CS-32**, until the cluster qualification measures
   them.
9. **Projects without a redeploy** (CS-27): the worker's clients and control's `projects`
   taken from the projects `project create` and `policy add --project` record, a lane of its
   own.

## Sources

[MCP connectors](../MCP-CONNECTORS.md), [policy middleware](../POLICY-MIDDLEWARE.md),
[orchestrator confinement](orchestrator-confinement.md), [Kubernetes runtime
bootstrap](kubernetes-runtime-bootstrap.md), [MCP middleware
prototype](mcp-middleware-prototype.md), [Kubernetes bundle](../KUBERNETES-BUNDLE.md),
[worker](../WORKER.md), [threat model](../THREAT-MODEL.md), [decisions](../DECISIONS.md)
(D94, D95, D98, D99, D103), and the code at `3ce927c8` as referenced.
