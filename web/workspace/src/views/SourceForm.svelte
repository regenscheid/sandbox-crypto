<!-- SPDX-License-Identifier: MIT -->
<!-- Add a skill-pack source, or change one (docs/specs/managed-connectors-and-skills.md,
     MC-34, MC-46): its name, git URL, ref and the pack's directory, and whether its imports
     run the model pass. A new source is pinned in no project (MC-30); it is fetched only
     when asked, and only from a host the helper policy lists (MC-35). -->
<script lang="ts">
  import { untrack } from 'svelte';
  import { api } from '../lib/api';
  import type { ManagedOverview, ManagedSource } from '../lib/api-types';
  import { expectedOf } from '../lib/managed';
  import ErrorMessage from './ErrorMessage.svelte';

  let {
    overview,
    source = null,
    done,
    cancel,
  }: {
    overview: ManagedOverview;
    source?: ManagedSource | null;
    done: () => void;
    cancel: () => void;
  } = $props();
  const initial = untrack(() => source);
  const adding = $derived(source === null);
  let name = $state(initial?.name ?? '');
  let git = $state(initial?.origin ?? '');
  let ref = $state(initial?.ref ?? '');
  let path = $state(initial?.path ?? '');
  let modelPass = $state(initial?.model_pass ?? false);
  let busy = $state(false);
  let failure = $state<unknown>(null);

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (busy) return;
    busy = true;
    failure = null;
    const named = name.trim();
    try {
      const expected = adding
        ? expectedOf(overview, 'source', named, null)
        : (source?.meta.revision ?? 0);
      await api.writeSource(named, adding ? 'add' : 'change', expected, {
        git: git.trim(),
        ref: ref.trim() || null,
        path: path.trim() || null,
        model_pass: modelPass,
      });
      done();
    } catch (caught) {
      failure = caught;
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
    and only from a host the operator's helper policy lists.
  </p>
  {#if failure}<ErrorMessage error={failure} />{/if}
  <div class="buttons">
    <button type="submit" class="primary-button" disabled={busy}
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
