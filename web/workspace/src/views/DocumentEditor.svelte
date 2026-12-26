<!-- SPDX-License-Identifier: MIT -->
<!--
  Editing a document, the whole source or one block: as a document to write on (the Rich
  view, editor/richEditor.ts), as its Markdown (Source), or as both side by side (Split),
  with the reason and Save in a bar above. The draft is the
  Markdown in every view: the Rich view writes each edit into it, and shows it again when
  it changes elsewhere. It also asks the user to confirm a move into the project or a
  restore, with the exact text either adopts. It stays mounted while hidden, so a draft
  outlives switching back to reading.
-->
<script lang="ts" module>
  /** The equation form's width beside a formula, in CSS pixels. */
  const EQUATION_WIDTH = 560;
  /** What the page asks the editor for: an edit, a move into the project, or a restore. */
  export type EditRequest =
    | { kind: 'source' }
    | { kind: 'block'; block: string }
    | { kind: 'promote' }
    | { kind: 'revert' };
</script>

<script lang="ts">
  import { mount, onDestroy, unmount, untrack } from 'svelte';
  import {
    placeRevision,
    selectionAnchor,
    threadMark,
    type CommentMark,
  } from '../editor/commentMarks';
  import type { RichEditor } from '../editor/richEditor';
  import { api, type CommentThread, type DocumentRevision, type DocumentChange } from '../lib/api';
  import { describeAuthor } from '../lib/authors';
  import {
    documentAction,
    draftChange,
    resolveAgainst,
    saved,
    startDraft,
  } from '../lib/documentEdit';
  import type { ReaderAnchor } from '../lib/documentSelection';
  import type { CommentPlace } from '../lib/portal';
  import { documentDrafts } from '../lib/drafts';
  import { chartOf, chartPaths, imagePin } from '../lib/figureRefs';
  import { macroSet } from '../lib/macros';
  import Markdown from '../lib/Markdown.svelte';
  import { guardedWrite } from '../lib/mutation';
  import {
    EDITOR_MODES,
    equationRefusal,
    equationSource,
    formatSource,
    keepMode,
    readMode,
    richRefusal,
    type EditorMode,
    type FormatName,
  } from '../lib/richDraft';
  import { documentHref } from '../lib/router';
  import { visible } from '../lib/text';
  import ConfirmText from './ConfirmText.svelte';
  import ErrorMessage from './ErrorMessage.svelte';
  import FigureChart from './FigureChart.svelte';
  import FigureRef from './FigureRef.svelte';
  import HiddenBanner from './HiddenBanner.svelte';
  let {
    projectId,
    found,
    refreshed,
    request = null,
    consumeRequest = () => {},
    close = () => {},
    auto = false,
    adopted = () => {},
    dirty = $bindable(false),
    comment = null,
    threads = [],
    activeThread = null,
    shownThread = null,
    onthread = () => {},
  }: {
    projectId: string;
    found: DocumentRevision;
    refreshed: () => void;
    request?: EditRequest | null;
    consumeRequest?: () => void;
    /** Back to reading: after a cancelled confirmation, or a discard that was asked for. */
    close?: () => void;
    /** Open on the whole document whenever no draft is open: the page lands here. */
    auto?: boolean;
    /** The revision a save made, read again: the page may show it without reading it. */
    adopted?: (fresh: DocumentRevision) => void;
    /** Whether the draft differs from the revision it was made from. */
    dirty?: boolean;
    /** Make a comment on an anchor; `ask` addresses it to the document's agent, and
     * `place` is where its form is drawn, beside the selected text. */
    comment?: ((anchor: ReaderAnchor, ask: boolean, place: CommentPlace | null) => void) | null;
    /** The comment threads on the revision shown, to mark their text in the Rich view. */
    threads?: readonly CommentThread[];
    /** The thread being read, marked more strongly. */
    activeThread?: string | null;
    /** A thread to bring into view in the Rich view, each time it is asked for. */
    shownThread?: { id: string; asked: number } | null;
    /** The user chose marked text in the Rich view. */
    onthread?: (id: string) => void;
  } = $props();
  const id = $derived(found.document.document_id);
  const scope = $derived(`${projectId}:${id}`);
  const initial = untrack(() => found);
  const restored = untrack(
    () => documentDrafts.load(`${projectId}:${initial.document.document_id}`).draft,
  );
  let open = $state(restored !== null);
  let base = $state(restored?.base ?? initial.revision.number);
  let text = $state(restored?.text ?? initial.text);
  let reason = $state(restored?.reason ?? '');
  let block = $state<string | null>(restored?.block ?? null);
  let retained = $state(restored?.retained ?? '');
  /** The text of the revision the draft was made from, when this page has read it. */
  let baseText = $state<string | null>(
    restored === null || restored.base === initial.revision.number ? initial.text : null,
  );
  /** The revision a save here made, until the page shows it too. */
  let adoptedRevision = $state.raw<DocumentRevision | null>(null);
  /** Nothing changed yet: the draft is its revision's text, to follow that revision. */
  const pristine = $derived(
    open && block === null && retained === '' && baseText !== null && text === baseText,
  );
  $effect(() => {
    dirty = open && !pristine;
  });
  /** On a page that lands in the editor, a draft nobody touched has nothing to save or
   * discard: Discard there only throws away unsaved changes, the editor staying open. */
  const untouched = $derived(auto && pristine);
  /** The revision the draft is the text of, with its block map: comments anchor in it. */
  const anchored = $derived.by(() => {
    if (!pristine) return null;
    if (found.revision.number === base && found.text === text) return found;
    return adoptedRevision?.revision.number === base && adoptedRevision.text === text
      ? adoptedRevision
      : null;
  });
  const placement = $derived(anchored ? placeRevision(anchored) : null);
  /** Where the toolbar for selected text shows, in the Rich view; null hides it. */
  let selectionAt = $state<{ top: number; left: number } | null>(null);
  /** The view of the draft: to write on, its Markdown, both, or as it will read. */
  let mode = $state<EditorMode>(readMode());
  /** The Rich view, once its code has loaded and it stands on the draft. */
  let rich = $state.raw<RichEditor | null>(null);
  let richHost: HTMLDivElement | undefined = $state();
  /** The text the Rich view holds; another draft text is shown there again. */
  let shownInRich: string | null = null;
  let opening = false;
  /** Why the Rich view is not shown, or what it last refused. */
  let richNotice = $state('');
  /** The draft's formulas that the Rich view does not show as the document will. */
  let differing = $state(0);
  /** Which of Split's two sides the toolbar writes to: the one used last. */
  let side = $state<'rich' | 'source'>('rich');
  /** The equation form, open on a formula or a new one. */
  let equation = $state<{ tex: string; display: boolean; fresh: boolean } | null>(null);
  /** Where the form opens beside the formula chosen in the Rich view, in the view's own
   * coordinates; null for a new equation, whose form opens above the editor. */
  let equationAt = $state<{ top: number; left: number } | null>(null);
  let equationField = $state<HTMLTextAreaElement | null>(null);
  const refusal = $derived(open ? richRefusal(text) : null);
  /** The view shown: Source stands in where the Rich view cannot take the draft. */
  const view = $derived<EditorMode>(
    refusal !== null && (mode === 'rich' || mode === 'split') ? 'source' : mode,
  );
  const showsRich = $derived(view === 'rich' || view === 'split');
  const showsSource = $derived(view === 'source' || view === 'split');
  /** Where the toolbar writes. */
  const target = $derived<'rich' | 'source' | null>(
    view === 'rich' ? 'rich' : view === 'source' ? 'source' : view === 'split' ? side : null,
  );
  let busy = $state(false);
  let error = $state<unknown>(null);
  let result = $state<DocumentChange | null>(null);
  let current = $state<DocumentRevision | null>(null);
  let persisted = $state(true);
  let projectName = $state(initial.document.name);
  let field: HTMLTextAreaElement | undefined = $state();
  let section: HTMLElement | undefined = $state();
  /** The move or restore the user is asked to confirm, with the text it adopts shown. */
  let confirming = $state<{ action: 'promote' | 'revert'; before: string | null } | null>(null);
  const editable = $derived(
    !found.revision.tombstone && found.matched && found.revision.number === found.document.head,
  );
  const macros = $derived(
    macroSet(found.macros ?? {}, `${projectId}:${found.macro_context?.key ?? 'legacy-document'}`),
  );
  const editedBlock = $derived(found.blocks.find((item) => item.id === block) ?? null);
  $effect(() => {
    const asked = request;
    if (!asked) return;
    untrack(() => {
      consumeRequest();
      if (asked.kind === 'promote' || asked.kind === 'revert') void ask(asked.kind);
      // A draft in progress is kept: the request shows it instead of starting another.
      else if ((!open || pristine) && editable) begin(asked.kind === 'block' ? asked.block : null);
    });
  });
  async function ask(action: 'promote' | 'revert') {
    error = null;
    if (action === 'promote') {
      confirming = { action, before: null };
      return;
    }
    try {
      // Restoring replaces the current text: show the differences from it.
      const before = (await api.document(projectId, id)).text;
      // Not if the editor opened while the current text was read.
      if (!open) confirming = { action, before };
    } catch (caught) {
      error = caught;
    }
  }
  $effect(() => {
    if (!open) return;
    // An untouched draft is kept nowhere: it is the document, and follows it.
    if (pristine) {
      documentDrafts.clear(scope);
      persisted = true;
    } else persisted = documentDrafts.save(scope, { base, text, reason, block, retained });
  });
  // The page lands in the editor: the whole document opens when no draft is open.
  $effect(() => {
    if (!auto || open || confirming !== null || busy || !editable) return;
    untrack(() => begin(null, false));
  });
  // An untouched draft follows the document: a newer revision is shown as it comes.
  $effect(() => {
    const next = found;
    untrack(() => {
      if (!open || next.revision.number === base) return;
      if (pristine && next.revision.number === next.document.head) begin(null, false);
    });
  });

  // The Rich view opens when first shown: its code is a part of the app loaded then.
  $effect(() => {
    const host = richHost;
    if (!open || !showsRich || !host || rich !== null || opening) return;
    opening = true;
    const first = untrack(() => text);
    void import('../editor/richEditor')
      .then(({ createRichEditor }) =>
        createRichEditor(host, first, {
          onChange(value) {
            shownInRich = value;
            text = value;
          },
          onError(message) {
            richNotice = message;
          },
          onSelect() {
            side = 'rich';
            placeSelectionTools();
          },
          onEquation: editEquation,
          macros: () => macros,
          onThread: (thread) => onthread(thread),
          figure(path, nth, alt) {
            // A block's draft counts its images from its own start, not the document's.
            const pin = block === null ? imagePin(found.pins ?? [], path, nth) : null;
            if (!pin) return null;
            return (place) => {
              const shown = mount(FigureRef, { target: place, props: { projectId, pin, alt } });
              return () => void unmount(shown);
            };
          },
          chart(source, earlier) {
            if (block !== null || chartPaths(source).length === 0) return null;
            const chart = chartOf(found.pins ?? [], source, earlier);
            return (place) => {
              const shown = mount(FigureChart, { target: place, props: { projectId, chart } });
              return () => void unmount(shown);
            };
          },
        }),
      )
      .then((made) => {
        // The draft ended, or another began, while the view was opening.
        if (!open || richHost !== host) {
          void made.destroy();
          return;
        }
        shownInRich = first;
        rich = made;
        richNotice = '';
      })
      .catch((caught: unknown) => {
        richNotice = `The Rich view could not open: ${caught instanceof Error ? caught.message : String(caught)}`;
        mode = 'source';
      })
      .finally(() => {
        opening = false;
      });
  });
  // A draft changed elsewhere, as in the Source view or by a conflict's resolution, is
  // shown again in the Rich view: at once when it alone is shown, and after a pause in
  // typing beside it.
  $effect(() => {
    const editor = rich;
    const next = text;
    if (!editor || !showsRich || next === shownInRich) return;
    const show = () => {
      try {
        editor.setSource(next);
        shownInRich = next;
        richNotice = '';
      } catch (caught) {
        richNotice = `The Rich view could not show this draft: ${caught instanceof Error ? caught.message : String(caught)}`;
        mode = 'source';
      }
    };
    if (untrack(() => view) !== 'split') {
      show();
      return;
    }
    const timer = setTimeout(show, 150);
    return () => clearTimeout(timer);
  });
  $effect(() => {
    rich?.setEditable(!busy);
  });
  // How far the Rich view's formulas are the document's, once typing has rested.
  $effect(() => {
    const editor = rich;
    void text;
    if (!editor || !showsRich) return;
    const timer = setTimeout(() => {
      if (shownInRich === untrack(() => text)) differing = editor.fidelity().differing;
    }, 1000);
    return () => clearTimeout(timer);
  });
  // The text of comment threads is marked while the draft is the revision they are on.
  const marks = $derived.by((): CommentMark[] => {
    const place = placement;
    if (!place) return [];
    return threads.flatMap((thread) => threadMark(place, thread) ?? []);
  });
  $effect(() => {
    const editor = rich;
    const list = marks;
    const active = activeThread;
    void text;
    if (!editor || !showsRich) return;
    // After the draft is shown there: the marks are places in that text.
    queueMicrotask(() => {
      if (shownInRich === untrack(() => text)) editor.setMarks(list, active);
    });
  });
  $effect(() => {
    const asked = shownThread;
    const editor = rich;
    if (!asked || !editor) return;
    const mark = untrack(() => marks).find((item) => item.id === asked.id);
    if (mark) editor.selectRange(mark.start, mark.end, true);
  });
  /** Show the tools for selected text beside it, when a comment can be made on it. */
  function placeSelectionTools() {
    const pane = richHost;
    const selection = window.getSelection();
    if (!comment || !pane || !selection || selection.isCollapsed || selection.rangeCount === 0) {
      selectionAt = null;
      return;
    }
    const range = selection.getRangeAt(0);
    if (!pane.contains(range.commonAncestorContainer)) {
      selectionAt = null;
      return;
    }
    const box = range.getBoundingClientRect();
    const frame = pane.getBoundingClientRect();
    selectionAt = {
      top: box.bottom - frame.top + pane.scrollTop + 6,
      left: Math.max(4, Math.min(box.left - frame.left, frame.width - 250)),
    };
  }
  /** A comment on the selected text: on a saved revision, so the draft is saved first. */
  async function commentOn(ask: boolean) {
    const editor = rich;
    if (!editor || !comment) return;
    // The form is drawn where the selection's tools were: just under the selected text.
    const at = selectionAt;
    const host = richHost;
    selectionAt = null;
    if (!pristine) {
      await save();
      if (!pristine) return;
    }
    const range = editor.selection();
    const place = placement;
    const anchor = range && place ? selectionAnchor(place, range) : null;
    if (!anchor) {
      richNotice = 'Select text within one block to comment on it.';
      return;
    }
    // The form is wider than the tools: it is kept within the view's width.
    const left = at && host ? Math.max(4, Math.min(at.left, host.clientWidth - 420)) : 0;
    comment(anchor, ask, at && host ? { host, top: at.top, left } : null);
  }
  // A draft that ends takes its Rich view with it; the next one opens its own.
  $effect(() => {
    if (open) return;
    closeRich();
  });
  onDestroy(closeRich);
  function closeRich() {
    const editor = untrack(() => rich);
    rich = null;
    shownInRich = null;
    differing = 0;
    equation = null;
    void editor?.destroy();
  }
  function choose(next: EditorMode) {
    // What was typed in the Rich view is checked before another view shows the draft.
    rich?.flush();
    mode = next;
    keepMode(next);
    equation = null;
    if (next === 'source') queueMicrotask(() => field?.focus());
    else if (next === 'rich') queueMicrotask(() => rich?.focus());
  }
  /** The Source view's text box, as the toolbar's functions take it. */
  function edited() {
    const start = field?.selectionStart ?? text.length;
    return { value: text, start, end: field?.selectionEnd ?? start };
  }
  function write(next: { value: string; start: number; end: number }) {
    text = next.value;
    queueMicrotask(() => {
      field?.focus();
      field?.setSelectionRange(next.start, next.end);
    });
  }
  function format(name: FormatName) {
    richNotice = '';
    if (target === 'rich') rich?.format(name);
    else if (target === 'source') write(formatSource(edited(), name));
  }
  /** The formula the open form edits, by its place in the Rich view; null for the
   * selection's, or a new one. */
  let equationPlace: number | null = null;
  function editEquation(at?: number) {
    const found = target === 'rich' ? (rich?.equation(at) ?? null) : null;
    equationPlace = found && at !== undefined ? at : null;
    const selected =
      target === 'source' && field ? text.slice(field.selectionStart, field.selectionEnd) : '';
    equation = found
      ? { tex: found.value, display: found.display, fresh: false }
      : { tex: selected, display: false, fresh: true };
    // A formula chosen in the text is edited beside it, not at the top of the page.
    const box = found ? (rich?.equationBox(at) ?? null) : null;
    const pane = richHost;
    if (box && pane) {
      const frame = pane.getBoundingClientRect();
      equationAt = {
        top: box.bottom - frame.top + pane.scrollTop + 6,
        left: Math.max(4, Math.min(box.left - frame.left, frame.width - EQUATION_WIDTH - 4)),
      };
    } else equationAt = null;
    queueMicrotask(() => equationField?.focus());
  }
  function escapeEquation(event: KeyboardEvent) {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    closeEquation();
  }
  function closeEquation() {
    const beside = equationAt !== null;
    equation = null;
    equationAt = null;
    equationPlace = null;
    if (beside) rich?.focus();
  }
  const equationProblem = $derived(equation ? equationRefusal(equation.tex) : null);
  function applyEquation() {
    if (!equation || equationProblem !== null) return;
    const { tex, display } = equation;
    equation = null;
    equationAt = null;
    const place = equationPlace ?? undefined;
    equationPlace = null;
    if (target === 'rich') rich?.insertEquation(tex, display, place);
    else if (target === 'source') write(equationSource(edited(), tex, display));
  }
  function begin(selectedBlock: string | null, focus = true) {
    // The whole new draft: an earlier resolution's retained text does not carry over.
    ({ base, text, reason, block, retained } = startDraft(found, selectedBlock, ''));
    baseText = found.text;
    current = null;
    result = null;
    error = null;
    // Editing replaces a move or restore the user was asked to confirm.
    confirming = null;
    open = true;
    if (focus && view === 'source') queueMicrotask(() => field?.focus());
  }
  async function save() {
    // What was typed in the Rich view is checked against the Markdown before it is sent.
    rich?.flush();
    busy = true;
    error = null;
    try {
      const body = draftChange({
        base,
        text,
        reason: reason.trim() || 'User edit',
        block,
        retained,
      });
      result = await guardedWrite('document', scope, body, (change) =>
        api.changeDocument(projectId, id, change),
      );
      if (saved(result)) {
        documentDrafts.clear(scope);
        result = null;
        current = null;
        // The editor stays, on the revision now current: its text is what the server
        // kept, which may write a formula's delimiters otherwise than the draft did.
        const fresh = await api.document(projectId, id);
        adoptedRevision = fresh;
        ({ base, text, reason, block, retained } = startDraft(fresh, null, ''));
        baseText = fresh.text;
        adopted(fresh);
        refreshed();
      } else current = await api.document(projectId, id);
    } catch (caught) {
      error = caught;
    } finally {
      busy = false;
    }
  }
  async function resolve() {
    error = null;
    if (!current) {
      try {
        current = await api.document(projectId, id);
      } catch (caught) {
        error = caught;
        return;
      }
    }
    ({ base, text, block, retained } = resolveAgainst(
      { base, text, reason, block, retained },
      current,
    ));
    baseText = current.text;
    result = null;
  }
  async function action(action: 'promote' | 'revert') {
    busy = true;
    error = null;
    try {
      const body = documentAction(found, action, projectName);
      await guardedWrite('document', scope, body, (change) =>
        api.changeDocument(projectId, id, change),
      );
      confirming = null;
      location.hash = documentHref(projectId, id);
      refreshed();
      close();
    } catch (caught) {
      error = caught;
    } finally {
      busy = false;
    }
  }
  function discard() {
    documentDrafts.clear(scope);
    open = false;
    result = null;
    current = null;
    retained = '';
    // Where the page lands in the editor, the document opens again as it is saved.
    if (!auto) close();
  }
  function wholeSource() {
    if (text !== (editedBlock?.source ?? '') && !confirm('Discard the changes to this block?'))
      return;
    begin(null);
  }
</script>

<svelte:window
  onbeforeunload={(event) => {
    if (open && !persisted) event.preventDefault();
  }}
  onkeydown={(event) => {
    // Save from the keyboard, while the editor has the focus.
    if (!open || busy || !(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== 's')
      return;
    if (!section?.contains(document.activeElement)) return;
    event.preventDefault();
    void save();
  }}
/>
<section class="editor" aria-label="Edit the document" bind:this={section}>
  {#if open}
    <div class="editor-head">
      <div class="editor-title">
        <strong>
          {block === null
            ? 'Editing the whole document'
            : `Editing ${editedBlock ? `a ${editedBlock.kind}` : `block ${block}`}`}
        </strong>
        <span class="muted">
          Based on revision {base}. The draft stays in this browser until you save or discard it.
        </span>
      </div>
      {#if block !== null}<button type="button" class="link-button" onclick={wholeSource}>
          Edit the whole document instead
        </button>{/if}
      <label class="reason">
        <span class="sr-only">Reason</span><input
          bind:value={reason}
          disabled={busy}
          maxlength="1000"
          placeholder="What changed? (optional)"
        />
      </label>
      <button
        type="button"
        disabled={busy || untouched}
        title={untouched ? 'Nothing to discard: no unsaved changes' : 'Throw away unsaved changes'}
        onclick={discard}
      >
        Discard
      </button>
      <button
        type="button"
        class="primary-button"
        disabled={busy || untouched}
        title={untouched ? 'Nothing to save: no unsaved changes' : undefined}
        onclick={save}
      >
        {busy ? 'Saving…' : 'Save'}
      </button>
    </div>
    {#if !persisted}<p role="alert">
        Browser storage is unavailable. Keep this tab open or copy your draft before closing it.
      </p>{/if}
    <div class="format-bar">
      <div class="segmented" role="group" aria-label="Editor view">
        {#each EDITOR_MODES as item (item)}
          <button
            type="button"
            aria-pressed={view === item}
            disabled={refusal !== null && (item === 'rich' || item === 'split')}
            onclick={() => choose(item)}
          >
            {item.charAt(0).toUpperCase()}{item.slice(1)}
          </button>
        {/each}
      </div>
      <div class="formats" role="toolbar" aria-label="Formatting">
        {#each [['bold', 'B', 'Bold'], ['italic', 'I', 'Italic'], ['code', '</>', 'Code'], ['heading', 'H', 'Heading'], ['paragraph', '¶', 'Plain paragraph'], ['bullets', '• List', 'Bulleted list'], ['numbers', '1. List', 'Numbered list'], ['quote', '❝', 'Quote']] as const as [name, label, title] (name)}
          <button
            type="button"
            class="format format-{name}"
            aria-label={title}
            {title}
            disabled={busy || (target === 'rich' && rich === null)}
            onmousedown={(event) => event.preventDefault()}
            onclick={() => format(name)}
          >
            {label}
          </button>
        {/each}
        <button
          type="button"
          class="format"
          aria-expanded={equation !== null}
          disabled={busy || (target === 'rich' && rich === null)}
          onmousedown={(event) => event.preventDefault()}
          onclick={() => (equation ? closeEquation() : editEquation())}
        >
          ∑ Equation
        </button>
      </div>
      {#if view === 'split'}<span class="muted format-target">
          Formats the {side === 'rich' ? 'document' : 'Markdown'} side
        </span>{/if}
    </div>
    {#if equation && !equationAt}{@render equationForm(equation)}{/if}
    {#if refusal !== null && (mode === 'rich' || mode === 'split')}<p role="status" class="muted">
        {refusal} It is edited as Markdown.
      </p>{/if}
    {#if richNotice}<p role="alert" class="rich-notice">
        {richNotice}
        <button type="button" class="link-button" onclick={() => (richNotice = '')}>Dismiss</button>
      </p>{/if}
    {#if differing > 0 && showsRich}<p role="status" class="rich-notice">
        The Rich view shows {differing}
        {differing === 1 ? 'formula' : 'formulas'} of this draft differently from the document: where
        one is laid out in a way only the document's own parser reads. Edit {differing === 1
          ? 'it'
          : 'them'} in Source; the reading view shows the saved document as it reads.
      </p>{/if}
    {#snippet equationForm(shown: { tex: string; display: boolean; fresh: boolean })}
      <form
        class="equation-form"
        aria-label={shown.fresh ? 'Insert an equation' : 'Edit the equation'}
        onsubmit={(event) => {
          event.preventDefault();
          applyEquation();
        }}
      >
        <label class="equation-tex">
          <span class="pane-label">LaTeX</span><textarea
            aria-label="LaTeX"
            rows="3"
            spellcheck="false"
            bind:this={equationField}
            onkeydown={escapeEquation}
            bind:value={shown.tex}></textarea>
        </label>
        <div class="equation-side">
          <label>
            <span class="pane-label">Layout</span><select
              aria-label="Equation layout"
              bind:value={shown.display}
              onkeydown={escapeEquation}
            >
              <option value={false}>Inline</option>
              <option value={true}>Display</option>
            </select>
          </label>
          <div class="equation-actions">
            <button type="button" onclick={closeEquation}>Cancel</button>
            <button type="submit" class="primary-button" disabled={equationProblem !== null}>
              {shown.fresh ? 'Insert' : 'Apply'}
            </button>
          </div>
        </div>
        <div class="equation-preview document" aria-label="Equation preview">
          {#if equationProblem === null}<Markdown
              source={shown.display ? `$$\n${shown.tex.trim()}\n$$` : `$${shown.tex.trim()}$`}
              {macros}
            />{:else}<span class="muted">{equationProblem}</span>{/if}
        </div>
      </form>
    {/snippet}
    <div class="edit-panes view-{view}">
      <div class="rich-pane" hidden={!showsRich}>
        {#if view === 'split'}<span class="pane-label">Document</span>{/if}
        <div class="rich-editor" bind:this={richHost}>
          {#if rich === null}<p class="muted rich-loading">Opening the Rich view…</p>{/if}
          {#if equation && equationAt}<div
              class="equation-popover"
              style:top={`${equationAt.top}px`}
              style:left={`${equationAt.left}px`}
              style:width={`min(${EQUATION_WIDTH}px, calc(100% - 8px))`}
            >
              {@render equationForm(equation)}
            </div>{/if}
          {#if selectionAt && comment}
            <div
              class="selection-tools"
              role="toolbar"
              aria-label="Selected text"
              style:top={`${selectionAt.top}px`}
              style:left={`${selectionAt.left}px`}
            >
              <button
                type="button"
                class="primary"
                disabled={busy}
                onmousedown={(event) => event.preventDefault()}
                onclick={() => void commentOn(false)}
              >
                {pristine ? 'Comment' : 'Save and comment'}
              </button><button
                type="button"
                disabled={busy}
                onmousedown={(event) => event.preventDefault()}
                onclick={() => void commentOn(true)}
              >
                Ask the agent
              </button>
            </div>
          {/if}
        </div>
      </div>
      <label class="write-pane" hidden={!showsSource}>
        <span class="pane-label">Markdown</span><textarea
          aria-label="Markdown draft"
          bind:this={field}
          bind:value={text}
          disabled={busy}
          rows={block === null ? 24 : 10}
          spellcheck="false"
          onfocus={() => (side = 'source')}></textarea>
      </label>
    </div>
    <HiddenBanner {text} />
    {#if result}
      <div class="conflict" role="alert">
        <p>{result.message || result.outcome} Your draft is still above.</p>
        {#each result.conflicts as conflict, index (index)}
          <h3>Current {conflict.block ?? conflict.math}</h3>
          <pre>{visible(conflict.now ?? 'Removed')}</pre>
          {#each conflict.changed_by ?? [] as change (change.revision)}<p>
              Revision {change.revision} by {describeAuthor(change.author)}
            </p>{/each}
        {/each}
        {#if current}<details>
            <summary>Current revision {current.revision.number}</summary>
            <pre>{visible(current.text)}</pre>
          </details>{/if}
        <button disabled={busy} onclick={resolve}>
          {block === null
            ? 'Start resolution from current revision'
            : 'Use current revision as base for this block'}
        </button>
      </div>
    {/if}
    {#if retained}<details open>
        <summary>Retained draft before resolution — copy the changes you want</summary><textarea
          aria-label="Retained draft"
          readonly
          value={retained}
          rows="10"></textarea><HiddenBanner text={retained} />
      </details>{/if}
  {:else if confirming}
    {#if confirming.action === 'promote'}
      <label class="project-name">
        Name in the project <input bind:value={projectName} maxlength="64" />
      </label>
    {:else}
      <p>
        Restoring this revision appends its text and original block IDs after revision {found
          .document.head}.
      </p>
    {/if}
    <ConfirmText
      title={confirming.action === 'promote'
        ? 'Move this document into the project'
        : `Restore revision ${found.revision.number}`}
      text={found.text}
      before={confirming.before}
      label={confirming.action === 'promote'
        ? 'The text the project document will hold, exactly'
        : `The text revision ${found.revision.number} restores, exactly`}
      confirm={confirming.action === 'promote' ? 'Move to project' : 'Restore this revision'}
      {busy}
      onconfirm={() => void action(confirming!.action)}
      oncancel={() => {
        confirming = null;
        close();
      }}
    />
  {:else if !editable}
    <p class="muted">This revision cannot be edited: only the latest revision can.</p>
  {/if}
  {#if error}<ErrorMessage {error} />{/if}
</section>

<style>
  .editor {
    margin: 0;
    container-type: inline-size;
  }
  .editor-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px 16px;
    margin: 4px 0 12px;
  }
  .editor-title {
    flex: 1 1 280px;
    display: flex;
    flex-direction: column;
    gap: 2px;
    min-width: 0;
  }
  .editor-title .muted {
    font-size: 12px;
  }
  .format-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 10px;
    margin: 0 0 10px;
    padding: 4px;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--panel);
  }
  .format-bar .segmented {
    flex: 0 0 auto;
    background: var(--subtle);
  }
  .formats {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 2px;
    padding-left: 10px;
    border-left: 1px solid var(--border);
  }
  .format {
    min-height: 28px;
    padding: 0 9px;
    border: 0;
    border-radius: 6px;
    background: transparent;
    color: var(--body-text);
    font-size: 13px;
  }
  .format-bold {
    font-weight: 700;
  }
  .format-italic {
    font-style: italic;
    font-family: Georgia, 'Times New Roman', serif;
  }
  .format-code {
    font-family: ui-monospace, Menlo, monospace;
    font-size: 12px;
  }
  .format[aria-expanded='true'] {
    background: var(--accent-soft);
    color: var(--text);
  }
  .format-target {
    margin-left: auto;
    padding-right: 8px;
    font-size: 12px;
  }
  .equation-form {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    gap: 10px 14px;
    margin: 0 0 10px;
    padding: 12px;
    border: 1px solid var(--accent-line);
    border-radius: 10px;
    background: var(--accent-soft);
  }
  .equation-popover {
    position: absolute;
    z-index: 7;
    border-radius: 10px;
    box-shadow: 0 6px 18px rgb(23 52 72 / 22%);
  }
  .equation-popover .equation-form {
    margin: 0;
  }
  .equation-form textarea {
    min-height: 0;
    resize: vertical;
  }
  .equation-side {
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    gap: 8px;
  }
  .equation-actions {
    display: flex;
    gap: 6px;
  }
  .equation-preview {
    grid-column: 1 / -1;
    min-height: 2rem;
    margin: 0;
    padding: 8px 12px;
    border-radius: 8px;
    background: var(--surface);
    overflow-x: auto;
  }
  .rich-notice {
    margin: 0 0 10px;
    padding: 8px 12px;
    border: 1px solid var(--warn-line);
    border-radius: 10px;
    background: var(--warn-soft);
    color: var(--warn-text);
    font-size: 13px;
  }
  .edit-panes {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 16px;
    align-items: stretch;
  }
  .edit-panes.view-split {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  }
  .rich-pane {
    display: flex;
    flex-direction: column;
    min-width: 0;
  }
  .selection-tools {
    position: absolute;
    z-index: 6;
    display: flex;
    gap: 2px;
    padding: 4px;
    border-radius: 8px;
    background: var(--primary);
    box-shadow: 0 4px 12px rgb(23 52 72 / 25%);
  }
  .selection-tools button {
    min-height: 28px;
    padding: 0 10px;
    border: 0;
    border-radius: 6px;
    background: transparent;
    color: var(--on-primary);
    font-size: 13px;
    white-space: nowrap;
  }
  .selection-tools button:hover:not(:disabled) {
    background: rgb(255 255 255 / 15%);
  }
  .selection-tools button.primary {
    background: var(--accent);
  }
  .rich-editor {
    position: relative;
    flex: 1 1 auto;
    min-height: 24rem;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--surface);
  }
  .view-split .rich-editor {
    max-height: 75vh;
    overflow: auto;
  }
  .rich-loading {
    padding: 1.75rem clamp(1rem, 4vw, 3rem);
  }
  .pane-label {
    display: block;
    font-size: 12px;
    font-weight: 600;
    color: var(--muted);
    margin-bottom: 6px;
  }
  .write-pane {
    display: flex;
    flex-direction: column;
    min-width: 0;
  }
  textarea {
    display: block;
    width: 100%;
    flex: 1 1 auto;
    min-height: 24rem;
    box-sizing: border-box;
    padding: 12px 14px;
    border: 1px solid var(--border);
    border-radius: 10px;
    font-family: ui-monospace, Menlo, monospace;
    font-size: 13px;
    line-height: 1.6;
    resize: vertical;
  }
  .reason {
    flex: 1 1 220px;
    max-width: 26rem;
  }
  .reason input {
    width: 100%;
    box-sizing: border-box;
  }
  .conflict {
    margin-top: 12px;
    padding: 10px 12px;
    border: 1px solid var(--border);
    border-radius: 10px;
  }
  .project-name {
    display: block;
    margin: 0 0 12px;
  }
  .project-name input {
    margin-left: 8px;
    max-width: 100%;
  }
  pre {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  @container (max-width: 760px) {
    .edit-panes.view-split {
      grid-template-columns: minmax(0, 1fr);
    }
    .view-split .rich-editor {
      max-height: 45vh;
    }
    .view-split textarea {
      min-height: 14rem;
    }
    .equation-form {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>
