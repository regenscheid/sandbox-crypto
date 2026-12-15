<!-- SPDX-License-Identifier: MIT -->
<!-- Add a managed server, or change one's fields (docs/specs/managed-connectors-and-
     skills.md, MC-24, MC-46): its name, URL, MCP revision and auth mode; for `headers` each
     header with the provider key it takes, for `bearer` its one header and scheme, for
     `oauth` the scopes to ask; its purpose, and whether the index lists its tools one by
     one. A new server is assigned to no project (MC-30); for `headers` and `bearer` its
     values may be typed here, sealed in this browser once the server is stored. Its
     adopted provider and the servers behind it are the operator's, and kept as they are. -->
<script lang="ts">
  import { untrack } from 'svelte';
  import { api, type ServerBody } from '../lib/api';
  import type { ManagedOverview, ManagedServer } from '../lib/api-types';
  import { expectedOf } from '../lib/managed';
  import { newWrite, seal, sealedNow, SealingError } from '../lib/sealing';
  import ErrorMessage from './ErrorMessage.svelte';

  let {
    overview,
    server = null,
    done,
    cancel,
  }: {
    overview: ManagedOverview;
    /** The server to change; null to add one. */
    server?: ManagedServer | null;
    done: () => void;
    cancel: () => void;
  } = $props();
  const adding = $derived(server === null);
  const initial = untrack(() => server);
  let name = $state(initial?.name ?? '');
  let url = $state(initial?.url ?? '');
  let revision = $state(initial?.mcp_revision ?? '2025-11-25');
  let auth = $state<ServerBody['auth']>(initial?.auth ?? 'headers');
  let rows = $state<{ header: string; key: string }[]>(
    initial && initial.auth === 'headers'
      ? Object.entries(initial.headers).map(([header, key]) => ({ header, key }))
      : [{ header: '', key: '' }],
  );
  const bearerHeader = initial?.auth === 'bearer' ? Object.entries(initial.headers)[0] : undefined;
  let header = $state(bearerHeader?.[0] ?? 'Authorization');
  let bearerKey = $state(bearerHeader?.[1] ?? '');
  let scheme = $state(initial?.scheme ?? 'Bearer');
  let scopes = $state(initial?.scopes.join(' ') ?? '');
  let about = $state(initial?.about ?? '');
  let index = $state(initial?.index ?? true);
  /** The values typed with a new server: here only until they are sealed, then emptied. */
  let values = $state<Record<string, string>>({});
  let busy = $state(false);
  let failure = $state<unknown>(null);
  let stored = $state(false);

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

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (busy) return;
    busy = true;
    failure = null;
    const typed: Record<string, string> = {};
    if (withValues) for (const key of keys) typed[key] = values[key] ?? '';
    empty();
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
        const expected = adding
          ? expectedOf(overview, 'server', named, null)
          : (server?.meta.revision ?? 0);
        await api.writeServer(named, adding ? 'add' : 'change', expected, body);
        stored = true;
      }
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
        await api.setCredential(named, expectedOf(overview, 'credential', named, null), envelope);
      }
      done();
    } catch (caught) {
      failure = caught;
    } finally {
      for (const key of Object.keys(typed)) typed[key] = '';
      busy = false;
    }
  }
</script>

<form class="server-form" onsubmit={submit} autocomplete="off">
  <h4>{adding ? 'Add a server' : `Change ${server?.name}`}</h4>
  {#if adding}
    <label
      >Name <input
        bind:value={name}
        required
        maxlength="56"
        pattern="[a-z0-9]([a-z0-9\-]*[a-z0-9])?"
        title="Lower-case letters, digits and '-', as a policy names a server"
        disabled={stored}
      /></label
    >
  {/if}
  <label
    >URL <input
      type="url"
      bind:value={url}
      placeholder="https://… (empty: each project's policy declares it)"
      disabled={stored}
    /></label
  >
  <label>MCP revision <input bind:value={revision} required disabled={stored} /></label>
  <label
    >Authentication <select bind:value={auth} disabled={stored}
      ><option value="headers">Headers (such as Cloudflare Access's)</option><option value="bearer"
        >An API key or token in one header</option
      ><option value="oauth">OAuth, by signing in</option><option value="none">None</option></select
    ></label
  >
  {#if auth === 'headers'}
    <fieldset>
      <legend>Headers, each with the provider key it takes</legend>
      {#each rows as row, at (at)}
        <div class="pair">
          <input aria-label="Header" placeholder="CF-Access-Client-Id" bind:value={row.header} />
          <input aria-label="Provider key" placeholder="CF_ACCESS_CLIENT_ID" bind:value={row.key} />
          {#if rows.length > 1}<button
              type="button"
              aria-label="Remove this header"
              onclick={() => (rows = rows.filter((_, other) => other !== at))}>×</button
            >{/if}
        </div>
      {/each}
      <button type="button" onclick={() => (rows = [...rows, { header: '', key: '' }])}
        >Add a header</button
      >
    </fieldset>
  {:else if auth === 'bearer'}
    <label>Header <input bind:value={header} required /></label>
    <label>Provider key <input bind:value={bearerKey} required placeholder="NOTES_TOKEN" /></label>
    <label>Scheme <input bind:value={scheme} placeholder="Bearer (empty: the value alone)" /></label
    >
  {:else if auth === 'oauth'}
    <label
      >Scopes <input bind:value={scopes} placeholder="space-separated; empty: as the server asks" />
    </label>
    <p class="muted">
      An OAuth server waits as awaiting connection until an admin connects it, which the connector
      auth service (lane M7) will offer here.
    </p>
  {/if}
  <label>Purpose <textarea bind:value={about} maxlength="200" rows="2"></textarea></label>
  <label class="check"
    ><input type="checkbox" bind:checked={index} /> The tool index lists its tools one by one</label
  >
  {#if withValues && keys.length}
    <fieldset>
      <legend>Values, sealed in this browser and never shown again</legend>
      {#each keys as key (key)}
        <label
          >{key}
          <input
            type="password"
            autocomplete="off"
            spellcheck="false"
            maxlength="8192"
            bind:value={values[key]}
          /></label
        >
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
  {#if stored && failure}<p class="problem" role="alert">
      The server is stored; its credential was not set. Set it from its row.
    </p>{/if}
  {#if failure instanceof SealingError}<p class="problem" role="alert">{failure.message}.</p>
  {:else if failure}<ErrorMessage error={failure} />{/if}
  <div class="buttons">
    <button type="submit" class="primary-button" disabled={busy}
      >{busy ? 'Saving…' : adding ? 'Add server' : 'Save'}</button
    >
    <button
      type="button"
      disabled={busy}
      onclick={() => {
        empty();
        if (stored) done();
        else cancel();
      }}>{stored ? 'Close' : 'Cancel'}</button
    >
  </div>
</form>

<style>
  .server-form {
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
