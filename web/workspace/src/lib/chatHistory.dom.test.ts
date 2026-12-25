// SPDX-License-Identifier: MIT
// The whole conversation, and following its newest output (ChatPanel.svelte). happy-dom
// lays nothing out, so the test does: every item is 200 pixels tall in a box of 400, an open
// fold is 600 more, and `frame()` does what a browser does between two paints.
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ChatPanel from '../views/ChatPanel.svelte';
import type { ChatMessage, PendingApproval, Question, RunEvent } from './api-types';
import { PAGE } from './chat';
import { foldTranscript } from './conversation';
import { FIGURES_PER_TEXT } from './figureRefs';
import { places } from './places';
import { followLink } from './placesTesting';

vi.mock('./conversation', { spy: true });

const mounted: ReturnType<typeof mount>[] = [];
beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
});
afterEach(() => {
  for (const component of mounted.splice(0)) unmount(component);
  // The timer for the texts that wait to be rendered is the page's, not a component's: left
  // behind, it keeps those of the next test waiting.
  vi.runOnlyPendingTimers();
  window.getSelection()?.removeAllRanges();
  document.body.innerHTML = '';
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const runName = (number: number) => `r${String(number).padStart(2, '0')}`;
/** A call that waits for the user's approval. */
const request = (seq: number): Partial<PendingApproval> => ({
  seq,
  kind: 'mcp',
  source: 'worker',
  server: 'papers',
  tool: 'fetch',
  rule: null,
  on_timeout: 'deny',
  expires_at: '2026-12-22T10:30:00Z',
  scopes: ['once', 'session'],
  summary: {},
});
const FINDING = {
  review_id: 'review-1',
  severity: 'warn',
  category: 'method',
  statement: 'The bound does not follow.',
  remedy: null,
  status: 'open',
  revision: 1,
  reflags: 0,
  anchors: [],
};

/** The workspace's answers for a session of `count` runs, the last one still going. */
function session(count: number) {
  const messages: ChatMessage[] = [];
  const events = new Map<string, RunEvent[]>();
  const questions: Partial<Question>[] = [];
  const permissions: Partial<PendingApproval>[] = [];
  const state = {
    messages,
    events,
    permissions,
    going: runName(count),
    sent: [] as unknown[],
    /** The findings read, one for each read. */
    read: [] as string[],
    /** Whether the reads of the waiting requests fail. */
    failRequests: false,
    /** What the reads of events wait for. */
    gate: Promise.resolve(),
  };
  const add = (
    number: number,
    kind: RunEvent['kind'],
    data: Record<string, unknown>,
    pins: unknown[] = [],
  ) => {
    const run = events.get(runName(number))!;
    run.push({ seq: run.length + 1, at: '2026-12-22T10:00:00Z', kind, data, pins } as RunEvent);
  };
  /** A run that starts for a message of the user's: the one going from now on. */
  const start = (number: number) => {
    const message_id = `m${number}`,
      text = `Question ${number}`;
    messages.push({
      message_id,
      number,
      text,
      author: 'user',
      created_at: '2026-12-22T10:00:00Z',
      state: 'delivered',
      run: runName(number),
      offered: runName(number),
      reason: null,
      release: null,
      root: null,
      pins: [],
    });
    events.set(runName(number), []);
    add(number, 'user', { message_id, text });
    state.going = runName(number);
  };
  for (let number = 1; number <= count; number++) start(number);
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        const body = JSON.parse(String(init.body)) as { message_id: string; text: string };
        state.sent.push(body);
        const message = { ...messages[0]!, message_id: body.message_id, text: body.text };
        return Response.json({ message, question: null, run: null });
      }
      if (url.includes('/messages')) {
        const run = { run: state.going, started_at: '', renewed_at: '' };
        return Response.json({ messages, run, service: true, environment: null, requests: [] });
      }
      if (url.includes('/questions')) {
        const open = questions.filter((question) => question.state === 'open');
        return Response.json({ questions: url.includes('open') ? open : questions, run: null });
      }
      if (url.includes('/recovery/resources'))
        return Response.json({ requests: [], next_after: null });
      if (url.endsWith('/recovery'))
        return Response.json({ root: null, unfinished: 0, works: [], resumes: [] });
      if (url.includes('/permission-requests'))
        return state.failRequests
          ? Response.json({ error: { kind: 'unavailable' } }, { status: 503 })
          : Response.json({ requests: permissions, truncated: 0 });
      if (url.includes('/findings/')) {
        const finding_id = url.split('/findings/')[1]!;
        state.read.push(finding_id);
        return finding_id === 'lost'
          ? Response.json({ error: { kind: 'not_found', message: 'gone' } }, { status: 404 })
          : Response.json({ ...FINDING, finding_id });
      }
      if (url.includes('/runs/')) {
        await state.gate;
        const run = url.split('/runs/')[1]!.split('/')[0]!;
        const after = Number(new URL(url, 'http://workspace').searchParams.get('after'));
        return Response.json({
          state: run === state.going ? 'active' : 'ended',
          events: events
            .get(run)!
            .filter((event) => event.seq > after)
            .slice(0, PAGE),
        });
      }
      return Response.json({ runs: [] });
    }),
  );
  return Object.assign(state, {
    start,
    /** An answer in a run: one message more, 200 pixels. */
    answer: (number: number, text = 'An answer.') =>
      add(number, 'assistant', { text, tool_calls: [] }),
    /** An answer with one picture more than a text draws by itself. */
    pictures: (number: number) => {
      const paths = Array.from({ length: FIGURES_PER_TEXT + 1 }, (_, index) => `p${index}.png`);
      add(
        number,
        'assistant',
        { text: paths.map((path) => `![A plot](${path})`).join('\n\n'), tool_calls: [] },
        paths.map((path) => ({
          kind: 'image',
          path,
          artifact: 'a1',
          revision: 1,
          sha256: 'ab'.repeat(32),
          media_type: 'image/png',
        })),
      );
    },
    /** The reviewer's findings offered to a run: one item with a card for each. */
    findings: (number: number, ...ids: string[]) =>
      add(number, 'notice', { source: 'reviews', ids: ids.map((id) => `${id}-r1`) }),
    /** Delegations of the run that ended, told of at once: an item for each. */
    outcomes: (number: number, ...ids: string[]) =>
      add(number, 'notice', { source: 'delegations', ids }),
    /** Two steps in a run: one folded group. */
    steps: (number: number) => {
      for (const id of ['a', 'b']) {
        add(number, 'assistant', { text: '', tool_calls: [{ id, name: 'shell', arguments: '' }] });
        add(number, 'tool', { call_id: id, name: 'shell', outcome: { state: 'ok' }, result: '' });
      }
    },
    /** A question of a run's, closed since or still open. */
    ask: (number: number, state: Question['state'] = 'cancelled') =>
      questions.push({
        question_id: `q${number}`,
        run: runName(number),
        tool_call: '',
        text: 'Which one?',
        options: [],
        state,
        answer: null,
        closed_at: null,
        reason: null,
      }),
    /** A run restates messages, as one that resumes another does: they show no second time. */
    restate: (number: number, ...messages: number[]) =>
      add(number, 'user', {
        message_ids: messages.map((message) => `m${message}`),
        text: `Question ${messages[0]}`,
      }),
    /** A message of the user's that waits above the cards, not yet given to a run. */
    queue: (number: number) =>
      messages.push({
        ...messages[0]!,
        message_id: `q${number}`,
        number,
        text: 'And this one too.',
        state: 'queued',
        run: null,
        offered: null,
      }),
    /** Model calls that show nothing, so that reading the run takes several reads. */
    calls: (number: number, times: number) => {
      for (let call = 0; call < times; call++) add(number, 'model', {});
    },
  });
}

/** The mounted panel for that session, laid out. */
async function panel(work: ReturnType<typeof session>) {
  const target = document.createElement('div');
  document.body.append(target);
  /** The elements whose size is watched, and what is told of it. */
  const watched = new Map<Element, () => void>();
  vi.stubGlobal(
    'ResizeObserver',
    class {
      constructor(readonly seen: () => void) {}
      observe(element: Element) {
        watched.set(element, this.seen);
      }
      disconnect() {
        for (const [element, seen] of watched) if (seen === this.seen) watched.delete(element);
      }
    },
  );
  const callbacks: (() => void)[] = [];
  vi.stubGlobal('requestAnimationFrame', (callback: () => void) => callbacks.push(callback));
  const component = mount(ChatPanel, {
    target,
    props: { projectId: 'p1', sessionId: 's1', closed: false },
  });
  mounted.push(component);
  const box = target.querySelector<HTMLElement>('.chat-history')!;

  /** What a test makes taller: the box, an open fold, what comes after the last item, or by
   * how much a run's message from the user. */
  const size = { view: 400, fold: 600, foot: 0, message: new Map<number, number>() };
  const items = () => [...box.querySelectorAll('.transcript > li')];
  const asking = (item: Element) => Number(/Question (\d+)\s*$/.exec(item.textContent!)?.[1]);
  const tall = (item: Element) =>
    200 +
    (item.querySelector('details[open]') ? size.fold : 0) +
    (size.message.get(asking(item)) ?? 0);
  const total = (list: Element[]) => list.reduce((sum, item) => sum + tall(item), 0);
  const height = () => total(items()) + size.foot;
  const clamped = (to: number) => Math.max(0, Math.min(to, height() - size.view));
  /** Where the box was last scrolled to. When it gets too short for that it is scrolled
   * back, and when it grows again it returns there, unless it was scrolled meanwhile. */
  let top = 0;
  Object.defineProperties(box, {
    clientHeight: { get: () => size.view },
    scrollHeight: { get: () => Math.max(height(), size.view) },
    scrollTop: {
      get: () => clamped(top),
      set: (to: number) => {
        if (clamped(to) !== clamped(top)) top = clamped(to);
      },
    },
  });
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    // The box is below the page's header.
    if (this === box) return { top: 50, bottom: 50 + size.view, height: size.view } as DOMRect;
    const all = items();
    const at = 50 + total(all.slice(0, all.indexOf(this))) - box.scrollTop;
    return { top: at, bottom: at + tall(this), height: tall(this) } as DOMRect;
  });
  const seen = { top: 0, height: 0, view: 0 };
  /** The scroll event of the frame, its callbacks, then the observer of what changed size. */
  function frame() {
    flushSync();
    if (box.scrollTop !== seen.top) box.dispatchEvent(new Event('scroll'));
    seen.top = box.scrollTop;
    for (const callback of callbacks.splice(0)) callback();
    const told = new Set<(() => void) | undefined>();
    if (height() !== seen.height) told.add(watched.get(box.firstElementChild!));
    if (size.view !== seen.view) told.add(watched.get(box));
    for (const tell of told) tell?.();
    Object.assign(seen, { height: height(), view: size.view });
    flushSync();
  }
  /** Let what is under way arrive, a frame at a time. */
  async function settle() {
    for (let i = 0; i < 12; i++) {
      await vi.advanceTimersByTimeAsync(0);
      frame();
    }
  }
  await settle();
  const button = (words: string) =>
    [...target.querySelectorAll('button')].find((item) =>
      (item.textContent ?? '').replace(/\s+/g, ' ').includes(words),
    );
  return {
    target,
    component,
    box,
    size,
    watched,
    frame,
    settle,
    button,
    /** Time enough for one more read of the chat. */
    poll: async () => {
      await vi.advanceTimersByTimeAsync(1500);
      await settle();
    },
    /** The reader scrolls. */
    scrollTo: (to: number) => {
      box.scrollTop = to;
      frame();
    },
    /** The reader presses a fold or a button of the conversation. A browser opens a
     * `details` once the click's listeners have run; happy-dom does before the box's. */
    press: (item: HTMLElement) => {
      const fold = item.matches('summary') ? (item.parentElement as HTMLDetailsElement) : null;
      if (fold) item.addEventListener('click', (event) => event.preventDefault(), { once: true });
      item.click();
      if (fold) fold.open = !fold.open;
      frame();
    },
    /** How far the newest output is below what is on screen. */
    gap: () => box.scrollHeight - box.clientHeight - box.scrollTop,
    runs: () =>
      [...box.querySelectorAll<HTMLElement>('.transcript')].map((run) => run.dataset.run!),
    /** Where the user's message of a run is in the box. */
    at: (number: number) =>
      items()
        .find((item) => asking(item) === number)!
        .getBoundingClientRect().top - 50,
    /** Select the text of a run's first message, or from there to `end`. */
    select: (number: number, end?: Node) => {
      const range = document.createRange();
      range.selectNodeContents(box.querySelector(`[data-run="${runName(number)}"] li`)!);
      if (end) range.setEndAfter(end);
      window.getSelection()!.removeAllRanges();
      window.getSelection()!.addRange(range);
    },
  };
}
it('opens at the newest output, with the runs before those shown one press away', async () => {
  const { target, gap, runs, button } = await panel(session(12));
  expect(runs()).toEqual([8, 9, 10, 11, 12].map(runName));
  expect(gap()).toBe(0);
  expect(target.textContent).not.toContain('Question 7');
  const words = button('Show earlier messages')!.textContent!.replace(/\s+/g, ' ');
  expect(words).toBe('Show earlier messages · 7 exchanges');
  expect(button('Jump to latest')).toBeUndefined();
});

describe('a reader at the newest output', () => {
  it('has it in view, whatever makes the conversation longer', async () => {
    const work = session(12);
    const { size, frame, poll, gap, button } = await panel(work);
    work.answer(12);
    await poll();
    expect(gap()).toBe(0);
    // A card or a picture takes its height between two reads, and the message box grows.
    size.foot = 300;
    frame();
    expect(gap()).toBe(0);
    size.view = 250;
    frame();
    expect(gap()).toBe(0);
    work.answer(12);
    await poll();
    expect(gap()).toBe(0);
    expect(button('Jump to latest')).toBeUndefined();
  });

  it('has it in view when a scroll is told of before what made the page longer', async () => {
    const { box, size, frame, gap } = await panel(session(12));
    box.scrollTop -= 20;
    size.foot = 300;
    frame();
    expect(gap()).toBe(0);
  });

  it('sees the newest five runs, as one starts', async () => {
    const work = session(12);
    const { poll, runs, gap } = await panel(work);
    work.start(13);
    await poll();
    expect(runs()).toEqual([9, 10, 11, 12, 13].map(runName));
    expect(gap()).toBe(0);
  });

  it.each([
    ['in the conversation', false],
    ['from it to past its edge', true],
  ])('is moved nowhere while text is selected %s', async (_, past) => {
    const work = session(12);
    const { target, poll, at, select, button } = await panel(work);
    const was = at(12);
    select(12, past ? target.querySelector('.composer-note')! : undefined);
    work.answer(12);
    await poll();
    expect(at(12)).toBe(was);
    expect(button('Jump to latest')).toBeDefined();
  });

  it('is not taken back there when what was last on the page has gone', async () => {
    const work = session(12);
    const { size, frame, poll, at, select } = await panel(work);
    // As "Loading…" does: the browser scrolls back, and would return as the page grows.
    size.foot = 300;
    frame();
    size.foot = 0;
    frame();
    const was = at(12);
    select(12);
    work.answer(12);
    await poll();
    expect(at(12)).toBe(was);
  });

  it('is offered the latest on scrolling up, until they are back', async () => {
    const { box, scrollTo, gap, button } = await panel(session(12));
    const focus = vi.spyOn(box, 'focus');
    scrollTo(300);
    button('Jump to latest')!.focus();
    scrollTo(300 + gap());
    expect(button('Jump to latest')).toBeUndefined();
    // The keyboard was on the button: it goes on in the conversation, which stays put.
    expect(document.activeElement).toBe(box);
    expect(focus).toHaveBeenCalledWith({ preventScroll: true });
  });

  it('comes back there on sending a message', async () => {
    const work = session(12);
    const { target, settle, scrollTo, gap, button } = await panel(work);
    scrollTo(100);
    const text = target.querySelector('textarea')!;
    text.value = 'Read the papers.';
    text.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    button('Send')!.click();
    await vi.waitFor(() => expect(work.sent).toHaveLength(1));
    await settle();
    expect(gap()).toBe(0);
    expect(button('Jump to latest')).toBeUndefined();
  });
});

describe('an answer that arrives', () => {
  /** What the page does with one that comes some time after what the reader does. */
  async function answered(inputs: Event[], wait = 0) {
    let now = 1000;
    vi.spyOn(performance, 'now').mockImplementation(() => now);
    const work = session(12);
    const { box, settle, at, gap, button } = await panel(work);
    let go!: () => void;
    work.gate = new Promise((resolve) => (go = resolve));
    work.answer(12);
    await vi.advanceTimersByTimeAsync(1500);
    const was = at(12);
    for (const input of inputs) box.dispatchEvent(input);
    now += wait;
    go();
    await settle();
    return { moved: at(12) - was, gap: gap(), jump: button('Jump to latest') !== undefined };
  }
  const key = (name: string) => new KeyboardEvent('keydown', { key: name });
  const wheel = (deltaY: number) => new WheelEvent('wheel', { deltaY });

  it.each([
    ['PageUp', key('PageUp')],
    ['Home', key('Home')],
    ['ArrowUp', key('ArrowUp')],
    ['a wheel up', wheel(-100)],
    ['a move of a finger', new Event('touchmove')],
  ])('just after %s takes the reader nowhere', async (_, input) => {
    expect(await answered([input], 100)).toEqual({ moved: 0, gap: 200, jump: true });
  });

  it.each([
    ['PageUp a while ago', [key('PageUp')], 200],
    ['PageUp and End', [key('PageUp'), key('End')], 0],
    ['PageDown', [key('PageDown')], 0],
    ['a wheel down', [wheel(100)], 0],
    ['a wheel that zooms', [Object.assign(wheel(-100), { ctrlKey: true })], 0],
  ])('after %s is followed', async (_, inputs, wait) => {
    expect(await answered(inputs, wait)).toEqual({ moved: -200, gap: 0, jump: false });
  });
});

describe('a reader further up', () => {
  it('is moved by nothing at the foot, until they jump to the latest', async () => {
    const work = session(12);
    const { box, size, poll, scrollTo, frame, at, gap, button } = await panel(work);
    scrollTo(300);
    const was = at(10);
    work.answer(12);
    await poll();
    size.foot = 300;
    frame();
    expect(at(10)).toBe(was);
    const jump = button('Jump to latest')!;
    jump.focus();
    jump.click();
    frame();
    expect(gap()).toBe(0);
    expect(button('Jump to latest')).toBeUndefined();
    expect(document.activeElement).toBe(box);
    work.answer(12);
    await poll();
    expect(gap()).toBe(0);
  });

  it('is not at the newest output because the conversation got shorter', async () => {
    const work = session(12);
    const { box, size, frame, poll, scrollTo, gap, button } = await panel(work);
    size.foot = 300;
    frame();
    scrollTo(950);
    // What is at the foot folds, and the browser scrolls back to the end there is now.
    size.foot = 0;
    frame();
    expect(gap()).toBe(0);
    expect(button('Jump to latest')).toBeDefined();
    // Once there is more again it has them where they were, and nothing takes them on.
    work.answer(12);
    await poll();
    expect(box.scrollTop).toBe(950);
    expect(button('Jump to latest')).toBeDefined();
  });

  it('follows the latest once they ask for it, though it is in view already', async () => {
    const work = session(12);
    const { size, frame, poll, scrollTo, gap, button } = await panel(work);
    size.foot = 300;
    frame();
    scrollTo(950);
    size.foot = 0;
    frame();
    // Nothing scrolls, so no event of the page's tells of it.
    button('Jump to latest')!.click();
    flushSync();
    expect(button('Jump to latest')).toBeUndefined();
    work.answer(12);
    await poll();
    expect(gap()).toBe(0);
  });

  it('loses no run as another starts, until they follow again', async () => {
    const work = session(12);
    const { poll, scrollTo, at, gap, runs, button } = await panel(work);
    scrollTo(300);
    const was = at(10);
    work.start(13);
    work.answer(13);
    await poll();
    expect(runs()).toEqual([8, 9, 10, 11, 12, 13].map(runName));
    expect(at(10)).toBe(was);
    button('Jump to latest')!.click();
    await poll();
    expect(runs()).toEqual([9, 10, 11, 12, 13].map(runName));
    expect(gap()).toBe(0);
  });

  it('keeps their place if they scroll up just as the oldest run leaves', async () => {
    const work = session(12);
    const { settle, scrollTo, at, runs } = await panel(work);
    let go!: () => void;
    work.gate = new Promise((resolve) => (go = resolve));
    work.start(13);
    await vi.advanceTimersByTimeAsync(1500);
    scrollTo(300);
    const was = at(10);
    go();
    await settle();
    expect(runs()).toEqual([9, 10, 11, 12, 13].map(runName));
    expect(at(10)).toBe(was);
  });

  it('goes to the latest with End, and on following it', async () => {
    const { box, size, frame, scrollTo, gap } = await panel(session(12));
    scrollTo(100);
    const taken = (target: Element, more: KeyboardEventInit = {}) =>
      !target.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'End', bubbles: true, cancelable: true, ...more }),
      );
    // To select text, or in something the conversation holds, the key is the browser's.
    expect(taken(box, { shiftKey: true })).toBe(false);
    expect(taken(box.querySelector('li')!)).toBe(false);
    expect(taken(box, { key: 'PageDown' })).toBe(false);
    expect(taken(box)).toBe(true);
    size.foot = 300;
    frame();
    expect(gap()).toBe(0);
  });
});

describe('a reader who opens another page', () => {
  let end: () => void;
  beforeEach(() => {
    history.replaceState(null, '', '#/session');
    end = places.follow(() => {});
  });
  afterEach(() => {
    followLink('#/');
    end();
  });
  function leave({ component, target }: Awaited<ReturnType<typeof panel>>): void {
    followLink('#/evidence');
    mounted.splice(mounted.indexOf(component), 1);
    unmount(component);
    target.remove();
  }
  /** Runs 6 to 15 of a session, five of them earlier ones, and question 10 on screen. */
  async function reading() {
    const work = session(15);
    const first = await panel(work);
    first.button('Show earlier messages')!.click();
    await first.settle();
    first.scrollTo(700);
    expect(first.at(10)).toBe(100);
    return { work, first };
  }
  const wheel = (deltaY: number, deltaX = 0) => new WheelEvent('wheel', { deltaY, deltaX });

  it('is where they were on Back, whatever came meanwhile', async () => {
    const { work, first } = await reading();
    leave(first);
    work.answer(15);
    work.start(16);
    history.back();
    const { box, size, frame, poll, runs, at, gap, button } = await panel(work);
    expect(runs()).toEqual([6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16].map(runName));
    expect(at(10)).toBe(100);
    expect(button('Jump to latest')).toBeDefined();
    // Cards and pictures above take their heights, a swipe to go back runs out, more comes.
    size.message.set(7, 300);
    frame();
    box.dispatchEvent(wheel(2, -60));
    size.message.set(8, 300);
    frame();
    work.answer(16);
    await poll();
    expect(at(10)).toBe(100);
    button('Jump to latest')!.click();
    frame();
    expect(gap()).toBe(0);
  });

  it('is taken nowhere once they go on from there', async () => {
    const { work, first } = await reading();
    leave(first);
    history.back();
    const { box, size, frame, at } = await panel(work);
    box.dispatchEvent(wheel(100));
    size.message.set(7, 300);
    frame();
    expect(at(10)).toBe(400);
  });

  it('follows the newest output on Back if they did, with the earlier ones shown', async () => {
    const { work, first } = await reading();
    first.button('Jump to latest')!.click();
    first.frame();
    leave(first);
    work.answer(15);
    history.back();
    const { poll, runs, gap, button } = await panel(work);
    expect(runs()).toEqual([6, 7, 8, 9, 10, 11, 12, 13, 14, 15].map(runName));
    expect(gap()).toBe(0);
    expect(button('Jump to latest')).toBeUndefined();
    work.answer(15);
    await poll();
    expect(gap()).toBe(0);
  });

  it('finds the newest output when they follow a link to the session', async () => {
    const { work, first } = await reading();
    leave(first);
    followLink('#/session');
    const { runs, gap } = await panel(work);
    expect(runs()).toEqual([11, 12, 13, 14, 15].map(runName));
    expect(gap()).toBe(0);
  });

  it('is there, too, when they had left again or turned the wheel before it was read', async () => {
    const { work, first } = await reading();
    leave(first);
    history.back();
    work.gate = new Promise(() => {});
    leave(await panel(work));
    history.back();
    let go!: () => void;
    work.gate = new Promise((resolve) => (go = resolve));
    const { box, settle, runs, at } = await panel(work);
    expect(runs()).toEqual([]);
    box.dispatchEvent(wheel(-100));
    go();
    await settle();
    expect(at(10)).toBe(100);
  });

  it('is at the item they read once that is read, however long its run is', async () => {
    const work = session(12);
    // More than one read of the chat brings.
    work.calls(10, 6 * PAGE);
    for (let answer = 1; answer <= 4; answer++) work.answer(10, `Answer ${answer}.`);
    const first = await panel(work);
    await first.poll();
    const last = ({ box }: typeof first) =>
      [...box.querySelectorAll('.transcript > li')].find((item) =>
        item.textContent!.includes('Answer 4.'),
      );
    first.scrollTo(1000);
    expect(last(first)!.getBoundingClientRect().top - 50).toBe(200);
    leave(first);
    // Until it is read they are at what is there of the run, and may leave again.
    history.back();
    const second = await panel(work);
    expect(last(second)).toBeUndefined();
    expect(second.at(10)).toBe(200);
    leave(second);
    history.back();
    const back = await panel(work);
    await back.poll();
    expect(last(back)!.getBoundingClientRect().top - 50).toBe(200);
  });

  it('is at the outcome they read, though the notice of it told of another', async () => {
    const work = session(12);
    work.outcomes(10, 'd-1', 'd-2');
    const first = await panel(work);
    // Question 10 and the first are on screen, the second below it.
    first.scrollTo(400);
    expect(first.at(10)).toBe(0);
    expect(first.at(11)).toBe(600);
    leave(first);
    history.back();
    expect((await panel(work)).at(10)).toBe(0);
  });

  it('finds the card they read in at the top, now that it is closed again', async () => {
    const work = session(12);
    work.steps(10);
    const first = await panel(work);
    const card = ({ box }: typeof first) => box.querySelector('.work-card')!.closest('li')!;
    first.press(first.box.querySelector('.work-card > summary')!);
    first.scrollTo(900);
    expect(card(first).getBoundingClientRect().top - 50).toBe(-300);
    leave(first);
    history.back();
    expect(card(await panel(work)).getBoundingClientRect().top - 50).toBe(0);
  });
});

describe('a fold at the newest output', () => {
  it.each([600, 40])('stays where it is opened, with %i pixels in it', async (fold) => {
    const work = session(12);
    work.steps(12);
    work.answer(12);
    const { box, size, press, poll, frame, at, button } = await panel(work);
    size.fold = fold;
    const was = at(12);
    press(box.querySelector('.work-card > summary')!);
    expect(at(12)).toBe(was);
    expect(button('Jump to latest')).toBeDefined();
    // Some of what it holds is read only now, and the run goes on.
    size.fold += 300;
    frame();
    work.answer(12);
    await poll();
    expect(at(12)).toBe(was);
  });

  it('is followed past again once it is closed', async () => {
    const work = session(12);
    work.steps(12);
    const { box, size, press, poll, gap, button } = await panel(work);
    size.fold = 40;
    work.answer(12);
    await poll();
    const group = box.querySelector<HTMLElement>('.work-card > summary')!;
    press(group);
    press(group);
    expect(button('Jump to latest')).toBeUndefined();
    work.answer(12);
    await poll();
    expect(gap()).toBe(0);
  });

  it('may be the card of what the agent does now', async () => {
    const { box, press, button } = await panel(session(12));
    const card = box.querySelector<HTMLElement>('.live-head > button')!;
    press(card);
    expect(card.getAttribute('aria-expanded')).toBe('false');
    expect(button('Jump to latest')).toBeUndefined();
    press(card);
    expect(button('Jump to latest')).toBeDefined();
  });

  it('may be a button that gives way to the picture it draws', async () => {
    const work = session(12);
    work.pictures(12);
    const { press, button } = await panel(work);
    press(button('Draw this figure')!);
    expect(button('Draw this figure')).toBeUndefined();
    expect(button('Jump to latest')).toBeDefined();
  });

  it('is not a menu', async () => {
    const work = session(12);
    work.permissions.push(request(1));
    const { box, press, button } = await panel(work);
    const menu = box.querySelector<HTMLElement>('[aria-haspopup="menu"]')!;
    press(menu);
    expect(menu.getAttribute('aria-expanded')).toBe('true');
    expect(button('Jump to latest')).toBeUndefined();
  });
});

describe('a card that waits for an answer', () => {
  const allow = (box: HTMLElement) => [
    ...box.querySelectorAll<HTMLElement>('.permission button.allow'),
  ];
  const pointed = (item: HTMLElement) => {
    item.dispatchEvent(new Event('pointerdown', { bubbles: true }));
    item.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 1 }));
  };

  it('takes no press that was meant for what was there before the cards moved', async () => {
    let now = 1000;
    vi.spyOn(performance, 'now').mockImplementation(() => now);
    const work = session(12);
    work.permissions.push(request(1));
    const { box, settle } = await panel(work);
    now += 5000;
    work.permissions.push(request(2), request(3));
    await vi.advanceTimersByTimeAsync(2000);
    await settle();
    expect(allow(box)).toHaveLength(3);
    now += 499;
    pointed(allow(box)[2]!);
    await settle();
    expect(work.sent).toHaveLength(0);
    // A key's press answers the card that has the focus.
    allow(box)[2]!.click();
    await settle();
    expect(work.sent).toHaveLength(1);
    // That card has gone, and the second press of a double click answers no other.
    now += 499;
    pointed(allow(box)[1]!);
    await settle();
    expect(work.sent).toHaveLength(1);
    now += 1;
    pointed(allow(box)[1]!);
    await settle();
    expect(work.sent).toHaveLength(2);
  });

  it('takes a press begun before the cards moved', async () => {
    let now = 1000;
    vi.spyOn(performance, 'now').mockImplementation(() => now);
    const work = session(12);
    work.permissions.push(request(1));
    const { box, settle } = await panel(work);
    now += 5000;
    // The press begins, and a second request arrives before the reader lets go.
    allow(box)[0]!.dispatchEvent(new Event('pointerdown', { bubbles: true }));
    now += 100;
    work.permissions.push(request(2));
    await vi.advanceTimersByTimeAsync(2000);
    await settle();
    now += 100;
    allow(box)[0]!.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 1 }));
    await settle();
    expect(work.sent).toHaveLength(1);
  });

  it('takes a press whose beginning it never saw', async () => {
    const work = session(12);
    work.permissions.push(request(1));
    const { box, settle } = await panel(work);
    allow(box)[0]!.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 1 }));
    await settle();
    expect(work.sent).toHaveLength(1);
  });

  it('takes no press meant for what a waiting message pushed down', async () => {
    let now = 1000;
    vi.spyOn(performance, 'now').mockImplementation(() => now);
    const work = session(12);
    work.permissions.push(request(1));
    const { box, settle } = await panel(work);
    now += 5000;
    // A message of the user's waits above the cards, and moves them.
    work.queue(13);
    await vi.advanceTimersByTimeAsync(2000);
    await settle();
    now += 100;
    pointed(allow(box)[0]!);
    await settle();
    expect(work.sent).toHaveLength(0);
  });

  it('stays answered when the next read of the requests fails', async () => {
    const work = session(12);
    work.permissions.push(request(1));
    const { box, settle } = await panel(work);
    allow(box)[0]!.click();
    await settle();
    expect(work.sent).toHaveLength(1);
    expect(allow(box)).toHaveLength(0);
    // The workspace still lists it, and the read that would say otherwise fails.
    work.failRequests = true;
    await vi.advanceTimersByTimeAsync(2000);
    await settle();
    expect(allow(box)).toHaveLength(0);
  });

  it('is not back while the requests are read again', async () => {
    const work = session(12);
    work.permissions.push(request(1));
    const { box, settle } = await panel(work);
    allow(box)[0]!.click();
    await settle();
    expect(allow(box)).toHaveLength(0);
    work.permissions.length = 0;
    vi.advanceTimersByTime(2000);
    flushSync();
    expect(allow(box)).toHaveLength(0);
  });
});

it('says beside the message box that it cannot be read, wherever the reader is', async () => {
  const { target, box, poll } = await panel(session(12));
  vi.mocked(fetch).mockImplementation(async () => new Response('{}', { status: 503 }));
  await poll();
  const words = 'Chat views unavailable. What is shown is from an earlier read.';
  expect(target.querySelector('.chat-composer')!.textContent).toContain(words);
  expect(box.textContent).not.toContain(words);
});

describe('the earlier runs', () => {
  it('come in above what the reader is reading', async () => {
    const work = session(12);
    const { box, size, settle, frame, scrollTo, at, runs, button } = await panel(work);
    scrollTo(0);
    const was = at(8);
    // The run going writes meanwhile: what comes at the foot moves nothing either.
    work.answer(12);
    button('Show earlier messages')!.click();
    flushSync();
    expect(button('Reading earlier messages…')).toBeDefined();
    await settle();
    expect(runs()).toEqual([3, 4, 5, 6, 7, 8, 9, 10, 11, 12].map(runName));
    expect(at(8)).toBe(was);
    expect(button('Show earlier messages')!.textContent).toContain('2 exchanges');
    // A card in the runs added is read later, and then takes its height.
    size.message.set(7, 150);
    frame();
    expect(at(8)).toBe(was);
    // So it stays when the browser has scrolled for a part of that already.
    size.message.set(7, 250);
    box.scrollTop += 40;
    frame();
    expect(at(8)).toBe(was);
    // Once they scroll, the place is theirs again.
    scrollTo(0);
    size.message.set(7, 50);
    frame();
    expect(box.scrollTop).toBe(0);
  });

  it('leave the lowest item on screen where it is, though one above it grows', async () => {
    const { size, settle, frame, scrollTo, at, button } = await panel(session(12));
    scrollTo(0);
    expect(at(9)).toBe(200);
    button('Show earlier messages')!.click();
    await settle();
    size.message.set(8, 150);
    frame();
    expect(at(9)).toBe(200);
  });

  it('keep the place in a message that one of them shows instead', async () => {
    const work = session(12);
    // The ninth run resumed the seventh and restates its task, which fills the screen, with
    // a message sent since.
    work.restate(9, 7, 8);
    const { size, frame, settle, scrollTo, at, runs, button } = await panel(work);
    size.message.set(7, 1000);
    frame();
    scrollTo(700);
    expect(at(7)).toBe(-300);
    button('Show earlier messages')!.click();
    await settle();
    expect(runs()).toContain(runName(7));
    expect(at(7)).toBe(-300);
  });

  it.each(['wheel', 'touchmove', 'keydown', 'pointerdown'])(
    'give the place up at once for a %s, though the page grows meanwhile',
    async (input) => {
      const { box, size, settle, frame, scrollTo, at, button } = await panel(session(12));
      scrollTo(0);
      button('Show earlier messages')!.click();
      await settle();
      expect(at(8)).toBe(0);
      box.dispatchEvent(new Event(input));
      box.scrollTop -= 100;
      size.message.set(7, 150);
      frame();
      expect(at(8)).toBe(250);
    },
  );

  it('give the place up for a fold the reader opens there', async () => {
    const work = session(12);
    work.steps(8);
    const { box, size, settle, frame, scrollTo, press, at, button } = await panel(work);
    size.view = 600;
    frame();
    scrollTo(0);
    button('Show earlier messages')!.click();
    await settle();
    expect(at(8)).toBe(0);
    press(box.querySelector(`[data-run="${runName(8)}"] summary`)!);
    expect(at(8)).toBe(0);
  });

  it('keep the place in a conversation hardly taller than its box, too', async () => {
    const { size, frame, settle, scrollTo, at, button } = await panel(session(12));
    size.view = 1150; // 50 less than the five runs and the card of the one going
    frame();
    scrollTo(10);
    button('Show earlier messages')!.click();
    await settle();
    expect(at(8)).toBe(-10);
  });

  it('keep the place over the several reads of a long run', async () => {
    const work = session(12);
    for (let part = 0; part < 3; part++) {
      work.calls(7, 5 * PAGE);
      work.answer(7);
    }
    const { box, settle, frame, scrollTo, at, button } = await panel(work);
    scrollTo(100);
    button('Show earlier messages')!.click();
    await settle();
    const shown = () => box.querySelectorAll(`[data-run="${runName(7)}"] li`).length;
    const first = shown();
    expect(at(8)).toBe(-100);
    scrollTo(box.scrollTop + 30);
    // The two reads left may well come before the browser draws again.
    await vi.advanceTimersByTimeAsync(3100);
    frame();
    expect(shown()).toBe(first + 2);
    expect(at(8)).toBe(-130);
  });

  it('keep selected text in place, which a jump to the latest leaves behind', async () => {
    const work = session(12);
    const { size, frame, poll, settle, scrollTo, at, gap, select, button } = await panel(work);
    scrollTo(0);
    select(8);
    button('Show earlier messages')!.click();
    await settle();
    expect(at(8)).toBe(0);
    // Neither the selection nor the place kept holds the page there after the jump, though
    // a card in the runs added takes its height at that moment.
    button('Jump to latest')!.click();
    size.message.set(7, 150);
    frame();
    expect(gap()).toBe(0);
    work.answer(12);
    await poll();
    expect(gap()).toBe(0);
  });

  it('take a press while others are read, and leave the keyboard its place', async () => {
    const { box, settle, scrollTo, runs, button } = await panel(session(17));
    scrollTo(0);
    const focus = vi.spyOn(box, 'focus');
    const earlier = button('Show earlier messages')!;
    earlier.focus();
    earlier.click();
    flushSync();
    earlier.click();
    await settle();
    expect(runs()).toHaveLength(15);
    expect(document.activeElement).toBe(earlier);
    earlier.click();
    await settle();
    // The first run shows: the button is gone, and the focus is on the conversation.
    expect(runs()).toHaveLength(17);
    expect(button('Show earlier messages')).toBeUndefined();
    expect(document.activeElement).toBe(box);
    expect(focus.mock.calls).toEqual([[{ preventScroll: true }]]);
  });

  it('are being read until the first of them is, to its end', async () => {
    const work = session(8);
    work.calls(1, 5 * PAGE);
    work.answer(1);
    const { target, box, settle, poll, button } = await panel(work);
    const earlier = button('Show earlier messages')!;
    earlier.focus();
    earlier.click();
    await settle();
    expect(target.textContent).toContain('Question 1');
    expect(button('Reading earlier messages…')).toBe(earlier);
    expect(document.activeElement).toBe(earlier);
    await poll();
    expect(button('Reading earlier messages…')).toBeUndefined();
    expect(button('Show earlier messages')).toBeUndefined();
    expect(document.activeElement).toBe(box);
  });

  it('go where a screen reader reads nothing out', async () => {
    const work = session(12);
    // What would speak up by itself elsewhere: a finding that cannot be read, a held
    // message, and words that hide something.
    work.findings(7, 'lost');
    const held = { state: 'held', reason: 'interrupted', release: 'tree_resume' } as const;
    Object.assign(work.messages[5]!, held);
    work.answer(5, 'a\u202eb');
    const { box, settle, poll, button } = await panel(work);
    // The part they go in is there before they are: what is added to the log itself is read.
    const quiet = box.querySelector('[aria-live="off"]')!;
    button('Show earlier messages')!.click();
    flushSync();
    expect(box.closest('[aria-live]')).toBeNull();
    await settle();
    await poll();
    const runs = (part: Element) => part.querySelectorAll('.transcript').length;
    expect(box.querySelector('[aria-live="off"]')).toBe(quiet);
    expect([runs(quiet), runs(box)]).toEqual([5, 10]);
    expect(quiet.textContent).not.toContain('Question 8');
    expect(quiet.textContent).toContain('It could not be read');
    expect(quiet.textContent).toContain('Held: ');
    expect(quiet.textContent).toContain('⟦U+202E⟧');
    expect(quiet.querySelector('[role="status"], [role="alert"], [aria-live]')).toBeNull();
  });

  it("leave the newest run's findings the ones read again", async () => {
    const work = session(12);
    for (let run = 3; run <= 7; run++)
      work.findings(run, ...Array.from({ length: 5 }, (_, index) => `f${run}-${index}`));
    work.findings(12, 'newest');
    const { settle, poll, button } = await panel(work);
    button('Show earlier messages')!.click();
    await settle();
    await poll();
    expect(work.read).toContain('f3-0');
    work.read.length = 0;
    await poll();
    expect(work.read).toContain('newest');
    expect(work.read).not.toContain('f3-0');
  });
});

it('makes no transcript again at a poll that brings nothing', async () => {
  const work = session(12);
  work.restate(10, 9);
  work.ask(11);
  work.ask(12, 'open');
  const { poll, settle, button } = await panel(work);
  button('Show earlier messages')!.click();
  await settle();
  const made = vi.mocked(foldTranscript).mock.calls.length;
  await poll();
  expect(foldTranscript).toHaveBeenCalledTimes(made);
  // New output makes its own run's again, and that of the run that restates a message, which
  // depends on what the others show; not the eight others'.
  work.answer(12);
  await poll();
  expect(foldTranscript).toHaveBeenCalledTimes(made + 2);
});

it('listens to nothing once it is gone', async () => {
  const { component, box, watched } = await panel(session(12));
  expect(watched.size).toBe(2);
  mounted.splice(mounted.indexOf(component), 1);
  unmount(component);
  expect(watched.size).toBe(0);
  const end = new KeyboardEvent('keydown', { key: 'End', cancelable: true });
  expect(box.dispatchEvent(end)).toBe(true);
});
