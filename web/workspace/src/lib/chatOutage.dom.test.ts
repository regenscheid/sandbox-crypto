// SPDX-License-Identifier: MIT
// A model service that could not be reached (the owner's decision of 2026-12-15): the chat
// shows the user's message once, however many runs it was given to, with its held state
// where it shows; the recovery card says what failed and that nothing retries it; and an
// automatic retry after a brief failure can always be stopped. A held message no Resume
// would send, as a Stop's, offers Send again and Discard where it shows (RS-11, RS-12), and
// so does a held work request; what waits for the model service can be discarded.
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import ChatRecovery from '../views/ChatRecovery.svelte';
import ChatRun from '../views/ChatRun.svelte';
import ChatWaiting from '../views/ChatWaiting.svelte';
import HeldRequests from '../views/HeldRequests.svelte';
import type { ChatMessage, HeldRequest, RunEvent, StatusPage } from './api-types';
import { shownMessages } from './chat';

const mounted: ReturnType<typeof mount>[] = [];
afterEach(() => {
  for (const component of mounted.splice(0)) unmount(component);
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
});

async function settle() {
  for (let i = 0; i < 8; i++) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
  }
}

const event = (seq: number, kind: RunEvent['kind'], data: Record<string, unknown>): RunEvent =>
  ({ seq, at: '2026-12-15T10:00:00Z', kind, data, pins: [] }) as RunEvent;

const OUTAGE =
  'the model gateway returned 500: OpenAIException - Cannot connect to host adapter:8080';

const held: ChatMessage = {
  message_id: 'm1',
  number: 1,
  text: 'test',
  author: 'user',
  created_at: '2026-12-15T10:00:00Z',
  state: 'held',
  run: null,
  reason: 'model_unavailable',
  offered: 'r3',
  pins: [],
  release: 'tree_resume',
  root: 'r1',
};

it('shows a message once across the runs it was given to, with its held state', () => {
  const failed = (seq: number) =>
    event(seq, 'stopped', {
      stopped: 'error',
      failure: 'model',
      reason: 'model_unavailable',
      detail: OUTAGE,
    });
  const runs = [
    {
      run: 'r1',
      state: 'ended' as const,
      events: [event(1, 'user', { message_id: 'm1', text: 'test' }), failed(2)],
    },
    ...['r2', 'r3'].map((name) => ({
      run: name,
      state: 'ended' as const,
      events: [
        event(1, 'user', { message_id: null, text: 'test', message_ids: ['m1'] }),
        event(2, 'user', { message_id: 'm1', text: 'test' }),
        failed(3),
      ],
    })),
  ];
  const { repeated } = shownMessages(runs);
  const target = document.createElement('div');
  document.body.append(target);
  for (const run of runs)
    mounted.push(
      mount(ChatRun, {
        target,
        props: { run, repeated: repeated.get(run.run), held: new Map([['m1', held]]) },
      }),
    );
  flushSync();
  const bubbles = [...target.querySelectorAll('.user-message')];
  expect(bubbles).toHaveLength(1);
  expect(bubbles[0]!.textContent).toContain('test');
  expect(bubbles[0]!.querySelector('[role="status"]')?.textContent).toBe(
    'Held: the model service could not be reached, and nothing retries it. Resume sends it once more when the service is back',
  );
  const notes = [...target.querySelectorAll('.transcript-note.problem')].map((n) => n.textContent);
  expect(notes).toHaveLength(3);
  expect(notes[0]).toContain(`The model service is unavailable, so the run stopped: ${OUTAGE}.`);
});

const asked = (target: HTMLElement) =>
  [...target.querySelectorAll<HTMLButtonElement>('button')].map((button) => button.textContent);

it('offers Send again and Discard for a held message no Resume would send', () => {
  const stopped: ChatMessage = { ...held, reason: 'user_stop', release: 'send_again' };
  const run = {
    run: 'r1',
    state: 'ended' as const,
    events: [event(1, 'user', { message_id: 'm1', text: 'test' })],
  };
  const settle = vi.fn();
  const target = document.createElement('div');
  document.body.append(target);
  mounted.push(
    mount(ChatRun, { target, props: { run, held: new Map([['m1', stopped]]), settle } }),
  );
  flushSync();
  expect(target.querySelector('[role="status"]')?.textContent).toBe(
    'Held: you stopped its research before it answered it. Send it again, or discard it',
  );
  expect(asked(target)).toEqual(['Send again', 'Discard']);
  const [resend, discard] = target.querySelectorAll<HTMLButtonElement>('.held-actions button');
  resend!.click();
  discard!.click();
  expect(settle.mock.calls).toEqual([
    [stopped, 'resend'],
    [stopped, 'discard'],
  ]);
});

it('offers neither where the Resume of its research sends it', () => {
  const run = {
    run: 'r1',
    state: 'ended' as const,
    events: [event(1, 'user', { message_id: 'm1', text: 'test' })],
  };
  const target = document.createElement('div');
  document.body.append(target);
  const props = { run, held: new Map([['m1', held]]), settle: vi.fn() };
  mounted.push(mount(ChatRun, { target, props }));
  flushSync();
  expect(asked(target)).toEqual([]);
});

it('offers both where Send again stops research the Resume would not continue now', () => {
  const older: ChatMessage = { ...held, reason: 'interrupted', release: 'stops_research' };
  const settle = vi.fn();
  const target = document.createElement('div');
  document.body.append(target);
  mounted.push(mount(ChatWaiting, { target, props: { messages: [older], settle } }));
  flushSync();
  expect(target.querySelector('.meta')?.textContent).toBe(
    'Held: its run was interrupted before answering it. Resume would not continue that research now: Send again stops that earlier research and sends it fresh; Discard stops it too',
  );
  expect(asked(target)).toEqual(['Send again', 'Discard']);
  target.querySelector<HTMLButtonElement>('.held-actions button')!.click();
  expect(settle).toHaveBeenCalledWith(older, 'resend');
});

it('lists what is written while the model service is down as waiting for it', () => {
  const written: ChatMessage = {
    ...held,
    message_id: 'm2',
    number: 2,
    text: 'Are you there?',
    state: 'queued',
    reason: null,
    offered: null,
    release: null,
  };
  const legacy: ChatMessage = {
    ...held,
    message_id: 'm3',
    number: 3,
    reason: '5 runs failed in a row',
    offered: null,
    release: 'send_again',
  };
  const settle = vi.fn();
  const target = document.createElement('div');
  document.body.append(target);
  const props = { messages: [written, legacy], waitingForModel: true, settle };
  mounted.push(mount(ChatWaiting, { target, props }));
  flushSync();
  const states = [...target.querySelectorAll('.meta')].map((item) => item.textContent);
  expect(states).toEqual([
    'Waiting for the model service: Resume answers it with the rest, in order, or discard it',
    'Held: 5 runs failed in a row. Send it again, or discard it',
  ]);
  // What waits for the model service may be dropped, not sent again: it waits already.
  expect(asked(target)).toEqual(['Discard', 'Send again', 'Discard']);
  const [drop, resend] = target.querySelectorAll<HTMLButtonElement>('.held-actions button');
  drop!.click();
  resend!.click();
  expect(settle.mock.calls).toEqual([
    [written, 'discard'],
    [legacy, 'resend'],
  ]);
});

it('lists the held work requests, with Send again and Discard where no Resume sends one', () => {
  const request = (id: string, release: HeldRequest['release']): HeldRequest => ({
    request_id: id,
    thread_id: `thread-${id}`,
    document_id: 'doc-1',
    text: `<b>Explain ${id}.</b>`,
    created_at: 1797356134,
    reason: 'user_stop',
    release,
    root: release === 'send_again' ? null : 'r1',
  });
  const stopped = request('req-1', 'send_again');
  const resumed = { ...request('req-2', 'tree_resume'), reason: 'interrupted' };
  const settle = vi.fn();
  const target = document.createElement('div');
  document.body.append(target);
  mounted.push(mount(HeldRequests, { target, props: { requests: [stopped, resumed], settle } }));
  flushSync();
  const states = [...target.querySelectorAll('.meta')].map((item) => item.textContent);
  expect(states).toEqual([
    'Work request on a document · Held: you stopped its research before it answered it. Send it again, or discard it',
    'Work request on a document · Held: its run was interrupted before answering it. Resume continues its research, which answers it',
  ]);
  expect(target.querySelector('b')).toBeNull(); // the comment's words, as text
  expect(target.textContent).toContain('<b>Explain req-1.</b>');
  expect(asked(target)).toEqual(['Send again', 'Discard']);
  const [, discard] = target.querySelectorAll<HTMLButtonElement>('.held-actions button');
  discard!.click();
  expect(settle).toHaveBeenCalledWith(stopped, 'discard');
});

const page = (update: Partial<StatusPage>): StatusPage => ({
  root: 'work-root',
  unfinished: 1,
  active: false,
  retry: null,
  unavailable: null,
  works: [],
  resumes: [],
  next_work: null,
  next_resume: null,
  pending_kernel_restore_work: null,
  pending_kernel_restore_identity: null,
  ...update,
});

async function card(status: StatusPage, heldRoots: ReadonlySet<string> = new Set()) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) =>
      Response.json(url.endsWith('/recovery') ? status : { requests: [], next_after: null }),
    ),
  );
  const target = document.createElement('div');
  document.body.append(target);
  const resume = vi.fn(async () => {});
  const stop = vi.fn(async () => {});
  const stopResearch = vi.fn(async (_root: string) => {});
  const props = { projectId: 'p', sessionId: 's', held: true, busy: false, closed: false };
  mounted.push(
    mount(ChatRecovery, { target, props: { ...props, resume, stop, stopResearch, heldRoots } }),
  );
  await settle();
  return { target, resume, stop, stopResearch };
}

const said = (target: HTMLElement) => (target.textContent ?? '').replace(/\s+/g, ' ');

it('says the model service is unavailable, what failed, and that nothing retries it', async () => {
  const { target, resume } = await card(page({ unavailable: OUTAGE }));
  expect(said(target)).toContain('The model service is unavailable');
  expect(said(target)).toContain('Nothing retries it automatically.');
  expect(said(target)).toContain(`What failed: ${OUTAGE}`);
  const buttons = [...target.querySelectorAll('button')];
  expect(buttons.map((button) => button.textContent)).toEqual(['Resume research']);
  buttons[0]!.click();
  expect(resume).toHaveBeenCalledOnce();
});

it('offers to stop paused research that holds what the user wrote, with no paid Resume', async () => {
  // L3 of the fifth round's review: no failed Resume, but the research holds input.
  const { target, stopResearch } = await card(page({}), new Set(['work-root']));
  const buttons = [...target.querySelectorAll('button')];
  expect(buttons.map((button) => button.textContent)).toEqual([
    'Resume research',
    'Stop this research',
  ]);
  expect(buttons[1]!.title).toBe(
    'Stops this research alone: no Resume continues it then, and what it was given waits for you to send again or discard. Nothing else stops.',
  );
  buttons[1]!.click();
  expect(stopResearch).toHaveBeenCalledWith('work-root');
  // While it waits for the model service, what was written meanwhile is held with it.
  const waiting = await card(page({ unavailable: OUTAGE }), new Set(['work-root']));
  const stopping = [...waiting.target.querySelectorAll('button')].find(
    (button) => button.textContent === 'Stop this research',
  );
  expect(stopping!.title).toContain('with what you wrote while it waited for the model service');
});

it('offers to stop the research alone, beside Resume, once its latest Resume failed', async () => {
  const resumes = [
    {
      request: 'req-1',
      root: 'work-root',
      created: 1,
      status: 'blocked',
      reason: 'ValueError: bad',
    },
  ] as StatusPage['resumes'];
  const { target, stop, stopResearch } = await card(page({ resumes }));
  expect(said(target)).toContain('The last resume did not start: ValueError: bad');
  const buttons = [...target.querySelectorAll('button')];
  expect(buttons.map((button) => button.textContent)).toEqual([
    'Resume research',
    'Stop this research',
  ]);
  expect(buttons[1]!.title).toContain('Stops this research alone');
  buttons[1]!.click();
  expect(stopResearch).toHaveBeenCalledWith('work-root');
  expect(stop).not.toHaveBeenCalled();
});

it('offers Stop while an automatic retry waits for its next attempt', async () => {
  const at = Date.now() / 1000 + 60;
  const retry = { cause: 'gateway_timeout', attempts: 1, max_attempts: 10, at };
  const { target, stop } = await card(page({ retry }));
  expect(said(target)).toContain('Retrying automatically');
  expect(said(target)).toMatch(/A brief failure stopped the research \(a gateway timeout\)/);
  expect(said(target)).toContain('attempt 2 of at most 10');
  const stopping = [...target.querySelectorAll('button')].find(
    (button) => button.textContent === 'Stop retrying',
  );
  stopping!.click();
  expect(stop).toHaveBeenCalledOnce();
});
