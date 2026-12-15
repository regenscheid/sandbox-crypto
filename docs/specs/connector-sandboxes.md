<!-- SPDX-License-Identifier: MIT -->
# Connector sandboxes: connectors for every project

Status: Proposed design (2026-11-28, lane M1, phase 1), amended after an independent
review the same day; not decided. Lanes C1 to C4 are built (phase 2): C1, the fence
inputs per project; C2, control's connector listener, its hub and the connector process;
C3, the canaries, checks and status per project, the run's wait, the relisting, superseded
requests and re-issued reads; C4, after the lab of OpenShell behaviours it relies on
(CS-36), the host launcher's connector sandboxes, which give C1 to C3 their production
caller on a host, where the runtime's sandbox has no MCP egress. In Kubernetes the runtime
manager owns them too, off by default (`[connectors]`), each with one of its project's two
anchor claims of CS-39, which the cluster lab of 2026-11-29 showed a sandbox can mount; the
connectors the manager makes have not run on a cluster yet. The workspace shows each
project its own services, in the states control's status gives them (CS-20). It proposes an
amendment to D98 ([decisions](../DECISIONS.md)) and the amendments to other specs [listed
below](#amendments-to-other-specs). Requirements are numbered CS-n. A reference such as
`orchestrator/harness.py:2279` names a file under `packages/<member>/src/sandbox_science/`
and a line at `3ce927c8`.

## Context

A deployment's MCP servers serve the runs of one project ([MCP
connectors](../MCP-CONNECTORS.md#the-harnesss-client), "One project"). The agent runtime's
own client makes every connector request from the runtime's sandbox
(`orchestrator/confinement/connector_calls.py:107`). That sandbox carries one project's
native rules (`launcher/direct_mcp.py:124`), a middleware config naming that project
(`policy/openshell.py:1667-1670`), that project's label and binding
(`launcher/runtime_owner.py:249`, `launcher/runtime_binding.py:25`,
`worker/environments.py:1378`) and the providers' placeholders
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

- CS-1. **One per project that gets connectors** (CS-21), at most `max_connectors` in a
  deployment, a setting (`[mcp_direct] max_connectors` on a host, `[connectors] max` in a
  Kubernetes site), 8 by default and at most `MAX_CONNECTORS` (32), until the cluster lab
  measures their cost; a configuration that needs more is refused when it is loaded. It is
  named
  `ss-conn-<10 hex>` and recorded before it is created, then by its immutable ID, as the
  runtime's sandbox is (`launcher/runtime_owner.py:249-310`). Its owner is the host launcher
  on a host and the runtime manager in Kubernetes (CS-25).
- CS-2. **What runs in it: the MCP client side, nothing else.** `python -m
  sandbox_science.orchestrator.confinement.connector --settings
  /sandbox/connector/connector.json` (in Kubernetes `/tmp/connector/connector.json`, CS-39),
  in an exec session its owner holds over `sleep infinity`, as KRB-10 runs the runtime. It keeps one `DirectClient`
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
  records the binding's project (`policy/store.py:291-301`). A connector's bind says so
  (`kind: connector`, new fields of `RuntimeSandboxRequest`, `contracts/environments.py:53`)
  and must name the revision its fence was compiled from (`policy`); the worker refuses it
  (`conflict`) when that is no longer the project's revision in force, so a connector is never
  bound to a revision other than its fence's. A bind without `kind` is the runtime's, as now.
  The middleware refuses a request from an MCP sandbox whose binding records no project, or
  another project than its compiled config's (`config_invalid`), beside its `policy_stale`
  check (`policy_middleware/evaluator.py:479-484`); the middleware's own `bind` command
  takes the project for such a sandbox. The label held across a sandbox's stop and start and
  a gateway restart, and the worker bound each connector only for its own project
  (the local lab of 2026-11-28 on OpenShell 0.1.10 with the VM driver); Kubernetes is not tested (lane C8).
- CS-6. **Where the placeholders live.** The providers its compiled endpoints bind, of
  `[mcp_direct] providers`, are attached to it (`--provider`, `launcher/runtime_owner.py:281`)
  and to nothing else: its processes see placeholders only, which OpenShell resolves toward
  the bound hosts alone. The runtime's sandbox, control and the workspace hold none. One
  provider attached to several sandboxes gives each the **same placeholder string**, which
  OpenShell resolves in each toward the bound hosts, and a placeholder sent to an admitted but
  unbound endpoint is refused (`credential_endpoint_mismatch`) with nothing sent (the local lab of 2026-11-28 on OpenShell 0.1.10 with the VM driver).
  So the deployment's connectors share its providers by default, and what keeps project B's
  credentials from project A's calls is the binding, not the string: A's requests leave A's
  sandbox, under A's compiled config and binding (F9). A project whose policy binds a
  provider of its own for a server gets that provider when `[mcp_direct] providers` lists
  it; its placeholder then differs, and with an upstream token of its own (Cloudflare's
  service token per project, the [later phases](../MCP-CONNECTORS.md#later-phases)' token
  separation) the upstream can tell the projects apart and revoke one alone. Per-project
  providers holding one upstream value would add nothing the binding does not show, and
  each provider update disconnects every sandbox it is attached to (CS-31). *Note (lab F21,
  OpenShell 0.1.12 with the VM driver, 2026-12-15): within one sandbox a static provider's
  placeholder differed in every process launched (six processes, six strings), while a
  gateway-refreshed OAuth credential's was one string throughout; "the same placeholder
  string" above was seen on 0.1.10 across sandboxes and was not checked again. Nothing here
  compares placeholders, so nothing depends on which holds.*
- CS-7. **Its settings**, `connector.json`, uploaded with its token under `/sandbox/connector`
  (in Kubernetes `/tmp/connector`, mode 700, CS-39; `launcher/runtime_owner.py:317-331`):
  control's connector URL (and CA in Kubernetes), the token's file, the project, and each
  server's URL, credential headers and the tool names its compiled endpoint admits (`DirectServerSettings`, `orchestrator/confinement/canaries.py:52`;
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
  (`launcher/orchestrator.py:93-115`). The network does not separate the two: in Kubernetes
  TCP 8445 is open to every supervisor of the gateway, as 8443 is (`network.runtimes`), and on
  a host `127.0.0.1:8203` to every process of the host. What keeps the runtime off it is each
  sandbox's OpenShell policy, which only its owner compiles, and the token: a sandbox whose
  policy does not name an endpoint is refused it at once (`EACCES`), and so is a binary its
  policy does not name, while one that may connect out held its connection for 420 s across
  300 s of silence; a guest has no routable interface and no port of its own on the host
  (the local lab of 2026-11-28 on OpenShell 0.1.10 with the VM driver). A connection
  names its project (`X-Sandbox-Connector-Project`) and presents that project's current
  connector token, which control compares in constant time with the one registered for the
  project; anything else is 404. One connection per project is current: another with the
  current token is refused (409) while it is connected, as a second runtime is
  (`orchestrator/confinement/server.py:298-299`). *Since the review of C4 (2026-11-28):* a
  connection that has not authenticated holds no socket for long: one that sends no
  request, or too slow a one, is closed after `CONNECTING_SECONDS` (10 s), a refused upgrade
  closes its connection, and an upgraded one that makes no handshake within
  `HANDSHAKE_SECONDS` (30 s) is closed.
- CS-10. **Registration and tokens.** The owner registers each connector with control: its
  project's token, one per connector sandbox, and the servers its connector serves (CS-22);
  a project that gets no server is registered with none, and has no token.
  On a host the launcher writes the registration beside control's settings, as it writes the
  runtime's token (`launcher/orchestrator.py:209-210`); in Kubernetes control mints the token
  on the manager's `POST /connectors/credentials` (`{"request", "project", "servers"}`) on
  the manager listener, journaled and replayed as the runtime's credentials are
  (`orchestrator/confinement/credentials.py:111-215`, KRB-6, KRB-7), one entry per project,
  so one project's issue never revokes another's. Unlike the runtime's issue, which revokes
  first and answers 409 while a runtime is connected or draining
  (`orchestrator/confinement/credentials.py:147-182`), a connector's never answers
  "occupied": each issue supersedes the last at once, while the old connector is still
  connected, since a replacement needs the next token before the old one is gone (CS-29).
  Every attach, on a host too, registers a new token first, so an orphaned process that
  outlived its exec (KRB-11) is fenced. The registration holds the token's SHA-256, never
  the token, as control holds digests of its other callers' tokens, and the owner replaces
  it in one step (a temporary file renamed over it), since control fails closed on one it
  cannot read: the connection is superseded. Two projects registered with one token get no
  connection. Control rereads a project's registration at the handshake and before each new
  relay, a request that waited for a slot included. A connection whose token is superseded
  sends no new relay; it stays authenticated by its handshake, but only for the replies and callbacks of
  its own relays in flight, until they end, at most `RELAY_SECONDS` (1800 s,
  `orchestrator/confinement/host.py:109-111`) after the supersession, when control closes it.
  The runtime's own token, checked at every frame (`orchestrator/confinement/server.py:322-327`),
  keeps its rule.
  In Kubernetes the manager marks each request used as soon as control answers it, before
  anything is uploaded, so that no later attach is given the same token; the route's byte
  bound fits a project of 64 servers of 63 characters. The manager's fence, `request stop
  --delete` and `request replace-connector` have control unregister the project on `POST
  /connectors/unregister` (`{"request", "project"}`), journaled as an issue is: its
  registration and token go at once, the request becomes the project's latest, so that no
  replay or late request of an earlier one registers anything again, and each connection
  of the project is superseded at once, closing as soon as its relays in flight end
  (CS-30), not when a call or a canary next asks for it, so that a quiet project's fenced
  connector ends, and frees its anchor claim, without waiting. On a host the launcher's
  fence reaches control the same way: once it removed or replaced the registration, it
  calls `POST /connectors/fence` (`{"project"}`) on control's listener with a token of its
  own, whose digest `control.json` names (`fence_token_sha256_file`). Either way control's
  fence reads the project's registration then and supersedes each of its connections that
  does not hold the token it names, so that a late or repeated call fences nothing the
  registration names, and a teardown that leaves every server out, which nothing asks
  about, still ends the old connector at once. A fence control does not take is said, and
  control fences the connection at its next read of the registration. An unregistered
  project's connector is down (CS-34), as after control's restart; only a project its policy
  leaves with no server is registered with none.
- CS-11. **The handshake**, `ConnectorHello` (image revision, project, servers), is refused
  unless the project is the token's, the image revision is control's and the servers are the
  ones registered for the project.
- CS-12. **The channel's catalog** (CONTROL_PROTOCOL 13,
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
  it relays for (`relay-` and 48 hex digits, as random as the attempt's `cap-`), never the
  attempt's capability (`orchestrator/confinement/host.py:828`), and forgets it at once when
  the attempt ends, saying so with `mcp_release`, a courtesy the attempt's end does not wait
  for, since the connector forgets its least recently used client anyway (64 at once,
  `MAX_CLIENTS`). A relay names its channel, attempt and project; a callback naming a
  relay of another channel, a released relay, an attempt that ended, or a relay with no
  request in flight on that channel is refused, and so is a `publish_mcp_binary` naming a
  call its relay is not carrying, a listing's included. The hub sends a connector at
  most `CONNECTOR_CALLS` (8) requests at once, and another waits for a slot within
  `CONNECTOR_WAIT` (CS-34): with the client's bound of `MAX_ANSWER_BYTES` (8 MiB,
  `orchestrator/connectors.py:105`) an answer, a connector holds at most 64 MiB of answers
  at once, its copies included within its memory limit (CS-32). A slot is held only by a
  request that took it and has not ended: whatever ends a wait for one, its own bound or
  its caller's cancel (a Stop, or a run's listing bound), what the wait took goes back, and
  a cancel goes on as one, never taken for the wait running out. A canary's or a check's
  listing that waited for a slot is sent only if its connection is still current then.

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
  only A's connector sandbox holds, over a listener that only connector sandboxes' OpenShell
  policies admit (the network does not separate it, CS-9); and that sandbox's requests are
  decided by OpenShell and the middleware under A's compiled config and binding.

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
  The workspace is given the deployment's services with their purposes and control's
  address with its check token (`--mcp-service`, `--mcp-check`), no project. Each project's
  Connectors page lists the services the deployment names for it (CS-21), each in its
  state from control (`GET /mcp-status`, with the workspace's check token,
  `workspace/mcp_metadata.py`): `served`, with its latest canary; `not_in_policy`, when the
  project's revision in force does not declare it or the floor or ceiling rules it out,
  with no canary, as control gives it none; or `connector_unavailable`, with since when.
  Control's status names, for each connector project, the servers the deployment names for
  it and no other, so a server narrowed to other projects is not the project's at all; one
  it names that the workspace was not given is listed by its name alone (`unlisted`). The
  same status gives each project's current connection, since when, and its draining ones
  with their requests in flight, which the page shows, at most 64 of them listed and the
  rest counted. **No connector is not a connector that is down.** A project the status
  names no service for has no connector, and neither has one whose policy leaves every
  service out, its services all `not_in_policy`: the page says so, its runs are offered
  none, and its check is refused before control is asked. A project whose connector is
  down, not connected or not registered at control (as while its owner fences it, CS-29),
  has its services `connector_unavailable` since its connector went: the page says the
  connector is down and its runs wait for it (CS-34), and its check goes to control, which
  answers for it. The views share one read of the status for `STATUS_INTERVAL` (2 s), each
  state shown with the time it was read; each project's entry is read apart, so that one
  the workspace cannot read is that project's alone. The page reads it again every 30 s
  while shown, and after every check, answered or refused, and marks it stale when it could
  not be read again. Where control cannot be asked, or its answer for the project cannot be
  read, a project's page lists no service and says why and when, and nothing older, nor
  another project's, stands in for control's word (`path: unknown`). The latest reported
  listing stays the worker's (`GET /v1/mcp-listings`), and a check's outcome is kept
  nowhere but in the workspace's memory, by project and server, so the workspace shows them
  beside the status. The user's check names its project and lists through that project's
  connector (`POST /mcp-check` with `project`, which connector sandboxes require); a service
  the project's connector does not serve, out of its policy or named for other projects, is
  refused without asking control, and each project's checks run one at a time, as control
  runs them, within a bound longer than control's longest (`CHECK_SECONDS`: a slot of the
  project's connector within `LIST_SECONDS`, then the listing's `LIST_SECONDS` and
  `MARGIN`). Approvals and grants stay per project, as do the classification review and the
  services a user turns off, which cover the services the status names for the project;
  while control cannot be asked, both refuse to say or change anything (503), as the check
  does. The Monitor view lists the project's own canaries by service, its rows of
  `mcp_canaries`, each beside the service's state, and says why it lists none while control
  cannot be asked. The direct path keeps `--mcp-project`, its one project, until it retires
  (CS-38): control answers its status on connector sandboxes alone, and nothing else the
  workspace reads names that project (its canaries name none, and `control.json` is another
  container's in Kubernetes). So on the direct path that project's page shows every
  configured service, its observations, its canaries and its check, with no state of
  control's, and another project's lists none.

## Configuration

- CS-21. *Amended by MC-25 to MC-27 ([managed connectors](managed-connectors-and-skills.md#m2-as-built),
  built): the projects and their servers are the managed records', the configuration's keys
  being one file's records, and the owners follow them at each poll.* **Which projects.** Each project `[mcp_direct] projects` names (projects of
  `[[projects]]`) gets the deployment's servers (`[mcp_direct.servers]`) under its own
  policy, and `[mcp_direct.servers.NAME] projects` narrows one server to some of them. Nothing
  widens silently: `[mcp_direct] project`, the one project of today's configurations
  (`launcher/config.py:574-575`, `launcher/kubernetes_config.py:793`), is read as `projects =
  [<project>]`, with a notice to write `projects`; a configuration that names neither key
  keeps today's meaning, its one project (`launcher/config.py:687-688`, `:720-725`), and with
  several projects it is refused as now, the refusal naming `projects`. The Kubernetes
  bundle's `[mcp_direct]` takes the same keys.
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
  the connector projects, each with its registration file and its own servers as the
  deployment's config names them for it, the listener and the canaries' interval,
  `canaries.interval`, whose first run waits `CONNECTOR_WAIT` for the connectors to connect)
  replaces `direct` and `canaries.project` (`orchestrator/confinement/server.py:99-116`). `McpAccess`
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
  (`launcher/connectors.py`, new), as it owns the runtime's
  (`launcher/orchestrator.py:340-375`). In Kubernetes the runtime manager does
  (`launcher/runtime_manager/connectors.py`, new), beside the runtime's sandbox
  (`launcher/runtime_manager/manager.py:629-664`), which amends KRB-1 and its non-goals.
  Connector sandboxes exist only while the runtime's record does: the owner creates a
  project's connector without an operator command whenever the runtime has a record and the
  project's connector is missing, since a connector sandbox holds no state a wrong creation
  could fork, and never otherwise, so `request stop --delete` (KRB-15) ends them and nothing
  makes them again until a bootstrap. A connector record with no ID, or whose name the
  gateway reports under another ID, blocks automatic action for its project until the
  operator reconciles it, as KRB-17 does for the runtime's, and for that project alone: on a
  host the other projects' connectors start, `up` says which is blocked and why, `status`
  shows it, and `down` keeps its sandbox until it can be confirmed (since the review of C4,
  2026-11-28). In Kubernetes `request status` shows it, and `request stop --delete`
  reconciles it: a record whose name the gateway reports absent is cleared, and one the
  gateway reports under another ID stays and refuses the request, saying so. The manager's
  records are on its PVC under `connectors/<project>/`, and it
  holds connector tokens in memory only until they are uploaded, never on its volume
  (CS-35).
  In Kubernetes the create is shielded from cancellation, as the deletion is, and a record
  without an ID is looked up at the next adopt: present, it takes the gateway's ID; absent,
  it is cleared once no sandbox can still come up under it, the create's own bound and
  OpenShell's five-minute bootstrap grace with a margin (`CREATE_GRACE`, 7 minutes, the
  worker's `creation_grace`) having passed since it was written, and kept until then,
  holding its claim, its deletion tried again so that a sandbox the gateway makes late is
  deleted by its ID. Every connector sandbox is labelled with its project's anchor claims'
  digest (`sandbox-science.io/connector-claims`) and the claim it mounts
  (`sandbox-science.io/connector-claim`, `a` or `b`) beside its project, and each adopt
  records and deletes by its ID any sandbox the gateway lists with the manager's name scheme
  and those labels that no record names, as holding the claim it names. A listing the
  manager cannot read skips that sweep, said once, and the connector is made all the same;
  one longer than 3,200 sandboxes is read that far, and said. Only a name the gateway reports under another ID, or
  without one, blocks, that project alone, which `request replace-connector --project`
  settles without a teardown: answered at once, in the project's own task, which a
  replacement waiting for an anchor claim gives way to, it fences the project, drops that
  record, leaving the sandbox alone, deletes the project's other connector sandboxes, and
  has its connector made again. The sandboxes recorded for a project the settings no longer
  name, or for every one without `[connectors]`, are deleted by identity and unbound at each
  start and at `request stop --delete`, one pass at a time, the teardown's after the start's
  has ended; the worker refuses the unbind of a project its client no longer lists, which
  is said once and left, inert with its sandbox gone.
- CS-26. **Kubernetes.** The site file gets `[connectors]`, off by default, the connector
  sandboxes' Kata placement (`runtime_class_name`, `node_selector`, `requests`, `limits`; by
  default the runtime's class and selector and the sizes of CS-32) and their anchor claims
  (`[connectors.anchor]`, CS-39), without which the site is refused. The site generator
  writes control's `connectors` in place of `direct` (`kubernetes_site.control_settings`
  and `_control_connectors`), gives the manager's `binding_only` worker client every
  connector project instead of one (`kubernetes_site.manager_settings`,
  `runtime_manager.settings.WorkerLink`), adds TCP 8445 to the control Service and to the
  app Pod's ingress from `network.runtimes` (`kubernetes_bundle`'s `_service` of the app and
  its network policy, `CONNECTOR_PORT`), gives the workspace the services and control's
  routes without `--mcp-project` (`kubernetes_bundle._mcp_services`, CS-20), and says in its
  notices which projects get which servers (`kubernetes_site.site_notices` and
  `connector_egress`).
  The manager compiles each connector's fence from the revision the worker answers (CS-28),
  so a new policy revision no longer needs the Secrets generated again for the connectors'
  sake.
  With `[connectors]` the site also puts control's Service on the research sandboxes' hard
  floor, beside the gateway's, makes the workspace's check token and admits the app Pod to
  its own TCP 8443 for the workspace's reads of control, as on the direct path, and
  recommends `[runtime_manager.volumes]` when it is off. Without `[connectors]` the
  render and the Secrets are the direct path's as they were before connector sandboxes, the
  provider updated at each start of the manager's Pod.
- CS-27. **Adding a project.** A project gets its connector sandbox when the deployment lists
  it: on a host at the next `up` after `[[projects]]` names it, and in Kubernetes once the
  site is generated and deployed again, as every new project needs today, since control's
  `projects` and the worker's clients are the deployment's list ([adding a
  project](../KUBERNETES-BUNDLE.md#adding-a-project), `worker/app.py:662-670`). Connector
  sandboxes add no secret and no step of their own: the owner compiles the new project's fence
  from its revision in force, and registers its token. Making the deployment's list follow
  `project create` and `policy add --project` without a redeploy changes whom the worker and
  control act for, and is a lane of its own after this one ([open
  questions](#open-questions), 11); the owners then reconcile connector sandboxes against the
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
  (`launcher/direct_mcp.py:303-327`); worker protocol 28 (`contracts/worker.py:21`). On a
  host the launcher's operator client reads it, in Kubernetes the manager's `binding_only`
  one. A read that fails changes nothing.
  In Kubernetes what a connector is made from is wider: the image, the servers the
  deployment names for the project and their settings, the providers, the pool ceiling and
  targets (the floor), control's URL, the placement and the revisions in force, and the anchor
  claim it mounts. A connector is current only while all of it equals what the manager wants,
  at the poll, at the adopt after a start and in its recovery; any difference is a change of
  fence inputs, which fences first, and a connector is never attached again under inputs it
  was not made from.
- CS-29. **Replacement**, when a connector's fence inputs change; nothing is pushed into a
  running sandbox, as for the runtime's fence ([project
  revisions](../MCP-CONNECTORS.md#project-revisions)):
  - a new **policy revision** fences before anything that could decide a call: the owner
    may create the new sandbox and wait for it to be Ready first, since the middleware
    refuses every request of a sandbox not yet bound (`sandbox_unbound`,
    `policy_middleware/evaluator.py:476-478`); then it registers the project's next token
    (CS-10), so control sends the old connector no new call, and only then binds the new
    sandbox, uploads its settings and token, runs it and lets it connect. A call meanwhile
    waits within `CONNECTOR_WAIT`. No call goes out under a superseded revision once the
    owner has seen it, at most `FENCE_POLL` after the change. *Since the review of C4
    (2026-11-28):* the owner registers the next token before it creates the new sandbox, so
    the old connector serves nothing more even when no successor can be made: its calls
    wait, then fail `connector_unavailable`, until the recovery makes one, and the owner's
    log says the connector was not replaced. The poll tries each new set of revisions once:
    every further try is the recovery's, within its bound (re-check of C4);
  - a new **classification revision** fences first too, and so does any other change of
    the inputs the fence compiles. *Built so since the re-check of C4 (2026-11-28); it first
    created first, switching once the new connector was connected:* a classification change
    can narrow what a connector may do (a tool taken out of the project's offer, or one that
    now needs approval), and a change that only widens it cannot be told apart from its
    inputs, so it is taken as narrowing: should no successor be made, the project's calls
    see `connector_unavailable` until one runs, never the looser rules;
  - a classification revision that does not compile into a fence leaves its server on the
    checked-in classification, as now (`launcher/direct_mcp.py:183-196`); a policy revision
    that leaves every server out (CS-22) retires the project's connector, and its runs get
    the no-connectors notice; one that does not compile at all (two servers on one endpoint,
    say) retires it too, its runs see `connector_unavailable`, and the owner's log and
    `status` say why.
  In Kubernetes the fence comes before anything that can fail, the compile and the policy
  file included: the project's current record is unlinked and its directory synced, then
  control unregisters the project (CS-10), so that a run that starts meanwhile is offered
  its servers and waits for its connector, `connector_unavailable` until one runs, never
  told its policy leaves every server out; the token of the new connector is asked for
  only once its fence compiled, and a revision that leaves every server out has control
  register the project with none. The old connector is retired at the fence, so that its
  claim frees once it has drained and is deleted (CS-39). A fence that fails is tried again
  at every poll until it succeeds, and the poll tries each new set of inputs once for a
  project with no connector held, as on a host. A blocked project, and one not attached
  again since the manager's start (the gateway or the worker away, say), is fenced too:
  unregistered once, and its current record fenced as soon as what it was made from is no
  longer wanted, so that a process of the previous manager's that outlived its exec
  (KRB-11) takes no relay under inputs no longer in force.
  On a host the fence comes first the same way: before the compile, the project's
  registration file goes, so that control sends the old connector nothing more and the
  project's runs wait for a connector as for one that is down, and the old connector is
  retired at once; a revision that does not compile then leaves the project unregistered,
  its calls `connector_unavailable`, and `status` says why, and one that leaves every
  server out has it registered with none. What a host connector is made from, for the
  poll and for its recovery, is its fence inputs and the digests of the pool ceiling and
  the targets its fence applies; the rest is the config's, from which each `up` makes its
  connectors anew. Its recovery reads the inputs before each attempt, attaches a connector
  again only while it is current, spends no attempt while the worker or the gateway does
  not answer, and begins its bound anew at each new set of inputs, as at each `up`.
- CS-30. **Calls in flight.** A replaced connector's calls finish on its old connection,
  whose replies and callbacks control takes until they end (CS-10). A permission request is
  keyed by project, caller, policy revision and call, not by sandbox, and no answer's scope
  leaves the revision out (`policy/approvals/keys.py:15`, `:29`, `:77-89`;
  `policy_middleware/evaluator.py:897-905`). So after a **classification** replacement a call
  held for approval retries on the new connector and its answer still applies; after a
  **policy revision** replacement its retry is a new request, which the call announces in
  place of the old, withdrawing the old (CS-37). A call whose answer is lost on a connector
  loss is re-issued once when the trusted side classes its tool `read` (CS-34), and is
  otherwise `no_usable_answer`, its attempt stopping for reconciliation, as when the runtime
  is lost today (`orchestrator/confinement/host.py:1037-1046`); a connector's answer that is
  not an MCP answer is lost the same way. Once control's connector status
  (CS-20) shows the old connection's relays ended, the owner stops the old exec, deletes
  the old sandbox by identity and unbinds it (`launcher/runtime_owner.py:140-238`), so a
  compromised old connector keeps the superseded revision no longer than its relays. While
  two connectors of a project are bound to different revisions, the worker gives no tool a
  class (`worker/classifications.py:517-525`), which a delegated run's fence takes as the
  most restrictive; the calls are fenced then anyway.
- CS-31. **Recovery and teardown.** A connector whose process exits is attached again, and one
  whose sandbox is dead replaced, automatically within the ten-attempt bound of
  `InfrastructureRecovery` (`launcher/infrastructure.py:37`, KRB-16), whatever
  `recover_infrastructure` says, since it holds no state; each attach registers a new token
  first (CS-10). When control restarts, every relay it knew ends with it (its calls in
  flight are `connector_lost`, or re-issued reads): a stopping control closes every
  connector's connection first and refuses new ones (503), and each connector exits
  (CS-35); in Kubernetes every connector token is revoked with the
  runtime's, and the owner attaches each connector with a new one. **A provider update
  disconnects every sandbox it is attached to:** each `provider update`, even of an unchanged
  value, makes a new revision and closes every established connection of every attached
  sandbox within milliseconds of the sandbox applying it, so each connector's control
  connection drops, its relays in flight are `connector_lost` (a confirmed read sent again
  once, CS-34) and it exits (CS-35). A process started after the update (a new exec, in the
  same sandbox) takes the new placeholder and value; a running one keeps the old value for
  the connections it opens, and a placeholder copied from before still resolves to its old
  value in a running sandbox (the local lab of 2026-11-28 on OpenShell 0.1.10 with the VM driver). So the owner updates a provider only on a real change
  (on a host `--refresh-provider`; in Kubernetes the manager's init container creates the
  provider when the gateway lacks it and updates it only after the operator's `request
  refresh-provider` and a restart of the manager's Pod, since that init container alone holds
  the provider's values, `docs/KUBERNETES-PREP.md`), then attaches every connector again; no sandbox is replaced for it, nor the
  runtime once it holds no provider. *Amended (lab F21, OpenShell 0.1.12 with the VM
  driver, 2026-12-15): on 0.1.12 an update closes only the established connections that
  carried the updated credential, or a superseded value of any credential, when each
  sandbox applies it at its settings poll, about 5 s later, its reason a stale policy
  generation; connections that carried no credential stay open, so a connector's control
  connection should survive one (inferred, no real connector ran). A running process keeps
  the old static value for the connections it opens, so the owner's attach again after an
  update stays right. A gateway refresh or `provider refresh rotate` of an OAuth credential
  closes the connections that carried it the same way, idle keep-alive ones too, while the
  running process's placeholder resolves the new token on its next connection, with no
  restart: lane M7's quiet-moment refresh follows from it
  ([managed connectors](managed-connectors-and-skills.md#m7-as-built), MC-57). Since the
  owner's decision of 2026-12-15, lane M7's registrar refreshes an `oauth` server's token
  itself and pushes it with `provider update` onto a credential with `stable_placeholder:
  true`, which OpenShell documents as keeping one placeholder across value-only updates for
  an external updater. Lab F22 (0.1.12, VM driver, 2026-12-15) found that it does: one
  placeholder in every process across updates, a running process's next connections
  carrying the new value from the sandbox's apply, with no restart and no attach again;
  the connections that carried the old value close at the apply, as here, and `provider
  update --wait` returns just after it; an update of one key leaves a provider's other keys
  and their connections alone. An ordinary credential's running process keeps its old
  value, and its connections that carry a superseded value close at every later change of
  any provider in the sandbox, so the owner's attach again after an update of a static
  credential stays right.* Rotation
  is not revocation inside OpenShell: a
  credential that must stop working is revoked upstream, or every sandbox it is attached to
  is replaced. `down` on a host and
  `request stop --delete` in Kubernetes delete every connector sandbox by identity and unbind
  it (CS-25); replacing the runtime leaves the connectors alone.
  In Kubernetes the recovery is the manager's own, per project: the worker, control or the
  gateway being away is no attempt, nor does the time a replacement holds the project count
  toward the minute of running that begins the count anew, and a teardown, `request
  replace-connector` and new inputs begin it anew. A deletion the gateway does not confirm is
  tried again with backoff for `DELETE_BOUND` (30 minutes), its claim held meanwhile, then
  kept, shown in status with what to do, and tried again by the next adopt, `request
  replace-connector` or `request stop --delete`; an unbind the worker could not make is
  journaled and tried at every poll. A look that finds nothing can be decided for the
  connector now (its project has no policy revision in force yet, the worker's answer
  cannot be used, the gateway or control is away) spends no attempt, is backed off as an
  attempt would be, and is said once for each new reason. While the worker does not answer
  the manager's calls for a project, refuses them or answers what cannot be used, the
  manager notes it (`connector_waiting`, with the project and why), as it notes the
  runtime's own conditions, so that the alert on its notes fires once the wait has lasted
  its 10 minutes; a project with no policy revision yet waits unnoted. On a host the
  owner's poll and recovery say a reason once for each new one, and the owner writes
  what it waits for beside the recovery's journal (`waiting.json`, apart from the journal
  the runtime's recovery shares), so that `status`, in another process, says the
  connector waits, and for what (the worker or the gateway to answer, or a policy
  revision in force), rather than that it runs; a project with no revision in force at
  `up` waits for one the same way, and is never said to have a revision that does not
  compile. Status shows each project as
  running in its sandbox, or to be attached again under a control that restarted;
  recovering, its attempt of ten and why; given up and why; replaced at the operator's
  request, or why that stopped; waiting, and for what; waiting for an anchor claim or for
  an old sandbox's deletion; blocked and why; or with no connector, and why; and each
  sandbox of its kept after its deletion's bound.
## Cost and failure

- CS-32. **Resources.** In Kubernetes a connector sandbox is a workload Pod under Kata on the
  amd64 nodes and OpenShell's supervisor Pod ([two Pods per
  sandbox](../KUBERNETES.md#sandbox-isolation)). The workload requests 0.1 CPU, 256 MiB of
  memory and 256 MiB of ephemeral storage, limited to 1 CPU, 768 MiB and 512 MiB: its client
  reads at most 8 MiB of an answer (`MAX_ANSWER_BYTES`) for at most `CONNECTOR_CALLS` (8)
  requests at once, so at most 64 MiB of answers, which with their parsed and framed copies
  stays within the limit. With the [example
  RuntimeClass](../../examples/kubernetes/runtimeclass-kata.yaml)'s fixed overhead (0.25 CPU,
  130 MiB), a project costs about 0.35 CPU and 390 MiB of requests on the Kata nodes,
  besides the supervisor Pod OpenShell sizes, and its two anchor claims (CS-39) 128 MiB of
  storage, times their class's replicas. Measured on the cluster on 2026-11-29 (OpenShell
  0.1.10 under Kata): Kata's declared Pod overhead is that 250m CPU and 130 MiB; a sandbox
  went from create to Running in 7 to 28 s, the first image pull on a node being the slow
  end; at rest its agent container's process held 11 to 18 MiB and its supervisor Pod 13 to
  51 MiB. On a host a connector sandbox is a microVM of
  the VM driver's default size, since the VM driver applies no per-sandbox CPU or memory
  limit, as the worker's environments find ([threat model](../THREAT-MODEL.md), A4): a
  `--memory 768Mi` still gave a 2 GiB guest, and an idle sandbox cost about 300 MB of the
  host's memory (the local lab of 2026-11-28 on OpenShell 0.1.10 with the VM driver). The
  same 64 MiB bound holds its answers. The process runs the client alone.
  The middleware's share of response-stream threads per sandbox (`sandbox_streams`, [MCP
  traffic inspection](../POLICY-MIDDLEWARE.md#mcp-traffic-inspection)) becomes a share per
  project.
- CS-33. **Start time.** On a host the first sandbox of a fresh gateway was Ready in 22 s and
  each later one in 3.3 to 4.4 s (the local lab of 2026-11-28 on OpenShell 0.1.10 with the VM driver; earlier labs found 6 to 11 s, [lab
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
    A project whose registration is missing or cannot be read, as after a first start that
    failed before its token was registered, is one whose connector is down: its runs are
    offered its own servers, as the deployment's config names them for it (CS-23), which
    wait as above, and are listed once it connects (since the review of C4 and its
    re-check, 2026-11-28).
  - `mcp_tools` lists such a server again when it is called after the connector has
    connected, at most once a minute, where a listing that failed for another reason is
    listed again once a run (`orchestrator/tools.py:961-978`): a replacement or a restart
    costs a run no tools for longer than it lasts. Each server has its own once: one whose
    connector was down at the run's start, and that answered for it with a failure of its
    own once connected, still gets its own try.
  - A call waits within `CONNECTOR_WAIT`, then fails `connector_unavailable` with nothing
    sent. A call whose answer is lost after it was sent, because its connector's connection
    was lost (`connector_lost`), is sent once more, and once only, on the project's next
    connector when the trusted side, asked again then, classes its tool `read` for every call
    (reads are free, D95, and asking again can only repeat a read); any other lost answer is
    an unknown effect (`no_usable_answer`, or `connector_lost` for a call that is not a
    read), which the attempt stops to reconcile.
  - A connector call has begun only once the hub writes its request's frame
    (`Prepared.sending`), nothing awaited between the two: a Stop that meets it while it
    waits for its connector or a slot of it says it did not run (RS-11), and one that meets
    it after, a call held for approval included, says what it did is not known.
  - A call relayed through the hub that has nothing at its connector, whose request waits
    for the connector or a slot of it, or which, held for the user's answer, waits between
    its tries, owns no effect: its runtime's loss ends it at once (`Prepared.unsent`), as it
    ends a call at the job notices' gate, and no request of an attempt that closes goes out.
    The run ends interrupted, its call left open for the Resume to reconcile, and the
    toolbox's end of the wait clears its card: nothing asks the connector again, so a later
    answer makes no call, and nothing the lost runtime left holds control's runtime
    connection for the next runtime. A call in flight at its connector drains to its answer,
    as an effect does.
  - `load_tools` is unaffected. The no-connectors notice is only for a project that gets no
    server (CS-22), never for one whose connector is down.

## Assumptions, superseded requests and rollout

- CS-35. **Assumptions.** Control runs as one process (the bundle's control Deployment has
  one replica, `Recreate`, `launcher/kubernetes_bundle.py:818-819`), so the hub's relays live
  in its memory. A connector exits when its control connection drops, as the runtime does
  (`orchestrator/confinement/runtime.py:227-231`), so an orphaned process can hold no
  connection past its supersession. An orphan is real: a process an exec started outlives the
  stopped exec client (two loops ran on until killed, the local lab of 2026-11-28 on OpenShell 0.1.10 with the VM driver). Fencing keeps relays from it;
  it does not take back the credential values the process holds, which only upstream
  revocation or the sandbox's replacement does (CS-31), and what it can do with them is
  bounded by its project's fence and middleware (CS-17). The manager never writes a
  connector token to its volume, and the launcher writes a host's only beside control's
  settings, mode 600.
- CS-36. **OpenShell behaviours the design relies on, proven by the local lab of 2026-11-28 on OpenShell 0.1.10 with the VM driver** before C4, with
  made-up credentials: one provider attached to several sandboxes at once delivers its value
  in each, under one placeholder (CS-6); an update closes every attached sandbox's
  connections, a new process takes the new revision and a running one keeps the old (CS-31;
  *amended: on 0.1.12, lab F21 of 2026-12-15, only the connections that carried the updated
  credential, or a superseded value, close, and a static placeholder differs in each
  process*);
  a sandbox connects out to a host's listener only as its policy names it (CS-9); labels
  hold (CS-5). Kubernetes is not tested: lane C8 checks the same there.
- CS-37. **A superseded permission request.** When a held call's retry is refused naming
  another request than the one it waits on (a policy revision changed the request's key,
  CS-30), the call ends its wait on the old request and announces the new one (a `waiting`
  event, and for a delegated run its attributed request and its parent's notice,
  `orchestrator/delegation/requests.py:301-351`; its wait on the old ends first, as a wait
  that ends does), and the host has the worker withdraw the old
  (`POST /v1/permission-requests/{seq}/supersede`, naming the new request): the worker
  withdraws it, as a revoked grant's answers are withdrawn
  (`worker/permissions.py:210-238`), only when both are unanswered MCP requests of the
  client's project with the same caller, server, method, tool and arguments under different
  revisions, the new one recorded later. The card the chat shows is then always the request
  the call waits on. A withdrawal the worker refuses or cannot make is logged, and the call
  waits on the new request all the same. Until now a call waited on its first request's
  number however its retry was refused (`orchestrator/connectors.py:794-810`); the direct
  path keeps that until it retires (CS-38), since its runtime sandbox is replaced with its
  revision and its calls end with it.
- CS-38. **Rollout.** Control keeps `direct`, and the runtime its own client, exactly as now
  through lanes C2 to C6, for every project no connector serves; a `control.json` naming both
  `direct` and `connectors` is refused. On a host `up` deletes the recorded runtime sandbox
  and creates a new one (`launcher/orchestrator.py:301-323`), so the first `up` with
  connectors leaves no runtime with MCP egress. In Kubernetes the manager attaches to the
  recorded runtime sandbox, which keeps its MCP egress, providers and binding until it is
  replaced (`launcher/runtime_manager/manager.py:629-664`): `request replace` is an explicit
  step of C5's rollout (a new image revision forces one, `orchestrator/confinement/server.py:330`),
  and C5's tests show the old sandbox's binding removed. With connectors the workspace takes
  each project's services from control's status, and the direct path keeps `--mcp-project`,
  its one project, until it retires (CS-20).
  In Kubernetes the manager replaces, at its first start with `[connectors]`, a runtime
  sandbox the direct path made, one that holds providers, a project label or MCP endpoints as
  the gateway reports them, or the direct path's record of its tools: it says so in its log
  and status note, so the rollout needs no `request replace` of its own.
## The workspace claim in Kubernetes

- CS-39. *Amended by MC-28 ([managed connectors](managed-connectors-and-skills.md#m2-as-built),
  built): the claims are rendered by slot, `[connectors] max` pairs, and the manager gives
  each connector project a slot; what follows of a project's two claims is of its slot's.*
  **A connector sandbox gets no workspace claim of its own.** OpenShell 0.1.10's
  Kubernetes driver gives every sandbox a read-write-once workspace claim of the gateway's
  default size in its one class (`workspace_default_storage_size`, `workspace_storage_class`),
  which a retaining class leaves Released after each deletion, unless the sandbox's driver
  config mounts a volume at or under `/sandbox`: then it adds no claim and no workspace seed
  (OpenShell's `driver.rs` at v0.1.10, `sandbox_to_k8s_spec`'s `inject_workspace`). A
  connector needs no persistent workspace and is replaced at every new revision (CS-29), so
  every connector sandbox's driver config, made in one place
  (`runtime_manager.settings.connector_driver_config`), mounts one of its project's two
  ready-made **anchor claims** read-only at `/sandbox/.anchor`. The bundle renders both for
  each connector project in the sandbox namespace, small and read-write-once, in a configured
  class (by default the cluster's), labelled `openshell.ai/sandbox-attachable` and
  `openshell.ai/sandbox-attachable-workspace` for the instance's OpenShell workspace, which
  OpenShell's resource admission requires of a claim a driver config names
  (`resource_admission.rs`); the manager never creates or deletes them. A read-write-once
  claim a sandbox holds on one node cannot be attached on another (a `Multi-Attach error`),
  so a project's connectors mount the two in turn: each record's name says which claim its
  sandbox mounts, and a new sandbox mounts the one no record names. While both are named, by
  connectors draining or not yet deleted, a replacement waits for one's deletion, within its
  drain, the stop and deletion after it and a minute, and status says so; fenced first, it
  takes the inputs in force again once it has waited. Its predecessor is retired at the
  fence, so the replacement waits only for a claim that can free; with both claims named by
  sandboxes kept after their deletion's bound it stops at once, saying what frees them. One
  read-write-many claim for every connector would put Longhorn's share-manager Pod (84 MiB,
  with no limits and no fast failover) under every connector, so that its failure would stop
  them all; with two claims for each project a claim's failure stops that project's
  connector alone. The layout is one setting (`mode`), of which `pairs` is built. The site
  refuses `[connectors]` without the anchor, and the manager makes no connector sandbox
  without its project's claims, so none ever gets the gateway's claim. Without a workspace
  claim `/sandbox` is the image's, which OpenShell's sandbox user cannot write (the image's
  `/sandbox` is uid 1000's; OpenShell runs the sandbox as uid 10001), so a connector's
  settings, its token and control's CA go into `/tmp/connector`, mode 700, which the
  connector's policy lets it write (OpenShell's baseline `/tmp`); they are lost with its
  container and uploaded again at every attach, and nothing in the image depends on
  OpenShell's user. The cluster lab of 2026-11-29 showed it, with a sandbox made by hand: a
  driver config that mounts a labelled claim read-only at `/sandbox/.anchor` is admitted, and
  the Pod runs under Kata with no workspace claim, no `workspace-init` container and no
  `volumeClaimTemplates`; a write into the anchor fails as read-only, and an upload into
  `/sandbox/connector` fails where one into `/tmp/connector` works. With
  `[runtime_manager.volumes]` on, each look at the cluster flags any connector sandbox's own
  workspace claim (`workspace-<workspace>--ss-conn-<10 hex>`) as an error, so that an
  OpenShell that stops honouring the mount is noticed; without the section the manager makes
  no Kubernetes call, as before.
  The claims' names hash the bundle's namespace, the OpenShell workspace and the project
  together (`<name>-anchor-<10 hex>-a` and `-b`), so that two instances sharing a sandbox
  namespace never name the same claim, and two projects whose names would collide are
  refused; they are labelled with their project and the bundle's namespace, from 16Mi to
  1Gi, and of the workspace `[runtime_manager.volumes]` names, when it names one.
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
| Sandbox ownership, upload and exec | `launcher/runtime_owner.py:140-336` | With the `ss-conn-` name, and `/sandbox/connector` on a host or `/tmp/connector` in Kubernetes |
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
- [Kubernetes runtime bootstrap](kubernetes-runtime-bootstrap.md), in lane C5: KRB-1, the
  manager alone also owns the connector sandboxes; KRB-3, it acts only on its own records,
  `ss-conn-[0-9a-f]{10}` names too; the non-goal on MCP sandbox lifecycle keeps research
  sandboxes with the worker and gives connector sandboxes to the manager, created without an
  operator command while the runtime's record exists (CS-25); KRB-4, control's TCP 8445 from
  `network.runtimes`; KRB-7, the manager listener also serves `POST /connectors/credentials`,
  which never answers 409 (CS-10); KRB-12, a bootstrap creates the connectors after the
  runtime; KRB-15, `request stop --delete` deletes them too; KRB-17, an uncertain connector
  record blocks automatic action for its project.
- [MCP middleware prototype](mcp-middleware-prototype.md), "Where the client runs": in each
  project's connector sandbox, no longer in the agent runtime's.
- [Threat model](../THREAT-MODEL.md), T8 and the residual on providers, in lane C4: a
  compromised runtime holding an attempt of any project reaches that project's connectors and
  grants through the host's toolbox, and no other project's; providers are attached to
  connector sandboxes only.

## Acceptance fixtures

Scripted unless marked; fakes stand for OpenShell and the servers, the real policy middleware
decides where a fixture names it, and every token is synthetic.

| | Given | When | Then |
| --- | --- | --- | --- |
| F1 | Control with connectors for A and B; a runtime holding an attempt of A and one of B | Both call a connector tool, interleaved | A's relays arrive only on A's connector channel and B's only on B's; the middleware's records name A for A's calls and B for B's |
| F2 | A runtime channel, once control serves the runtime's projects through connectors | It sends `confirm_request`, `report_mcp_listing` (with an attempt, a relay or neither, `orchestrator/confinement/server.py:391-407`) or `publish_mcp_binary`, or opens `/connector` with its own token, with A's project or with B's | Each is refused (`denied`, or 404), and no connector receives anything |
| F3 | A relay of A's attempt in flight on A's channel | B's connector names it in `confirm_request`, `publish_mcp_binary` or `report_mcp_listing` | Each is refused; nothing is confirmed, kept or reported for A |
| F4 | A's connector token | A connector presents it with project B, another image revision, or servers not registered for A | The handshake is refused |
| F5 | Any relayed request | It is read on the connector's side | It carries a relay ID, never the attempt's capability or a project |
| F6 | A's connector with a call in flight | A's token is superseded while it is connected | A new call waits for the next connector and is sent on it; the reply in flight, and its callbacks, are taken on the old connection, which then closes; a call unanswered at `RELAY_SECONDS` is `no_usable_answer`; the old token is refused at a new connection, so an orphaned process holding it gets no relay |
| F7 | No connector of A connected | A run of A starts and calls a tool | The run waits once within `CONNECTOR_WAIT` (a fake clock); the index names A's servers `connector_unavailable`; the call is `connector_unavailable` and nothing is sent; once A's connector connects, `mcp_tools` lists them again |
| F8 | Projects A and B, B's policy not declaring server S2 | `up` with a fake OpenShell CLI | Two connector sandboxes, each labelled for its project, bound with the revision its fence names, its middleware config naming its project, attaching only the providers its endpoints bind; B's has no S2 endpoint; the runtime's sandbox has no MCP endpoint, middleware, provider, label or binding |
| F9 | F8's deployment, with connector processes over a fake proxy and the real middleware | A scripted run of A calls a tool | The request leaves A's connector sandbox: the `mcp-call` record names project A and A's sandbox, decided under A's revision, and B's proxy and middleware records see nothing; each sandbox attaches only the providers its endpoints bind. With a shared provider both hold one placeholder (CS-6), so no string tells them apart; with a provider of B's own, its placeholder is in no request of A's |
| F10 | A's connector bound to R1 | R2 is granted to A; later a classification revision of A is accepted | Within `FENCE_POLL` A's connector is fenced, then one bound to R2 is created, and A's waiting call goes out under R2; the classification change fences first too, and one that takes tools away while no successor can be made leaves A's calls no connector to go to; B's connector is untouched |
| F11 | A sandbox bound for project B, or bound with no project, whose compiled config names A | It sends an MCP request | The middleware refuses it as `config_invalid` |
| F12 | A `binding_only` client for A and B | It binds a connector with a revision other than A's in force, or with none, and reads C's fence inputs | The bind is `conflict`, or refused as invalid; C's read is refused; A's read answers A's revision with its file |
| F14 | A held call waiting on request N under revision R1 | A's revision becomes R2 and its retry is refused naming request M | The call's `waiting` event names M, N is withdrawn and listed no more, and the call goes out once M is approved |
| F15 | A confirmed `read` tool's call in flight | Its connector's connection is lost | The call is sent once more on the next connector; a call of a tool not classed `read` is `no_usable_answer` |
| F13 (`worker`, babbage) | Two projects against the owner's portal, the second's policy denying a tool the first allows | Each runs a call of that tool, and the runtime's sandbox tries the portal directly | The first's passes, the second's is refused by its own native rules; each card and approval shows in its own project; the runtime's attempt is refused by OpenShell |

## Delivery and tests

Each lane leaves the tree working, with its tests, the full suites run to the end, and the
docs it changes (MCP connectors, policy middleware, worker, the Kubernetes bundle, the
quickstart, the threat model's T8 row and provider residual, orchestrator confinement and the
runtime bootstrap, as each is built). Sizes are product code without tests: S under 300
lines, M 300 to 600, L 600 to 800.

| Lane | What | Files | Tests | Size |
| --- | --- | --- | --- | --- |
| C1 | Fence inputs per project | `policy/openshell.py` (`compile_connector`), `launcher/direct_mcp.py` (per-project servers, CS-22), `worker/app.py`, `worker/environments.py` (a connector's bind and its revision, `policy` in the fence inputs), `contracts/environments.py`, `contracts/classifications.py`, `contracts/worker.py` (protocol 28), `policy_middleware/evaluator.py` and `cli.py` (CS-5's check, `bind --project`) | F11, F12; two projects' compiled policies, each naming its own project and revision; a server one project's policy lacks left out of that one only; a connector's policy has no worker API, model gateway, package cache or runtime listener endpoint | S |
| C2 | Control's connector listener, the hub, relays by project, and the connector process | `orchestrator/confinement/connector.py`, `connector_hub.py` (new), `server.py`, `host.py`, `connector_calls.py`, `wire.py`, `transport.py` (protocol 13), `orchestrator/harness.py` (`McpAccess` per project) | F1 to F6, over the real transport and control service with fake connectors; the connector channel refuses every runtime capability; CS-13's project check with a mismatched or missing host context; callbacks after `mcp_release` or after the attempt ended; `publish_mcp_binary` outside a `tools/call`; a registration superseded while the connector is connected, and while an older one drains; a control restart with relays in flight; an orphaned process's reconnect with a superseded token; at most `CONNECTOR_CALLS` requests at once; a `control.json` with both `direct` and `connectors` refused, and one with `direct` alone working as now | L |
| C3 | Canaries, checks and status per project; the no-connectors reasons; the wait, the relisting, superseded requests and re-issued reads | `orchestrator/mcp_canaries.py`, `orchestrator/control/migrations.py` (`mcp_canaries.project`), `orchestrator/confinement/canaries.py`, `server.py` (`/mcp-check`, `/mcp-status`), `orchestrator/connectors.py`, `orchestrator/tools.py`, `orchestrator/harness.py`, `worker/app.py` and `worker/permissions.py` (`…/supersede`), `contracts/permission_requests.py` | F7, F14, F15; a canary per project and server, each through its connector; the migration; `not_configured` and `policy`; a supersession the worker refuses (another call, another project, an answered request) | M |
| C4 | The host launcher owns connector sandboxes; the runtime's sandbox loses its MCP egress | `launcher/connectors.py` (new), `launcher/orchestrator.py`, `launcher/runtime_owner.py` (name and directory), `launcher/config.py` (`projects`, `max_connectors`, CS-21, where they are first read), `launcher/cli.py`, `launcher/parts.py` | F8, F9, F10 with the fake CLI; the configuration's `projects`, `project` and the refusal with neither; the runtime's compiled policy has no connector-listener endpoint; every attach registers a new token first; after a provider update (`--refresh-provider`) every connector is attached again, and no update is made without one; recovery's bound; `down` deletes them; an upgrade from a one-project deployment; `test_up.py` end to end with two projects. The lab of CS-36 has run | M |
| C5 | The Kubernetes runtime manager owns connector sandboxes; site and bundle | `launcher/runtime_manager/connectors.py` (new), `manager.py`, `settings.py`, `control.py`, `orchestrator/confinement/credentials.py` and `server.py` (`/connectors/credentials`), `launcher/kubernetes_config.py`, `kubernetes_site.py`, `kubernetes_bundle.py` | Credentials per project (one project's issue never revokes another's; an issue while connected or draining answers, never 409; replay); the manager's reconcile, only while the runtime's record exists, blocked by an uncertain record; its attach after a control restart and its replacement, with the fake CLI; `request replace` removes the old runtime sandbox's binding; the init container creates the provider when the gateway lacks it and updates it only on `request refresh-provider`, then every connector is attached again; an upgrade from a one-project site; site and render: `connectors`, the clients' projects, port 8445 | L |
| C6 | The workspace's per-project views, after C5 | `workspace/mcp_services.py`, `workspace/mcp_metadata.py`, `workspace/cli.py`, `workspace/app.py`, `web/workspace` (Connectors page, Monitor) | Each project's own services and states; a check names its project and reaches that project's connector; vitest for the states | M |
| C7 | Retire the runtime's MCP client | `orchestrator/confinement/runtime.py`, `canaries.py` (`RuntimeSource`), `server.py` (`direct`), `launcher/orchestrator.py`, the manager's `runtime-mcp.json`, `orchestrator/harness.py` (`other_project`) | The runtime refuses `mcp_request` and `list_mcp_tools`; a `control.json` with `direct` is refused, naming `connectors` | S, mostly deletions |
| C8 | Labs | An ops brief: babbage with two projects against the owner's portal, then the cluster | F13; on the cluster, a connector's start time and memory under Kata | Lab |

While building, C2 took the hub's side of CS-34 (a request waits for its project's connector
within `CONNECTOR_WAIT`, and once a wait ran out, later ones fail at once until it connects)
and the reasons a project gets no connector (`not_configured`, `policy`) in control's
`ConnectorAccess`; C3 keeps the run's one wait before it lists, the index's
`connector_unavailable`, the reasons in the runs' records and events, and the relisting. In
C2 a call whose connection was lost (`connector_lost`) leaves its effect unknown, as
`no_usable_answer` does; C3 sends a confirmed read once more. C3 gave the direct path's
canary results no project (they list for its one project, as before), kept the
workspace's read of a server's newest result whoever's it is until C6, and made the
supersession of CS-37 a connector sandbox's only. The canaries' `ConnectorSource` is in
`connector_hub.py` rather than `canaries.py`, which the hub imports. A request that waited
for a slot of a connection superseded meanwhile goes to the project's next connector, and
one whose frame the closing socket refused was not sent (`connector_unavailable`).

C4 (`launcher/connectors.py`) runs each connector as an exec session the supervisor holds
(`connector-<project>`, not required, never restarted by the supervisor: its recovery is
the owner's), with `python -m sandbox_science.orchestrator.confinement.connector`, and its
settings and token under `/sandbox/connector`. A connector's recovery journal is its
project's (`connectors/<project>/infrastructure-recovery.json`), and each `up` starts its
ten-attempt bound anew. A replaced connector is stopped at most `RELAY_SECONDS` and a
minute after its successor runs. A fence read that fails is said and changes nothing; a
connector that never started is made again by its recovery, and by the poll only once for
each new set of fence inputs, so that the poll never exceeds the recovery's bound; a
policy binding a provider `[mcp_direct] providers` does not name is said, and the provider
is not attached. On a host a provider is updated only when the gateway lacks it or by `up
--refresh-provider`, before any connector sandbox is made, so every connector starts with
the new value and none needs attaching again. The runtime's sandbox is no longer bound, and
its unbind at deletion takes the worker's 404 as done. The workspace shows the first
connector project's services, and its check names that project, until C6. F9 and F10 run
the real connector process through the OpenShell CLI's stand-in, each with the placeholders
of its own sandbox's providers, behind a fake proxy in front of the real middleware.

The independent review of C1 to C3 led to these, built on top of C4: a request waiting for a
slot rereads the registration before it is sent, and has one `CONNECTOR_WAIT` for a
connector and a slot of it, the next connector's after a supersession included; a request is
said not sent only when the hub found no open, current connection before writing its frame,
and a write that fails after that is `connector_lost`, since the transport may have taken
the frame before a wait to drain failed; whether a connection was lost, or a request not
sent, is the hub's word alone (`CONNECTION` in the error's data), never a kind a connector
or a server names; a held call on the direct path keeps waiting on its first request, as
before (CS-38); a server that was unreached is no longer so once its connector answered for
it, whatever it said; the worker's check that both requests are unanswered and its
withdrawal are one step under the lock answers take, and an answer to a superseded request
names the one the call waits on; a listing finding its connector's slots all taken is
`connector_busy`, its wait for a slot outside its own bound; one check at a time per
project; a request for a server the connector does not serve is not sent, and a request
during control's stop fails at once; a connector's binary items are published and recorded
as the connector's (`connector-mcp`); and the connector process ends with one line, not a
traceback.

The review of C4 led to these, built on top of it. One project's unexpected error, in its
fence poll or its recovery, is caught and said for that project, and the others' polls and
recoveries go on; a worker answer cut short is the launcher's error, not a crash; an early
end of the watch over the connectors is said at once. A policy revision registers the next
token before it creates the new sandbox (CS-29). A project's uncertain record blocks that
project's connector alone (CS-25). A recovery that gave up says so in a closing line, and
`status` shows each project's connector: running in its sandbox, recovering (attempt n of
10) and why, blocked and why, not running, or none for a policy that leaves every server
out. A project whose registration is missing or unreadable is one whose connector is down
(CS-34), which replaces the review of C1 to C3's "connector unavailable" for it, and each
server has its own one more try, so a listing made once its connector came back is no longer
the try of a server its connector then answered for with a failure (CS-34). The middleware's
command line and the worker each decide on what they read and again in the store transaction
that records the ending (`EventStore.append_checked`), so two writers never both win a race:
the operator's newest answer still decides (D76), but an ending stored after the command
line read the store refuses its answer, and the worker's answers, refusals and supersessions
refuse a request answered already, whoever answered it. The connector listener bounds
connections that have not authenticated (CS-9). A classification that becomes readable later
changes the fence, and `stop` deletes the connector token the launcher kept. Until C6 the
workspace shows no connector project's canary and offers no availability check on connector
sandboxes: this branch merges to `main` only after C6 and the C8 lab pass on real OpenShell,
so the owner's instance does not get C4 before then.

The re-check of C4 led to these: the operator's answers keep D76, as above, rather than
ending a request for good; a running connector whose successor cannot be made is tried by
the poll once for each set of revisions, every further try being the recovery's, within its
bound (CS-29), where each try had restarted that bound by keeping the project busy; a
project not registered is offered its own servers (CS-34); `status` says a connector that
its recovery attached again runs, while the bound still counts the attempt until it has run
a minute; and every change of a connector's fence inputs, a classification revision
included, fences first, since any may narrow what it may do (CS-29).

In Kubernetes (built, off by default): control mints each connector project's token on the
manager's `POST /connectors/credentials`, journals each project's issues apart
(`connector-credentials.json`), keeps the token with its registration in the memory volume
beside the runtime's, and unregisters every project at its start. The runtime manager runs
each project's fence poll and recovery beside its serve loop, gated on the runtime's record
(with an ID, not rolled back) and on control and the gateway answering, and pauses them for a
teardown; each start of the manager begins each connector's bound anew and attaches every
recorded connector again (`connectors/<project>/current.json` keeps its fence and settings)
rather than making it anew. Beside connectors the runtime's sandbox is created with no
binding, provider or label, and its deletion still unbinds, so `request replace` removes the
binding a direct-path sandbox kept. `request refresh-provider` leaves `provider-refresh.json`
on the manager's volume, which the registering init container answers at the Pod's next
start. The site gives the manager's `binding_only` worker client every connector project, the
workspace the deployment's services and control's routes with its check token (CS-20), and
the app Pod TCP 8445 from `network.runtimes` alone (CS-9).

C1 to C3 had no production caller until C4 (working rule 1): they wait in stacked branches
and merge with it. C4 follows the lab of CS-36, which has run; C5 follows C4; C6 follows C5; C7 follows C4
and C5; C8's babbage part follows C4, and its cluster part C5.

## Open questions

Each is decided here as the safer option, to be confirmed:

1. **Every change of a connector's fence inputs fences first** (CS-29): calls wait up to
   `CONNECTOR_WAIT` while the new connector starts, and none goes out under superseded
   inputs; the alternative, creating first, keeps calls going under the old revision for the
   start time. Since the re-check of C4 this holds for classification revisions too, which
   may narrow; a change shown to only widen could create first.
2. **A connector follows the revision the worker binds runtime sandboxes to**, the store's
   project binding else the latest grant (`worker/environments.py:1398-1399`), as the runtime
   does now; research environments follow the project record's revision (`project revise`).
   The two agree when an operator grants and revises together; whether one source should
   decide both is open.
3. **Providers are shared by default** (CS-6): one placeholder in every connector sandbox,
   kept apart by the binding, which F9 checks; a project's own provider, with an upstream
   token of its own, is opt-in through its policy. Per-project providers holding one
   upstream value would add no separation and multiply the updates that disconnect every
   attached sandbox (CS-31).
4. **A provider is updated only on a real change** (CS-31), and every connector is attached
   again after it; the Kubernetes manager's init container stops updating it at each start
   (lane C5).
5. **Always on**: a connector sandbox per project runs while the deployment runs, so canaries
   and first calls need no start; starting one on demand and stopping it when idle would save
   its resources (CS-32) for a quiet project.
6. **Projects get connectors only by name** (CS-21): `[mcp_direct] project` keeps its one
   project, a configuration naming neither key keeps its one project or is refused with
   several, and `projects` lists the rest, so the owner names every project that should get
   connectors.
7. **The Kubernetes manager creates connectors without an operator command** while the
   runtime's record exists (CS-25), unlike the runtime's bootstrap, and **recovers them
   whatever `recover_infrastructure` says** (CS-31).
8. **The same image** as the runtime's (CS-3); a smaller image of the client alone would add
   a build, lock and license set.
9. **A listener of its own** for connectors (CS-9), so that the runtime's policy cannot reach
   it, beside the token; a route on the runtime's listener would save a port.
10. **At most 8 connector sandboxes by default** (`max_connectors`, CS-1), and the sizes of
    CS-32, until the cluster qualification measures them.
11. **Projects without a redeploy** (CS-27): the worker's clients and control's `projects`
    taken from the projects `project create` and `policy add --project` record, a lane of its
    own.
12. **A lost answer of a confirmed read is sent again once** (CS-34); any other lost answer
    stops the attempt for reconciliation, as now.
13. **The anchor claims' layout** (CS-39): two read-write-once claims for each connector
    project, used in turn, after the cluster lab of 2026-11-29, since a read-write-once claim
    cannot be attached on a second node and Longhorn serves a read-write-many one through a
    share-manager Pod every connector would depend on. It stays one setting (`mode`).

## Sources

[MCP connectors](../MCP-CONNECTORS.md), [policy middleware](../POLICY-MIDDLEWARE.md),
[orchestrator confinement](orchestrator-confinement.md), [Kubernetes runtime
bootstrap](kubernetes-runtime-bootstrap.md), [MCP middleware
prototype](mcp-middleware-prototype.md), [Kubernetes bundle](../KUBERNETES-BUNDLE.md),
[worker](../WORKER.md), [threat model](../THREAT-MODEL.md), [decisions](../DECISIONS.md)
(D94, D95, D98, D99, D103), and the code at `3ce927c8` as referenced.
