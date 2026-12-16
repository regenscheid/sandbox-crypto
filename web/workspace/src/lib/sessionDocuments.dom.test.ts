// SPDX-License-Identifier: MIT
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import SessionDocuments from '../views/SessionDocuments.svelte';
import { browserState } from './browserState';
import type { DocumentInfo, DocumentRevision } from './api';
import { documentDrafts } from './drafts';
const mounted: ReturnType<typeof mount>[] = [];
afterEach(async () => {
  for (const component of mounted.splice(0)) await unmount(component);
  document.body.innerHTML = '';
  sessionStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});
async function settle() {
  for (let i = 0; i < 12; i++) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
  }
}
const info = (
  id: string,
  title: string,
  scope: 'project' | 'session',
  session = 's1',
  deleted = false,
): DocumentInfo => ({
  document_id: id,
  project_id: 'p1',
  scope,
  session_id: scope === 'project' ? null : session,
  name: `${id}.md`,
  title,
  created_at: '2026-10-17T12:00:00Z',
  created_by: { kind: 'user' },
  created_session: session,
  takes_suggestions: true,
  head: 1,
  deleted,
});
const docs = [
  info('doc-a', 'Trail notebook', 'session'),
  info('doc-b', 'Literature notes', 'project'),
  info('doc-c', 'Private other session', 'session', 's2'),
];
function revision(document: DocumentInfo): DocumentRevision {
  return {
    document,
    revision: {
      document_id: document.document_id,
      number: 1,
      created_at: document.created_at,
      author: { kind: 'user' },
      accepted_by: null,
      session_id: document.session_id,
      base: null,
      parent: null,
      reason: 'Test',
      operations: [],
      sha256: 'test-sha',
      patch_id: null,
      tombstone: false,
      normalized: {},
      warnings: [],
      parser: {},
    },
    text: 'Notebook text',
    title: document.title,
    macros: {},
    macro_context: {
      project: 'p1',
      revision: 0,
      sha256: 'test-sha',
      macros: {},
      known: true,
      anchors: [],
      problems: [],
      held: false,
      key: 'test-context',
    },
    pins: [],
    figure_checks: [],
    matched: true,
    blocks: [],
    removed: [],
    removed_math: [],
  };
}
async function render() {
  // The page keeps its scope and search in the tab: each test starts without them.
  browserState.clear('documents-pane:p1:s1');
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      let body: unknown;
      if (url.endsWith('/documents')) body = { documents: docs };
      else if (url.includes('/comments')) body = { threads: [], next_after: null };
      else if (url.includes('/documents/'))
        body = revision(docs.find((d) => url.endsWith(d.document_id))!);
      else if (url.includes('/uploads')) body = { uploads: [], next_after: null };
      else if (url.endsWith('/projects/p1')) body = { sessions: [] };
      else body = { artifacts: [], next_before: null, viewer: false };
      return new Response(JSON.stringify(body));
    }),
  );
  const root = document.createElement('div');
  document.body.append(root);
  mounted.push(
    mount(SessionDocuments, { target: root, props: { projectId: 'p1', sessionId: 's1' } }),
  );
  await settle();
  return root;
}
async function select(root: HTMLElement, label: string, value: string) {
  const el = [...root.querySelectorAll('label')]
    .find((el) => el.textContent?.trim().startsWith(label))!
    .querySelector('select')!;
  // happy-dom lacks option :checked support; reproduce the native select result.
  const query = el.querySelector.bind(el);
  vi.spyOn(el, 'querySelector').mockImplementation(((selector: string) =>
    selector === ':checked'
      ? ([...el.options].find((option) => option.value === value) ?? null)
      : query(selector)) as typeof el.querySelector);
  el.value = value;
  el.dispatchEvent(new Event('change', { bubbles: true }));
  await settle();
}
const rows = (root: HTMLElement) =>
  [...root.querySelectorAll('.library-item')].map((el) => el.textContent);
const scopeTab = (root: HTMLElement, name: string) =>
  [...root.querySelectorAll<HTMLButtonElement>('[aria-label="Scope"] button')].find(
    (button) => button.textContent === name,
  )!;
it("lists the session's and the shared documents, or the whole project's, as the page does", async () => {
  const root = await render();
  // The Documents page, narrower: this session's workbook and the shared documents.
  expect(root.querySelector('h1')).toBeNull();
  expect(scopeTab(root, 'This session').getAttribute('aria-selected')).toBe('true');
  expect(rows(root)).toHaveLength(2);
  expect(rows(root).join(' ')).not.toContain('Private other session');
  expect(rows(root).join(' ')).toContain('This session');
  // The whole project's, every session's workbook among them (comment 6 of 2026-12-14).
  scopeTab(root, 'Whole project').click();
  await settle();
  expect(rows(root)).toHaveLength(3);
  expect(rows(root).join(' ')).toContain('Private other session');
  expect(rows(root).join(' ')).toContain('Session s2');
  const search = root.querySelector<HTMLInputElement>('#documents-search')!;
  search.value = 'doc-a';
  search.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
  expect(rows(root)).toHaveLength(1);
  expect(rows(root)[0]).toContain('Trail notebook');
  search.value = 'missing';
  search.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
  expect(root.querySelector('.library')!.textContent).toContain('No document matches.');
  // Uploaded files stay the panel's own.
  await select(root, 'Show', 'uploads');
  expect(root.querySelector('.library')).toBeNull();
});
it('keeps document drafts across switching, closing and reopening tabs even without storage', async () => {
  const root = await render();
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
    throw new Error('storage unavailable');
  });
  root.querySelector<HTMLButtonElement>('.library-item')!.click();
  await settle();
  const firstId = root.querySelector('.document-tabs [role="tab"][aria-selected="true"]')!.id;
  // The document opens in its editor; its Markdown is the draft.
  const draft = root.querySelector<HTMLTextAreaElement>('[aria-label="Markdown draft"]')!;
  draft.value = 'Unsaved $x^2$';
  draft.dispatchEvent(new Event('input', { bubbles: true }));
  await settle();
  root.querySelector<HTMLButtonElement>('#document-tab-library')!.click();
  await settle();
  root.querySelectorAll<HTMLButtonElement>('.library-item')[1]!.click();
  await settle();
  expect(root.querySelectorAll('.document-tabs [role="tab"]')).toHaveLength(3);
  root.querySelector<HTMLButtonElement>(`#${firstId}`)!.click();
  await settle();
  expect(draft.closest<HTMLElement>('[role="tabpanel"]')!.hidden).toBe(false);
  root.querySelector<HTMLButtonElement>('[aria-label="Close Trail notebook"]')!.click();
  await settle();
  expect(root.querySelector(`#${firstId}`)).toBeNull();
  expect(root.querySelector('[aria-label="Markdown draft"]')).toBe(draft);
  expect(draft.value).toBe('Unsaved $x^2$');
  root.querySelector<HTMLButtonElement>('#document-tab-library')!.click();
  await settle();
  root.querySelector<HTMLButtonElement>('.library-item')!.click();
  await settle();
  expect(root.querySelector('[aria-label="Markdown draft"]')).toBe(draft);
  const tab = root.querySelector(`#${firstId}`)!;
  tab.dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true }));
  await settle();
  expect(document.activeElement?.id).toBe('document-tab-library');
  expect(root.querySelector('#document-tab-library')!.getAttribute('aria-selected')).toBe('true');
});

/** Wait for what a part of the app loaded on demand shows, such as the Rich view. */
async function shown<T>(look: () => T | null | undefined): Promise<T> {
  for (let i = 0; i < 200; i++) {
    const found = look();
    if (found) return found;
    await settle();
  }
  throw new Error('not shown in time');
}
const modeButton = (root: HTMLElement, name: string) =>
  [...root.querySelectorAll<HTMLButtonElement>('[aria-label="Editor view"] button')].find(
    (button) => button.textContent === name,
  )!;
const modes = (root: HTMLElement) =>
  [...root.querySelectorAll<HTMLButtonElement>('[aria-label="Editor view"] button')].map(
    (button) => button.textContent,
  );

it('opens a document in its editor and restores reading without losing the draft', async () => {
  documentDrafts.clear('p1:doc-a');
  localStorage.removeItem('document-editor-mode');
  const root = await render();
  root.querySelector<HTMLButtonElement>('.library-item')!.click();
  await settle();
  // The document opens to write on, in the Rich view, with no reading view beside it.
  expect(root.querySelector('.document-reading')).toBeNull();
  expect(root.querySelector('.document-workspace')?.classList.contains('editing')).toBe(true);
  expect(modeButton(root, 'Rich').getAttribute('aria-pressed')).toBe('true');
  const rich = await shown(() =>
    root.querySelector<HTMLElement>('[aria-label="Rich document editor"]'),
  );
  expect(rich.textContent).toContain('Notebook text');

  // Its Markdown is the draft, in the Source view.
  modeButton(root, 'Source').click();
  await settle();
  const draft = root.querySelector<HTMLTextAreaElement>('[aria-label="Markdown draft"]')!;
  expect(draft.closest('[hidden]')).toBeNull();
  expect(draft.value).toBe('Notebook text');
  draft.value = 'Unsaved source';
  draft.dispatchEvent(new Event('input', { bubbles: true }));
  await settle();

  const action = (name: string) =>
    [...root.querySelectorAll<HTMLButtonElement>('.document-actions button')].find(
      (button) => button.textContent === name,
    )!;
  action('Reading view').click();
  await settle();
  expect(root.querySelector('.document-reading')?.textContent).toContain('Notebook text');
  action('Edit').click();
  await settle();
  expect(root.querySelector('[aria-label="Markdown draft"]')).toBe(draft);
  expect(draft.value).toBe('Unsaved source');

  // The other views show the same draft: its Markdown beside the document, and to write on.
  // There is no preview: the Rich view is the document as it reads.
  expect(modes(root)).toEqual(['Rich', 'Source', 'Split']);
  modeButton(root, 'Split').click();
  await settle();
  expect(draft.closest('[hidden]')).toBeNull();
  await shown(() =>
    root
      .querySelector('[aria-label="Rich document editor"]')
      ?.textContent?.includes('Unsaved source'),
  );
  modeButton(root, 'Rich').click();
  await settle();
  expect(root.querySelector('[aria-label="Rich document editor"]')?.textContent).toContain(
    'Unsaved source',
  );
  documentDrafts.clear('p1:doc-a');
});
