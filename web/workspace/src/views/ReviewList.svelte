<!-- SPDX-License-Identifier: MIT -->
<!-- The session's consistency reviews, newest first, each with its details beneath it when
     chosen and a link to the work it checked in the conversation, and the windows none
     could cover, summed up (the owner's comment of 2026-12-14: the tab was long, and a
     review's details opened at its foot, away from it). -->
<script lang="ts">
  import type { ReviewBrowser, ReviewPanel } from '../lib/reviewBrowser';
  import { runHref } from '../lib/router';
  import ReviewDetail from './ReviewDetail.svelte';
  import { visible } from '../lib/text';
  import {
    leftUnreviewed,
    offText,
    outcomeText,
    reviewLine,
    unreviewedText,
    waitingText,
  } from '../lib/reviewText';
  let {
    panel,
    browser,
    busy,
    projectId,
    sessionId,
    runName = () => null,
  }: {
    panel: ReviewPanel;
    browser: ReviewBrowser;
    busy: boolean;
    projectId: string;
    sessionId: string;
    runName?: (id: string) => string | null;
  } = $props();
  /** Bring the run a review checked into view in the conversation, when it is shown there;
   * otherwise the link opens its transcript in the pane. */
  function showRun(event: MouseEvent, name: string) {
    const shown = document.querySelector(`[data-run="${CSS.escape(name)}"]`);
    if (!shown) return;
    event.preventDefault();
    // At once: on its way, a smooth scroll is still at the newest output, which the
    // conversation follows as more arrives.
    shown.scrollIntoView({ block: 'start' });
    shown.classList.add('run-pointed');
    setTimeout(() => shown.classList.remove('run-pointed'), 1600);
  }
</script>

{#if panel.waiting}<p role="status" class="waiting">{waitingText(panel.waiting)}</p>{/if}
{#if panel.off}<p role="status" class="off">{visible(offText(panel.off))}</p>{/if}
{#if panel.unreviewed.length}
  <details role="status" class="unreviewed">
    <summary>
      Left unreviewed: {panel.unreviewed.length}
      {panel.unreviewed.length === 1 ? 'stretch' : 'stretches'} of the session, after failed reviews
    </summary>
    <ul>
      {#each panel.unreviewed as window, index (index)}<li>{unreviewedText(window)}</li>{/each}
    </ul>
    <details>
      <summary>Unreviewed windows as recorded</summary>
      <pre>{JSON.stringify(panel.unreviewed, null, 2)}</pre>
    </details>
  </details>
{/if}
{#if !panel.reviews.items.length && !panel.reviews.loading && panel.reviews.error === null}<p>
    No consistency reviews recorded.
  </p>{/if}
{#if panel.selected && !panel.reviews.items.some((item) => item.review_id === panel.selected?.review_id)}
  <!-- A review a link chose that the list has not read: its details, above the list. -->
  <ReviewDetail {panel} {browser} review={panel.selected} {busy} {projectId} {sessionId} />
{/if}
<ul class="reviews">
  {#each panel.reviews.items as review (review.review_id)}
    {@const run = review.author_run ? runName(review.author_run) : null}
    {@const chosen = panel.selected?.review_id === review.review_id}
    <li>
      <button
        aria-pressed={chosen}
        aria-expanded={chosen}
        onclick={() => (chosen ? browser.deselect() : void browser.select(review))}
      >
        {reviewLine(review)}
      </button>
      <span class="muted">
        {outcomeText(review.state, leftUnreviewed(panel.unreviewed, review.review_id))}.
      </span>
      {#if run}<a
          class="review-place"
          href={runHref(projectId, sessionId, run)}
          onclick={(event) => showRun(event, run)}
        >
          In the conversation
        </a>{/if}
      {#if review.summary}<p class="summary">{visible(review.summary)}</p>{/if}
      {#if chosen && panel.selected}<ReviewDetail
          {panel}
          {browser}
          review={panel.selected}
          {busy}
          {projectId}
          {sessionId}
        />{/if}
    </li>{/each}
</ul>
{#if panel.reviews.next}<button disabled={busy} onclick={() => browser.reviews.more()}>
    Load more reviews
  </button>{/if}

<style>
  .reviews {
    padding-left: 1rem;
  }
  .summary {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    margin: 0.2rem 0 0.6rem;
  }
  .unreviewed {
    border-left: 3px solid #b3261e;
    padding-left: 0.8rem;
    margin-bottom: 0.8rem;
  }
  .unreviewed > summary {
    cursor: pointer;
    font-weight: 600;
  }
  .review-place {
    margin-left: 0.4rem;
    font-size: 13px;
  }
  pre {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    max-height: 16rem;
    overflow: auto;
  }
</style>
