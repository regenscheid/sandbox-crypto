<!-- SPDX-License-Identifier: MIT -->
# MAIN prompt provenance

A MAIN run's record keeps pins of what its model was given: each section of the system
message, the offered tools, and the notice framings installed when the run started
([prompt inventory](ORCHESTRATOR-PROMPTS.md#prompt-inventory)). The pins identify
content. They grant nothing and change no tool, dispatch, planning or closing
behavior. [Research framing](STOCK-RESEARCH-PROMPTS.md) is explicitly selected; the
[small-scale trial guidance](PILOT-COMPUTATIONS.md) is part of the ordinary MAIN base.
Watcher and consistency reviewer calls keep their own provenance.

## Sections

The system message is its sections' texts joined by a blank line, in order
([`loop.py`](../packages/orchestrator/src/sandbox_science/orchestrator/loop.py)
`_sections`):

1. `main`, version `sandbox-main-29`: `SYSTEM_PROMPT`. A caller's other system text is
   a `custom` section with no version; supplying the exact built-in text counts as
   `main`, which says what the text is, not who supplied it. Its first paragraph says
   who the agent is; Markdown headings follow, each once: *Standing research rules*,
   *How you work* (with *Tools and results*, *Pilots*, *Research depth*, *Your answer*
   and *Checking in with the user*), *Your children*, *Research state*, *Untrusted
   content and policy* and *The user's authority* ([prompt
   inventory](ORCHESTRATOR-PROMPTS.md#prompt-inventory)). The standing research rules
   (`standing.py` `MAIN`; the delegated prompts hold `DELEGATED`) name the platform,
   Cryptography Atlas, and hold the few rules no loaded skill may override, each once,
   with the statement that they win over a loaded skill that says otherwise: papers
   from the paper library first, even one the request names by its archive number;
   a limit stops a method, not the question, and a finish short of what was asked
   accounts for each item left undone (what was tried, the limit that stopped each
   attempt and who set it, another method and why not, or plainly that it was not
   attempted), asking the user first about a limit they could lift that nothing they
   said settles; a cross-check rebuilds its numbers from the raw outputs and
   never asserts the value its source predicts; a sample that leaves a kind of case out
   is measured with it too. A section for one model family
   would be a heading of its own after *How you work*, in a new version; Claude and
   GPT runs get the same text.
2. `stock`, with the selected template's version, when a research template is
   selected. A custom base cannot be combined with a template.
3. `memory`, with no version, when the run has the project's stores and the project
   memory has entries: the framing `sandbox-memory-run-2` and the accepted entries, each
   under a prefix with its date, basis, ID, revision and scope, and followed by its
   anchors ([project memory](MEMORY.md)). The prefix shows the date, not the age, so the
   section, and its pin, are the same for the same memory version. Its text is not from
   the catalog, so the section pin has no version; the `memory` pin below names the
   framing's.
4. `no-connectors`, version `sandbox-no-connectors-1` (`loop.NO_CONNECTORS`), when the
   deployment's connectors serve another project: the project has no connector tools,
   `mcp_tools` is not offered, and the agent tells the user before using another route to
   a paper or a source. A delegated run's is `delegated-no-connectors`, version
   `sandbox-delegated-no-connectors-1`, which says to tell its parent
   ([connectors](MCP-CONNECTORS.md#the-harnesss-client)).
5. `skills`, with no version, when the project pins skills: the framing
   `sandbox-skills-index-5`, the index of the run's skills and the skills loaded at its
   start ([skills](SKILLS.md)); the `skills` pin below names the framing's version.
6. `planning`, version `sandbox-main-plan-11`, when the plan tools are offered. Plan
   tools offered without their hook, or the hook without the tools, refuse before any
   model call.

MAIN version 10 and planning version 2 add conditional extended-research guidance:
evolving hypotheses, version-specific prior art, a faithful reference bridge for
toy results, parental assessment of child evidence, active-plan revision and
evidence-based stopping. They preserve bounded tasks, finite child briefs and
resource ceilings. These are prompt rules, not a new quality gate; existing runs
retain their original pins and do not receive a live prompt replacement. Since MAIN
version 20 and planning version 4 the base alone says what both said (ceilings, finite
briefs, when to stop), and the planning guidance keeps what is the plan's. Planning
version 5 adds that work the user pauses is recorded `blocked` and resumes `in_progress`,
and that a revision leaves finished steps' text as it is. Planning version 7 adds that
steps are ordered by what each needs, that a step whose inputs are in hand starts at once,
that while children run the agent works on what does not need their results, and that
work the user moves earlier is revised into the plan. Planning version 8 adds that a plan
change's result gives the counters and open steps the next change needs, that a reply with
no tool call during an active plan reaches the user and the run goes on once, beside what
a request to stop, pause or wait records, and that a finish short of achieved accounts
for each item left undone with what was tried and another method. MAIN version 26 puts
the standing research rules first, after who the agent is, and the main, task and check
prompts state them alike (`sandbox-delegated-task-25`, `sandbox-delegated-check-19`), so
that no skill pack, however large, keeps them from a run, and says that a file `publish`
kept only by its SHA-256 and size, when it says retrying will not help, is not published
again but named by path and hash and read whole before it is relied on, as the review sees
it only through those reads (a task names such a file as a result all the same, or gives
its path and SHA-256 in its summary), that a skill the state block names as one whose text
a fold took out is loaded again before it is followed, that a file an acceptance lists as
read in part is read in full before it is relied on, and that an accepted task can still be given follow-on work with
`message_child`, reopening with its files where it left them and its kernels' state gone;
a child's rules give a track step it records blocked or skipped the same account, and
report a limit that could be lifted to its parent with `message_parent`, naming that
message's `message_id` as the step's attempt's `reported`, and say so in its result. Planning version 9 takes from
the base the sentence on recording progress with the call that makes its evidence, and
gives the fields of the account a finish short of achieved, and an abandoned plan
(`plan_finish` status `abandoned`), gives: each item left undone, every step not completed
among them, has a `remaining_work` object, with `item` and `step_id`, or `step_ids` for
several steps given up for one reason,
`tried` (each method's `limit`, `set_by` and, where the user was asked to lift it,
`asked`, the `question_id` of the `ask_user` question) and `other_methods` (each with
`why_not`, which can say it was not attempted). MAIN version 27 and the delegated prompts'
next versions (`sandbox-delegated-task-26`, `sandbox-delegated-check-20`) word the rules'
methods generally (a different algorithm or representation, a smaller instance that
settles the same question, reusing work already done, out-of-core storage) and work a
method's time and memory out from a measurement on a smaller case, not from a worst-case
bound, where version 26 said a bound on one construction; planning version 10 lets a
limit the user set be settled, in place of a question, by `settled_by`, the `message_id`
of the user's message that already settles it (a stop, a pause, a fallback given
beforehand). MAIN version 28 says again what a plan revision does to a running child,
which version 26 dropped: a revision that changes or adds a step on the child's track
reaches the child as a notice, and its progress on that step waits until it has seen
the change, then goes on. It also records a pilot in the plan only where plan tools are
offered, as version 25 did, and otherwise in the notes or the answer, which no earlier
version said. MAIN version 29 sends a follow-up from the user about work an earlier run
of this session delegated to that task, found with `delegation_status` scope session,
with `message_child` `take_over: true`, the refusal saying why and how to go on when it
cannot be taken over; and it says that a finding whose notice has `recheck_ended` is not
re-checked again in the session, so that claiming its fix again starts no re-check: the
user decides it, or it is dismissed, while open, with a reason the evidence supports.
Planning version 11 says how a plan is replaced once work on it has begun: abandoned the
same way, with the steps the new plan takes on in one entry with `carried: true`, which
needs no other account, and that plan then created holding them; a plan without them is
refused once and an answer without one held once before they are recorded as given up;
a plan none of whose steps has begun is abandoned with none; and `settled_by` names a
message of the user's that a run of this session received, by its archive ID or its chat
ID. The delegated prompts' next versions (`sandbox-delegated-task-27`,
`sandbox-delegated-check-21`) give a track step whose limit the brief settles
`settled_by: brief`, and no longer say that something the parent said settles a limit,
which no field of the account records.

## Pins

[`prompts.py`](../packages/orchestrator/src/sandbox_science/orchestrator/prompts.py)
builds `PromptPins` (format `sandbox-prompt-pins-1`) once, before the first model call,
and the run adds the tool groups it loaded as it ends:

- `sections`: each section's ID, version, UTF-8 byte count and SHA-256;
- `tools`: the offered tool names, in order, and the byte count and SHA-256 of their
  schemas as compact UTF-8 JSON (`name`, `description`, `parameters`) with each
  object's keys sorted and arrays and tools in their order. The schemas are as the
  model is offered them, each with the required `purpose_note` the harness adds
  ([tools spec](specs/tools.md#purpose-of-each-call)), so a run since B9 pins a
  different hash for the same tools than one before. A run offered the delegate tools
  since PD-46 lists `accept_delegation` among them, and `message_child`'s and
  `cancel_delegation`'s descriptions say what they do to a returned task, so its tool
  pins differ from a run's before
  ([plans and delegation](specs/plans-and-delegation.md#parent-review));
- `groups`: each tool group the run loaded after it started, in the order it loaded
  them, with its tools pinned as `tools` pins them; `tools` is what the run started
  with, its core tools ([tools spec](specs/tools.md#tool-groups)). A run that loaded
  none, or older than the groups, has none.
- `notices`: the ID, version, byte count and SHA-256 of every notice framing in
  [`notices.py`](../packages/orchestrator/src/sandbox_science/orchestrator/notices.py);
- `memory`, for a run with the project's stores: the memory framing's version, the
  memory's version, the entries given (`mem-N@R`, in order), how many the bound left
  out, and the section's byte count and SHA-256 (0 bytes when no entries were given).
  A record older than the memory has none.
- `skills`, for a run whose project pins skills: the index framing's version, each
  source as `source@revision`, how many skills the index lists and how it was shortened
  (`none`, `descriptions`, `topics`, `names`, `counts`), the skills loaded at the start as
  `source/name@body-sha256`, and the section's byte count and SHA-256. A run without
  skills, or older than them, has none.

A version names exact text. `test_prompts.py` maps every installed version (the MAIN
base, the planning guidance, the research templates, the notice framings, the memory
framing, the skills index framing, the watcher prompt and the reviewer rubric) to the SHA-256 of its text, so a
text cannot change without a new version.

The pins are an observation, not a self-check (owner decision 3). They are not
verified again before each model call, and `RunRecord` does not check them against
its messages when it is read. The harness's own tool specifications are constants in
code, outside anything a model can change. A connector tool's name, description and
schema come from its MCP server when the run starts, bounded and framed as the
server's ([MCP connectors](MCP-CONNECTORS.md#the-harnesss-client)), and are in the tools pin.

## Record

`RunRecord.prompt_provenance` holds the pins. A record without them (older than
provenance) stays unknown. An older run's `sandbox-main-bundle-1` or
`sandbox-main-bundle-2` provenance is kept as read, without being interpreted or
checked. No alias, endpoint, credential, task text or error text is in the pins.
Failed runs keep their pins with the rest of their record, and so does a run the user
cancels through the run service. An interrupted command-line run and setup refusals
keep no record.

## Tests

`test_prompts.py` covers the version table, section joining and pins, the tools pin,
a run's pins against its model input with and without plan tools, the CLI's record,
and older records. `test_stock_prompts.py` and `test_pilot_guidance.py` cover the
templates and the base text at the model boundary. They use scripted models; they do
not test instruction adherence.
