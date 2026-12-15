<!-- SPDX-License-Identifier: MIT -->
<!-- An action that asks first, in a small dialog beside its button: what it does and to
     what, then Confirm or Cancel. A refusal stays in the dialog, with the server's words.
     An action that changes a record names the revision the page showed when the dialog
     opened (MC-3): a change made meanwhile is a conflict, never overwritten, and the dialog
     then says so, the page shows the record as it is now, and Confirm asks again. -->
<script lang="ts">
  import { untrack, type Snippet } from 'svelte';
  import { stale } from '../lib/managed';
  import ErrorMessage from './ErrorMessage.svelte';
  import Popover from './Popover.svelte';

  let {
    label,
    confirm,
    disabled = false,
    title = null,
    align = 'left',
    revision = 0,
    refresh = null,
    action,
    children,
  }: {
    label: string;
    confirm: string;
    disabled?: boolean;
    title?: string | null;
    align?: 'left' | 'right';
    /** The revision of the record the action changes, as the page shows it. */
    revision?: number;
    /** Reads the page's records again, after a conflict. */
    refresh?: (() => Promise<void>) | null;
    /** Given the revision the page showed when the dialog opened, which it names. */
    action: (revision: number) => Promise<void>;
    children: Snippet;
  } = $props();
  let open = $state(false);
  let busy = $state(false);
  let failure = $state<unknown>(null);
  /** The record changed since the dialog opened: shown as it is now, to confirm again. */
  let moved = $state(false);
  let seen = $state(0);
  $effect(() => {
    if (open) {
      // Each opening asks afresh, about the record as the page shows it now.
      failure = null;
      moved = false;
      seen = untrack(() => revision);
    }
  });

  async function run() {
    if (busy) return;
    busy = true;
    failure = null;
    moved = false;
    try {
      await action(seen);
      open = false;
    } catch (caught) {
      if (stale(caught)) {
        await refresh?.().catch(() => undefined);
        seen = untrack(() => revision);
        moved = true;
      } else failure = caught;
    } finally {
      busy = false;
    }
  }
</script>

<Popover {label} bind:open {disabled} {title} {align}>
  {@render children()}
  {#if moved}<p class="problem" role="alert">
      It changed since this opened, and nothing was done. The page shows it as it is now: confirm
      again if you still want to.
    </p>{/if}
  {#if failure}<ErrorMessage error={failure} />{/if}
  <div class="buttons">
    <button type="button" class="primary-button" disabled={busy} onclick={() => void run()}
      >{busy ? 'Working…' : confirm}</button
    >
    <button type="button" disabled={busy} onclick={() => (open = false)}>Cancel</button>
  </div>
</Popover>
