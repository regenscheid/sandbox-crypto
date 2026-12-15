<!-- SPDX-License-Identifier: MIT -->
<!-- A server's credential, typed once and sealed in this browser (docs/specs/managed-
     connectors-and-skills.md, MC-18, MC-19, MC-22, MC-23): one password field a provider
     key, sealed to the registrar's public key the moment the form is sent and emptied
     then, whatever happens next; only the envelope leaves the page, and nothing shows a
     value again. Setting it again is a rotation, which is no revocation. -->
<script lang="ts">
  import { api } from '../lib/api';
  import type { ManagedOverview, ManagedServer } from '../lib/api-types';
  import { expectedOf } from '../lib/managed';
  import { newWrite, seal, sealedNow, SealingError, type Bound } from '../lib/sealing';
  import { visible } from '../lib/text';
  import ErrorMessage from './ErrorMessage.svelte';

  let {
    server,
    overview,
    done,
    cancel,
  }: {
    server: ManagedServer;
    overview: ManagedOverview;
    done: () => void;
    cancel: () => void;
  } = $props();
  const keys = $derived([...new Set(Object.values(server.headers))].sort());
  const rotation = $derived(
    server.credential !== null && server.credential.meta.status !== 'removed',
  );
  /** The values typed, by key: here only until the form is sent, then emptied. */
  let values = $state<Record<string, string>>({});
  let busy = $state(false);
  let failure = $state<unknown>(null);

  function empty() {
    for (const key of Object.keys(values)) values[key] = '';
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (busy) return;
    busy = true;
    failure = null;
    const typed: Record<string, string> = {};
    for (const key of keys) typed[key] = values[key] ?? '';
    empty();
    try {
      const key = await api.sealingKey();
      const bound: Bound = {
        deployment: key.deployment,
        server: server.name,
        write: newWrite(),
        sealed_at: sealedNow(),
        provider: server.provider,
        headers: server.headers,
        scheme: server.scheme,
      };
      const envelope = await seal(key, bound, typed);
      const expected = expectedOf(overview, 'credential', server.name, server.credential?.meta);
      await api.setCredential(server.name, expected, envelope);
      done();
    } catch (caught) {
      failure = caught;
    } finally {
      for (const key of Object.keys(typed)) typed[key] = '';
      busy = false;
    }
  }
</script>

<form class="credential-form" onsubmit={submit} autocomplete="off">
  <h4>{rotation ? 'Rotate' : 'Set'} the credential of <code>{visible(server.name)}</code></h4>
  <p class="muted">
    Sealed in this browser to the deployment's key before it is sent: the workspace and control see
    only the envelope, and nothing shows a value again. The registrar puts it into the provider <code
      >{visible(server.provider)}</code
    >.
  </p>
  {#each keys as key (key)}
    {@const headers = Object.entries(server.headers)
      .filter(([, named]) => named === key)
      .map(([header]) => header)}
    <label
      >{key}
      <span class="muted"
        >sent as {headers.map(visible).join(', ')}{server.scheme
          ? ` after ${visible(server.scheme)}`
          : ''}</span
      >
      <input
        type="password"
        autocomplete="off"
        spellcheck="false"
        required
        maxlength="8192"
        bind:value={values[key]}
      /></label
    >
  {/each}
  {#if rotation}<p class="muted" role="note">
      A rotation is not a revocation: a connector sandbox already running may keep the old value for
      the connections it opens. Revoke the old one upstream if it must stop working.
    </p>{/if}
  {#if failure instanceof SealingError}<p class="problem" role="alert">
      {failure.message}. Type the values again.
    </p>
  {:else if failure}<ErrorMessage error={failure} />{/if}
  <div class="buttons">
    <button type="submit" class="primary-button" disabled={busy}
      >{busy ? 'Sealing…' : 'Seal and set'}</button
    >
    <button
      type="button"
      disabled={busy}
      onclick={() => {
        empty();
        cancel();
      }}>Cancel</button
    >
  </div>
</form>

<style>
  .credential-form {
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
</style>
