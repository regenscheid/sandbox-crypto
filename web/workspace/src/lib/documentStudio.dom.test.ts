// SPDX-License-Identifier: MIT
/**
 * The document page as a place to write: it lands in the editor on a document's current
 * revision, stays there after a save, follows a newer revision while nothing is unsaved,
 * marks in the text what the comments beside it are on, and stands the Source view in for a
 * document the Rich view cannot read.
 */
import type { MarkdownIt } from 'markdown-it';
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import { revisionOf } from '../editor/revisionTesting';
import DocumentView from '../views/DocumentView.svelte';
import type { CommentThread, DocumentRevision } from './api';
import { documentDrafts } from './drafts';
import { documentParser, parser } from './markdown';
import { places } from './places';
import { followLink } from './placesTesting';
import { reactiveProps } from './reactiveProps.svelte';

const mounted: ReturnType<typeof mount>[] = [];
afterEach(async () => {
  for (const component of mounted.splice(0)) await unmount(component);
  document.body.innerHTML = '';
  // A draft is kept in the page's memory too, which outlives a test's storage.
  documentDrafts.clear('p1:doc-1');
  sessionStorage.clear();
  localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});
async function settle() {
  for (let i = 0; i < 12; i++) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
  }
}
/** Wait for what shows after a part of the app is loaded, or a read comes back. */
async function shown<T>(look: () => T | null | undefined | false): Promise<T> {
  for (let i = 0; i < 300; i++) {
    const found = look();
    if (found) return found;
    await settle();
  }
  throw new Error('not shown in time');
}

const first = '# Notes\n\nThe first claim holds for $x+1$.\n\nLast words.\n';

/** A server of one document: its revisions, the saves made to it and its comment threads. */
function server(threads: (revision: DocumentRevision) => CommentThread[] = () => []) {
  const texts = [first];
  const saves: { base: number; text: string; reason: string }[] = [];
  const read = (number: number): DocumentRevision => {
    const made = revisionOf(texts[number - 1]!, number);
    return {
      ...made,
      document: {
        document_id: 'doc-1',
        project_id: 'p1',
        scope: 'project',
        session_id: null,
        name: 'notes',
        title: 'Notes',
        created_at: '2026-12-01T12:00:00Z',
        created_by: { kind: 'user' },
        created_session: null,
        takes_suggestions: false,
        head: texts.length,
        deleted: false,
      } as DocumentRevision['document'],
      revision: {
        document_id: 'doc-1',
        number,
        created_at: '2026-12-01T12:00:00Z',
        author: { kind: 'user' },
        accepted_by: null,
        session_id: null,
        base: null,
        parent: number > 1 ? number - 1 : null,
        reason: 'Test',
        operations: [],
        sha256: 'test-sha',
        patch_id: null,
        tombstone: false,
        normalized: {},
        warnings: [],
        parser: {},
      } as DocumentRevision['revision'],
      title: 'Notes',
      macro_context: {
        key: 'test-context',
        problems: [],
      } as unknown as DocumentRevision['macro_context'],
    };
  };
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      const path = new URL(url, 'http://test').pathname + new URL(url, 'http://test').search;
      let body: unknown;
      if (path.endsWith('/documents/doc-1/changes') && init?.method === 'POST') {
        const sent = JSON.parse(String(init.body)) as {
          base: number;
          text: string;
          reason: string;
        };
        saves.push({ base: sent.base, text: sent.text, reason: sent.reason });
        texts.push(sent.text);
        body = {
          outcome: 'applied',
          document_id: 'doc-1',
          revision: texts.length,
          base: sent.base,
          applied_to: sent.base,
          rebased: false,
          patch_id: null,
          changes: {},
          normalized: {},
          warnings: [],
          conflicts: [],
          unnamed: [],
          message: null,
          replayed: false,
        };
      } else if (path.includes('/comments')) {
        const number = Number(new URL(url, 'http://test').searchParams.get('revision'));
        body = { threads: threads(read(number)), next_after: null };
      } else if (path.includes('/history')) body = { revisions: [], blocks: [], patches: [] };
      else if (path.endsWith('/documents')) body = { documents: [read(texts.length).document] };
      else if (path.includes('/documents/doc-1')) {
        const asked = new URL(url, 'http://test').searchParams.get('revision');
        body = read(asked === null ? texts.length : Number(asked));
      } else if (path.endsWith('/projects/p1')) body = { sessions: [] };
      else body = {};
      return new Response(JSON.stringify(body));
    }),
  );
  return {
    saves,
    /** Another author's revision, as an agent's patch makes one. */
    revise(text: string) {
      texts.push(text);
      return texts.length;
    },
    head: () => texts.length,
  };
}

async function open(
  props: { revision?: number | null; block?: string | null; observedHead?: number | null } = {},
) {
  const root = document.createElement('div');
  document.body.append(root);
  const given = reactiveProps({
    projectId: 'p1',
    documentId: 'doc-1',
    revision: null as number | null,
    block: null as string | null,
    observedHead: null as number | null,
    ...props,
  });
  mounted.push(mount(DocumentView, { target: root, props: given }));
  await settle();
  return { root, given };
}
it.each([
  ['a paragraph', 'b2', 'P', 'Prose.'],
  ["a list's item, for the paragraph in it", 'b7', 'LI', 'Two.'],
  ["the paragraph in a list's item", 'b12', 'P', 'Four.'],
])('marks %s that a link names', async (_, block, tag, words) => {
  server().revise('# Notes\n\nProse.\n\n- One.\n- Two.\n\n1. Three.\n\n2. Four.\n');
  const { root } = await open({ revision: 2, block });
  const marked = await shown(() => root.querySelector('.focused'));
  expect([marked.tagName, marked.textContent!.trim()]).toEqual([tag, words]);
});
it.each([
  ['a link names, into view', false],
  ['the page was left with, not into view, on coming back', true],
])('brings the block %s', async (_, back) => {
  const scrolled = vi.spyOn(Element.prototype, 'scrollIntoView').mockImplementation(() => {});
  vi.spyOn(places, 'holds').mockReturnValue(back);
  server();
  const { root } = await open({ revision: 1, block: 'b2' });
  await shown(() => root.querySelector('.focused'));
  expect(scrolled).toHaveBeenCalledTimes(back ? 0 : 1);
});
const rich = (root: HTMLElement) =>
  root.querySelector<HTMLElement>('[aria-label="Rich document editor"]');
const button = (root: HTMLElement, name: string) =>
  [...root.querySelectorAll<HTMLButtonElement>('button')].find(
    (item) => item.textContent?.trim() === name,
  );
/** The line above the document that says which revision is shown. */
const meta = (root: HTMLElement) =>
  (root.querySelector('.document-meta')?.textContent ?? '').replace(/\s+/g, ' ');
const draft = (root: HTMLElement) =>
  root.querySelector<HTMLTextAreaElement>('[aria-label="Markdown draft"]')!;
async function type(root: HTMLElement, text: string) {
  button(root, 'Source')!.click();
  await settle();
  draft(root).value = text;
  draft(root).dispatchEvent(new Event('input', { bubbles: true }));
  await settle();
}

it('lands in the editor on the current revision, with the comments beside it', async () => {
  server();
  const { root } = await open();
  const editor = await shown(() => rich(root));
  expect(editor.textContent).toContain('The first claim holds');
  expect(root.querySelector('.document-reading')).toBeNull();
  expect(root.querySelector('[aria-label="Document comments"]')?.hasAttribute('hidden')).toBe(
    false,
  );
  // Nothing is kept of a draft nobody touched.
  expect(documentDrafts.load('p1:doc-1').draft).toBeNull();

  button(root, 'Reading view')!.click();
  await settle();
  expect(root.querySelector('.document-reading')?.textContent).toContain('The first claim holds');
  button(root, 'Edit')!.click();
  await settle();
  expect(root.querySelector('.document-reading')).toBeNull();
  expect(rich(root)).toBe(editor);
});

it('opens on Back in the view the user left it in, and in the editor from a link', async () => {
  server();
  history.replaceState(null, '', '#/projects/p1/documents/doc-1');
  const end = places.follow(() => {});
  const first = await open();
  await shown(() => rich(first.root));
  button(first.root, 'Reading view')!.click();
  await settle();
  const leave = async (hash: string) => {
    followLink(hash);
    await unmount(mounted.pop()!);
    document.body.innerHTML = '';
  };
  await leave('#/projects/p1/ledger');
  history.back();
  const again = await open();
  await shown(() => again.root.querySelector('.document-reading'));
  expect(rich(again.root)).toBeNull();
  await leave('#/projects/p1/documents/doc-1');
  const fresh = await open();
  await shown(() => rich(fresh.root));
  expect(fresh.root.querySelector('.document-reading')).toBeNull();
  end();
});

it('opens an earlier revision, and a block a link names, in the reading view', async () => {
  const documents = server();
  documents.revise('# Notes\n\nSecond text.\n');
  const earlier = await open({ revision: 1 });
  await shown(() => earlier.root.querySelector('.document-reading'));
  expect(rich(earlier.root)).toBeNull();
  expect(button(earlier.root, 'Restore…')).toBeDefined();

  const named = await open({ revision: 2, block: 'b2' });
  await shown(() => named.root.querySelector('.document-reading'));
  expect(rich(named.root)).toBeNull();
});

it('stays in the editor after a save, on the revision the save made', async () => {
  const documents = server();
  const { root } = await open();
  const editor = await shown(() => rich(root));
  const saved = first.replace('Last words.', 'Last words, and more.');
  await type(root, saved);
  button(root, 'Save')!.click();
  await shown(() => meta(root).includes('revision 2'));
  expect(documents.saves).toEqual([{ base: 1, text: saved, reason: 'User edit' }]);
  expect(root.querySelector('.document-reading')).toBeNull();
  expect(draft(root).value).toBe(saved);
  expect(root.textContent).toContain('Based on revision 2.');
  expect(documentDrafts.load('p1:doc-1').draft).toBeNull();
  // The same editor, not another made for the new revision.
  button(root, 'Rich')!.click();
  await settle();
  expect(rich(root)).toBe(editor);
  expect(editor.textContent).toContain('Last words, and more.');
});

it('offers Save and Discard only for unsaved changes, and Discard keeps the editor', async () => {
  const documents = server();
  const { root } = await open();
  await shown(() => rich(root));
  expect(button(root, 'Discard')!.disabled).toBe(true);
  expect(button(root, 'Save')!.disabled).toBe(true);
  await type(root, first.replace('Last words.', 'Words to throw away.'));
  expect(button(root, 'Discard')!.disabled).toBe(false);
  expect(button(root, 'Save')!.disabled).toBe(false);
  button(root, 'Discard')!.click();
  await shown(() => draft(root)?.value === first);
  // Back to the saved text, still in the editor, with nothing left to save or discard.
  expect(root.querySelector('.document-reading')).toBeNull();
  expect(button(root, 'Discard')!.disabled).toBe(true);
  expect(button(root, 'Save')!.disabled).toBe(true);
  expect(documents.saves).toEqual([]);
});

it('edits a formula chosen in the text beside it, and a new equation above the editor', async () => {
  const documents = server();
  const { root } = await open();
  const editor = await shown(() => rich(root));
  button(root, 'Rich')!.click(); // an earlier test may have left another view chosen
  await settle();
  const formula = await shown(() => editor.querySelector<HTMLElement>('span.rich-formula'));
  formula.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
  await settle();
  // The form opens in the Rich view, beside the formula, on its LaTeX.
  const beside = root.querySelector(
    '.rich-editor .equation-popover form[aria-label="Edit the equation"]',
  );
  expect(beside).not.toBeNull();
  const tex = beside!.querySelector<HTMLTextAreaElement>('textarea[aria-label="LaTeX"]')!;
  expect(tex.value).toBe('x+1');
  tex.value = 'x+2';
  tex.dispatchEvent(new Event('input', { bubbles: true }));
  await settle();
  beside!.querySelector<HTMLButtonElement>('button[type="submit"]')!.click();
  await settle();
  expect(root.querySelector('.equation-popover')).toBeNull();
  button(root, 'Source')!.click();
  await settle();
  expect(draft(root).value).toBe(first.replace('$x+1$', '$x+2$'));

  // A new one, from the toolbar, opens above the editor; Escape closes it.
  button(root, 'Rich')!.click();
  await settle();
  button(root, '∑ Equation')!.click();
  await settle();
  const fresh = root.querySelector<HTMLFormElement>('form[aria-label="Insert an equation"]')!;
  expect(fresh.closest('.equation-popover')).toBeNull();
  fresh
    .querySelector('textarea')!
    .dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  await settle();
  expect(root.querySelector('form[aria-label="Insert an equation"]')).toBeNull();
  expect(documents.saves).toEqual([]);
});

it('follows a newer revision while nothing is unsaved, and keeps a draft that is', async () => {
  const documents = server();
  const { root, given } = await open({ observedHead: 1 });
  const editor = await shown(() => rich(root));
  given.observedHead = documents.revise('# Notes\n\nAn agent rewrote this.\n');
  await shown(() => editor.textContent?.includes('An agent rewrote this.'));
  expect(meta(root)).toContain('revision 2');
  expect(rich(root)).toBe(editor);

  await type(root, '# Notes\n\nMy own unsaved words.\n');
  given.observedHead = documents.revise('# Notes\n\nThe agent again.\n');
  await shown(() => root.textContent?.includes('A newer revision is available'));
  expect(draft(root).value).toBe('# Notes\n\nMy own unsaved words.\n');
  expect(meta(root)).toContain('revision 2');
  expect(documentDrafts.load('p1:doc-1').draft?.base).toBe(2);
});

it('marks the text of an open thread, and shows the thread when its text is chosen', async () => {
  server((revision) => {
    const block = revision.blocks.find((item) => (item.source ?? '').includes('first claim'));
    if (!block) return [];
    const own = block.source ?? '';
    const start = Array.from(own.slice(0, own.indexOf('first claim'))).length;
    return [
      {
        thread_id: 'thread-7',
        status: 'open',
        revision: 1,
        view_revision: revision.revision.number,
        created_at: 0,
        opener: { kind: 'user' },
        entries_before: null,
        entries: [
          {
            entry_id: 'entry-1',
            number: 1,
            kind: 'create',
            author: { kind: 'user' },
            body: 'Which claim is this?',
            created_at: 0,
            payload: {},
          },
        ],
        requests: [],
        anchor: {
          sha256: 'a',
          block_sha256: 'b',
          revision: 1,
          block: block.id,
          math: null,
          start,
          end: start + 11,
          kind: 'range',
          quote: 'first claim',
          quote_truncated: false,
          before: '',
          after: '',
        },
        attachment: {
          status: 'current',
          quote: 'first claim',
          current: null,
          start,
          end: start + 11,
        },
      } as unknown as CommentThread,
    ];
  });
  const { root } = await open();
  const editor = await shown(() => rich(root));
  const mark = await shown(() => editor.querySelector<HTMLElement>('[data-thread="thread-7"]'));
  expect(mark.textContent).toBe('first claim');
  const thread = await shown(() => root.querySelector<HTMLElement>('#thread-thread-7'));
  expect(thread.classList.contains('focused')).toBe(false);
  mark.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
  await settle();
  expect(thread.classList.contains('focused')).toBe(true);
  expect(editor.querySelector('[data-thread="thread-7"]')?.className).toContain('active');
  expect(button(thread, 'Show in the text')).toBeDefined();

  // Once the text is edited, the marks, which are places in the saved text, are gone.
  await type(root, first.replace('Last words.', 'Changed.'));
  button(root, 'Rich')!.click();
  await shown(() => editor.textContent?.includes('Changed.'));
  expect(editor.querySelector('[data-thread]')).toBeNull();
});

/**
 * The parser the editor reads a document's dialect with throws on any text holding `fails`.
 * That is a parser of its own (`dialect.ts`), so the renderer's two keep reading as ever:
 * the reading view, the hidden-character banner and this test's server are unaffected, and
 * the only parse left failing is the one the landing view of a current revision makes.
 */
function failTheDialectParse(): void {
  const shared = Object.getPrototypeOf(documentParser) as { parse: MarkdownIt['parse'] };
  const parse = shared.parse;
  vi.spyOn(shared, 'parse').mockImplementation(function (this: MarkdownIt, source, env) {
    if (this !== documentParser && this !== parser && source.includes('fails'))
      throw new RangeError('Invalid <string> length');
    return parse.call(this, source, env);
  });
}

it('stands the Source view in for a document the Rich view cannot read, and says why', async () => {
  failTheDialectParse();
  const unreadable = first.replace('holds', 'fails');
  server().revise(unreadable);
  const { root } = await open();
  const notice = await shown(() => root.querySelector('.rich-notice'));
  expect(notice.textContent).toContain(
    'The Rich view could not open: this document could not be read ' +
      '(RangeError: Invalid <string> length)',
  );
  // The draft is the whole document, to write on in Source, and the page shows as ever.
  expect(draft(root).value).toBe(unreadable);
  expect(button(root, 'Source')!.getAttribute('aria-pressed')).toBe('true');
  expect(rich(root)).toBeNull();
  expect(meta(root)).toContain('revision 2');
  expect(button(root, 'Save')).toBeDefined();
});

it('stands the Source view in when a draft being written stops being readable', async () => {
  failTheDialectParse();
  const unreadable = first.replace('holds', 'fails');
  server();
  const { root } = await open();
  await shown(() => rich(root));
  await type(root, unreadable);
  button(root, 'Rich')!.click();
  const notice = await shown(() => root.querySelector('.rich-notice'));
  expect(notice.textContent).toContain(
    'The Rich view could not show this draft: this document could not be read ' +
      '(RangeError: Invalid <string> length)',
  );
  // The Rich view never takes a draft it has no reading of: a formula shown there as plain
  // text would be saved as plain text.
  expect(button(root, 'Source')!.getAttribute('aria-pressed')).toBe('true');
  expect(root.querySelector('.rich-pane')?.hasAttribute('hidden')).toBe(true);
  expect(draft(root).value).toBe(unreadable);
});
