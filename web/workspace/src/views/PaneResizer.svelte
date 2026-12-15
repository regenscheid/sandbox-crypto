<!-- SPDX-License-Identifier: MIT -->
<script lang="ts">
  // `side` is where the pane it sizes is: on the right (the default) dragging left widens
  // it; on the left, dragging right does.
  let {
    width = $bindable(460),
    maxWidth = Math.floor(window.innerWidth / 2),
    label = 'Resize research pane',
    side = 'right',
  }: { width?: number; maxWidth?: number; label?: string; side?: 'left' | 'right' } = $props();
  let start: { x: number; width: number } | null = null;
  const clamp = (value: number) => Math.min(maxWidth, Math.max(320, value));
  const widens = $derived(side === 'right' ? 'ArrowLeft' : 'ArrowRight');
</script>

<!-- A focusable separator is the ARIA window-splitter pattern; arrows adjust its value. -->
<!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions -->
<div
  class="pane-resizer"
  role="separator"
  tabindex="0"
  aria-label={label}
  aria-orientation="vertical"
  aria-valuemin="320"
  aria-valuemax={maxWidth}
  aria-valuenow={width}
  onkeydown={(event) => {
    if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) {
      event.preventDefault();
      width = clamp(
        event.key === 'Home'
          ? 320
          : event.key === 'End'
            ? maxWidth
            : width + (event.key === widens ? 24 : -24),
      );
    }
  }}
  onpointerdown={(event) => {
    if (event.button !== 0) return;
    start = { x: event.clientX, width };
    event.currentTarget.setPointerCapture(event.pointerId);
  }}
  onpointermove={(event) => {
    if (start) {
      const moved = event.clientX - start.x;
      width = clamp(start.width + (side === 'right' ? -moved : moved));
    }
  }}
  onpointerup={() => {
    start = null;
  }}
  onpointercancel={() => {
    start = null;
  }}
  onlostpointercapture={() => {
    start = null;
  }}
></div>
