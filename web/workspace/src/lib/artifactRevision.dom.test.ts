// SPDX-License-Identifier: MIT
// The page for one file at one revision, as a ledger entry's evidence leads to it: it
// shows the revision asked for and never another, says plainly when there is none, when
// the revision records a deletion and when its bytes were not kept, and moves the address
// when another revision is chosen, keeping the revisions listed, or the viewer is closed.
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import App from '../App.svelte';
import type { ArtifactEntry } from './api-types';
import { MAX_REVISION } from './router';

const mounted: ReturnType<typeof mount>[] = [];
beforeEach(() => {
  // A figure is drawn when it comes near the view, which this one always is.
  vi.stubGlobal(
    'IntersectionObserver',
    class {
      constructor(private readonly seen: (entries: { isIntersecting: boolean }[]) => void) {}
      observe() {
        this.seen([{ isIntersecting: true }]);
      }
      disconnect() {}
    },
  );
});
afterEach(() => {
  for (const component of mounted.splice(0)) unmount(component);
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
});

async function settle(): Promise<void> {
  for (let i = 0; i < 8; i++) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
  }
}

const SHA = 'ab'.repeat(32);
const revision = (number: number, fields: Partial<ArtifactEntry> = {}): ArtifactEntry => ({
  artifact_id: 'art-1',
  revision: number,
  path: 'sessions/main/ff.json',
  sha256: SHA,
  size: 4,
  media_type: 'application/json',
  created_at: '2026-10-21T18:00:00Z',
  result: true,
  deleted: false,
  content_retained: true,
  content_note: null,
  kind: 'execution_record',
  session_id: 'main',
  run_id: 'run-1',
  role: 'main',
  tool_call: 'call-1',
  ...fields,
});

const address = (number: number) => `#/projects/p%201/artifacts/art-1/revisions/${number}`;
const ROUTE = '/api/v0/projects/p%201/artifacts/art-1/revisions';

/**
 * The app at the address of revision `asked`, on a server that holds `held`, the newest
 * first, and gives twenty at a time; `delay` holds an answer back.
 */
function open(
  asked: number,
  held: ArtifactEntry[],
  delay: (url: string) => Promise<void> | undefined = () => undefined,
): { page: HTMLElement; reads: string[] } {
  const reads: string[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      if (url.includes('/content?')) return new Response('16\n');
      if (url.includes('/figure?')) {
        const link = { kind: 'pdf', url: 'http://127.0.0.1:8201/viewer/#m=figure' };
        return new Response(JSON.stringify(link));
      }
      if (!url.startsWith(ROUTE)) return new Response('{"error":{}}', { status: 404 });
      reads.push(url);
      await delay(url);
      const before = Number(
        new URL(url, 'http://localhost').searchParams.get('before') ?? Infinity,
      );
      const below = held.filter((entry) => entry.revision < before);
      const revisions = below.slice(0, 20);
      const next_before = below.length > 20 ? revisions.at(-1)!.revision : null;
      return new Response(JSON.stringify({ revisions, next_before, viewer: true }));
    }),
  );
  location.hash = address(asked);
  const page = document.createElement('div');
  document.body.append(page);
  mounted.push(mount(App, { target: page }));
  return { page, reads };
}

const title = (page: HTMLElement) => page.querySelector('.viewer-title')?.textContent ?? '';
const note = (page: HTMLElement) => page.querySelector('.empty-note')?.textContent;
const listed = (page: HTMLElement) =>
  [...page.querySelectorAll('.revision strong')].map((number) => Number(number.textContent));
const button = (page: HTMLElement, words: string) =>
  [...page.querySelectorAll('button')].find((b) => b.textContent === words)!;

it('reads the revision below the next one and shows the one asked for', async () => {
  const { page, reads } = open(3, [revision(4), revision(3), revision(2)]);
  await settle();
  expect(reads[0]).toBe(`${ROUTE}?before=4`);
  expect(title(page)).toContain('ff.json');
  expect(title(page)).toContain('revision 3');
  expect(page.querySelector('.file-text')!.textContent).toBe('16\n');
  // The page belongs to the project's Artifacts.
  const here = page.querySelector('#workspace-navigation a[aria-current="page"]');
  expect(here?.getAttribute('href')).toBe('#/projects/p%201/artifacts');
});

it('asks for the newest revision when the largest one is asked for', async () => {
  const { page, reads } = open(MAX_REVISION, [revision(MAX_REVISION)]);
  await settle();
  expect(reads[0]).toBe(ROUTE);
  expect(title(page)).toContain(`revision ${MAX_REVISION}`);
});

it('says there is no such revision, and shows no other in its place', async () => {
  const { page } = open(3, [revision(2)]);
  await settle();
  expect(note(page)).toBe('This file has no revision 3.');
  expect(page.querySelector('.artifact-viewer')).toBeNull();
  expect(page.textContent).not.toContain('ff.json');
});

it('says when the revision records a deletion, or kept no bytes', async () => {
  const { page } = open(3, [
    revision(3, { deleted: true, content_retained: false }),
    revision(2, { content_retained: false, content_note: 'quota' }),
  ]);
  await settle();
  expect(note(page)).toBe("This revision's deleted.");
  location.hash = address(2);
  await settle();
  expect(note(page)).toBe("This revision's bytes not kept: the storage budget was full.");
});

it('frames a PDF as the Artifacts page does, beside the link that opens it', async () => {
  const { page } = open(3, [revision(3, { path: 'paper.pdf', media_type: 'application/pdf' })]);
  await settle();
  const link = [...page.querySelectorAll('a')].find(
    (a) => a.textContent === 'Open in the PDF viewer',
  );
  expect(link?.getAttribute('href')).toBe(`${address(3)}/${SHA}`);
  expect(page.querySelector('iframe')?.getAttribute('src')).toBe(
    'http://127.0.0.1:8201/viewer/#m=figure',
  );
});

it('moves the address to a revision chosen, and keeps the revisions listed', async () => {
  const all = Array.from({ length: 45 }, (_, n) => 45 - n);
  const { page, reads } = open(
    45,
    all.map((number) => revision(number)),
  );
  await settle();
  for (let more = 0; more < 2; more++) {
    button(page, 'Older revisions').click();
    await settle();
  }
  expect(listed(page)).toEqual(all);
  const before = reads.length;
  [...page.querySelectorAll<HTMLButtonElement>('.revision')].at(-7)!.click();
  await settle();
  expect(location.hash).toBe(address(7));
  expect(title(page)).toContain('revision 7');
  expect(listed(page)).toEqual(all);
  expect(page.querySelector('.revision[aria-current] strong')!.textContent).toBe('7');
  expect(reads).toHaveLength(before);
  button(page, '← Artifacts').click();
  await settle();
  expect(location.hash).toBe('#/projects/p%201/artifacts');
  expect(page.querySelector('h1')!.textContent).toBe('Artifacts');
});

it('lists an old revision that is shown below the newest ones, at its place', async () => {
  const held = Array.from({ length: 45 }, (_, i) => revision(45 - i));
  const { page } = open(3, held);
  await settle();
  const rows = () => [...page.querySelectorAll('.revision strong')].map((row) => row.textContent);
  const shown = () => page.querySelector('.revision[aria-current="true"] strong')!.textContent;
  // The newest first, so that the reader sees there are newer ones; then the one shown.
  expect([rows()[0], rows().at(-1), rows().length]).toEqual(['45', '3', 21]);
  expect(shown()).toBe('3');
  const more = () =>
    [...page.querySelectorAll('button')].find((b) => b.textContent === 'Older revisions');
  for (let i = 0; i < 2; i++) {
    more()!.click();
    await settle();
  }
  // Once the list reaches it, it stands there alone.
  expect(rows()).toEqual(held.map((entry) => String(entry.revision)));
  expect(shown()).toBe('3');
});

it('says when the project does not hold the file, with nothing to try again', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => {
      const error = { kind: 'not_found', message: 'no such artifact in project' };
      return new Response(JSON.stringify({ error }), { status: 404 });
    }),
  );
  location.hash = address(2);
  const target = document.createElement('div');
  document.body.append(target);
  mounted.push(mount(App, { target }));
  await settle();
  expect(target.textContent).toContain('This project does not hold this file.');
  expect(target.textContent).not.toContain('Try again');
  expect(target.querySelector('a[href="#/projects/p%201/artifacts"]')).not.toBeNull();
});

it('shows the revision the address names, whatever answer comes late', async () => {
  let release = () => {};
  const late = new Promise<void>((resolve) => (release = resolve));
  const { page } = open(3, [revision(5), revision(3)], (url) =>
    url.endsWith('before=4') ? late : undefined,
  );
  await settle();
  expect(page.textContent).toContain('Opening…');
  location.hash = address(5);
  await settle();
  expect(title(page)).toContain('revision 5');
  release();
  await settle();
  expect(title(page)).toContain('revision 5');
});

it('says a failed read, and reads again on request', async () => {
  let failing = true;
  const { page } = open(3, [revision(3)], async () => {
    if (failing) throw new Error('unreachable');
  });
  await settle();
  expect(page.textContent).toContain('the server could not be reached');
  failing = false;
  button(page, 'Try again').click();
  await settle();
  expect(title(page)).toContain('revision 3');
});
