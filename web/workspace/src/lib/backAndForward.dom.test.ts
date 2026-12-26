// SPDX-License-Identifier: MIT
// Back and Forward in the app (App.svelte): a page that reads what it shows after it is
// mounted comes back to where the user left it, and one a link opens is at its top.
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import App from '../App.svelte';
import { followLink, layOut } from './placesTesting';

let app: ReturnType<typeof mount>;
let main: HTMLElement;
/** Answers wait for it, as they take a while. */
let answers = Promise.resolve();
beforeEach(async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      if (!url.endsWith('/projects')) return new Response('{}', { status: 503 });
      await answers;
      const projects = Array.from({ length: 40 }, (_, number) => ({
        project_id: `project-${number}`,
        profile: 'crypto-base',
        policy: 'sha256:x',
        default_environment_id: 'e1',
        created_at: '2026-11-01T10:00:00Z',
        updated_at: '2026-11-01T10:00:00Z',
        sessions: 1,
      }));
      return Response.json({ projects });
    }),
  );
  history.replaceState(null, '', '#/');
  app = mount(App, { target: document.body });
  flushSync();
  main = document.querySelector('main')!;
  layOut(main);
  await vi.waitFor(() => expect(cards()).toHaveLength(40));
});
afterEach(() => {
  unmount(app);
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const cards = () => [...main.querySelectorAll<HTMLElement>('.project-card')];
/** How far down the page a project's card begins. */
const at = (project: number) =>
  main.querySelector(`.project-card[aria-label="project-${project}"]`)!.getBoundingClientRect().top;
/** Some frames later, once all that was read is shown. */
async function shown(): Promise<void> {
  await vi.waitFor(() => expect(cards()).toHaveLength(40));
  await new Promise((resolve) => setTimeout(resolve, 100));
}

it('brings a page back to where it was left, once it is read again', async () => {
  main.scrollTop += at(20);
  const was = at(20);
  followLink('#/projects/project-20');
  flushSync();
  expect(cards()).toHaveLength(0);
  expect(main.scrollTop).toBe(0);
  let go!: () => void;
  answers = new Promise((resolve) => (go = resolve));
  history.back();
  await new Promise((resolve) => setTimeout(resolve, 100));
  expect(cards()).toHaveLength(0);
  go();
  await shown();
  expect(at(20)).toBe(was);

  history.forward();
  await vi.waitFor(() => expect(cards()).toHaveLength(0));
  expect(main.scrollTop).toBe(0);
  followLink('#/');
  await shown();
  expect(main.scrollTop).toBe(0);
});
