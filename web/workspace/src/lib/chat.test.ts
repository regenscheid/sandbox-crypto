// SPDX-License-Identifier: MIT
import { createRawSnippet } from 'svelte';
import { render } from 'svelte/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ChatRun from '../views/ChatRun.svelte';
import ChatWaiting from '../views/ChatWaiting.svelte';
import type { EnvironmentState, EventPage, HeldRequest, MessageListing } from './api-types';
import { ApiError } from './http';
import {
  blockedText,
  CONTINUATION_AUTHOR,
  heldWith,
  isContinuation,
  chatEntries,
  ChatFeed,
  foldText,
  forgetMessage,
  HELD_EVERY,
  INTERRUPTED_POLLS,
  MAX_MESSAGE_BYTES,
  MAX_RUNS,
  messageBytes,
  messageState,
  PAGE,
  pendingMessages,
  requestState,
  retryText,
  settleable,
  shownMessages,
  startedBy,
  placeQuestions,
  sendMessage,
  startingText,
  stoppedText,
  thinking,
  tokensText,
  type ChatMessage,
  type RunEvent,
} from './chat';

/**
 * A message as the server lists it, seen by run `seen`: `run` names the run that delivered
 * it, and `offered` the one that last offered it, so a held or queued message has no `run`.
 */
const message = (
  number: number,
  state: ChatMessage['state'],
  seen: string | null = null,
): ChatMessage => ({
  message_id: `m${number}`,
  pins: [],
  number,
  text: `text ${number}`,
  author: 'user',
  created_at: '2026-10-14T12:00:00Z',
  state,
  run: state === 'delivered' ? seen : null,
  offered: state === 'refused' ? null : seen,
  reason: null,
  release: null,
  root: null,
});
const event = (
  seq: number,
  kind: RunEvent['kind'],
  data: Record<string, unknown> = {},
): RunEvent => ({
  seq,
  pins: [],
  at: '2026-10-14T12:00:00Z',
  kind,
  data,
});

/** A fake server: the messages and each run's events, and every read it was asked. */
function server() {
  const state = {
    messages: [] as ChatMessage[],
    lease: null as string | null,
    service: true,
    environment: null as EnvironmentState | null,
    requests: [] as HeldRequest[],
    events: new Map<string, RunEvent[]>(),
    runState: new Map<string, EventPage['state']>(),
  };
  const asked: string[] = [];
  const reads = {
    messages: async (after: number): Promise<MessageListing> => {
      asked.push(`messages ${after}`);
      return {
        messages: state.messages.filter((item) => item.number > after).slice(0, PAGE),
        run: state.lease ? { run: state.lease, started_at: '', renewed_at: '' } : null,
        service: state.service,
        environment: state.environment,
        requests: state.requests,
      };
    },
    events: async (run: string, after: number): Promise<EventPage> => {
      asked.push(`events ${run} ${after}`);
      return {
        state: state.runState.get(run) ?? 'active',
        events: (state.events.get(run) ?? []).filter((item) => item.seq > after).slice(0, PAGE),
      };
    },
  };
  return { state, asked, reads, feed: new ChatFeed(reads) };
}

describe("a session's chat, polled", () => {
  it('reads every message once, then again only from the oldest that may still change', async () => {
    const { state, asked, feed } = server();
    state.messages = [message(1, 'delivered', 'r1'), message(2, 'queued'), message(3, 'refused')];
    state.lease = 'r1';
    await feed.read();
    state.messages[1] = message(2, 'delivered', 'r1');
    const view = await feed.read();
    expect(asked.filter((item) => item.startsWith('messages'))).toEqual([
      'messages 0',
      'messages 1',
    ]);
    expect(view.messages.map((item) => item.state)).toEqual(['delivered', 'delivered', 'refused']);
    await feed.read();
    expect(asked.at(-2)).toBe('messages 3'); // all settled: only newer ones
  });

  it("carries the worker's word on the environment while a message waits for its run", async () => {
    const { state, feed } = server();
    state.messages = [message(1, 'queued')];
    state.environment = 'creating';
    expect((await feed.read()).environment).toBe('creating');
    state.environment = null; // the server asks no more once a run holds the session
    state.lease = 'r1';
    expect((await feed.read()).environment).toBeNull();
  });

  it('keeps the environment the first page gave, when a later page has none', async () => {
    const pages = [
      {
        messages: Array.from({ length: PAGE }, (_, i) => message(i + 1, 'queued')),
        env: 'creating',
      },
      { messages: [message(PAGE + 1, 'queued')], env: null },
    ] as const;
    const feed = new ChatFeed({
      messages: async (after) => {
        const page = after === 0 ? pages[0] : pages[1];
        return {
          messages: [...page.messages],
          run: null,
          service: true,
          environment: page.env,
          requests: [],
        };
      },
      events: async () => ({ state: 'active', events: [] }),
    });
    expect((await feed.read()).environment).toBe('creating');
  });

  it('reads past a full page of messages', async () => {
    const { state, feed } = server();
    state.messages = Array.from({ length: PAGE + 3 }, (_, index) => message(index + 1, 'refused'));
    const view = await feed.read();
    expect(view.messages).toHaveLength(PAGE + 3);
  });

  it("follows the run holding the session, by its events' cursor", async () => {
    const { state, asked, feed } = server();
    state.lease = 'r1';
    state.events.set('r1', [event(1, 'started'), event(2, 'model')]);
    let view = await feed.read();
    expect(view.runs.at(-1)?.events.map((item) => item.seq)).toEqual([1, 2]);
    expect(thinking(view.runs.at(-1))).toBe(true);
    state.events.get('r1')!.push(event(3, 'assistant', { text: 'Hi', tool_calls: [] }));
    view = await feed.read();
    expect(asked.filter((item) => item.startsWith('events'))).toEqual([
      'events r1 0',
      'events r1 2',
    ]);
    expect(view.runs.at(-1)?.events.map((item) => item.seq)).toEqual([1, 2, 3]);
    expect(thinking(view.runs.at(-1))).toBe(false);
  });

  it('asks no more of a run that ended once its events are read', async () => {
    const { state, asked, feed } = server();
    state.lease = 'r1';
    state.events.set('r1', [event(1, 'started'), event(2, 'stopped', { stopped: 'answered' })]);
    state.runState.set('r1', 'ended');
    await feed.read();
    state.lease = null;
    await feed.read();
    expect(asked.filter((item) => item.startsWith('events'))).toEqual(['events r1 0']);
  });

  it('shows the newest run a message names when no run holds the session', async () => {
    const { state, feed } = server();
    state.messages = [
      message(1, 'delivered', 'r1'),
      message(2, 'held', 'r2'),
      message(3, 'queued'),
    ];
    state.runState.set('r2', 'interrupted');
    const view = await feed.read();
    expect(view.runs.map((run) => run.run)).toEqual(['r1', 'r2']);
    expect(view.runs.at(-1)).toMatchObject({ run: 'r2', state: 'interrupted' });
    expect(view.service).toBe(true);
  });

  it('reads again a run the session names before the run is known (404), and goes on', async () => {
    const { state, asked, feed } = server();
    state.lease = 'r1';
    const reads = (feed as unknown as { reads: { events: unknown } }).reads;
    const answer = reads.events as (run: string, after: number) => Promise<EventPage>;
    let known = false;
    reads.events = async (run: string, after: number) => {
      if (!known) throw new ApiError(404, 'not_found', 'no run r1');
      return answer(run, after);
    };
    const first = await feed.read();
    expect(first.runs.at(-1)).toMatchObject({ run: 'r1', events: [] });
    known = true;
    state.events.set('r1', [event(1, 'started')]);
    const second = await feed.read();
    expect(second.runs.at(-1)?.events).toEqual([event(1, 'started')]);
    expect(asked.filter((item) => item.startsWith('events'))).toEqual(['events r1 0']);
  });

  it('keeps showing a run the user cancelled, whose message is now held', async () => {
    const { state, feed } = server();
    state.messages = [message(1, 'delivered', 'r1'), message(2, 'queued', 'r2')];
    state.events.set('r1', [event(1, 'started'), event(2, 'stopped', { stopped: 'answered' })]);
    state.runState.set('r1', 'ended');
    state.lease = 'r2';
    state.events.set('r2', [event(1, 'started'), event(2, 'model', { turn: 1 })]);
    await feed.read();
    state.messages = [message(1, 'delivered', 'r1'), message(2, 'held', 'r2')];
    state.events.get('r2')!.push(event(3, 'stopped', { stopped: 'cancelled' }));
    state.runState.set('r2', 'ended');
    state.lease = null;
    const view = await feed.read();
    expect(view.runs.map((run) => run.run)).toEqual(['r1', 'r2']);
    expect(view.runs.at(-1)?.events.at(-1)?.kind).toBe('stopped');
  });

  it("reads a run's last answer before the next run is shown below it", async () => {
    const { state, feed } = server();
    state.messages = [message(1, 'queued', 'r1')];
    state.lease = 'r1';
    state.events.set('r1', [event(1, 'started'), event(2, 'user', { message_id: 'm1' })]);
    await feed.read();
    // Between two polls r1 answers and ends, and the next message starts r2.
    state.events
      .get('r1')!
      .push(
        event(3, 'assistant', { text: 'answer 1' }),
        event(4, 'stopped', { stopped: 'answered' }),
      );
    state.runState.set('r1', 'ended');
    state.messages = [message(1, 'delivered', 'r1'), message(2, 'queued', 'r2')];
    state.lease = 'r2';
    state.events.set('r2', [event(1, 'started')]);
    const view = await feed.read();
    expect(view.runs.map((run) => [run.run, run.events.length])).toEqual([
      ['r1', 4],
      ['r2', 1],
    ]);
  });

  it(`shows at most ${MAX_RUNS} runs, the newest`, async () => {
    const { state, feed } = server();
    state.messages = Array.from({ length: MAX_RUNS + 2 }, (_, index) =>
      message(index + 1, 'delivered', `r${index + 1}`),
    );
    const view = await feed.read();
    expect(view.runs.map((run) => run.run)).toEqual(
      Array.from({ length: MAX_RUNS }, (_, index) => `r${index + 3}`),
    );
  });

  it('stops asking, a few polls later, of a run that lost its lease without ending', async () => {
    const { state, asked, feed } = server();
    state.messages = [message(1, 'queued', 'r1')];
    state.lease = 'r1';
    state.events.set('r1', [event(1, 'started')]);
    await feed.read();
    state.lease = null;
    state.runState.set('r1', 'interrupted');
    for (let poll = 0; poll < INTERRUPTED_POLLS + 2; poll++) await feed.read();
    expect(asked.filter((item) => item.startsWith('events'))).toHaveLength(1 + INTERRUPTED_POLLS);
  });

  it('does not keep reading held messages, until asked to after a resume or a message', async () => {
    const { state, asked, feed } = server();
    state.messages = [message(1, 'held', 'r1'), message(2, 'delivered', 'r2')];
    state.runState.set('r1', 'ended');
    state.runState.set('r2', 'ended');
    await feed.read();
    await feed.read();
    feed.recheck();
    await feed.read();
    expect(asked.filter((item) => item.startsWith('messages'))).toEqual([
      'messages 0',
      'messages 2',
      'messages 0',
    ]);
  });

  it('shows the same newest runs on every poll, without reading older ones again', async () => {
    const { state, asked, feed } = server();
    for (let n = 1; n <= MAX_RUNS + 2; n++) {
      state.messages.push(message(n, 'delivered', `r${n}`));
      state.events.set(`r${n}`, [
        event(1, 'started'),
        event(2, 'stopped', { stopped: 'answered' }),
      ]);
      state.runState.set(`r${n}`, 'ended');
    }
    state.lease = null;
    const newest = Array.from({ length: MAX_RUNS }, (_, index) => `r${index + 3}`);
    for (let poll = 0; poll < 4; poll++)
      expect((await feed.read()).runs.map((run) => run.run)).toEqual(newest);
    // Each shown run was read once, to its end; the two older ones never.
    expect(asked.filter((item) => item.startsWith('events')).sort()).toEqual(
      newest.map((run) => `events ${run} 0`).sort(),
    );
  });

  it('keeps the active run in the window, with its Cancel and thinking, beside older runs', async () => {
    const { state, feed } = server();
    for (let n = 1; n <= MAX_RUNS + 1; n++) {
      state.messages.push(message(n, 'delivered', `r${n}`));
      state.runState.set(`r${n}`, 'ended');
    }
    state.messages.push(message(MAX_RUNS + 2, 'queued', 'live'));
    state.lease = 'live';
    state.events.set('live', [event(1, 'started'), event(2, 'model', { turn: 1 })]);
    for (let poll = 0; poll < 3; poll++) {
      const view = await feed.read();
      expect(view.runs.at(-1)?.run).toBe('live');
      expect(thinking(view.runs.at(-1))).toBe(true);
    }
  });

  it('after a reload, shows a run that was cancelled before answering, from what it was offered', async () => {
    const { state, feed } = server();
    state.messages = [message(1, 'delivered', 'r1'), message(2, 'held', 'r2')];
    state.events.set('r1', [event(1, 'started'), event(2, 'stopped', { stopped: 'answered' })]);
    state.events.set('r2', [event(1, 'started'), event(2, 'stopped', { stopped: 'cancelled' })]);
    state.runState.set('r1', 'ended');
    state.runState.set('r2', 'ended');
    const view = await feed.read(); // a fresh feed, as after a reload
    expect(view.runs.map((run) => run.run)).toEqual(['r1', 'r2']);
  });

  it("reads the stopped event the service writes after a dead run's lease expires", async () => {
    const { state, feed } = server();
    state.messages = [message(1, 'queued', 'r1')];
    state.lease = 'r1';
    state.events.set('r1', [event(1, 'started'), event(2, 'model')]);
    await feed.read();
    state.lease = null;
    state.runState.set('r1', 'interrupted');
    await feed.read();
    state.events.get('r1')!.push(event(3, 'stopped', { stopped: 'interrupted' }));
    state.runState.set('r1', 'ended');
    state.messages = [message(1, 'held', 'r1')];
    const view = await feed.read();
    expect(view.runs[0]?.events.at(-1)?.kind).toBe('stopped');
  });

  it('sees, after a while, a held message another tab resumed', async () => {
    const { state, feed } = server();
    state.messages = [message(1, 'held', 'r1')];
    state.runState.set('r1', 'ended');
    await feed.read();
    state.messages = [message(1, 'queued', 'r1')]; // resumed elsewhere
    let view = await feed.read();
    for (let poll = 2; poll <= HELD_EVERY; poll++) view = await feed.read();
    expect(view.messages[0]?.state).toBe('queued');
  });

  it('moves to a new run once it holds the session', async () => {
    const { state, feed } = server();
    state.lease = 'r1';
    await feed.read();
    state.lease = 'r2';
    state.events.set('r2', [event(1, 'started')]);
    const view = await feed.read();
    expect(view.runs.at(-1)).toMatchObject({ run: 'r2', events: [event(1, 'started')] });
  });
});

describe('the earlier runs of a conversation', () => {
  const runName = (number: number) => `r${String(number).padStart(2, '0')}`;
  const names = (from: number, to: number) =>
    Array.from({ length: to - from + 1 }, (_, index) => runName(from + index));

  /** A session of `count` answered runs, one message each. */
  function session(count: number) {
    const made = server();
    for (let number = 1; number <= count; number++) {
      const run = runName(number);
      made.state.messages.push(message(number, 'delivered', run));
      made.state.events.set(run, [
        event(1, 'started'),
        event(2, 'user', { message_id: `m${number}` }),
        event(3, 'stopped', { stopped: 'answered' }),
      ]);
      made.state.runState.set(run, 'ended');
    }
    return made;
  }

  it(`adds the ${MAX_RUNS} runs before the oldest shown, and then keeps that one`, async () => {
    const { state, feed } = session(12);
    let view = await feed.read();
    expect(view.runs.map((run) => run.run)).toEqual(names(8, 12));
    expect([view.earlier, view.opened]).toEqual([7, 0]);
    feed.showEarlier();
    view = await feed.read();
    expect(view.runs.map((run) => run.run)).toEqual(names(3, 12));
    expect([view.earlier, view.opened]).toEqual([2, 5]);
    // A run starting no longer pushes the oldest shown out of the window.
    state.messages.push(message(13, 'queued', 'r13'));
    state.lease = 'r13';
    state.events.set('r13', [event(1, 'started')]);
    view = await feed.read();
    expect(view.runs.map((run) => run.run)).toEqual([...names(3, 12), 'r13']);
    expect([view.earlier, view.opened]).toEqual([2, 5]);
  });

  it('takes no run away from a reader further up, until they are back', async () => {
    const { state, reads } = session(12);
    let further = false;
    const feed = new ChatFeed(reads, () => further);
    const shown = async () => (await feed.read()).runs.map((run) => run.run);
    expect(await shown()).toEqual(names(8, 12));
    further = true;
    for (let number = 13; number <= 14; number++) {
      state.messages.push(message(number, 'delivered', runName(number)));
      state.events.set(runName(number), [event(1, 'started')]);
      expect(await shown()).toEqual(names(8, number));
    }
    // None they asked for, so the newest are all there is to see again.
    further = false;
    const view = await feed.read();
    expect(view.runs.map((run) => run.run)).toEqual(names(10, 14));
    expect([view.earlier, view.opened]).toEqual([9, 0]);
  });

  it('gives a reader further up another run for one that is no longer named', async () => {
    const { state, reads } = session(12);
    state.messages[11] = message(12, 'held', 'r12');
    const feed = new ChatFeed(reads, () => true);
    expect((await feed.read()).runs.map((run) => run.run)).toEqual(names(8, 12));
    // Sent again, the message leaves the run it was offered to.
    state.messages[11] = message(12, 'queued');
    feed.recheck();
    expect((await feed.read()).runs.map((run) => run.run)).toEqual(names(7, 11));
  });

  it('keeps the runs shown when the session no longer names the oldest', async () => {
    const { state, feed } = session(12);
    state.messages[2] = message(3, 'held', 'r03');
    state.events.set(
      'r03',
      Array.from({ length: 5 * PAGE + 1 }, (_, index) => event(index + 1, 'model')),
    );
    await feed.read();
    feed.showEarlier();
    const opened = await feed.read();
    expect(opened.runs.map((run) => run.run)).toEqual(names(3, 12));
    expect(opened.reading).toBe(true);
    // Sent again, the message leaves the run it was offered to, which nothing else names.
    state.messages[2] = message(3, 'queued');
    feed.recheck();
    const view = await feed.read();
    expect(view.runs.map((run) => run.run)).toEqual(names(4, 12));
    expect([view.earlier, view.opened, view.reading]).toEqual([2, 4, false]);
  });

  it('shows the runs a reader left again, and the ones begun since', async () => {
    const { reads } = session(14);
    const shown = async (from: string, opened: number, further: boolean) => {
      const feed = new ChatFeed(reads, () => further, { from, opened });
      const { runs, ...view } = await feed.read();
      return [runs.map((run) => run.run), view.earlier, view.opened, view.reading];
    };
    // Five of them earlier ones, wherever the reader was.
    for (const further of [true, false])
      expect(await shown('r03', 5, further)).toEqual([names(3, 14), 2, 5, false]);
    // None they asked for: they keep what they read further up, and else see the newest.
    expect(await shown('r08', 0, true)).toEqual([names(8, 14), 7, 0, false]);
    expect(await shown('r08', 0, false)).toEqual([names(10, 14), 9, 0, false]);
    // The oldest is not named any more.
    expect(await shown('gone', 5, true)).toEqual([names(10, 14), 9, 0, false]);
  });

  it('says it is reading the earlier runs a reader left, until they are read', async () => {
    const { state, reads } = session(12);
    state.events.set(
      'r07',
      Array.from({ length: 5 * PAGE + 1 }, (_, index) => event(index + 1, 'model')),
    );
    const feed = new ChatFeed(reads, () => true, { from: 'r03', opened: 5 });
    expect((await feed.read()).reading).toBe(true);
    expect((await feed.read()).reading).toBe(false);
  });

  it('adds no more and no less than that for each press', async () => {
    const { feed } = session(20);
    await feed.read();
    feed.showEarlier();
    feed.showEarlier();
    const view = await feed.read();
    expect(view.runs).toHaveLength(3 * MAX_RUNS);
    expect(view.earlier).toBe(5);
  });

  it('loses no press made while a read is under way, and counts it once', async () => {
    const { reads, feed } = session(12);
    await feed.read();
    const listing = reads.messages;
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    reads.messages = async (after) => {
      await held;
      return listing(after);
    };
    const reading = feed.read();
    feed.showEarlier();
    release();
    expect((await reading).runs).toHaveLength(2 * MAX_RUNS);
    reads.messages = listing;
    // The panel reads again at once after the press; that read adds nothing more.
    expect((await feed.read()).runs).toHaveLength(2 * MAX_RUNS);
  });

  it('says the runs it added are being read until their events are read', async () => {
    const { state, feed } = session(12);
    // One run added has more events than a single read takes.
    state.events.set(
      'r07',
      Array.from({ length: 5 * PAGE + 1 }, (_, index) => event(index + 1, 'model')),
    );
    expect((await feed.read()).reading).toBe(false);
    feed.showEarlier();
    expect((await feed.read()).reading).toBe(true);
    expect((await feed.read()).reading).toBe(false);
  });

  it('is done reading a run that has no events to read', async () => {
    const { reads, feed } = session(12);
    const events = reads.events;
    reads.events = async (run, after) => {
      if (run === 'r05') throw new ApiError(404, 'not_found', 'no events');
      return events(run, after);
    };
    await feed.read();
    feed.showEarlier();
    const view = await feed.read();
    expect(view.runs).toHaveLength(2 * MAX_RUNS);
    expect(view.reading).toBe(false);
  });

  it('reads the runs all at once, and waits for each though one fails', async () => {
    const { asked, reads, feed } = session(12);
    await feed.read();
    asked.length = 0;
    const events = reads.events;
    const waiting: (() => void)[] = [];
    reads.events = async (run, after) => {
      await new Promise<void>((resolve) => waiting.push(resolve));
      if (run === 'r05') throw new ApiError(503, 'unavailable', 'the worker is away');
      return events(run, after);
    };
    feed.showEarlier();
    const settled = vi.fn();
    const reading = feed.read().finally(settled);
    reading.catch(() => undefined);
    await vi.waitFor(() => expect(waiting).toHaveLength(MAX_RUNS));
    // The failed one is told last: a read still going would write into the next poll's.
    const [last, ...rest] = waiting;
    for (const go of rest) go();
    await new Promise((resolve) => setTimeout(resolve));
    expect(settled).not.toHaveBeenCalled();
    last!();
    await expect(reading).rejects.toThrow('the worker is away');
    // What the others wrote is kept: the next read asks only for the one that failed.
    reads.events = events;
    asked.length = 0;
    const view = await feed.read();
    expect(asked.filter((one) => one.startsWith('events'))).toEqual(['events r05 0']);
    expect(view.runs).toHaveLength(2 * MAX_RUNS);
    expect(view.reading).toBe(false);
  });

  it('gives what nothing was read of again as the same objects', async () => {
    const { state, feed } = session(6);
    const first = await feed.read();
    expect((await feed.read()).runs).toBe(first.runs);
    state.messages.push(message(7, 'queued', 'r07'));
    state.lease = 'r07';
    state.events.set('r07', [event(1, 'started')]);
    const next = await feed.read();
    expect(next.runs.at(-1)!.run).toBe('r07');
    expect(next.runs[0]).toBe(first.runs[1]);
  });

  it('shows each message once in the window it opens, however wide', async () => {
    const { state, feed } = session(7);
    // The second run resumed the first, restating its task: the chat leaves that out, so
    // the message shows in the first run alone once the window reaches it.
    state.events.set('r02', [
      event(1, 'user', { message_ids: ['m1'], text: 'text 1' }),
      event(2, 'stopped', { stopped: 'answered' }),
    ]);
    let view = await feed.read();
    expect(shownMessages(view.runs).shown.has('m1')).toBe(false);
    feed.showEarlier();
    view = await feed.read();
    expect(view.runs.map((run) => run.run)).toEqual(names(1, 7));
    const { shown, repeated } = shownMessages(view.runs);
    expect(shown.has('m1')).toBe(true);
    expect([...(repeated.get('r02') ?? [])]).toEqual([1]);
  });
});

describe('the transcript of a run', () => {
  it('says when a run was interrupted for a reason, and when its record was salvaged', () => {
    expect(
      stoppedText({
        stopped: 'interrupted',
        reason: 'environment_claim_ended',
        detail: 'its sandbox was replaced',
      }),
    ).toContain('Reason: environment claim ended: its sandbox was replaced.');
    expect(
      stoppedText({
        stopped: 'answered',
        record_salvaged: { left_out: ['delivered.jobs.1'] },
      }),
    ).toContain('kept without what did not validate (1 item)');
    const minimal = stoppedText({
      stopped: 'answered',
      record_salvaged: { left_out: ['messages'], minimal: true, notices_may_repeat: true },
    });
    expect(minimal).toContain('Only a minimal record of the run could be kept');
    expect(minimal).toContain('may come again');
  });

  it('says when the worker does not answer and when it answers again', () => {
    expect(
      chatEntries([
        event(1, 'waiting', {
          worker: 'unreachable',
          since: '2026-11-27T20:07:48+00:00',
          until: '2026-11-27T20:12:18+00:00',
        }),
        event(2, 'waiting', { worker: null }),
      ]),
    ).toEqual([
      {
        kind: 'note',
        seq: 1,
        text: 'The worker does not answer since 20:07:48 UTC; the run waits for it until 20:12:18 UTC, then stops and resumes once the worker is back.',
        problem: true,
      },
      { kind: 'note', seq: 2, text: 'The worker answers again; the run goes on.', problem: false },
    ]);
  });

  it('shows the start and end of a parent waiting for delegated work', () => {
    expect(
      chatEntries([
        event(1, 'waiting', { delegation_ids: ['d1', 'd2'], mode: 'all' }),
        event(2, 'waiting', { delegation_ids: null, mode: null }),
      ]),
    ).toEqual([
      {
        kind: 'note',
        seq: 1,
        text: 'Waiting for delegated work: d1, d2.',
        problem: false,
        background: { event: 'wait', what: 'delegations', ids: ['d1', 'd2'], mode: 'all' },
      },
      {
        kind: 'note',
        seq: 2,
        text: 'The wait for delegated work ended.',
        problem: false,
        background: { event: 'wait', what: 'delegations', ids: null, mode: null },
      },
    ]);
  });

  it("shows a root's soft-cap check-in notice in its own words (D102)", () => {
    const said = 'The research reached a soft cost check-in and continues; nothing was stopped.';
    expect(
      chatEntries([event(1, 'notice', { source: 'resources', ids: ['resource-1'], text: said })]),
    ).toEqual([{ kind: 'note', seq: 1, text: said, problem: false }]);
  });

  it('shows no notice recorded only to be counted, nor a model profile', () => {
    const entries = chatEntries([
      event(1, 'notice', { source: 'plans', ids: [], framing: 'sandbox-notice-plans-3' }),
      event(2, 'notice', { source: 'review-counts', ids: [] }),
      event(3, 'model_profile', { source: 'model_profile', kind: 'main' }),
      event(4, 'notice', { source: 'jobs', ids: ['j1'] }),
    ]);
    expect(entries.map((entry) => entry.seq)).toEqual([4]);
  });

  it('shows the plans notice that carried the run past an answer', () => {
    const said = 'The agent answered while the session plan has steps it can still work.';
    const entries = chatEntries([
      event(1, 'notice', { source: 'plans', ids: [], framing: 'sandbox-notice-plans-3' }),
      event(2, 'notice', { source: 'plans', ids: ['plan-open-0123456789abcdef'], text: said }),
    ]);
    expect(entries).toEqual([{ kind: 'note', seq: 2, text: said, problem: false }]);
  });

  it('shows what each event says, as text', () => {
    const entries = chatEntries([
      event(1, 'started', { run_id: 'r1', message_ids: ['m1'] }),
      event(2, 'user', { message_id: 'm1', text: '<b>What</b> is $x$?' }),
      event(3, 'model', { turn: 1 }),
      event(4, 'assistant', {
        text: 'Let me check.',
        tool_calls: [{ id: 'c1', name: 'python', arguments: '{"code": "1"}' }],
        usage: { model: 'model-a', input_tokens: 1200, output_tokens: 34 },
      }),
      event(5, 'tool', {
        name: 'python',
        result: '1',
        outcome: { state: 'succeeded', error: null, exit_code: 0 },
      }),
      event(6, 'notice', { source: 'jobs', ids: ['j1'] }),
      event(7, 'waiting', { job_ids: ['j1'], mode: 'all' }),
      event(8, 'waiting', { job_ids: null, mode: null }),
      event(9, 'stopped', { stopped: 'answered', failure: null }),
    ]);
    expect(entries).toEqual([
      { kind: 'started', seq: 1, text: 'Run r1 started, answering 1 message.' },
      {
        kind: 'user',
        seq: 2,
        text: '<b>What</b> is $x$?',
        pins: [],
        message: 'm1',
        messages: ['m1'],
      },
      {
        kind: 'assistant',
        seq: 4,
        text: 'Let me check.',
        pins: [],
        calls: [{ id: 'c1', name: 'python', arguments: '{"code": "1"}' }],
        usage: 'model-a: 1,200 input and 34 output tokens',
      },
      {
        kind: 'tool',
        seq: 5,
        call: '',
        name: 'python',
        outcome: 'succeeded, exit code 0',
        result: '1',
      },
      {
        kind: 'note',
        seq: 6,
        text: 'Notices from jobs: j1.',
        problem: false,
        background: { event: 'notice', what: 'jobs', ids: ['j1'] },
      },
      {
        kind: 'note',
        seq: 7,
        text: 'Waiting for all of jobs j1.',
        problem: false,
        background: { event: 'wait', what: 'jobs', ids: ['j1'], mode: 'all' },
      },
      {
        kind: 'note',
        seq: 8,
        text: 'The wait for jobs ended.',
        problem: false,
        background: { event: 'wait', what: 'jobs', ids: null, mode: null },
      },
      { kind: 'note', seq: 9, text: 'The run answered.', problem: false },
    ]);
  });

  it('says no state for a tool that has none to record, and what it has otherwise', () => {
    const outcomes = [
      { state: null, error: null, exit_code: null }, // plan_create, a connector's tool
      {},
      { state: null, error: 'not_found', exit_code: null },
      { state: 'succeeded', error: null, exit_code: 0 },
    ];
    const tools = chatEntries(
      outcomes.map((outcome, index) => event(index + 1, 'tool', { name: 'plan_create', outcome })),
    );
    expect(tools.map((entry) => ('outcome' in entry ? entry.outcome : null))).toEqual([
      '',
      '',
      'error not_found',
      'succeeded, exit code 0',
    ]);
    const run = {
      events: [
        event(1, 'tool', { name: 'plan_create', result: 'ok', outcome: outcomes[0] }),
        event(2, 'tool', { name: 'python', result: '1', outcome: outcomes[3] }),
      ],
    } as never;
    const body = render(ChatRun, { props: { run } }).body;
    expect(body).not.toContain('no state recorded');
    const heads = [...body.matchAll(/<div class="call-head">(.*?)<\/div>/g)].map((m) =>
      (m[1] ?? '').replace(/<!--.*?-->/g, '').replace(/<\/?(code|span)[^>]*>/g, ''),
    );
    expect(heads).toEqual(['plan_create', 'python · succeeded, exit code 0']);
  });

  it('takes no field of the wrong type, and says how a run stopped', () => {
    const [assistant] = chatEntries([event(1, 'assistant', { text: 5, tool_calls: 'x' })]);
    expect(assistant).toEqual({
      kind: 'assistant',
      seq: 1,
      text: '',
      pins: [],
      calls: [],
      usage: null,
    });
    expect(tokensText({ model: 'm', input_tokens: 5, output_tokens: 1, cost: 0.003 })).toBe(
      'm: 5 input and 1 output tokens, $0.0030',
    );
    expect(tokensText({ model: null, input_tokens: 5, output_tokens: null })).toBe(
      '5 input and unreported output tokens',
    );
    // An answer its fallback gave after the alias's model declined (CM-42a).
    expect(
      tokensText({
        model: 'claude-opus-4-8',
        input_tokens: 50,
        output_tokens: 20,
        cost: 0.03,
        refusals: [{ category: 'cyber', model: 'claude-opus-5-5', alias: 'main' }],
      }),
    ).toBe(
      'claude-opus-4-8: 50 input and 20 output tokens, $0.03 for both calls; claude-opus-5-5 declined the call (cyber), and its fallback answered',
    );
    expect(stoppedText({ stopped: 'error', failure: 'model' })).toBe(
      'The run failed. Failure: model.',
    );
    // An automatic Resume after a platform update waits for the user's (D100).
    // The model service could not be reached: what failed, and that nothing retries it.
    expect(
      stoppedText({
        stopped: 'error',
        failure: 'model',
        reason: 'model_unavailable',
        detail: 'the model gateway returned 500: Cannot connect to host adapter:8080',
      }),
    ).toBe(
      'The model service is unavailable, so the run stopped: the model gateway returned 500: ' +
        'Cannot connect to host adapter:8080. Nothing retries it automatically: your message is ' +
        'held, and Resume sends it once more when the service is back.',
    );
    expect(stoppedText({ stopped: 'pins_changed' })).toContain(
      'The run waits for your Resume: the platform was updated',
    );
    // A reason the view has no words for, such as one a newer release records (lab 41's
    // B2: a run whose answer the plan fence discarded), is shown as the run recorded it.
    expect(stoppedText({ stopped: 'constructor' })).toBe('The run stopped: constructor.');
    expect(stoppedText({ stopped: 'answer_discarded' })).toBe('The run stopped: answer discarded.');
    expect(stoppedText({ stopped: 'fence\u202Eveto' })).toBe('The run stopped: fence⟦U+202E⟧veto.');
    expect(stoppedText({ stopped: '' })).toBe('The run stopped: no reason recorded.');
    expect(
      stoppedText({ stopped: 'context_limit', reason: 'breaker', detail: 'three weak folds' }),
    ).toBe('The run stopped at its context limit. Reason: breaker: three weak folds.');
    // The runaway guard (run service, RS-6f) says what it saw.
    expect(
      stoppedText({
        stopped: 'runaway',
        reason: 'same_error',
        detail: 'the last 25 tool calls failed with the same error (invalid_request)',
      }),
    ).toBe(
      'The run stopped: its runaway guard saw it repeat itself without progress, and its last call was asked to report what it found. Send a message to go on. It saw the last 25 tool calls failed with the same error (invalid_request).',
    );
    expect(stoppedText({ stopped: 'turn_limit' })).toMatch(/^The run stopped at its turn limit; /);
    // The root's turn limit is a question for the user, with no report round.
    expect(
      stoppedText({ stopped: 'turn_limit', reason: 'check_in', detail: '2,000 model calls' }),
    ).toBe(
      'The research paused at its turn limit, 2,000 model calls. Continue or stop it in the check-in below; Resume continues it too.',
    );
    // A fold of the run's view, as it went (context management, CM-46).
    expect(foldText({ state: 'started', span: [1, 40] })).toBe(
      'A fold of positions 1 to 40 started; its narrative is being written.',
    );
    expect(foldText({ state: 'applied', span: [1, 40], freed: 12000, stubs: 3 })).toBe(
      'Folded positions 1 to 40, with its narrative: about 12,000 tokens freed, 3 results stubbed.',
    );
    expect(
      foldText({
        state: 'skeleton_only',
        span: [1, 40],
        freed: 9000,
        stubs: 0,
        reason: 'skeleton-only: it called a tool',
      }),
    ).toBe(
      'Folded positions 1 to 40, skeleton-only: about 9,000 tokens freed, 0 results stubbed. The narrative failed: it called a tool.',
    );
    expect(foldText({ state: 'waiting' })).toBe(
      'The view reached its wall: the run waits for the running fold.',
    );
    expect(foldText({ state: 'waited', seconds: 2.5 })).toBe(
      'The view reached its wall and waited 2.5 s for the running fold.',
    );
    // A run that stops for something newer of the user's does not say it waited for a message.
    expect(stoppedText({ stopped: 'user_message' })).toBe(
      'The run stopped without an answer: a newer message of yours comes first, and the next run takes it up.',
    );
    expect(stoppedText({ stopped: 'budget' })).toBe(
      'The run stopped: the project reached its daily cost limit. What waits for the session waits until the limit allows another run.',
    );
    expect(stoppedText({ stopped: 'gateway_budget' })).toBe(
      'The run stopped: the model gateway refused the call because its spending budget is used up. What waits for the session waits until the gateway allows calls again.',
    );
    expect(
      stoppedText({
        stopped: 'model_refused',
        reason: 'cyber',
        detail: 'the model declined: cyber (claude-opus-5-5 on main)',
      }),
    ).toBe(
      'The run stopped: the model declined to answer, and no fallback model answered for it. Send a message to try again, or choose another model. It said: the model declined: cyber (claude-opus-5-5 on main).',
    );
    expect(stoppedText({ stopped: 'run_budget' })).toBe(
      "The run stopped at its own limit: its part of the project's daily cost limit, or a delegated run's tokens.",
    );
    // Lab 41, B2: a plan that held the answer back is not "a wait for a message".
    expect(stoppedText({ stopped: 'plan_unread' })).toMatch(
      /^The run stopped without an answer: the session plan has open steps/,
    );
    // Lab 41, B4: a connector server that could not be listed is unavailable, not missing.
    const [started] = chatEntries([
      event(1, 'started', {
        run_id: 'r1',
        connectors_unavailable: { papers: 'upstream_error: the server failed' },
      }),
    ]);
    expect(started).toMatchObject({
      text:
        'Run r1 started. Connector servers unavailable, their listing failed: papers ' +
        '(upstream_error: the server failed). The agent is told, and its first mcp_tools call ' +
        'lists them again.',
    });
    const [stopped] = chatEntries([event(1, 'stopped', { stopped: 'interrupted' })]);
    expect(stopped).toMatchObject({ problem: true });
  });

  it('lists a queued message once: in the transcript when the run has it, else beside it', () => {
    const run = {
      run: 'r1',
      state: 'active' as const,
      events: [event(1, 'user', { message_id: 'm1', text: 'text 1' })],
    };
    const listed = pendingMessages(
      [
        message(1, 'queued'),
        message(2, 'queued'),
        message(3, 'held', 'r0'),
        message(4, 'delivered', 'r0'),
      ],
      [run],
    );
    expect(listed.map((item) => item.message_id)).toEqual(['m2', 'm3']);
    // A held message a transcript shows says so there, not in a second copy (the owner,
    // 2026-12-15); one whose run is not shown is listed, with Resume.
    const held = { ...message(1, 'held', 'r1') };
    expect(pendingMessages([held], [run])).toEqual([]);
    expect(pendingMessages([held], [])).toEqual([held]);
  });

  it('shows each message once, however many runs it was given to', () => {
    // The test cluster's outage of 2026-12-15: one "test", three runs. Each resumed run
    // restates its task, naming the message, and is offered the held message again.
    const first = {
      run: 'r1',
      state: 'ended' as const,
      events: [
        event(1, 'started', { run_id: 'r1', message_ids: ['m1'] }),
        event(2, 'user', { message_id: 'm1', text: 'test' }),
        event(3, 'stopped', { stopped: 'error', failure: 'model' }),
      ],
    };
    const resumed = (name: string) => ({
      run: name,
      state: 'ended' as const,
      events: [
        event(1, 'started', { run_id: name, message_ids: [] }),
        event(2, 'user', { message_id: null, text: 'test', message_ids: ['m1'] }),
        event(3, 'notice', { source: 'continuity', ids: ['r1'] }),
        event(4, 'user', { message_id: 'm1', text: 'test' }),
        event(5, 'stopped', { stopped: 'error', failure: 'model' }),
      ],
    });
    const runs = [first, resumed('r2'), resumed('r3')];
    const { shown, repeated } = shownMessages(runs);
    expect([...shown]).toEqual(['m1']);
    expect(repeated.get('r1')).toBeUndefined();
    expect([...repeated.get('r2')!]).toEqual([2, 4]);
    expect([...repeated.get('r3')!]).toEqual([2, 4]);
    expect(chatEntries(resumed('r2').events)[2]).toMatchObject({
      kind: 'note',
      text: 'Resumed: this run continues the research where the run before it stopped.',
    });
    // With the first run out of the window, the first resumed run shows it, once.
    const later = shownMessages(runs.slice(1));
    expect([...later.repeated.get('r2')!]).toEqual([4]);
    expect([...later.repeated.get('r3')!]).toEqual([2, 4]);
    // A task typed at the command line names no message and is never a repeat.
    const typed = {
      run: 'r4',
      state: 'ended' as const,
      events: [event(1, 'user', { message_id: null, text: 'test' })],
    };
    expect(shownMessages([typed, typed]).repeated.size).toBe(0);
    // The held message shows once, in the first transcript, and is not listed again.
    expect(pendingMessages([{ ...message(1, 'held', 'r3'), text: 'test' }], runs)).toEqual([]);
  });

  it('lists the messages a run was started for above it, the rest under it', () => {
    const at = (time: string, number: number, state: ChatMessage['state'] = 'queued') => ({
      ...message(number, state),
      created_at: `2026-10-14T12:00:${time}Z`,
    });
    // The run started at 12:00:05, for the message written at 12:00:04.
    const started = { ...event(1, 'started', { run_id: 'r2' }), at: '2026-10-14T12:00:05Z' };
    const run = { run: 'r2', state: 'active' as const, events: [started] };
    const waiting = [at('04', 1), at('07', 2), at('03', 3, 'held')];
    expect(startedBy(waiting, run).map((item) => item.message_id)).toEqual(['m1']);
    // A message written while it works steers it, and goes under its "Working" line.
    expect(startedBy([at('07', 2)], run)).toEqual([]);
    // An ended run keeps everything under it, as does one whose start is not read yet.
    expect(startedBy(waiting, { ...run, state: 'ended' as const })).toEqual([]);
    expect(startedBy(waiting, { ...run, events: [] })).toEqual([]);
    expect(startedBy(waiting, undefined)).toEqual([]);
  });

  it('says what a queued message waits on only while the sandbox is being made', () => {
    const queued = [message(1, 'queued')];
    const idle = { lease: null, environment: null } as const;
    expect(startingText({ ...idle, environment: 'creating' }, queued)).toMatch(
      /^Starting the environment/,
    );
    // Nothing is said when the worker does not say, or for a state that takes no time.
    expect(startingText(idle, queued)).toBeNull();
    for (const environment of ['ready', 'stopped', 'deleted'] as const)
      expect(startingText({ ...idle, environment }, queued)).toBeNull();
    // Nor when no message waits for a run (held and refused ones do not), or a run has begun.
    const settled = [
      message(2, 'held', 'r0'),
      message(3, 'refused'),
      message(4, 'delivered', 'r0'),
    ];
    expect(startingText({ ...idle, environment: 'creating' }, settled)).toBeNull();
    const lease = { run: 'r1', started_at: '', renewed_at: '' };
    expect(startingText({ lease, environment: 'creating' }, queued)).toBeNull();
  });

  it("says what each message's state means", () => {
    expect(messageState(message(1, 'delivered', 'r1'))).toBe('Delivered to r1');
    expect(messageState({ ...message(1, 'refused'), reason: 'budget' })).toBe(
      'Refused: the project reached its daily cost limit',
    );
    // What sends a held message again (RS-11, RS-12): the Resume that continues its
    // research, or the user's Send again; never a new message.
    const resumed = { ...message(1, 'held', 'r1'), release: 'tree_resume' as const };
    const theirs = { ...message(1, 'held', 'r1'), release: 'send_again' as const };
    expect(messageState(resumed)).toBe(
      'Held: its run was cancelled or interrupted before answering it. Resume continues its research, which answers it',
    );
    expect(messageState({ ...resumed, reason: 'model_unavailable' })).toBe(
      'Held: the model service could not be reached, and nothing retries it. Resume sends it once more when the service is back',
    );
    expect(messageState({ ...resumed, reason: 'interrupted' })).toBe(
      'Held: its run was interrupted before answering it. Resume continues its research, which answers it',
    );
    expect(messageState({ ...theirs, reason: 'user_stop' })).toBe(
      'Held: you stopped its research before it answered it. Send it again, or discard it',
    );
    expect(messageState({ ...theirs, reason: '5 runs failed in a row' })).toBe(
      'Held: 5 runs failed in a row. Send it again, or discard it',
    );
    // Unfinished research the session's Resume would not continue now: either stops it.
    expect(messageState({ ...resumed, reason: 'interrupted', release: 'stops_research' })).toBe(
      'Held: its run was interrupted before answering it. Resume would not continue that research now: Send again stops that earlier research and sends it fresh; Discard stops it too',
    );
    // One a response already took in waits for nothing: the service marks it delivered.
    expect(messageState(message(1, 'held', 'r1'))).toBe(
      'Answered: a response already took it in, and the service marks it delivered',
    );
    expect(messageState({ ...message(1, 'refused'), reason: 'discarded' })).toBe('Discarded');
    // While the research waits for the model service, a message written meanwhile waits too.
    expect(messageState(message(2, 'queued'), true)).toBe(
      'Waiting for the model service: Resume answers it with the rest, in order, or discard it',
    );
    // One a Resume queued again for its research is that research's, offered at once.
    expect(messageState(message(2, 'queued', 'r1'), true)).toBe('Queued');
    expect(messageState(message(2, 'queued'))).toBe('Queued');
  });

  it('says what each held work request waits for, as a held message does', () => {
    const request = {
      request_id: 'req-1',
      thread_id: 'thread-1',
      document_id: 'doc-1',
      text: 'Explain the result.',
      created_at: 1797356134,
      reason: 'user_stop',
      release: 'send_again' as const,
      root: null,
    };
    expect(requestState(request)).toBe(
      'Held: you stopped its research before it answered it. Send it again, or discard it',
    );
    expect(requestState({ ...request, reason: 'interrupted', release: 'tree_resume' })).toBe(
      'Held: its run was interrupted before answering it. Resume continues its research, which answers it',
    );
    expect(settleable('send_again')).toBe(true);
    expect(settleable('stops_research')).toBe(true);
    expect(settleable('tree_resume')).toBe(false);
    expect(settleable(null)).toBe(false);
  });

  it('names the other items held for research that Send again or Discard stops', () => {
    const older = { ...message(1, 'held', 'r1'), release: 'stops_research' as const, root: 'w1' };
    const second = {
      ...older,
      ...message(2, 'held', 'r1'),
      root: 'w1',
      text: 'Also  for n = 10^6.',
    };
    const elsewhere = { ...older, ...message(3, 'held', 'r2'), root: 'w2' };
    const request = {
      request_id: 'req-1',
      thread_id: 'thread-1',
      document_id: 'doc-1',
      text: 'Explain the bound in the second lemma, which the proof does not state.',
      created_at: 1797356134,
      reason: 'interrupted',
      release: 'stops_research' as const,
      root: 'w1',
    };
    const others = heldWith('w1', 'm1', [older, second, elsewhere], [request]);
    expect(others).toEqual(['Also for n = 10^6.', 'Explain the bound in the second lemma, w…']);
    expect(messageState(older, false, others)).toBe(
      'Held: its run was cancelled or interrupted before answering it. Resume would not continue that research now: Send again stops that earlier research and sends it fresh; Discard stops it too. Either also leaves the 2 other items held for that research to you: “Also for n = 10^6.”, “Explain the bound in the second lemma, w…”',
    );
    expect(heldWith(null, 'm1', [older], [request])).toEqual([]);
    expect(requestState({ ...request, release: null })).toBe(
      'Answered: a response already took it in, and the service marks it delivered',
    );
  });

  it('says in words that a Resume was refused for good', () => {
    expect(blockedText('unresumable: work has no durable recovery blueprint')).toBe(
      'Resume cannot continue it (work has no durable recovery blueprint). Send its held messages again, or discard them: either stops it.',
    );
    expect(blockedText('interrupted')).toBe('interrupted');
    expect(blockedText(null)).toBe('Review this work before resuming.');
  });
});

describe('a message to send', () => {
  it('is measured in UTF-8 bytes, as the server counts it', () => {
    expect(messageBytes('é')).toBe(2);
    expect(messageBytes('x'.repeat(MAX_MESSAGE_BYTES))).toBe(MAX_MESSAGE_BYTES);
  });
});

describe('sending a message', () => {
  let storage: Map<string, string>;
  beforeEach(() => {
    storage = new Map();
    vi.stubGlobal('sessionStorage', {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    });
  });
  afterEach(() => vi.unstubAllGlobals());

  it('sends exactly the message ID and text, keeping the ID until a result', async () => {
    const sent: unknown[] = [];
    let fail = true;
    const send = async (body: { message_id: string; text: string }) => {
      sent.push(body);
      if (fail) throw new Error('no answer');
      return { message: message(1, 'queued'), question: null, run: null };
    };
    await expect(sendMessage('p1', 's1', 'Hello', send)).rejects.toThrow();
    fail = false;
    await sendMessage('p1', 's1', 'Hello', send);
    const [first, second] = sent as { message_id: string; text: string; question_id: unknown }[];
    expect(Object.keys(first!).sort()).toEqual(['message_id', 'question_id', 'text']);
    expect(first!.question_id).toBeNull(); // no question shown
    expect(second).toEqual(first);
    await sendMessage('p1', 's1', 'Hello', send);
    expect((sent[2] as { message_id: string }).message_id).not.toBe(first!.message_id);
  });

  it('forgets the kept ID of a failed message given up, so the same text later is new', async () => {
    const sent: { message_id: string }[] = [];
    const failing = async (body: { message_id: string; text: string }) => {
      sent.push(body);
      throw new Error('no answer');
    };
    await expect(sendMessage('p1', 's1', 'yes', failing)).rejects.toThrow();
    await forgetMessage('p1', 's1', 'yes');
    await expect(sendMessage('p1', 's1', 'yes', failing)).rejects.toThrow();
    expect(sent[1]!.message_id).not.toBe(sent[0]!.message_id);
  });
});

describe('the chat panel', () => {
  it('renders no text as HTML: the Markdown component is its only renderer', () => {
    const views = import.meta.glob(
      ['../views/ChatPanel.svelte', '../views/ChatRun.svelte', '../views/ChatWaiting.svelte'],
      { query: '?raw', import: 'default', eager: true },
    );
    const source = Object.values(views).map(String).join('\n');
    expect(Object.keys(views)).toHaveLength(3);
    expect(source).toContain('<Markdown');
    expect(source).not.toContain('{@html');
  });
});

describe('the messages waiting for a run', () => {
  const hostile = '<img src=x onerror=alert(1)>';
  const html = (messages: ChatMessage[], starting?: string | null) =>
    render(ChatWaiting, { props: { messages, starting } }).body;

  it('says the environment is starting, beside the queued message', () => {
    const queued = { ...message(1, 'queued'), text: 'What is $2^{64} \\bmod p$?' };
    const body = html([queued], startingText({ lease: null, environment: 'creating' }, [queued]));
    expect(body).toContain('role="status"');
    expect(body).toContain('Starting the environment');
    expect(body).toContain('Queued');
    expect(body).toContain('What is $2^{64}');
  });

  it('says nothing more than the state of each message when the server has no news', () => {
    const body = html([message(1, 'queued')], null);
    expect(body).toContain('Queued');
    expect(body).not.toContain('role="status"');
    expect(html([])).toBe(html([], null)); // no list for no messages
    expect(html([])).not.toContain('<ul');
  });

  it('shows a message and the reason it was held as text, never as markup', () => {
    const body = html([
      { ...message(1, 'queued'), text: hostile },
      { ...message(2, 'held', 'r0'), reason: hostile, release: 'send_again' },
    ]);
    expect(body).not.toContain('<img');
    expect(body.match(/&lt;img src=x onerror=alert\(1\)/g)).toHaveLength(2); // the text and the reason
  });
});

describe('answered questions in the transcript', () => {
  const asked = event(2, 'assistant', {
    text: null,
    tool_calls: [{ id: 'call-ask', name: 'ask_user', arguments: '{}' }],
  });
  const later = [
    event(3, 'tool', { name: 'ask_user', call_id: 'call-ask', result: 'answered' }),
    event(4, 'user', { text: 'Can you continue the research?' }),
    event(5, 'assistant', { text: 'Yes, continuing.', tool_calls: [] }),
  ];
  const question = { question_id: 'q1', tool_call: 'call-ask' };
  const elsewhere = { question_id: 'q2', tool_call: 'call-not-loaded' };

  it('places each after the entry whose call asked it, and keeps the rest apart', () => {
    const entries = chatEntries([event(1, 'user', { text: 'start' }), asked, ...later]);
    const { after, unplaced } = placeQuestions(entries, [question, elsewhere]);
    expect([...after]).toEqual([[2, [question]]]);
    expect(unplaced).toEqual([elsewhere]);
  });

  it('renders an answered question before what came after it (Mac, 2026-10-21)', () => {
    // The panel once drew a run's answered questions after its whole transcript, so the
    // last thing on the page never changed while the run went on above it.
    const run = { run: 'r1', state: 'active', events: [asked, ...later] } as never;
    const shown = createRawSnippet((q: () => { question_id: string }) => ({
      render: () => `<p>Question ${q().question_id}</p>`,
    }));
    const body = render(ChatRun, {
      props: { run, questions: [question, elsewhere], question: shown },
    }).body;
    const at = (needle: string) => body.indexOf(needle);
    expect(at('Question q1')).toBeGreaterThan(at('ask_user'));
    expect(at('Question q1')).toBeLessThan(at('Can you continue the research?'));
    expect(at('Question q2')).toBeGreaterThan(at('Yes, continuing.'));
  });
});

describe('runs no message names', () => {
  // A resumed run and the session's automatic continuation of its plan carry no message
  // of the user's: the chat showed each only while it held the session (Mac, 2026-10-21).
  const RESUMED = '20261022T014900864922Z-run-resumed';
  const NEXT = '20261022T015836336042Z-run-next';
  const ASKED = '20261021T200000000000Z-run-asked';

  it('keeps a finished continuation in the conversation, in the order the runs started', async () => {
    const { state } = server();
    let roots = [ASKED, RESUMED];
    const feed = new ChatFeed({
      messages: async (after) => ({
        messages: state.messages.filter((item) => item.number > after),
        run: state.lease ? { run: state.lease, started_at: '', renewed_at: '' } : null,
        service: true,
        environment: null,
        requests: [],
      }),
      events: async (run) => ({ state: run === NEXT ? 'active' : 'ended', events: [] }),
      runs: async () =>
        roots.map((name) => ({ name, run_id: name, started_at: '', role: 'main', parent: null })),
    });
    state.messages = [message(1, 'delivered', ASKED)];
    state.lease = RESUMED;
    expect((await feed.read()).runs.map((run) => run.run)).toEqual([ASKED, RESUMED]);
    // The resumed run ends, and the next one takes the session.
    roots = [ASKED, RESUMED, NEXT];
    state.lease = NEXT;
    expect((await feed.read()).runs.map((run) => run.run)).toEqual([ASKED, RESUMED, NEXT]);
  });

  it('shows no delegated run as part of the conversation', async () => {
    const feed = new ChatFeed({
      messages: async () => ({
        messages: [],
        run: null,
        service: true,
        environment: null,
        requests: [],
      }),
      events: async () => ({ state: 'ended', events: [] }),
      runs: async () => [
        { name: RESUMED, run_id: 'a', started_at: '', role: 'main', parent: null },
        { name: NEXT, run_id: 'b', started_at: '', role: 'delegated', parent: RESUMED },
      ],
    });
    expect((await feed.read()).runs.map((run) => run.run)).toEqual([RESUMED]);
  });

  it('carries on without the run list when it cannot be read', async () => {
    const feed = new ChatFeed({
      messages: async () => ({
        messages: [message(1, 'delivered', RESUMED)],
        run: null,
        service: true,
        environment: null,
        requests: [],
      }),
      events: async () => ({ state: 'ended', events: [] }),
      runs: async () => {
        throw new Error('the session could not be read');
      },
    });
    expect((await feed.read()).runs.map((run) => run.run)).toEqual([RESUMED]);
  });
});

describe("the platform's continuations", () => {
  const PROMPT =
    'The active research plan plan-87654bc97a123dd7c168639e version 2 remains open after ' +
    'the previous root answered. Read the current plan, recent child outcomes, documents ' +
    'and artifacts, then pursue the next justified research step.';

  it("are told from the user's messages by their author, or by their words", () => {
    // Shown folded to "Continuation" (owner, 2026-10-21). A resumed run repeats the
    // prompt without naming its message, so its words are known too.
    expect(isContinuation('Go on', 'msg-auto', new Set(['msg-auto']))).toBe(true);
    expect(isContinuation(PROMPT, null, new Set())).toBe(true);
    expect(isContinuation('Go on', 'msg-user', new Set(['msg-auto']))).toBe(false);
    expect(isContinuation(`Please explain: ${PROMPT}`, null, new Set())).toBe(false);
    expect(CONTINUATION_AUTHOR).toBe('research-supervisor');
  });
});

describe('an automatic retry', () => {
  it('says its cause, when it starts and which attempt it is', () => {
    const retry = { cause: 'gateway_timeout,network', attempts: 1, max_attempts: 10, at: 130 };
    expect(retryText(retry, 100)).toBe(
      'A brief failure stopped the research (a gateway timeout, a lost connection). It is ' +
        'tried again automatically in about 30 s, attempt 2 of at most 10.',
    );
    expect(retryText({ ...retry, cause: 'new_kind\u202E', at: 100 }, 100)).toBe(
      'A brief failure stopped the research (new kind⟦U+202E⟧). It is tried again ' +
        'automatically now, attempt 2 of at most 10.',
    );
  });
});
