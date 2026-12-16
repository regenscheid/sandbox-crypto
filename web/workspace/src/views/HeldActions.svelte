<!-- SPDX-License-Identifier: MIT -->
<!--
  What the user can do with a held message or work request that the session's Resume
  would not send now (`release` `send_again`, or `stops_research`, which stops the research
  it was offered to; RS-11, RS-12): send it again, once, as fresh input, or discard it. A
  queued message that waits for the model service can only be discarded (`resend` false).
  Props only: the chat panel makes the request (`act`).
-->
<script lang="ts">
  import type { SettleAction } from '../lib/chat';

  let {
    act,
    busy = false,
    resend = true,
    label = 'This held message',
  }: {
    act: (action: SettleAction) => void;
    busy?: boolean;
    /** Offer Send again too. */
    resend?: boolean;
    label?: string;
  } = $props();
</script>

<div class="held-actions" role="group" aria-label={label}>
  {#if resend}<button disabled={busy} onclick={() => act('resend')}>Send again</button>{/if}
  <button disabled={busy} onclick={() => act('discard')}>Discard</button>
</div>

<style>
  .held-actions {
    display: flex;
    gap: 8px;
    margin-top: 6px;
  }
</style>
