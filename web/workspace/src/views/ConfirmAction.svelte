<!-- SPDX-License-Identifier: MIT -->
<!-- An action that asks first, in a small dialog beside its button: what it does and to
     what, then Confirm or Cancel. A refusal stays in the dialog, with the server's words. -->
<script lang="ts">
  import type { Snippet } from 'svelte';
  import ErrorMessage from './ErrorMessage.svelte';
  import Popover from './Popover.svelte';

  let {
    label,
    confirm,
    disabled = false,
    title = null,
    align = 'left',
    action,
    children,
  }: {
    label: string;
    confirm: string;
    disabled?: boolean;
    title?: string | null;
    align?: 'left' | 'right';
    action: () => Promise<void>;
    children: Snippet;
  } = $props();
  let open = $state(false);
  let busy = $state(false);
  let failure = $state<unknown>(null);
  $effect(() => {
    if (open) failure = null; // each opening asks afresh
  });

  async function run() {
    if (busy) return;
    busy = true;
    failure = null;
    try {
      await action();
      open = false;
    } catch (caught) {
      failure = caught;
    } finally {
      busy = false;
    }
  }
</script>

<Popover {label} bind:open {disabled} {title} {align}>
  {@render children()}
  {#if failure}<ErrorMessage error={failure} />{/if}
  <div class="buttons">
    <button type="button" class="primary-button" disabled={busy} onclick={() => void run()}
      >{busy ? 'Working…' : confirm}</button
    >
    <button type="button" disabled={busy} onclick={() => (open = false)}>Cancel</button>
  </div>
</Popover>
