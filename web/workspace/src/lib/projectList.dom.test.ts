// SPDX-License-Identifier: MIT
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import ProjectList from '../views/ProjectList.svelte';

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
const summary = (id: string, updated: string) => ({
  project_id: id,
  profile: 'crypto-base',
  policy: 'sha256:x',
  default_environment_id: `${id}-default`,
  created_at: '2026-11-01T10:00:00Z',
  updated_at: updated,
  sessions: 2,
});

it('shows a card for each project, the most recently active first, with how it stands', async () => {
  const reply = (value: unknown) => new Response(JSON.stringify(value));
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      if (url.endsWith('/projects'))
        return reply({
          projects: [
            summary('older', '2026-11-01T10:00:00Z'),
            summary('newer', '2026-11-29T10:00:00Z'),
            { project_id: 'broken', error: 'its record cannot be read' },
          ],
        });
      // What a card asks of the ledger, to the letter (the route refuses any status the
      // type does not have): the most recently revised result, and the open issues.
      const asked = url.split('/ledger?')[1];
      if (asked === 'type=result&order=recent')
        return reply({
          project_id: 'x',
          observed_at: '',
          page: {
            entries: url.includes('/projects/newer/')
              ? [
                  // The most recently revised is a result since set aside.
                  { entry_id: 'entry-2', handle: 'R-4', title: 'Old bound', status: 'refuted' },
                  {
                    entry_id: 'entry-1',
                    handle: 'R-3',
                    title: 'Ranks agree',
                    status: 'established',
                  },
                ]
              : [],
            next_after: null,
          },
        });
      if (asked === 'type=issue&status=open')
        return reply({
          project_id: 'x',
          observed_at: '',
          page: { entries: [{}], next_after: null },
        });
      if (asked !== undefined) return new Response('{}', { status: 400 });
      if (url.match(/\/projects\/(newer|older)$/))
        return reply({
          project: {
            sessions: [
              { session_id: 'a', closed_at: null },
              { session_id: 'b', closed_at: '2026-11-02T10:00:00Z' },
            ],
            model_cost: { total: 3.25, last_day: 0 },
          },
        });
      return new Response('{}', { status: 503 });
    }),
  );
  const target = document.createElement('div');
  document.body.append(target);
  mounted.push(mount(ProjectList, { target, props: {} }));
  await settle();
  const cards = [...target.querySelectorAll<HTMLElement>('.project-card')];
  expect(cards.map((card) => card.getAttribute('aria-label'))).toEqual(['newer', 'older']);
  const text = (card: HTMLElement) => card.textContent!.replace(/\s+/g, ' ');
  // The latest result that stands, with its status.
  expect(text(cards[0]!)).toContain('Latest result: R-3 Ranks agree established');
  expect(text(cards[0]!)).not.toContain('R-4');
  expect(text(cards[0]!)).toContain('Open issues 1');
  expect(text(cards[0]!)).toContain('Open sessions 1');
  expect(text(cards[1]!)).toContain('No results recorded yet.');
  // No policy digest column; a project whose record cannot be read says why.
  expect(target.textContent).not.toContain('sha256:x');
  expect(target.textContent).toContain('its record cannot be read');
  // The search narrows the cards.
  const search = target.querySelector<HTMLInputElement>('#project-search')!;
  search.value = 'old';
  search.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
  expect(
    [...target.querySelectorAll('.project-card')].map((card) => card.getAttribute('aria-label')),
  ).toEqual(['older']);
});
