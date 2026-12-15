<!-- SPDX-License-Identifier: MIT -->
<!-- The deployment's projects by servers (docs/specs/managed-connectors-and-skills.md,
     MC-46, MC-27, MC-30): whether each is a connector project, against the operator's
     bound ("3 of 8 slots"), and each server's assignment to it with its state there. Each
     change asks first, naming the project: nothing is enabled in bulk. -->
<script lang="ts">
  import { api } from '../lib/api';
  import type { ManagedOverview, ManagedProject, ManagedServer } from '../lib/api-types';
  import { assignmentState, expectedOf, fileBlock, slots } from '../lib/managed';
  import { mcpHref } from '../lib/router';
  import { visible } from '../lib/text';
  import { adminBlock } from '../lib/viewer.svelte';
  import ConfirmAction from './ConfirmAction.svelte';

  let { overview, changed }: { overview: ManagedOverview; changed: () => Promise<void> } = $props();
  const blocked = $derived(adminBlock());
  const servers = $derived(overview.servers);

  function connector(project: ManagedProject): boolean {
    return project.connector_project !== null && project.connector_project.status !== 'removed';
  }
  function assigned(server: ManagedServer, project: string) {
    return server.assignments.find((item) => item.project === project) ?? null;
  }
</script>

<p class="muted">
  {slots(overview)}. A connector project gets a connector sandbox for the servers assigned to it; a
  server reaches its runs once the operator's policy for it admits it.
</p>
<div class="table-scroll">
  <table class="managed-matrix">
    <thead>
      <tr>
        <th scope="col">Project</th>
        <th scope="col">Connectors</th>
        {#each servers as server (server.name)}
          <th scope="col"
            ><code>{visible(server.name)}</code>{#if server.meta.status === 'disabled'}
              <span class="muted">(disabled)</span>{/if}</th
          >
        {/each}
      </tr>
    </thead>
    <tbody>
      {#each overview.projects as project (project.project)}
        {@const on = connector(project)}
        {@const projectBlock = blocked ?? fileBlock(project.connector_project)}
        <tr>
          <th scope="row">
            {#if project.known}<a href={mcpHref(project.project)}>{visible(project.project)}</a
              >{:else}{visible(project.project)}
              <span class="problem">not a project of this deployment</span>{/if}
            {#if project.connector}<span class="muted"
                >· connector {project.connector.connected ? 'connected' : 'down'}</span
              >{/if}
          </th>
          <td>
            {#if on}
              <span class="pill ok">Connector project</span>
              <ConfirmAction
                label="Stop"
                confirm="Stop its connectors"
                disabled={projectBlock !== null}
                title={projectBlock}
                action={() =>
                  api
                    .connectorProject(
                      project.project,
                      'remove',
                      project.connector_project!.revision,
                    )
                    .then(changed)}
              >
                <p>
                  Stop <strong>{visible(project.project)}</strong>'s connectors? Its connector
                  sandbox is retired, and its assignments go with it.
                </p>
              </ConfirmAction>
            {:else if project.known}
              <ConfirmAction
                label="Make connector project"
                confirm="Make it one"
                disabled={projectBlock !== null}
                title={projectBlock}
                action={() =>
                  api
                    .connectorProject(
                      project.project,
                      'add',
                      expectedOf(overview, 'project', project.project, project.connector_project),
                    )
                    .then(changed)}
              >
                <p>
                  Make <strong>{visible(project.project)}</strong> a connector project? It takes a
                  connector slot ({slots(overview)}), and gets a connector once a server is assigned
                  to it.
                </p>
              </ConfirmAction>
            {/if}
          </td>
          {#each servers as server (server.name)}
            {@const found = assigned(server, project.project)}
            {@const live = found !== null && found.meta.status !== 'removed'}
            {@const cellBlock = blocked ?? fileBlock(found?.meta)}
            <td>
              {#if live && found}
                {@const words = assignmentState(found)}
                <span class="pill {words.tone}" title={words.detail}>{words.label}</span>
                <ConfirmAction
                  label="Unassign"
                  confirm="Unassign it"
                  align="right"
                  disabled={cellBlock !== null}
                  title={cellBlock}
                  action={() =>
                    api
                      .assignServer(project.project, server.name, 'unassign', found.meta.revision)
                      .then(changed)}
                >
                  <p>
                    Unassign <code>{visible(server.name)}</code> from
                    <strong>{visible(project.project)}</strong>? Its connector is replaced without
                    it; calls in flight finish.
                  </p>
                </ConfirmAction>
              {:else if on}
                <ConfirmAction
                  label="Assign"
                  confirm="Assign it"
                  align="right"
                  disabled={blocked !== null}
                  title={blocked}
                  action={() =>
                    api
                      .assignServer(
                        project.project,
                        server.name,
                        'assign',
                        expectedOf(
                          overview,
                          'assignment',
                          `${project.project}/${server.name}`,
                          found?.meta,
                        ),
                      )
                      .then(changed)}
                >
                  <p>
                    Assign <code>{visible(server.name)}</code> to
                    <strong>{visible(project.project)}</strong>? Its runs are offered its tools once
                    the project's policy admits it and a classification is accepted.
                  </p>
                </ConfirmAction>
              {:else}<span class="muted">—</span>{/if}
            </td>
          {/each}
        </tr>
      {:else}
        <tr><td colspan={2 + servers.length} class="muted">No projects yet.</td></tr>
      {/each}
    </tbody>
  </table>
</div>

<style>
  .table-scroll {
    overflow-x: auto;
    padding-bottom: 12rem;
    margin-bottom: -12rem;
  }
  .managed-matrix {
    border-collapse: collapse;
    width: 100%;
  }
  .managed-matrix th,
  .managed-matrix td {
    padding: 6px 8px;
    border-bottom: 1px solid var(--border);
    text-align: left;
    vertical-align: top;
    white-space: nowrap;
  }
  .managed-matrix td :global(.pill) {
    margin-right: 6px;
  }
</style>
