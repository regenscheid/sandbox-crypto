<!-- SPDX-License-Identifier: MIT -->
<!-- Add a skill-pack source, or change one (docs/specs/managed-connectors-and-skills.md,
     MC-34, MC-46): its name, git URL, ref and the pack's directory, and whether its imports
     run the model pass. A new source is pinned in no project (MC-30); it is fetched only
     when asked, and only from a host the helper policy lists (MC-35). A change names the
     revision the form opened with (MC-3): one made meanwhile is a conflict, never
     overwritten, and the form offers the source as it is now. -->
<script lang="ts">
  import { untrack } from 'svelte';
  import { api, ApiError } from '../lib/api';
  import type { ManagedOverview, ManagedSource } from '../lib/api-types';
  import { expectedOf, fetchedOrigins, stale } from '../lib/managed';
  import ErrorMessage from './ErrorMessage.svelte';

  let {
    overview,
    source = null,
    done,
    cancel,
    refresh = null,
  }: {
    overview: ManagedOverview;
    source?: ManagedSource | null;
    done: () => void;
    cancel: () => void;
    /** Reads the page's records again, after a conflict. */
    refresh?: (() => Promise<void>) | null;
  } = $props();
  const adding = $derived(source === null);
  let name = $state('');
  let git = $state('');
  let ref = $state('');
  let path = $state('');
  let modelPass = $state(false);
  /** The revision of the source these fields were read from: the one a change names. */
  let read = $state(0);
  let busy = $state(false);
  let failure = $state<unknown>(null);
  /** The source changed since the form read it; nothing was saved. */
  let moved = $state(false);
  /** A source of this name was added meanwhile; nothing was saved, and the form is kept. */
  let taken = $state<string | null>(null);

  /** The fields as `from` holds them: the source as the form opens, or as it is now. */
  function fill(from: ManagedSource | null) {
    name = from?.name ?? '';
    git = from?.origin ?? '';
    ref = from?.ref ?? '';
    path = from?.path ?? '';
    modelPass = from?.model_pass ?? false;
    read = from?.meta.revision ?? 0;
  }
  fill(untrack(() => source));

  function reload() {
    fill(untrack(() => source));
    moved = false;
    failure = null;
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (busy) return;
    busy = true;
    failure = null;
    moved = false;
    taken = null;
    const named = name.trim();
    try {
      // An addition names the removed source's last revision, if any; a change, the
      // revision the form read, never the page's latest.
      const expected = adding ? expectedOf(overview, 'source', named, null) : read;
      await api.writeSource(named, adding ? 'add' : 'change', expected, {
        git: git.trim(),
        ref: ref.trim() || null,
        path: path.trim() || null,
        model_pass: modelPass,
      });
      done();
    } catch (caught) {
      if (adding && caught instanceof ApiError && caught.status === 409) {
        // Its name taken meanwhile, or a removed one's last revision moved on: the page's
        // records say which, read again.
        await refresh?.().catch(() => undefined);
        if (overview.sources.some((item) => item.name === named)) taken = named;
        else failure = caught;
      } else if (stale(caught)) {
        await refresh?.().catch(() => undefined);
        moved = true;
      } else failure = caught;
    } finally {
      busy = false;
    }
  }
</script>

<form class="source-form" onsubmit={submit}>
  <h4>{adding ? 'Add a skill source' : `Change ${source?.name}`}</h4>
  {#if adding}
    <label
      >Name <input
        bind:value={name}
        required
        maxlength="64"
        pattern="[a-z0-9\-]+"
        title="Lower-case letters, digits and '-': its skills' source name"
      /></label
    >
  {/if}
  <label
    >Git URL <input
      bind:value={git}
      required
      placeholder="https://github.com/OWNER/REPOSITORY"
    /></label
  >
  <label>Ref <input bind:value={ref} placeholder="a branch, a tag or a full commit hash" /></label>
  <label
    >The pack's directory <input bind:value={path} placeholder="(the repository's top)" /></label
  >
  <label class="check"
    ><input type="checkbox" bind:checked={modelPass} /> Run the model pass on its imports (topics and
    short descriptions, within a fetch's budget)</label
  >
  <p class="muted">
    {adding ? 'A new source is pinned in no project. ' : ''}Nothing fetches it until an admin asks,
    and only from an {fetchedOrigins(overview.source_schemes, 'or')} origin whose host the operator's
    helper policy lists.
  </p>
  {#if taken}<p class="problem" role="alert">
      A source named <code>{taken}</code> exists now: another admin, the CLI or a file added it meanwhile,
      and nothing was saved. Choose another name.
    </p>{/if}
  {#if moved}<p class="problem" role="alert">
      {source?.name ?? 'The source'} changed since this form read it, and nothing was saved: another admin,
      the CLI or a file changed it.
      <button type="button" class="link-button" onclick={reload}
        >Reload the form with its current values</button
      >
    </p>{/if}
  {#if failure}<ErrorMessage error={failure} />{/if}
  <div class="buttons">
    <button type="submit" class="primary-button" disabled={busy || moved}
      >{busy ? 'Saving…' : adding ? 'Add source' : 'Save'}</button
    >
    <button type="button" disabled={busy} onclick={cancel}>Cancel</button>
  </div>
</form>

<style>
  .source-form {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .check {
    display: flex !important;
    align-items: center;
    gap: 6px;
  }
</style>
