<!-- SPDX-License-Identifier: MIT -->
<!-- Pin a managed source's fetched revision in a project (docs/specs/managed-connectors-
     and-skills.md, MC-41, MC-48): a source and one of its fetched revisions, with the
     skills it adds and removes against the current pin, then, once pinned, the skills
     added, removed and changed as the pin made it. Runs started afterwards get it; running
     runs keep theirs. An admin's action, which a member sees disabled with the reason. -->
<script lang="ts">
  import { api } from '../lib/api';
  import type {
    ManagedOverview,
    ManagedPinChange,
    ProjectSkills,
    SkillImportView,
  } from '../lib/api-types';
  import { licenseLine, pinnable, revisionLine } from '../lib/managed';
  import { visible } from '../lib/text';
  import { managedBlock } from '../lib/viewer.svelte';
  import ErrorMessage from './ErrorMessage.svelte';
  import Popover from './Popover.svelte';

  let {
    projectId,
    overview,
    skills,
    changed,
  }: {
    projectId: string;
    overview: ManagedOverview;
    skills: ProjectSkills;
    changed: () => Promise<void>;
  } = $props();
  const blocked = $derived(managedBlock());
  const sources = $derived(pinnable(overview));
  let open = $state(false);
  let chosen = $state('');
  let revision = $state<number | null>(null);
  let report = $state<SkillImportView | null>(null);
  let busy = $state(false);
  let failure = $state<unknown>(null);
  let made = $state<ManagedPinChange | null>(null);

  const source = $derived(sources.find((item) => item.name === chosen) ?? null);
  const picked = $derived(
    source?.revisions.find((item) => item.import_id === revision) ?? source?.revisions[0] ?? null,
  );
  const current = $derived(skills.pins.find((pin) => pin.source === chosen) ?? null);
  const owner = $derived(source?.pins.find((pin) => pin.project === projectId)?.owner ?? null);
  const fileOwned = $derived(
    owner?.startsWith('file:')
      ? `Pinned here by the file ${visible(owner.slice(5))}: change it there.`
      : null,
  );
  const names = (found: SkillImportView | null) =>
    Array.isArray(found?.report.skills) ? (found.report.skills as unknown[]).map(String) : [];
  const preview = $derived.by(() => {
    if (report === null || picked === null || report.import_id !== picked.import_id) return null;
    const next = new Set(names(report));
    const before = new Set(current?.skills ?? []);
    return {
      added: [...next].filter((name) => !before.has(name)).sort(),
      removed: [...before].filter((name) => !next.has(name)).sort(),
      kept: [...next].filter((name) => before.has(name)).length,
    };
  });

  $effect(() => {
    const [name, wanted] = [chosen, picked?.import_id ?? null];
    report = null;
    if (!name || wanted === null) return;
    api.managedRevision(name, wanted).then(
      (found) => {
        if (chosen === name && picked?.import_id === wanted) report = found;
      },
      (caught) => {
        failure = caught;
      },
    );
  });

  async function pin() {
    if (busy || picked === null || source === null) return;
    busy = true;
    failure = null;
    made = null;
    try {
      const hash = picked.commit ?? picked.archive_sha256;
      made = await api.pinSource(projectId, source.name, hash);
      await changed();
    } catch (caught) {
      failure = caught;
    } finally {
      busy = false;
    }
  }
  const list = (value: unknown) =>
    Array.isArray(value) ? value.map((item) => visible(String(item))).join(', ') : '';
</script>

<Popover
  label="Pin a source"
  bind:open
  keep
  disabled={blocked !== null || sources.length === 0}
  title={blocked ?? (sources.length ? null : 'No managed source has a fetched revision yet')}
>
  <h4>Pin a fetched revision in {visible(projectId)}</h4>
  <label>
    Source <select bind:value={chosen}>
      <option value="" disabled>Choose a source</option>{#each sources as item (item.name)}<option
          value={item.name}
        >
          {visible(item.name)}
        </option>{/each}
    </select>
  </label>
  {#if source}
    <label>
      Revision <select
        value={picked?.import_id ?? ''}
        onchange={(event) => (revision = Number(event.currentTarget.value))}
      >
        {#each source.revisions as item (item.import_id)}<option value={item.import_id}>
            {revisionLine(item)}
          </option>{/each}
      </select>
    </label>
    {#if picked}<p class="muted">{licenseLine(picked.license)}</p>
      {#if picked.other_origin}<p class="problem">
          This revision was fetched from another origin than the source's now, {visible(
            picked.origin,
          )}.
        </p>{/if}{/if}
    {#if current}<p class="muted">
        Pinned now at <code>
          {(current.pinned.commit ?? current.pinned.archive_sha256 ?? '').slice(0, 12)}
        </code>, revision {current.revision}.
      </p>{/if}
    {#if preview}
      <p>
        Against the current pin: {preview.added.length} added, {preview.removed.length} removed,
        {preview.kept} kept (whether a kept one changed shows once it is pinned).
      </p>
      {#if preview.added.length}<p class="muted">
          Added: {preview.added.map(visible).join(', ')}
        </p>{/if}
      {#if preview.removed.length}<p class="muted">
          Removed: {preview.removed.map(visible).join(', ')}
        </p>{/if}
    {/if}
    {#if fileOwned}<p class="problem">{fileOwned}</p>{/if}
  {/if}
  {#if made}
    <p role="status">
      Pinned at <code>{made.revision.slice(0, 12)}</code>: runs started from now get it.
      {#if made.changes}Added: {list(made.changes.added) || 'none'}; removed: {list(
          made.changes.removed,
        ) || 'none'}; changed: {list(made.changes.changed) || 'none'}.{/if}
    </p>
  {/if}
  {#if failure}<ErrorMessage error={failure} />{/if}
  <div class="buttons">
    <button
      type="button"
      class="primary-button"
      disabled={busy || picked === null || fileOwned !== null}
      onclick={() => void pin()}
    >
      {busy ? 'Pinning…' : 'Pin'}
    </button>
    <button type="button" disabled={busy} onclick={() => (open = false)}>Close</button>
  </div>
</Popover>
