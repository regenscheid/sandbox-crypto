// SPDX-License-Identifier: MIT
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import ProjectView from '../views/ProjectView.svelte';

const mounted: ReturnType<typeof mount>[] = [];
afterEach(async () => {
  for (const component of mounted.splice(0)) await unmount(component);
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
});
async function settle() {
  for (let i = 0; i < 10; i++) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
  }
}
const session = (id: string, closed: boolean, runs: number) => ({
  session_id: id,
  environment_id: 'p1-default',
  dedicated: false,
  opened_at: `2026-11-2${runs}T10:00:00Z`,
  closed_at: closed ? '2026-11-28T10:00:00Z' : null,
  runs,
});
const entry = (handle: string, title: string, status: string) => ({
  entry_id: `entry-${handle}`,
  handle,
  type: 'result',
  origin: 'project',
  revision: 1,
  title,
  status,
  updated: '2026-11-27T10:00:00Z',
  asserted_only: null,
  open_flags: 0,
  kind: null,
  session: null,
  standing: null,
  basis: null,
});

it('leads with where the research stands, then its sessions, documents and spend', async () => {
  const reply = (value: unknown) => new Response(JSON.stringify(value));
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      if (url.endsWith('/projects/p1'))
        return reply({
          project: {
            project_id: 'p1',
            profile: 'crypto-base',
            policy: 'sha256:x',
            default_environment_id: 'p1-default',
            created_at: '2026-11-20T10:00:00Z',
            updated_at: '2026-11-28T10:00:00Z',
            sessions: [
              session('old', true, 3),
              session('busy', false, 5),
              session('idle', false, 1),
            ],
            environments: [],
            model_cost: {
              last_day: 0,
              total: 12.5,
              by_role: [],
              model_info_last_day: null,
              model_info_total: null,
            },
          },
        });
      // What the cards ask of the ledger, to the letter: the route refuses a status the
      // type does not have, where an empty page would read as a project with no results.
      const asked = url.split('/ledger?')[1];
      if (asked === 'type=result&order=recent')
        return reply({
          project_id: 'p1',
          observed_at: '',
          page: {
            entries: [entry('R-1', 'Ranks match the table', 'established')],
            next_after: null,
          },
        });
      if (asked === 'type=issue&status=open&order=recent')
        return reply({
          project_id: 'p1',
          observed_at: '',
          page: { entries: [entry('I-2', 'Table 1 prints 673', 'open')], next_after: 'x' },
        });
      if (asked === 'type=decision&status=in_effect&order=recent')
        return reply({
          project_id: 'p1',
          observed_at: '',
          page: { entries: [], next_after: null },
        });
      if (asked !== undefined) return new Response('{}', { status: 400 });
      if (url.includes('/sessions/busy/messages'))
        return reply({ messages: [], run: { run: 'r1', started_at: '', renewed_at: '' } });
      if (url.includes('/messages')) return reply({ messages: [], run: null });
      if (url.endsWith('/documents')) return reply({ documents: [] });
      if (url.endsWith('/memory')) return reply({ memory: { waiting: 1 }, bound: 0 });
      if (url.includes('/reviews')) return reply({ reviews: [], next_after: null, unreviewed: [] });
      return new Response('{}', { status: 503 });
    }),
  );
  const target = document.createElement('div');
  document.body.append(target);
  mounted.push(mount(ProjectView, { target, props: { projectId: 'p1' } }));
  await settle();
  const card = (name: string) => target.querySelector(`section[aria-label="${name}"]`)!;
  // Where the research stands, from the ledger.
  expect(card('Results').textContent).toContain('R-1');
  expect(card('Results').textContent).toContain('Ranks match the table');
  expect(card('Open issues').querySelector('h2')!.textContent).toContain('1+');
  // The rest are in the ledger, which opens at an entry's type: at this card's.
  expect(card('Open issues').querySelector('a.more')!.getAttribute('href')).toContain(
    '/ledger/I-2',
  );
  expect(card('Decisions in effect').textContent).toContain('No decisions in effect.');
  // Its sessions, open first, the working one said so.
  const sessions = [...card('Sessions').querySelectorAll('li')].map((li) =>
    li.textContent!.replace(/\s+/g, ' '),
  );
  expect(sessions[0]).toContain('busy Working now');
  expect(sessions[1]).toContain('idle Open');
  expect(sessions[2]).toContain('old Closed');
  // Spend, with Usage and Monitor beside it; no row of the left bar's pages.
  expect(target.querySelector('.spend')!.textContent).toContain('Usage');
  expect(target.querySelector('[aria-label="Project shortcuts"]')).toBeNull();
  expect(target.textContent!.replace(/\s+/g, ' ')).toContain(
    '1 memory proposal awaits a decision.',
  );
});
