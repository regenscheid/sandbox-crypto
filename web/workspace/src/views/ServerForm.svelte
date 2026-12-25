<!-- SPDX-License-Identifier: MIT -->
<!-- Add a managed server, or change one's fields (docs/specs/managed-connectors-and-
     skills.md, MC-24, MC-46): its name, URL, MCP revision and auth mode; for `headers` each
     header with the provider key it takes, for `bearer` its one header and scheme, for
     `oauth` the scopes to ask; its purpose, and whether the index lists its tools one by
     one. A new server is assigned to no project (MC-30); for `headers` and `bearer` its
     values may be typed here, sealed in this browser once the server is stored. Its
     adopted provider and the servers behind it are the operator's, and kept as they are.
     A change names the revision the form opened with (MC-3): one made meanwhile is a
     conflict, never overwritten, and the form offers the server as it is now. The values'
     fields are no password fields and in no form, so that no password manager offers to
     keep them (`SecretField`). -->
<script lang="ts">
  import { untrack } from 'svelte';
  import { api, ApiError, type ServerBody } from '../lib/api';
  import type { ManagedOverview, ManagedServer } from '../lib/api-types';
  import { expectedOf, looksSecret, stale } from '../lib/managed';
  import { newWrite, seal, sealedNow, SealingError } from '../lib/sealing';
  import ErrorMessage from './ErrorMessage.svelte';
  import SecretField from './SecretField.svelte';

  let {
    overview,
    server = null,
    done,
    cancel,
    refresh = null,
  }: {
    overview: ManagedOverview;
    /** The server to change; null to add one. */
    server?: ManagedServer | null;
    done: () => void;
    cancel: () => void;
    /** Reads the page's records again, after a conflict. */
    refresh?: (() => Promise<void>) | null;
  } = $props();
  const id = $props.id();
  const adding = $derived(server === null);
  let form: HTMLFormElement;
  let name = $state('');
  let url = $state('');
  let revision = $state('2025-11-25');
  let auth = $state<ServerBody['auth']>('headers');
  let rows = $state<{ header: string; key: string }[]>([{ header: '', key: '' }]);
  let header = $state('Authorization');
  let bearerKey = $state('');
  let scheme = $state('Bearer');
  let scopes = $state('');
  let about = $state('');
  let index = $state(true);
  /** The revision of the server these fields were read from: the one a change names. */
  let read = $state(0);

  /** The fields as `from` holds them: the server as the form opens, or as it is now. */
  function fill(from: ManagedServer | null) {
    name = from?.name ?? '';
    url = from?.url ?? '';
    revision = from?.mcp_revision ?? '2025-11-25';
    auth = from?.auth ?? 'headers';
    rows =
      from && from.auth === 'headers'
        ? Object.entries(from.headers).map(([header, key]) => ({ header, key }))
        : [{ header: '', key: '' }];
    const bearer = from?.auth === 'bearer' ? Object.entries(from.headers)[0] : undefined;
    header = bearer?.[0] ?? 'Authorization';
    bearerKey = bearer?.[1] ?? '';
    scheme = from?.scheme ?? 'Bearer';
    scopes = from?.scopes.join(' ') ?? '';
    about = from?.about ?? '';
    index = from?.index ?? true;
    read = from?.meta.revision ?? 0;
  }
  fill(untrack(() => server));

  /** The values typed with a new server: here only until they are sealed, then emptied. */
  let values = $state<Record<string, string>>({});
  let busy = $state(false);
  let failure = $state<unknown>(null);
  let stored = $state(false);
  /** The server changed since the form read it; nothing was saved. */
  let moved = $state(false);
  /** A server of this name was added meanwhile; nothing was saved, and the form is kept. */
  let taken = $state<string | null>(null);
  /** The stored server's revision, which its values are sealed for. */
  let storedRevision = $state(0);
  /** A header's name or a key looks like a value, said once before saving. */
  let doubted = $state(false);

  const headers = $derived<Record<string, string>>(
    auth === 'headers'
      ? Object.fromEntries(
          rows
            .filter((row) => row.header.trim() || row.key.trim())
            .map((row) => [row.header.trim(), row.key.trim()]),
        )
      : auth === 'bearer'
        ? { [header.trim()]: bearerKey.trim() }
        : {},
  );
  const keys = $derived([...new Set(Object.values(headers))].filter(Boolean).sort());
  const suspect = $derived(
    Object.entries(headers).some(([named, key]) => looksSecret(named) || looksSecret(key)),
  );
  /** Values are typed here only for a new server, and only where the app sets credentials. */
  const withValues = $derived(
    adding &&
      (auth === 'headers' || auth === 'bearer') &&
      overview.app_credentials &&
      overview.sealing_key,
  );

  function empty() {
    for (const key of Object.keys(values)) values[key] = '';
  }

  /** The form as the server is now, after a conflict: what was typed here is set aside. */
  function reload() {
    fill(untrack(() => server));
    moved = false;
    failure = null;
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (busy) return;
    if (suspect && !doubted && !stored) {
      doubted = true;
      return;
    }
    busy = true;
    failure = null;
    moved = false;
    taken = null;
    const typed: Record<string, string> = {};
    const body: ServerBody = {
      url: url.trim() || null,
      mcp_revision: revision.trim(),
      auth,
      headers,
      scheme: auth === 'bearer' && scheme.trim() ? scheme.trim() : null,
      scopes: auth === 'oauth' ? scopes.split(/\s+/).filter(Boolean) : [],
      about: about.trim(),
      index,
    };
    const named = name.trim();
    try {
      if (!stored) {
        // An addition names the removed server's last revision, if any; a change, the
        // revision the form read, never the page's latest. The values stay in their
        // fields until the server is stored: a refused addition leaves the form as it was.
        const expected = adding ? expectedOf(overview, 'server', named, null) : read;
        const made = await api.writeServer(named, adding ? 'add' : 'change', expected, body);
        stored = true;
        storedRevision = made.meta.revision;
      }
      if (withValues) for (const key of keys) typed[key] = values[key] ?? '';
      empty();
      if (withValues && Object.values(typed).some(Boolean)) {
        const key = await api.sealingKey();
        const envelope = await seal(
          key,
          {
            deployment: key.deployment,
            server: named,
            write: newWrite(),
            sealed_at: sealedNow(),
            // A server the app adds takes the registrar's own provider (MC-50).
            provider: `ss-mcp-${named}`,
            headers,
            scheme: body.scheme,
          },
          typed,
        );
        await api.setCredential(
          named,
          expectedOf(overview, 'credential', named, null),
          envelope,
          storedRevision,
        );
      }
      done();
    } catch (caught) {
      if (!stored && adding && caught instanceof ApiError && caught.status === 409) {
        // Its name taken meanwhile, or a removed one's last revision moved on: the page's
        // records say which, read again.
        await refresh?.().catch(() => undefined);
        if (overview.servers.some((item) => item.name === named)) taken = named;
        else failure = caught;
      } else if (stale(caught) && !stored) {
        await refresh?.().catch(() => undefined);
        moved = true;
      } else failure = caught;
    } finally {
      for (const key of Object.keys(typed)) typed[key] = '';
      busy = false;
    }
  }
</script>

<div class="server-form">
  <form id={`${id}-server`} bind:this={form} onsubmit={submit} autocomplete="off">
    <h4>{adding ? 'Add a server' : `Change ${server?.name}`}</h4>
    {#if adding}
      <label>
        Name <input
          bind:value={name}
          required
          maxlength="56"
          pattern="[a-z0-9]([a-z0-9\-]*[a-z0-9])?"
          title="Lower-case letters, digits and '-', as a policy names a server"
          disabled={stored}
        />
      </label>
    {/if}
    <label>
      URL <input
        type="url"
        bind:value={url}
        placeholder="https://… (empty: each project's policy declares it)"
        disabled={stored}
      />
    </label>
    <label>MCP revision <input bind:value={revision} required disabled={stored} /></label>
    <label>
      Authentication <select bind:value={auth} disabled={stored}>
        <option value="headers">Headers (such as Cloudflare Access's)</option><option
          value="bearer"
        >
          An API key or token in one header
        </option><option value="oauth">OAuth, by signing in</option><option value="none">
          None
        </option>
      </select>
    </label>
    {#if auth === 'headers'}
      <fieldset>
        <legend>Headers, each with the provider key it takes</legend>
        {#each rows as row, at (at)}
          <div class="pair">
            <input aria-label="Header" placeholder="CF-Access-Client-Id" bind:value={row.header} />
            <input
              aria-label="Provider key"
              placeholder="CF_ACCESS_CLIENT_ID"
              bind:value={row.key}
            />
            {#if rows.length > 1}<button
                type="button"
                aria-label="Remove this header"
                onclick={() => (rows = rows.filter((_, other) => other !== at))}
              >
                ×
              </button>{/if}
          </div>
        {/each}
        <button type="button" onclick={() => (rows = [...rows, { header: '', key: '' }])}>
          Add a header
        </button>
      </fieldset>
    {:else if auth === 'bearer'}
      <label>Header <input bind:value={header} required /></label>
      <label>
        Provider key <input bind:value={bearerKey} required placeholder="NOTES_TOKEN" />
      </label>
      <label>
        Scheme <input bind:value={scheme} placeholder="Bearer (empty: the value alone)" />
      </label>
    {:else if auth === 'oauth'}
      <label>
        Scopes <input
          bind:value={scopes}
          placeholder="space-separated; empty: as the server asks"
        />
      </label>
      <p class="muted">
        An OAuth server waits as awaiting connection until an admin connects it: Connect, on its
        card, signs in at its authorization server.{adding
          ? ''
          : ' Another URL, or another authentication, ends its connection: its grant is revoked as a disconnect’s.'}
      </p>
    {/if}
    <label>Purpose <textarea bind:value={about} maxlength="200" rows="2"></textarea></label>
    <label class="check">
      <input type="checkbox" bind:checked={index} /> The tool index lists its tools one by one
    </label>
  </form>
  {#if withValues && keys.length}
    <fieldset class="values">
      <legend>Values, sealed in this browser and never shown again</legend>
      {#each keys as key (key)}
        <label>
          {key}
          <SecretField bind:value={values[key]} onenter={() => form.requestSubmit()} />
        </label>
      {/each}
      <p class="muted">Leave them empty to set the credential later from the server's row.</p>
    </fieldset>
  {:else if adding && (auth === 'headers' || auth === 'bearer')}
    <p class="muted">
      Its credential is set later: through the app only where the workspace has an admin group, else
      by the operator's CLI (<code>managed credential set</code>).
    </p>
  {/if}
  {#if adding}<p class="muted">
      A new server is assigned to no project. Assign it from the Projects table below, once the
      operator's policy admits it.
    </p>{/if}
  {#if doubted && suspect}<p class="problem" role="alert">
      A header's name or a provider key looks like a value: a long run of letters and digits with no
      dash. A name is shown to every member and kept in the events; a value belongs in its sealed
      field. Save again to keep the names as they are.
    </p>{/if}
  {#if taken}<p class="problem" role="alert">
      A server named <code>{taken}</code> exists now: another admin, the CLI or a file added it meanwhile,
      and nothing was saved. Choose another name.
    </p>{/if}
  {#if moved}<p class="problem" role="alert">
      {server?.name ?? 'The server'} changed since this form read it, and nothing was saved: another admin,
      the CLI or a file changed it.
      <button type="button" class="link-button" onclick={reload}>
        Reload the form with its current values
      </button>
    </p>{/if}
  {#if stored && failure}<p class="problem" role="alert">
      The server is stored; its credential was not set. Set it from its row.
    </p>{/if}
  {#if failure instanceof SealingError}<p class="problem" role="alert">{failure.message}.</p>
  {:else if failure}<ErrorMessage error={failure} />{/if}
  <div class="buttons">
    <button type="submit" form={`${id}-server`} class="primary-button" disabled={busy || moved}>
      {busy
        ? 'Saving…'
        : doubted && suspect
          ? adding
            ? 'Add it anyway'
            : 'Save anyway'
          : adding
            ? 'Add server'
            : 'Save'}
    </button>
    <button
      type="button"
      disabled={busy}
      onclick={() => {
        empty();
        if (stored) done();
        else cancel();
      }}
    >
      {stored ? 'Close' : 'Cancel'}
    </button>
  </div>
</div>

<style>
  .server-form,
  .server-form form {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .pair {
    display: flex;
    gap: 6px;
    margin-bottom: 6px;
  }
  .pair input {
    min-width: 0;
    flex: 1;
  }
  fieldset {
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px;
  }
  .check {
    display: flex !important;
    align-items: center;
    gap: 6px;
  }
</style>
