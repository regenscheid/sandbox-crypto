<!-- SPDX-License-Identifier: MIT -->
<!--
  The session's Artifacts panel beside the chat (B10, item 6): the artifact chosen from a
  strip under the conversation's steps, in the file viewer with its revisions; with none
  chosen, the session's files as the Artifacts page lists them, narrower (the owner's
  decision of 2026-12-15: one view of a thing, in the page or the pane), each opening in
  the viewer. The choice is kept with the session's other panel state, by the
  artifact and its revision, and read again from its revisions after a reload.
-->
<script lang="ts">
  import { untrack } from 'svelte';
  import { api, ARTIFACT_LISTING_MAX_BYTES } from '../lib/api';
  import type { ArtifactEntry, ArtifactListing } from '../lib/api-types';
  import type { ArtifactChoice } from '../lib/artifactStrip';
  import { get } from '../lib/http';
  import { visible } from '../lib/text';
  import ArtifactViewer from './ArtifactViewer.svelte';
  import ArtifactsPage from './ArtifactsPage.svelte';
  import ErrorMessage from './ErrorMessage.svelte';

  let {
    projectId,
    sessionId,
    choice,
    choose,
  }: {
    projectId: string;
    sessionId: string;
    choice: ArtifactChoice | null;
    /** Show another artifact or revision, or with null the session's list. */
    choose: (entry: ArtifactEntry | null) => void;
  } = $props();

  // Whether the viewer is on, which a listing says: for a file chosen under a step, before
  // the list has been shown. The list itself is the Artifacts page's (ArtifactsPage).
  let viewer = $state(false);
  void untrack(() =>
    get<ArtifactListing>(
      `/projects/${encodeURIComponent(projectId)}/artifacts?${new URLSearchParams({ session: sessionId })}`,
      { maxBytes: ARTIFACT_LISTING_MAX_BYTES },
    )
      .then((page) => (viewer = page.viewer))
      .catch(() => {}),
  );

  /** The most pages of revisions read to find a kept choice's entry. */
  const REVISION_PAGES = 5;
  let resolving = $state<unknown>(null);
  let missing = $state<string | null>(null);
  const wanted = $derived(choice && !choice.entry ? `${choice.artifact}:${choice.revision}` : '');
  $effect(() => {
    if (!wanted) return;
    const { artifact, revision } = untrack(() => choice!);
    resolving = null;
    missing = null;
    let cancelled = false;
    void (async () => {
      try {
        let before: number | null = null;
        for (let page = 0; page < REVISION_PAGES; page++) {
          const found = await api.artifactRevisions(projectId, artifact, before);
          const entry = found.revisions.find((item) => item.revision === revision);
          if (cancelled) return;
          if (entry) return choose(entry);
          before = found.next_before;
          if (before === null) break;
        }
        if (!cancelled) missing = `Revision ${revision} of this artifact is not listed.`;
      } catch (caught) {
        if (!cancelled) resolving = caught;
      }
    })();
    return () => {
      cancelled = true;
    };
  });
</script>

{#if choice?.entry}
  {@const entry = choice.entry}
  <ArtifactViewer
    {projectId}
    {entry}
    {viewer}
    close={() => choose(null)}
    choose={(picked) => choose(picked)}
  />
{:else if choice}
  <p class="muted" role="status">
    {missing ??
      (resolving ? '' : `Reading revision ${choice.revision} of ${visible(choice.artifact)}…`)}
  </p>
  {#if resolving}<ErrorMessage error={resolving} />{/if}
  {#if resolving || missing}
    <button type="button" class="link-button" onclick={() => choose(null)}>
      The session's artifacts
    </button>{/if}
{:else}
  <!-- The session's files, as the Artifacts page shows them, narrower: one view of them. -->
  <ArtifactsPage
    {projectId}
    {sessionId}
    compact
    open={(entry, shown) => {
      viewer = shown;
      choose(entry);
    }}
  />
{/if}
