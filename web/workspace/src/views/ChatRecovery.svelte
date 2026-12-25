<!-- SPDX-License-Identifier: MIT -->
<!--
  Unfinished research below the conversation, from the session's recovery status: an
  automatic retry it waits for, with Stop, which ends it (D100); a model service that could
  not be reached, which nothing retries, with what failed and Resume (the owner's decision
  of 2026-12-15); or research that stopped, with Resume, and Stop this research when its
  latest Resume failed or it holds what the user wrote (`heldRoots`), which stops that
  research alone, so that the user always has a way out without a paid Resume. Text from
  the server is shown as text.
-->
<script lang="ts">
  import type { StatusPage } from '../lib/api-types';
  import { blockedText, retryText } from '../lib/chat';
  import { resumeRefused } from '../lib/sessionStatus';
  import { get } from '../lib/http';
  import { initialPoll, Poller, type PollState } from '../lib/poller';
  import { visible } from '../lib/text';
  import PollStatus from './PollStatus.svelte';
  import ChatResources from './ChatResources.svelte';

  let {
    projectId,
    sessionId,
    held,
    busy,
    closed,
    resume,
    stop = null,
    stopResearch = null,
    heldRoots = new Set<string>(),
  }: {
    projectId: string;
    sessionId: string;
    held: boolean;
    busy: boolean;
    closed: boolean;
    resume: () => Promise<void>;
    /** Stop the research and any automatic retry it waits for. */
    stop?: (() => Promise<void>) | null;
    /** Stop the research the card shows alone, the tree `root`. */
    stopResearch?: ((root: string) => Promise<void>) | null;
    /** The roots of the research the session's held messages and work requests wait on. */
    heldRoots?: ReadonlySet<string>;
  } = $props();
  let state = $state<PollState<StatusPage>>(initialPoll());
  const recovery = $derived(state.data);
  const blocked = $derived(recovery?.works.filter((work) => work.state === 'blocked') ?? []);
  /** The latest Resume of this research, when it did not start, with why: Stop is offered
   * then too, so that research a Resume cannot continue always has a way out. */
  const refused = $derived(resumeRefused(recovery));
  /** The research the card shows, which Stop this research stops alone. */
  const shownRoot = $derived(recovery?.root ?? null);
  /** Stop this research is offered for paused or blocked research whose latest Resume
   * failed, or that holds what the user wrote, so that dropping it never takes a paid
   * Resume. */
  const stoppable = $derived(
    stopResearch !== null &&
      shownRoot !== null &&
      (recovery?.unfinished ?? 0) > 0 &&
      (refused !== null || heldRoots.has(shownRoot)),
  );
  /** The automatic retry the research waits for, between attempts. */
  const retry = $derived(recovery?.retry ?? null);
  /** What failed, when the model service could not be reached. */
  const unavailable = $derived(recovery?.unavailable ?? null);
  /** What Stop this research stops, exactly: while the research waits for the model
   * service, what was written meanwhile is held with it. */
  const stopTitle = $derived(
    unavailable !== null
      ? 'Stops this research alone: no Resume continues it then, and what it was given, with what you wrote while it waited for the model service, waits for you to send again or discard. Nothing else stops.'
      : 'Stops this research alone: no Resume continues it then, and what it was given waits for you to send again or discard. Nothing else stops.',
  );
  // Read again with each poll, so the wait counts down.
  const now = $derived(state.data ? Date.now() / 1000 : 0);

  $effect(() => {
    const path = `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/recovery`;
    state = initialPoll();
    return new Poller(
      (signal) => get<StatusPage>(path, { signal }),
      (value) => {
        state = value;
      },
      { intervalMs: 3000 },
    ).watch();
  });
</script>

<PollStatus phase={state.phase} hasData={recovery !== null} what="Research recovery" />
{#key `${projectId}/${sessionId}`}<ChatResources {projectId} {sessionId} />{/key}
<!-- While research is active the header says so and there is nothing to resume, so the
     conversation shows nothing here (owner, 2026-10-21). -->
{#if !closed && retry && !recovery?.active}
  <section class="stopped-card" aria-label="Research retrying">
    <strong>Retrying automatically</strong>
    <p role="status">{retryText(retry, now)}</p>
    <p class="muted">
      Your message is kept and shown once. Stop ends the retries; the plan, files and finished
      checks are kept.
    </p>
    <div class="actions">
      {#if stop}<button class="primary-button" disabled={busy} onclick={stop}>
          Stop retrying
        </button>{/if}
      <button disabled={busy} onclick={resume}>Retry now</button>
    </div>
  </section>
{:else if !closed && !recovery?.active && (held || (recovery && recovery.unfinished > 0))}
  <section
    class="stopped-card"
    aria-label={unavailable !== null ? 'Model service unavailable' : 'Research stopped'}
  >
    {#if unavailable !== null}
      <strong>The model service is unavailable</strong>
      <p role="status">
        The research stopped because the model service could not be reached. Nothing retries it
        automatically. Your message is held and shown once, and what you write meanwhile waits with
        it: Resume sends them, in the order you wrote them, once the service is back. Stop ends this
        research instead: what waited for it stays held for you to send again or discard, and new
        messages are then answered on their own.
      </p>
      <p class="muted">What failed: {visible(unavailable)}</p>
    {:else}
      <strong>Research stopped before it finished</strong>
      <p role="status">
        {#if recovery && recovery.unfinished > 0}
          {recovery.unfinished === 1
            ? 'One line of research'
            : `${recovery.unfinished} lines of research`} stopped before finishing. The plan, files and
          finished checks are kept; resuming picks up from the last saved step.
        {:else}
          What you wrote is held until you resume, or send each again or discard it where it shows.
        {/if}
      </p>
      {#if refused}<p class="muted">The last resume did not start: {refused}</p>{/if}
    {/if}
    {#each blocked as work (work.work)}
      <p class="muted">Blocked: {blockedText(work.reason)}</p>
    {/each}
    <div class="actions">
      <button class="primary-button" disabled={busy} onclick={resume}>Resume research</button>
      {#if stoppable}<button
          disabled={busy}
          title={stopTitle}
          onclick={() => {
            if (shownRoot !== null) void stopResearch?.(shownRoot);
          }}
        >
          Stop this research
        </button>{/if}
    </div>
  </section>
{/if}
