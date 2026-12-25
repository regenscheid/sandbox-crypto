<!-- SPDX-License-Identifier: MIT -->
<!-- The services named for the project: on connector sandboxes those control's status
     names, each in control's state, with the project's connection (CS-20), read again
     every 30 seconds while the page is shown; on the direct path its one project's.
     Viewing reads the project's client's latest reported listing, kept by the worker
     (D98); only an explicit check lists a service, through that client, in the project's
     name. A project with no connector (none named for it, or its policy leaving every
     service out) is told apart from one whose connector is down. -->
<script lang="ts">
  import { untrack, onMount } from 'svelte';
  import { browserState } from '../lib/browserState';
  import { post } from '../lib/http';
  import { api } from '../lib/api';
  import type { ConnectorSettings, McpInventory, McpServiceView } from '../lib/api-types';
  import { guardedWrite } from '../lib/mutation';
  import { formatTime } from '../lib/format';
  import { ageText } from '../lib/questions';
  import { projectHref } from '../lib/router';
  import { visible } from '../lib/text';
  import ClassificationList from './ClassificationList.svelte';
  import ClassificationTab from './ClassificationTab.svelte';
  import ErrorMessage from './ErrorMessage.svelte';
  import { adminBlock } from '../lib/viewer.svelte';
  import { stateWords } from '../lib/managed';
  import GrantsPanel from './GrantsPanel.svelte';
  import PaneResizer from './PaneResizer.svelte';
  import ProjectServers from './ProjectServers.svelte';

  let { projectId, server = null }: { projectId: string; server?: string | null } = $props();
  /** Why this user may not take the admin-only action here (D104); null when they may. */
  const blocked = $derived(adminBlock());
  let shown = $state<McpInventory | null>(null);
  let error = $state<unknown>(null);
  const scope = untrack(() => `mcp:${projectId}`);
  const kept = untrack(() => browserState.load(scope).draft ?? {});
  /** A server the address names opens with its classification shown. */
  const opened = untrack(() => server);
  let selected = $state<string | null>(opened ?? (kept.selected || null));
  let search = $state(kept.search ?? '');
  let filter = $state(kept.filter ?? 'all');
  // The Policy tab went with the MCP proxy, whose policy summary it showed (D98).
  let tab = $state(
    opened ? 'classification' : kept.tab && kept.tab !== 'policy' ? kept.tab : 'overview',
  );
  let width = $state(
    Math.min(Number(kept.width) || 460, Math.max(320, Math.floor(window.innerWidth / 2))),
  );
  let toolSearch = $state(kept.toolSearch ?? '');
  /** Longer than the workspace's bound on a check (``CHECK_SECONDS``, 40 s), itself longer
   *  than control's, so that the page waits for control's answer. */
  const CHECK_DEADLINE_MS = 45_000;
  /** How often control's state is read again while the page is shown. */
  const REFRESH_MS = 30_000;
  let checking = $state(false);
  let checkError = $state<unknown>(null);
  let now = $state(Date.now());
  onMount(() => {
    const timer = setInterval(() => {
      now = Date.now();
      // Control's word changes: its state is read again, unless a check will read it.
      const controls = shown?.path === 'connectors' || shown?.path === 'unknown';
      if (controls && !checking && document.visibilityState !== 'hidden') void load();
    }, REFRESH_MS);
    return () => clearInterval(timer);
  });
  $effect(() => {
    browserState.save(scope, {
      selected: selected ?? '',
      search,
      filter,
      tab,
      width: String(width),
      toolSearch,
    });
  });
  const stale = (at: string | null | undefined) => !at || now - Date.parse(at) > 300_000;
  /** Control's state shown was read more than two refreshes ago: the reads since failed. */
  const statusStale = $derived(
    shown?.status_at != null && now - Date.parse(shown.status_at) > 2 * REFRESH_MS,
  );
  async function check() {
    if (!current || checking) return;
    checking = true;
    checkError = null;
    try {
      await post(
        `/projects/${encodeURIComponent(projectId)}/mcp-services/${encodeURIComponent(current.name)}/check`,
        {},
        { deadlineMs: CHECK_DEADLINE_MS },
      );
    } catch (caught) {
      checkError = caught;
    } finally {
      checking = false;
      // Control's word, or none: whatever the check answered, the state is read again.
      await load();
    }
  }
  let viewportWidth = $state(window.innerWidth);
  const maxWidth = $derived(Math.max(320, Math.floor(viewportWidth / 2)));
  const services = $derived(shown?.services ?? []);
  const filtered = $derived(
    services.filter(
      (service) =>
        (filter === 'all' ||
          (filter === 'unobserved' && service.observation === null) ||
          service.observation?.status === filter) &&
        `${service.name} ${service.purpose}`
          .toLocaleLowerCase()
          .includes(search.trim().toLocaleLowerCase()),
    ),
  );
  const current = $derived(
    services.find((service) => service.name === selected) ?? filtered[0] ?? null,
  );
  /** On connector sandboxes the project's connector sandbox serves its services, and their
   *  states are control's; on the direct path the agent runtime's own client does. */
  const connectors = $derived(shown?.path === 'connectors');
  const client = $derived(connectors ? "this project's connector" : "the agent runtime's client");
  /** Every service named for the project is out of its policy: it has no connector, which
   *  is not the same as a connector that is down. */
  const noneServed = $derived(
    connectors && services.every((service) => service.state === 'not_in_policy'),
  );
  /** A service's state in the list: control's on connector sandboxes, else the newest
   *  observation from a run. */
  function stateText(service: McpServiceView): string {
    if (service.state === 'served') return 'Served';
    if (service.state === 'not_in_policy')
      return stateWords(service.reason ?? 'not_in_policy').label;
    if (service.state === 'connector_unavailable') return 'Connector unavailable';
    if (service.observation?.status === 'listed') return 'Listed before';
    return service.observation?.status === 'unavailable' ? 'Listing failed' : 'Unobserved';
  }

  // Which services the user turned off for the project (narrowing only).
  let settings = $state<ConnectorSettings | null>(null);
  let toggling = $state(false);
  let toggleError = $state<unknown>(null);
  const isOff = (name: string) => settings?.disabled.includes(name) ?? false;
  async function toggle(name: string) {
    if (settings === null || toggling) return;
    const disabled = isOff(name)
      ? settings.disabled.filter((item) => item !== name)
      : [...settings.disabled, name];
    toggling = true;
    toggleError = null;
    try {
      settings = await guardedWrite(
        'connectors',
        projectId,
        { expected: settings.revision, disabled },
        (change) => api.changeConnectorSettings(projectId, change),
      );
    } catch (caught) {
      toggleError = caught;
      try {
        settings = await api.connectorSettings(projectId);
      } catch {
        // Keep the first error shown.
      }
    } finally {
      toggling = false;
    }
  }

  async function load() {
    try {
      api.connectorSettings(projectId).then(
        (found) => {
          settings = Array.isArray(found?.disabled) ? found : null;
        },
        (caught) => {
          toggleError = caught;
        },
      );
      const found = await api.mcpServices(projectId);
      shown = found;
      if (selected === null || !found.services.some((service) => service.name === selected))
        selected = found.services[0]?.name ?? null;
      error = null;
    } catch (caught) {
      error = caught;
    }
  }
  void load();
</script>

<svelte:window
  onresize={() => {
    viewportWidth = window.innerWidth;
    width = Math.min(width, maxWidth);
  }}
/>
<nav class="trail">
  <a href="#/">Projects</a> / <a href={projectHref(projectId)}>{projectId}</a> /
</nav>
<h1>Connectors</h1>
<p class="muted">
  Configured services and observations from a bounded sample of recorded runs. The most recent
  result shown for a service may not be its latest run. Viewing never invokes a tool.
  {connectors
    ? "Each service's state is control's, as its status gave it at the time shown. Use Check availability for one bounded listing through this project's connector sandbox."
    : "Use Check availability for one bounded listing through the agent runtime's own client."}
</p>
<ProjectServers
  {projectId}
  onclassify={(name) => {
    selected = name;
    tab = 'classification';
  }}
/>
<GrantsPanel {projectId} />
<ClassificationList
  {projectId}
  onopen={(server) => {
    selected = server;
    tab = 'classification';
  }}
/>
{#if error}<ErrorMessage {error} />
  <p role="status">Inventory refresh failed; any retained observation is previous data.</p>
  <button type="button" onclick={() => void load()}>Retry inventory</button>
{/if}
{#if checkError}<p class="check-refused">The availability check was refused:</p>
  <ErrorMessage error={checkError} />{/if}
{#if shown === null}<p class="muted">Loading…</p>
{:else}
  {#if shown.path === 'connectors' && shown.connector}
    {@const connector = shown.connector}
    <p class="mcp-connection">
      {noneServed
        ? 'This project has no connector: its policy leaves every service out, so its runs are offered none'
        : connector.connected
          ? `This project's connector: connected since ${formatTime(connector.since)}`
          : `This project's connector is down${connector.since ? ` since ${formatTime(connector.since)}` : ''}: its runs wait for it, and its services are unavailable until it connects`}
      · control's status at {formatTime(shown.status_at)}{statusStale
        ? ', stale: it could not be read again since'
        : ''}.
    </p>
    {#if connector.draining.length}
      <ul class="mcp-draining">
        {#each connector.draining as item}
          <li>
            A superseded connection since {formatTime(item.since)}, draining: {item.requests}
            {item.requests === 1 ? 'request' : 'requests'} in flight.
          </li>
        {/each}
        {#if connector.more_draining}<li>
            And {connector.more_draining} more superseded connections draining.
          </li>{/if}
      </ul>
    {/if}
  {:else if shown.path === 'unknown'}
    <p class="problem mcp-connection" role="status">
      Control cannot be asked which services this project gets ({formatTime(shown.status_at)}): {shown.status_unavailable ??
        'it did not say why'}. Their states are unknown, and nothing older is shown in their place.
    </p>
  {/if}
  <div class="mcp-filters">
    <label>
      Search services <input type="search" bind:value={search} placeholder="Name or purpose" />
    </label><label>
      Observation <select value={filter} onchange={(event) => (filter = event.currentTarget.value)}>
        <option value="all">All</option><option value="listed">Listed in a run</option><option
          value="unavailable"
        >
          Listing failed
        </option><option value="unobserved">No observation</option>
      </select>
    </label><button type="button" onclick={() => void load()}>Refresh records</button>
  </div>
  <p class="muted">
    {filtered.length} of {services.length} configured services. {shown.observation_scope} Inspected {shown.inspected_runs}
    run records; skipped {shown.skipped_runs}.
  </p>
  <div class="mcp-columns" style:--detail-width={`${width}px`}>
    <section class="mcp-list" aria-label="Configured MCP services">
      {#each filtered as service (service.name)}
        <button
          type="button"
          class="mcp-row"
          class:selected={current?.name === service.name}
          aria-pressed={current?.name === service.name}
          onclick={() => {
            selected = service.name;
            tab = 'overview';
          }}
        >
          <span class="row-top">
            <strong>{visible(service.name)}</strong>{#if isOff(service.name)}<span class="pill">
                Off
              </span>{/if}<span class="state">{stateText(service)}</span>
          </span>
          <span>
            {service.unlisted
              ? "Not given to this workspace: control's status names it for this project"
              : service.purpose
                ? visible(service.purpose)
                : 'No purpose configured'}
          </span>
          {#if service.observation}<small class="muted">
              Observed {formatTime(service.observation.at)}
            </small>{/if}
        </button>
      {:else}<p class="muted">
          {services.length
            ? 'No services match these filters.'
            : shown.path === 'unknown'
              ? 'The services named for this project are unknown while control cannot be asked.'
              : shown.status_at
                ? 'This project has no connector: the deployment names no MCP service for it, so its runs are offered none.'
                : 'No MCP services are configured for this project: its runs are offered none.'}
        </p>{/each}
    </section>
    <PaneResizer bind:width {maxWidth} label="Resize MCP service details" />
    <aside class="mcp-detail" aria-label="MCP service details">
      {#if current}
        <span class="eyebrow">Configured service</span>
        <h2>{visible(current.name)}</h2>
        <p>
          {current.unlisted
            ? "Control's status names this service for the project, but this workspace was not given it, so no purpose is known."
            : current.purpose
              ? visible(current.purpose)
              : 'No purpose configured.'}
        </p>
        {#if settings}
          <div class="connector-switch">
            <span>
              <strong>
                {isOff(current.name) ? 'Off for this project' : 'On for this project'}
              </strong><small class="muted">
                {isOff(current.name)
                  ? 'Agents in this project are not offered its tools, and their calls to it are refused.'
                  : "This project's agents can use its tools, as the policy allows."}
              </small>
            </span>
            <button
              type="button"
              class:primary-button={isOff(current.name)}
              disabled={toggling || (isOff(current.name) && blocked !== null)}
              title={isOff(current.name) ? (blocked ?? undefined) : undefined}
              onclick={() => void toggle(current.name)}
            >
              {isOff(current.name) ? 'Turn on' : 'Turn off'}
            </button>
          </div>
          {#if isOff(current.name) && blocked}<p class="admin-only">
              {blocked} Turning a service on widens what agents may reach.
            </p>{/if}
          {#if toggleError}<ErrorMessage error={toggleError} />{/if}
        {/if}
        {#if current.state}
          <p class="mcp-state">
            State: {current.state === 'served'
              ? `served by this project's connector${current.since ? `, connected since ${formatTime(current.since)}` : ''}`
              : current.state === 'not_in_policy'
                ? current.reason && current.reason !== 'not_in_policy'
                  ? `${stateWords(current.reason).label.toLowerCase()}: ${stateWords(current.reason).detail}`
                  : "not in this project's policy: its policy revision in force does not declare it, or the floor or the pool ceiling rules it out, so its connector does not serve it"
                : `connector unavailable${current.since ? ` since ${formatTime(current.since)}` : ''}: this project's connector is down`}
            · control's status at {formatTime(shown.status_at)}.
          </p>
        {/if}
        <p class="mcp-listing-state">
          Tool listing: {current.listing_state === 'reported' && current.listing
            ? `reported ${ageText(current.listing.reported_at, now)}${current.listing.drifted ? ' · drifted from its pin' : ''}`
            : current.listing_state === 'none'
              ? 'none reported yet'
              : 'unavailable from the worker'}.
        </p>
        <p>
          Availability: {current.availability
            ? `${current.availability.status}${current.availability.tool_count === null ? '' : ` · ${current.availability.tool_count} tools`}${stale(current.availability.checked_at) ? ' · stale' : ''} · checked ${formatTime(current.availability.checked_at)}`
            : 'Unknown · no explicit availability check in this workspace process'}.
        </p>
        <p class="mcp-canary">
          Canary: {current.canary
            ? `${current.canary.status} ${ageText(current.canary.at, now)}${current.canary.tool_count === null ? '' : ` · ${current.canary.tool_count} tools`} · ${current.canary.elapsed_ms} ms`
            : 'none recorded'}.
        </p>
        <button
          disabled={checking || !shown.checks || current.state === 'not_in_policy'}
          onclick={() => void check()}
        >
          {checking ? 'Checking…' : 'Check availability'}
        </button>
        <p class="muted">
          {!shown.checks
            ? 'The availability check is not configured in this workspace.'
            : current.state === 'not_in_policy'
              ? noneServed
                ? 'This project has no connector: there is nothing to check.'
                : "This project's connector does not serve the service: there is nothing to check."
              : current.state === 'connector_unavailable'
                ? "This project's connector is down: a check asks control, which answers unavailable until the connector connects."
                : connectors
                  ? "A check asks this project's connector sandbox to initialize and list the service's tools, never to call one; it needs the connector connected."
                  : "A check asks the agent runtime's client to initialize and list the service's tools, never to call one; it needs the runtime connected."}
          A listing does not prove a particular tool call will succeed. Observations become stale after
          five minutes. The canary is the deployment's scheduled listing of the same kind, when it runs
          canaries.
        </p>
        <div class="detail-tabs" role="tablist" aria-label="Service details">
          {#each ['overview', 'tools', 'observations', 'classification'] as choice}
            <button
              type="button"
              role="tab"
              aria-selected={tab === choice}
              class:active={tab === choice}
              onclick={() => (tab = choice as typeof tab)}
            >
              {choice.slice(0, 1).toUpperCase() + choice.slice(1)}
            </button>
          {/each}
        </div>
        {#if tab === 'overview'}
          <dl class="facts">
            <dt>Configuration</dt>
            <dd>Configured for this project</dd>
            <dt>Purpose</dt>
            <dd>{current.purpose ? visible(current.purpose) : 'Not specified'}</dd>
            <dt>Sampled observation</dt>
            <dd>
              {current.observation
                ? `${current.observation.status === 'listed' ? 'Listed' : 'Listing failed'} in a run at ${formatTime(current.observation.at)}`
                : 'None in the bounded run sample'}
            </dd>
          </dl>
        {:else if tab === 'tools'}
          {#if current.listing_state === 'reported' && current.listing}
            {@const listing = current.listing}
            <p class="muted">
              The latest complete listing {client} reported, {formatTime(
                listing.reported_at,
              )}{listing.run ? ` in run ${visible(listing.run)}` : ''}, as the server sent it: every
              tool, before the client left out those the platform's rules deny. Each tool's class is
              the classification in force, else its hint; its decision is a call by name without
              arguments, under the project's policy, which arguments can make stricter. Service text
              is untrusted, and descriptions and schemas are not kept.
            </p>
            {#if listing.drifted}<p role="status">
                This listing drifted from the classification's pins: the Classification tab shows
                the change, and re-accepting it ends the hold of the service's calls.
              </p>{/if}
            <label>Search tools <input type="search" bind:value={toolSearch} /></label>
            <ul class="mcp-tools">
              {#each listing.tools.filter((tool) => tool.name
                  .toLocaleLowerCase()
                  .includes(toolSearch.toLocaleLowerCase())) as tool (tool.name)}
                <li>
                  <code>{visible(tool.name)}</code> · {tool.effect}{tool.classified
                    ? ''
                    : ' (by its hint)'} · {tool.action === 'allow'
                    ? 'allowed'
                    : tool.action === 'escalate'
                      ? 'asks you first'
                      : 'denied'}
                </li>
              {:else}<li>No tool matches.</li>{/each}
            </ul>
          {:else if current.listing_state === 'none'}<p>
              No listing has been reported yet: one is reported each time a run or a canary lists
              the service through {client}, and the worker keeps the latest.
            </p>
          {:else}<p>
              The reported listings are unavailable: the worker could not be asked. No tool names
              are inferred from historical counts.
            </p>{/if}
        {:else if tab === 'classification'}
          <ClassificationTab {projectId} server={current.name} />
        {:else}
          {#if current.observation}<dl class="facts">
              <dt>Recorded result</dt>
              <dd>
                {current.observation.status === 'listed'
                  ? 'Tool listing succeeded'
                  : 'Tool listing unavailable'}
              </dd>
              <dt>Observed at</dt>
              <dd>{formatTime(current.observation.at)}</dd>
              <dt>Session</dt>
              <dd><code>{visible(current.observation.session)}</code></dd>
              <dt>Run</dt>
              <dd><code>{visible(current.observation.run)}</code></dd>
              {#if current.observation.listed_tools !== null}<dt>Listed tools</dt>
                <dd>{current.observation.listed_tools}</dd>{/if}
            </dl>{:else}<p>
              No observation of this service is present in the bounded run sample.
            </p>{/if}
          <p class="muted">
            This is historical evidence, not a live availability check. Failure messages are
            withheld because they are untrusted remote text.
          </p>
        {/if}
      {:else}<p class="muted">Select a configured service for details.</p>{/if}
    </aside>
  </div>
{/if}

<style>
  .connector-switch {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px 16px;
    padding: 12px 14px;
    margin: 4px 0 12px;
    border: 1px solid var(--border, #ccc);
    border-radius: 10px;
  }
  .connector-switch > span {
    flex: 1 1 220px;
    display: flex;
    flex-direction: column;
    gap: 2px;
  }
  .mcp-tools {
    overflow-wrap: anywhere;
  }
  .mcp-filters {
    display: flex;
    flex-wrap: wrap;
    align-items: end;
    gap: 0.7rem;
    padding: 0.8rem;
    border: 1px solid var(--border, #ccc);
    border-radius: 0.5rem;
  }
  .mcp-filters label {
    display: grid;
    gap: 0.2rem;
    font-size: 0.85rem;
  }
  .mcp-filters input,
  .mcp-filters select {
    padding: 0.4rem;
  }
  .mcp-columns {
    display: grid;
    grid-template-columns: minmax(0, 1fr) 8px minmax(320px, var(--detail-width));
    min-height: 30rem;
    border: 1px solid var(--border, #ccc);
    border-radius: 0.5rem;
    overflow: hidden;
  }
  .mcp-list,
  .mcp-detail {
    overflow: auto;
    max-height: 70vh;
  }
  .mcp-detail {
    padding: 1rem;
    border-left: 1px solid var(--border, #ccc);
  }
  .mcp-row {
    width: 100%;
    display: grid;
    gap: 0.35rem;
    text-align: left;
    background: transparent;
    border: 0;
    border-bottom: 1px solid var(--border, #ccc);
    padding: 0.9rem;
    cursor: pointer;
  }
  .mcp-row:hover,
  .mcp-row.selected {
    background: var(--surface-raised, #f1f4f3);
  }
  .row-top {
    display: flex;
    justify-content: space-between;
    gap: 0.6rem;
  }
  .state {
    font-size: 0.8rem;
    white-space: nowrap;
  }
  .detail-tabs {
    display: flex;
    flex-wrap: wrap;
    border-bottom: 1px solid var(--border, #ccc);
    margin: 1rem 0;
  }
  .detail-tabs button {
    border: 0;
    border-bottom: 2px solid transparent;
    padding: 0.5rem;
    background: transparent;
    cursor: pointer;
  }
  .detail-tabs button.active {
    border-bottom-color: currentColor;
    font-weight: 700;
  }
  @media (max-width: 800px) {
    .mcp-columns {
      display: block;
    }
    .mcp-columns :global(.pane-resizer) {
      display: none;
    }
    .mcp-list,
    .mcp-detail {
      max-height: none;
    }
    .mcp-detail {
      border-left: 0;
      border-top: 1px solid var(--border, #ccc);
    }
  }
</style>
