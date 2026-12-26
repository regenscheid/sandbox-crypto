<!-- SPDX-License-Identifier: MIT -->
<!--
  The projects, one card each, the most recently updated first (the owner's decision of
  2026-12-15): how each stands, from its latest result and its open issues, its sessions
  and how many are open, its last activity, and what it has spent. Each card reads its
  own figures, so one that fails says so alone. Titles are the agents' text, shown as text.
-->
<script lang="ts">
  import { api } from '../lib/api';
  import type { ProjectSummary } from '../lib/api-types';
  import { formatCost, formatTime } from '../lib/format';
  import { statusText } from '../lib/ledger';
  import { ledgerEntryHref, projectHref } from '../lib/router';
  import { visible } from '../lib/text';
  import ErrorMessage from './ErrorMessage.svelte';

  const loading = api.projects();
  let query = $state('');
  const recent = (projects: readonly ProjectSummary[]) =>
    [...projects]
      .filter((item) => item.project_id.toLocaleLowerCase().includes(query.toLocaleLowerCase()))
      .sort((a, b) => b.updated_at.localeCompare(a.updated_at));
  /** A result's statuses once it no longer stands. */
  const SET_ASIDE = new Set(['refuted', 'superseded', 'withdrawn']);
  /** What a card shows beyond the listing: its spend and open sessions, its latest result
   * and its open issues. */
  function figures(project: string) {
    return Promise.all([
      api.project(project),
      api.ledger(project, 'result', null, null, 'recent'),
      api.ledger(project, 'issue', 'open'),
    ]).then(([found, results, issues]) => ({
      open: found.sessions.filter((item) => item.closed_at === null).length,
      spent: found.model_cost.total,
      // The most recently revised result that stands, or else the most recently revised.
      result:
        results.page.entries.find((entry) => !SET_ASIDE.has(entry.status)) ??
        results.page.entries[0] ??
        null,
      issues: `${issues.page.entries.length}${issues.page.next_after ? '+' : ''}`,
    }));
  }
</script>

<div class="page-head">
  <div>
    <h1>Projects</h1>
    <p class="muted">Each project's research, the most recently active first</p>
  </div>
  <label class="sr-only" for="project-search">Search projects</label>
  <input id="project-search" type="search" placeholder="Search projects" bind:value={query} />
</div>

{#await loading}
  <p class="muted">Loading…</p>
{:then listed}
  {@const damaged = listed.projects.filter((item) => 'error' in item)}
  {@const projects = recent(
    listed.projects.filter((item): item is ProjectSummary => !('error' in item)),
  )}
  {#if listed.projects.length === 0}
    <p>
      There are no projects yet. Create one with
      <code>sandbox-science-harness project create</code>.
    </p>
  {/if}
  <div class="project-grid">
    {#each projects as project (project.project_id)}
      <article class="project-card" aria-label={project.project_id}>
        <h2><a href={projectHref(project.project_id)}>{project.project_id}</a></h2>
        <p class="muted facts">
          {visible(project.profile)} · {project.sessions}
          {project.sessions === 1 ? 'session' : 'sessions'} · active {formatTime(
            project.updated_at,
          )}
        </p>
        {#await figures(project.project_id)}
          <p class="muted">Reading its figures…</p>
        {:then shown}
          <p class="latest">
            {#if shown.result}Latest result:
              <a href={ledgerEntryHref(project.project_id, shown.result.handle)}>
                {shown.result.handle}
                {visible(shown.result.title)}
              </a>
              <span class="muted">{statusText(shown.result.status)}</span>{:else}<span
                class="muted"
              >
                No results recorded yet.
              </span>{/if}
          </p>
          <dl class="figures">
            <div>
              <dt>Open issues</dt>
              <dd>{shown.issues}</dd>
            </div>
            <div>
              <dt>Open sessions</dt>
              <dd>{shown.open}</dd>
            </div>
            <div>
              <dt>Spent</dt>
              <dd>{shown.spent === null ? '—' : formatCost(shown.spent)}</dd>
            </div>
          </dl>
        {:catch error}
          <ErrorMessage {error} />
        {/await}
      </article>
    {:else}
      {#if listed.projects.length}<p class="muted">No project matches.</p>{/if}
    {/each}
  </div>
  {#each damaged as project (project.project_id)}
    <p class="problem">
      <code>{project.project_id}</code>: {'error' in project ? project.error : ''}
    </p>
  {/each}
{:catch error}
  <ErrorMessage {error} />
{/await}

<style>
  .project-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(20rem, 1fr));
    gap: 1rem;
  }
  .project-card {
    min-width: 0;
    padding: 1rem 1.2rem;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--surface);
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
  }
  .project-card h2 {
    margin: 0;
    font-size: 17px;
    overflow-wrap: anywhere;
  }
  .facts,
  .latest {
    margin: 0;
    font-size: 13px;
    overflow-wrap: anywhere;
  }
  .figures {
    display: flex;
    gap: 1.5rem;
    margin: 0.3rem 0 0;
  }
  .figures dt {
    font-size: 12px;
    color: var(--muted);
  }
  .figures dd {
    margin: 0;
    font-size: 18px;
    font-weight: 600;
    color: var(--text);
  }
</style>
