<!-- SPDX-License-Identifier: MIT -->
<!--
  The messages no run has delivered, each with its state, and what the session is doing
  before a run can start, when the server says (`startingText`, chat.ts). Message text is
  shown as text, never as HTML. `sending` is the user's message on its way, shown at once
  rather than at the chat's next read. A held message that no Resume would send now offers
  Send again and Discard (`settle`); a queued one says when it waits for the model service
  (`waitingForModel`), and offers Discard. Props only, so the chat panel's polling stays in
  ChatPanel.svelte.
-->
<script lang="ts">
  import {
    CONTINUATION_AUTHOR,
    messageState,
    settleable,
    type ChatMessage,
    type SettleAction,
  } from '../lib/chat';
  import { splitAttachments } from '../lib/uploads';
  import FileChips from './FileChips.svelte';
  import HeldActions from './HeldActions.svelte';

  let {
    messages,
    starting = null,
    sending = null,
    waitingForModel = false,
    settle = null,
    busy = false,
    others = null,
  }: {
    messages: readonly ChatMessage[];
    starting?: string | null;
    sending?: string | null;
    /** The research a queued message would join waits for the model service. */
    waitingForModel?: boolean;
    /** Send a held message again, or discard it, where no Resume would send it now; or
     * discard one that waits for the model service. */
    settle?: ((message: ChatMessage, action: SettleAction) => void) | null;
    /** A request of the chat's is on its way: its buttons wait. */
    busy?: boolean;
    /** The other items held for a held item's research, by its root and ID (`heldWith`):
     * what a Send again or Discard that stops that research leaves to the user too. */
    others?: ((root: string | null, id: string) => string[]) | null;
  } = $props();
  const state = (message: ChatMessage) =>
    messageState(message, waitingForModel, others?.(message.root, message.message_id) ?? []);
</script>

{#if starting}<p role="status" class="transcript-note">{starting}</p>{/if}
{#if messages.length || sending !== null}
  <ul class="waiting-messages">
    {#each messages as message (message.message_id)}
      {@const split = splitAttachments(message.text)}
      {#if message.author === CONTINUATION_AUTHOR}
        <li class="continuation">
          <details>
            <summary>{state(message)} · Continuation</summary>
            <span class="text">{split.text}</span>
          </details>
        </li>
      {:else}
        <li class="bubble">
          <span class="meta">{state(message)}</span>
          <span class="text">{split.text}</span>
          <FileChips files={split.files} />
          {#if settle && message.state === 'held' && settleable(message.release)}
            <HeldActions act={(action) => settle?.(message, action)} {busy} />
          {:else if settle && message.state === 'queued' && waitingForModel && message.offered === null}
            <HeldActions
              act={(action) => settle?.(message, action)}
              {busy}
              resend={false}
              label="This waiting message"
            />
          {/if}
        </li>
      {/if}
    {/each}
    {#if sending !== null}
      {@const split = splitAttachments(sending)}
      <li class="bubble sending">
        <span class="meta">Sending…</span>
        <span class="text">{split.text}</span>
      </li>
    {/if}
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
  .sending {
    opacity: 0.7;
  }
  .meta {
    display: block;
    font-size: 12px;
    color: var(--muted);
  }
  .continuation {
    align-self: flex-end;
    max-width: 80%;
    font-size: 13px;
    color: var(--muted);
    text-align: right;
  }
  .continuation summary {
    cursor: pointer;
  }
  .continuation .text {
    display: block;
    margin-top: 6px;
    text-align: left;
    color: var(--body-text);
  }
</style>
