<!-- SPDX-License-Identifier: MIT -->
<!-- An `oauth` server's connection (docs/specs/managed-connectors-and-skills.md, MC-46,
     MC-51 to MC-60) as rows of the facts list it sits in, alike on the Settings page's
     server card and in a project's servers: its state and what is under way, the
     authorization server and the client it registered, the scopes granted and those a call
     was refused for, the access token's expiry and refresh, an open sign-in and how it is
     completed, and what came of the last revocation, with the grants still being revoked.
     Every user's to read; each value is the server's text, shown as text. -->
<script lang="ts">
  import type { Shown } from '../lib/api-types';
  import {
    attemptLine,
    connectionLine,
    isLive,
    notRevoked,
    stepLine,
    tokenLine,
  } from '../lib/connections';
  import { visible } from '../lib/text';
  import ErrorMessage from './ErrorMessage.svelte';

  let { found, failure = null }: { found: Shown | null; failure?: unknown } = $props();
  const held = $derived(found?.connection ?? null);
  const registration = $derived(held?.registration ?? null);
  const live = $derived(isLive(found));
</script>

<dt>Connection</dt>
{#if found === null || held === null}
  <dd>
    Not known here.
    {#if failure}<ErrorMessage error={failure} />{/if}
  </dd>
{:else}
  <dd>
    {connectionLine(found)}
    {#if live && stepLine(found)}<br /><span class="muted">{stepLine(found)}</span>{/if}
  </dd>
  {#if registration}
    <dt>Signs in at</dt>
    <dd>
      <code>{visible(registration.issuer)}</code>
      <span class="muted"
        >· client <code>{visible(registration.client_id)}</code>{registration.revocation_endpoint
          ? ''
          : ' · names no revocation endpoint, so a disconnect cannot revoke its grant'}</span
      >
    </dd>
  {/if}
  {#if live || held.wanted.length}
    <dt>Scopes</dt>
    <dd>
      {#if live}Granted: {held.scopes.length
          ? held.scopes.map(visible).join(' ')
          : 'none named'}{/if}
      {#if held.wanted.length}<span class="warn-text"
          >{live ? ' · ' : ''}Refused to a call, not granted: {held.wanted
            .map(visible)
            .join(' ')}</span
        >{/if}
    </dd>
  {/if}
  {#if tokenLine(found)}
    <dt>Access token</dt>
    <dd>{tokenLine(found)}</dd>
  {/if}
  {#if attemptLine(found)}
    <dt>Sign-in</dt>
    <dd>{attemptLine(found)}</dd>
  {/if}
  {#if held.revocation || held.revoking}
    <dt>Revocation</dt>
    <dd>
      {#if held.revocation}<span class:warn-text={notRevoked(held.revocation)}
          >{visible(held.revocation)}</span
        >{/if}
      {#if held.revoking}<span class="muted"
          >{held.revocation ? ' · ' : ''}revoking {held.revoking}
          {held.revoking === 1 ? 'old grant' : 'old grants'}</span
        >{/if}
    </dd>
  {/if}
{/if}

<style>
  .warn-text {
    color: var(--warn-text);
  }
</style>
