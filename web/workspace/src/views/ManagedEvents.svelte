<!-- SPDX-License-Identifier: MIT -->
<!-- The managed records' activity (docs/specs/managed-connectors-and-skills.md, MC-43,
     MC-44, MC-46): every change, refusal, apply and outcome, newest first, filtered by
     record, way or actor, with Undo beside a record's latest change that has one. Each
     line names who and which way, never a value. -->
<script lang="ts">
  import { untrack } from 'svelte';
  import { api, type ManagedEventFilter } from '../lib/api';
  import type { ManagedEvent } from '../lib/api-types';
  import { formatTime } from '../lib/format';
  import { eventDetail } from '../lib/managed';
  import { visible } from '../lib/text';
  import { managedBlock } from '../lib/viewer.svelte';
  import ConfirmAction from './ConfirmAction.svelte';
  import ErrorMessage from './ErrorMessage.svelte';

  let { changed, version }: { changed: () => Promise<void>; version: number } = $props();
  const blocked = $derived(managedBlock());
  let kind = $state('');
  let name = $state('');
  let way = $state('');
  let actor = $state('');
  let events = $state<ManagedEvent[]>([]);
  let next = $state<number | null>(null);
  let failure = $state<unknown>(null);
  let loading = $state(false);

  function filter(): ManagedEventFilter {
    return {
      kind: kind || undefined,
      name: name.trim() || undefined,
      way: way || undefined,
      actor: actor.trim() || undefined,
      limit: 25,
    };
  }

  async function load(more = false) {
    loading = true;
    failure = null;
    try {
      const found = await api.managedEvents({
        ...filter(),
        before: more && next !== null ? next : undefined,
      });
      events = more ? [...events, ...found.events] : found.events;
      next = found.next_before;
    } catch (caught) {
      failure = caught;
    } finally {
      loading = false;
    }
  }
  $effect(() => {
    void version; // read again whenever the records were, not as a filter is typed
    untrack(() => void load());
  });
</script>

<form
  class="event-filters"
  onsubmit={(event) => {
    event.preventDefault();
    void load();
  }}
>
  <label>
    Record <select bind:value={kind}>
      <option value="">
        Any kind
      </option>{#each ['server', 'credential', 'project', 'assignment', 'source'] as item (item)}<option
          value={item}
        >
          {item}
        </option>{/each}
    </select>
  </label>
  <label>
    Name <input bind:value={name} maxlength="200" placeholder="such as notes or p1/notes" />
  </label>
  <label>
    Way <select bind:value={way}>
      <option value="">Any way</option><option value="app">the app</option><option value="cli">
        the CLI
      </option><option value="file">a file</option><option value="owner">
        observed by control
      </option><option value="migration">the store's migration</option>
    </select>
  </label>
  <label>Actor <input bind:value={actor} maxlength="200" placeholder="such as cli:andy" /></label>
  <button type="submit" disabled={loading}>Filter</button>
</form>
{#if failure}<ErrorMessage error={failure} />{/if}
<div class="table-scroll">
  <table class="managed-events">
    <thead>
      <tr>
        <th scope="col">When</th>
        <th scope="col">Who</th>
        <th scope="col">What</th>
        <th scope="col">Detail</th>
        <th scope="col"><span class="sr-only">Undo</span></th>
      </tr>
    </thead>
    <tbody>
      {#each events as event (event.event)}
        <tr class:refused={event.outcome === 'refused'}>
          <td>{formatTime(event.at)}</td>
          <td>{visible(event.actor)} <span class="muted">({event.way})</span></td>
          <td>
            {visible(event.operation)}
            {#if event.kind}{event.kind}{/if} <code>{visible(event.name)}</code>
            {#if event.after !== event.before}<span class="muted">
                r{event.before} → r{event.after}
              </span>{/if}
          </td>
          <td>{eventDetail(event)}</td>
          <td>
            {#if event.undo}
              <ConfirmAction
                label="Undo"
                confirm="Undo it"
                align="right"
                disabled={blocked !== null}
                title={blocked}
                action={() =>
                  api.undo(event.event).then(async () => {
                    await changed();
                  })}
              >
                <p>
                  Undo {visible(event.operation)} of {event.kind}
                  <code>{visible(event.name)}</code>? Its inverse is made as a new change of yours.
                </p>
              </ConfirmAction>
            {/if}
          </td>
        </tr>
      {:else}
        <tr><td colspan="5" class="muted">{loading ? 'Loading…' : 'No events.'}</td></tr>
      {/each}
    </tbody>
  </table>
</div>
{#if next !== null}<button type="button" disabled={loading} onclick={() => void load(true)}>
    Load older events
  </button>{/if}

<style>
  .event-filters {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: end;
    margin-bottom: 8px;
  }
  .event-filters label {
    display: grid;
    gap: 2px;
    font-size: 13px;
  }
  .table-scroll {
    overflow-x: auto;
    padding-bottom: 10rem;
    margin-bottom: -10rem;
  }
  .managed-events {
    width: 100%;
    border-collapse: collapse;
    font-size: 13px;
  }
  .managed-events th,
  .managed-events td {
    padding: 6px 8px;
    border-bottom: 1px solid var(--border);
    text-align: left;
    vertical-align: top;
  }
  .managed-events td {
    overflow-wrap: anywhere;
  }
  tr.refused td {
    color: var(--muted);
  }
</style>
