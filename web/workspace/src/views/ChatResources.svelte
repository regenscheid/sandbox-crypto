<!-- SPDX-License-Identifier: MIT -->
<script lang="ts">
  import type { ResourceRequest, ResourceRequestPage } from '../lib/api-types';
  import { get } from '../lib/http';
  import { initialPoll, Poller, type PollState } from '../lib/poller';
  import { messageHref } from '../lib/router';
  import PollStatus from './PollStatus.svelte';
  import ResourceAllowance from './ResourceAllowance.svelte';

  let { projectId, sessionId }: { projectId: string; sessionId: string } = $props();
  let pollState = $state<PollState<ResourceRequestPage>>(initialPoll());
  let after = $state('');
  let selected = $state<string | null>(null);
  const path = $derived(
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/recovery`,
  );
  const page = $derived(pollState.data);
  const current = (item: ResourceRequest) =>
    !item.superseded && !['completed', 'stopped'].includes(item.work_state);

  /** The root's turn limit: a question the chat asks outright, not a panel to open. */
  const turnLimit = (item: ResourceRequest) =>
    item.resource === 'turns' && item.parent === null && item.step > 0;
  const label = (item: ResourceRequest) =>
    ({
      tokens: 'tokens',
      turns: 'turns',
      elapsed_seconds: 'observed active seconds',
      cost: 'hundredths of the cost currency',
      loop: 'repeats (a loop check-in)',
      retained_bytes: 'retained artifact bytes',
      retention_bytes: 'retention capacity bytes',
      retention_revisions: 'retained revisions',
      retention_operations: 'retention operations',
      retention_metadata_bytes: 'retention metadata bytes',
    })[item.resource];

  $effect(() => {
    const cursor = after;
    selected = null;
    pollState = initialPoll();
    return new Poller(
      (signal) =>
        get<ResourceRequestPage>(`${path}/resources?after=${encodeURIComponent(cursor)}`, {
          signal,
        }),
      (value) => {
        pollState = value;
      },
      { intervalMs: 5000 },
    ).watch();
  });
</script>

<PollStatus phase={pollState.phase} hasData={page !== null} what="Research check-ins" />
{#if page && (page.requests.length > 0 || after)}
  <details class="resources" open={page.requests.some((item) => current(item) && !item.decision)}>
    <summary>Research check-ins</summary>
    <p class="muted">
      At a soft cap or a repeated pattern an agent checks in: a child's parent extends, redirects or
      stops it, and the root checks itself against its plan. The root's turn limit is yours: the
      research pauses there until you continue or stop it. Nothing here stops spending; the model
      gateway's budget does.
    </p>
    <ul>
      {#each page.requests as item (item.request_id)}
        <li>
          <strong>{item.task || 'Research branch'}</strong>
          <p>
            {item.used.toLocaleString()} of {item.total.toLocaleString()}
            {label(item)} at check-in{item.scope !== 'work' ? ` (${item.scope})` : ''}.
          </p>
          {#if ['retained_bytes', 'retention_bytes'].includes(item.resource)}
            <p class="muted">
              Retained artifact content only. Unpublished job output and research VM disk usage are
              not measured here.
            </p>
          {/if}
          {#if !item.renewable}
            <p>
              Hard retention capacity: agents cannot extend it. Review storage capacity or retention
              with the operator.
            </p>
          {/if}
          {#if item.summary?.detail}<p class="muted">{item.summary.detail}</p>{/if}
          {#if item.decision}
            <p>
              {item.decision.operator
                ? 'User decision'
                : item.decision.automatic
                  ? 'Automatic check-in'
                  : item.parent
                    ? 'Parent decision'
                    : 'Root policy decision'}: {item.decision.request.action.replaceAll('_', ' ')}. {item
                .decision.request.reason}
            </p>
          {:else if !current(item)}
            <p class="muted">
              Historical check-in · {item.superseded
                ? 'a newer attempt is recorded'
                : item.work_state}.
            </p>
          {:else}
            <p class="muted">Awaiting review.</p>
          {/if}
          {#if item.checkpoint_message_id}
            <a href={messageHref(projectId, item.checkpoint_message_id)}>Read checkpoint</a>
          {/if}
          {#if turnLimit(item) && current(item) && !item.decision && ['paused', 'blocked'].includes(item.work_state)}
            <ResourceAllowance {path} {item} />
          {:else if current(item) && !item.decision && item.renewable && ['tokens', 'turns', 'elapsed_seconds', 'cost', 'loop', 'retained_bytes'].includes(item.resource) && ['paused', 'blocked'].includes(item.work_state)}
            <button
              class="subtle"
              aria-expanded={selected === item.request_id}
              onclick={() => (selected = selected === item.request_id ? null : item.request_id)}
            >
              Review resource allowance
            </button>
            {#if selected === item.request_id}
              <ResourceAllowance {path} {item} />
            {/if}
          {/if}
        </li>
      {/each}
    </ul>
    {#if after}<button onclick={() => (after = '')}>Latest check-ins</button>{/if}
    {#if page.next_after}<button onclick={() => (after = page.next_after ?? '')}>
        Older check-ins
      </button>{/if}
  </details>
{/if}

<style>
  .resources {
    margin: 0.75rem 0;
    padding: 0.75rem;
    border: 1px solid var(--border);
    border-radius: 0.5rem;
  }
  summary {
    cursor: pointer;
    font-weight: 600;
  }
  ul {
    list-style: none;
    padding: 0;
    margin: 0;
  }
  li {
    padding: 0.75rem 0;
    border-top: 1px solid var(--border);
  }
  p {
    margin: 0.4rem 0;
  }
  li > button {
    margin-left: 0.5rem;
  }
</style>
