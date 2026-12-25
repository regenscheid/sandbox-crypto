// SPDX-License-Identifier: MIT
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import SessionView from '../views/SessionView.svelte';
import PaneResizer from '../views/PaneResizer.svelte';
import { focusPanel } from './focusPanel';
import { places } from './places';
import { followLink } from './placesTesting';
const mounted: ReturnType<typeof mount>[] = [];
afterEach(async () => {
  for (const component of mounted.splice(0)) await unmount(component);
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
});
async function settle() {
  for (let i = 0; i < 8; i++) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
  }
}
function session(reviewId: string | null = null) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      let data: unknown;
      if (url.endsWith('/sessions/s1'))
        data = {
          project_id: 'p1',
          session: {
            session_id: 's1',
            environment_id: 'e1',
            dedicated: false,
            opened_at: '2026-10-17T12:00:00Z',
            closed_at: null,
          },
          runs: [],
        };
      else if (url.includes('/messages'))
        data = { messages: [], run: null, service: false, environment: null, requests: [] };
      else if (url.includes('/questions')) data = { questions: [], run: null };
      else if (url.endsWith('/plan'))
        data = {
          project_id: 'p1',
          session_id: 's1',
          observed_at: '2026-10-17T12:00:00Z',
          session_closed_at: null,
          plan: null,
        };
      else if (url.endsWith('/documents')) data = { documents: [] };
      else if (url.includes('/uploads')) data = { uploads: [], next_after: null };
      else if (url.includes('/artifacts')) data = { artifacts: [], next_offset: null };
      else if (url.includes('/reviews')) return new Response('{}', { status: 503 });
      else if (url.includes('/fold-proposals')) data = { proposals: [] };
      else if (url.includes('/jobs')) data = { jobs: [] };
      return data === undefined
        ? new Response('{}', { status: 503 })
        : new Response(JSON.stringify(data));
    }),
  );
  const target = document.createElement('div');
  document.body.append(target);
  mounted.push(
    mount(SessionView, { target, props: { projectId: 'p1', sessionId: 's1', reviewId } }),
  );
  flushSync();
  return target;
}
it('keeps the composer draft while switching and closing research views', async () => {
  vi.stubGlobal('innerWidth', 1400);
  const root = session();
  await settle();
  const composer = root.querySelector('textarea')!;
  composer.value = 'Preserve $x^2$ while checking the plan.';
  composer.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
  for (const panel of ['documents', 'plan', 'plan']) {
    root.querySelector<HTMLButtonElement>(`button[data-panel="${panel}"]`)!.click();
    await settle();
    expect(root.querySelector('textarea')).toBe(composer);
    expect(composer.value).toContain('Preserve $x^2$');
  }
  expect(root.querySelector<HTMLElement>('#research-pane')!.hidden).toBe(true);
});
it("opens this session's transcripts and findings in the pane, with back and its page", async () => {
  vi.stubGlobal('innerWidth', 1400);
  const root = session();
  await settle();
  const column = root.querySelector('.conversation-column')!;
  const link = (href: string) => {
    const made = document.createElement('a');
    made.href = href;
    made.textContent = 'Transcript';
    column.append(made);
    return made;
  };
  const pane = root.querySelector<HTMLElement>('#research-pane')!;
  const heading = () => pane.querySelector('.pane-heading')!.textContent ?? '';
  const transcript = '#/projects/p1/sessions/s1/runs/child';
  const click = (target: HTMLElement, init: MouseEventInit = {}) => {
    const event = new MouseEvent('click', { bubbles: true, cancelable: true, ...init });
    target.dispatchEvent(event);
    return event.defaultPrevented;
  };
  expect(click(link(transcript))).toBe(true);
  await settle();
  expect(pane.hidden).toBe(false);
  expect(heading()).toContain('Transcript');
  expect(pane.querySelector<HTMLAnchorElement>('.pane-page-link')!.getAttribute('href')).toBe(
    transcript,
  );
  // A finding opened from there goes on top; Back returns to the transcript, then the tab.
  expect(click(link('#/projects/p1/sessions/s1/findings/finding-1'))).toBe(true);
  await settle();
  expect(heading()).toContain('Review finding');
  pane.querySelector<HTMLButtonElement>('[aria-label="Back"]')!.click();
  await settle();
  expect(heading()).toContain('Transcript');
  pane.querySelector<HTMLButtonElement>('[aria-label="Back"]')!.click();
  await settle();
  expect(heading()).toContain('Plan');
  // With a key held, or for another session, the browser follows the link as before.
  expect(click(link(transcript), { ctrlKey: true })).toBe(false);
  expect(click(link('#/projects/p1/sessions/s2/runs/child'))).toBe(false);
});
it('has what the user left in its pane again on Back, not for a link', async () => {
  vi.stubGlobal('innerWidth', 1400);
  history.replaceState(null, '', '#/projects/p1/sessions/s1');
  const end = places.follow(() => {});
  const shown = (root: HTMLElement) => [
    root.querySelector('button[data-panel][aria-pressed="true"]')?.getAttribute('data-panel'),
    root.querySelector('.pane-page-link')?.getAttribute('href') ?? null,
  ];
  let root = session();
  await settle();
  expect(shown(root)).toEqual(['plan', null]);
  const leave = async (hash: string) => {
    followLink(hash);
    await unmount(mounted.pop()!);
    root.remove();
  };
  root.querySelector<HTMLButtonElement>('button[data-panel="documents"]')!.click();
  await settle();
  await leave('#/projects/p1/ledger');
  history.back();
  root = session();
  await settle();
  expect(shown(root)).toEqual(['documents', null]);
  // A transcript opened on top of the tab, and the tab under it.
  const transcript = '#/projects/p1/sessions/s1/runs/child';
  const link = document.createElement('a');
  link.href = transcript;
  root.querySelector('.conversation-column')!.append(link);
  link.click();
  await settle();
  const left = shown(root);
  expect(left[1]).toBe(transcript);
  await leave('#/projects/p1/ledger');
  history.back();
  root = session();
  await settle();
  expect(shown(root)).toEqual(left);
  // An address that names a review shows it to those who follow a link there.
  await leave('#/projects/p1/sessions/s1/reviews/review-1');
  root = session('review-1');
  await settle();
  expect(shown(root)).toEqual(['reviews', null]);
  await leave('#/');
  end();
});
it('a review deep link does not force Activity back after switching tabs', async () => {
  vi.stubGlobal('innerWidth', 1400);
  const root = session('review-1');
  await settle();
  root.querySelector<HTMLButtonElement>('button[data-panel="documents"]')!.click();
  await settle();
  expect(root.querySelector('button[data-panel="documents"]')!.getAttribute('aria-pressed')).toBe(
    'true',
  );
});
it('opens compact panes as dialogs and Escape restores focus to the trigger', async () => {
  vi.stubGlobal('innerWidth', 600);
  const root = session();
  await settle();
  const trigger = root.querySelector<HTMLButtonElement>('button[data-panel="plan"]')!;
  trigger.focus();
  trigger.click();
  await settle();
  const pane = root.querySelector<HTMLElement>('#research-pane')!;
  expect(pane.getAttribute('aria-modal')).toBe('true');
  expect(pane.contains(document.activeElement)).toBe(true);
  document.activeElement!.dispatchEvent(
    new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
  );
  await settle();
  expect(pane.hidden).toBe(true);
  expect(document.activeElement).toBe(trigger);
});
it('contains focus across closed details and hidden controls and restores it on close', async () => {
  document.body.innerHTML =
    '<button id="outside">Open</button><aside tabindex="-1"><button id="first">Close</button><details><summary tabindex="0">History</summary><button>Hidden action</button></details><div hidden><button>Hidden tab</button></div></aside>';
  const outside = document.querySelector<HTMLButtonElement>('#outside')!;
  const pane = document.querySelector('aside')!;
  const close = vi.fn();
  outside.focus();
  const action = focusPanel(pane, { active: true, close });
  await settle();
  const first = pane.querySelector<HTMLButtonElement>('#first')!;
  const summary = pane.querySelector('summary')!;
  first.dispatchEvent(
    new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true }),
  );
  expect(document.activeElement).toBe(summary);
  summary.dispatchEvent(
    new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }),
  );
  expect(document.activeElement).toBe(first);
  outside.focus();
  expect(document.activeElement).toBe(first);
  action.update({ active: false, close });
  await settle();
  expect(document.activeElement).toBe(outside);
  action.destroy();
});
it('resizes with the keyboard up to half a wide window', () => {
  vi.stubGlobal('innerWidth', 2400);
  const target = document.createElement('div');
  document.body.append(target);
  mounted.push(mount(PaneResizer, { target }));
  flushSync();
  const separator = target.querySelector('[role="separator"]')!;
  for (const [key, value] of [
    ['ArrowLeft', '484'],
    ['Home', '320'],
    ['ArrowRight', '320'],
    ['End', '1200'],
    ['ArrowLeft', '1200'],
  ]) {
    separator.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true }));
    flushSync();
    expect(separator.getAttribute('aria-valuenow')).toBe(value);
  }
});

it('gives focus to navigation when the simultaneously activated inspector has an inert ancestor', async () => {
  document.body.innerHTML =
    '<aside id="navigation" tabindex="-1"><button>Close navigation</button><a href="#/">Sessions</a></aside><main inert><aside id="inspector" tabindex="-1"><button>Close inspector</button></aside></main>';
  const navigation = document.querySelector<HTMLElement>('#navigation')!;
  const inspector = document.querySelector<HTMLElement>('#inspector')!;
  const nav = focusPanel(navigation, { active: true, close: vi.fn() });
  const pane = focusPanel(inspector, { active: true, close: vi.fn() });
  await settle();
  expect(navigation.contains(document.activeElement)).toBe(true);
  navigation
    .querySelector('button')!
    .dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true }),
    );
  expect(document.activeElement).toBe(navigation.querySelector('a'));
  navigation.hidden = true;
  document.querySelector('main')!.inert = false;
  nav.update({ active: false, close: vi.fn() });
  await settle();
  expect(inspector.contains(document.activeElement)).toBe(true);
  nav.destroy();
  pane.destroy();
});

it('expands to half the viewport and clamps when the window shrinks', async () => {
  vi.stubGlobal('innerWidth', 2400);
  const root = session();
  await settle();
  root
    .querySelector<HTMLButtonElement>('[aria-label="Expand research pane to half the window"]')!
    .click();
  flushSync();
  expect(root.querySelector('[role="separator"]')!.getAttribute('aria-valuenow')).toBe('1200');
  vi.stubGlobal('innerWidth', 1400);
  window.dispatchEvent(new Event('resize'));
  flushSync();
  const separator = root.querySelector('[role="separator"]')!;
  expect(separator.getAttribute('aria-valuemax')).toBe('700');
  expect(separator.getAttribute('aria-valuenow')).toBe('700');
});
