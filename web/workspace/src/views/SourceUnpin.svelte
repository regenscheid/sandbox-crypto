<!-- SPDX-License-Identifier: MIT -->
<!-- Unpin a source in a project (docs/specs/managed-connectors-and-skills.md, MC-41,
     MC-48): runs started afterwards are not given its skills; running runs keep theirs, and
     the project's overrides of its skills are kept for a later pin. An admin's action; a
     file's pin is the file's, and the built-in skills are excluded in the settings, never
     unpinned. -->
<script lang="ts">
  import { api } from '../lib/api';
  import type { ManagedOverview, ManagedPinChange } from '../lib/api-types';
  import { visible } from '../lib/text';
  import { managedBlock } from '../lib/viewer.svelte';
  import ConfirmAction from './ConfirmAction.svelte';

  let {
    projectId,
    source,
    overview,
    changed,
  }: {
    projectId: string;
    source: string;
    overview: ManagedOverview | null;
    changed: () => Promise<void>;
  } = $props();
  const owner = $derived(
    overview?.sources
      .find((item) => item.name === source)
      ?.pins.find((pin) => pin.project === projectId)?.owner ?? null,
  );
  const reason = $derived(
    source === 'builtin'
      ? 'The built-in skills are not unpinned: exclude one in the loading rules instead.'
      : (managedBlock() ??
          (owner?.startsWith('file:')
            ? `Pinned here by the file ${visible(owner.slice(5))}: change it there.`
            : null)),
  );
  let made = $state<ManagedPinChange | null>(null);
</script>

<ConfirmAction
  label="Unpin"
  confirm="Unpin it"
  disabled={reason !== null}
  title={reason}
  action={async () => {
    made = await api.unpinSource(projectId, source);
    await changed();
  }}
>
  <p>
    Unpin <code>{visible(source)}</code> in <strong>{visible(projectId)}</strong>? Runs started from
    now are not given its skills; running runs keep theirs, and your overrides of its skills are
    kept for a later pin.
  </p>
</ConfirmAction>
{#if reason && source !== 'builtin'}<p class="admin-only">{reason}</p>{/if}
{#if made}<p role="status">
    Unpinned: {Array.isArray(made.changes?.removed) ? made.changes.removed.length : 0} skills removed
    for runs started from now.
  </p>{/if}
