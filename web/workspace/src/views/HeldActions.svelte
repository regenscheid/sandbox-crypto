<!-- SPDX-License-Identifier: MIT -->
<!--
  What the user can do with a held message that the session's Resume would not send now
  (`release` `send_again`, RS-11, RS-12): send it again, once, as fresh input, or discard
  it. Props only: the chat panel makes the request.
-->
<script lang="ts">
  import type { ChatMessage, SettleAction } from '../lib/chat';

  let {
    message,
    settle,
    busy = false,
  }: {
    message: ChatMessage;
    settle: (message: ChatMessage, action: SettleAction) => void;
    busy?: boolean;
  } = $props();
</script>

<div class="held-actions" role="group" aria-label="This held message">
  <button disabled={busy} onclick={() => settle(message, 'resend')}>Send again</button>
  <button disabled={busy} onclick={() => settle(message, 'discard')}>Discard</button>
</div>

<style>
  .held-actions {
    display: flex;
    gap: 8px;
    margin-top: 6px;
  }
</style>
