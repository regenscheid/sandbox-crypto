<!-- SPDX-License-Identifier: MIT -->
<!-- One work record (docs/specs/ledger.md, LG-6, LG-12): how it ended and its detail, the
     entry's revision then, who wrote it and when, what was tried, the entries it produced
     and its pinned references, each leading where the workspace shows it, with its note,
     the record it is part of, and its reason. The author's text is shown as text, each
     character a person may not see as its code point. Only props, so a test renders it on
     the server; `children` holds what the entry view offers on it (an assessment). -->
<script lang="ts">
  import type { Snippet } from 'svelte';
  import type { LedgerTargets, WorkRecord } from '../lib/api-types';
  import { formatTime } from '../lib/format';
  import { authorText, provenanceText } from '../lib/ledger';
  import {
    checkView,
    detailText,
    endingText,
    producedLinks,
    referenceView,
  } from '../lib/ledgerWork';
  import { CATEGORY_NAME, ENTRY_NAME, ledgerEntryHref, treeHref } from '../lib/router';
  import { visible } from '../lib/text';
  import { provenanceView, reopenedText } from '../lib/researchState';
  import StandingBadge from './StandingBadge.svelte';

  let {
    projectId,
    record,
    read = [],
    targets,
    children,
  }: {
    projectId: string;
    record: WorkRecord;
    /** The records read with it, to name a record it assesses or cites. */
    read?: readonly WorkRecord[];
    /** What opens and names the delegations and files the record names. */
    targets?: LedgerTargets;
    children?: Snippet;
  } = $props();
  const detail = $derived(detailText(record, read));
  const check = $derived(checkView(record));
  // The run tree of the session the check ran in, when the session is one the server names.
  const tree = $derived(
    check?.session && CATEGORY_NAME.test(check.session) ? treeHref(projectId, check.session) : null,
  );
  const produced = $derived(producedLinks(projectId, record));
  const references = $derived(
    record.references.map((r) => referenceView(projectId, r, read, targets)),
  );
  const reopened = $derived(reopenedText(record));
  const provenance = $derived(provenanceView(projectId, record, targets));
</script>

<li class="work">
  <p>
    <strong class:claimed={record.ending === 'obstruction_claimed'}>
      {reopened ?? endingText(record)}
    </strong>{#if record.decision}<span class="muted">
        (it had been obstructed by {#if ENTRY_NAME.test(record.decision)}<a
            href={ledgerEntryHref(projectId, record.decision)}
          >
            {record.decision}
          </a>{:else}{visible(record.decision)}{/if})
      </span>{/if}
    <StandingBadge {projectId} standing={record.standing} />
    <span class="muted">
      on r{record.entry_revision}, {formatTime(record.created)}, by {authorText(record.author)}
      · <code>{record.record_id}</code>
    </span>
  </p>
  {#if detail}
    <p>
      {detail}{#if tree}
        <a href={tree}>The run tree</a> shows its brief and outcome.{/if}
    </p>
  {/if}
  <p class="label">What was tried</p>
  <p class="tried">{visible(record.tried)}</p>
  {#if produced.length}
    <p>
      Produced: {#each produced as entry, index (index)}{index > 0 ? ', ' : ''}{#if entry.href}<a
            href={entry.href}
          >
            {entry.text}
          </a>{:else}{entry.text}{/if}{/each}
    </p>
  {/if}
  {#if references.length}
    <p class="label">{record.ending === 'obstruction_claimed' ? 'Its evidence' : 'It cites'}</p>
    <ul class="links">
      {#each references as reference, index (index)}
        <li>
          {#if reference.href}<a href={reference.href}>
              {reference.text}
            </a>{:else}{reference.text}{/if}{#if reference.note}: <span class="tried">
              {reference.note}
            </span>{/if}
        </li>
      {/each}
    </ul>
  {/if}
  {#if provenance.basis !== null || provenance.anchors.length}
    <p class="muted">
      {#if provenance.basis !== null}Basis: {provenance.basis}.{/if}
      {#if provenance.anchors.length}Anchored on {#each provenance.anchors as anchor, i (i)}{i > 0
            ? '; '
            : ''}{#if anchor.href}<a href={anchor.href}>
              {anchor.text}
            </a>{:else}{anchor.text}{/if}{#if anchor.quote !== null}: “<span class="tried">
              {anchor.quote}
            </span>”{/if}{/each}.{/if}
    </p>
  {/if}
  {#if record.part_of}<p class="muted">Part of work record {visible(record.part_of)}</p>{/if}
  <p class="muted">
    Reason: {visible(record.reason)}{#if record.provenance}; {provenanceText(
        record.provenance,
      )}{/if}
  </p>
  {#if children}{@render children()}{/if}
</li>

<style>
  .work {
    border-top: 1px solid var(--border, #9996);
    padding: 0.4em 0;
    list-style: none;
    overflow-wrap: anywhere;
  }
  .work p {
    margin: 0.2em 0;
  }
  .tried {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  .label {
    font-size: 0.9em;
  }
  .claimed {
    color: var(--approximate);
  }
</style>
