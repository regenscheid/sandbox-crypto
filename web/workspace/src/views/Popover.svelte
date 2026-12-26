<!-- SPDX-License-Identifier: MIT -->
<!-- A button and the small dialog it opens beside itself, not in a side panel (the owner's
     decision of 2026-12-15): a form or a confirmation where its action is. Escape closes
     it, and so does a click outside it, unless it holds a form being filled (`keep`). -->
<script lang="ts">
  import type { Snippet } from 'svelte';

  let {
    label,
    open = $bindable(false),
    disabled = false,
    title = null,
    primary = false,
    align = 'left',
    keep = false,
    children,
  }: {
    label: string;
    open?: boolean;
    disabled?: boolean;
    /** Why the button is disabled, or what it does. */
    title?: string | null;
    primary?: boolean;
    align?: 'left' | 'right';
    keep?: boolean;
    children: Snippet;
  } = $props();
  let root: HTMLElement;
</script>

<svelte:window
  onpointerdown={(event) => {
    if (open && !keep && !root.contains(event.target as Node)) open = false;
  }}
  onkeydown={(event) => {
    if (open && event.key === 'Escape') open = false;
  }}
/>
<span class="popover-anchor" bind:this={root}>
  <button
    type="button"
    class:primary-button={primary}
    {disabled}
    title={title ?? undefined}
    aria-haspopup="dialog"
    aria-expanded={open}
    onclick={() => (open = !open)}
  >
    {label}
  </button>
  {#if open}
    <div class="action-popover" class:right={align === 'right'} role="dialog" aria-label={label}>
      {@render children()}
    </div>
  {/if}
</span>
