# Orchestrator confinement transport

Status: Implementation contract for RC-27 to RC-29. The normal launcher uses this
boundary. The [2026-10-17 qualification](../../.agents/docs/agent-reports/openshell-qualification-2026-10-17.md)
verified actual VM replacement and explicit parent/child Resume on the recorded
revision, with synthetic model responses; its scope and limits remain explicit.

The agent-facing runtime runs in a dedicated OpenShell sandbox. It owns root and
child scheduling, prompt assembly, model adapters, model response parsing and the
model/tool loop. A trusted host control service owns durable state and validates
state/tool capabilities. The workspace remains independently placeable. Worker
execution and OpenShell lifecycle authority remain outside the agent runtime.
Moving only model HTTP requests into a sandbox does not meet this contract.

## Authority and storage

The host control service owns the existing control database, its transaction
boundaries and repository event subscribers. Its API offers named capabilities,
never SQL statements, SQL fragments, arbitrary method names, host paths or file
handles. Scope is bound to authentication, then checked against every requested
project, session, attempt and child relationship. Runtime capabilities cannot
perform workspace USER writes, grant policies or change configuration.

An attempt capability names a durable attempt, its scope and a fencing generation.
Every mutating request checks the current generation in the same transaction as
its effect. A replaced runtime's token cannot reacquire its old generation.
Idempotency identities and canonical request digests are recorded before effects;
a retry returns the recorded outcome or an explicit pending/unknown status.

The service retains run inputs, attempt/tree ownership, archive entries, tool
intents/results, fold checkpoints, exact evidence references and delivery cursors.
Success acknowledgements follow durable commits. The runtime's writable filesystem
holds only replaceable scratch/configuration. No host state directory is mounted.

Disconnect cleanup fences new attempt capabilities and drains each admitted call
before releasing its publishers and stores. A parent waiting on its children first
closes their owning delegation lease, so that draining does not form a lock cycle.
An in-progress child admission must settle before that lease closes. The connection
remains occupied throughout this drain; a replacement deadline can expire while a
long worker call is still settling, and replacement can be retried afterward.
A call that only waits, for an agent message (`wait_agent_message`), a job (`wait_jobs`)
or the user's answer (`ask_user`), is interrupted at cleanup, as the runtime's loop leaves
its hooks' leases or a disconnect begins it, without consuming messages, as are a call
still waiting at the job notices' gate, the job notices' own wait for their notices at a
point or a closing, and a wait for children (`wait_delegations`, or the delegations'
closing or finishing), which owns none of them: their delegation lease does, and its exit
then stops them. None holds cleanup until it ends. A job's files a wait was recording are
the artifact publisher's own work, which finishes, and a watcher's call keeps its
reservation.
Effectful operations still drain. Every entered hook lease
is closed even when another lease's exit fails, and repeated cancellation joins
the same cleanup instead of abandoning its handlers or resources.

A Stop, the user's or a parent's for its child, ends a confined run as it ends a local
one: through the run's own end, its record saved ([run service](run-service.md), RS-11).
The host abandons the request the runtime's loop waits on, as a local loop abandons what
it awaits: a tool call, whatever it does, a fold's work before a model call or after a
context error, such as its wait at the wall for a fold still running, which the fold
lifecycle's lease exit then settles as a local run's does, or a hook's work at a safe
point, a gate, a halt, a closing or its finishing; such a request that crosses the Stop on
its way, sent before the runtime heard of it, ends as it comes, unanswered until the
Stop's `cancel` ends the loop, so that no command starts after a Stop, and so does the
intent of a main or delegated model call that crosses it, so that no paid call starts
either. A call the Stop cut off ran only where it reached the host's toolbox; one whose
intent was saved but whose request never reached it, or ended as it came, did not run, and
its result says so. What a call started goes on (a job, a command the worker runs to its
end), and the host's bookkeeping of what the loop committed (its archive, leases and
intents) always finishes. The host then asks the runtime to
stop the loop (an explicit `cancel`), and the runtime's reply to `run`, the loop's state
as it stopped, ends the run as any other reply does; a reply the runtime gave before the
Stop stands. The host waits as long as the runtime says it is ending the loop (the
`cancel`'s patience) and then at most 60 s for that reply. A Stop the runtime cannot
answer, its connection closed or silent past that patience, or answers with a state the
host refuses, as one that missed a message the host committed as the Stop came, ends the
run as the host keeps it, with every message it committed, and the record says why
(`summaries.ended_on_control`); a Stop before the loop's first state leaves no record. So
does a Stop that comes as an attempt whose connection closed under it drains what the
host holds of it, such as a command: the Stop abandons what drains.

`/health` reports `runtime_connected=false` as soon as transport teardown starts.
Its separate `runtime_draining=true` retains the exclusive owner until handlers,
attempts and services have finished cleanup. Replacement waits for both flags to
clear, and a second connection is refused while either ownership phase is active.

## Capability operations

The policy compiler accepts an optional `orchestrator.state_service` endpoint and
applies the same service restrictions and endpoint uniqueness checks as the worker,
model and MCP endpoints. Adding it alone does not confine the normal launcher.

The transport has a version independent of the worker protocol. Requests and
responses use strict typed JSON, bounded bodies and explicit error kinds. A
handshake checks protocol, control schema, image revision and configured scope.
Readiness fails closed on incompatible or unavailable dependencies.

**Connector sandboxes (proposed 2026-11-28, not decided):** the [connector
sandboxes](connector-sandboxes.md) design moves `mcp_request` and `list_mcp_tools` from the
runtime to a connector sandbox of each project, and `confirm_request`, `publish_mcp_binary`
and `report_mcp_listing` to that sandbox's channel, each naming a relay; the runtime then
holds no MCP placeholder. It is built on a host (the launcher, lane C4), and in Kubernetes,
where the runtime manager owns connector sandboxes with `[connectors]`, off by default;
without it, the catalog below describes a Kubernetes deployment's behavior.

The operation catalog is explicit:

- Claim a queued root or an explicitly requested Resume; inspect scoped queue
  entries; renew/release its fenced ownership. A service restart alone creates no
  Resume request.
- Prepare an admitted attempt's context, pinned inputs, prompt sections, tool
  schemas, skills metadata and bounded initial view.
- Fetch bounded notices and state views; evaluate trusted limits and effect gates;
  record delivered notice IDs only after the corresponding model call is saved.
- Append a typed user/assistant/tool/notice event and its exact archive identity;
  start a tool intent with its operation identity; retrieve a bounded prior result.
- Execute one offered tool under the attempt's authority; report pending/unknown
  effects rather than repeat them. Research code always goes to the worker.
- Read/fold a bounded conversation view and commit a checkpoint against its source
  revision. Folding cannot confer authority or modify pinned user constraints.
- Admit a child against its durable parent, role, grants and Stop state; enumerate
  unfinished children; receive and acknowledge each terminal child outcome. The
  runtime schedules child loops, while the service validates their admission.
- Confirm whether one MCP permission request is a refused call's, for the attempt's
  project, which the host binds: yes or no from the policy middleware's records through
  the worker (`confirm_request`, D98), never the request's record.
- In the other direction, make one MCP request of the attempt's connectors on the direct
  path (`mcp_request`, host to runtime, D98, `[mcp_direct]`): a `tools/list`, or a
  `tools/call` the host's toolbox admitted, with the attempt, session, run and the model's
  call ID. The runtime's direct client makes it from its sandbox, through OpenShell's
  native rules and the policy middleware, and answers the result (binary items replaced by
  the host's notes) or the failure; the host takes a held call's failure only for a
  request it confirmed for that very call (its server, method, tool and parameters'
  digest), and a lost answer to a call is an unknown effect.
- Keep one binary item of a direct-path connector call's result as an artifact revision
  of the attempt's run (`publish_mcp_binary`, runtime to host, D98): the model's call ID,
  media type, SHA-256 and bytes. The call must be the connector call whose `mcp_request`
  the host is relaying at that moment; the host takes its tool and server from its own
  index.
  At most 8 MiB decoded per item and per call and 100 items per call; a digest mismatch,
  a non-binary media type (other than `image/*`, `audio/*`, `application/*`) and any other
  call ID are refused. A retry of the same item answers the recorded reply; the kept items
  are recorded in the call's tool record with the source `runtime`, and published as the
  runtime's (`runtime-mcp:<tool>`). It is off unless the run's connector calls take the
  direct path (`Connectors.path`), and it runs outside the attempt's lock, which that
  call's `tool` holds while the runtime answers. The runtime's direct MCP client runs in its
  own sandbox; the host holds no MCP credential or placeholder.
- Report a complete listing the runtime's direct MCP client read (`report_mcp_listing`,
  runtime to host, D98): the server, each tool's name, digest and hint (at most 2,048) and
  the listing's digest. The client first removes the tools its server's compiled native
  rules deny, so the model never sees one. The host binds the project, session and run
  (the attempt's, also while it is being prepared and lists its connectors, or with no
  attempt the canaries' project) and admits only one of the attempt's connector servers,
  the direct path's while it is prepared, or the canaries' servers, then forwards it to the worker,
  which decides drift and records it; a report can start or keep a hold, never end one,
  and the worker takes at most 10 a minute per caller, project and server. A listing the
  host or worker refuses is not shown.
- In the other direction, list one MCP server's tools through the runtime's direct client
  for the control service's canaries (`list_mcp_tools`, host to runtime, D103): `tools/list`
  only, at most 32 pages within 15 s, answering the outcome (status, count, digest, error
  kind), never the tools and never a tool call. Like `model` and `embedding`, it asks the
  runtime for what only the runtime's sandbox can reach; it carries no attempt.
- Evaluate closing/finishing guards and atomically finalize the attempt with its
  archive/checkpoint references and delivery receipts.

There is no generic `invoke`, repository-name or Python-object deserialization
operation. Python exceptions, callbacks, live database transactions and model
objects do not cross the boundary. Long operations return durable identities and
support bounded status polling. Cancellation closes the runtime's active call;
the authoritative service continues to own already-admitted effects until their
outcome is reconciled. A Stop abandons the call the loop waits on, as a local loop
does (see above).

*Amended 2026-11-04 after the orchestrator audit; built 2026-11-04:* the host takes
the runtime's word only where it cannot know better. Of a run's summaries it takes
from the runtime's terminal receipt only those the runtime's loop writes and the host
does not (`RUNTIME_SUMMARIES`: the answers the output limit cut off, the empty answers
asked for again, the runaway guard, the model fallback, the loop's failure, a model's
refusal, the gateway's budget refusal and the working memory's limit), and at most
1 MiB of them as JSON: past that the receipt is refused before the run's record is
saved, since a record past what a run's preparation reads would stop every later run
of its session. Every other summary of a confined run is the host's. The loop's own
notices, which no hook hands out, are admitted only in their fixed framing, with no
IDs, and with the payload the loop gives each (`loop_notice_refusal`): the report
round's names a limit the loop takes one at (`turn_limit`, `runaway`, `context_limit`)
or one of the attempt's hooks gave the host as its last call, with at most 1,000
characters of detail; a request to continue a cut-off answer names a bounded
output-token count and the attempt's next continuation, of at most `CONTINUATIONS`,
which the host counts itself; an error-streak nudge names a tool, an error kind and
the streak's `STREAK` failed calls. Any other append of one is refused. The host
counts an attempt's model calls by the answers it committed, not by the turns the
runtime's loop state says: once the attempt has made its turn limit's calls and its
report round's answer is committed, a main or delegated `model_intent` is refused, and
its hooks never see fewer turns than those answers; the runtime's own count, a call
ahead while one is made, is kept for display. Still taken on the runtime's word: each
model call's usage and cost as it observes them (`model_observed` and the assistant
append), which the gateway's key and budget bound, and the outputs of the model calls
it makes for the host, the reviewer's, the watcher's and the folds'.

## Launcher and replacement

The launcher starts the worker and control service first. It compiles the sandbox
policy with only worker, scoped state-service and model gateway egress, the gateway's
limited to the routes the runtime calls ([policy](../POLICY.md)). With `[mcp_direct]` it
gives each project of `[mcp_direct] projects` a connector sandbox of its own, once
control runs and before the runtime's, with that project's `protocol: mcp` endpoints, the
policy middleware for their hosts and the providers they bind (D98, [connector
sandboxes](connector-sandboxes.md), lane C4); the runtime's sandbox gets no MCP endpoint,
middleware, provider, project label or binding, and no route to control's connector
listener. The Kubernetes runtime manager does the same with `[connectors]`, and without it
still gives the runtime's sandbox the direct path's endpoints and provider. The MCP proxy,
an alternative before,
retired on 2026-10-26.
It records a fresh sandbox name before create and its first observed immutable ID
before phase validation. An uncertain create retains its record; observed absence
without an identity is not deletion proof. Replacement waits for identity-checked,
confirmed deletion or explicit operator reconciliation.

Only the scoped control capability and the runtime's model credential enter the
sandbox. Worker and MCP credentials stay in trusted host handlers. Engine,
cluster, OpenShell/provider administration
credentials and management sockets never enter it. Software is read-only; scratch
is explicitly writable. Runtime executables use image paths. Math and figure
checking remain fixed trusted host capabilities using configured platform builds;
they do not evaluate research code or accept arbitrary executable paths over RPC.

The normal launcher has no host harness fallback. It publishes readiness only
after the runtime handshake and application readiness succeed. Startup failure,
transport loss or incompatible state leaves work visibly interrupted. Shutdown
stops admission, stores Stop intent where requested, drains/reconciles effects,
releases attempt/environment claims and tears down the runtime. Replacement alone
never deletes workload environments.

An explicit Resume fences prior attempt authority, reconciles the existing tree
and worker operations, then creates one replacement attempt. Two concurrent Resume
requests cannot create two owners. Lost kernel state is reported explicitly.

## Acceptance

Deterministic fixtures must cover malformed/oversized transport, cross-project and
cross-attempt requests, stale tokens, stale generations, repeated request IDs,
unknown effects, concurrent Resume, persisted Stop, cancelled startup and uncertain
create/delete. Tests must exercise production launcher wiring, not a parallel lab
entrypoint.

Disposable OpenShell validation must prove the normal launcher starts the actual
parent/child loops inside the runtime VM, no harness loop runs on the host, denied
egress and host paths stay denied, and startup failure has no host fallback. It
must delete and recreate the runtime VM, then explicitly Resume the original tree
while the independently running UI retains history, evidence and delivery cursors.
Worker operations must retain their original identities; lost kernels must be
reported. Validate confirmed teardown and absence of disposable processes/VMs.
Local fixtures and historical image labs do not establish this acceptance.

## Runtime prerequisites and evidence boundary

Build the orchestrator image from the same source revision as the host control
service. The launcher requires its full embedded revision and the runtime compares
that revision, control protocol, control schema and worker protocol before readiness.
Private control protocol 2 carries typed active-memory exhaustion so runtime loops
can drain their children before pausing. Protocol 1 peers are refused; deploy host
control and the orchestrator image together. The control store is now schema 68,
including durable artifact blob mappings and transfer reservations.
The deployed OpenShell must support the VM driver, image uploads, immutable sandbox
IDs, providerless create and REST WebSocket upgrades through compiled endpoint policy.
OpenShell v0.1.3 passed the recorded disposable normal-launcher qualification,
including the actual scoped control transport through compiled endpoint policy.
That report distinguishes verified runtime behavior from untested live integrations.

The configured model key must itself be scoped by the gateway to the intended model
aliases and budget, without administrative access. Runtime adapter allowlists constrain
normal callers, but cannot narrow the underlying authority of a raw credential in a
compromised VM. Engine/provider/cluster credentials stay with trusted lifecycle code.
The generated control token is scoped to configured projects; attempts derive their
session, work and epoch from opaque host capabilities, never request-supplied context.

The VM asks for bounded eligible recovery branches and schedules each selected branch
through a typed admission request. The trusted coordinator owns dependency validation,
reconciliation and the session lease. It never selects and runs the next agent loop by
itself. A branch RPC has no arbitrary wall-clock lifetime; disconnect, explicit Stop
and the attempt's own limits govern termination. Paid gateway dispatch first commits
an intent, and an unobserved result remains unknown across replacement.

When only the agent runtime exits after startup, the normal launcher stays alive in
degraded status. Control, the GUI and the worker retain their process identities.
`sandbox-science replace-orchestrator --config ...` asks the identified owning
launcher to replace only its agent VM. A private bounded nonce request/receipt and
an advertised control capability prevent signalling an incompatible launcher. The
launcher confirms deletion of the original immutable sandbox ID, waits for the old
control connection to drain, rotates the runtime token/generation and admits a fresh
image handshake. Failure retains ownership and degraded status. Replacement creates
no research Resume request under the default manual policy.

`orchestrator.recover_infrastructure = true` enables autonomous recovery for an
unattended local deployment. The launcher restarts its owned worker, control and
workspace processes with bounded increasing delays and readiness checks. It
replaces a failed agent VM through the same immutable-identity reconciliation
used by explicit replacement, leaving research VMs running. Replacement attempts
are recorded before dispatch in a bounded private journal and stop after ten
consecutive failures; sixty healthy seconds reset the streak. Exhausted host
restart retries leave the remaining services and research VMs in degraded status
instead of tearing them down. A replacement left
pending by launcher loss is reported as unknown and is not automatically replayed.
A successful explicit `replace-orchestrator` reconciles the original VM and
clears that automatic replacement block.

The corresponding control policy admits interrupted work to the existing bounded
automatic tree Resume queue. It honors explicit Stop, fresh user messages, token
grants and cost admission. Worker computations are looked up by their original
operation IDs; mailbox/job/child observation waits produce an explicit interrupted
observation receipt. Unsupported uncertain effects remain blocked. Recovery does
not promise arbitrary interpreter-memory reconstruction or automatically repeat
an MCP mutation. Retry decisions survive service restarts and stop after three
attempts without recorded progress.
The drain wait uses the configured launcher `stop_timeout` (30 seconds by
default). A known refusal because the old connection has not settled may be
retried after that connection actually disconnects; admitted tool effects retain
their original identities throughout. Do not interpret a replacement refusal as
permission to redispatch an operation.

Confined paid model and embedding responses have a 6 MiB body ceiling, including auxiliary calls.
This keeps native base64 plus decoded message fields within the 24 MiB transport
frame ceiling. A larger response is explicitly refused; its pre-dispatch intent
remains unknown and blocks claiming the work complete or silently charging zero.
The 8 MiB active-view ceiling independently accounts for decoded and native data.
The launcher never widens these limits. The model client can retry a transient
gateway response within one bounded logical call; the launcher does not replay
an interrupted call when reconnecting.

Runtime disconnection closes the trusted service's admitted tasks through the same
owned cleanup as local service shutdown. It finishes receipt reconciliation and
holds unconsumed original chat input before admitting a replacement connection. An
attempt whose connection closed under it is interrupted once what the host holds of it
drained, and a root's own task ends its run, `interrupted`, its input held, whatever the
service's looks let go of meanwhile; a connection lost rather than closed by control's
drain is recorded as the loss of each run the service ends then and of each root its own
task ended as the connection closed, interrupted or a Resume its branches left
unfinished, for automatic recovery (D100). Only the control service tells the two apart:
its drain closes the channel too.
Queue admission independently reconciles committed message and annotation receipts;
a consumed input cannot start another root if its transient lease has disappeared.
Unconsumed annotation offers remain associated with their unfinished durable work,
so explicit Resume can continue them while a new user request may start separate work.

Private control protocol 3 additionally carries attempt-pinned requested model profiles
for role-specific reasoning effort. Private control protocol 4 carries a hook's turn
limit (`turn_limit`, asked only of a hook that sets one): a child's runtime loop runs to
its `turn_ceiling`, not to its soft turn cap, and the host holds the runtime's loop state
to the limit the hook last gave, so a runtime cannot raise its own. Private control
protocol 5 adds a `progress` frame: while either side handles a request, it tells the
peer every 30 s that it is still working on it. A request whose handler may wait on work
of unbounded length is made with patience instead of a timeout: it waits for as long as
those frames keep coming, and its outcome is unknown only after 300 s without one, as
when the connection dies without closing. Private control protocol 6 adds the
runtime's model adapters to its handshake (`Hello.apis`): the runtime, which alone reaches
the model gateway, chooses the adapter of each of its aliases the deployment names none
for from the gateway's model information before it connects, and control adopts that
choice before any caller's profile is read ([context management](context-management.md),
CM-41). A model call's adapter is the one its attempt pinned, so a runtime builds the
adapter the request's profile names. Private control protocol 7 carries a model's
refusals (CM-42a): a turn its fallback answered keeps the declined call (`refused`), and a
declined call comes back as a `refused` error with each declined call, which control
raises as the same refusal. Private control protocol 8 carries a held answer
(consistency review, CR-48): the runtime asks a hook that may keep a closing answer from
the user whether it does now (`holds_answers`), when its lease is entered and after each
closing, and the loop's state carries whether the answer is kept (`withheld`), which the
host's run events honour, and the answer a hook held for its round (`held_answer`).
Private control protocol 9 carries whether that answer is still kept from the user
(`holding`), until the round's own answer stands, and asks a hook that may hold answers
whether it does before each turn while one is kept, as `hold`'s limit can pass between
closings. Private control protocol 11 names, for each hook, the methods its class has of
its own (`asks`): the runtime asks the host only for those, and takes the default of
the others, which does nothing (no notices, no halt, no offer to go on, an accepted
closing), without a round trip; a hook given without `asks` is asked for all of them,
and a runtime that asks for one all the same is answered as any other, so the list
changes no check the host makes on what it is asked. The protocol also carries an answer
the session plan carries the run past (plans and delegation, PD-4): before the closing
of an answer with no tool call, the runtime asks a hook whose `asks` names `goes_on`
for its offer of the notices that take the run on to its next turn instead (`goes_on`),
which the host keeps without admitting; once the runtime's loop finds room and no limit
due, it asks the host to commit (`went_on`, named in `asks` with `goes_on`), and the
host's hook decides, recording the plan state's continuation, and only then are the kept
notices admitted. Both refuse unless the last committed message is an answer with no
tool call. The loop's state carries that answer (`carried`), which is the run's answer
if the run ends before another stands. The plan's state, and the record that its state
had its continuation, stay in control. Older control/runtime peers are refused.

Private control protocol 12 sends what a model call's preparation needs once per
attempt, not once per call. The loop's state carries the system message only in the
attempt's first state (`log_init`), from which the host keeps it, and in its last, the
run's reply, so that an attempt whose first request failed before the host kept it still
ends with its transcript. A fold's reply
carries the view the fold rebuilt only when it differs from the one the host sent last
(`FoldReply.kept`). A model intent's capture carries each part's text once: a later
intent names a part that an earlier admitted intent of the attempt carried whole by
its SHA-256 alone (`CapturedPart.sha256`), and the host stores the same part rows,
pointing at the body it already holds ([context inspector](context-inspector.md)).
The host returns an appended answer in the form the next requests send it
(`AssistantMessage.replay`), without what the gateway's answer repeats of the
request, such as the Responses API's instructions and tools; the archive keeps the
answer whole. The runtime keeps its view as it is sent: each message of its scratch
history is read once, with those added since, in reads of at most 64 messages, and
replayed once, and the messages from the view's start on stay in memory with their
capture parts, so a call prepares only what was added since the last. What the model is
sent is the same as before, byte for byte, but for job notices whose making outlasts a
tool result's wait for them, which reach it on a later request
([background jobs](../BACKGROUND-JOBS.md#notices-and-persistence)).

Private control protocol 13 adds a second kind of peer, each project's connector sandbox
([connector sandboxes](connector-sandboxes.md), CS-9 to CS-14), on a listener of its own
whose one route is `/connector`: a connection names its project and presents that
project's registered token, and its `handshake` (`ConnectorHello`) names the project,
control's image revision and the servers registered for it. Control sends a connector
`mcp_request`, `list_mcp_tools`, and `mcp_release` when an attempt's relay ends; a
connector sends `confirm_request`, `report_mcp_listing` and `publish_mcp_binary`, each
naming a relay (`relay-` and 48 hex digits) the hub gave an attempt on that very
connection, and taken only while a request of that relay is in flight there, or a
listing report naming none, bound to the connection's project. A connector's channel
refuses every other capability, and a control service with connectors (`control.json`'s
`connectors`, never with `direct`) refuses those three on the runtime's channel,
whatever they name. An identifier an attempt-scoped request names is the runtime's
`cap-` capability or a connector's `relay-`, and each channel finds only its own.

Private control protocol 14 carries, in a failed `mcp_request`'s answer
(`McpFailure.scopes`), the scopes a server's `403 insufficient_scope` challenge asked,
beside the failure's new kinds `insufficient_scope` and `unauthorized` (a 401), which
control's hub records on a managed `oauth` server's connection
([managed connectors](managed-connectors-and-skills.md#m7-as-built), MC-58); the
server's word, which grants nothing.

How long each request may wait:

| Request | Direction | Limit |
| --- | --- | --- |
| A hook's calls (`hook_enter`, `hook_exit`, `notices`, `turn_limit`, `last_call`, `report_notices`, `consumption`, `model_returned`, `holds_answers`, `gate`, `observe_tool`, `goes_on`, `went_on`, `closing`, `accept`, `finishing`), `tool`, `fold_before`, `fold_overflow` | runtime to host | patience: a parent's `finishing` and lease exit wait for its children, a tool may run or wait for hours, a gate or call may be held for the user |
| `halt` | runtime to host | 2,400 s: a check-in's 1,800 s wait for its parent, then the automatic decision ([adaptive resources](adaptive-research-resources.md#check-ins)) |
| `model` | host to runtime | patience: the runtime's client retries a slow gateway, 600 s a try |
| `cancel` | host to runtime | patience: the cancelled loop exits its hooks' leases |
| `run`, `resume_branch`, `list_mcp_tools` | either | none: they last as long as the run, and end with the connection; after a Stop, `run`'s reply at most 60 s after the runtime answered its `cancel` |
| `mcp_request` | host to runtime, or to a project's connector | 1,800 s: a call's own 330 s bound and its binary results |
| `mcp_release` | host to a connector | 5 s, and the attempt's end does not wait for it |
| `embedding` | host to runtime | 120 s; a failure is an embedding error, not a failed run |
| `log_init`, `log_tool`, `log_append`, `tool_done`, `model_intent`, `model_observed`, `confirm_request`, `handshake`, `queue`, `admit`, `resume_next`, `publish_mcp_binary`, `report_mcp_listing` | either | 30 to 300 s: bounded store writes, reads and checks |

Unexpected capability failures retain a local diagnostic with capability name, exception
class and stack locations, never request payloads, exception text or local variables.
Prepared host callbacks restore both captured ownership and model-profile context.

### Verified cluster callback

The control command remains `sandbox-science-control --settings control.json`.
`listen` defaults to `127.0.0.1:8202`; any non-loopback IP bind requires an explicit
`tls` object with `certificate` and `private_key` file paths. IPv6 bind addresses
are bracketed. The key must be a private regular file, as capability tokens are;
projected Kubernetes Secret files must be copied into private regular mode-600
files before use. A missing or unusable TLS identity prevents startup.

The separate runtime command remains
`sandbox-science-agent-runtime --settings runtime.json`. Its `control_url` accepts
an explicit HTTPS `/control` endpoint; `control_ca_file` optionally adds a private
CA to system trust. Certificate and hostname verification are always enabled,
redirects are refused before following them, and userinfo, query strings, fragments
and other paths are invalid. Existing HTTP callbacks for the local OpenShell path
remain supported. A CA file cannot be paired with HTTP. These are trusted
deployment settings, unavailable to agent tools. TLS does not replace runtime
capability, protocol, image, generation or exclusive-connection checks.

`GET /live` reports process availability. `GET /ready` reports whether the service
accepts admission (200, or 503 during shutdown), independently of runtime presence.
`GET /health` retains `ready`, `protocol`, `runtime_connected` and
`runtime_draining`, and adds `process_alive`, `service_ready`, `draining` and
`runtime_ready` (a connected runtime whose image/worker handshake succeeded).
These passive probes create no stores, sandboxes, model calls or recovery intent.
Readiness must not depend on runtime connection: the runtime needs the Service
before connecting. Probes expose no project, credential or prompt data.

On the cluster, control issues runtime credentials itself
([runtime bootstrap](kubernetes-runtime-bootstrap.md#credential-handoff-control-is-the-authority),
KRB-6 and KRB-7). This is off unless `control.json` names
`manager_token_sha256_file`: a private file holding the lowercase SHA-256 hex of the
runtime manager's bearer token, reread per request. It then requires
`generation_file`, and control opens a second listener at `manager_listen` (default
`127.0.0.1:8444`; non-loopback requires `tls`, whose certificate it shares) serving
only `GET /health` and `POST /runtime/credentials`; the runtime listener does not
serve the latter. `/health` on both listeners gains `control_instance`, a random value
per process. At startup control writes a fresh unissued token to
`runtime_token_file` (a memory volume) and marks the last issue superseded, which
revokes any runtime. The issue journal `runtime-credentials.json` in `state_dir`
keeps each request ID, state, generation and token digest, never a token.

The request is `{"request": "<32 lowercase hex>"}` with the manager's bearer token,
at most 1 KiB. A wrong or missing token answers 404. Replaying the latest issued
request answers 200 with the same `{"generation", "token"}` while both files still
hold them. An older or superseded request answers 410 `superseded`. A new request
(or a retry of the latest unissued one) first replaces the token, then answers 409
`occupied` while a runtime is connected or draining; otherwise control mints a
`runtime-<24hex>` generation never journaled before and a 32-byte hex token, writes
the generation file, the token file and then the journal, and answers 200. A
malformed body answers 400 (413 if too large) `invalid_request`, and shutdown 503
`unavailable`.

SIGTERM stops admission and closes the active WebSocket while owned admitted
effects and service cleanup drain. Successful retained effects keep their original
identities; socket shutdown does not stop research sandboxes, submit a replacement
operation or create Resume intent. The deployment must allow sufficient termination
grace for receipt cleanup; a forced process kill still follows durable interruption
and explicit recovery semantics, not an exactly-once process-memory guarantee.
