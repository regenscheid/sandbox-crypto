<!-- SPDX-License-Identifier: MIT -->
<!-- Settings → Connectors & skills (docs/specs/managed-connectors-and-skills.md, MC-46): the
     deployment's servers, connector projects and skill sources, for every user, with their
     controls for admins. A summary line counts the states; the servers are cards with
     their credentials and each project's state, and what the operator must approve; the
     projects a table of servers; the sources cards with their fetches and pins; then every
     pending approval, and the activity with its undo. Each `oauth` server's connection is
     read beside the records (`GET /api/v0/managed/connections`), shown on its card, counted
     in the summary and, where its sign-in waits for an auth host, among the approvals. The
     records are read again every 30 seconds while the page is shown, every 5 while a fetch
     is open or a connection moves, and after each change. A member sees every control
     disabled with the reason. Without an admin group the page says that only the
     operator's login link changes the records here, and that credentials and connections
     are the operator's; while control's status is not read, it says that what the servers
     wait for the operator to approve is not known, never that nothing waits. A server the
     address names (`#/settings/connectors/servers/<name>`) is scrolled to once read. -->
<script lang="ts">
  import { onMount, tick } from 'svelte';
  import { api } from '../lib/api';
  import type { ManagedOverview, Shown } from '../lib/api-types';
  import { readConnections } from '../lib/connections';
  import { formatCost, formatTime } from '../lib/format';
  import { approvals, approvalsUnknown, countText, readOverview, summary } from '../lib/managed';
  import { places } from '../lib/places';
  import { visible } from '../lib/text';
  import { managedBlock, viewer } from '../lib/viewer.svelte';
  import ApprovalEntry from './ApprovalEntry.svelte';
  import ErrorMessage from './ErrorMessage.svelte';
  import ManagedEvents from './ManagedEvents.svelte';
  import ManagedProjects from './ManagedProjects.svelte';
  import ManagedServerCard from './ManagedServerCard.svelte';
  import ManagedSourceCard from './ManagedSourceCard.svelte';
  import Popover from './Popover.svelte';
  import ServerForm from './ServerForm.svelte';
  import SourceForm from './SourceForm.svelte';

  let { server = null }: { server?: string | null } = $props();
  const SLOW_MS = 30_000;
  const FAST_MS = 5_000;
  let overview = $state<ManagedOverview | null>(null);
  let failure = $state<unknown>(null);
  /** Each `oauth` server's connection by server; null until read, or when it cannot be. */
  let connections = $state<Map<string, Shown> | null>(null);
  let connectionsFailure = $state<unknown>(null);
  /** Counts the reads, so that the activity reads again with the records. */
  let version = $state(0);
  let adding = $state(false);
  let addingSource = $state(false);
  const blocked = $derived(managedBlock());
  const counts = $derived(overview ? summary(overview, connections) : []);
  const pending = $derived(overview ? approvals(overview, connections) : []);
  const unknown = $derived(overview ? approvalsUnknown(overview) : null);
  /** Without an admin group: is this the operator's login link, which alone changes them? */
  const loginLink = $derived(viewer.current?.login === 'token');
  const fetching = $derived(
    overview?.sources.some((source) =>
      ['asked', 'running'].includes(source.fetches[0]?.state ?? ''),
    ) ?? false,
  );
  /** A connection moves on its own: a discovery, a sign-in coming back, an exchange or a
   * revocation, each the registrar's or the authorization server's. */
  const moving = $derived(
    [...(connections?.values() ?? [])].some((found) =>
      ['discovering', 'signing_in', 'exchanging', 'disconnecting'].includes(
        found.connection.step ?? '',
      ),
    ),
  );
  const sections = [
    ['managed-servers', 'Servers'],
    ['managed-projects', 'Projects'],
    ['managed-sources', 'Skill sources'],
    ['managed-approvals', 'Awaiting approval'],
    ['managed-activity', 'Activity'],
  ] as const;

  async function load() {
    // The connections beside the records: a refusal of theirs leaves the records shown.
    const listed = api.managedConnections().then(
      (answer) => ({ found: readConnections(answer), caught: null as unknown }),
      (caught: unknown) => ({ found: null, caught }),
    );
    try {
      const found = readOverview(await api.managed());
      if (found === null) throw new Error("the workspace's answer is not the managed records");
      overview = found;
      failure = null;
      version += 1;
    } catch (caught) {
      failure = caught;
    }
    // A read that fails leaves the connections last read, as the records are left.
    const read = await listed;
    if (read.found !== null) connections = read.found;
    connectionsFailure =
      read.found !== null
        ? null
        : (read.caught ?? new Error("the workspace's answer lists no connections"));
  }
  void load();

  // A server the address names is scrolled to, once its card is shown, unless the user comes
  // back to where they left the page.
  let scrolled: string | null = null;
  $effect(() => {
    if (server === null || overview === null || scrolled === server) return;
    scrolled = server;
    const id = `server:${server}`;
    void tick().then(() => {
      const card = document.getElementById(id);
      if (card && !places.holds(card)) card.scrollIntoView({ block: 'start' });
    });
  });

  onMount(() => {
    let last = Date.now();
    const timer = setInterval(() => {
      const due = fetching || moving ? FAST_MS : SLOW_MS;
      if (document.visibilityState === 'hidden' || Date.now() - last < due) return;
      last = Date.now();
      void load();
    }, 1000);
    return () => clearInterval(timer);
  });

  function jump(event: MouseEvent, id: string) {
    event.preventDefault();
    document.getElementById(id)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
</script>

<div class="settings-layout">
  <nav class="settings-nav" aria-label="Connectors and skills sections">
    {#each sections as [id, label] (id)}
      <a href={`#${id}`} onclick={(event) => jump(event, id)}>{label}</a>
    {/each}
  </nav>
  <div class="settings-body">
    <div class="page-head">
      <div>
        <h1>Connectors &amp; skills</h1>
        <p class="muted">
          The deployment's MCP servers and skill sources, and which projects get them. Anything that
          widens what agents may reach waits for the operator's approval, which this page shows.
        </p>
      </div>
      <button type="button" onclick={() => void load()}>Refresh</button>
    </div>
    {#if failure}<ErrorMessage error={failure} />{/if}
    {#if overview === null}
      {#if !failure}<p class="muted">Loading…</p>{/if}
    {:else}
      {#if overview.admin_group === null}
        <p class="notice" role="note">
          This workspace has no admin group, so only the operator's own login (the login link)
          changes these here{loginLink ? '' : ', and you see them read-only'}: without one every
          user signed in through Authentik would be an admin. The operator names one (<code>
            [ingress.forward_auth] admin_group
          </code>), or makes a change with the CLI. Credentials are not set, nor OAuth servers
          connected, through the app without one: the operator uses
          <code>managed credential set</code>
          and
          <code>managed connect</code>.
        </p>
      {:else if blocked}
        <p class="notice" role="note">
          You can see everything here; changing it is for the members of the Authentik group
          {visible(overview.admin_group)}.
        </p>
      {/if}
      {#if overview.status_unavailable}<p class="muted" role="status">
          What the owners report per project (policy, ceiling, slots, classification) is not shown:
          {visible(overview.status_unavailable)}. The records' own states stand alone.
        </p>{:else if overview.status_at}<p class="muted">
          States as control's status gave them at {formatTime(overview.status_at)}.
        </p>{/if}
      {#if overview.invalid.length}<p class="problem" role="alert">
          {overview.invalid.length === 1 ? 'A record' : 'Records'} that no longer read: {overview.invalid
            .map(visible)
            .join(', ')}. The operator repairs them with the CLI (<code>managed show</code>, then
          remove or change it).
        </p>{/if}
      <p class="managed-summary" aria-label="Summary">
        {#each counts as item, at (item.key)}<a
            href={`#${item.anchor}`}
            onclick={(event) => jump(event, item.anchor)}
          >
            {countText(item)}
          </a>{at < counts.length - 1 ? ' · ' : ''}{:else}<span class="muted">
            {overview.servers.length || overview.sources.length
              ? unknown
                ? ''
                : 'Nothing waits.'
              : 'No servers or sources yet.'}
          </span>{/each}
        {#if unknown}<span class="muted"> · What servers wait for is not known here.</span>{/if}
      </p>

      <section id="managed-servers" aria-labelledby="managed-servers-h">
        <div class="section-head">
          <h2 id="managed-servers-h">Servers</h2>
          <Popover
            label="Add server"
            primary
            keep
            align="right"
            bind:open={adding}
            disabled={blocked !== null}
            title={blocked}
          >
            <ServerForm
              {overview}
              refresh={load}
              done={() => {
                adding = false;
                void load();
              }}
              cancel={() => (adding = false)}
            />
          </Popover>
        </div>
        {#each overview.servers as item (item.name)}
          <ManagedServerCard
            server={item}
            {overview}
            changed={load}
            connection={connections?.get(item.name) ?? null}
            connectionFailure={connectionsFailure}
          />
        {:else}
          <p class="muted">
            No managed servers. An admin adds one here; the operator with
            <code>sandbox-science-harness managed server add</code> or a file.
          </p>
        {/each}
      </section>

      <section id="managed-projects" aria-labelledby="managed-projects-h">
        <h2 id="managed-projects-h">Projects</h2>
        <ManagedProjects {overview} changed={load} />
      </section>

      <section id="managed-sources" aria-labelledby="managed-sources-h">
        <div class="section-head">
          <h2 id="managed-sources-h">Skill sources</h2>
          <Popover
            label="Add source"
            primary
            keep
            align="right"
            bind:open={addingSource}
            disabled={blocked !== null}
            title={blocked}
          >
            <SourceForm
              {overview}
              refresh={load}
              done={() => {
                addingSource = false;
                void load();
              }}
              cancel={() => (addingSource = false)}
            />
          </Popover>
        </div>
        {#if overview.pass_tokens}<p class="muted">
            The import passes of the fetches kept took about {overview.pass_tokens.toLocaleString()}
            tokens{overview.pass_cost !== null ? `, ${formatCost(overview.pass_cost)}` : ''}: the
            deployment's, belonging to no project.
          </p>{/if}
        {#each overview.sources as source (source.name)}
          <ManagedSourceCard {source} {overview} changed={load} />
        {:else}
          <p class="muted">No skill sources. A project pins a source's fetched revision.</p>
        {/each}
      </section>

      <section id="managed-approvals" aria-labelledby="managed-approvals-h">
        <h2 id="managed-approvals-h">Awaiting approval</h2>
        <p class="muted">
          What waits for the operator, each with its change: a command or a file to change, then a
          render or <code>up</code>. Nothing here runs it.
        </p>
        {#each pending as item (`${item.anchor}:${item.project}`)}
          <article class="approval">
            <h3>
              <a href={`#${item.anchor}`} onclick={(event) => jump(event, item.anchor)}>
                {visible(item.title)}
              </a>
              <span class="pill {item.words.tone}">{item.words.label}</span>
            </h3>
            <p class="muted">{item.words.detail}</p>
            <ApprovalEntry entry={item.entry} compared={item.compared} command={item.command} />
          </article>
        {:else}
          {#if !unknown}<p class="muted">Nothing waits for the operator.</p>{/if}
        {/each}
        {#if unknown}<p class="muted" role="status">{unknown}</p>{/if}
      </section>

      <section id="managed-activity" aria-labelledby="managed-activity-h">
        <h2 id="managed-activity-h">Activity</h2>
        <ManagedEvents changed={load} {version} />
      </section>
    {/if}
  </div>
</div>

<style>
  .notice {
    padding: 8px 12px;
    border: 1px solid var(--warn-line);
    border-radius: 8px;
    background: var(--warn-soft);
    color: var(--warn-text);
  }
  .managed-summary {
    font-weight: 500;
  }
  .approval {
    padding: 8px 0;
    border-bottom: 1px solid var(--subtle);
  }
  .approval h3 {
    text-transform: none;
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: baseline;
    margin: 0;
    font-size: 14px;
  }
  .approval p {
    margin: 4px 0;
  }
</style>
