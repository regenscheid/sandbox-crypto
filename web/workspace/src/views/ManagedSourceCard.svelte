<!-- SPDX-License-Identifier: MIT -->
<!-- One skill-pack source (docs/specs/managed-connectors-and-skills.md, MC-34 to MC-41,
     MC-46): where it fetches from, its latest fetch and how it went, its latest fetched
     revision with the license line, the projects that pin it at which revision, and the
     admin's Fetch, Cancel, Pin in a project, Unpin, Edit, Remove and Detach, each pin and
     unpin naming its project (MC-30). A fetch's report is the import's, the
     pack's text shown as text. A commit's word that it is signed is recorded, never
     verified, so it is shown as no more than that. -->
<script lang="ts">
  import { api } from '../lib/api';
  import type { ManagedOverview, ManagedSource, SkillImportView } from '../lib/api-types';
  import {
    fetchLine,
    fileBlock,
    fileLabel,
    licenseLine,
    passLine,
    revisionLine,
  } from '../lib/managed';
  import { skillsHref } from '../lib/router';
  import { reportView } from '../lib/skills';
  import { visible } from '../lib/text';
  import { formatTime } from '../lib/format';
  import { managedBlock } from '../lib/viewer.svelte';
  import ConfirmAction from './ConfirmAction.svelte';
  import ErrorMessage from './ErrorMessage.svelte';
  import Popover from './Popover.svelte';
  import SourceForm from './SourceForm.svelte';

  let {
    source,
    overview,
    changed,
  }: { source: ManagedSource; overview: ManagedOverview; changed: () => Promise<void> } = $props();
  const blocked = $derived(managedBlock());
  const owned = $derived(fileBlock(source.meta));
  const label = $derived(fileLabel(source.meta));
  const latest = $derived(source.fetches[0] ?? null);
  const open = $derived(
    latest !== null && ['asked', 'running', 'awaiting_source_host'].includes(latest.state),
  );
  const revision = $derived(source.revisions[0] ?? null);
  const signed = $derived(
    latest?.detail.signed instanceof Array ? (latest.detail.signed as string[]) : [],
  );
  let editing = $state(false);
  let pinning = $state(false);
  let pinProject = $state('');
  let pinRevision = $state<number | null>(null);
  let pinBusy = $state(false);
  let pinError = $state<unknown>(null);
  const projects = $derived(overview.projects.filter((item) => item.known));
  const chosen = $derived(
    source.revisions.find((item) => item.import_id === pinRevision) ?? source.revisions[0] ?? null,
  );
  let busy = $state(false);
  let failure = $state<unknown>(null);
  let report = $state<SkillImportView | null>(null);
  let reportError = $state<unknown>(null);
  const shown = $derived(report ? reportView(report.report, '') : null);
  const changes = $derived.by(() => {
    const found = report?.report.changes;
    const record =
      found !== null && typeof found === 'object' && !Array.isArray(found)
        ? (found as Record<string, unknown>)
        : {};
    const list = (key: string) =>
      Array.isArray(record[key])
        ? (record[key] as unknown[]).map((item) => visible(String(item)))
        : [];
    return { added: list('added'), removed: list('removed'), changed: list('changed') };
  });

  async function fetchIt(cancelling: boolean) {
    if (busy) return;
    busy = true;
    failure = null;
    try {
      if (cancelling) await api.cancelFetch(source.name);
      else await api.fetchSource(source.name);
      await changed();
    } catch (caught) {
      failure = caught;
    } finally {
      busy = false;
    }
  }

  async function pinIt() {
    if (pinBusy || chosen === null || !pinProject) return;
    pinBusy = true;
    pinError = null;
    try {
      await api.pinSource(pinProject, source.name, chosen.commit ?? chosen.archive_sha256);
      pinning = false;
      await changed();
    } catch (caught) {
      pinError = caught;
    } finally {
      pinBusy = false;
    }
  }

  async function showReport() {
    if (report || !revision) {
      report = null;
      return;
    }
    reportError = null;
    try {
      report = await api.managedRevision(source.name, revision.import_id);
    } catch (caught) {
      reportError = caught;
    }
  }
</script>

<article class="managed-card" id={`source:${source.name}`} aria-label={`Source ${source.name}`}>
  <header>
    <h3>{visible(source.name)}</h3>
    {#if latest}<span
        class="pill {latest.state === 'done'
          ? 'ok'
          : latest.state === 'failed'
            ? 'failed'
            : 'warn'}"
      >
        {latest.state.replaceAll('_', ' ')}
      </span>{/if}
    {#if label}<span class="pill info">file {visible(label)}</span>{/if}
  </header>
  <dl class="facts">
    <dt>From</dt>
    <dd>
      {source.kind === 'git' ? 'git' : 'an archive'}
      <code title={visible(source.origin)}>
        {visible(source.host ?? source.origin)}
      </code>{#if source.path}, directory <code>{visible(source.path)}</code>{/if}{#if source.ref},
        ref
        <code>{visible(source.ref)}</code>{/if}
    </dd>
    <dt>Model pass</dt>
    <dd>{source.model_pass ? 'On, within a fetch’s budget' : 'Off'}</dd>
    <dt>Latest fetch</dt>
    <dd>
      {latest ? fetchLine(latest, source.host, overview.source_schemes) : 'Never fetched.'}
      {#if latest && passLine(latest.detail)}<span class="muted">
          {passLine(latest.detail)}.
        </span>{/if}
    </dd>
    {#if signed.length}
      <dt>Signature</dt>
      <dd class="muted">
        Its {signed.join(' and ')} says it is signed. This is recorded, never verified: it is no reason
        to trust the pack.
      </dd>
    {/if}
    <dt>Fetched revision</dt>
    <dd>
      {#if revision}
        <code>{(revision.commit ?? revision.archive_sha256 ?? '').slice(0, 12)}</code>, {revision.skills}
        skills, {formatTime(revision.created)} · {licenseLine(revision.license)}
        <span class="muted">
          · from <code>{visible(revision.origin)}</code>{#if revision.ref}
            at <code>{visible(revision.ref)}</code>{/if}
        </span>
        {#if revision.other_origin}<span
            class="pill warn"
            title="Fetched from another origin than the source's now: before its origin changed, or imported under its name from elsewhere"
          >
            another origin
          </span>{/if}
      {:else}None yet: a project can pin it once it is fetched.{/if}
    </dd>
    <dt>Pinned in</dt>
    <dd>
      {#each source.pins as pin (pin.project)}
        {@const pinBlock =
          blocked ??
          (pin.owner.startsWith('file:')
            ? `Pinned by the file ${visible(pin.owner.slice(5))}: change it there.`
            : null)}
        <div class="pinned">
          <a href={skillsHref(pin.project)}>{visible(pin.project)}</a>
          at <code>{pin.revision.slice(0, 12)}</code>{#if pin.owner.startsWith('file:')}
            (the file {visible(pin.owner.slice(5))}){/if}
          <ConfirmAction
            label="Unpin"
            confirm="Unpin it"
            disabled={pinBlock !== null}
            title={pinBlock}
            action={() => api.unpinSource(pin.project, source.name).then(changed)}
          >
            <p>
              Unpin <code>{visible(source.name)}</code> in <strong>{visible(pin.project)}</strong>?
              Runs started from now are not given its skills; running runs keep theirs.
            </p>
          </ConfirmAction>
        </div>
      {:else}No project.{/each}
    </dd>
  </dl>
  {#if revision}
    <button type="button" class="link-button" onclick={() => void showReport()}>
      {report ? 'Hide the fetched revision’s report' : 'Show the fetched revision’s report'}
    </button>
  {/if}
  {#if reportError}<ErrorMessage error={reportError} />{/if}
  {#if report && shown}
    <div class="fetch-report">
      <p>
        {shown.skills.length} skills{changes.added.length ||
        changes.removed.length ||
        changes.changed.length
          ? ` · since the revision before: ${changes.added.length} added, ${changes.removed.length} removed, ${changes.changed.length} changed`
          : ''}.
      </p>
      {#if changes.added.length}<p>Added: {changes.added.join(', ')}</p>{/if}
      {#if changes.removed.length}<p>Removed: {changes.removed.join(', ')}</p>{/if}
      {#if changes.changed.length}<p>Changed: {changes.changed.join(', ')}</p>{/if}
      {#if shown.hidden.length}<p class="problem">
          Hidden characters: {shown.hidden.map((item) => `${item.path} (${item.count})`).join('; ')}
        </p>{/if}
      {#if shown.broken.length}<p class="problem">
          Broken links: {shown.broken.map((item) => `${item.path} → ${item.link}`).join('; ')}
        </p>{/if}
      {#if shown.skipped.length}<p class="muted">
          Left out: {shown.skipped.map((item) => `${item.path} (${item.reason})`).join('; ')}
        </p>{/if}
      {#if shown.warnings.length}<p class="muted">Warnings: {shown.warnings.join('; ')}</p>{/if}
      <p class="muted">Skills: {shown.skills.join(', ') || 'none'}</p>
    </div>
  {/if}
  {#if failure}<ErrorMessage error={failure} />{/if}
  <div class="card-actions">
    {#if source.kind === 'git'}
      {#if open}
        <button
          type="button"
          disabled={busy || blocked !== null}
          title={blocked ?? undefined}
          onclick={() => void fetchIt(true)}
        >
          Cancel fetch
        </button>
      {:else}
        <button
          type="button"
          class="primary-button"
          disabled={busy || blocked !== null}
          title={blocked ?? 'Fetch its ref now; a fetch never moves a pin'}
          onclick={() => void fetchIt(false)}
        >
          {busy ? 'Asking…' : 'Fetch'}
        </button>
      {/if}
    {/if}
    {#if source.revisions.length}
      <Popover
        label="Pin in a project"
        bind:open={pinning}
        disabled={blocked !== null}
        title={blocked}
      >
        <h4>Pin {visible(source.name)} in a project</h4>
        <label>
          Project <select
            value={pinProject}
            onchange={(event) => (pinProject = event.currentTarget.value)}
          >
            <option value="" disabled>
              Choose a project
            </option>{#each projects as item (item.project)}<option value={item.project}>
                {visible(item.project)}
              </option>{/each}
          </select>
        </label>
        <label>
          Revision <select
            value={chosen?.import_id ?? ''}
            onchange={(event) => (pinRevision = Number(event.currentTarget.value))}
          >
            {#each source.revisions as item (item.import_id)}<option value={item.import_id}>
                {revisionLine(item)}
              </option>{/each}
          </select>
        </label>
        {#if chosen}<p class="muted">{licenseLine(chosen.license)}</p>
          {#if chosen.other_origin}<p class="problem">
              This revision was fetched from another origin than the source's now, {visible(
                chosen.origin,
              )}.
            </p>{/if}{/if}
        <p class="muted">
          Runs of that project started from now get it; running runs keep theirs. Its Skills page
          shows what the revision adds and removes against its current pin.
        </p>
        {#if pinError}<ErrorMessage error={pinError} />{/if}
        <div class="buttons">
          <button
            type="button"
            class="primary-button"
            disabled={pinBusy || !pinProject || chosen === null}
            onclick={() => void pinIt()}
          >
            {pinBusy ? 'Pinning…' : 'Pin'}
          </button>
          <button type="button" disabled={pinBusy} onclick={() => (pinning = false)}>Cancel</button>
        </div>
      </Popover>
    {/if}
    {#if label}
      <ConfirmAction
        label="Detach"
        confirm="Detach it"
        disabled={blocked !== null}
        title={blocked}
        revision={source.meta.revision}
        refresh={changed}
        action={(read) => api.detach('source', source.name, read).then(changed)}
      >
        <p>
          Detach <code>{visible(source.name)}</code> from the file {visible(label)}? It becomes the
          app's and the CLI's to change; the file's next apply leaves it alone.
        </p>
      </ConfirmAction>
    {/if}
    {#if source.kind === 'git'}
      <Popover
        label="Edit"
        bind:open={editing}
        keep
        disabled={blocked !== null || owned !== null}
        title={blocked ?? owned}
      >
        <SourceForm
          {overview}
          {source}
          refresh={changed}
          done={() => {
            editing = false;
            void changed();
          }}
          cancel={() => (editing = false)}
        />
      </Popover>
    {/if}
    <ConfirmAction
      label="Remove"
      confirm="Remove it"
      align="right"
      disabled={blocked !== null || owned !== null}
      title={blocked ?? owned}
      revision={source.meta.revision}
      refresh={changed}
      action={(read) => api.removeSource(source.name, read).then(changed)}
    >
      <p>Remove the source <code>{visible(source.name)}</code>?</p>
      {#if source.pins.length}<p class="problem">
          It is pinned in {source.pins.map((pin) => visible(pin.project)).join(', ')}: unpin it
          there first.
        </p>{/if}
      <p class="muted">
        Its fetched revisions are kept, since run records name them; an open fetch stops.
      </p>
    </ConfirmAction>
  </div>
</article>

<style>
  .pinned {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }
  .pinned :global(button) {
    min-height: 26px;
    font-size: 12px;
  }
  .fetch-report {
    margin: 6px 0;
    padding: 8px 10px;
    border-left: 3px solid var(--border-strong);
  }
  .fetch-report p {
    margin: 2px 0;
    overflow-wrap: anywhere;
  }
</style>
