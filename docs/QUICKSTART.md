# Quickstart: Sandbox Science on one machine

`sandbox-science up` runs a local Sandbox Science from one config file:
- the [worker](WORKER.md), which runs research code in OpenShell sandboxes;
- a confined agent runtime in its own OpenShell sandbox, plus the trusted host control service that persists state and validates tool effects;
- the [workspace](WORKSPACE.md), the GUI, with its PDF viewer's origin;
- optionally, [MCP servers](#mcp-servers) for the agent's connectors, reached by the agent runtime's own client.

Everything listens on loopback, so only your own computer can reach it. The steps below are for babbage.

## What you need

- **OpenShell**, with the policy middleware and the package cache. On babbage, `.agents/labs/lab_up.sh` brings up all three under `~/.local/state/openshell-lab`, and `lab_down.sh` removes them. The worker, the middleware and the cache can be one deployed [unit](UNIT.md) with one config file; [the personal instance](PERSONAL-BABBAGE.md) runs that way, and `[worker] unit` below makes `up` use one.
- **The orchestrator image**, built with `images/build.sh orchestrator`. Set `[orchestrator] image` to its tag and `revision` to its full embedded source revision. The runtime refuses another revision.
- **The research images**, built: `images/build.sh minimal`, and `images/build.sh crypto-base` if you want it ([images](IMAGES.md)). Each build prints the image's tag, for the config.
- **The repository's Python environment**: `uv sync` in the checkout. It installs the `sandbox-science` command with the parts' own commands.
- **The web app and the math checker**, built: `cd web/workspace && npm ci --ignore-scripts && npm run build && npm run build:math`. The math checks run on Node 22.12 or newer.
- **A model gateway and its key**: an OpenAI-compatible gateway, such as LiteLLM, and a file holding its key that only you can read (mode 600; the launcher refuses one others can read). The launcher uploads the file by path to the runtime: it never reads or prints the key. Independent GUI math repair retains its separately configured host UI access.

## The config

[`examples/sandbox-science.toml`](../examples/sandbox-science.toml) is a config for babbage's lab. Relative paths in it are against the file, and `~` is your home directory.

| Section | What it says |
| --- | --- |
| `state_dir` | Where the launcher keeps what it makes (see [the state directory](#the-state-directory)); `~/.local/state/sandbox-science` by default |
| `[[projects]]` | Each project: its `id` (at most 63 characters of letters, digits, `.`, `_` and `-`, starting and ending with a letter or digit, since it labels the project's connector sandbox; [the rule](PROJECTS-AND-SESSIONS.md#as-built-the-harnesss-project-records)), the `profile` its environments start from, and the `sessions` to open for chat (`["main"]` by default). A session is a name, in the project's default environment, or `{ id = "scratch", dedicated = true }`, in an environment of its own. A session keeps the mode it was first opened in, so changing `dedicated` for one that exists makes `up` fail at that session |
| `[model]` | The gateway's `url`, the main agent's model `name`, and `api_key_file`. Optional:<br>- `reviewer`, the model for reviews and the workspace's math repairs, with `review_token_budget` and `review_calls_per_hour`, a review's token budget and the reviewer's hourly call cap, and `final_review`, `after` (the default: the chat shows the final answer when given, its final review running after, and the agent's reply to any findings follows) or `hold` (the chat says the answer is being reviewed and shows it when the review and the turn answering its findings end, at most 10 minutes) ([consistency review](CONSISTENCY-REVIEW.md));<br>- `watcher`, the model for the job watcher's check-ins on long jobs (none by default; it may be the main agent's), with `watcher_calls_per_hour`, `watcher_first_check` and `watcher_interval` (by default 60 calls an hour, 300 s and 1,800 s);<br>- `delegated`, the model delegated runs call (the main agent's by default).<br>- `api`, the gateway API the run service calls each alias through, in any role, as a table such as `{ sandbox-orchestrator = "responses" }`: `chat` (`/chat/completions`), `responses` (`/v1/responses`, GPT's Responses API with its reasoning sent back; [context management](specs/context-management.md), CM-40) or `messages` (`/v1/messages`, Claude's Messages API with its progress notes, CM-38). An alias it leaves out gets the run service's choice when it starts: `messages` when the gateway's model information lists the alias's provider as `anthropic`, otherwise `default_api`. The run service logs each alias's API and why. A run keeps the API it started with when resumed. On `chat`, LiteLLM may cache Claude's prompt for an hour itself, at a cache-write price its model information does not list; the cost the gateway reports for each call is still right, and is used.<br>- `default_api`, the API of an alias `api` leaves out that the gateway does not list as Anthropic's: `chat` by default.<br>- `reasoning_effort` and `messages_reasoning_effort`, the requested effort by role, and a role's effort for an alias called through Messages where it differs ([requested reasoning effort](MODEL-PROFILES.md)).<br>- `images`, the aliases whose models accept images, such as `["sandbox-orchestrator"]`: their runs are offered `view_image` whatever the gateway's model information says ([figures](specs/figures.md#view_image-as-built)). Without them, a run is offered it when the gateway says every deployment of its alias accepts images.<br>- `[model.thinking_replay]`, Claude's thinking sent back (CM-39): the gateway image's `image` digest, its `version` string, the `verified` date and the `run` ID of the CM-F30 run that passed against it. Off without it, as by default, and 30 days after its date.<br>- `refusal_fallback`, each Claude alias's fallback alias, as a table such as `{ sandbox-orchestrator = "claude-opus-4-8" }`: when the alias's model declines a call (`stop_reason: "refusal"`, such as Opus 5.5's `cyber` refusals of cryptanalysis questions), the same request goes once to the fallback, without the earlier thinking, and the rest of that run stays on it; both calls' cost is counted ([context management](specs/context-management.md), CM-42a). Without one, as by default, a declined call stops the run `model_refused`, saying what declined and why.<br>- `daily_cost_limit`, what each project's runs may cost over a rolling 24 hours, as the gateway reports it or its model information prices it, in its currency (normally US dollars). A call with neither counts the limit as reached for 24 hours, so give every alias a price in the gateway when a limit is set. Unset, as by default, no project has a limit of its own: the gateway's own budget is the cap ([run service](specs/run-service.md), RS-6a).<br>Each limit left out keeps the run service's default |
| `[worker]` | Its `listen` address, its `pool_id`, and the project `policy` granted to every project. Optional: `unit`, the config of a [worker-side unit](UNIT.md) that runs the worker with the middleware and the cache, started before `up`. `up` then starts no worker of its own: it waits for the unit's three services, uses the unit's worker, watches the unit and never stops it. The unit's `[worker]` is `settings_file` naming `<state_dir>/worker/worker.toml`, which `sandbox-science prepare` writes without starting anything |
| `[orchestrator]` | Required: the built `image`, its full 40-character `revision`, optional `control_listen` (default `127.0.0.1:8202`), with `[mcp_direct]` optional `connector_listen`, control's connector listener, which only the connector sandboxes' policies admit (default `127.0.0.1:8203`), and image `python` path |
| `[run_service]` | Optional:<br>- `context_ceiling`, a positive context-token ceiling capped by the model input limit when known; omitted keeps 600,000. It controls folding, separately from cumulative budgets;<br>- `context_mode`, how older work is condensed: `folds` (the default), `skeleton` (folds without the enrichment call, the context lab's control arm), or `provider_compaction`, Anthropic's server-side compaction in place of folds, for Claude aliases called through the Messages API only and not with `[orchestrator]`; with it, `compaction_trigger`, at least 50,000 tokens, 0.75 of the ceiling unless set ([context management](specs/context-management.md), CM-38b);<br>- `max_turns`, the model calls a main run makes before it pauses and asks you in the chat to continue for another block of as many, or to stop, 2,000 by default (0 is the default too; at most 100,000): a check-in rather than a bound on the run's work, beside the runaway guard ([run service](specs/run-service.md), RS-6f);<br>- `run_share`, the percent of a project's daily cost limit one run may use, when the project has a limit (none by default): a run stops at its next safe point once it has used it, or once the project reaches its limit ([run service](specs/run-service.md), RS-6c);<br>- `math_checks`, the math checker's build (`web/workspace/dist-math`), and `node` (`node` on `PATH` by default). Without `math_checks`, every formula in a document shows "renderer unavailable", and the figure checks, which the same build holds, are unavailable;<br>- its `pass_env` |
| `[workspace]` | Its `listen` address, its `preview_listen` address for the PDF viewer (by default the next port), `preview_name`, the name the viewer is given by (by default `localhost`, another site from `127.0.0.1`), and `static`, the web app's build |
| `[openshell]` | The worker's own `[openshell]` table ([worker settings](WORKER.md)): the OpenShell CLI (`up` refuses one whose `--version` is not the release this checkout is built for on one machine, `OPENSHELL_VM_VERSION` in `contracts/openshell_version.py`) and the `env` it needs to reach the gateway, the sandboxes' Python, the isolation tier, the package cache, and `[openshell.environments]` with the profiles' image tags |
| `[mcp_direct]` | Optional: the [MCP servers](#mcp-servers) the agent's connectors reach. `[mcp_proxy]`, the retired MCP proxy's, is refused: `sandbox-science migrate-mcp-config` rewrites it |
| `[canaries]` | Optional, with `[mcp_direct]`: `enabled` (false by default) runs the scheduled [MCP canaries](MCP-CONNECTORS.md#canaries), a bounded listing of each server every `interval` seconds (900 by default, at least 60), recorded in the control store and shown in the workspace's MCP services view. The control service asks each project's connector sandbox to list the servers it serves |
| `[skills]` | Optional: the [skill packs](#skill-packs), `[skills.packs.NAME]` with `git` (and `ref`) or `archive`, and `path`, which each project names in its `skills`; `embedding_model`, the gateway's embedding alias; `metadata_model`, the alias of the import's pass over a pack's catalog; `source_hosts`, the hosts a managed skill source is fetched from, and `pass_budget`, the tokens its import pass may take (100,000 by default) ([skills](SKILLS.md#managed-sources)); and `pass_env`, for the skills commands' git |

`start_timeout` (300 s) and `stop_timeout` (30 s) bound how long each part may take to start and to stop. `bin_dir` says where the parts' commands are, by default beside the launcher's Python.

The parts get only a few of your environment's variables: `PATH`, `HOME`, `USER`, `LOGNAME`, the locale (`LANG`, `LANGUAGE`, `LC_*`), `TZ`, `TMPDIR`, `XDG_RUNTIME_DIR`, the proxies and the CA settings (`SSL_CERT_FILE`, `SSL_CERT_DIR`). An API key you exported in your shell reaches no part.

Each part's table can name more with `pass_env`: `[worker]`, `[run_service]` (a table of its own, with only this) and `[workspace]`. The part gets those variables from your environment, and the other parts do not. The launcher's own OpenShell commands, and the MCP proxy's forward, get the worker's, with `[openshell] env`. The skills commands `up` runs (`sandbox-science-harness skills`) get `[run_service]`'s and `[skills] pass_env`'s. **Never pass a secret this way.** The run service and the workspace run in the control zone, which must hold no engine or cluster credentials ([threat model](THREAT-MODEL.md)). The configured `api_key_file` is uploaded to the separate agent runtime by path. The trusted control process does not run the research model loop.

`[skills] pass_env` is for git, which fetches the packs on this computer as you, with your `HOME`, `~/.gitconfig` and credential helpers. An agent such as `SSH_AUTH_SOCK` is the usual one. The config names variables and never holds their values, and git can already run what your own git configuration says. So these names are not restricted beyond being variable names, and git's own options can run commands, as `GIT_SSH_COMMAND` does. Name only what your own git needs. These variables reach the skills commands alone, never the run service. The harness lets git use only the file, git, http, https and ssh transports, whatever they say.

The state directory must be yours and mode 700. If one is there already and open to other users, the launcher refuses it, rather than change it.

Before you start, set the `profiles` to the tags `images/build.sh` printed. Set `api_key_file` to your key's file.

## The first run

After an interrupted research session, use **Resume research** in its chat panel.
It resumes the selected unfinished tree, including children, within its original
policy, prompt pins and soft caps. Completed or explicitly stopped branches
stay ended. A blocked reason identifies an uncertain tool effect,
lost kernel or changed prerequisite. Advanced reconciliation is available through
the authenticated `/api/v0/projects/{project}/sessions/{session}/recovery` API and
its `/resolve` route; it records an operator decision without replaying the effect.
Unknown model charges remain visible in recovery status without blocking Resume by
themselves, and no local cost check blocks Resume; the upstream LiteLLM budget controls spending.

If the agent VM exits, the launcher keeps the worker, control service and workspace
available. Run `sandbox-science replace-orchestrator --config CONFIG` to replace
that VM, then explicitly Resume research. Replacement alone queues no research
under the default manual policy. For unattended runs set
`recover_infrastructure = true` in `[orchestrator]`: owned host services restart,
the agent VM is replaced with bounded retries, and interrupted work enters the
existing tree Resume path. Original operation reconciliation, Stop and resource
approvals still apply; unsupported unknown effects remain visible for a decision.

```bash
uv run sandbox-science up --config examples/sandbox-science.toml
```

The launcher does these steps in order. It stops at the first that fails and says why: a missing file, the web app not built, or a part that did not start, with the end of its log.

1. It checks that every file and command in the config is there.
2. It makes the state directory and the tokens the parts need, and writes the worker's settings.
3. It starts the worker, and waits for its address to take connections. With `[worker] unit`, it starts none: it waits until the unit's three services take connections.
4. It grants the project policy to every project.
5. It makes each project in the control store, or moves an existing one to the policy, and opens its sessions, the dedicated ones in environments of their own. A project keeps the profile it was made with: a config that names another stops `up` here.
6. It starts the trusted control service, compiles the runtime policy, creates the dedicated orchestrator sandbox, uploads its scoped token and model credential by path, and waits for the runtime image/schema/worker handshake. It then starts the workspace. A failed runtime never starts a host agent loop.

When everything is up, it prints:

```
Sandbox Science is running.
  GUI:      http://127.0.0.1:8200/
  Log in:   open the address in /home/you/.local/state/sandbox-science/workspace-login, for example with
            xdg-open "$(cat /home/you/.local/state/sandbox-science/workspace-login)"
            It works once; the file holds the next one after each login.
  Projects: crypto (sessions main)
  Logs:     /home/you/.local/state/sandbox-science/logs
  Stop:     Ctrl-C, or sandbox-science down --config /…/examples/sandbox-science.toml
```

If the agent VM exits after startup, the launcher keeps the control service, GUI and
worker available and `status` reports degraded. Replace only that VM with
`sandbox-science replace-orchestrator --config ...`. The launcher confirms original
sandbox deletion and rotates its scoped token before the replacement handshake.
Then explicitly Resume unfinished work in the GUI; replacement does not restart
research automatically unless the autonomous policy above is enabled.

If replacement reports `old runtime control connection did not settle`, it has
refused the replacement while admitted work finishes cleanup. Keep the worker and
research sandboxes running, inspect `status` and the control log, and retry the
replacement only after the old connection has disconnected. The default drain
wait is 30 seconds; a longer tool operation can outlast it. This refusal does not
mean the original operation should be submitted again.

## Logging in

The workspace makes a new login address each time it starts. The launcher puts it in `workspace-login` in the state directory (mode 600), never on the screen or in a log. Open that address in your browser. It takes you to the GUI and sets your session's cookie. It works once: each login, and each logout, makes a new address, which replaces the old one in `workspace-login`, so open the file again to log in again. A session ends 2 hours after its last request or 12 hours after it opened, whichever comes first, and when Sandbox Science stops.

Open the GUI at the address the launcher printed. With `127.0.0.1`, the PDF viewer works; under `localhost`, the browser refuses to frame it ([the PDF viewer's origin](WORKSPACE.md#the-pdf-viewers-origin)).

## A first chat

1. Open the project, here `crypto`, and its session `main`.
2. The session page has a chat panel. It says whether the run service is running.
3. Write a message, for example: "Which Python does the sandbox have? Print it with a shell command."

The message starts a run of the main agent. The first run of a project has the worker create its environment, an OpenShell sandbox from the project's profile, which takes a minute or two; the panel says "Starting the environment…" meanwhile. It then shows the agent's turns and tool calls as they come, then its answer. [Chat](WORKSPACE.md#chat) has the details: budgets, cancelling and resuming.

## Delegation and a cost limit

Each is a project setting, made with the harness against the launcher's control store, the `control/` directory of the state directory ([the state directory](#the-state-directory)):

```sh
D=~/.local/state/sandbox-science/control
sandbox-science-harness project delegation --state-dir "$D" --project crypto --depth 1
sandbox-science-harness project budget --state-dir "$D" --project crypto --daily-cost-limit 5
```

- **Delegation** is off by default. `--depth 1` lets the main agent delegate checks and tasks, and `--depth 2` lets a task delegate once more. The same command sets the cap on runs at once and the children's limits ([projects and sessions](PROJECTS-AND-SESSIONS.md)). `[model] delegated` names the model they call.
- **The cost limit** is off by default: LiteLLM's budget for the gateway key is the only cost enforcement, and the project only tracks its spending, per session, run and role (`GET /api/v0/projects/{project}/usage`). `--daily-cost-limit` sets an optional local limit on what the project's runs may cost over 24 hours, as the gateway reports it; a run that reaches it stops `gateway_budget`, as at the gateway's own refusal, and `--no-cost-limit` removes it. `[model] daily_cost_limit` sets it for every project from the config. `--notify-at 50,100` adds cost notices, which never stop anything.
- **Soft caps** on each research branch's tokens, turns, active time and cost are check-ins, not stops: a delegated branch asks its parent to extend, redirect or stop it, and the main agent checks itself against its plan and tells you in the chat. You are asked only when the main agent has been extended repeatedly without new evidence ([adaptive resources](specs/adaptive-research-resources.md)).

## Skill packs

Every project has the platform's built-in skills. Other packs are named in the config, and in each project that uses them ([skills](SKILLS.md)):

```toml
[[projects]]
id = "crypto"
profile = "minimal"
skills = ["crypto"]

[skills]
embedding_model = "sandbox-embedding"   # optional: the gateway's embedding alias
metadata_model = "sandbox-orchestrator" # optional: the alias of the import's pass

[skills.packs.crypto]
git = "https://github.com/regenscheid/crypto-analysis-skills"   # or archive = "pack.tar.gz"
ref = "main"                                                     # optional: the default branch
# path = "skills"                                                # optional: the skills' directory
```

- **`up`** imports a pack the control store has none of, on this computer with your git, and pins it in each project that names it, after the project's built-in skills. After that it fetches nothing and keeps the pins, so the skills change only when you ask. It says at which revision each project pins each pack, and notes a config that now names another place, ref or directory than the pack's import. A local repository's path is against the config file.
- **What fails is reported, and `up` goes on without it.** A pack that cannot be imported, as when its repository cannot be reached, is left as it was. A pack that a project cannot pin, as when one of its skills has the name of a built-in skill or of another pack's skill the project pins, is not pinned in that project, and the line names the project. The other projects still pin it. For a built-in skill the line gives the `skills settings --exclude` to run first.
- **`up --update-skills`**, or **`sandbox-science skills update [--pack NAME]`** with or without an instance running, fetches the packs again from their refs and moves the projects' pins. It prints, for each project, the skills added, removed and changed since the pin it left, and exits 1 when a pack or a pin failed. With `embedding_model` or `metadata_model`, it first checks the model key file, and imports nothing without one. Runs that started before keep the skills they have.
- **`embedding_model`** has the import embed the skills, and the run service compare them with what the agent searches for and the user asks by meaning as well as words. Normal startup imports without model calls. Embedding and metadata model work is deferred until an admitted attempt and executes in its confined runtime; the host persists the resulting vectors and metadata. Runs compare by words while vectors are unavailable.
- **`metadata_model`** has each import's model pass derive from the pack's catalog the topics, entry skills, short descriptions and environment bindings the pack leaves out ([skills](SKILLS.md#what-the-import-derives)). It runs once per snapshot during admitted runtime preparation. A failed pass leaves the original import in place. The run service and the workspace are given the alias too: runs, and the workspace's skills page, get only what that alias's pass derived. The launcher gives the pass the model key file's path, never the key.
- **Cost.** The import's model calls, embeddings and the pass, count for the first project in the config that names the pack.
- Taking a pack out of a project's `skills` does not unpin it: exclude its skills with `sandbox-science-harness skills settings --project P --expected N --exclude SOURCE/NAME`, against `control/` as above, where `N` is the revision `skills settings --project P` shows.

## MCP servers

With `[mcp_direct]` in the config (D98), the runs of each project `projects` names get the tools of the MCP servers named, each project under its own policy, through a connector sandbox of its own: a small sandbox from the `orchestrator` image whose calls leave through OpenShell's native `protocol: mcp` rules and the policy middleware, whose settings need `mcp_listings = true` ([as built on a host](MCP-CONNECTORS.md#as-built-on-a-host)). The agent runtime's sandbox makes no MCP request. It needs `[orchestrator]`.

```toml
[mcp_direct]
projects = ["crypto"]                              # the projects that get connector sandboxes; by default the only project
providers = ["crypto-research-mcp"]                # OpenShell providers with the servers' credentials
# max_connectors = 8                               # at most this many projects (at most 32)
# provider_env_file = "/path/to/the/owners/cloudflare.env"                # registers crypto-research-mcp from it
# provider_profile = "examples/openshell/profiles/cloudflare-access.yaml"    # needed with provider_env_file
# index = ["crypto-research-mcp/e-print-mcp"]      # servers the tool index lists tool by tool; by default all

[mcp_direct.servers.crypto-research-mcp]           # a server of the policy; its URL is the policy's
credentials = { "CF-Access-Client-Id" = "CF_ACCESS_CLIENT_ID", "CF-Access-Client-Secret" = "CF_ACCESS_CLIENT_SECRET" }
# projects = ["crypto"]                            # this server for some of the projects only

[mcp_direct.about]
"crypto-research-mcp/e-print-mcp" = "the IACR Cryptology ePrint Archive: search its papers, records, full text and PDFs"
```

- **`projects`** names the projects that get connector sandboxes, each one of `[[projects]]`, at most `max_connectors` (8 by default). Each gets every server its policy declares; a server its policy does not declare, or whose rules admit no tool, is left out for that project alone, with a warning, and a project left with none gets no sandbox. A config naming neither `projects` nor the older `project` keeps its one project, and one with several projects is refused; `project` is read as `projects = [project]`, and `up` says so.
- **The providers** hold the servers' credentials, each attached to the connector sandboxes whose endpoints bind it, whose processes see placeholders only. Every connector sandbox holds the same placeholder of a shared provider; what keeps one project's calls apart is each sandbox's own binding. You create them yourself ([what the owner does](MCP-CONNECTORS.md#crypto-research-mcp-a-cloudflare-access-service-token)), or `up` registers `crypto-research-mcp` from `provider_env_file`. The launcher never sees the credentials. If a provider is still missing, `up` refuses before it starts anything.
- **`provider_env_file`** names the owner's file with crypto-research-mcp's Access service token. This is babbage's default for now (the owner, 2026-10-15). Only a config outside the repository names the real file, such as a lab's ([labs](../.agents/labs/README.md)): whoever writes the config also chooses the OpenShell CLI that gets the values.
  - When the gateway has no such provider, as a new lab gateway doesn't, `up` registers it from the file before it starts anything.
  - The registration runs in a process of its own (`sandbox_science.launcher.access_provider`), with the parts' usual environment and `[openshell] env` alone. The launcher never opens the file, and the values reach only the OpenShell command that registers them, and OpenShell's own encrypted store ([from the owner's file](MCP-CONNECTORS.md#crypto-research-mcp-a-cloudflare-access-service-token)).
  - `up --refresh-provider` registers it again even if it exists, as after a rotation.
  - It needs `provider_profile`, the provider's OpenShell profile, which `up` imports when the gateway has none.
- **`credentials`** names, for each credential header of a server, the environment variable in a connector sandbox that holds its placeholder.
- **`about` and `index`** shape the index of the servers' tools that the main agent gets instead of every tool's schema at every call ([an index, and tools loaded on demand](MCP-CONNECTORS.md#the-harnesss-client)). `about` says what each server is for, at most 200 characters and not blank, so the agent picks the right one; the index marks it as the operator's. A key is one of `servers`, or `SERVER/BEHIND` for a server behind a portal, the one a tool's name starts with, such as `crypto-research-mcp/e-print-mcp`, so one server's words never reach another's tools. `index` names the servers whose tools are listed one by one, at least one when given; the agent finds the others' with a query. The example config says both for crypto-research-mcp.
- **What `up` does** ([as built on a host](MCP-CONNECTORS.md#as-built-on-a-host)): once control runs, it gives each project its connector sandbox (`ss-conn-…`), compiled from the project's policy revision in force, which it reads through the worker, labelled and bound for the project, with the providers its endpoints bind, and runs the connector in it with a token registered for it first; it reads each project's revisions every 30 s and replaces its connector when a new policy or classification revision is in force, attaches one whose process ended again, at most ten times in a row, and says when it stops trying; a project whose connector did not start, or whose record cannot be confirmed, is said, and the others start; it gives the workspace the servers and control's address with the workspace's check token, and each project's Connectors page shows the servers control's status names for it, in their states, with its own canaries and its availability check through its connector. The agent runtime's sandbox gets no MCP egress or provider. `status` shows each project's connector; the stop deletes them, and `down` deletes those a launcher that was killed left, keeping one whose record cannot be confirmed.
- **From `[mcp_proxy]`.** The MCP proxy retired on 2026-10-26: a config with `[mcp_proxy]` is refused. `sandbox-science migrate-mcp-config CONFIG` rewrites it, keeping the original beside it ([migrating](MCP-CONNECTORS.md#migrating-from-mcp_proxy)); a proxy sandbox an earlier launcher left is deleted by the next `up` or `down`.

## Stopping

Press Ctrl-C where `up` runs, or run `sandbox-science down --config …` from another terminal. Closing the terminal or the SSH session that runs `up` (SIGHUP) stops it the same way, as do SIGTERM and SIGQUIT. The launcher stops the parts in reverse order: the workspace, the agent runtime and its dedicated sandbox, the connector sandboxes, the trusted control service, the MCP proxy's forward and sandbox if there are any, then the research sandboxes, then the worker.
- It gives each part `stop_timeout` to stop after SIGTERM, then kills what is left of the part's session. A second Ctrl-C stops them at once.
- A part that stops by itself stops the others too, and `up` exits 1 with the end of that part's log.

**The research sandboxes:** these are the sandboxes the worker made for the config's projects. A stop you ask for (Ctrl-C, `down`, SIGTERM, SIGHUP or SIGQUIT) suspends them before the worker stops, through the worker's own suspension, the one `suspend_after` uses ([idle suspension](WORKER.md#idle-suspension)).
- **What a suspension keeps.** A suspended sandbox keeps its files and installed packages; its kernels end. The next use, after the next `up`, starts it again.
- **What it never touches.** Another project's sandbox, or one the worker did not make, is never suspended. The launcher asks the worker with a token limited to the config's projects.
- **A sandbox in use keeps running.** One running a background job, or with a kernel still computing (its CPU sampled twice, a second apart), is not suspended. `down` names each sandbox that may still be running and exits 1, and the services are stopped all the same.
  - The same happens when a suspension fails or takes more than three minutes.
  - A second Ctrl-C stops waiting for the suspension: the launcher says the sandboxes were not checked, and `down` later finishes the job.
  - Each sandbox the worker lists is asked, even one it records as suspended, and the answer is OpenShell's phase. A stop that failed earlier is therefore tried again.
- **Keeping them running.** `down --keep-sandboxes` stops the services and leaves the sandboxes running, as they were. Their kernels are still there for the next `up`, which reattaches to them ([sandbox daemon and recovery](WORKER.md#sandbox-daemon-and-recovery)).
- **After a part died.** When a part stopped by itself and took the rest down, the sandboxes are not suspended. The launcher says which ones still run, and `sandbox-science down` suspends them.
- **`down` with the services stopped.** `down` starts the worker alone to suspend the sandboxes, and stops it again. It does this when OpenShell says one still runs, or, after a launcher that was killed, always, since the last list may be stale.
  - While it runs, `status` says so and exits 4, and another `down` waits for it.
  - A stop signal makes it stop waiting, stop the worker and say what may still run.
- Idle suspension is off by default (D100), since suspending a sandbox loses its kernels' memory; the example has `suspend_after` in `[openshell.environments]` commented out. Set it and the worker also suspends a sandbox nobody has used for that long, while Sandbox Science runs.
- To delete the sandboxes, use the OpenShell CLI (`openshell sandbox list`, `openshell sandbox delete`).

## Status

```bash
uv run sandbox-science status --config examples/sandbox-science.toml
```

It shows each part's process, whether its address answers, each project's connector with `[mcp_direct]` (running in its sandbox, recovering and why, blocked and why, not running, or none for a policy that leaves every server out), and each research sandbox, running or suspended:
- While the services run, the worker lists the sandboxes.
- When they are stopped, the launcher asks OpenShell about the ones the worker last listed. It keeps that list, refreshed every half minute while Sandbox Science runs. If OpenShell cannot answer, `status` says the sandboxes could not be checked, and names them.

`status` exits 0 while Sandbox Science runs as it should, 3 when it does not run, and 4 when something is wrong:
- a part stopped or silent;
- one left running by a launcher that was killed;
- a connector sandbox a launcher that was killed may have left, which `down` deletes;
- research sandboxes running, or not checked, with the services stopped.

The parts die with the launcher, even when it is killed outright. One that ignores the SIGTERM it gets then keeps running: `status` lists it, and `down`, or the next `up`, stops it. The launcher knows a part from the record it keeps in the state directory, by its process ID, its start time and the boot it started in, so after a reboot, or with another state directory's parts, it stops nothing of anyone else's. An `up` on the same state directory while one runs is refused.

## The state directory

Everything in it is only for your user: the directories are mode 700 and the files mode 600.

| Path | What it holds |
| --- | --- |
| `launcher.lock`, `launcher.json` | The lock `up` holds while it runs, and the record of the parts it started |
| `workspace-login` | The workspace's login address, while it runs |
| `tokens/` | The worker's own token and the run service's and the workspace's tokens for it, limited to the config's projects. They are made once and kept. Delete the directory, with Sandbox Science stopped, to have new ones made |
| `worker/worker.toml`, `worker/state/` | The worker's settings, written at each `up`, and its state directory. Do not delete the state directory while its sandboxes exist: it holds their endpoints |
| `control/` | The control store, with the projects, sessions, runs and documents, that the run service and the workspace share |
| `sandboxes.json`, `stopped.json` | The research sandboxes as last listed, and what the last stop did to them, for `down` to say |
| `logs/` | Each part's output (`worker.log`, `control-service.log`, `workspace.log`, …), and `launcher.log` with the output of the commands `up` runs once |
| `mcp-proxy/` | The provider registration's working directory, and the record of a sandbox of the retired MCP proxy an earlier launcher made, until `up` or `down` deletes it |
| `connectors/<project>/` | With `[mcp_direct]`, each project's connector: the records of its sandboxes (`records/`), each written before its sandbox is made and removed once it is deleted, its registration that control reads (`registration.json`, its token's SHA-256 and its servers), its token and settings as uploaded, and its recovery journal |

## When something goes wrong

- **"cannot start"** lists everything missing at once: the web build, a file in `[openshell.environments]`, or a command.
- **A part that does not start** is shown with the end of its log; the whole log is in `logs/`. The worker refuses to start, for example, when the package cache in `[openshell]` is not the one in the targets file, or when another worker uses its state directory.
- **"already runs"**: another `up` uses the same state directory. Stop it with `down`, or give this config another `state_dir`.
- **"something else listens on …"**: another program holds an address in the config. The launcher checks each address before it starts the part, so a part never talks to something else that answers there.
- **The chat says the run service is not running**: look in `logs/control-service.log` and `logs/agent-runtime.log`. A message waits while the run service is stopped, and the next `up` delivers it.
