# Lab F22: stable placeholders across a provider update (babbage, 2026-12-15)

Fixture F22 of [managed connectors and skills](../../docs/specs/managed-connectors-and-skills.md)
(lane M8, its babbage part). The owner chose that our registrar, not OpenShell's gateway,
refreshes OAuth connections, so that a disconnect can revoke the grant: the registrar
refreshes the token itself and pushes the new access token with `openshell provider update`
onto a credential whose profile sets `stable_placeholder: true` (MC-57's option C). This lab
decides whether running connector processes pick up the new value without a restart. OpenShell
0.1.12 with the VM driver, one disposable gateway and sandbox, a fake upstream on loopback,
synthetic values only. The Kubernetes driver was not part of it.

**Answer.** Yes, with the same cost F21 found for the gateway's own refresh. On a stable
credential, in an endpointless profile bound by the policy's `credential_binding` as the
registrar's are, `provider update --wait` keeps one placeholder in every process of the
sandbox, before and after the update, and a running process's next connection carries the new
value, with no restart and no re-attach. But when the sandbox applies the update, at its
settings poll (2.8 to 5.7 s after the update here), the proxy closes every established
connection that carried the updated key: a long call in flight (REST, or MCP `tools/call`
streamed as SSE) ends, and an idle keep-alive connection is closed under its owner. Until
then, requests carry the old value; no connection ever carried two values. A request racing
the apply fails, either dropped before it is forwarded or answered by the server and its
response cut. Connections that never carried that key stay open, including those carrying the
other key of the same provider. So the registrar can push refreshed tokens this way, and should
do it at a quiet moment it chooses, as MC-57 planned for the gateway's refresh; see
[For the registrar](#for-the-registrar-m7).

## Setup

- **OpenShell 0.1.12**: `openshell`, `openshell-gateway`, `openshell-driver-vm`,
  `openshell-sandbox` and the host supervisor, from `~/.local/opt/openshell-0.1.12/bin`. The
  gateway ran with the VM driver and mTLS.
- **Image**: `sandbox-science/minimal:f10a1e64` (`sha256:57cd7e6a…`), also the VM bootstrap
  image. The driver exported it from the local container engine ("Exporting local image
  rootfs"); nothing was pulled, though the CLI's progress line says "Pulling image".
- **Lab script**: [`f22_stable_placeholder.py`](f22_stable_placeholder.py). `prepare`, `up` and
  `run` ran from commit `c0ee80d3`, unchanged. Two later commits changed only the analysis and
  what `collect` keeps; the analysis was run again on the same data before teardown (see
  [Other findings](#other-findings), item 6):
  - `c1cf14ae` reads `openshell logs`' epoch stamps;
  - `f2014960` keeps the supervisor's own log.

  It reuses F21's harness and isolation. Everything lived under `/var/tmp/ss-f22-54e4de5f`:
  - its own `HOME` and `XDG_*` directories for every OpenShell command and for the gateway;
  - loopback ports chosen at `prepare`, and the gateway's own TLS and state;
  - transient `systemd-run --user` units, whose output went to files in the root.
- **Profiles**: three endpointless profiles in the registrar's generated shape
  (`sealed_provider.profile`: each key `required`, its `env_vars`, `auth_style` and
  `header_name`, no endpoints), each bound by the sandbox policy's `credential_binding`:
  - `f22-stable`: `F22_STABLE_TOKEN`, `auth_style: bearer` in `authorization`,
    `stable_placeholder: true`;
  - `f22-static`: `F22_STATIC_TOKEN`, the same without `stable_placeholder` (an ordinary
    credential, for comparison);
  - `f22-multi`: two stable keys, `F22_MULTI_A` (bearer in `authorization`) and
    `F22_MULTI_B` (`auth_style: header` in `x-f22-key`).

  Two more profiles were linted only, never imported: a stable credential with a gateway
  refresh (`strategy: oauth2_refresh_token`), and one with `refresh: {strategy: external}`.
- **Values**: synthetic, `test-secret-<key>-v<n>` (`stable`, `static`, `multi-a`, `multi-b`),
  `v1` at creation. Each reached `provider create` or `update` in the command's environment
  (`--credential KEY`), as the registrar passes them. Below they appear as `stable-v2` and so on.
- **Policy**: five endpoints on `host.openshell.internal`, each on its own port:
  - `stable_rest` (REST) and `stable_mcp` (`protocol: mcp` with tool rules, as a connector's
    endpoint is), both bound to `f22-stable`;
  - `static_rest`, bound to `f22-static`;
  - `multi_rest`, bound to `f22-multi`;
  - `plain_rest`, with no binding.
- **Fake upstream**: HTTPS from a lab CA, which the supervisors trust through the gateway's
  `[openshell.supervisor.network] additional_ca_bundle`. It logs every connection and request
  with the `Authorization` and `X-F22-Key` values it received. It notices at once when the
  proxy closes a connection: a stream waits on its socket between events, and a keep-alive
  connection's handler waits reading the next request.
- **Client in the sandbox**: one long-running process (`sandbox exec`), which read its
  placeholders once at its start and ran 15 activities, each with one credential:
  - six long calls, each with an event every 2 s: REST and MCP `tools/call` (SSE) with the
    stable placeholder; REST with the ordinary one; REST with `F22_MULTI_A` alone; REST with
    `F22_MULTI_B` alone, in `X-F22-Key`; and REST with no credential;
  - five keep-alive pingers, every 2 s (the MCP one every 3 s): stable REST, stable MCP,
    ordinary, multi A and multi B. Between pings each watches its idle connection and notes
    the moment the proxy closes it;
  - four fresh-connection pingers: stable every 1 s; ordinary, multi A and multi B every 2 s.

  A new process (`probe`) also ran twice before the client started, once before the first
  update and once at the end of each observation. It reports its placeholders and sends one
  request with each credential.
- **Sequence** (times UTC). Each update ran with `--wait --timeout 60 -o json` and was
  observed for 50 s from its start:

  | Time | Step |
  | --- | --- |
  | 16:39:27 | profiles linted and imported, providers created |
  | 16:39:34 | sandbox Ready; new processes `smoke-1`, `smoke-2` |
  | 16:40:01.6 | client up; its six long calls open by 16:40:01.9 |
  | 16:40:18.503 | **U1**: `f22-stable`, `stable-v1` → `stable-v2` |
  | 16:41:09.283 | **U2**: `f22-stable`, `stable-v2` → `stable-v3`, with `--credential-expires-at` now + 1 h, as the registrar would set it |
  | 16:42:00.037 | **M**: `f22-multi`, `--credential F22_MULTI_A` only, `multi-a-v1` → `multi-a-v2` |
  | 16:42:50.830 | **S**: `f22-static` (ordinary), `static-v1` → `static-v2` |
  | 16:43:41.608 | **U3**: `f22-stable`, `stable-v3` → `stable-v4`, with an expiry |

  The guest's clock was within 0.062 s of the host's (median of 2,086 samples); guest times
  below are corrected by that offset.

```bash
.venv/bin/python -I .agents/labs/f22_stable_placeholder.py prepare     # prints LAB
.venv/bin/python -I .agents/labs/f22_stable_placeholder.py up LAB
.venv/bin/python -I .agents/labs/f22_stable_placeholder.py run LAB     # about 8 minutes; prints the table
.venv/bin/python -I .agents/labs/f22_stable_placeholder.py analyze LAB # after c1cf14ae, f2014960
.venv/bin/python -I .agents/labs/f22_stable_placeholder.py cleanup LAB # exports evidence, removes LAB
```

## Results

Times are seconds after the update command started. Every update's command exited 0, and its
`--wait` result reported `state: ready`, `wait_outcome: complete`.

| | U1 | U2 | M | S | U3 |
| --- | --- | --- | --- | --- | --- |
| Saved (`persisted_time`) | +0.06 | +0.07 | +0.06 | +0.06 | +0.05 |
| Applied (`CONFIG:DETECTED … provider_env_changed:true`) | +5.66 | +4.93 | +4.23 | +3.49 | +2.76 |
| Connections closed (proxy and upstream) | +5.67/+5.68 | +4.94/+4.95 | +4.25 | +3.50 | +2.77/+2.78 |
| `--wait` returned | +5.74 | +4.96 | +4.44 | +3.68 | +2.88 |
| Running process, fresh connections with the updated key: last old, first new value | +5.57, +6.62 | +4.4, +5.4 | +3.1, +5.2 (2 s pings) | old throughout | +1.7, +3.8 |

| | Question | Answer | Evidence |
| --- | --- | --- | --- |
| 1 | Is the stable placeholder the same in every process, and does it survive a `provider update`? | **Yes.** One string for `F22_STABLE_TOKEN` in all nine processes: the running client and eight new processes, three before the first update and one after each of the five updates (three stable, one multi, one ordinary). The same for both multi keys. Its form is `openshell:resolve:env:<65 opaque characters>_F22_STABLE_TOKEN`. The ordinary key's placeholder had another form (`<21 opaque characters>`) and six strings in nine processes: one per provider-environment revision, whichever provider changed | Placeholder digests in `summary.json`: stable `cbfd8cb2` ×9; multi `e9ac3f63` ×9 and `991c1069` ×9; ordinary `1405de06` (client, `smoke-1`, `smoke-2`, baseline), then `5e4f4f88`, `eb774f95`, `53caf886`, `d12424dc`, `0e0c1ffe` |
| 2 | After an update, do the running process's new connections carry the new value, with no restart? | **Yes**, from the apply on, in all three stable updates and for the multi key. Every new connection after the apply carried the new value (0 old values after an apply); every connection before it carried the old one. New processes got the new value too | Fresh pings every 1 s from the client started at 16:40:01 (U1: `stable-v1` at +5.57, `stable-v2` from +6.62); reopened long calls and keep-alives carried `stable-v2`, `stable-v3`, `stable-v4`; upstream log |
| 3a | What happens to a long call in flight that carried the credential? | **Closed** at the apply, by the proxy, 0.01 to 0.02 s after `CONFIG:DETECTED`: REST and MCP alike (U1 +5.67/+5.68, U2 +4.94, U3 +2.77). The client sees the stream end (EOF); the upstream sees its side closed at the same moment. Its events until then carried the old value | Client `stream-eof`; upstream `stream-peer-close`; supervisor `NET:OPEN DENIED … L7 tunnel closed before inspection because policy changed: policy generation is stale` |
| 3b | And an idle keep-alive connection that carried it? | **Closed** at the same moment (U1 +5.67/+5.68). Requests on it before the apply carried the **old** value (U1: +1.48, +3.49 and +5.49, all `stable-v1`). It never carried the new value. The next request on it failed (`SSLEOFError`), and its successor carried the new value | Client `ka-peer-close` (`eof`) and `ping-error`; upstream: connection 23, all requests `stable-v1`, closed at +5.68 |
| 3c | And a request racing the apply? | **It failed.** At U3 a fresh request reached the upstream at +2.745 with the old value and was answered, but its connection was closed at +2.774 and the client got `IncompleteRead(0 bytes read, 132 more expected)`. At M a keep-alive request sent at +4.25 never reached the upstream: `RemoteDisconnected`. A client cannot tell these two apart | Client and upstream logs |
| 4 | Does updating one key of a two-key provider affect the other? | **No.** `provider update f22-multi --credential F22_MULTI_A` kept `F22_MULTI_B`: both keys listed after, `B` still delivered `multi-b-v1`, and its placeholder was unchanged. Only connections that carried key A were closed (A's long call and keep-alive, +4.25). The long call and the keep-alive carrying only key B stayed open; the keep-alive's requests after the apply still carried `multi-b-v1`. The stable and ordinary connections were unaffected | Supervisor: two tunnels closed, both on `multi_rest`; upstream: connection 32 (B) open across M; provider listing: `f22-multi` `resource_version` 1 → 2, keys `[F22_MULTI_A, F22_MULTI_B]` |
| 5 | Does `stable_placeholder` work for the endpointless profile bound by `credential_binding`? | **Yes.** All three profiles were endpointless and bound by the policy, as the registrar's are. The stable profile lints and imports; the gateway keeps the field (`profile export` shows `stable_placeholder: true` before and after the run); the provider attaches `ready` with credentials installed; the placeholder resolves in `Authorization: Bearer` and in `X-F22-Key`, over REST and MCP. Lint refuses `stable_placeholder` with a gateway refresh and accepts it with `refresh: {strategy: external}` | Lint, import, export and `sandbox provider status` records; upstream log (no unresolved placeholder reached it) |
| 6 | For comparison: an ordinary (non-stable) update | **F21 confirmed.** At S the running process's placeholder kept resolving the **old** value: all 24 of its fresh pings in 50 s (23 after the apply), its reopened long call and its new keep-alive carried `static-v1`; a new process got `static-v2`. The connections that carried it were closed at the apply (+3.50). At U3, a stable update, the running process's ordinary connections, which still carried the superseded `static-v1`, were closed too (+2.78) and reopened with `static-v1` | Client, upstream and supervisor logs; new process after S |

Across the whole run, the upstream saw 1,375 requests on 731 connections. No connection
carried two values, and no placeholder ever reached it unresolved. The no-credential long call
stayed open throughout, and no connection ended outside the five update windows.

## Evidence excerpts

U1 from the client's side. The keep-alive connections and long calls carrying the stable key
were closed at +5.67/+5.68 s. Fresh connections switched value between +5.57 and +6.62:

```text
16:40:23.995 +5.49 ka-stable-rest    ping           stable-v1
16:40:24.068 +5.57 fresh-stable-rest ping           stable-v1
16:40:24.171 +5.67 ka-stable-mcp     ka-peer-close  eof
16:40:24.173 +5.67 long-stable-mcp   stream-eof
16:40:24.180 +5.68 ka-stable-rest    ka-peer-close  eof
16:40:24.181 +5.68 long-stable-rest  stream-eof
16:40:25.124 +6.62 fresh-stable-rest ping           stable-v2
16:40:25.995 +7.49 ka-stable-rest    ping-error     SSLEOFError
16:40:27.201 +8.70 long-stable-rest  stream-open    stable-v2
16:40:27.239 +8.74 long-stable-mcp   stream-open    stable-v2
16:40:28.051 +9.55 ka-stable-rest    ping           stable-v2   (new connection)
```

The upstream around U1. Connection 23 is the REST keep-alive, 30 the MCP keep-alive, 28 and 25
the REST and MCP long calls:

```text
16:40:19.983 +1.48 request    stable_rest conn 23 req 10 /ping   stable-v1
16:40:21.989 +3.49 request    stable_rest conn 23 req 11 /ping   stable-v1
16:40:23.042 +4.54 request    stable_mcp  conn 30 req 10 whoami  stable-v1
16:40:23.994 +5.49 request    stable_rest conn 23 req 12 /ping   stable-v1
16:40:24.170 +5.67 conn-close stable_mcp  conn 30 (lived 22.31 s)
16:40:24.172 +5.67 stream-peer-close stable_mcp conn 25 (lived 22.24 s)
16:40:24.179 +5.68 conn-close stable_rest conn 23 (lived 22.33 s)
16:40:24.180 +5.68 stream-peer-close stable_rest conn 28 (lived 22.3 s)
16:40:27.200 +8.70 request    stable_rest conn 100 req 1 /stream stable-v2
```

The supervisor's own log. Ports 46439 and 51403 are the stable MCP and REST endpoints, 47501
the multi endpoint, 37383 the ordinary one:

```text
16:40:24.160Z OCSF CONFIG:DETECTED [INFO] Settings poll: config change detected [old_revision:11588778631375123507 new_revision:11588778631375123507 policy_changed:false provider_env_changed:true]
16:40:24.170Z OCSF NET:OPEN [MED] DENIED host.openshell.internal:46439 [policy:- engine:opa] [reason:L7 tunnel closed before inspection because policy changed: policy generation is stale [captured_generation:1 current_generation:2]]
  (U1: ×2 on 46439, ×2 on 51403; U2 at 16:41:14.2: the same four)
16:42:04.270Z OCSF CONFIG:DETECTED …   (M)
16:42:04.288Z OCSF NET:OPEN [MED] DENIED host.openshell.internal:47501 … [captured_generation:3 current_generation:4]   (×2: key A's tunnels only)
16:42:54.326Z OCSF NET:OPEN [MED] DENIED host.openshell.internal:37383 … [captured_generation:4 current_generation:5]   (S: ×2)
16:43:44.379Z … 46439 ×2, 51403 ×3, 37383 ×2 [captured_generation:5 current_generation:6]   (U3: the stable tunnels, a fresh one in flight, and the ordinary ones that carried the superseded static-v1)
```

The multi-key update M on the upstream. Connection 31 is key A's keep-alive and connection 32
key B's:

```text
+2.24 conn 31 /ping?probe=ka-multi-a  A=multi-a-v1
+4.25 conn 32 /ping?probe=ka-multi-b  B=multi-b-v1
+4.25 conn-close conn 31 (lived 122.42 s); stream-peer-close conn 29 (A's long call)
+5.14 conn 352 /ping?probe=fresh-multi-a  A=multi-a-v2
+6.25 conn 32 /ping?probe=ka-multi-b  B=multi-b-v1   (still open, and at +8.25, +10.26, …)
+6.26 conn 356 /ping?probe=ka-multi-a  A=multi-a-v2
```

U1's `--wait` result (abridged):

```text
"state": "ready", "wait_outcome": "complete",
"persisted_time": "2026-12-15T16:40:18.559952868Z", "observed_time": "2026-12-15T16:40:24.175301870Z",
"desired": {"provider_resource_version": "2", "provider_env_revision": "10394380274179313289", …}
```

Lint of the two lint-only profiles:

```text
error …/profile-f22-lint-oauth.yaml profile=f22-lint-oauth field=credentials.stable_placeholder stable_placeholder is incompatible with gateway-managed credential refresh
f22-lint-external: Provider profile lint passed.
```

No log contains a value: `test-secret` occurs in none of the gateway's, the supervisor's, the
upstream's or the client's logs, nor in the records.

## Other findings

1. **Ordinary placeholders change with every provider change in the sandbox.** The ordinary
   key's placeholder was the same in every process started at one provider-environment
   revision (the client, `smoke-1`, `smoke-2` and the baseline process). It was new after
   each of the five updates, including the four that did not touch its provider. This explains
   F21's finding 7 (a static placeholder that differed in every process): each of F21's new
   processes started after a change.
2. **The settings poll is periodic.** The five applies came 50.05 s apart, while the updates
   came 50.78 s apart, so the delay shrank by 0.73 s at each update (5.66, 4.93, 4.23, 3.49,
   2.76 s). The poll's period was not measured; the longest wait here was U1's, 5.6 s after its
   save, and F21 saw up to 6.2 s.
3. **`--wait` returns at the apply.** Each update's `--wait` returned 0.03 to 0.21 s after the
   apply, with `observed_time` within 0.02 s of `CONFIG:DETECTED`. By then the old connections
   are already closed.
4. **An update moves only its provider's revision.** Each moved its provider's
   `resource_version` by one: `f22-stable` 1 → 4, `f22-multi` 1 → 2, `f22-static` 1 → 2.
   Each also changed the sandbox's `provider_env_revision`; `config_revision` and
   `attachment_epoch` stayed the same. An expiry set with the value shows in
   `provider list -o json` as `credential_expires_at_ms`. An expiry changed nothing else
   (U2, U3 against U1).
5. **The supervisor warned between each save and its apply.** It logged "Endpoint status
   report failed transiently; retaining immutable snapshot", one to three times per update.
   Nothing failed.
6. **`openshell logs` answers only about the last 2,000 lines, stamped with epoch seconds**
   (`[1797352824.160]`). The collected copy began at 16:41:30 and lost U1's and U2's lines.
   The VM driver keeps the supervisor's whole stderr, with ISO stamps, in the driver's state
   (`vm-driver/sandboxes/<id>/supervisor.err.log`). The analysis now reads that copy (commits
   `c1cf14ae` and `f2014960`). Labs that read the sandbox's log after a long run should do the
   same.

## For the registrar (M7)

The registrar can refresh by itself and push with `provider update`, with these changes:

1. **Generate the profile with `stable_placeholder: true`** on each key, and no `refresh`
   block, or `refresh: {strategy: external}` at most: OpenShell refuses `stable_placeholder`
   with a gateway-managed refresh.
2. **Push only the refreshed key**, with its expiry:

   ```bash
   openshell provider update ss-mcp-<server> --credential KEY \
       --credential-expires-at KEY=<expiry> --wait
   ```

   An update with one `--credential` keeps the provider's other keys and their connections.
3. **No re-attach after a stable update.** M3's registrar has the owner attach each connector
   again after an update; for a stable key that is no longer needed. The connector's process
   keeps its placeholder, and its next connection carries the new token. It is still needed
   after an update of a key that is not stable, such as an operator's adopted provider.
4. **Rotate at a quiet moment.** The push closes every connection that carried the token at
   the sandbox's next settings poll, cutting calls in flight. A call racing the apply fails
   even if the server ran it. Since the registrar chooses when to push, it can use MC-57's
   quiet-moment rotation without racing the gateway's own refresh:
   - pause new calls to the server's connectors, and wait for the relays in flight;
   - run `provider update … --wait`, and keep calls paused until it returns, which is the
     apply (up to one poll period after the save; 2.8 to 5.7 s here);
   - let calls resume.
5. **The connector's MCP client must reopen a pooled connection the proxy closed**, as F21
   found: an idle keep-alive is closed too, and the next request on it fails.
6. **Expect revision bumps.** Each push moves the provider's `resource_version` by one, which
   the registrar reads as its revision.
7. **Providers that are not stable remain a hazard to every push.** A connection that carries a
   superseded value of one is closed at the next change of the sandbox's credentials, whichever
   provider changes (U3). So an hourly push also cuts the connections of a connector that still
   uses an old value of such a provider, one whose process was not started again after that
   provider's update (M3 re-attaches those).

Untested here, and worth knowing before the profiles change:
- enabling `stable_placeholder` on an existing profile, or a profile update, in a running
  sandbox. The docs say existing processes keep their revision-scoped reference, and that
  replacing the provider or changing its endpoint binding gives a new placeholder;
- what happens at the expiry itself; the docs say the placeholder then fails closed.

## Caveats

- VM driver on babbage only; the Kubernetes driver is untested. The settings poll and tunnel
  closing are the supervisor's, but the cluster may differ.
- One sandbox and one run: three stable updates (two with an expiry), one two-key update and
  one ordinary update, all consistent with each other. Five samples of the apply delay,
  2.76 to 5.66 s; the poll's period was not measured.
- Fakes, not a real connector or server: Python's `http.client` in the sandbox, a REST
  upstream and a minimal MCP server. A real MCP client's pool may notice a closed idle
  connection before reusing it.
- Time resolution: long calls and the upstream see a close as it happens; an idle keep-alive
  connection is watched in 0.25 s slices; fresh pings run every 1 s (stable) or 2 s.
- Not tested:
  - several sandboxes attached to one provider (`--wait`'s timeout is shared among them);
  - detach;
  - a credential that expires;
  - `refresh: {strategy: external}` beyond lint;
  - an update with no `--wait`.

## Evidence and teardown

Sanitized evidence is on babbage in `/var/tmp/ss-f22-evidence-54e4de5f`. Home and lab paths are
replaced, and no key material is included (the export refuses any file that holds some). The
manifest `SHA256.json` has SHA-256
`09c263d0a89125e575bd56acdfe5f969556e2509c6a9c2d179c95c9d39016955` and lists each file:

| File | SHA-256 |
| --- | --- |
| `summary.json` | `93ab1231f255fa1f24c3f272f26940f018417d1355d3300871ccdb628c9ccd5b` |
| `client-guest.jsonl` (identical to `log-client.log`) | `5495bc1a071f6dbc991d82cacb24da7c6177766680c178af786959daac106d56` |
| `log-upstream.jsonl` | `7ef31559d23e295b332f1ffdff835af16b089df256ab8c992bc60d51e9294f56` |
| `supervisor.err.log` | `27665dcdc9e7d107f89846c59a8e5b70a22a1517ce949369d64e524c3850c4d1` |
| `openshell-logs.txt` (the last 2,000 lines) | `a62032862a1a0c835de23e645bc8be8d8291f2db67b9cf4d0b4cfefb3cf964e3` |
| `log-gateway.log` | `52fc7a61a9d1d68776510f2fcb8408001c683d11c9285f380f42928dcc5116c5` |
| `records.jsonl` (commands and snapshots) | `ba864ca1a40112da2163239c05273c90a6bd453f3ee1c2c6eb8a201838088fc9` |
| `timeline.jsonl` | `82bd8fcb93986d01a5488a2fd2777b4927319fd55ee96581c0751df153920386` |
| `probes.jsonl` (new processes) | `527b7a1588e6b3ca86e8062fd2264c99086044f38d6692840dc67edbcf182aeb` |
| `cleanup.json` | `068cc0bc525d999135a09b44379818ba4689e384570c3e2a2c8a1bf3dfd89e62` |

Teardown:
- `cleanup` deleted the sandbox and confirmed the gateway listed none.
- It stopped the three units and waited until the six processes of their control groups had
  exited (the client's unit had already stopped).
- It then checked that the lab's ports were closed and the driver's `/tmp/os-<uid>-…` directory
  was gone, exported the evidence, and removed the root.

Checked afterwards:
- No process names the lab, OpenShell 0.1.12's binaries or krun, and no `ss-f22-*` unit is
  listed.
- No `/tmp/os-<uid>-*` directory exists, and no lab root remains, only the evidence directory.
- No container is left from the image export, and no image was added.
- `~/.config/openshell` is still absent, and the 2026-10-17 lab's state is unchanged (mtime
  2026-10-18).
