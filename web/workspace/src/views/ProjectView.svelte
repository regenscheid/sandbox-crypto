<!-- SPDX-License-Identifier: MIT -->
<!--
  A project's overview: where its research stands, before how it is run (the owner's
  decision of 2026-12-15). Its results, open issues and decisions in effect from the
  ledger; its sessions, open ones first, and which of them is working now; its recent
  documents; what its reviews left; and what it has spent. The pages the left bar opens
  are not repeated here, but for Usage and Monitor, beside the spend. Ledger titles and
  document titles are the agents' and the user's text, shown as text.
-->
<script lang="ts">
  import { api } from '../lib/api';
  import type { LedgerListing, ProjectSession } from '../lib/api-types';
  import { chatApi } from '../lib/chat';
  import { formatCost, formatTime } from '../lib/format';
  import { statusText } from '../lib/ledger';
  import { places } from '../lib/places';
  import {
    artifactsHref,
    documentHref,
    documentsHref,
    ledgerEntryHref,
    memoryHref,
    monitorHref,
    sessionHref,
    usageHref,
  } from '../lib/router';
  import { visible } from '../lib/text';
  import ErrorMessage from './ErrorMessage.svelte';
  import ProjectReviewInbox from './ProjectReviewInbox.svelte';

  let { projectId }: { projectId: string } = $props();
  const loading = $derived(api.project(projectId));
  const documents = $derived(api.documents(projectId));
  const memory = $derived(api.memory(projectId));
  // Where the research stands, from the ledger: the most recently revised first.
  const results = $derived(api.ledger(projectId, 'result', null, null, 'recent'));
  const issues = $derived(api.ledger(projectId, 'issue', 'open', null, 'recent'));
  const decisions = $derived(api.ledger(projectId, 'decision', 'in_effect', null, 'recent'));
  /** The entries a card lists; the ledger has the rest. */
  const SHOWN = 5;
  /** The sessions listed before "Show all", and the open ones asked whether they work. */
  const SESSIONS = 6;
  let everySession = $state(places.kept<boolean>('sessions') ?? false);
  $effect(() => places.keep('sessions', () => everySession));
  const ordered = (sessions: readonly ProjectSession[]) =>
    [...sessions].sort(
      (a, b) =>
        Number(a.closed_at !== null) - Number(b.closed_at !== null) ||
        b.opened_at.localeCompare(a.opened_at),
    );
  /** Which open sessions a run holds now: one small read each, of no messages. */
  function working(sessions: readonly ProjectSession[]): Promise<Set<string>> {
    const open = ordered(sessions)
      .filter((item) => item.closed_at === null)
      .slice(0, SESSIONS);
    return Promise.all(
      open.map((item) =>
        chatApi
          .messages(projectId, item.session_id, 2 ** 31)
          .then((listing) => (listing.run ? item.session_id : null))
          .catch(() => null),
      ),
    ).then((found) => new Set(found.filter((item): item is string => item !== null)));
  }
  const cost = (value: number | null) => (value === null ? '—' : formatCost(value));
  const count = (listed: LedgerListing) =>
    `${listed.page.entries.length}${listed.page.next_after ? '+' : ''}`;
</script>

{#snippet entries(page: Promise<LedgerListing>, title: string, empty: string)}
  {#await page}
    <h2>{title}</h2>
    <p class="muted">Loading…</p>
  {:then listed}
    <h2>{title} <span class="count">{count(listed)}</span></h2>
    {#if listed.page.entries.length === 0}<p class="muted">{empty}</p>{:else}
      <ul class="entries">
        {#each listed.page.entries.slice(0, SHOWN) as entry (entry.entry_id)}<li>
            <a href={ledgerEntryHref(projectId, entry.handle)}>
              <span class="handle">{entry.handle}</span>
              {visible(entry.title)}
            </a>
            <span class="muted">{statusText(entry.status)} · {formatTime(entry.updated)}</span>
          </li>{/each}
      </ul>
      {#if listed.page.entries.length > SHOWN || listed.page.next_after}<a
          class="more"
          href={ledgerEntryHref(projectId, listed.page.entries[0]!.handle)}
        >
          More in the ledger
        </a>{/if}
    {/if}
  {:catch error}
    <h2>{title}</h2>
    <ErrorMessage {error} />
  {/await}
{/snippet}

<nav class="trail"><a href="#/">Projects</a> /</nav>
{#await loading}
  <h1>{projectId}</h1>
  <p class="muted">Loading…</p>
{:then project}
  <header class="overview-head">
    <div>
      <h1>{projectId}</h1>
      <p class="muted">
        {visible(project.profile)} · {project.sessions.length}
        {project.sessions.length === 1 ? 'session' : 'sessions'} · updated {formatTime(
          project.updated_at,
        )}
      </p>
    </div>
    <dl class="spend" aria-label="Spend">
      <div>
        <dt>Spent</dt>
        <dd>{cost(project.model_cost.total)}</dd>
      </div>
      <div>
        <dt>Last day</dt>
        <dd>{cost(project.model_cost.last_day)}</dd>
      </div>
      <div class="spend-links">
        <a href={usageHref(projectId)}>Usage</a> · <a href={monitorHref(projectId)}>Monitor</a>
      </div>
    </dl>
  </header>
  {#await memory then found}{#if found.memory.waiting}<p class="notice" role="status">
        {found.memory.waiting}
        {found.memory.waiting === 1 ? 'memory proposal awaits' : 'memory proposals await'} a decision.
        <a href={memoryHref(projectId)}>Review proposals</a>
      </p>{/if}{:catch error}<ErrorMessage {error} />{/await}

  <div class="overview-grid">
    <section class="overview-card" aria-label="Results">
      {@render entries(results, 'Results', 'No results recorded yet.')}
    </section>
    <section class="overview-card" aria-label="Open issues">
      {@render entries(issues, 'Open issues', 'No open issues.')}
    </section>
    <section class="overview-card" aria-label="Decisions in effect">
      {@render entries(decisions, 'Decisions in effect', 'No decisions in effect.')}
    </section>
    <section class="overview-card" aria-label="Sessions">
      <h2>Sessions <span class="count">{project.sessions.length}</span></h2>
      {#if project.sessions.length === 0}
        <p class="muted">No sessions yet. Start one with New session in the left bar.</p>
      {:else}
        {@const listed = ordered(project.sessions)}
        {#await working(project.sessions) then busy}
          <ul class="sessions">
            {#each everySession ? listed : listed.slice(0, SESSIONS) as session (session.session_id)}<li>
                <a href={sessionHref(projectId, session.session_id)}>{session.session_id}</a>
                {#if busy.has(session.session_id)}<span class="state working">
                    Working now
                  </span>{:else if session.closed_at}<span class="state">Closed</span>{:else}<span
                    class="state"
                  >
                    Open
                  </span>{/if}
                <span class="muted">
                  {session.runs}
                  {session.runs === 1 ? 'run' : 'runs'} · opened {formatTime(session.opened_at)}
                </span>
              </li>{/each}
          </ul>
          {#if listed.length > SESSIONS}<button
              type="button"
              class="link-button"
              onclick={() => (everySession = !everySession)}
            >
              {everySession ? 'Show fewer' : `Show all ${listed.length}`}
            </button>{/if}
        {/await}
      {/if}
    </section>
    <section class="overview-card" aria-label="Recent documents">
      <h2>Recent documents</h2>
      {#await documents}
        <p class="muted">Loading…</p>
      {:then listed}
        {#if listed.length === 0}
          <p class="muted">No documents yet. Agents write them with the document tool.</p>
        {:else}
          <ul class="entries">
            {#each [...listed]
              .filter((item) => !item.deleted)
              .sort((a, b) => b.created_at.localeCompare(a.created_at))
              .slice(0, SHOWN) as found (found.document_id)}<li>
                <a href={documentHref(projectId, found.document_id)}>
                  {visible(found.title || found.name)}
                </a>
                <span class="muted">
                  {found.scope === 'project'
                    ? 'Project'
                    : `Session ${visible(found.session_id ?? '')}`} · revision {found.head}
                </span>
              </li>{/each}
          </ul>
        {/if}
        <p class="more">
          <a href={documentsHref(projectId)}>All documents</a> ·
          <a href={artifactsHref(projectId)}>All artifacts</a>
        </p>
      {:catch error}
        <ErrorMessage {error} />
      {/await}
    </section>
    <section class="overview-card" aria-label="Reviews">
      <ProjectReviewInbox {projectId} sessions={project.sessions} />
    </section>
  </div>
{:catch error}
  <h1>{projectId}</h1>
  <ErrorMessage {error} />
{/await}

<style>
  .overview-head {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-end;
    justify-content: space-between;
    gap: 1rem 2rem;
    margin-bottom: 1rem;
  }
  .overview-head h1 {
    margin-bottom: 0.2rem;
  }
  .overview-head p {
    margin: 0;
  }
  .spend {
    display: flex;
    align-items: flex-end;
    gap: 1.5rem;
    margin: 0;
  }
  .spend dt {
    font-size: 12px;
    color: var(--muted);
  }
  .spend dd {
    margin: 0;
    font-size: 20px;
    font-weight: 600;
    color: var(--text);
  }
  .spend-links {
    font-size: 13px;
    padding-bottom: 0.2rem;
  }
  .notice {
    padding: 0.6rem 0.8rem;
    border-radius: 8px;
    background: var(--accent-soft);
  }
  .overview-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(22rem, 1fr));
    gap: 1rem;
  }
  .overview-card {
    min-width: 0;
    padding: 1rem 1.2rem;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--surface);
  }
  .overview-card h2 {
    margin: 0 0 0.6rem;
    font-size: 16px;
  }
  .count {
    margin-left: 0.3rem;
    font-size: 13px;
    font-weight: 500;
    color: var(--muted);
  }
  .entries,
  .sessions {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.55rem;
  }
  .entries li,
  .sessions li {
    display: flex;
    flex-direction: column;
    gap: 0.1rem;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .sessions li {
    flex-direction: row;
    flex-wrap: wrap;
    align-items: baseline;
    column-gap: 0.6rem;
  }
  .entries .muted,
  .sessions .muted {
    font-size: 13px;
  }
  .handle {
    font-weight: 600;
  }
  .state {
    font-size: 12px;
    padding: 0 0.4rem;
    border-radius: 999px;
    background: var(--subtle);
    color: var(--muted);
  }
  .state.working {
    background: var(--accent-soft);
    color: var(--accent);
  }
  .more {
    display: inline-block;
    margin: 0.7rem 0 0;
    font-size: 13px;
  }
</style>
