<!-- SPDX-License-Identifier: MIT -->
<!-- One recorded file at exactly the revision the address names (research artifacts,
     RA-37), as a ledger entry's evidence, a work record's reference, an anchor or a
     result's pinned file leads to it: in the file viewer (ArtifactViewer), the one view of
     a file. The revision is read from the artifact's revisions below the next one, so the
     one asked for comes first; a revision the project does not hold says so, and no other
     is ever shown in its place. Choosing another revision moves the address to it, and
     keeps the viewer with the revisions it has listed; closing goes to the project's
     Artifacts page. -->
<script lang="ts">
  import { untrack } from 'svelte';
  import { api, ApiError } from '../lib/api';
  import type { ArtifactEntry } from '../lib/api-types';
  import { artifactRevisionHref, artifactsHref, MAX_REVISION, projectHref } from '../lib/router';
  import ArtifactViewer from './ArtifactViewer.svelte';
  import ErrorMessage from './ErrorMessage.svelte';

  let {
    projectId,
    artifactId,
    revision,
  }: { projectId: string; artifactId: string; revision: number } = $props();

  /** The revision shown: the one the address names; none while it is read. */
  let entry = $state<ArtifactEntry | null>(null);
  let viewer = $state(false);
  /** What the project does not hold, once read: the file, or this revision of it. */
  let missing = $state<'file' | 'revision' | null>(null);
  let error = $state<unknown>(null);

  async function read(wanted: number): Promise<void> {
    entry = null;
    missing = null;
    error = null;
    try {
      // The revisions below the next one, newest first: the one wanted comes first. At the
      // largest revision a route names there is no next one to ask below.
      const page = await api.artifactRevisions(
        projectId,
        artifactId,
        wanted < MAX_REVISION ? wanted + 1 : null,
      );
      if (wanted !== revision) return; // The address has moved on.
      viewer = page.viewer;
      const found = page.revisions[0];
      if (found?.revision === wanted) entry = found;
      else missing = 'revision';
    } catch (caught) {
      if (wanted !== revision) return;
      if (caught instanceof ApiError && caught.status === 404) missing = 'file';
      else error = caught;
    }
  }
  // The route keys this view by the project and the artifact, so only the revision changes
  // here. One just chosen in the viewer is at hand, and is not read again.
  $effect(() => {
    const wanted = revision;
    untrack(() => {
      if (entry?.revision !== wanted) void read(wanted);
    });
  });
</script>

<nav class="trail">
  <a href="#/">Projects</a> / <a href={projectHref(projectId)}>{projectId}</a> /
  <a href={artifactsHref(projectId)}>Artifacts</a> /
</nav>
<h1>File revision {revision}</h1>
{#if entry}
  <ArtifactViewer
    {projectId}
    {entry}
    {viewer}
    close={() => {
      location.hash = artifactsHref(projectId);
    }}
    choose={(picked) => {
      entry = picked;
      location.hash = artifactRevisionHref(projectId, artifactId, picked.revision);
    }}
  />
{:else if error}
  <ErrorMessage {error} />
  <button type="button" onclick={() => read(revision)}>Try again</button>
{:else if missing}
  <p class="empty-note">
    {missing === 'file'
      ? 'This project does not hold this file.'
      : `This file has no revision ${revision}.`}
  </p>
  <p><a href={artifactsHref(projectId)}>The project's files</a></p>
{:else}
  <p class="muted">Opening…</p>
{/if}
