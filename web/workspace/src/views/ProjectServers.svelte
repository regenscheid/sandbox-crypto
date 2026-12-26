<!-- SPDX-License-Identifier: MIT -->
<!-- A project's managed servers, above its services (docs/specs/managed-connectors-and-
     skills.md, MC-47): the servers assigned to it, each in its state here and with what the
     operator must approve, and for admins Assign (a picker of the deployment's servers,
     each in its own state) and Unassign, each asking first, naming the project; and the
     way to Settings → Connectors & skills. It reads what that page reads, so a server's
     state is worded alike on both; an `oauth` server's connection, one for the whole
     deployment, shows as on its card there (`ConnectionFacts`), where it is connected,
     reconnected and disconnected. -->
<script lang="ts">
  import { api } from '../lib/api';
  import type { ManagedOverview, Shown } from '../lib/api-types';
  import { readConnections } from '../lib/connections';
  import {
    assignmentState,
    CONNECTION_STATES,
    expectedOf,
    fileBlock,
    readOverview,
    serverState,
    slots,
  } from '../lib/managed';
  import { managedHref } from '../lib/router';
  import { visible } from '../lib/text';
  import { managedBlock } from '../lib/viewer.svelte';
  import ApprovalEntry from './ApprovalEntry.svelte';
  import ConfirmAction from './ConfirmAction.svelte';
  import ConnectionFacts from './ConnectionFacts.svelte';
  import ErrorMessage from './ErrorMessage.svelte';
  import Popover from './Popover.svelte';

  let {
    projectId,
    onclassify = () => {},
  }: { projectId: string; onclassify?: (server: string) => void } = $props();
  const blocked = $derived(managedBlock());
  let overview = $state<ManagedOverview | null>(null);
  let failure = $state<unknown>(null);
  let picking = $state(false);
  let assigning = $state<string | null>(null);
  let assignError = $state<unknown>(null);
  let connections = $state<Map<string, Shown> | null>(null);
  let connectionsFailure = $state<unknown>(null);

  async function load() {
    try {
      overview = readOverview(await api.managed());
      failure = null;
    } catch (caught) {
      failure = caught;
    }
    // The connections only of an `oauth` server assigned here: none read otherwise.
    if (!assigned.some(({ server }) => server.auth === 'oauth')) return;
    try {
      connections = readConnections(await api.managedConnections());
      connectionsFailure =
        connections === null ? new Error("the workspace's answer lists no connections") : null;
    } catch (caught) {
      connectionsFailure = caught;
    }
  }
  void load();

  const project = $derived(overview?.projects.find((item) => item.project === projectId) ?? null);
  const connector = $derived(
    project?.connector_project != null && project.connector_project.status !== 'removed',
  );
  const assigned = $derived(
    (overview?.servers ?? []).flatMap((server) => {
      const found = server.assignments.find(
        (item) => item.project === projectId && item.meta.status !== 'removed',
      );
      return found ? [{ server, found }] : [];
    }),
  );
  const others = $derived(
    (overview?.servers ?? []).filter(
      (server) =>
        server.meta.status === 'active' &&
        !assigned.some((item) => item.server.name === server.name),
    ),
  );

  async function assign(name: string) {
    if (overview === null || assigning) return;
    assigning = name;
    assignError = null;
    const live = overview.servers
      .find((server) => server.name === name)
      ?.assignments.find((item) => item.project === projectId)?.meta;
    try {
      await api.assignServer(
        projectId,
        name,
        'assign',
        expectedOf(overview, 'assignment', `${projectId}/${name}`, live),
      );
      picking = false;
      await load();
    } catch (caught) {
      assignError = caught;
    } finally {
      assigning = null;
    }
  }
</script>

<section class="project-servers" aria-labelledby="project-servers-h">
  <div class="section-head">
    <h2 id="project-servers-h">Servers for this project</h2>
    <a href={managedHref()}>Settings → Connectors &amp; skills</a>
  </div>
  {#if failure}<ErrorMessage error={failure} />{/if}
  {#if overview?.status_unavailable}<p class="muted">
      What this project's connector reports (policy, ceiling, classification) is not shown here:
      {visible(overview.status_unavailable)}.
    </p>{/if}
  {#if overview}
    {#if !connector}
      <p class="muted">
        This project is not a connector project: it gets no connector sandbox, so no managed server
        is offered to its runs.
      </p>
      {#if project?.known}
        <ConfirmAction
          label="Make it a connector project"
          confirm="Make it one"
          disabled={blocked !== null}
          title={blocked}
          revision={expectedOf(overview, 'project', projectId, project?.connector_project)}
          refresh={load}
          action={(read) => api.connectorProject(projectId, 'add', read).then(load)}
        >
          <p>
            Make <strong>{visible(projectId)}</strong> a connector project? It takes a connector
            slot ({slots(overview)}), and gets a connector once a server is assigned to it.
          </p>
        </ConfirmAction>
      {/if}
    {:else}
      {#if assigned.length}
        <ul class="assigned">
          {#each assigned as { server, found } (server.name)}
            {@const words = assignmentState(found)}
            {@const block = blocked ?? fileBlock(found.meta)}
            <li>
              <div class="row">
                <code>{visible(server.name)}</code>
                <span class="pill {words.tone}" title={words.detail}>{words.label}</span>
                <span class="muted">{server.about ? visible(server.about) : ''}</span>
                {#if words.key === 'awaiting_classification'}<button
                    type="button"
                    class="link-button"
                    onclick={() => onclassify(server.name)}
                  >
                    Classify
                  </button>{/if}
                <ConfirmAction
                  label="Unassign"
                  confirm="Unassign it"
                  align="right"
                  disabled={block !== null}
                  title={block}
                  revision={found.meta.revision}
                  refresh={load}
                  action={(read) =>
                    api.assignServer(projectId, server.name, 'unassign', read).then(load)}
                >
                  <p>
                    Unassign <code>{visible(server.name)}</code> from
                    <strong>{visible(projectId)}</strong>? Its connector is replaced without it;
                    calls in flight finish.
                  </p>
                </ConfirmAction>
              </div>
              {#if words.key !== 'served' && words.detail && !(server.auth === 'oauth' && CONNECTION_STATES.has(words.key))}<p
                  class="muted"
                >
                  {words.detail}
                </p>{/if}
              {#if server.auth === 'oauth'}
                <dl class="facts connection">
                  <ConnectionFacts
                    found={connections?.get(server.name) ?? null}
                    failure={connectionsFailure}
                  />
                </dl>
                <a href={managedHref(server.name)}>
                  Its connection in Settings → Connectors &amp; skills
                </a>
              {/if}
              {#if found.control?.approval}<ApprovalEntry
                  entry={found.control.approval.entry}
                  compared={found.control.approval.compared}
                  command={found.control.approval.command}
                />{/if}
            </li>
          {/each}
        </ul>
      {:else}<p class="muted">No managed server is assigned to this project.</p>{/if}
      <Popover
        label="Assign a server"
        bind:open={picking}
        disabled={blocked !== null || others.length === 0}
        title={blocked ?? (others.length ? null : 'Every server of the deployment is assigned')}
      >
        <h4>Assign a server to {visible(projectId)}</h4>
        <ul class="picker">
          {#each others as server (server.name)}
            {@const words = serverState(server)}
            <li>
              <code>{visible(server.name)}</code>
              <span class="pill {words.tone}" title={words.detail}>{words.label}</span>
              <button
                type="button"
                disabled={assigning !== null}
                onclick={() => void assign(server.name)}
              >
                {assigning === server.name ? 'Assigning…' : 'Assign'}
              </button>
            </li>
          {/each}
        </ul>
        <p class="muted">
          Its runs are offered a server's tools once the project's policy admits it and a
          classification is accepted here.
        </p>
        {#if assignError}<ErrorMessage error={assignError} />{/if}
      </Popover>
    {/if}
  {/if}
</section>

<style>
  .project-servers {
    margin: 12px 0 16px;
  }
  .project-servers h2 {
    font-size: 15px;
    margin: 0;
  }
  .assigned,
  .picker {
    list-style: none;
    padding: 0;
    margin: 4px 0 8px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  .assigned p {
    margin: 2px 0;
  }
  .connection {
    margin: 4px 0;
    font-size: 13px;
  }
  .picker li {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
</style>
