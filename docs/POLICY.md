# Project policy file

The format is confirmed (D62), and so are the evaluation details below (D68). The `sandbox_science.policy` library ([packages/policy](../packages/policy)) implements them. The user wants permissions to stay policy-based and to be defined in a YAML file that is quite permissive by default, with a configurable timeout after which unanswered requests fall back to deny. This document defines the semantics. The example is [examples/policy.yaml](../examples/policy.yaml); the library's tests load it, so it stays valid.

**Decided (2026-10-23), partly built:** reads are free and recorded and effects are gated, with per-project lockdown modes (network `open-reads` or `allowlist`, MCP `declared` or `locked`) (D95); effect classes and per-server tool classification (D96); admin ceilings and user grants per class, server and project (D97); and MCP enforcement through OpenShell native rules and the middleware (D98). See the [decisions](DECISIONS.md) and [threat model](THREAT-MODEL.md#reads-and-effects). Built: D95's reads-free defaults ([what the default allows](#what-the-permissive-default-allows)) and its [lockdown modes](#lockdown-modes-d95), and D96's [effect classes](#effect-classes-d96-d97) with D97's per-class actions and grant ceilings, which are stored and validated; user grants within the ceilings are not built (A4), and D97's binary attribution cannot be compiled ([code egress by binary](#code-egress-by-binary-d97)). Under D95, `limits.max_url_bytes`, the upload-pack body checks and the egress-volume monitor are no longer required: the example sets no URL limits and no monitors, and both remain available. The text below describes the policy as built.

## Layers and precedence

Three layers combine for every operation. A lower layer can only narrow what the layer above allows.

| Layer | Owner | Editable by | Purpose |
| --- | --- | --- | --- |
| 1. Hard floor | Platform code | Nobody at runtime | Rules that keep the sandbox a sandbox, whatever the policy says |
| 2. Pool ceiling (D49) | Each worker pool's local configuration | Local user action only | Maximum resources, destinations, mounts and data classes for that pool |
| 3. Project policy (this file) | The project | The user, through the GUI or file, with revision history | Day-to-day research permissions |

**Hard floor (always deny):**

- reaching gateway, monitor, policy or engine administration APIs;
- reaching the deployment's own public addresses (its `owner_addresses`), however the address is written;
- cloud metadata endpoints, and link-local, loopback and unspecified addresses (including `localhost` and `*.localhost`), however the address is written;
- raw secret material (credentials exist in sandboxes only as provider placeholders);
- writes to policy, monitor configuration or the event log;
- host-path mounts beyond declared volumes;
- privilege escalation, container-engine sockets, kernel module loading;
- running research code in the orchestrator.

The library checks the network items for every operation, including the URLs of declared MCP servers. The hosts of declared MCP servers are themselves on the floor for generic egress, whatever the path (a server declared by IP address also matches any name that resolves to it), because servers often offer other transports (such as `/sse`) beside the declared one: they are reachable only by the agent runtime's MCP client, through its compiled `protocol: mcp` endpoints (D98; until 2026-10-26, the MCP proxy, D67). Server URLs must have a plain path, without `%`, `;`, dot segments or a query. The remaining items are enforced by the platform and OpenShell (see [mapping to enforcement](#mapping-to-enforcement)).

**Model providers' APIs** are on the floor for generic HTTP and git too, reads included, whatever a rule, a grant or an approval says (D95, amended 2026-12-23): only the agent loop calls models, outside the research sandboxes and through the model gateway. The policy library lists the hosts, with every name under each (`MODEL_API_DOMAINS`) and the providers' regional forms: Anthropic (also on AWS), OpenAI, Google (Gemini and Vertex AI), Amazon Bedrock, Azure's AI services, Cohere, DeepSeek, Fireworks, Groq, Mistral, Perplexity, Together, xAI and Hugging Face's hosted inference.

- **What stays open.** Sites whose pages or files research may read, such as `huggingface.co` or a provider's documentation. The list is a denylist, so a provider nobody listed, or an API that shares its site's name (`openrouter.ai`), is a rule's to deny.
- **The deployment's own model gateway** is not on that list. At a private address it is refused unless a policy names that exact host; a public name it also has is open to reads like any other until `admin_hosts` lists it. Do not list a host on which a project declares an MCP server, since the floor would refuse that server too; that project's research code cannot reach the host anyway, and another project can deny it with `http` and `git` rules, which leave MCP calls alone.
- **MCP servers** declared on a listed provider's host keep their own route. A Kubernetes helper sandbox takes the same floor, so an `oauth` connection cannot be discovered at one.

Agents can never change any layer. They can *propose* a project-policy change through the OpenShell policy advisor path (auto-approval off), and that proposal is an ordinary escalation.

The **pool ceiling** can list allowed and denied hosts, the MCP servers the pool may reach, and resource caps. A destination matching `deny_hosts` (wildcards included) is denied. When `allow_hosts` is present, a destination it does not match is denied, so `allow_hosts: []` permits none; omitting `allow_hosts` leaves destinations unrestricted at this layer. `mcp_servers` lists the MCP server names the pool may reach; an empty list permits none. A ceiling denial applies whatever the project policy's action would be. A key written without a value (for example `allow_hosts:` with every entry commented out) is an error rather than "unrestricted". A project's resource requests above a cap are reduced to the cap and reported.

The built-in floor covers loopback, link-local and unspecified addresses (including `0.0.0.0/8`); the AWS, Azure, GCP, Oracle, Alibaba and Tencent metadata endpoints, over IPv4 and IPv6; loopback aliases (`localhost`, `*.localhost`, `localhost.localdomain`, `ip6-localhost`); container-host names (`host.docker.internal`, `host.containers.internal` and similar); and the Kubernetes API service names. It recognizes these addresses inside IPv4-mapped, translated, NAT64, 6to4, Teredo and IPv4-compatible IPv6 forms. Each deployment adds its own administration endpoints (`admin_hosts`, names and addresses) and its own public addresses and prefixes (`owner_addresses`, IP addresses or CIDRs, at most 16), such as the host's global IPv6 prefix, the site's WAN address and the cluster's ingress addresses: the public ranges would otherwise admit them, so research code allowed a public `GET` could reach the owner's own public-facing services. An address within one, in any of those forms, is denied at the floor (`... is one of the deployment's own addresses`), whether the request names it or a name resolves to it, and is never admitted on demand. The policy middleware's and the worker's settings carry both lists; on Kubernetes the bundle's `[network]` gives `owner_addresses` and `site` writes it into both.

## Actions

| Action | Effect |
| --- | --- |
| `allow` | Proceed; logged |
| `alert` | Proceed; record a finding and notify |
| `escalate` | Hold only the affected operation; create a durable permission request; resume or safely retry on approval, block on denial or timeout |
| `deny` | Block; record the rule and reason |

Restrictiveness, from most to least: `deny` > `escalate` > `alert` > `allow`.

## Evaluation

The hard floor and the pool ceiling are applied first and cannot be overridden. Within the project policy, evaluation has two steps.

### 1. Classify the operation

Protocol-aware matchers first decide what a request *is*, before any generic HTTP rule sees it:

| Operation class | Recognized by | Governed by |
| --- | --- | --- |
| `package` | Requests to the package cache | `packages` |
| `git` | Git smart-HTTP service (`git-upload-pack` is fetch, `git-receive-pack` is push), whatever the HTTP method | `network.rules` with `operation: git` |
| `mcp` | MCP JSON-RPC from the agent runtime's client to a declared server, classified by JSON-RPC method and tool name | `mcp.servers` (the policy middleware, D98) |
| `http` | Everything else | `network.rules` with `operation: http` |

Generic `http` method rules never apply to `git`, `mcp` or `package` operations. This matters because both git fetch and MCP's Streamable HTTP transport send reads as `POST`. Without classification, a rule escalating every `POST` would also escalate those reads.

Git smart-HTTP is recognized from the request: `GET <repo>/info/refs?service=git-upload-pack` or `?service=git-receive-pack`, and `POST <repo>/git-upload-pack` or `POST <repo>/git-receive-pack` carrying a body and exactly git's own content type, without parameters (`application/x-git-upload-pack-request` or `application/x-git-receive-pack-request`). Any other POST is ordinary `http`, so a REST call whose path happens to end in `/git-upload-pack`, such as a "create file" API, stays a write. The discovery request of a push (`service=git-receive-pack`) already counts as a push. Dumb-HTTP git reads, and any other method, path or `service` value at a git endpoint, are ordinary `http` operations. Package operations are requests to the package cache, which the policy middleware classifies from the cache's URL layout ([package cache](PACKAGE-CACHE.md)); MCP operations are classified by the policy middleware, on the agent runtime's compiled `protocol: mcp` endpoints (D98). These are the only routes for that traffic. The policy middleware builds each request from OpenShell's evaluation message: method, URL, headers (Content-Type among them, but never the hop-by-hop Upgrade header, which OpenShell handles itself) and body, where `has_body` means at least one body byte. The library's `resolved` parameter takes the addresses a component is about to connect to, for components that resolve names themselves outside OpenShell; inside, a sandbox's names resolve to synthetic addresses, and the compiled endpoints carry the address checks instead. The floor (administration endpoints and owner addresses included), the pool ceiling's `deny_hosts` and the public/non-public rule then apply to every resolved address, in every form an address can take (`::ffff:10.0.0.5` is `10.0.0.5`). Rules that name an IP address match requests to that literal address; to block an address whatever name reaches it, list it in the pool ceiling's `deny_hosts`, and list administration endpoints in `admin_hosts` by address as well as by name.

A request that cannot be classified unambiguously is **denied**. That includes:

- a method not written in upper case (methods are case-sensitive), a protocol upgrade such as WebSocket, and a body on `GET`, `HEAD` or `TRACE`;
- user information in the URL (`user@host`, even empty) and a malformed authority;
- host names that are not ASCII (use the IDNA form), host names whose last label is all digits or `0x` hex without being a canonical IP address (`2130706433`, `0x7f.1`, `127.1`), brackets around anything but an IPv6 address, and IPv6 literals with a zone ID or an embedded IPv4 address (write the IPv4 address);
- invalid percent-encoding; an encoded `/`, `\`, `.`, `%` or NUL in the path; a decoded `?` or `#`; dot or empty path segments; a segment that begins with a space or ends with `.` or a space (some servers trim them); a soft hyphen, characters that Unicode normalization turns into path punctuation (a fullwidth `.` or `/`), or characters that Windows best-fit conversion turns into `/`, `\` or `:` (such as U+2215 division slash), and `::$` (Windows alternate data streams); and `;` path parameters (servers disagree on them);
- a repeated git `service` parameter.

The path checks allow a trailing slash. The query string is neither checked nor matched, except for the git `service` parameter.

### 2. Pick the rule

Every network rule names at least one host. A rule matches an operation of its class when every condition it states holds:

- **hosts**: an exact name or IP address matches only itself (case-insensitive; one trailing dot is ignored). `*.example.org` matches names with at least one more label (`a.example.org`, `a.b.example.org`), not `example.org`. `*` matches any host.
- **ports**: a rule without `ports` matches only the scheme's default port (443 for `https`, 80 for `http`). `ports: any` matches every port (D95).
- **paths**: prefixes compared segment by segment on the decoded path. `/v1/search` matches `/v1/search` and `/v1/search/x`, not `/v1/searchx`. The query string is ignored. Paths are case-sensitive.
- **methods** (`http`) or **git_service** (`git`): the request's method or service must be listed.

Among the matching rules the **most specific rule wins**, and ties go to the **most restrictive action**. When several rules tie, the `limits` of every tied rule apply, and an escalation takes the shortest tied timeout. Specificity is compared in this order:

1. host: exact host > wildcard host (`*.example.org`) > `*`;
2. between wildcard hosts, more labels after `*.` is more specific;
3. a longer matching path prefix (counted in segments) is more specific than a shorter one or none;
4. a rule that names methods (or a git service) is more specific than one that does not, however many it names.

Ports are a condition only; they do not make a rule more specific. When a rule lists several hosts or paths, the most specific one that matched counts.

So a narrow `escalate` or `deny` still overrides a broad `allow`, which keeps broad allows safe to write. A narrow `allow`, such as a read-only `POST` search API on one host, can override a broad "escalate all writes" rule. Operations that match no rule take `defaults.action`.

**Wildcards and defaults never grant non-public destinations.** Non-public means an IP address outside the public unicast space (private, shared/CGNAT, multicast, reserved and documentation ranges, IPv6 outside `2000::/3`, and IPv4 addresses embedded in IPv6), a single-label name (resolvers complete it with local search domains), or a name under a special-use or private-use suffix: `.local`, `.localdomain`, `.internal`, `.home.arpa`, `.lan`, `.home`, `.corp`, `.svc`, `.test`, `.example` or `.invalid`. When the winning rule names such a destination only through a wildcard (`*` or `*.suffix`), or no rule matches, an `allow` or `alert` outcome becomes `deny`; `escalate` and `deny` outcomes are unchanged. Allowing a non-public destination takes a rule that names it exactly. When the pool ceiling lists allowed hosts, it must name the destination exactly as well.

### Rule limits

`limits.max_url_bytes` bounds the length of the full URL, on `http` and `git` rules. When the winning action is `allow` or `alert` and the URL is longer than any tied rule's limit, the request is denied; it does not fall through to another rule. An escalation whose URL exceeds a limit is denied when it times out. This bounds how much data a read can carry out in its URL (threat T7). D95 leaves that out of scope, so the example sets no limits; the setting remains available.

### MCP calls

- The server must be declared under `mcp.servers`; calls to an undeclared server are denied. Server URLs must use `https` and are subject to the hard floor.
- `tool_prefix` declares a namespace prefix the server puts on every tool name, for a server that has one. Tool patterns then match the name without the prefix, and a tool without it is denied. crypto-research-mcp has none: it lists bare names such as `e-print-mcp_search_eprint` (lab 39, 2026-10-15).
- **Research code has no MCP access** (D98, 2026-10-26): every MCP operation from worker code is denied, and no research sandbox gets an endpoint to an MCP server. `mcp.proxy.worker_access` and `worker_tools`, which let worker code call tools through the MCP proxy (a section now named `mcp.limits`), retired with it: a policy may still say `worker_access: false` and `worker_tools: inherit`, the defaults, and one that sets `worker_access: true` or a `worker_tools` list is refused when it is loaded or added ("mcp.proxy.worker_access and worker_tools are retired with the MCP proxy"). A revision the policy store kept from before is read as if it set neither, so a sandbox bound to it keeps its policy; but the same file given to `policy add` again, for another project too, is refused, since that reads it as a new file. `sandbox-science-worker policy check --settings worker.toml` reads each project's revisions in force (the one granted to it last and those its environments are on) as `policy add` would and reports each it would refuse, with the reason and the retired settings to remove from the file; it changes nothing, and fails only for a revision that does not load at all. Run it after an upgrade, in the pool's worker container on Kubernetes. No example, test policy or document relied on worker access but the proxy's own.
- JSON-RPC methods: the protocol and discovery methods `initialize`, `ping`, `notifications/initialized`, `notifications/cancelled`, `notifications/progress`, `notifications/roots/list_changed`, `tools/list`, `resources/list`, `resources/templates/list`, `resources/read`, `resources/subscribe`, `resources/unsubscribe`, `prompts/list`, `prompts/get`, `completion/complete` and `logging/setLevel` are allowed. `tools/call` is decided by the tool rules. Every other method, including extension and task methods, is denied, and so are JSON-RPC batches. To JSON-RPC a message without an `id` is a notification, whatever its method. The policy middleware therefore refuses every message without one except the four `notifications/` methods above, so a `tools/call` without an `id` never reaches the tool rules, and it refuses those four with an `id`. The same holds for the characters the message is made of: the middleware reads the body as UTF-8, and refuses a request that says its body is anything else, since a server decodes it in the charset the request names ([policy middleware](POLICY-MIDDLEWARE.md#mcp-calls-sent-straight-to-a-server-d98-prototype)).
- `mcp.inspection` names patterns the policy middleware looks for in the answers of the agent's direct MCP calls (D98): `patterns: [{name, regex, action: alert | block, servers}]`, each replacing a shipped default or the deployment's pattern of the same name, and `defaults: false` to drop the shipped ones ([MCP traffic inspection](POLICY-MIDDLEWARE.md#mcp-traffic-inspection)).
- `mcp.limits.max_argument_bytes` (default `64Ki`) bounds the parameters of each request, as compact JSON: for `tools/call`, the tool name and its arguments; the policy middleware refuses a request over it. The agent's MCP client bounds every answer at 8 MiB, whatever the policy says ([MCP connectors](MCP-CONNECTORS.md#what-the-proxy-did-that-the-direct-path-does-not)). **The old name.** Until 2026-10-31 this section was `mcp.proxy`, named for the retired MCP proxy. A policy file or a stored revision that still says `proxy` loads as if it said `limits`: its `max_argument_bytes` is kept, its `max_response_bytes` and `binary_results`, which nothing reads, are dropped, and a policy that says both `proxy` and `limits` is refused. Nothing rewrites a policy file (it would lose its comments and change its digest); rename the section when you next edit the file. `sandbox-science migrate-mcp-config` rewrites the launcher's config, not policy files.
- Tool patterns may contain letters, digits, `_`, `.`, `/`, `-` and `*`, which is the only wildcard; a pattern must match the whole tool name. Method and tool names are case-sensitive. An exact name (without `*`) takes precedence over patterns. Otherwise the most restrictive list among the matching entries wins (`deny` > `escalate` > `allow`). The same pattern may not appear in two lists.
- A tool that no tool rule matches is decided by its [effect class](#effect-classes-d96-d97). A tool a rule matches takes the rule's action, unless an argument rule gives the call a class whose action is more restrictive: arguments that act on the world never pass under a name the rule allowed.

Tool names are matched as text, so a broad pattern can admit a tool that writes although its name looks like a read. `*search*` matches `firecrawl_search_feedback`, which submits feedback, and, with a prefix such as `crypto_research_mcp-`, every tool, since "research" contains "search". **Allow tools by exact name, and use patterns only to escalate or deny**: any allow pattern can admit a tool a later revision adds or a compound name such as `get_or_create_note`. Deny a server's configuration namespace as a whole (`portal_*`) with exact exceptions, and check the lists against the pinned revision's tool list; the library's tests do this for crypto-research-mcp, including a made-up tool, which must ask first. The retired MCP proxy also forwarded a `tools/call` only for a name in the server's latest complete `tools/list`; the native rules and the middleware decide by name alone, compared exactly (case-sensitive), so a tool the server does not advertise is decided as any other name ([MCP connectors](MCP-CONNECTORS.md#what-the-proxy-did-that-the-direct-path-does-not)).

### Effect classes (D96, D97)

Every `tools/call` resolves to one class, from a closed set:

| Class | What a call does | Shipped action | Widest grant (`max_grant`) |
| --- | --- | --- | --- |
| `read` | Fetches or computes and returns data; a fetch that fills a server's cache is a read (D95) | `allow` | `none` |
| `write` | Creates, changes or deletes state outside the caller (records, feedback, monitors run now) | `escalate` | `project` |
| `communicate` | Sends to people or systems, now or later (email, webhooks, notifying monitors) | `escalate` | `session` |
| `browse` | Drives a live browser or an autonomous agent that clicks, types or runs code | `deny`; `escalate` (`once`) once `browser_automation: enabled` | `none` |
| `admin` | Configures the server or rebuilds what all its users share (corpus refreshes, portal toggles) | `escalate` | `once` |
| `unclassified` | Unknown: a tool nothing classifies, without a read-only hint | `escalate`, never looser than `defaults.action` | `once` |

**Where the class comes from**, most authoritative first:

1. The policy's own `mcp.servers.<server>.classify`, a map of exact tool names (after `tool_prefix`) to classes.
2. The server's classification in force for the project: the project's accepted revision in the policy store when it has one, else the checked-in classification file that `mcp.servers.<server>.classification` names (`packages/policy/src/sandbox_science/policy/classifications/<name>/`). A project revision applies only where the policy names a classification for the server, and replaces the checked-in files for that project whatever their name ([MCP connectors](MCP-CONNECTORS.md#project-revisions)). A server added through the managed records names `classification: accepted` instead of a checked-in file ([managed connectors](specs/managed-connectors-and-skills.md), MC-32): only the project's accepted revision classifies it, and while the project has none it **serves listings only**: its fence admits a session's methods and the listings (`initialize`, `ping`, `notifications/*`, `tools/list`, `resources/list`, `resources/templates/list`, `prompts/list`) and no tool name, and the middleware denies every other method, every `tools/call` among them, whatever its tool rules, `classify` entries or hints say, and passes its listings whole, for its client to report and an admin to draft from ([MCP connectors](MCP-CONNECTORS.md#classification-files)).
3. The server's declared hints, from the latest complete `tools/list` the enforcing layer has read: `readOnlyHint: true` (without `destructiveHint: true`) is `read`; `destructiveHint` or no hint is `unclassified`. The policy and the file win over hints.
4. Otherwise `unclassified`.

**Argument rules** in the classification file give a call another class when an argument is set (`present: true`: not null, false or empty) or has a value (`equals`, compared by type, so `1` is not `true`), by a dotted path into the arguments: `firecrawl_scrape` is a `read`, but `browse` with `actions` and `write` with `profile.saveChanges: true`. An argument rule wins over the tool's base class, whichever source gave it. When several apply, the one whose class the policy treats most restrictively wins (by action, then by the narrower grant).

**Actions and ceilings.** `mcp.effects` sets each class's `action` (`allow`, `escalate` or `deny`; `alert` proceeds with a recorded finding) and `max_grant` (`none`, `once`, `session` or `project`) for every server, and `mcp.servers.<server>.effects` for one; a class neither names takes the shipped default above. A grant ceiling applies only to `escalate`. `browse` settings need `mcp.browser_automation: enabled`; while it is `disabled`, the default, every browse call is denied. Each decision carries its class and, for an escalation, the ceiling, which the proxy's and the middleware's records keep; the workspace offers and accepts no grant wider than the ceiling a held request carries, and an `unclassified` call none wider than once ([grants](MCP-CONNECTORS.md#grants)).

### Lockdown modes (D95)

`lockdown`, set by the admin, narrows a project whatever its rules say:

```yaml
lockdown:
  network: allowlist                                   # or open-reads (the default)
  hosts: [eprint.iacr.org, "*.arxiv.org", 192.0.2.0/24] # names, *.domains, address ranges
  unlisted: deny                                       # or escalate
  mcp: locked                                          # or declared (the default)
```

- **`network: allowlist`.** HTTP and git requests reach only a listed host: an exact name or address, a name under a `*.suffix` (not the suffix itself; list both for a domain), or an address in a range. Any other host gets `unlisted`, `deny` or `escalate` (with the policy-wide timeout, denying on timeout), as `lockdown.network`, before any rule; a listed host is then decided by the rules as usual, so the allowlist never widens them. The package cache and MCP servers have their own routes and are not affected.
- **`mcp: locked`.** Only tools the policy names are callable: those in the server's classification file or `classify`, or named exactly in `tools.allow` or `tools.escalate`. A tool a server adds is denied (`lockdown.mcp`) until it is named, whatever its hints. Under `declared`, a new tool takes its class.
- **Both layers.** The library decides both modes, and the compiler gives OpenShell no more: under an allowlist, endpoints name only listed hosts that some rule reaches, wildcard endpoints come from the listed domains, and admission on demand admits an unlisted host only when unlisted hosts escalate; under `locked`, MCP endpoints admit exact tool names only, never patterns.

### Packages

Packages come from seven ecosystems through the package cache: `pypi`, `conda`, `cargo`, `go`, `npm`, `opam` and `hackage` ([package cache](PACKAGE-CACHE.md)). Each has an entry in `packages` with an `action`.
- **Package files and index lookups.** The `action` applies to package files. An index lookup (a version list, conda's repodata, Go's checksum database, opam's repository index, Hackage's signed metadata and index) installs nothing, so it is allowed unless the action is `deny`. An escalation therefore asks about the install, not about the index reads that the solver needs first.
- **Unlisted ecosystems.** An ecosystem without an entry takes `defaults.action`, by the same rule. Unconfigured conda allows only the `conda-forge` channel.
- **conda channels.** A request for a channel that `packages.conda.channels` does not list is denied, whether it is for an index or a package file.
- **Names.** Names are compared in normalized form: PEP 503 for PyPI, and lowercase with `_` read as `-` for crates. opam's archives name no package: opam fetches them by digest from the repository's archive cache, so the policy decides them by ecosystem alone. An escalation records the digest and, when the policy middleware can ask the package cache, the packages that the cache's copy of the opam index lists for it ([policy middleware](POLICY-MIDDLEWARE.md), "Results").
- **opam decides only the cache's route.** When the cache does not deliver an archive, opam downloads it from the archive's own URL, most often on GitHub, then from Software Heritage. That happens when opam.ocaml.org lacks the archive (404), and also when the middleware denies or escalates the request (403). Those downloads are ordinary HTTP, which the network rules decide. So `packages.opam` set to `escalate` or `deny` holds only if the rules also deny or escalate GETs to the archives' hosts; under rules like the example's, opam installs from GitHub and leaves a pending escalation that gates nothing. With `deny`, opam cannot read the index through the cache either, but an opam root that already has one (from a base image, or opam-repository fetched with git) still installs that way. The OpenShell compiler reports a `packages.opam` action that is not `allow` (an unset one takes `defaults.action`) while GETs to such archive URLs would proceed.
- **Pool ceiling.** The ceiling applies to the registries each ecosystem fetches from, so a pool that forbids those hosts gets no packages.
- **Go module origins.** The Go module proxy fetches a module it lacks from the module's origin, so a Go module request, including a checksum-database lookup, is also decided as a read (`GET`) of the origin host under the network rules. The more restrictive of the two decisions applies. Otherwise a lookup for a made-up module would send data to a host the rules forbid.
- **Other routes.** Registries are reachable only through the cache. The floor denies their hosts for generic HTTP, including known aliases and mirrors (`registry.npmjs.com`, `unpkg.com`, `test.pypi.org`, `prefix.dev`, `opam-4.ocaml.org`, `hackage-origin.haskell.org`, the mirrors in Hackage's signed mirror list, Stack's `casa.stackage.org`, and every host under `pythonhosted.org`, `anaconda.org`, `prefix.dev`, `crates.io` and `opam.ocaml.org`). One Hackage mirror is a bucket on a shared object store, so only its path is reserved (`objects-us-east-1.dream.io/hackage-mirror`). The list is a denylist, so a mirror nobody listed is a rule's to deny. Installs straight from version control (`pip install git+https://…`, Cargo and npm git dependencies, Go without a proxy, `opam pin` from git) are ordinary git and HTTP requests: the network rules decide them, not `packages`. So are the downloads opam makes itself when the cache does not deliver an archive (see above).
- **Other requests.** Any request to the cache that is not a GET or HEAD of a path in its layout is unclassifiable and denied. That covers search, audit, publishing and logins. A range request (cabal updates Hackage's index with one) is decided like any other GET, by its path.
- **AGPL exceptions.** The provisioning tool refuses an install whose resolved packages include one licensed under the GNU Affero GPL ([licensing](LICENSING.md)), unless `packages.agpl_exceptions` names it: lists of package names per ecosystem, `conda` and `pypi`, PyPI's in their normalized form (`{conda: [pymupdf], pypi: [pymupdf]}`). The middleware does not read it: it applies to the tool's decision before anything downloads ([worker](WORKER.md#provisioning-operations), Conda provisioning CP-9).
- **A provisioning operation's grant.** When the `packages` action escalates files of a resolved install, the provisioning tool asks once for the whole set, and an approval lets exactly those files download to that sandbox under that revision, until the operation ends ([policy middleware](POLICY-MIDDLEWARE.md#permission-requests)).

### Credentials

Worker-visible credentials are OpenShell providers: a sandbox holds only placeholders, and OpenShell substitutes the real value when a request leaves (D57). Each entry in `credentials.providers` names the provider, its OpenShell profile and the `hosts` its credential may reach:

```yaml
credentials:
  providers:
    - name: github-readonly
      profile: github-token
      hosts: [api.github.com, github.com]
```

- **Hosts.** Every provider needs at least one. Each is an exact host name: no wildcards, which would send the credential to every match, and no IP addresses. A host belongs to one provider at most, because OpenShell binds one credential per endpoint.
- **Port 443 only.** The compiler binds the credential to each host on port 443, and OpenShell refuses a request that carries the placeholder anywhere else. OpenShell substitutes the credential there whatever the transport, so the middleware refuses requests that OpenShell reports as plain HTTP (`credential_unencrypted`). OpenShell reports plain HTTP as `http` on its tunnel path too since v0.1.5; see "Residual risks".
- **Credentialed requests.** A request to one of these hosts, on any port, may carry the credential, and counts as credentialed under "Escalation timeout". Requests to other hosts cannot carry it.
- **Profiles and attachment.** The provider's profile must have no endpoints of its own ([example](../examples/openshell/profiles/github-token.yaml)), so that the project policy, not the profile, says where the credential goes. OpenShell enforces this only for providers that a binding names. The worker therefore creates each sandbox with exactly the providers the policy lists, after checking that each is registered under a profile without endpoints ([worker](WORKER.md#environments)). OpenShell would bind any other provider to its profile's endpoints, and the middleware would not count requests there as credentialed.

### Escalation timeout

`escalation.timeout` sets how long a request waits for an answer (default `30m`). When it expires, the request is denied: the policy-wide `escalation.on_timeout` must be `deny`. A rule can override the timeout for itself. Reads never deny on a timeout (D95): under a rule that only reads, meaning an `http` rule whose `methods` are all `GET` or `HEAD`, or a `git` rule for `upload-pack`, a timed-out request proceeds as an `alert`, with a recorded finding, never silently, unless the rule sets `on_timeout: deny` (for a host that must wait for an answer, such as a dataset host under D97). Only such rules may set `on_timeout: allow`, which is their default; a rule that can hold a write denies on timeout. Unmatched requests take the policy-wide setting, so an allowlist policy whose default escalates keeps every other host waiting. A request whose URL exceeds a limit is denied on timeout regardless, and so is one to a non-public destination that the rule names only through a wildcard, since a wildcard never allows one. So is a request to a host that a provider credential is bound to ("Credentials"), unless the rule also sets `allow_credentialed: true`: a credentialed read acts with the user's identity, so it proceeds unanswered only where the policy says so, endpoint by endpoint. When escalate rules tie, the request proceeds as an alert only if every one of them permits it, including `allow_credentialed` for a credentialed request. MCP tool escalations use the policy-wide setting.

Other work continues while a request waits (`hold_scope: operation`). A denied or timed-out request is not retried automatically. The policy middleware keeps each escalation as a permission request that the user answers in the workspace's chat, or an operator on the command line, and applies the timeout when the request is retried ([policy middleware](POLICY-MIDDLEWARE.md#permission-requests)). Research code's network requests are granted per host for reads (`project` at most) and once for anything else; a package install for its sources (`project` at most) (D97).

### Policy file format

Policy and ceiling files use a strict YAML dialect, so that what a reviewer reads is what is enforced. Explicit tags, aliases, merge keys and duplicate keys are errors. Mapping keys are text, and every key has a value: a key written without one (for example with its value commented out) is an error, never "off". Numbers are plain decimals (YAML 1.1 would read `0443` as 291 and `1:20` as 80), booleans are `true` or `false` (not `yes` or `on`), quoted values are not converted (`"yes"` is not true), and dates must be quoted. Double-quoted strings may not use backslash escapes. So that nothing hides from someone reading the file in an editor or diff: every value fits on one line (a quoted string cannot swallow lines that look like settings), and block scalars (`|`, `>`) are not used; settings are ASCII, while comments may use other scripts; lines are at most 160 columns wide (wide characters count twice) and indented at most 48 columns; a run of four or more spaces inside a line is allowed only to align a comment; a value containing `#` must be the last thing on its line, or the rest of the line would read like a comment; and tabs, blank-looking characters (such as U+2800 or Hangul fillers) and whitespace other than the ASCII space are rejected. Positions of values and comments come from PyYAML's own scanner, so the check sees the file exactly as it is parsed. Numbers must be finite. Invisible and bidirectional formatting characters, Unicode line and paragraph separators and stray carriage returns are rejected; a leading byte-order mark and CRLF line ends are accepted. Path prefixes are printable ASCII. `memory` and `workspace_disk` must be positive.

### Background job resources

`wall_time` bounds each shell call and cell: the worker cuts a call's time limit (120 s unless the call gives one) to it, and the call ends `timed_out` there. It bounds package installs too (CP-14), but not the sandbox's lifetime. Background shell jobs (D83) have limits separate from it:

| Resource | Default when omitted at both layers | Meaning |
| --- | --- | --- |
| `job_wall_time_default` | `24h` | Job limit when the request omits its time limit |
| `job_wall_time_max` | `7d` | Largest explicit job limit; also bounds the default |
| `jobs_per_session` | 4 | Active accepted jobs per project/session, including queued jobs |
| `jobs_per_environment` | 8 | Active accepted jobs in an environment, across sessions |
| `job_profiles` | none | The worker's job profiles a job may name for a sandbox of its own (D93); the list is the grant, and the ceiling's list, if any, the profiles it permits |
| `job_sandboxes` | 0 | Job sandboxes of the project creating, preparing, running or collecting at once; 0 keeps the feature off |
| `child_profiles` | the project's own | The worker's child profiles a project's child environments may have; the list is the grant, and the ceiling's list, if any, the profiles it permits. Unset, only the project's delegation setting's `child_profile` (or the pool's default) |
| `child_environments_max` | 2 | Child environments of the project at once, delegated runs' own environments ([child environments](specs/child-environments.md), CE-9); 0 turns them off whatever the project's delegation setting says |

The pool ceiling clamps each project value; an omitted project value takes the pool's
value. Durations are positive whole-second policy strings and cannot exceed seven days.
Concurrency limits are strict positive integers, at most 1,024. If the default exceeds
the effective maximum, the worker uses the maximum. A request can ask for a shorter
positive limit; requesting more than the maximum is refused, as is exceeding either
concurrency bound. `wall_time` does not shorten a job's separate limit. Limits are
checked when a job is accepted; policy changes do not silently rerun or shorten existing
jobs. The same sandbox policy, network path and environment resource limits apply.

### Monitors

Threshold rules, such as egress volume, live in `monitors`, not in `network.rules`. They never decide whether an operation may proceed; they add findings when usage crosses a threshold. A threshold written as an access rule could never fire: every access rule that matches the same traffic outranks a rule that names no host or method. The example sets none (D95); D103's rate and shape rules (`detection`, below) take their place.

### Detection (D103)

`detection` sets the thresholds of the detect-and-hold rules the policy middleware applies to each session's outward calls ([detect and hold](POLICY-MIDDLEWARE.md#detect-and-hold-d103)). A rule that fires holds the session's calls until the user clears the hold in the workspace or stops the session; an action-like GET asks on its own. Each field is optional; the defaults are generous, since about 1,000 calls a day is normal and velocity and shape matter more than totals:

```yaml
detection:
  enabled: true              # false: no rule counts or holds; a hold already open stays
  host_rate_per_second: 5    # more than 5 a second to one host, sustained over ...
  host_rate_window: 1m       # ... this window (more than 300 calls), holds
  distinct_hosts: 60         # more than 60 hosts ...
  distinct_hosts_window: 10m # ... within 10 minutes
  same_url: 100              # one method and URL more than 100 times within shape_window
  sequential_ids: 50         # a run of more than 50 paths whose last number steps by one
  failures_per_host: 30      # more than 30 failed responses or refusals from one host
  shape_window: 10m
  denials: 20                # more than 20 refusals ...
  denials_window: 5m         # ... within 5 minutes
  daily_calls: 20000         # more than 20,000 calls of the project in a UTC day
  action_urls: true          # a GET whose URL reads as an action asks on its own
```

Counts are positive integers and windows positive durations. The settings apply per project policy, so a project that crawls on purpose can raise them, and a revision takes effect for the calls decided under it.

## What the permissive default allows

The shipped example follows D95: reads are free and recorded, effects are gated.

- **Freely allowed:**
  - package installs from PyPI, conda-forge, crates.io, the Go module proxy, npm, opam.ocaml.org and Hackage through the package cache;
  - `GET` and `HEAD` to any public host, on any port (`read-only-web`, `ports: any`);
  - git clone and fetch (`upload-pack`) from any public host, on any port (`git-fetch`; classified as `git`, so its `POST` requests are not caught by the HTTP write rule);
  - reviewed read-only `POST` endpoints: Semantic Scholar's paper and author batch lookups and recommendations, and arXiv's query API, each cited in the example. Crossref, OpenAlex and DBLP search with `GET`. No GraphQL endpoint is listed: queries and mutations share one path, which a rule cannot tell apart;
  - crypto-research-mcp's `read` tools, by its checked-in classification, and writes to the project's shared data, with conflict checks.
- **Pre-admitted:** research destinations (ePrint and IACR, arXiv, Zenodo, Hugging Face, DBLP, NIST CSRC, Crossref, OpenAlex, Semantic Scholar, `doi.org`) and code sources (GitHub, GitLab, gitlab.inria.fr, Codeberg, Bitbucket, SourceForge, the GNU, GMP, FLINT and Sage download hosts) are named in `research-hosts` and `source-hosts`, so a sandbox resolves them without admission on demand. Each costs one endpoint (about 4 KiB) of the sandbox policy's size, which also bounds the hosts admitted on demand ([worker](WORKER.md#admission-on-demand)). The library behind crypto-research-mcp (`library-mcp_paper_file`) hands out signed links to a paper's PDF or text on a file host of the deployment's own, which the example does not name: an operator who wants agents to download library PDFs into a sandbox lists that host (`<library-files-host>`) in `research-hosts`; otherwise it is admitted on demand under `open-reads` and refused under `allowlist`.
- **Asks first:** any other `POST`, `PUT`, `PATCH` or `DELETE` (`external-writes`), git push (`git-push`), MCP calls of the `write`, `communicate`, `admin` and `unclassified` classes (feedback, monitors, refreshes, a crawl with a webhook, a tool a new revision adds), and anything unmatched, such as a write on a non-default port. These deny on timeout.
- **Never:** MCP server configuration tools (`portal_*`, but `portal_list_servers`), browser automation (Firecrawl `interact` and `agent`, page `actions`) until `browser_automation: enabled`, plus the hard floor; non-public hosts unless a rule names them.
- **Not set:** URL limits and egress-volume monitors. Both remain available to a policy that wants them.

This deliberately relaxes the earlier review proposal (D44) that unknown destinations should never be reachable without approval. The primary threat is agent overreach, which shows up as side effects, and those still escalate; effects that a `GET` triggers are reviewed after the fact from the record (D95).

### Code egress by binary (D97)

D97 as first decided let research code fetch from the source hosts with git, pip, conda, cargo, go, npm, opam and cabal, and asked first when other programs (curl, python) reached the same hosts. The compiled policy cannot express that cleanly, so D97 is amended (2026-10-24): code egress is decided by host, and under D95 those reads are allowed for every program, while writes and pushes still ask whatever the program. Why binaries cannot decide it:

- OpenShell's network rules only admit: every rule that matches a connection adds access, and a program a rule does not list is refused at connection, with no request for the middleware to escalate. So "other programs escalate" can compile only to "other programs are refused".
- A rule's `binaries` match the program that connects or any of its ancestors. Every research process descends from the sandbox's executor, a Python interpreter, so listing Python, as pip and conda need, admits every program.
- pip and conda run as Python and npm as Node: by executable, `pip install` and `python fetch.py` are the same program. Native tools (git's `git-remote-https`, micromamba, cargo, go, opam, cabal) are distinguishable.
- The policy middleware receives the requesting program and its ancestors (`RequestContext.originating_process` in OpenShell v0.1.14), so a middleware-side rule could escalate by program for the native tools, with the same interpreter limit. That needs a `binaries` match condition in this library and an owner decision on the interpreters.

## Mapping to enforcement

The compiler in `sandbox_science.policy.openshell` (D69) produces OpenShell policy, the same for v0.1.12 and v0.1.14, for two kinds of sandbox. The rendered examples are in [examples/openshell](../examples/openshell), generated from the example policy and [targets.yaml](../examples/openshell/targets.yaml).

- **Research sandboxes.** OpenShell's own proxy carries their HTTP and git traffic. It terminates TLS, normalizes requests, checks addresses, injects provider credentials and logs.
  - **Admission.** A sandbox can resolve only the host names an endpoint names: OpenShell's policy DNS answers for nothing else, and VM sandboxes have no other route. So the compiled policy names hosts.
    - Every host that a rule which could allow a request names exactly gets an endpoint. In a policy that reaches hosts it does not name, endpoints for public hosts are limited to public address ranges (`allowed_ips`), as the library's wildcard rule allows only public destinations. Hosts that are not public, such as a LAN name or address a rule names, get endpoints without them, as the library's exact-host rule allows.
    - A `*.suffix` rule becomes OpenShell's `**.suffix`, with the same ranges. OpenShell needs three labels in a wildcard host, so `*.org` cannot be named and the compiler reports it.
    - **Admission on demand** (D69). `*` rules and a non-deny `defaults.action` reach hosts nobody can name in advance.
      - OpenShell refuses the first connection to such a host and drafts a proposal for it.
      - The worker reads the drafts of the sandboxes it manages. It admits a host when all of these hold:
        - the host is public and not a platform service host;
        - the port is one the policy admits;
        - some request to the host there could be allowed or escalated. URL limits are left out of this check, so under a very small `max_url_bytes` a host can be admitted whose every request is then denied.
      - An admitted host is named in a new compilation of the same revision, with the public ranges.
      - An `http` deny rule alone does not keep a host out under a non-deny default: git requests to it still take the default. To keep a host out, deny it for `git` as well, or deny by default.
      - It never approves the draft. It rejects it, giving its decision as the reason ([worker](WORKER.md#admission-on-demand)).
      - **Other ports.** Endpoints list their ports: 80, 443 and every port a rule names. Under a `ports: any` rule (D95) the worker admits another port of a host the same way, as a `host:port` entry that adds the port to that host's endpoint, never one of OpenShell's control-plane ports.
      - Addresses are admitted the same way.
      - In [lab 10](../.agents/docs/agent-reports/babbage-openshell-lab-10-2026-10-11.md), a host was reachable 9 to 20 s after the first refused connection. Hosts a rule names exactly skip this, which is why the example names research and source hosts.
  - **The policy middleware** is attached to every host (`**`, `fail_closed`). OpenShell calls it for each admitted request, after its network rules and before injecting credentials. The middleware applies this library to the request, so every rule in this file is enforced exactly, including requests to hosts that providers admit. [Policy middleware](POLICY-MIDDLEWARE.md) describes the service.
  - **Escalations** are denied with the reason code `approval_required` and recorded as pending requests; the agent retries after approval.
  - **Platform services** are inspected endpoints behind the middleware too. The compiler writes each service's host and port into the middleware's config.
    - The package cache: OpenShell admits only reads to it, and accepts the `%2F` in npm's scoped names. The middleware decides its requests as package operations.
    - Other ports on a service host are denied.
    - Nothing is excluded from the middleware, because OpenShell selects middleware by host alone: excluding a service host would take every port on it out of the middleware.
  - **Service hosts.** Platform services must have private addresses, so that no endpoint for a public host reaches them. A single-host deployment (the VM driver) runs them at `host.openshell.internal` on different ports. The floor keeps project rules away from that name, which would otherwise reach every service on the gateway host.
  - **Reserved hosts.** The compiler does not admit hosts the library always denies (registries, model providers' APIs, declared MCP servers' hosts, platform service hosts), even when a rule names them, so that the middleware is not the only barrier. A rule's wildcard over a wider domain (`*.googleapis.com`) still covers such a host there, and the middleware alone refuses it.
  - **Provider credentials.** Each host in `credentials.providers[].hosts` gets an endpoint on port 443 with `credential_binding` to its provider. Other egress endpoints for the same host leave port 443 out.
    - The endpoint has the path selector `/**`. That makes it more specific than the wildcard endpoints that also admit the host on port 443. OpenShell therefore selects it for the host's requests there, and does not require the endpoints to agree on the binding. It repeats their address ranges, on which overlapping endpoints must agree.
    - Profiles therefore carry no endpoints. A profile that names a host, as OpenShell's example profiles do, would be refused beside the compiled endpoints for its host unless it repeated the compiler's address ranges exactly ([lab 2](../.agents/docs/agent-reports/babbage-openshell-lab-2-2026-10-10.md), where the user chose this arrangement).
    - The middleware decides each request to these hosts like any other. OpenShell substitutes the credential afterwards, only there.
    - Some hosts are not bound, and are reported:
      - hosts the floor, the pool ceiling or a platform route rules out;
      - non-public hosts;
      - in a policy without wildcard rules and with a `deny` default, hosts that no allowing or escalating rule names, since such a policy admits nothing else.
  - **Filesystem.** OpenShell's Landlock baseline lets sandbox processes open only system directories, `/tmp`, `/dev/null`, `/dev/urandom` and the workdir. Its supervisor adds those baseline paths to a sandbox with network rules only where they exist on the supervisor's own host; with the macOS VM driver that host is macOS, which has no `/lib` or `/proc`, so Mac sandboxes could not read `/proc` (Mac test, 2026-10-21). Every compiled document (research, orchestrator and the agent's MCP egress) therefore lists the baseline itself: `/usr`, `/lib`, `/etc`, `/proc`, `/var/log` and `/dev/urandom` read-only, `/tmp` and `/dev/null` read-write. OpenShell's `/app` is left out because the images lack it. A research sandbox's section also has the devices research code needs: `/dev/ptmx` and `/dev/pts` for pseudo-terminals (Sage's pexpect interfaces to GAP, gp and Singular), `/dev/shm` for Python's `multiprocessing`, and `/dev/zero`, `/dev/full`, `/dev/random` and `/dev/tty` ([lab 5](../.agents/docs/agent-reports/babbage-openshell-lab-5-2026-10-11.md)), `/opt/sandbox-science-frozen` and `/opt/sandbox-science-base` read-only, where the research images keep their frozen trees and their base environment ([images](IMAGES.md#prefix-layout)), and `/sys/fs/cgroup` read-only, the sandbox's cgroup, whose CPU limit joblib's loky and other CPU-count code read to size their worker pools (where a cgroup namespace gives the sandbox the file, loky fails if Landlock refuses it; [images](IMAGES.md#openshell-filesystem-paths)). No section may make any of these paths, a directory above one or a path inside one, writable: the images' trees are the platform's, and a cgroup's files can be writable by their owner, which would let research code change its own limits. The orchestrator's and the MCP egress sections get none of them. The targets file's `sandbox.filesystem` adds paths the deployment's image provides outside the workdir, such as a Conda prefix (D48).   - **Landlock.** Every compiled document sets `landlock: {compatibility: hard_requirement}`. OpenShell's default, `best_effort`, logs a warning and starts the sandbox without filesystem restrictions when the kernel lacks Landlock or applying the ruleset fails; `hard_requirement` refuses to start it. A listed path the image lacks is skipped in either mode, since the sandbox applies the rules as its own user; that only narrows what the sandbox may open (observed on the Mac with v0.1.5).
  - **Revisions.** OpenShell fixes the filesystem and Landlock sections when it creates the sandbox. It refuses a revision that removes a filesystem path or changes the Landlock section. A revision therefore carries both sections as the sandbox reports them (`openshell policy get --base`, then `OpenShellPolicy.with_static()`); a sandbox created before compiled documents had a Landlock section keeps none.
- **The orchestrator's sandbox** (Z2 in the threat model) gets inspected endpoints for the worker API and, when configured, the model gateway, and a relayed one (`protocol: tcp`) for the control capability service, whose channel is a WebSocket that OpenShell 0.1.8 and later refuse on a `rest` endpoint, all for the harness's interpreter only, and on the Kubernetes bundle's direct path the MCP egress below (on a host, each project's connector sandbox has it instead, beside control's connector listener alone: `compile_connector`, [connector sandboxes](specs/connector-sandboxes.md)). No project policy or middleware applies: its egress is fixed platform services (`compile_orchestrator()`, the targets file's `orchestrator`). The model gateway's endpoint admits only the routes the runtime calls, under the path of the gateway URL (`model_gateway_path`, `/v1` by default; the launcher takes it from `[model] url`): `POST` to `/chat/completions`, `/responses`, `/messages` and `/embeddings`, and `GET` (and so `HEAD`) to `/models` and `/model/info` (`GATEWAY_ROUTES`). Every other request, such as LiteLLM's key, user, MCP and administration routes, OpenShell refuses with `403` before it reaches the gateway. The gateway is never relayed (`relay_tls`), since a relayed connection carries no route rules. In [lab 7](../.agents/docs/agent-reports/babbage-openshell-lab-7-2026-10-11.md) the harness ran there and reached the worker API, but not the package cache or the internet. In [lab 13](../.agents/docs/agent-reports/babbage-openshell-lab-13-2026-10-11.md) a caller there reached the (since retired) MCP proxy in its own sandbox the same way. Its `filesystem` entry names paths the harness's image provides outside the workdir, such as the prefix `/opt/sandbox-science` of the orchestrator image ([images](IMAGES.md#the-orchestrator-image)) and of the minimal image that [lab 9](../.agents/docs/agent-reports/babbage-openshell-lab-9-2026-10-11.md) used.
- **The agent runtime's MCP egress** (`compile_agent_mcp`, D98; the MCP proxy's sandbox had the same endpoints until it retired) gets one inspected `protocol: mcp` endpoint per declared server, in `enforce` mode, with the server URL's path as an exact selector, and the policy middleware for those hosts. A server named by host name may resolve only to public addresses, less those the floor and the pool ceiling deny (`allowed_ips`): in an OpenShell sandbox a client sees only synthetic addresses for names ([lab 13](../.agents/docs/agent-reports/babbage-openshell-lab-13-2026-10-11.md)). A server named by address keeps that address alone. It is merged into the orchestrator's sandbox policy above, for the runtime's interpreter only, or, on a host, into each project's connector sandbox policy, compiled for that project from its policy revision in force (`compile_connector_egress`).
  - **Methods and tools.** The MCP protocol methods are allowed explicitly, as OpenShell requires. Allowed tools are listed by exact name or pattern, and deny entries are added only to carve exceptions out of allow patterns, since OpenShell denies everything else. A classified tool no tool rule names is admitted by exact name as the most permissive class its calls can have allows it, since native rules cannot read arguments: `firecrawl_scrape` is admitted, and the library refuses a call of it with `actions`. A tool the policy does not classify is admitted only by a rule, so one a later listing hints is read-only is denied at this fence (stricter). Under `mcp: locked` only exact names are compiled.
  - **Escalated tools** the policy escalates by name are admitted at this fence, and the policy middleware holds each call for approval; tools escalated only by the default action stay denied. Approved grants are not compiled in one by one yet.
  - **Revision.** `revision`, when it names an MCP protocol revision, limits the endpoint to that revision.
  - **Credentials.** `oauth` and `bearer` servers, and `headers` servers that name a single provider, are bound to it with `credential_binding`.

Wherever the compiled policy differs from the project policy, it is stricter, and the compiler reports it. A randomized test checks that the compiled tool rules never admit a tool the library would not allow. For example, OpenShell's `*` stops at a `.`. So whenever deny patterns exist, allow patterns admit only names whose part after the prefix has no dot, and a prefixed pattern never admits the bare prefix.

The middleware path has these limits, checked against a real gateway on babbage ([lab report](../.agents/docs/agent-reports/babbage-openshell-lab-2026-10-10.md)):

- **Body size.** A request body larger than the middleware's registered `max_payload_bytes` (at most 4 MiB) is blocked, so larger uploads fail.
- **Names, not addresses.** The middleware sees host names, not resolved addresses. So in a policy that reaches hosts it does not name, the `allowed_ips` of endpoints for public hosts carry the address checks. They hold the public address ranges, less every address the library denies whatever the name:
  - the floor's metadata addresses, such as Azure's 168.63.129.16;
  - the deployment's `admin_hosts`, which the worker's settings list too;
  - the deployment's `owner_addresses`, whole prefixes as listed;
  - the pool ceiling's denied addresses;
  - MCP servers declared by address.

  A name a sandbox chooses, such as one under a wildcard DNS service, cannot reach these. Overlapping endpoints must agree on the ranges, so a wildcard's endpoint and those of the hosts under it carry the same ones. That is stricter than the library's exact-host rule, which allows a public name a rule names exactly to resolve to a private address. A policy without wildcard rules and with a `deny` default keeps that rule; there, and for LAN hosts a rule names exactly, the name is trusted as the library trusts it, and the middleware cannot check where it resolves.
- **WebSockets.** The library does not support upgrades, so the middleware denies the upgrade request and, as a second check, every WebSocket preflight.
- **DNS.** Wildcards over a top-level domain cannot be named. Hosts reached only through `*` rules or the default become reachable once the worker admits them, so the first connection to each fails (see Admission above).
- **Policy reloads.** Each admission is a new compilation. Since OpenShell 0.1.11 a sandbox that loads one keeps a connection open when the new rules treat it exactly as the old ones did (its endpoint, and the middleware's configuration, which names the policy revision), so an admission of another host leaves transfers in progress alone; through 0.1.10 every reload closed every connection. A new policy revision still closes each connection the middleware decides, and so does a compilation that changes or drops the connection's own endpoint. In lab 10, Python's line-by-line reading of a cut chunked response even ended without an error. Clients that retry recover; check downloads by length or checksum.

| Policy element | Enforced by |
| --- | --- |
| Hard floor | OpenShell blocks loopback, link-local and unspecified addresses itself; the middleware applies the rest by name (metadata and gateway-host names, administration endpoints, MCP hosts, package registries, model providers' APIs), and the compiled address ranges leave out the floor's, the ceiling's, the administration endpoints' and the owner addresses' public addresses |
| `network.rules`, ceiling host lists, URL limits, the public/non-public rule | The policy middleware, with this library, behind OpenShell's admission endpoints and address checks; other ports of `ports: any` rules once admitted on demand |
| `mcp.servers.*.tools`, effect classes, argument rules, `mcp.effects`, protocol methods | The policy middleware, with this library (D98). OpenShell enforces declared servers, methods and tools by name on the agent runtime's `protocol: mcp` endpoints. `worker_access` and `worker_tools` are refused: research code has no MCP access |
| `lockdown` | This library at every layer; the compiled endpoints name only listed hosts and exact tool names |
| `mcp.servers.*.auth` | OpenShell providers bound with `credential_binding`, and later the connector auth service for OAuth servers; crypto-research-mcp uses a Cloudflare Access service token in `headers` mode ([MCP connectors](MCP-CONNECTORS.md), D66, D67) |
| `credentials.providers` | OpenShell providers (D57) with profiles without endpoints; the compiled policy binds each credential to its `hosts` on port 443, and OpenShell injects it there after the middleware has decided |
| `escalate` | A denial with `approval_required` and a durable permission request ([policy middleware](POLICY-MIDDLEWARE.md#permission-requests)); the agent retries after approval |
| `alert`, `monitors` | Middleware findings and request records |
| `packages` | The policy middleware, with this library, for every request to the package cache; registries are reachable only through the cache ([package cache](PACKAGE-CACHE.md)) |
| `resources` | Capped by the pool ceiling. `cpu` and `memory`: the sandbox Pod's limits, only where the pool places sandboxes on Kubernetes ([worker](WORKER.md#environments)); the VM driver applies neither. `pids` and `workspace_disk`: not enforced, since a Kubernetes node's PID limit and the workspace claim's size are the same for every sandbox: OpenShell has no process limit per sandbox, and the size it takes for one sandbox's claim since 0.1.13 is not set here. The compiler reports each of these four limits a pool cannot apply, and the worker logs them when it admits an environment. `wall_time`: each shell call and cell, and package installs (CP-14), applied by the worker on any pool, not the sandbox's lifetime; model budget through the LiteLLM virtual key (D61) |

Create a research sandbox with the whole compiled document. Apply each later revision with `openshell policy set`, carrying the sandbox's live filesystem section, so that it replaces the network sections entirely; an entry left over from an earlier compilation could admit what the policy no longer allows. Every compilation records the project policy's revision (its SHA-256 digest), which the middleware checks against the policy it evaluates.

## Residual risks

The library's adversarial reviews (their cases are pinned by `test_review_regressions.py`) left these for the components around it:

- Paths are compared case-sensitively, so a path `deny` can be bypassed on a server that ignores case. Prefer narrow allows to path denies.
- An allowed git fetch sends a request body to the git host. The policy middleware accepts only a well-formed upload-pack request (git's keywords, object IDs and bounded values), which stops arbitrary payloads but not volume: `have` object IDs and values such as `ref-prefix` are unchecked against any repository and can carry most of a 4 MiB body. The example allows fetches from any public host, which D95 accepts; a policy that cares names the hosts in its fetch rules.
- MCP tools that fetch URLs take the URL as an argument, which `max_url_bytes` does not see. The policy middleware bounds a request's parameters (`mcp.limits.max_argument_bytes`), but within that bound an argument can still carry data out, as a URL can.
- The policy middleware sees host names only, so address checks for traffic it decides rest on OpenShell's admission endpoints (see above).
- The MCP host floor matches the declared host, so another name for a server declared by name (an alias, or the same app under another domain) is not recognized. MCP credentials are bound only to the declared server's compiled endpoint in the agent runtime's sandbox, so such a request carries none, and writes still escalate as generic `http`. OpenShell's proxy verifies the upstream TLS certificate against the declared host.
- Visible filler, such as `"1   .   .   ."`, can still push the end of a line toward the 160-column limit; review long lines in full.
- Index lookups under an `escalate` package action still bring index data into the sandbox (npm package documents, PyPI metadata, Go `.mod` files). They install nothing, but the bytes come from whoever published the package.
- `packages.opam` decides only archives fetched through the package cache, since opam falls back to each archive's own URL (see "Packages"). Rules that stop those downloads stop every other read from those hosts too; the compiler warns when they do not.
- The package cache is shared by every project on the host, so cache timing reveals whether some sandbox fetched a file before.
- OpenShell v0.1.5, as v0.1.3 (outside this code; not rechecked on a later release): a host written with two trailing dots (`example.com..`) through OpenShell's explicit proxy matches no middleware selector, so no middleware runs. VM sandboxes cannot reach the explicit proxy, and since lab 10 compiled policies name every host they admit, so no endpoint matches such a host ([bug description](../.agents/upstream/openshell-trailing-dot-host-skips-middleware.md)).
- Admission on demand (D69) lets research code choose which public host names the gateway's resolver looks up, after a first refused connection. Those lookups can carry data out in the names, as the URLs of allowed reads can. D95 leaves this out of scope; the compiled policy's size bounds how many hosts an environment admits.
- Some servers interpret paths in ways the classifier does not model, such as case-insensitive matching or fullwidth letters on Windows; this is why path denies are weak.
- Research code can open pseudo-terminals, and OpenShell's VM guest kernel allows `TIOCSTI` (`dev.tty.legacy_tiocsti = 1`). So it can type into any terminal of the sandbox user, such as an interactive `openshell sandbox connect` session. That user could run the same commands directly, so nothing is gained inside the sandbox, but do not type secrets into interactive sessions in research sandboxes.
- OpenShell (outside this code) substitutes a bound credential on its port whatever the transport, and has no setting that requires TLS. A sandbox can send plain HTTP to port 443 of a bound host, for example `curl http://api.github.com:443/` from a VM sandbox. Under v0.1.3 that request reached OpenShell transparently or through a tunnel, which OpenShell labelled `https`, so the middleware could not tell, and lab 3 saw OpenShell forward such a request to `github.com:443` with no credential error. Since v0.1.5 the tunnel path detects plain HTTP and reports it as `http` (`ctx.request_default_port = Some(80)` in its `proxy.rs`), so the middleware, which OpenShell calls before it substitutes credentials, refuses it as `credential_unencrypted`, as it already did through the forward proxy. This is from the v0.1.5 source and has not yet been observed in a lab. OpenShell itself still substitutes into plain HTTP, so the protection depends on the middleware being attached, which compiled research policies require (`fail_closed` on every host) ([bug description](../.agents/upstream/openshell-credential-substitution-over-plain-http.md)).

## Open items

- Compiling to OpenShell v0.1.14 and v0.1.12: the facts above come from the [OpenShell policy investigation](../.agents/docs/agent-reports/openshell-policy-v0.1.3.md) of v0.1.3, whose policy schema and ambiguity check the later releases keep and add to (0.1.8 adds that a `rest` endpoint refuses an `Upgrade` request, 0.1.9 that a wildcard endpoint admits no private IP literal and a middleware selector names no port, 0.1.11 that a reload keeps the connections it treats as before and that a named host's other port is refused by the policy, with a draft, instead of by its DNS mapping, 0.1.12 that the server receives the client's percent-encoding of `! $ & ' ( ) * + , = : @` in a path while rules and the middleware still read them decoded, and 0.1.13 that an MCP message with a protocol field whose name differs only in case is refused, that of two endpoints for one host and port the one with the more specific path may not loosen the other, that a rule that names the host wins over one that only lists `allowed_ips`, and two endpoint keys that send request and trace IDs upstream, which the compiler does not write; none of which the compiled policies rely on otherwise), and two labs on babbage, which validated the compiled policies and the middleware path on a real gateway. The compiled credential endpoints ran on a gateway in [lab 3](../.agents/docs/agent-reports/babbage-openshell-lab-3-2026-10-11.md), and the tests check them with a port of v0.1.14's ambiguity check, the stricter of the two.
- MCP tool-name patterns depend on the actual tool names the server exposes per revision; pin the server revision in the policy.
- How GUI edits and file edits of the policy merge (proposed: the file is the source of truth, the GUI edits it, every change is a revision). Widening the policy is a re-authentication action (D54).
- Data-class limits in the pool ceiling (D50) are not yet modeled.
