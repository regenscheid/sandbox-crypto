// SPDX-License-Identifier: MIT
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import ReviewsPanel from '../views/ReviewsPanel.svelte';
import { places } from './places';

const mounted: ReturnType<typeof mount>[] = [];
afterEach(async () => {
  for (const component of mounted.splice(0)) await unmount(component);
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});
async function settle() {
  for (let i = 0; i < 8; i++) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
  }
}
const review = (id: string, run: string) => ({
  review_id: id,
  kind: 'checkpoint',
  state: 'passed',
  summary: `Summary of ${id}.`,
  created: 1_792_000_000,
  alias: null,
  resolved_model: null,
  rubric: 'r',
  calls: 1,
  input_tokens: 1,
  output_tokens: 1,
  estimated_tokens: 1,
  cap_reached: false,
  coverage_complete: true,
  start_seq: 1,
  end_seq: 2,
  author_run: run,
  config_revision: 'c',
  classifier: {},
});

it('opens a review under its entry, links its work in the conversation, and sums up gaps', async () => {
  const reply = (value: unknown) => new Response(JSON.stringify(value));
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      if (url.includes('/reviews/review-1'))
        return reply({ review: review('review-1', 'run-a'), evidence: [], next_after: null });
      if (url.includes('/reviews'))
        return reply({
          reviews: [review('review-2', 'run-b'), review('review-1', 'run-a')],
          next_after: null,
          unreviewed: [
            { type: 'checkpoint', start: 1, end: 9, failures: 3 },
            { type: 'checkpoint', start: 10, end: 19, failures: 3 },
          ],
        });
      if (url.includes('/math-checks')) return reply({ checks: [], next_after: null, queue: [] });
      return reply({ findings: [], next_after: null });
    }),
  );
  const target = document.createElement('div');
  // The conversation shows one of the runs.
  const shown = document.createElement('ol');
  shown.className = 'transcript';
  shown.dataset.run = 'name-a';
  shown.scrollIntoView = vi.fn();
  document.body.append(shown, target);
  const names: Record<string, string> = { 'run-a': 'name-a', 'run-b': 'name-b' };
  mounted.push(
    mount(ReviewsPanel, {
      target,
      props: { projectId: 'p1', sessionId: 's1', runName: (id: string) => names[id] ?? null },
    }),
  );
  await settle();
  // The windows left unreviewed are summed up in one line, their list folded under it.
  const gaps = target.querySelector<HTMLDetailsElement>('details.unreviewed')!;
  expect(gaps.open).toBe(false);
  expect(gaps.querySelector('summary')!.textContent!.replace(/\s+/g, ' ')).toContain(
    'Left unreviewed: 2 stretches of the session',
  );
  // A review chosen shows its details beneath it, and again closes them.
  const entries = [...target.querySelectorAll<HTMLLIElement>('ul.reviews > li')];
  expect(entries).toHaveLength(2);
  entries[1]!.querySelector('button')!.click();
  await settle();
  expect(entries[1]!.querySelector('[aria-label="Review detail"]')).not.toBeNull();
  expect(entries[0]!.querySelector('[aria-label="Review detail"]')).toBeNull();
  entries[1]!.querySelector('button')!.click();
  await settle();
  expect(target.querySelector('[aria-label="Review detail"]')).toBeNull();
  // Its link brings the run it checked into view when the conversation shows it, at once...
  const place = (entry: HTMLLIElement) => entry.querySelector<HTMLAnchorElement>('.review-place')!;
  expect(place(entries[1]!).getAttribute('href')).toBe('#/projects/p1/sessions/s1/runs/name-a');
  const event = new MouseEvent('click', { bubbles: true, cancelable: true });
  place(entries[1]!).dispatchEvent(event);
  expect(event.defaultPrevented).toBe(true);
  expect(shown.scrollIntoView).toHaveBeenCalledWith({ block: 'start' });
  // ... and otherwise is the run's transcript, which the session opens in its pane.
  const other = new MouseEvent('click', { bubbles: true, cancelable: true });
  place(entries[0]!).dispatchEvent(other);
  expect(other.defaultPrevented).toBe(false);
  expect(place(entries[0]!).getAttribute('href')).toBe('#/projects/p1/sessions/s1/runs/name-b');
});

it.each([
  ['into view that a link names', false],
  ['not into view when the user comes back to where they left it', true],
])('brings the review %s', async (_, back) => {
  const scrolled = vi.spyOn(Element.prototype, 'scrollIntoView').mockImplementation(() => {});
  vi.spyOn(places, 'holds').mockReturnValue(back);
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      const listed = { reviews: [review('review-1', 'run-a')], unreviewed: [] };
      const lists = { ...listed, checks: [], queue: [], findings: [], next_after: null };
      return Response.json(
        url.includes('/reviews/review-1')
          ? { review: review('review-1', 'run-a'), evidence: [], next_after: null }
          : lists,
      );
    }),
  );
  const target = document.createElement('div');
  document.body.append(target);
  const props = { projectId: 'p1', sessionId: 's1', reviewId: 'review-1' };
  mounted.push(mount(ReviewsPanel, { target, props }));
  await settle();
  expect(target.querySelector('[aria-label="Review detail"]')).not.toBeNull();
  expect(scrolled).toHaveBeenCalledTimes(back ? 0 : 1);
});
