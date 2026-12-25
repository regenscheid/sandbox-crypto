<!-- SPDX-License-Identifier: MIT -->
<!--
  The session's work requests held for the user (RS-6b, RS-12; the owner's decision of
  2026-12-15): comments addressed to the agent that a run of research work was offered and
  did not answer, or that the user's Stop held as they waited, held as its messages are,
  with Send again and Discard where no Resume would send one now (`settle`). A comment's
  words are shown as text. Props only, so the chat panel's polling stays in ChatPanel.svelte.
-->
<script lang="ts">
  import { requestState, settleable, type HeldRequest, type SettleAction } from '../lib/chat';
  import HeldActions from './HeldActions.svelte';

  let {
    requests,
    settle = null,
    busy = false,
    others = null,
  }: {
    requests: readonly HeldRequest[];
    /** Send a held request again, or discard it, where no Resume would send it now. */
    settle?: ((request: HeldRequest, action: SettleAction) => void) | null;
    /** A request of the chat's is on its way: its buttons wait. */
    busy?: boolean;
    /** The other items held for a held item's research, by its root and ID (`heldWith`):
     * what a Send again or Discard that stops that research leaves to the user too. */
    others?: ((root: string | null, id: string) => string[]) | null;
  } = $props();
</script>

{#if requests.length}
  <ul class="waiting-messages" aria-label="Held work requests">
    {#each requests as request (request.request_id)}
      <li class="bubble">
        <span class="meta">
          Work request on a document · {requestState(
            request,
            others?.(request.root, request.request_id) ?? [],
          )}
        </span>
        <span class="text">{request.text}</span>
        {#if settle && settleable(request.release)}
          <HeldActions
            act={(action) => settle?.(request, action)}
            {busy}
            label="This held work request"
          />
        {/if}
      </li>
    {/each}
  </ul>
{/if}

<style>
  .text {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  .bubble {
    max-width: 80%;
    background: var(--subtle);
    border-radius: 16px;
    padding: 10px 14px;
  }
  .meta {
    display: block;
    font-size: 12px;
    color: var(--muted);
  }
</style>
