<!-- SPDX-License-Identifier: MIT -->
<!-- A server's credential, typed once and sealed in this browser (docs/specs/managed-
     connectors-and-skills.md, MC-18, MC-19, MC-22, MC-23): one field a provider key, sealed
     to the registrar's public key the moment the form is sent and emptied then, whatever
     happens next; only the envelope leaves the page, and nothing shows a value again.
     Setting it again is a rotation, which is no revocation. It is sealed for the server as
     the form opened with it, and names the credential's revision read then (MC-3): a
     server or credential changed meanwhile is never written over, and the form offers to
     open again as they are now. The fields are no password fields and in no form
     (`SecretField`), so that no password manager offers to keep a value. -->
<script lang="ts">
  import { untrack } from 'svelte';
  import { api } from '../lib/api';
  import type { ManagedOverview, ManagedServer } from '../lib/api-types';
  import { expectedOf, stale } from '../lib/managed';
  import { newWrite, seal, sealedNow, SealingError, type Bound } from '../lib/sealing';
  import { visible } from '../lib/text';
  import ErrorMessage from './ErrorMessage.svelte';
  import SecretField from './SecretField.svelte';

  let {
    server,
    overview,
    done,
    cancel,
    refresh = null,
  }: {
    server: ManagedServer;
    overview: ManagedOverview;
    done: () => void;
    cancel: () => void;
    /** Reads the page's records again, after a conflict. */
    refresh?: (() => Promise<void>) | null;
  } = $props();
  const id = $props.id();

  interface Opened {
    name: string;
    provider: string;
    headers: Record<string, string>;
    scheme: string | null;
    /** The server's revision, which a change since the form opened moves. */
    revision: number;
    /** The credential's revision read, which the setting names. */
    expected: number;
    rotation: boolean;
  }
  const open = (from: ManagedServer, records: ManagedOverview): Opened => ({
    name: from.name,
    provider: from.provider,
    headers: { ...from.headers },
    scheme: from.scheme,
    revision: from.meta.revision,
    expected: expectedOf(records, 'credential', from.name, from.credential?.meta),
    rotation: from.credential !== null && from.credential.meta.status !== 'removed',
  });
  /** The server and its credential as the form opened with them. */
  let opened = $state<Opened>(untrack(() => open(server, overview)));
  const keys = $derived([...new Set(Object.values(opened.headers))].sort());
  /** The values typed, by key: here only until the form is sent, then emptied. */
  let values = $state<Record<string, string>>({});
  let busy = $state(false);
  let failure = $state<unknown>(null);
  /** The server or its credential changed since the form opened; nothing was set. */
  let moved = $state(false);
  /** A key with no value typed: nothing is sealed, and nothing is emptied. */
  let missing = $state<string[]>([]);

  function empty() {
    for (const key of Object.keys(values)) values[key] = '';
  }

  /** Open again with the server and credential as they are now. */
  function reload() {
    empty();
    opened = untrack(() => open(server, overview));
    moved = false;
    missing = [];
    failure = null;
  }

  async function submit() {
    if (busy) return;
    missing = keys.filter((key) => !values[key]);
    if (missing.length) return;
    if (untrack(() => server.meta.revision) !== opened.revision) {
      // Its headers, scheme or provider may have moved: a value sealed for the server as
      // it was would not open for it as it is. Sent or not, the values go.
      empty();
      moved = true;
      return;
    }
    busy = true;
    failure = null;
    const typed: Record<string, string> = {};
    for (const key of keys) typed[key] = values[key] ?? '';
    empty();
    try {
      const key = await api.sealingKey();
      const bound: Bound = {
        // The page knows no deployment of its own: the key's is the one sealed for.
        deployment: key.deployment,
        server: opened.name,
        write: newWrite(),
        sealed_at: sealedNow(),
        provider: opened.provider,
        headers: opened.headers,
        scheme: opened.scheme,
      };
      const envelope = await seal(key, bound, typed);
      // The server's revision it was sealed for: one changed since is refused at once.
      await api.setCredential(opened.name, opened.expected, envelope, opened.revision);
      done();
    } catch (caught) {
      if (stale(caught)) {
        await refresh?.().catch(() => undefined);
        moved = true;
      } else failure = caught;
    } finally {
      for (const key of Object.keys(typed)) typed[key] = '';
      busy = false;
    }
  }
</script>

<div class="credential-form" role="group" aria-labelledby={`${id}-title`}>
  <h4 id={`${id}-title`}>
    {opened.rotation ? 'Rotate' : 'Set'} the credential of <code>{visible(opened.name)}</code>
  </h4>
  <p class="muted">
    Sealed in this browser to the deployment's key before it is sent: the workspace and control see
    only the envelope, and nothing shows a value again. The registrar puts it into the provider <code>
      {visible(opened.provider)}
    </code>.
  </p>
  {#each keys as key (key)}
    {@const headers = Object.entries(opened.headers)
      .filter(([, named]) => named === key)
      .map(([header]) => header)}
    <label>
      {key}
      <span class="muted">
        sent as {headers.map(visible).join(', ')}{opened.scheme
          ? ` after ${visible(opened.scheme)}`
          : ''}
      </span>
      <SecretField bind:value={values[key]} onenter={() => void submit()} />
    </label>
  {/each}
  {#if opened.rotation}<p class="muted" role="note">
      A rotation is not a revocation: a connector sandbox already running may keep the old value for
      the connections it opens. Revoke the old one upstream if it must stop working.
    </p>{/if}
  {#if missing.length}<p class="problem" role="alert">
      Type a value for {missing.join(', ')}.
    </p>{/if}
  {#if moved}<p class="problem" role="alert">
      {opened.name} or its credential changed since this form opened, and nothing was set: a value sealed
      for it as it was would not do.
      <button type="button" class="link-button" onclick={reload}>Open it again as it is now</button>
    </p>{/if}
  {#if failure instanceof SealingError}<p class="problem" role="alert">
      {failure.message}. Type the values again.
    </p>
  {:else if failure}<ErrorMessage error={failure} />{/if}
  <div class="buttons">
    <button
      type="button"
      class="primary-button"
      disabled={busy || moved}
      onclick={() => void submit()}
    >
      {busy ? 'Sealing…' : 'Seal and set'}
    </button>
    <button
      type="button"
      disabled={busy}
      onclick={() => {
        empty();
        cancel();
      }}
    >
      Cancel
    </button>
  </div>
</div>

<style>
  .credential-form {
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
</style>
