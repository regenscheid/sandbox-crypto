<!-- SPDX-License-Identifier: MIT -->
<!--
  A living document: its current revision to write on, in the editor, with its comments
  beside it; or a revision read, with its facts, its warnings, and its text rendered
  with the server's block and math IDs and its front matter's macros (living documents,
  LD-9, LD-26, LD-28). The page lands in the editor on a document's current revision, and
  in the reading view on an earlier one or on a block a link names. Where the browser's
  parse and the server's block map disagree, the reading view says so and leaves those
  parts without IDs. A newer revision is shown in place: the editor and its draft stay.
-->
<script lang="ts">
  import { untrack } from 'svelte';
  import { api, type CommentThread, type DocumentRevision } from '../lib/api';
  import type { DocumentBlock } from '../lib/api-types';
  import { guardedWrite } from '../lib/mutation';
  import type { Mismatch } from '../lib/attach';
  import { describeAuthor } from '../lib/authors';
  import { formatTime } from '../lib/format';
  import { anchorFromSelection, type ReaderAnchor } from '../lib/documentSelection';
  import type { CommentPlace } from '../lib/portal';
  import { macroSet } from '../lib/macros';
  import Markdown from '../lib/Markdown.svelte';
  import { places } from '../lib/places';
  import { Poller } from '../lib/poller';
  import { documentHref, historyHref, projectHref } from '../lib/router';
  import ErrorMessage from './ErrorMessage.svelte';
  import DocumentEditor, { type EditRequest } from './DocumentEditor.svelte';
  import HiddenBanner from './HiddenBanner.svelte';
  import PatchReview from './PatchReview.svelte';
  import { dayAndTime } from '../lib/conversation';
  const commentComponent = import('./DocumentComments.svelte');

  let {
    projectId,
    documentId,
    revision,
    block = null,
    observedHead = null,
    compact = false,
  }: {
    projectId: string;
    documentId: string;
    revision: number | null;
    observedHead?: number | null;
    compact?: boolean;
    /** A block to bring into view and mark, as a finding's anchor names it. */
    block?: string | null;
  } = $props();
  /**
   * Bring the block into view and mark it. The text renders after the article mounts, so
   * the block is looked for again as it changes, until it is found. The paragraph of a
   * list's item may have no element of its own: then the item is brought and marked.
   */
  function focusBlock(node: HTMLElement, wanted: DocumentBlock | undefined) {
    let block = wanted;
    const element = (id: string | null | undefined) =>
      id ? node.querySelector(`[data-block="${CSS.escape(id)}"]`) : null;
    const apply = (): boolean => {
      const found = element(block?.id) ?? element(block?.parent);
      for (const marked of node.querySelectorAll('.focused'))
        if (marked !== found) marked.classList.remove('focused');
      if (!found || found.classList.contains('focused')) return found !== null;
      found.classList.add('focused');
      if (!places.holds(found)) found.scrollIntoView({ block: 'center' });
      return true;
    };
    const watcher = new MutationObserver(() => {
      if (apply()) watcher.disconnect();
    });
    if (!apply()) watcher.observe(node, { childList: true, subtree: true });
    return {
      update(next: DocumentBlock | undefined) {
        block = next;
        if (!apply()) watcher.observe(node, { childList: true, subtree: true });
      },
      destroy: () => watcher.disconnect(),
    };
  }
  let refresh = $state(0);
  // What to read, through `$derived`, so only another document or revision reads again:
  // `documentId={chosen.document_id}` re-reads the polled list's object, and the page
  // showed "Loading…" at each poll.
  const project = $derived(projectId);
  const documentName = $derived(documentId);
  const wanted = $derived(revision);
  /** The revision shown. A newer reading takes its place where it stands, so that the
   * editor, its draft and the comments beside it are not made again. */
  let found = $state.raw<DocumentRevision | null>(null);
  let failure = $state<unknown>(null);
  let shownKey = '';
  $effect(() => {
    const key = `${project}\n${documentName}\n${wanted}`;
    void refresh;
    if (key !== shownKey) {
      shownKey = key;
      found = null;
      failure = null;
    }
    let live = true;
    api.document(project, documentName, wanted).then(
      (value) => {
        if (!live) return;
        found = value;
        failure = null;
      },
      (caught: unknown) => {
        if (live) failure = caught;
      },
    );
    return () => {
      live = false;
    };
  });
  let mismatches: Mismatch[] = $state([]);
  /** Reading or editing, once chosen here; until then, where the page lands. Back and
   * Forward come back to the one that was left. */
  const part = untrack(() => `document:${documentId}`);
  let chosen = $state(places.kept<'read' | 'edit'>(part));
  $effect(() => places.keep(part, () => chosen));
  const editableNow = $derived(
    found !== null &&
      !found.revision.tombstone &&
      found.matched &&
      found.revision.number === found.document.head,
  );
  const editing = $derived(
    chosen !== null ? chosen === 'edit' : revision === null && block === null && editableNow,
  );
  /** Whether the editor's draft differs from its revision: then nothing is read over it. */
  let editorDirty = $state(false);
  /** The comment threads read beside the document, whose text the editor marks. */
  let threads = $state.raw<CommentThread[]>([]);
  /** The thread chosen, in the text or in the list. */
  let activeThread = $state<string | null>(null);
  let shownThread = $state<{ id: string; asked: number } | null>(null);
  const shownRevision = $derived(found?.revision.number ?? null);
  $effect(() => {
    // Another revision's threads are read anew; the old ones mark nothing meanwhile.
    void shownRevision;
    threads = [];
    activeThread = null;
  });
  /** The document's current revision number, as the page's caller or its own look has it. */
  let polledHead = $state<number | null>(null);
  $effect(() => {
    if (observedHead !== null || revision !== null) return;
    const from = project;
    const name = documentName;
    return new Poller(
      (signal) => api.documents(from, signal),
      (value) => {
        const item = value.data?.find((doc) => doc.document_id === name || doc.name === name);
        if (item) polledHead = item.head;
      },
      { intervalMs: 5000 },
    ).watch();
  });
  const head = $derived(observedHead ?? polledHead);
  // A page with nothing unsaved follows the document: an agent's revision shows as it comes.
  $effect(() => {
    const shown = found?.revision.number;
    if (revision !== null || head === null || shown === undefined) return;
    if (head > shown && !editorDirty) untrack(() => (refresh += 1));
  });
  let selectedAnchor = $state<ReaderAnchor | null>(null);
  let requestedAnchor = $state<ReaderAnchor | null>(null);
  let requestedSession = $state<string | null>(null);
  /** Where the requested comment's form is drawn, beside the selected text. */
  let requestedPlace = $state<CommentPlace | null>(null);
  /** Where the selection toolbar shows, inside the document; null hides it. */
  let toolbarAt = $state<{ top: number; left: number } | null>(null);
  let copied = $state(false);
  let exportMenu = $state(false);
  let reviewing = $state(false);
  /** The comments column, open or hidden; kept for the next visit where storage allows. */
  let commentsOpen = $state(readOpen());
  function readOpen(): boolean {
    try {
      return localStorage.getItem('document-comments-open') !== 'no';
    } catch {
      return true;
    }
  }
  function setCommentsOpen(open: boolean) {
    commentsOpen = open;
    try {
      localStorage.setItem('document-comments-open', open ? 'yes' : 'no');
    } catch {
      // The choice lasts for this page only.
    }
  }
  // The agents' suggestions that wait for the user (LD-20), from the document's history.
  const suggestions = $derived.by(() => {
    refresh;
    return api
      .history(project, documentName)
      .then((history) => history.patches.filter((patch) => patch.state === 'suggested'))
      .catch(() => []);
  });
  let editRequest = $state<EditRequest | null>(null);
  let moreMenu = $state(false);

  function watchSelection(node: HTMLElement, found: DocumentRevision) {
    let current = found;
    const handle = () => {
      const selection = window.getSelection();
      selectedAnchor = anchorFromSelection(selection, node, current);
      copied = false;
      if (!selectedAnchor || !selection || selection.rangeCount === 0) {
        toolbarAt = null;
        return;
      }
      const box = selection.getRangeAt(0).getBoundingClientRect();
      const frame = node.getBoundingClientRect();
      toolbarAt = {
        top: box.bottom - frame.top + 6,
        left: Math.max(0, Math.min(box.left - frame.left, frame.width - 260)),
      };
    };
    node.addEventListener('mouseup', handle);
    node.addEventListener('keyup', handle);
    return {
      update(next: DocumentRevision) {
        if (
          next.document.document_id !== current.document.document_id ||
          next.revision.number !== current.revision.number
        )
          selectedAnchor = null;
        current = next;
      },
      destroy() {
        node.removeEventListener('mouseup', handle);
        node.removeEventListener('keyup', handle);
      },
    };
  }

  function commentOnSelection(session: string | null = null) {
    if (!selectedAnchor) return;
    requestedSession = session;
    requestedAnchor = { ...selectedAnchor };
    setCommentsOpen(true);
    toolbarAt = null;
  }

  /** A comment on text selected in the editor: its anchor, in the revision it shows. */
  async function commentFromEditor(
    anchor: ReaderAnchor,
    ask: boolean,
    place: CommentPlace | null = null,
  ) {
    const session = ask && found ? await agentSession(found) : null;
    requestedSession = session;
    requestedPlace = place;
    requestedAnchor = anchor;
    setCommentsOpen(true);
  }

  /** The session a document's agent works in: a workbook's own, or the open one. */
  async function agentSession(found: DocumentRevision): Promise<string | null> {
    if (found.document.session_id) return found.document.session_id;
    try {
      const project = await api.project(projectId);
      return project.sessions.find((item) => item.closed_at === null)?.session_id ?? null;
    } catch {
      return null;
    }
  }

  async function askTheAgent(found: DocumentRevision) {
    commentOnSelection(await agentSession(found));
  }

  async function copySelection() {
    const text = window.getSelection()?.toString() ?? '';
    try {
      await navigator.clipboard.writeText(text);
      copied = true;
    } catch {
      copied = false;
    }
  }

  /** Open the editor for an edit, a move into the project or a restore. */
  function edit(request: EditRequest) {
    editRequest = request;
    chosen = 'edit';
    toolbarAt = null;
    exportMenu = false;
    moreMenu = false;
  }

  function editSelectedBlock() {
    if (selectedAnchor) edit({ kind: 'block', block: selectedAnchor.block });
  }

  /** Move a reference's pin to a newer revision of its file (figures, FG-8): a patch of
   * the current revision, whose text is unchanged; the document is read again after it. */
  async function repin(found: DocumentRevision, block: string, path: string, to: number) {
    const body = {
      action: 'patch' as const,
      base: found.document.head,
      reason: `Move the pin of ${path} to revision ${to}`,
      operations: [{ op: 'repin' as const, block, path, revision: to }],
    };
    const scope = `${projectId}:${found.document.document_id}:${block}:${path}:${to}`;
    await guardedWrite('document-repin', scope, body, (change) =>
      api.changeDocument(projectId, found.document.document_id, change),
    );
    refresh += 1;
  }

  function lines(found: Mismatch): string {
    const [first, end] = found.lines;
    return end - first <= 1 ? `line ${first + 1}` : `lines ${first + 1}–${end}`;
  }
</script>

{#if !compact}<nav class="trail">
    <a href="#/">Projects</a> / <a href={projectHref(projectId)}>{projectId}</a> / documents /
  </nav>{/if}

{#if found}
  {@const read = found}
  {@const info = found.document}
  {@const shown = found.revision}
  {@const macros = macroSet(
    found.macros,
    `${projectId}:${found.macro_context?.key ?? 'legacy-document'}`,
  )}
  {#if found.macro_context?.problems?.length}<p role="status">
      {found.macro_context.problems.join('; ')}
    </p>{/if}
  <!-- A first revision added every block: marking them all would say nothing. -->
  {@const blocks =
    shown.parent === null
      ? found.blocks.map((block) => ({ ...block, status: 'kept' }))
      : found.blocks}
  {@const input = { blocks, macros }}
  {@const editable = !shown.tombstone && found.matched && shown.number === info.head}
  <div class="document-bar">
    <span class="muted document-meta">
      {info.scope === 'project' ? 'Project document' : `Session ${info.session_id} · workbook`} · revision
      {shown.number}{shown.number < info.head ? ` of ${info.head}` : ''} · {describeAuthor(
        shown.author,
      )} at {dayAndTime(shown.created_at)}
    </span>
    <div class="document-actions">
      <button
        type="button"
        aria-pressed={commentsOpen}
        onclick={() => {
          setCommentsOpen(true);
          if (!editing && selectedAnchor) commentOnSelection();
        }}
      >
        Comment
      </button>
      {#if editing}<button type="button" onclick={() => (chosen = 'read')}>
          Reading view
        </button>{:else if editable}<button
          type="button"
          onclick={() => {
            if (selectedAnchor) editSelectedBlock();
            else edit({ kind: 'source' });
          }}
        >
          Edit
        </button>{:else if !shown.tombstone && shown.number < info.head}<button
          type="button"
          onclick={() => edit({ kind: 'revert' })}
        >
          Restore…
        </button>{/if}
      <a class="button-link" href={historyHref(projectId, info.document_id)}>History</a>
      <div class="export">
        <button
          type="button"
          aria-haspopup="menu"
          aria-expanded={exportMenu}
          onclick={() => (exportMenu = !exportMenu)}
        >
          Export ▾
        </button>
        {#if exportMenu}
          <div class="export-menu" role="menu">
            <a
              role="menuitem"
              href={`/api/v0/projects/${encodeURIComponent(projectId)}/documents/${encodeURIComponent(info.document_id)}/source?revision=${shown.number}`}
              download
              onclick={() => (exportMenu = false)}
            >
              Markdown <small>the stored source</small>
            </a>
            <span role="menuitem" aria-disabled="true" class="muted">
              PDF or LaTeX <small>not built yet</small>
            </span>
          </div>
        {/if}
      </div>
      {#if editable && info.scope === 'session'}
        <div class="export">
          <button
            type="button"
            aria-label="More actions"
            aria-haspopup="menu"
            aria-expanded={moreMenu}
            onclick={() => (moreMenu = !moreMenu)}
          >
            ⋯
          </button>
          {#if moreMenu}
            <div class="export-menu" role="menu">
              <button type="button" role="menuitem" onclick={() => edit({ kind: 'promote' })}>
                Move to project… <small>share it beyond this session</small>
              </button>
            </div>
          {/if}
        </div>
      {/if}
    </div>
  </div>
  <h1 class="document-title">{found.title ?? info.title}</h1>
  {#await suggestions then waiting}
    {#if waiting.length && shown.number === info.head}
      <div class="suggestion-banner" role="status">
        <span>
          The research agent suggests {waiting.length}
          {waiting.length === 1 ? 'change' : 'changes'} to this document.
        </span>
        <button type="button" onclick={() => (reviewing = !reviewing)}>
          {reviewing ? 'Hide' : 'Review'}
        </button>
      </div>
      {#if reviewing}
        <div class="suggestion-review">
          {#each waiting as patch (patch.patch_id)}
            <div class="suggestion">
              <p class="muted">{describeAuthor(patch.author)}: {patch.reason}</p>
              <PatchReview
                {projectId}
                documentId={info.document_id}
                patchId={patch.patch_id}
                suggested
                refreshed={() => (refresh += 1)}
              />
            </div>
          {/each}
        </div>
      {/if}
    {/if}
  {/await}
  {#if failure}<ErrorMessage error={failure} />{/if}
  {#if revision === null && head !== null && head > shown.number && editorDirty}
    <p role="status">
      A newer revision is available. Your unsaved draft will be kept. <button
        onclick={() => {
          refresh += 1;
        }}
      >
        Read latest revision
      </button>
    </p>
  {/if}
  <details class="document-details">
    <summary>Revision {shown.number} · {describeAuthor(shown.author)} · Details & history</summary>
    <dl class="facts">
      <dt>Document</dt>
      <dd>
        <code>{info.name}</code>
        <span class="muted">
          {info.scope === 'project' ? "the project's" : `in session ${info.session_id}'s workbook`},
          {info.document_id}
        </span>
      </dd>
      <dt>Revision</dt>
      <dd>
        {shown.number} of {info.head}
        {#if shown.number > 1}
          · <a href={documentHref(projectId, info.document_id, shown.number - 1)}>previous</a>
        {/if}
        {#if shown.number < info.head}
          · <a href={documentHref(projectId, info.document_id, shown.number + 1)}>next</a>
          · <a href={documentHref(projectId, info.document_id)}>current</a>
        {/if}
        · <a href={historyHref(projectId, info.document_id)}>history</a>
      </dd>
      <dt>Written by</dt>
      <dd>
        {describeAuthor(shown.author)}
        {#if shown.accepted_by}
          <span class="muted">(a suggestion, accepted by {describeAuthor(shown.accepted_by)})</span>
        {/if}
      </dd>
      <dt>When</dt>
      <dd>{formatTime(shown.created_at)}</dd>
      <dt>Reason</dt>
      <dd>{shown.reason}</dd>
      {#if shown.normalized.converted && Object.keys(shown.normalized.converted).length > 0}
        <dt>Delimiters</dt>
        <dd>saved in the dollar form (LD-42)</dd>
      {/if}
    </dl>
  </details>

  <div class="document-shell">
    <div class="document-workspace" class:compact class:editing class:collapsed={!commentsOpen}>
      <div class="document-main">
        <div hidden={!editing}>
          {#key `${info.document_id}:${revision ?? 'current'}`}
            <DocumentEditor
              {projectId}
              {found}
              request={editRequest}
              consumeRequest={() => (editRequest = null)}
              close={() => (chosen = 'read')}
              refreshed={() => (refresh += 1)}
              auto={editing && editable}
              adopted={(fresh) => {
                if (revision === null) found = fresh;
              }}
              bind:dirty={editorDirty}
              comment={(anchor, ask, place) => void commentFromEditor(anchor, ask, place)}
              {threads}
              {activeThread}
              {shownThread}
              onthread={(id) => {
                activeThread = id;
                setCommentsOpen(true);
              }}
            />
          {/key}
        </div>
        {#if !editing}
          <div class="document-reading">
            {#if shown.warnings.length > 0}
              <h2>Warnings</h2>
              <ul class="warnings">
                {#each shown.warnings as warning, index (index)}
                  <li>
                    <code>{warning.kind}</code>
                    {#if warning.block}<span class="muted">
                        in {warning.block}{warning.math ? `, ${warning.math}` : ''}
                      </span>{/if}:
                    {warning.message}
                  </li>
                {/each}
              </ul>
            {/if}

            {#if macros.problems.length > 0}
              <p class="problem">
                Some of the front matter's macros are not used: {macros.problems.join('; ')}.
              </p>
            {/if}

            {#if !found.matched}
              <p class="problem">
                The server could not parse this revision as its block map was made, with a parser of
                another version, so its formulas are shown without their IDs.
              </p>
            {/if}

            {#if mismatches.length > 0}
              <div class="mismatch" role="note">
                <p>
                  The browser reads this revision differently from the server in {mismatches.length}
                  {mismatches.length === 1 ? 'place' : 'places'} (LD-9). Those parts are shown without
                  their IDs, outlined:
                </p>
                <ul>
                  {#each mismatches as mismatch, index (index)}
                    <li>{lines(mismatch)}: {mismatch.message}</li>
                  {/each}
                </ul>
              </div>
            {/if}

            {#if shown.tombstone}
              <p>The document was deleted in this revision. Its earlier revisions remain.</p>
            {:else}
              <!-- Only a block of this revision is looked for; another is said to be missing. -->
              {@const known = found.blocks.find((item) => item.id === block)}
              {#if block !== null && !known}<p role="status">
                  Block {block} is not in this revision; the link may name an earlier one.
                </p>{/if}
              <!-- Only when the document hides something from its rendering (threat model, A3). -->
              <HiddenBanner text={found.text} quiet />
              <div class="document-frame">
                {#if toolbarAt && selectedAnchor}
                  <div
                    class="selection-toolbar"
                    role="toolbar"
                    aria-label="Selected text"
                    style:top={`${toolbarAt.top}px`}
                    style:left={`${toolbarAt.left}px`}
                  >
                    <button type="button" class="primary" onclick={() => commentOnSelection()}>
                      Comment
                    </button><button type="button" onclick={() => void askTheAgent(read)}>
                      Ask the agent
                    </button><button type="button" onclick={editSelectedBlock}>Edit</button><button
                      type="button"
                      onclick={() => void copySelection()}
                    >
                      {copied ? 'Copied' : 'Copy'}
                    </button>
                  </div>
                {/if}
                <article class="document" use:focusBlock={known} use:watchSelection={found}>
                  <Markdown
                    source={found.text}
                    document={input}
                    bind:mismatches
                    pins={found.pins ?? []}
                    checks={found.figure_checks ?? []}
                    {projectId}
                    repin={shown.number === info.head ? (b, p, r) => repin(read, b, p, r) : null}
                  />
                </article>
              </div>
            {/if}
          </div>
        {/if}
      </div>
      {#if !commentsOpen}
        <button
          type="button"
          class="comments-rail"
          aria-label="Show comments"
          title="Show comments"
          onclick={() => setCommentsOpen(true)}
        >
          « Comments
        </button>
      {/if}
      <aside class="document-inspector" hidden={!commentsOpen} aria-label="Document comments">
        {#key `${info.document_id}:${shown.number}`}
          {#await commentComponent then component}
            {@const Comments = component.default}
            <Comments
              {projectId}
              {found}
              {requestedAnchor}
              {requestedSession}
              {requestedPlace}
              consumeAnchor={() => {
                requestedAnchor = null;
                requestedSession = null;
                requestedPlace = null;
              }}
              collapse={() => setCommentsOpen(false)}
              listed={(items) => (threads = items)}
              focused={activeThread}
              show={editing
                ? (thread) => {
                    activeThread = thread.thread_id;
                    shownThread = { id: thread.thread_id, asked: (shownThread?.asked ?? 0) + 1 };
                  }
                : null}
            />
          {:catch error}<ErrorMessage {error} />{/await}
        {/key}
      </aside>
    </div>
  </div>
{:else if failure}
  <ErrorMessage error={failure} />
{:else}
  <p class="muted">Loading…</p>
{/if}

<style>
  .document-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px 12px;
    padding: 4px 0 10px;
    border-bottom: 1px solid var(--subtle);
  }
  .document-meta {
    font-size: 12px;
    flex: 1 1 260px;
    min-width: 0;
  }
  .document-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }
  .document-actions button[aria-pressed='true'] {
    border-color: var(--accent-line);
    background: var(--accent-soft);
  }
  .export {
    position: relative;
  }
  .export-menu {
    position: absolute;
    right: 0;
    top: 38px;
    min-width: 220px;
    padding: 6px;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--surface);
    box-shadow: var(--shadow);
    display: flex;
    flex-direction: column;
    gap: 2px;
    z-index: 8;
  }
  .export-menu > * {
    display: flex;
    justify-content: space-between;
    gap: 8px;
    padding: 8px 10px;
    border-radius: 6px;
    color: var(--text);
  }
  .export-menu button {
    border: 0;
    background: transparent;
    text-align: left;
    font: inherit;
    min-height: 0;
  }
  .export-menu a:hover,
  .export-menu button:hover {
    background: var(--subtle);
    text-decoration: none;
  }
  .export-menu small {
    color: var(--muted);
  }
  .document-title {
    font-size: 22px;
    font-weight: 600;
    margin: 16px 0 12px;
  }
  .suggestion-banner {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
    padding: 10px 12px;
    margin: 0 0 12px;
    border: 1px solid var(--accent-line);
    border-radius: 10px;
    background: var(--accent-soft);
  }
  .suggestion-banner span {
    flex: 1 1 260px;
  }
  .suggestion-review {
    margin: -4px 0 12px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .suggestion {
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 12px;
  }
  .suggestion p {
    margin: 0 0 6px;
    font-size: 13px;
  }
  .document-frame {
    position: relative;
  }
  .selection-toolbar {
    position: absolute;
    z-index: 6;
    display: flex;
    gap: 2px;
    padding: 4px;
    border-radius: 8px;
    background: var(--primary);
    box-shadow: 0 4px 12px rgb(23 52 72 / 25%);
  }
  .selection-toolbar button {
    min-height: 28px;
    padding: 0 10px;
    border: 0;
    border-radius: 6px;
    background: transparent;
    color: var(--on-primary);
    font-size: 13px;
  }
  .selection-toolbar button:hover:not(:disabled) {
    background: rgb(255 255 255 / 15%);
  }
  .selection-toolbar button.primary {
    background: var(--accent);
    color: var(--on-primary);
  }
  .comments-rail {
    writing-mode: vertical-rl;
    min-height: 120px;
    padding: 12px 6px;
    align-self: start;
    position: sticky;
    top: 0.5rem;
    font-size: 12px;
    color: var(--muted);
  }
  .document-workspace.collapsed {
    grid-template-columns: minmax(0, 1fr) auto;
  }
  .document-main {
    min-width: 0;
  }

  .document-details {
    margin-bottom: 1rem;
    color: var(--muted);
    font-size: 0.85rem;
  }
  .document-shell {
    container-type: inline-size;
    container-name: document-shell;
  }
  .document-workspace {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(16rem, 30%);
    gap: 1rem;
    align-items: start;
  }
  .document-reading {
    min-width: 0;
  }
  .document-inspector {
    min-width: 0;
    padding: 0 0 0 1rem;
    border-left: 1px solid var(--subtle);
    position: sticky;
    top: 0.5rem;
    max-height: calc(100vh - 5rem);
    overflow: auto;
  }

  @container document-shell (max-width: 790px) {
    .document-workspace {
      grid-template-columns: minmax(0, 1fr);
    }
    .document-inspector {
      position: static;
      max-height: none;
    }
  }
</style>
