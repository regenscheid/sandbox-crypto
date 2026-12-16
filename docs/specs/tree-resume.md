# Research-tree Resume

Implementation contract for RC-1 through RC-13 and RC-F16, amended by D100. A bounded
control-service scheduler queues the same durable Resume request after a transient
failure; a process restart alone still waits for the user's one Resume (or opt-in
infrastructure recovery), and so does a model service that cannot be reached (the owner's
decision of 2026-12-15). This document describes the implementation target, not
completed runtime acceptance.

## Identity and ownership

A work item's identity is its original run name. A continuation has a new run name,
linked to that work and its predecessor. Root/parent work, role, original inputs and
stable child-kernel scope never change. An attempt's archive and outcome are immutable.
New roots and children register before agent/model effects; child admission records
its recovery blueprint before scheduling its coroutine.

Queued parent/child messages follow the same immutable work identity across Resume.
Their original delegation address and sender remain unchanged for audit. A prepared
parent continuation can receive a child report before its own model loop starts;
new assignments never inherit an interrupted child's mailbox. Delivery status
recognizes the actual resumed attempt, and saved acknowledgment prevents another
attempt from receiving that message again.

The root owns a monotonically increasing tree epoch. One session lease admits a tree
owner; an explicit Resume atomically claims its durable request and advances the
epoch before any branch is dispatched. Every attempt carries the epoch. Trusted
state writes check it inside their transaction. The trusted control service installs
the epoch at the worker, and worker effect admission rejects older epochs. Already
admitted effects remain obligations to reconcile. An old runtime cannot mint a new
epoch or capability. Legacy unowned calls are refused once a session is fenced.

Claiming Resume atomically queues held, unconsumed chat offered to unfinished work
in the selected tree. This survives interruption immediately after the operator's
durable request, before a coordinator exists. Other trees, terminal branches and
canonical consumed receipts are excluded. The workspace does not globally unhold
chat for a tree Resume; legacy sessions without durable work retain that fallback.
Nothing else queues that input, and a new message queues no held input at all, so a
run already working is never offered it (RS-11, RS-12; the owner, 2026-12-15). The same
holds for a work request a run of the tree was offered (RS-6b): its tree's Resume offers
it to the continuation, and nothing else does. Each held message, and each held work
request, says what sends it again (`release`, `continuity/holds.py`; the coordinator's
design, which the owner can reverse):

- `tree_resume`: its work is unfinished, the session's Resume continues its tree next,
  and no Resume of that tree was refused for good. That Resume sends it, and the user's
  Send again and Discard refuse it, so that it is not answered twice.
- `stops_research`: its work is unfinished, but the session's Resume would not continue it
  now: that Resume continues a newer unfinished tree first, or a Resume was refused for
  good for the tree's root or for the work the item was offered to; a delegated child
  refused for good does not count, since the Resume still claims the tree and continues
  its root. A Resume is refused for good, and the work it was refused for marked so (its
  reason begins `unresumable:`), exactly when the next would be refused the same way: the
  tree's recovery blueprint is not found; the saved attempt names no model alias, or
  another than the session's now, or its legacy adapter history is ambiguous; or an
  effect of it that no adapter reconciles (a call of a tool that needs explicit
  reconciliation, an operation the worker does not know or lost, or a question,
  delegation or resource decision with no durable record). A Resume that a process loss
  interrupted, that the model service's outage stopped, that a store error ended (a
  blueprint the store was too busy or absent to read among them), or that only automatic
  recovery may not start (a changed policy) is not refused for good: the tree keeps its
  Resume. The user's Send again or Discard of such an item stops that research first, in
  the same write, as the user's Stop stops a tree, so that no later Resume asks the item
  again. It stops it for every item held for that research (each says which root,
  `root`), and the chat names them beside the item: they then wait for the user too.
- `send_again`: its work stopped, as a Stop leaves it, or no research work was offered
  it. The user's Send again or Discard; the session's Resume also sends these once no
  unfinished tree waits for one.

Send again queues the message once more, as fresh input the run reads as the user's own
words (not the redelivery notice, which is for resumed work); Discard refuses it
(`discarded`). A work request sent again waits for a run, and starts one, as a new request
does; a discarded one is offered to no run again, and no run answers it in its thread,
which marks it discarded (`hold`). A held one is marked held there, and no run answers
it but one it is offered to again. A message or request a response consumed is delivered
by reconciliation, and by the chat's listing as it reads it, never sent again: Send again
and Discard refuse it.

Nothing settles input a live run may still answer (the coordinator's design). A work
request is held only once the attempt it was offered to has ended: its outcome is
saved, or no run of its tree holds the session's lease, whatever state its work was left
in (`continuity/holds.py`, `ended`, `live`). While a run of its research holds that
lease, a fresh run, a Resume's continuation or a run that waits for its delegated child,
the request is not held, and the chat lists nothing for it. A lease counts until its
holder lets it go, another run takes it over, or the run service's heartbeat comes a
lease after its last renewal, as the service's reaper compares them. The reader's clock
ends a lease only `stale_after` its last renewal (ten minutes, or five leases), far
beyond any skew, so that a workspace whose clock runs ahead or behind cannot see live
research as dead, and a lease a run left when it died with the service does not hold
its research for ever while no service runs; the refusal then says so. Send
again and Discard refuse an item whose research holds the session's lease, as a stopped
run does until it ends (409, `running`), saying where to stop that run, and never stop
research that holds it. A run started from the command line is not ended by the
session's Stop: it keeps its research live until it stops where it runs.

Work states are running, waiting, paused, blocked, completed and stopped. A failed or
limited attempt pauses work; a missing result blocks it. A completed parent has no
unfinished descendant or unconsumed child outcome. Stop records a subtree intent
before cancellation, and stays stopped across continuation attempts. Stopped children
are reported to their parent; Resume never restarts them implicitly.

## One action and recovery ordering

The existing session Resume action queues an idempotent durable request for the
latest unfinished root. A selected work API may narrow this to a subtree. No held
chat message is required. A new message requeues no held input (above).
The service gives Resume requests priority over ordinary admission in that session.
A durable response reports counts and paged branch states/reasons, including blocked
branches; it never calls an incomplete tree successfully resumed.

The control service also checks the current tree's paused root for transient
failures (D100, `continuity/transient.py`): network errors, gateway rate limits (429,
529), other gateway 5xx, gateway timeouts (504, 524), model
timeouts, streams without a final answer, worker loss mid-operation, bridge loss,
persistence errors, and a worker still busy observing an environment's kernels
(`worker_busy`). The worker observes one environment's kernels at a time and answers
another observation busy meanwhile, as when sibling continuations in one shared
environment start together; a continuation's kernel check asks again after a short,
growing wait (up to eight times, about 20 s in all), and only a busy answer that
outlasts that is a failure, classified `worker_busy`, not `worker_loss`. The loop saves the classification with a failed attempt
(`summaries.failure.transient`); a Resume branch ended by one is blocked with reason
`transient:<kind>: …`; the service records a bridge loss (`transient_failure`) when its
runtime connection ends while it is not draining. A legacy record with failure phase
`model` and no classification counts as transient. It queues one Resume only when at
least one unfinished branch has such a cause and every other unfinished branch is a
parent waiting on children, interrupted, or an approved turn/time/storage
continuation; anything else (a permanent failure, a budget, a block) is not retried.
The request and its decision (progress, streak, attempts, delay, cause) commit
together; another service sees them after restart. Waits grow 30, 30, 60, 120 … s up
to 900 s. Three attempts without progress (no new answer, tool evidence, completed
work or plan change), or ten within an hour, end the retries: the root is blocked
with `retries_exhausted: …` and an `auto_resume_stopped` record. The user's one Resume
still continues it. The scheduler defers to a newly queued user message so a
correction can be handled first. It does not create new work, reset grants,
re-dispatch a tool, or override the normal cost, policy and environment checks.
Pending worker operations are admitted only because Resume reconciles them by their
recorded identity first; a pending effect no adapter can reconcile (such as an MCP
mutation) stops automatic recovery. It leaves stopped/cancelled work and spent token
grants for explicit handling. The automatic request rechecks Stop, cancellation, a
newer root and fresh user messages atomically when claiming the session epoch; an
invalidated request becomes blocked without dispatch. Cancellation on any prior
attempt in the tree also prevents queuing it again. Each control-service pass reads
at most 100 candidate roots and rotates its cursor for later passes. Unknown model
charges remain visible but never prevent continuation.

**A model service that cannot be reached** (amended 2026-12-15 by the owner, after the
test cluster's model adapter was down and its one message was resumed automatically
again and again) is not transient: `model_unavailable` (`continuity/outage.py`). The
classifier reads only fixed statuses and texts, never model or tool output: the
gateway's 502 or 503; a gateway 5xx other than a timeout whose text says a connection to
its upstream could not be made (aiohttp's "Cannot connect to host", asyncio's "Connect
call failed", the system's "Connection refused", httpx's "All connection attempts
failed", which LiteLLM's error quotes); and the client's own "cannot reach the model
gateway" when it says the same of the gateway itself. A 502, a 503 and the client's
connect failure surface only through the model client's own retries of a few minutes,
and LiteLLM's 500 through its router's retries ("LiteLLM Retried: 2 times"); the client
does not retry a 500 itself, so that error stops the run within seconds. The
gateway itself down counts too: from the research's side the model service is
unreachable either way, and a later attempt fails the same way until it is back. A
connection dropped mid-call, a reset or a timeout stays transient (`network`,
`gateway_timeout`): the service was reached. The loop keeps what failed in the record
(`summaries.failure.model_unavailable`, the client's or gateway's message cut to 300
characters); the work is paused with reason `model_unavailable: <what failed>`, which
the scheduler neither scans nor retries; the run's `stopped` event carries `reason`
`model_unavailable` and that `detail`; and the input it was offered is held with reason
`model_unavailable`, once, by the run service at the run's end and by reconciliation
for a Resume branch's run (a held input's reason follows its work's latest failure). The
service's own failure backoff does not restart it either. The user's Resume sends the
held input again once the service is back. *The coordinator's design, which the owner
can reverse:* while the tree the session's Resume continues waits for it, and no Resume of
that tree was refused for good (`RunState.waits_for_model`), the service starts no run
for fresh input, messages and work requests alike, which would fail the same way and be
held for a tree of its own: the input waits, shown as waiting for the model service, and
that one Resume's continuation answers it with the held input, oldest first, each once.
The user may discard such a message meanwhile (`…/discard`). Stop ends the wait, and the
page offers it then. A Resume while the service is still down fails the same way and
holds it again, the input written meanwhile with it. A Resume branch that ends on such an
error is blocked with the same reason; a Resume refused for good ends the wait, and what
waited is then the user's to send again (`stops_research`, above).

**Stop always ends retries** (amended 2026-12-15 by the owner). The session's Stop
(`WorkRecords.stop_session`, the workspace's `POST …/sessions/{session}/stop`), in one
transaction: cancels the run that holds the session, as a run's own Stop does; blocks
every queued Resume, the user's or automatic recovery's, with reason `user_stop`, whose
claim is then refused; stops the session's current tree, the tree of a Resume queued or
running, and every tree that waits for the model service, where unfinished, so that
automatic recovery neither starts it nor waits to and no wait for the model service is
left; and holds input a run was offered that waits to be tried again, and the platform's
own queued input (`user_stop`). Stop must really stop (the owner, 2026-12-15): the held
input waits for the user, a work request a stopped run was offered among it, and a new
message is answered on its own; only the item's Send again, or the session's Resume once
no unfinished tree waits for one, sends it. Stop releases nothing either: what the user
wrote while the research waited for the model service, which waited for that research and
which no run was offered, is held with it (`user_stop`), messages and work requests alike,
a request the user sent again after an earlier Stop among them. A message the user wrote
while a run worked, which that run had not taken, is not held: it stays queued, and a
run of its own answers it after the Stop (the owner's decision of 2026-12-15). Stop also
stops every tree whose root a Resume was refused for good, which no Resume continues;
older research a Resume could still continue is left to it. For paused or blocked research
whose latest Resume failed, for any cause, or that holds what the user wrote, the
recovery card offers **Stop this research** beside Resume, which stops that research
alone (`WorkRecords.stop_research`, `POST …/research/{root}/stop`), so that research a
Resume cannot continue, or that the user would drop without a paid Resume, always has a
way out (the coordinator's design). While that research waits for the model service,
it holds what waited for it as the session's Stop does: every queued message, and the
work requests no run was offered. A work request the user made while a run worked,
which that run had not taken, is not held by a Stop, and a run of its own answers it
after the Stop (the coordinator's extension of the owner's decision on messages). The
recovery status
(`RecoveryStatus.page`) carries `retry`, the automatic retry the root waits for between
attempts (its cause, the attempts made, at most ten, and when the next may be queued),
from the scheduler's own eligibility check (`AutoRecovery.pending`), and `unavailable`,
what failed when the tree stopped on an unreachable model service; the page offers Stop
whenever a run holds the session, a Resume is queued or runs, or a retry waits.

**Each message once.** A continuation restates its work's original task; its `user`
event names the messages that task restates (`message_ids`, from the work's first run,
`RunRequest.restates`), beside the held input it is offered again under its own ID, so
that the chat shows each message once, however many runs it was given to.

An `answered` root whose children are all completed can be a checkpoint rather
than the end of an active scientific plan. The control service checks such idle
roots in bounded pages, then queues a new root input through the ordinary chat
admission path. It never reopens completed work. The synthetic message directs
the next root to reread the current plan, child outcomes, documents and artifacts;
it does not copy an old transcript or claim a new result. A separate durable
observation binds the plan version, status revision, progress cursor and event
cursor to a random message ID, so a restart cannot queue it twice and user
message IDs cannot predictably collide with it. Another continuation requires a
change to that plan state. The plan and root are rechecked with message and
observation insertion in one transaction. Under the next run's lease, queued
input is selected and marked offered in one write. A changed plan, user message
or cancellation committed before that claim withdraws the synthetic input. Input
arriving after the claim is handled by the live run or its next turn. Fresh user
input, unfinished or stopped child work,
closed sessions, queued Resume and existing cost gates take precedence. A cost
refusal retains the observation rather than causing a repeated synthetic input.
Automatic recovery after a plain process restart, and explicit budget/grant
decisions, remain the user's.

Recovery traverses the durable tree in bounded pages. It first reads explicit Stop,
then current policy, project/environment identity, model and pinned dependencies,
spending and pending operations. Only after reconciliation does it schedule eligible
continuation attempts. Current policy may be stricter; it cannot silently widen the
recorded grant. Unavailable pins or changed dependencies produce a visible blocked
branch. Resuming supplies a new turn allowance, but cumulative work tokens and all
recorded project spending remain charged.

A completed child is read and delivered to its parent, never recomputed. A limited
or interrupted child retains its original brief and role. Independent-check history
contains only its own predecessor chain, never parent or sibling reasoning. A parent
may run to handle available outcomes while other branches are blocked, but cannot
complete until those branches are resolved or explicitly closed with a reason.

## Effects, kernels and delivery

Every pending tool intent is matched to adapter-specific operation identities before
new effects. Supported worker operations are queried by their original idempotency
key: running means wait/reattach, terminal means archive the observed result, and an
unknown outcome blocks the branch. An unsupported external/MCP effect remains unknown;
its old arguments are never automatically executed again. Explicit reconciliation
must name authoritative evidence or acknowledge the uncertain effect; elapsed time
is not proof that nothing ran.
The live tool path uses the same distinction: a definite application refusal becomes
an error the agent can correct; a lost worker or MCP reply leaves the original
intent pending and ends the attempt. A child failure reaches its parent as a bounded
outcome notice with the trusted failure phase, while the unresolved operation remains
blocked for orchestrator Resume. Neither parent nor child invents a successful result.

Observe sandbox and kernel identity/generation without waking them. Reuse the stable
child kernel scope only when its saved observation matches. A lost kernel never blocks
Resume (D100): it is rebuilt from verified literal cells when possible, otherwise the
loss is recorded (`kernel_loss_accepted`, with who accepted it), the next cell starts a
clean kernel and the agent's view says the variables are gone, so it recomputes them
from its recorded history. A partial reconstruction is acknowledged automatically with
a `resolution:kernel_recompute` provenance record, any live partial kernel is
restarted clean, and the intent is abandoned. No code is replayed for this.
Paused work protects its kernel from the harness's orphan sweep; worker idle-retention
claims still expire under their separate policy and do not promise indefinite RAM.

Response delivery receipts commit with the assistant response and usage (the memory
storage contract). Recovery uses those source/notice identities to acknowledge inputs
already consumed before a crash. Child outcome versions are delivered once per parent
work, across attempts. Pending questions and received answers retain their identities;
an interruption does not discard an unanswered question or re-ask an answered one.

Model intent is recorded before a paid dispatch. An intent without an observed response
is shown as an unknown outcome/charge; it is never represented as a zero-cost call.
Gateway enforcement remains authoritative. Explicit Resume may continue past this
unknown charge under the gateway's spending control. It does not replay the lost
model response or erase the unknown charge. Original tool effects still require
reconciliation before their branch can continue.
If an earlier attempt has no saved starting-input snapshot, recovery logs the
provenance gap and records the continuation's current prompt/tool/skill pins;
missing historical pins alone do not block. A known mismatch with saved pins, such as
a platform update's new prompts or tool descriptions, is the user's to accept: under an
automatic Resume the continuation saves no inputs, makes no model call and stops
`pins_changed`, a reason of its own rather than a failure, which the Resume record names
("N unfinished branches: pins_changed") and the chat explains; its delegation ends
`interrupted`, and automatic recovery does not retry it. The user's Resume continues it
with the new pins and records that it accepted the change.

## Acceptance

Production service/CLI/API fixtures must exercise an interrupted root, child and
grandchild, a completed child, an explicitly stopped branch, an unavailable environment,
concurrent Resume, stale owners, delayed effects, lost final saves and received user
answers. They must show one action resumes eligible work and reports blocked branches,
with no duplicated operation or consumed outcome and no role/context widening.

Worker fencing tests cover delayed admission after an epoch change and already-running
operations retaining their identities. Actual OpenShell replacement must additionally
verify surviving execution reattachment, explicit lost-kernel reporting and durable
UI history. Deterministic tests alone do not establish that runtime acceptance.

### Conservative reservation for an unknown paid call

An authenticated operator may explicitly resolve a still-unknown model intent with
`model_reservation`, supplying a positive monetary upper bound and positive input
and output token upper bounds, with a reason. This is a budget reservation, not an
observation: the original call's actual usage remains NULL/UNKNOWN and no assistant
or tool response is synthesized. The archive records that distinction visibly.
The same original-attempt, current-epoch, exact-identity and idempotency checks
as other recovery resolutions apply; accounting-only model decisions may also
be attached after work completes, while effect resolutions still require
unfinished inactive work. Changing the decision or
switching between observed usage and reservation conflicts.

A cancelled fold can leave an estimated usage copy in its run collection. When the same run has a sole durable fold intent with observed usage or an exact reservation, this copy is diagnostic rather than a second unpriced charge. An unsettled or ambiguous copy retains its unpriced status.

The optional reservation gives local cost/token estimates a conservative bound, but
does not issue Resume or widen the original caps. Its cost counts against a configured
project limit using the original dispatch time, separately from observed-spend reporting.
Its input/output bounds count toward the work's soft token and cost caps across all
attempts; no local cap or limit blocks continuation (D102): a configured limit refuses
the next paid call instead. Unknown model calls without
an explicit reservation remain visible and do not alone block Resume. Status retains unknown actual usage and
shows the reservation/operator evidence separately. This does not recover a lost
response, determine the actual provider charge or authorize replaying the lost call.
