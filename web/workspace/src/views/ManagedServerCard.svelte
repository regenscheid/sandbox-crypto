<!-- SPDX-License-Identifier: MIT -->
<!-- One managed server (docs/specs/managed-connectors-and-skills.md, MC-46): its purpose,
     host, auth mode and headers, its credential's metadata, the projects it is assigned to
     with each one's state and, where the operator approves it, the change to approve; its
     owner, and the admin's actions: Edit, Set credential, Classify, Disable or Restore,
     Remove, Detach and Withdraw. A file's server is read-only until detached (MC-8); a
     member sees every action disabled with the reason. An OAuth server shows its
     connection (`ConnectionFacts`) and offers Connect, Reconnect and Disconnect
     (`ConnectionActions`), which a file's server takes too: an apply never connects it
     (MC-55). -->
<script lang="ts">
  import { api } from '../lib/api';
  import type { ManagedOverview, ManagedServer, Shown } from '../lib/api-types';
  import { connectionWords } from '../lib/connections';
  import {
    assignmentState,
    CONNECTION_STATES,
    credentialLine,
    fileBlock,
    fileLabel,
    serverState,
  } from '../lib/managed';
  import { mcpHref } from '../lib/router';
  import { visible } from '../lib/text';
  import { managedBlock } from '../lib/viewer.svelte';
  import ApprovalEntry from './ApprovalEntry.svelte';
  import ConfirmAction from './ConfirmAction.svelte';
  import ConnectionActions from './ConnectionActions.svelte';
  import ConnectionFacts from './ConnectionFacts.svelte';
  import CredentialForm from './CredentialForm.svelte';
  import Popover from './Popover.svelte';
  import ServerForm from './ServerForm.svelte';

  let {
    server,
    overview,
    changed,
    connection = null,
    connectionFailure = null,
  }: {
    server: ManagedServer;
    overview: ManagedOverview;
    changed: () => Promise<void>;
    /** An `oauth` server's connection, as `GET /api/v0/managed/connections` answers it. */
    connection?: Shown | null;
    /** Why the connections could not be read. */
    connectionFailure?: unknown;
  } = $props();
  const blocked = $derived(managedBlock());
  const owned = $derived(fileBlock(server.meta));
  const label = $derived(fileLabel(server.meta));
  const oauth = $derived(server.auth === 'oauth');
  const standing = $derived(
    oauth && connection && server.meta.status === 'active'
      ? connectionWords(connection)
      : serverState(server),
  );
  const credential = $derived(server.credential);
  const live = $derived(credential !== null && credential.meta.status !== 'removed');
  /** Why this user may not set or withdraw the credential here; null when they may. */
  const credentialBlock = $derived(
    blocked ??
      (!overview.app_credentials
        ? 'Setting a credential through the app needs an admin group, which this workspace has not: the operator sets it with managed credential set.'
        : server.adopted
          ? `Its provider ${server.provider} is the operator's: its credential is set with the CLI or a file.`
          : !overview.sealing_key
            ? 'This deployment has no sealing key: control records one at its start.'
            : fileBlock(credential?.meta)),
  );
  const awaitingClassification = $derived(
    server.assignments.filter((item) => assignmentState(item).key === 'awaiting_classification'),
  );
  const projects = $derived(
    server.assignments.map((item) => ({
      project: item.project,
      open: overview.projects.find((found) => found.project === item.project)?.open_sessions ?? 0,
    })),
  );
  let editing = $state(false);
  let setting = $state(false);

  const write = (made: Promise<unknown>) => made.then(changed);
</script>

<article class="managed-card" id={`server:${server.name}`} aria-label={`Server ${server.name}`}>
  <header>
    <h3>{visible(server.name)}</h3>
    <span class="pill {standing.tone}" title={standing.detail}>{standing.label}</span>
    {#if label}<span class="pill info" title={`Applied from ${label}`}>
        file {visible(label)}
      </span>{/if}
    {#if server.meta.detached_from}<span class="muted">
        detached from {visible(server.meta.detached_from)}
      </span>{/if}
  </header>
  <p>{server.about ? visible(server.about) : 'No purpose given.'}</p>
  <dl class="facts">
    <dt>URL</dt>
    <dd>
      {#if server.url}<code title={visible(server.url)}>
          {visible(server.host ?? server.url)}
        </code>{:else}The URL each project's policy declares{/if}
      <span class="muted">· MCP {visible(server.mcp_revision)}</span>
    </dd>
    <dt>Authentication</dt>
    <dd>
      {server.auth === 'headers'
        ? `Headers ${Object.keys(server.headers).map(visible).join(', ')}`
        : server.auth === 'bearer'
          ? `Header ${Object.keys(server.headers).map(visible).join(', ')}${server.scheme ? `, scheme ${visible(server.scheme)}` : ''}`
          : server.auth === 'oauth'
            ? `OAuth${server.scopes.length ? `, asking ${server.scopes.map(visible).join(' ')}` : ''}`
            : 'None'}
      {#if server.auth === 'headers' || server.auth === 'bearer'}<span class="muted">
          · provider <code>{visible(server.provider)}</code>{server.adopted
            ? ", the operator's"
            : ''}
        </span>{/if}
    </dd>
    {#if oauth}
      <ConnectionFacts found={connection} failure={connectionFailure} />
    {:else}
      <dt>Credential</dt>
      <dd>{credentialLine(server)}</dd>
    {/if}
    <dt>Tool index</dt>
    <dd>{server.index ? 'Lists its tools one by one' : 'Names the server, not each tool'}</dd>
    {#if Object.keys(server.behind).length}
      <dt>Behind it</dt>
      <dd>
        {Object.entries(server.behind)
          .map(([name, said]) => `${visible(name)}${said.about ? `: ${visible(said.about)}` : ''}`)
          .join('; ')}
      </dd>
    {/if}
  </dl>
  <h4>Projects</h4>
  {#if server.assignments.length}
    <ul class="assignments">
      {#each server.assignments as assigned (assigned.project)}
        {@const words = assignmentState(assigned)}
        <li>
          <a href={mcpHref(assigned.project, server.name)}>{visible(assigned.project)}</a>
          <span class="pill {words.tone}">{words.label}</span>
          {#if fileLabel(assigned.meta)}<span class="muted">
              assigned by the file {visible(fileLabel(assigned.meta)!)}
            </span>{/if}
          {#if words.detail && words.key !== 'served' && !(oauth && CONNECTION_STATES.has(words.key))}<p
              class="muted"
            >
              {words.detail}
            </p>{/if}
          {#if assigned.control?.approval}
            <ApprovalEntry
              entry={assigned.control.approval.entry}
              compared={assigned.control.approval.compared}
              command={assigned.control.approval.command}
            />
          {/if}
        </li>
      {/each}
    </ul>
  {:else}<p class="muted">
      Assigned to no project. Assign it in the Projects table, or from a project's Connectors page.
    </p>{/if}
  <div class="card-actions">
    {#if oauth}
      <ConnectionActions {server} found={connection} {overview} {changed} />
    {/if}
    {#if label}
      <ConfirmAction
        label="Detach"
        confirm="Detach it"
        disabled={blocked !== null}
        title={blocked}
        revision={server.meta.revision}
        refresh={changed}
        action={(read) => write(api.detach('server', server.name, read))}
      >
        <p>
          Detach <code>{visible(server.name)}</code> from the file {visible(label)}? It becomes the
          app's and the CLI's to change, and the file's next apply reports it as diverged and leaves
          it alone, unless it is applied with <code>--adopt {visible(server.name)}</code>.
        </p>
      </ConfirmAction>
    {/if}
    <Popover
      label="Edit"
      bind:open={editing}
      keep
      disabled={blocked !== null || owned !== null}
      title={blocked ?? owned}
    >
      <ServerForm
        {overview}
        {server}
        refresh={changed}
        done={() => {
          editing = false;
          void changed();
        }}
        cancel={() => (editing = false)}
      />
    </Popover>
    {#if server.auth === 'headers' || server.auth === 'bearer'}
      <Popover
        label={live ? 'Rotate credential' : 'Set credential'}
        bind:open={setting}
        keep
        disabled={credentialBlock !== null}
        title={credentialBlock}
      >
        <CredentialForm
          {server}
          {overview}
          refresh={changed}
          done={() => {
            setting = false;
            void changed();
          }}
          cancel={() => (setting = false)}
        />
      </Popover>
      {#if live && credential && credential.state !== 'external'}
        <ConfirmAction
          label="Withdraw credential"
          confirm="Withdraw it"
          disabled={credentialBlock !== null}
          title={credentialBlock}
          revision={credential.meta.revision}
          refresh={changed}
          action={(read) => write(api.withdrawCredential(server.name, read))}
        >
          <p>
            Withdraw the credential of <code>{visible(server.name)}</code>? Its provider is deleted
            once no connector attaches it, and the server waits for a credential again.
          </p>
          <p class="muted">
            This is not a revocation: a connector sandbox already running may keep the old value for
            the connections it opens. Revoke it upstream if it must stop working.
          </p>
        </ConfirmAction>
      {/if}
    {/if}
    {#each awaitingClassification as assigned (assigned.project)}
      <a class="classify" href={mcpHref(assigned.project, server.name)}>
        Classify in {visible(assigned.project)}
      </a>
    {/each}
    {#if server.meta.status === 'disabled'}
      <ConfirmAction
        label="Restore"
        confirm="Restore it"
        disabled={blocked !== null || owned !== null}
        title={blocked ?? owned}
        revision={server.meta.revision}
        refresh={changed}
        action={(read) => write(api.serverStatus(server.name, 'restore', read))}
      >
        <p>
          Restore <code>{visible(server.name)}</code>? Each project it is assigned to gets it again,
          as its policy allows.
        </p>
      </ConfirmAction>
    {:else}
      <ConfirmAction
        label="Disable"
        confirm="Disable it"
        disabled={blocked !== null || owned !== null}
        title={blocked ?? owned}
        revision={server.meta.revision}
        refresh={changed}
        action={(read) => write(api.serverStatus(server.name, 'disable', read))}
      >
        <p>
          Disable <code>{visible(server.name)}</code>? It is unassigned from every project, each
          connector replaced without it, while its record, credential and assignments are kept for
          Restore. Calls in flight finish.
        </p>
      </ConfirmAction>
    {/if}
    <ConfirmAction
      label="Remove"
      confirm="Remove it"
      align="right"
      disabled={blocked !== null || owned !== null}
      title={blocked ?? owned}
      revision={server.meta.revision}
      refresh={changed}
      action={(read) => write(api.serverStatus(server.name, 'remove', read))}
    >
      <p>
        Remove <code>{visible(server.name)}</code> with its assignments and {oauth
          ? 'connection'
          : 'credential'}?
      </p>
      {#if projects.length}
        <ul>
          {#each projects as item (item.project)}
            <li>
              {visible(item.project)}: {item.open}
              {item.open === 1 ? 'open session' : 'open sessions'}, whose runs lose it at their next
              connector replacement; calls in flight finish
            </li>
          {/each}
        </ul>
      {:else}<p class="muted">It is assigned to no project.</p>{/if}
      {#if oauth}<p class="muted">
          This cannot be undone: its connection ends as a disconnect's, its grant revoked at the
          authorization server where it names a revocation endpoint, and its registration is
          dropped. Its policy entries are the operator's to remove. Disable is the reversible
          choice.
        </p>{:else}<p class="muted">
          This cannot be undone: its stored credential is deleted, and a value must be entered
          again. It is not a revocation: revoke the credential upstream if it must stop working. Its
          policy entries are the operator's to remove. Disable is the reversible choice.
        </p>{/if}
    </ConfirmAction>
  </div>
</article>

<style>
  .assignments {
    list-style: none;
    padding: 0;
    margin: 4px 0 0;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .assignments p {
    margin: 2px 0;
  }
  h4 {
    margin: 10px 0 4px;
    font-size: 13px;
  }
  .classify {
    align-self: center;
  }
</style>
