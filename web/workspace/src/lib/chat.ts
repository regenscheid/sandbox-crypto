// SPDX-License-Identifier: MIT
/**
 * Chat with a session's main agent (docs/specs/run-service.md; the workspace's chat.py):
 * the session's messages and their states, the run that holds the session, and that run's
 * events as it writes them (RS-14), read by cursor. Every text here is the agent's or the
 * user's and is shown as text or through the Markdown renderer, never as HTML.
 */
import type {
  ChatMessage,
  EnvironmentState,
  EventPage,
  HeldRequest,
  MessageAnswer,
  MessageListing,
  Question,
  QuestionListing,
  Requested,
  RunEvent,
  RunLease,
  RunEntry,
  RetryStatus,
  SessionStop,
  SettledRequest,
} from './api-types';
import { FINDING_SOURCES, noticeFindings, type FindingNotice } from './findingRows';
import { formatCost } from './format';
import { ApiError, get, post } from './http';
import { forgetWrite, guardedWrite } from './mutation';
import { visible } from './text';

export type { ChatMessage, HeldRequest, RunEvent, RunLease };

/** The most messages or events one read returns (the server's `PAGE`). */
export const PAGE = 200;
/** The most pages one poll reads of messages, and of events, so a poll stays short. */
const PAGES_PER_READ = 5;

const part = encodeURIComponent;
const at = (project: string, session: string) =>
  `/projects/${part(project)}/sessions/${part(session)}`;

export const chatApi = {
  messages: (project: string, session: string, after: number, signal?: AbortSignal) =>
    get<MessageListing>(`${at(project, session)}/messages?after=${after}`, { signal }),
  post: (project: string, session: string, message: OutgoingMessage) =>
    post<MessageAnswer>(`${at(project, session)}/messages`, message),
  events: (project: string, session: string, run: string, after: number, signal?: AbortSignal) =>
    get<EventPage>(
      `${at(project, session)}/runs/${part(run)}/events?after=${after}&limit=${PAGE}`,
      { signal },
    ),
  resume: (project: string, session: string) =>
    post<Requested>(`${at(project, session)}/resume`, {}),
  cancel: (project: string, session: string, run: string) =>
    post<Requested>(`${at(project, session)}/runs/${part(run)}/cancel`, {}),
  /** Stop the session's research: its run, a queued Resume and any automatic retry. */
  stop: (project: string, session: string) => post<SessionStop>(`${at(project, session)}/stop`, {}),
  /** Stop one research alone, the tree `root`: no run is cancelled, no other research
   * stopped, and what it was given waits for the user (RS-11, RS-12). */
  stopResearch: (project: string, session: string, root: string) =>
    post<SessionStop>(`${at(project, session)}/research/${part(root)}/stop`, {}),
  /** Send a held message again, once, as fresh input; or discard it (RS-11, RS-12). Only
   * for a message the session's Resume would not send now (`release` `send_again` or
   * `stops_research`, which stops the research it was offered to), or, to discard, a
   * queued one that waits for the model service. */
  settle: (project: string, session: string, message: string, action: SettleAction) =>
    post<MessageAnswer>(`${at(project, session)}/messages/${part(message)}/${action}`, {}),
  /** The same for a held work request (RS-6b, RS-12). */
  settleRequest: (project: string, session: string, request: string, action: SettleAction) =>
    post<SettledRequest>(`${at(project, session)}/requests/${part(request)}/${action}`, {}),
};

/** What the user does with a held message, or work request, no Resume would send now. */
export type SettleAction = 'resend' | 'discard';

/**
 * Send a message through the shared save pattern (mutation.ts): its operation ID is the
 * message's ID, kept until a result, so sending the same text again after any failure
 * writes the message once (the server answers the one already written).
 */
export function sendMessage(
  project: string,
  session: string,
  text: string,
  send: (message: OutgoingMessage) => Promise<MessageAnswer> = (message) =>
    chatApi.post(project, session, message),
  answers: string | null = null,
  attachments: string[] = [],
): Promise<MessageAnswer> {
  const body = attachments.length ? { text, attachments } : { text };
  return guardedWrite('chat-message', `${project}:${session}`, body, (change) =>
    send({
      message_id: change.operation_id,
      text: change.text,
      question_id: answers,
      ...(attachments.length ? { attachments } : {}),
    }),
  );
}

/**
 * A message as the page sends it: `question_id` is the question the page showed it would
 * answer, or null when it showed none; the server refuses it when that is not so now.
 */
export interface OutgoingMessage {
  message_id: string;
  text: string;
  question_id: string | null;
  attachments?: string[];
}

/**
 * Give up a message whose sending failed: the user changed the draft. The same text
 * written later, such as a second "yes", is then a new message, not a retry of this one.
 */
export function forgetMessage(
  project: string,
  session: string,
  text: string,
  attachments: string[] = [],
): Promise<void> {
  return forgetWrite(
    'chat-message',
    `${project}:${session}`,
    attachments.length ? { text, attachments } : { text },
  );
}

/** The most a message may hold, in UTF-8 bytes (RS-4). */
export const MAX_MESSAGE_BYTES = 65536;

/** A message's size as the server counts it: UTF-8 bytes. */
export function messageBytes(text: string): number {
  return new TextEncoder().encode(text).length;
}

/** A run the panel shows: its state and the events read so far. */
export interface WatchedRun {
  run: string;
  state: EventPage['state'];
  events: RunEvent[];
}

export interface ChatView {
  /** The session's messages read so far, oldest first. */
  messages: ChatMessage[];
  /** The run that holds the session now, if one does. */
  lease: RunLease | null;
  /** Whether the run service is running; without it, messages wait. */
  service: boolean;
  /**
   * The worker's record of the session's environment, which the server reads only while a
   * message waits with no run holding the session: what the message waits on. Null when
   * it is not asked, or the worker does not say.
   */
  environment: EnvironmentState | null;
  /** The runs shown, oldest first; the last is the current one (RS-16). A run that nothing
   * was read of since the last view is the same object, and so is the list when none was. */
  runs: WatchedRun[];
  /** How many runs older than those shown the session has: what Show earlier messages
   * adds, `MAX_RUNS` at a time. */
  earlier: number;
  /** How many of the runs shown, from the oldest, Show earlier messages added. */
  opened: number;
  /** Whether runs it added are still being read. */
  reading: boolean;
  /** The session's latest questions to the user, open and closed, oldest first; the same
   * list as in the last view while those open are the same. */
  questions: Question[];
  /** The session's work requests held for the user, as its held messages are, oldest
   * first (RS-6b, RS-12). */
  requests: HeldRequest[];
}

/** What one poll needs from the server, for one session. */
export interface ChatReads {
  messages(after: number, signal?: AbortSignal): Promise<MessageListing>;
  events(run: string, after: number, signal?: AbortSignal): Promise<EventPage>;
  /** The session's latest questions to the user, or with `open` its open ones only;
   * without it, the view has none. */
  questions?(open: boolean, signal?: AbortSignal): Promise<QuestionListing>;
  /** The session's runs; its main ones are shown too, so a run no message names, such as
   * a resumed or continued one, stays in the conversation after the next one starts. */
  runs?(signal?: AbortSignal): Promise<readonly RunEntry[]>;
}

/** Polls between readings of the session's runs, besides when the lease changes. */
const RUNS_EVERY = 4;

/** Who writes the session's automatic continuations of an open plan (auto_continuation.py). */
export const CONTINUATION_AUTHOR = 'research-supervisor';

/** The continuation's own words (auto_continuation.py), which a resumed run repeats without
 * naming its message. */
const CONTINUATION_TEXT =
  /^The active research plan \S+ version \d+ remains open after the previous root answered\./;

/**
 * Whether a run's input is the platform's automatic continuation rather than the user's:
 * a message its author wrote, or one in its words. The chat folds it to "Continuation".
 */
export function isContinuation(
  text: string,
  message: string | null,
  continuations: ReadonlySet<string>,
): boolean {
  return (message !== null && continuations.has(message)) || CONTINUATION_TEXT.test(text.trim());
}

/** A run name's start time, as the service writes it: ``20261022T014900864922Z-run-…``. */
const STARTED = /^\d{8}T\d{6}\d*Z-/;

/** The runs the panel shows to begin with, and how many more Show earlier messages adds
 * each time; the session's run list holds them all. */
export const MAX_RUNS = 5;

/** Every this many polls, held messages are read again (another tab may resume them). */
export const HELD_EVERY = 10;
/** Polls a run that lost its lease without ending is still read, for its `stopped` event. */
export const INTERRUPTED_POLLS = 3;

/** A message no run will change by itself: delivered, refused, or held until resumed. */
const settled = (message: ChatMessage) => message.state !== 'queued';

/**
 * A session's chat as one poll reads it (`Poller`, poller.ts). Each read adds what is new:
 * messages from the oldest queued one, and the events of every run shown that may still
 * write some. The runs shown are those the messages name (the run that last offered each,
 * so a cancelled or interrupted run stays) and the one holding the session, oldest first:
 * the newest `MAX_RUNS` until `showEarlier` widens the window, and more while the user reads
 * further up (`held`), so that a run starting takes nothing away from under them. A run that
 * ends between two polls is read to its end before the next one is shown below it. A run is
 * not asked again once it has ended and its events are read, or once it no longer holds the
 * session without having ended (interrupted).
 */
export class ChatFeed {
  #messages = new Map<string, ChatMessage>();
  #runs = new Map<string, WatchedRun>();
  /** Runs whose events are all read and that will write no more. */
  #finished = new Set<string>();
  /** Polls left for a run that lost its lease without ending: the service writes its
   * `stopped` event once it reaps the run. */
  #grace = new Map<string, number>();
  #lease: RunLease | null = null;
  /** The session's main runs, as last read (``ChatReads.runs``). */
  #roots: string[] = [];
  /** Every run of the conversation, oldest first, as the last read named them. */
  #named: string[] = [];
  /** How many of them are older than the window. */
  #earlier = 0;
  /** The oldest run the user asked to see (`showEarlier`); until they ask, the window is
   * the newest `MAX_RUNS`, sliding while it is not `held`. */
  #from: string | null = null;
  /** The runs `showEarlier` added, and whether the events of each have been read. */
  #opened = new Map<string, boolean>();
  /** The runs of the last view. */
  #shown: WatchedRun[] = [];
  #service = false;
  #environment: EnvironmentState | null = null;
  #questions: Question[] = [];
  #requests: HeldRequest[] = [];
  /** The open questions at the last whole read, by ID; null before the first. */
  #openSeen: string | null = null;
  /** Read held messages again: a Resume queues them, as Send again queues one. */
  #recheck = false;
  #polls = 0;
  /** How many runs from `#from` on had been added by `showEarlier` when the user left the
   * page: they are again, once the first read names them. */
  #again = 0;

  constructor(
    private readonly reads: ChatReads,
    /** Whether the oldest run shown is to stay when a run starts, asked at each read. */
    private readonly held: () => boolean = () => false,
    /** The oldest run shown and how many `showEarlier` had added, when the user left the
     * page and has come back to it. */
    left: { from: string; opened: number } | null = null,
  ) {
    if (!left) return;
    this.#runs.set(left.from, { run: left.from, state: 'active', events: [] });
    if (left.opened > 0) this.#from = left.from;
    this.#again = left.opened;
  }

  /** Read held messages again at the next poll (after Resume, Send again or Discard). */
  recheck(): void {
    this.#recheck = true;
  }

  /**
   * Show the `MAX_RUNS` runs before the oldest shown, and keep the oldest from then on: a
   * run starting no longer pushes it out. The window moves back with the call itself,
   * whether or not a read is under way, so no press is lost or counted twice; the next read
   * reads the runs added.
   */
  showEarlier(): void {
    const next = Math.max(0, this.#earlier - MAX_RUNS);
    this.#from = this.#named[next] ?? null;
    for (const run of this.#named.slice(next, this.#earlier)) this.#opened.set(run, false);
    this.#earlier = next;
  }

  /** Where the window begins: at the newest `MAX_RUNS`, or, while it is held or once the user
   * asked for more, no later than the oldest run shown or asked for. When the session no longer
   * names that one (a held message sent again leaves the run it was offered to), the oldest it
   * still names of those shown counts. */
  #start(named: readonly string[]): number {
    const newest = Math.max(0, named.length - MAX_RUNS);
    if (this.#from === null && !this.held()) return newest;
    const oldest = named.findIndex((run) => run === this.#from || this.#runs.has(run));
    return oldest === -1 ? newest : Math.min(oldest, newest);
  }

  async read(signal?: AbortSignal): Promise<ChatView> {
    // Held messages are read again now and then too: another tab may have resumed them.
    if (++this.#polls % HELD_EVERY === 0) this.#recheck = true;
    let after = this.#messageCursor();
    this.#recheck = false;
    // The server answers the environment for the page that holds a queued message.
    let environment: EnvironmentState | null = null;
    const leased = this.#lease?.run ?? null;
    for (let page = 0; page < PAGES_PER_READ; page++) {
      const listing = await this.reads.messages(after, signal);
      this.#lease = listing.run;
      this.#service = listing.service;
      environment ??= listing.environment;
      // Every page lists the held work requests, all of them: the first one's stand.
      if (page === 0) this.#requests = [...listing.requests];
      for (const message of listing.messages) this.#messages.set(message.message_id, message);
      if (listing.messages.length < PAGE) break;
      after = listing.messages.at(-1)!.number;
    }
    this.#environment = environment;
    if (this.reads.questions) await this.#readQuestions(this.reads.questions, signal);
    if (
      this.reads.runs &&
      (this.#polls % RUNS_EVERY === 1 || (this.#lease?.run ?? null) !== leased)
    ) {
      // Only more runs to show: a failed or odd answer keeps the last list, and never
      // stops the conversation, which the messages and the lease carry on their own.
      try {
        const runs: unknown = await this.reads.runs(signal);
        if (Array.isArray(runs))
          this.#roots = (runs as RunEntry[])
            .filter((run) => run?.role === 'main' && run.parent === null)
            .map((run) => run.name);
      } catch (caught) {
        if (signal?.aborted) throw caught;
      }
    }
    this.#follow();
    // At once, so that long earlier runs do not keep back what the current one writes. All
    // are waited for, a failed one too: none is still being read when the next poll begins.
    const reading = [...this.#runs.values()].filter((run) => !this.#finished.has(run.run));
    const read = await Promise.allSettled(reading.map((run) => this.#readRun(run, signal)));
    for (const one of read) if (one.status === 'rejected') throw one.reason;
    return this.#view();
  }

  /** Read what a run wrote since it was last read, some pages at a time. */
  async #readRun(run: WatchedRun, signal?: AbortSignal): Promise<void> {
    for (let page = 0; page < PAGES_PER_READ; page++) {
      let found: EventPage;
      try {
        found = await this.reads.events(run.run, run.events.at(-1)?.seq ?? 0, signal);
      } catch (caught) {
        // A run the session names before it has written anything is not known yet:
        // read again at the next poll, rather than end the whole chat as missing.
        if (!(caught instanceof ApiError && caught.status === 404)) throw caught;
        this.#caughtUp(run.run);
        return;
      }
      if (found.events.length > 0 || found.state !== run.state) {
        run = { ...run, state: found.state, events: [...run.events, ...found.events] };
        this.#runs.set(run.run, run);
      }
      if (found.events.length < PAGE) {
        this.#settle(run);
        this.#caughtUp(run.run);
        return;
      }
    }
  }

  /** Every event a run has now is read: one `showEarlier` added is no longer being read. */
  #caughtUp(run: string): void {
    if (this.#opened.has(run)) this.#opened.set(run, true);
  }

  /**
   * The open questions each poll; the latest whole, closed ones too, only at the first
   * read and when the open ones changed, as when one closed, so a closed question shows
   * how it closed. An open one's record changes only as it closes.
   */
  async #readQuestions(
    read: NonNullable<ChatReads['questions']>,
    signal?: AbortSignal,
  ): Promise<void> {
    const ids = (questions: Question[]) =>
      questions
        .filter((question) => question.state === 'open')
        .map((question) => question.question_id)
        .join(' ');
    const open = (await read(true, signal)).questions;
    if (this.#openSeen !== null && ids(open) === this.#openSeen) return;
    this.#questions = (await read(false, signal)).questions;
    this.#openSeen = ids(this.#questions);
  }

  /** Whether a run caught up with will write more: not once ended, nor some polls after it
   * lost its lease without ending. */
  #settle(run: WatchedRun): void {
    if (run.state === 'ended') this.#finished.add(run.run);
    else if (run.state === 'interrupted' && this.#lease?.run !== run.run) {
      const left = (this.#grace.get(run.run) ?? INTERRUPTED_POLLS) - 1;
      this.#grace.set(run.run, left);
      if (left <= 0) this.#finished.add(run.run);
    } else this.#grace.delete(run.run);
  }

  /**
   * The runs to show, rebuilt each poll: those the messages name (the run that delivered
   * each, or else the one that last offered it), in the order of their first message, the
   * session's main runs, and the run holding the session, from where the window begins
   * (`#start`) to the newest. Run names begin with their start time, so when all do, they
   * are shown in that order. A run kept keeps its events; one that left the window is read
   * anew when `showEarlier` brings it back.
   */
  #follow(): void {
    const named: string[] = [];
    for (const message of [...this.#messages.values()].sort((a, b) => a.number - b.number)) {
      const run = message.run ?? message.offered;
      if (run !== null && !named.includes(run)) named.push(run);
    }
    for (const run of this.#roots) if (!named.includes(run)) named.push(run);
    if (this.#lease && !named.includes(this.#lease.run)) named.push(this.#lease.run);
    if (named.every((run) => STARTED.test(run))) named.sort();
    this.#named = named;
    this.#earlier = this.#start(named);
    if (named[this.#earlier] === this.#from)
      for (const run of named.slice(this.#earlier, this.#earlier + this.#again))
        this.#opened.set(run, false);
    this.#again = 0;
    const shown = new Map<string, WatchedRun>();
    for (const run of named.slice(this.#earlier))
      shown.set(run, this.#runs.get(run) ?? { run, state: 'active', events: [] });
    for (const run of this.#runs.keys())
      if (!shown.has(run)) {
        this.#finished.delete(run);
        this.#grace.delete(run);
      }
    this.#runs = shown;
  }

  /** From the oldest queued message (or held one, when asked to recheck them). */
  #messageCursor(): number {
    let last = 0;
    let open: number | null = null;
    for (const message of this.#messages.values()) {
      last = Math.max(last, message.number);
      const changing = !settled(message) || (this.#recheck && message.state === 'held');
      if (changing) open = Math.min(open ?? message.number, message.number);
    }
    return open === null ? last : open - 1;
  }

  #view(): ChatView {
    const messages = [...this.#messages.values()].sort((a, b) => a.number - b.number);
    const runs = [...this.#runs.values()];
    if (runs.length !== this.#shown.length || runs.some((run, index) => run !== this.#shown[index]))
      this.#shown = runs;
    return {
      messages,
      lease: this.#lease,
      service: this.#service,
      environment: this.#environment,
      runs: this.#shown,
      earlier: this.#earlier,
      opened: runs.findLastIndex((run) => this.#opened.has(run.run)) + 1,
      reading: this.#named.slice(this.#earlier).some((run) => this.#opened.get(run) === false),
      questions: this.#questions,
      requests: [...this.#requests],
    };
  }
}

/** One line of the transcript, from a run's events. */
export type ChatEntry =
  | { kind: 'started'; seq: number; text: string }
  | {
      kind: 'user';
      seq: number;
      text: string;
      pins: Record<string, unknown>[];
      /** The message the run was given, when it names one. */
      message: string | null;
      /**
       * The messages the entry shows: the one it names, or those a resumed run's task
       * restates (its event's `message_ids`); none for a task typed at the command line.
       */
      messages: string[];
    }
  | {
      kind: 'assistant';
      seq: number;
      text: string;
      /** The text's references to recorded files, as the event pins them (FG-7, F2). */
      pins: Record<string, unknown>[];
      /**
       * The tools this model call called; ``id`` is the call's, which a question names, and
       * ``purpose`` the call's purpose when it named one: the agent's words (CM-49).
       */
      calls: { id: string; name: string; arguments: string; purpose?: string }[];
      /** This model call's tokens, as the gateway reported them; null when not recorded. */
      usage: string | null;
    }
  | {
      kind: 'tool';
      seq: number;
      /** The call this result answers, by its ID; empty when the event does not say. */
      call: string;
      name: string;
      outcome: string;
      result: string;
      /** The call's purpose, the agent's words, when the event carries it. */
      purpose?: string;
      /** The result at a glance, as the server computed it from the tool record. */
      gloss?: Gloss;
    }
  | {
      kind: 'note';
      seq: number;
      text: string;
      problem: boolean;
      message?: string;
      /** A wait on background work, or a notice of it, for the transcript's summary row. */
      background?: BackgroundSignal;
      /** The findings a review or math notice offered, for the transcript's finding rows. */
      findings?: FindingNotice[];
      /** The IDs of the agent messages a notice delivered (PD-44); the notice has no text. */
      agentMessages?: string[];
    };

/**
 * A tool result at a glance, as the `tool` event's `gloss` holds it: computed by the
 * server's code from the tool record, never from the model's text (B10, item 1).
 */
export interface Gloss {
  /** `ok`, `failed`, `refused`, `timed out`, `cancelled`, or `started` for a job. */
  outcome: string;
  exit_code: number | null;
  lines: number | null;
  bytes: number | null;
  /** The files the call recorded or published, at most 10, and how many more. */
  files: string[];
  more_files: number;
  /** A failure's first line, at most 200 characters. */
  error: string | null;
}

/** Background work a run waits on or hears of: what it is, and its IDs. */
export type BackgroundSignal =
  | { event: 'wait'; what: 'jobs' | 'delegations'; ids: string[] | null; mode: string | null }
  | { event: 'notice'; what: 'jobs' | 'delegations' | 'kernels'; ids: string[] };

/** The sources of notices about background work, by the run's notice source. */
const BACKGROUND_SOURCES: Record<string, 'jobs' | 'delegations' | 'kernels'> = {
  jobs: 'jobs',
  delegations: 'delegations',
  kernels: 'kernels',
};

/** The notices the run's events record only so they can be counted: the plan and the
 * review counts, which name no IDs and say nothing of their own; the chat shows none of
 * them. A plans notice that says why the run went on past an answer names its plan
 * state and is shown. */
const COUNTED_NOTICES: ReadonlySet<string> = new Set(['plans', 'review-counts']);

const text = (value: unknown): string => (typeof value === 'string' ? value : '');
const list = (value: unknown): unknown[] => (Array.isArray(value) ? value : []);
const record = (value: unknown): Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};

/** The reason of a run, a work and a held message when the model service could not be
 * reached (continuity/outage.py): nothing retries it automatically. */
export const MODEL_UNAVAILABLE = 'model_unavailable';

/** The messages a `user` event shows: the one it names, or those a task restates. */
function userMessages(data: Record<string, unknown>): string[] {
  if (typeof data['message_id'] === 'string') return [data['message_id']];
  return list(data['message_ids']).filter((id): id is string => typeof id === 'string');
}

const STOPPED: Record<string, string> = {
  answered: 'The run answered.',
  turn_limit:
    'The run stopped at its turn limit; its last call was asked to report what it found. Send a message to go on.',
  runaway:
    'The run stopped: its runaway guard saw it repeat itself without progress, and its last call was asked to report what it found. Send a message to go on.',
  context_limit: 'The run stopped at its context limit.',
  budget:
    'The run stopped: the project reached its daily cost limit. What waits for the session waits until the limit allows another run.',
  run_budget:
    "The run stopped at its own limit: its part of the project's daily cost limit, or a delegated run's tokens.",
  gateway_budget:
    'The run stopped: the model gateway refused the call because its spending budget is used up. What waits for the session waits until the gateway allows calls again.',
  model_refused:
    'The run stopped: the model declined to answer, and no fallback model answered for it. Send a message to try again, or choose another model.',
  user_message:
    'The run stopped without an answer: a newer message of yours comes first, and the next run takes it up.',
  plan_unread:
    'The run stopped without an answer: the session plan has open steps, and the run did not read it after it changed. Send a message to go on.',
  cancelled: 'The run was cancelled. Its background jobs keep running.',
  interrupted:
    'The run was interrupted: its process ended. Its messages are held until you resume.',
  pins_changed:
    'The run waits for your Resume: the platform was updated since this work last ran, so its prompts or tools changed, and an automatic Resume does not continue under changed ones. Resume continues it with the new prompts.',
  error: 'The run failed.',
};

/** What a `stopped` event says. */
export function stoppedText(data: Record<string, unknown>): string {
  const stopped = text(data['stopped']);
  const failure = text(data['failure']);
  // A reason this view has no words for yet, such as one a new release records, is shown
  // as the run recorded it.
  let said = Object.hasOwn(STOPPED, stopped)
    ? STOPPED[stopped]!
    : `The run stopped: ${visible(stopped.replaceAll('_', ' ')) || 'no reason recorded'}.`;
  // A run that folds says why it could not make room (context management, CM-43 to CM-45).
  const reason = text(data['reason']);
  if (stopped === 'context_limit' && reason) {
    const detail = text(data['detail']);
    said += ` Reason: ${visible(reason)}${detail ? `: ${visible(detail)}` : ''}.`;
  }
  // The root's turn limit asks the user; it pauses without a report round (D102).
  if (stopped === 'turn_limit' && reason === 'check_in')
    return `The research paused at its turn limit, ${visible(text(data['detail']))}. Continue or stop it in the check-in below; Resume continues it too.`;
  // What tripped the runaway guard (run service, RS-6f).
  const detail = text(data['detail']);
  if (stopped === 'runaway' && detail) said += ` It saw ${visible(detail)}.`;
  // What the model declined, as the API named it (context management, CM-42a).
  if (stopped === 'model_refused' && detail) said += ` It said: ${visible(detail)}.`;
  // The model service could not be reached: nothing retries it (D100, the owner's
  // decision of 2026-12-15), and the message waits, once, for the user's Resume.
  if (stopped === 'error' && reason === MODEL_UNAVAILABLE)
    return (
      `The model service is unavailable, so the run stopped${detail ? `: ${visible(detail)}` : ''}. ` +
      'Nothing retries it automatically: your message is held, and Resume sends it once more when the service is back.'
    );
  // Why a root was interrupted, as its environment claim saw it.
  if (stopped === 'interrupted' && reason) {
    said += ` Reason: ${visible(reason.replaceAll('_', ' '))}${detail ? `: ${visible(detail)}` : ''}.`;
  }
  said += salvagedText(data['record_salvaged']);
  return failure ? `${said} Failure: ${visible(failure)}.` : said;
}

/** What a stopped event says of a record kept without what did not validate (RS-13). */
function salvagedText(value: unknown): string {
  if (typeof value !== 'object' || value === null) return '';
  const found = value as Record<string, unknown>;
  const left = list(found['left_out']).map(String);
  let said =
    found['minimal'] === true
      ? ' Only a minimal record of the run could be kept: its conversation and tool records are not in it.'
      : ` The run's record was kept without what did not validate (${left.length} item${left.length === 1 ? '' : 's'}).`;
  if (found['notices_may_repeat'] === true)
    said += ' Notices it was given may come again to the next run.';
  return said;
}

/** A fold of the run's view (context management, CM-46), or an overview of folds, with
 * its level (CM-21), as a line; and the folded region over or back within its budget. */
export function foldText(data: Record<string, unknown>): string {
  const state = text(data['state']);
  const span = list(data['span']).map(String);
  const positions = span.length === 2 ? ` positions ${span[0]} to ${span[1]}` : '';
  const level = typeof data['level'] === 'number' ? data['level'] : 1;
  const overview = level > 1 || list(data['parts']).length > 0;
  const what = overview ? `An overview (level ${level}) of${positions}` : `A fold of${positions}`;
  if (state === 'started') return `${what} started; its narrative is being written.`;
  if (state === 'waiting') return 'The view reached its wall: the run waits for the running fold.';
  if (state === 'waited')
    return `The view reached its wall and waited ${String(data['seconds'])} s for the running fold.`;
  if (state === 'rejected') return `${what} was rejected: ${visible(text(data['reason']))}.`;
  if (state === 'region_over_budget') {
    const budget = typeof data['budget_tokens'] === 'number' ? data['budget_tokens'] : '?';
    return `The folded region is over its budget of ${budget.toLocaleString('en-US')} tokens, with nothing left to merge.`;
  }
  if (state === 'region_within_budget') return 'The folded region is back within its budget.';
  if (state === 'held') {
    const why =
      {
        finished: 'the run has finished its work',
        answered: "the call after the run's answer",
        report: "the run's report round",
      }[text(data['reason'])] ?? 'the run is closing';
    return (
      `A fold that is due waits for the view's wall (${why}), so that the next call reads the ` +
      'prompt cache the earlier calls wrote; one that is ready waits too, or goes to the next run.'
    );
  }
  const freed = typeof data['freed'] === 'number' ? data['freed'].toLocaleString('en-US') : '?';
  const how =
    state === 'applied'
      ? 'with its narrative'
      : state === 'code_merge'
        ? 'built by code'
        : 'skeleton-only';
  const reason = text(data['reason']);
  const kept = record(data['proposals'])['kept'];
  const proposed =
    typeof kept === 'number' && kept > 0
      ? ` It proposed ${kept} research-state ${kept === 1 ? 'update' : 'updates'} for the user to accept or dismiss.`
      : '';
  // The loaded skills whose text the fold took out of the view (context management, CM-29b).
  const skills = list(data['skills']).map((skill) => visible(String(skill)));
  const took = skills.length
    ? ` It took the text of the loaded ${skills.length === 1 ? 'skill' : 'skills'} ${skills.join(', ')}, which ${skills.length === 1 ? 'loads' : 'load'} whole again.`
    : '';
  return (
    `${overview ? `Overview (level ${level}) of` : 'Folded'}${positions}, ${how}: about ${freed} tokens freed, ${String(data['stubs'] ?? 0)} results stubbed.` +
    (reason && state !== 'applied'
      ? ` ${visible(reason.replace(/^(skeleton-only|built by code): /, 'The narrative failed: '))}.`
      : '') +
    proposed +
    took
  );
}

/**
 * A tool call's outcome in a few words: its state, error kind and exit code. A tool with
 * no state to record (a plan or ledger call, a connector's tool) says nothing, not that
 * it recorded none, which read as a fault in every transcript.
 */
/** A `tool` event's gloss, or null for an event from before glosses or a malformed one. */
function glossOf(value: unknown): Gloss | null {
  const found = record(value);
  if (typeof found['outcome'] !== 'string') return null;
  const count = (field: unknown) =>
    typeof field === 'number' && Number.isInteger(field) && field >= 0 ? field : null;
  return {
    outcome: found['outcome'],
    exit_code: typeof found['exit_code'] === 'number' ? found['exit_code'] : null,
    lines: count(found['lines']),
    bytes: count(found['bytes']),
    files: list(found['files']).filter((path): path is string => typeof path === 'string'),
    more_files: count(found['more_files']) ?? 0,
    error: typeof found['error'] === 'string' ? found['error'] : null,
  };
}

function outcomeText(value: unknown): string {
  const outcome = record(value);
  const parts: string[] = [];
  const state = text(outcome['state']);
  if (state) parts.push(state);
  if (outcome['error']) parts.push(`error ${String(outcome['error'])}`);
  if (typeof outcome['exit_code'] === 'number') parts.push(`exit code ${outcome['exit_code']}`);
  return parts.join(', ');
}

/**
 * One model call's tokens, as an `assistant` event's `usage` keeps them (RS-14): the model
 * and its input and output tokens, saying when the gateway left a count out; and, for an
 * answer a fallback gave, the model that declined the call and why (CM-42a), the cost
 * then being both calls'.
 */
export function tokensText(value: unknown): string | null {
  const usage = record(value);
  if (Object.keys(usage).length === 0) return null;
  const count = (key: string) =>
    typeof usage[key] === 'number' ? (usage[key] as number).toLocaleString('en-US') : 'unreported';
  const model = text(usage['model']);
  const declined = list(usage['refusals']).map(record)[0];
  const both = declined === undefined ? '' : ' for both calls';
  const cost = typeof usage['cost'] === 'number' ? `, ${formatCost(usage['cost'])}${both}` : '';
  const said = `${model ? `${model}: ` : ''}${count('input_tokens')} input and ${count('output_tokens')} output tokens${cost}`;
  if (declined === undefined) return said;
  const who = visible(text(declined['model']) || text(declined['alias']) || 'the model');
  const why = visible(text(declined['category']) || 'no category given');
  return `${said}; ${who} declined the call (${why}), and its fallback answered`;
}

/**
 * Where a run's questions go in its transcript: each after the entry whose model call
 * asked it (the `ask_user` call the question names), so that what came later stays below
 * it. A question whose call is not among the entries, as before its events load, is
 * `unplaced`, and is shown after the transcript.
 */
export function placeQuestions<T extends { tool_call: string }>(
  entries: readonly ChatEntry[],
  questions: readonly T[],
): { after: Map<number, T[]>; unplaced: T[] } {
  const asked = new Map<string, number>();
  for (const entry of entries)
    if (entry.kind === 'assistant')
      for (const call of entry.calls) if (call.id) asked.set(call.id, entry.seq);
  const after = new Map<number, T[]>();
  const unplaced: T[] = [];
  for (const question of questions) {
    const seq = asked.get(question.tool_call);
    if (seq === undefined) unplaced.push(question);
    else after.set(seq, [...(after.get(seq) ?? []), question]);
  }
  return { after, unplaced };
}

/**
 * The transcript of a run's events, in order. A `model` event (a model call began) shows
 * nothing itself; `thinking` says whether one is in progress.
 */
export function chatEntries(events: readonly RunEvent[]): ChatEntry[] {
  const entries: ChatEntry[] = [];
  for (const { seq, kind, data, pins = [] } of events) {
    if (kind === 'started') {
      const answering = list(data['message_ids']).length;
      // Lab 41, B4: a connector server whose listing failed is unavailable, not missing.
      const unavailable = Object.entries(record(data['connectors_unavailable'])).map(
        ([server, why]) => `${server} (${text(why)})`,
      );
      entries.push({
        kind: 'started',
        seq,
        text:
          `Run ${text(data['run_id'])} started${answering ? `, answering ${answering} ${answering === 1 ? 'message' : 'messages'}` : ''}.` +
          (unavailable.length
            ? ` Connector servers unavailable, their listing failed: ${unavailable.join('; ')}. The agent is told, and its first mcp_tools call lists them again.`
            : ''),
      });
    } else if (kind === 'user')
      entries.push({
        kind: 'user',
        seq,
        text: text(data['text']),
        pins,
        message: typeof data['message_id'] === 'string' ? data['message_id'] : null,
        messages: userMessages(data),
      });
    else if (kind === 'assistant') {
      const calls = list(data['tool_calls']).map((call) => {
        const purpose = record(call)['purpose'];
        return {
          id: text(record(call)['id']),
          name: text(record(call)['name']),
          arguments: text(record(call)['arguments']),
          ...(typeof purpose === 'string' && purpose ? { purpose } : {}),
        };
      });
      entries.push({
        kind: 'assistant',
        seq,
        text: text(data['text']),
        pins,
        calls,
        usage: tokensText(data['usage']),
      });
    } else if (kind === 'tool') {
      const purpose = data['purpose'];
      const gloss = glossOf(data['gloss']);
      entries.push({
        kind: 'tool',
        seq,
        call: text(data['call_id']),
        name: text(data['name']) || 'tool',
        outcome: outcomeText(data['outcome']),
        result: text(data['result']),
        ...(typeof purpose === 'string' && purpose ? { purpose } : {}),
        ...(gloss ? { gloss } : {}),
      });
    } else if (
      kind === 'notice' &&
      COUNTED_NOTICES.has(text(data['source'])) &&
      !list(data['ids']).length &&
      !text(data['text'])
    ) {
      // Recorded to be counted; the plan and the review panel show what it gave.
      continue;
    } else if (kind === 'notice' && text(data['source']) === 'continuity') {
      // A resumed run is told which attempt it continues (continuity/hook.py).
      entries.push({
        kind: 'note',
        seq,
        text: 'Resumed: this run continues the research where the run before it stopped.',
        problem: false,
      });
    } else if (kind === 'notice') {
      const ids = list(data['ids']).map(String);
      // A notice for the user, such as a root's soft-cap check-in (D102), says itself.
      const said = text(data['text']);
      const what = BACKGROUND_SOURCES[text(data['source'])];
      entries.push({
        kind: 'note',
        seq,
        text: said || `Notices from ${text(data['source'])}: ${ids.join(', ')}.`,
        problem: false,
        ...(what && ids.length ? { background: { event: 'notice' as const, what, ids } } : {}),
        ...(FINDING_SOURCES.has(text(data['source'])) && noticeFindings(ids).length
          ? { findings: noticeFindings(ids) }
          : {}),
        ...(text(data['source']) === 'agent_messages' && ids.length ? { agentMessages: ids } : {}),
      });
    } else if (kind === 'waiting' && 'permission_request' in data) {
      // A connector call held for the user's answer (D76), or the end of that wait.
      const request = data['permission_request'];
      entries.push({
        kind: 'note',
        seq,
        text:
          typeof request === 'number'
            ? `Waiting for your approval of ${visible(text(data['tool']))} on ${visible(text(data['server']))} (permission request ${request}).`
            : 'The wait for approval ended.',
        problem: false,
      });
    } else if (kind === 'waiting' && 'worker' in data) {
      // The root's worker does not answer, and the run waits for it (or it is back).
      const away = data['worker'] === 'unreachable';
      entries.push({
        kind: 'note',
        seq,
        text: away
          ? `The worker does not answer since ${utc(data['since'])}; the run waits for it until ${utc(data['until'])}, then stops and resumes once the worker is back.`
          : 'The worker answers again; the run goes on.',
        problem: away,
      });
    } else if (kind === 'waiting') {
      const jobs = list(data['job_ids']).map(String);
      const children = list(data['delegation_ids']).map(String);
      const what = 'delegation_ids' in data ? 'delegations' : 'jobs';
      const ids = what === 'delegations' ? children : jobs;
      entries.push({
        kind: 'note',
        seq,
        background: {
          event: 'wait',
          what,
          ids: ids.length ? ids : null,
          mode: typeof data['mode'] === 'string' ? data['mode'] : null,
        },
        text:
          'delegation_ids' in data
            ? children.length
              ? `Waiting for delegated work: ${children.join(', ')}.`
              : 'The wait for delegated work ended.'
            : jobs.length
              ? `Waiting for ${data['mode'] === 'all' ? 'all of' : 'the first of'} jobs ${jobs.join(', ')}.`
              : 'The wait for jobs ended.',
        problem: false,
      });
    } else if (kind === 'fold') {
      const fold = text(data['fold']);
      entries.push({
        kind: 'note',
        seq,
        text: foldText(data),
        problem: text(data['state']) === 'region_over_budget',
        // The fold record's text, read whole from the session's archive.
        ...(/^msg-[0-9a-f]{16}$/.test(fold) ? { message: fold } : {}),
      });
    } else if (kind === 'stopped') {
      const stopped = text(data['stopped']);
      entries.push({
        kind: 'note',
        seq,
        text: stoppedText(data),
        problem: stopped !== 'answered',
      });
    }
  }
  return entries;
}

/** An event's ISO time as the hour, minute and second in UTC, or "an unknown time". */
function utc(value: unknown): string {
  const time = typeof value === 'string' ? new Date(value) : null;
  return time && !Number.isNaN(time.getTime())
    ? `${time.toISOString().slice(11, 19)} UTC`
    : 'an unknown time';
}

/** The tool a running run waits on the user's approval for, or null. */
export function awaitingApproval(run: WatchedRun | null | undefined): string | null {
  if (run?.state !== 'active') return null;
  for (let index = run.events.length - 1; index >= 0; index--) {
    const event = run.events[index]!;
    if (event.kind !== 'waiting' || !('permission_request' in event.data)) continue;
    return typeof event.data['permission_request'] === 'number' ? text(event.data['tool']) : null;
  }
  return null;
}

/** Whether the run is in a model call now: active, and its last event began one. */
export function thinking(run: WatchedRun | null | undefined): boolean {
  return run?.state === 'active' && run.events.at(-1)?.kind === 'model';
}

/**
 * The user's messages as the transcripts show them: each once, however many runs it was
 * given to (the owner, 2026-12-15). A run that resumes another restates its task, naming the
 * messages it restates, and is offered again what the run before did not answer; such a
 * `user` event names only messages an earlier one showed, in an earlier run shown or earlier
 * in its own, and is `repeated`: the chat leaves it out. `shown` holds every message a
 * transcript shows. An event that names no message, a task typed at the command line, is
 * never a repeat.
 */
export function shownMessages(runs: readonly WatchedRun[]): {
  shown: Set<string>;
  repeated: Map<string, Set<number>>;
} {
  const shown = new Set<string>();
  const repeated = new Map<string, Set<number>>();
  for (const run of runs)
    for (const event of run.events) {
      if (event.kind !== 'user') continue;
      const ids = userMessages(event.data);
      if (ids.length && ids.every((id) => shown.has(id))) {
        if (!repeated.has(run.run)) repeated.set(run.run, new Set());
        repeated.get(run.run)!.add(event.seq);
      } else for (const id of ids) shown.add(id);
    }
  return { shown, repeated };
}

/**
 * The messages to list beside the transcript: those no run has delivered and no transcript
 * shown has (a queued one is marked delivered only once the run's record is saved, RS-9; a
 * held one shows its state in the transcript, where it was given to a run). Refused
 * messages, and held ones whose run is not shown, are listed.
 */
export function pendingMessages(
  messages: readonly ChatMessage[],
  runs: readonly WatchedRun[],
): ChatMessage[] {
  const { shown } = shownMessages(runs);
  return messages.filter(
    (message) => message.state !== 'delivered' && !shown.has(message.message_id),
  );
}

/**
 * The waiting messages that were written before `run` started, so that it was started for
 * them: the chat lists them above that run rather than under its "Working" line, in the
 * order things happened. Only queued ones, and only for a run still active: a held message
 * stays under the run that left it. None when the run's start is not among its events read.
 */
export function startedBy(
  waiting: readonly ChatMessage[],
  run: WatchedRun | undefined,
): ChatMessage[] {
  if (run?.state !== 'active') return [];
  const started = run.events.find((event) => event.kind === 'started')?.at;
  if (started === undefined) return [];
  const at = Date.parse(started);
  return waiting.filter(
    (message) => message.state === 'queued' && Date.parse(message.created_at) <= at,
  );
}

/**
 * What a queued message waits on, when the server can say. A project's first run waits for
 * its sandbox to be made, a minute or more, with no run to show yet, so "Queued" alone would
 * look like nothing happened. Null when no message waits for a run, one holds the session, or
 * the environment is in no state that takes time.
 */
export function startingText(
  view: Pick<ChatView, 'lease' | 'environment'>,
  waiting: readonly ChatMessage[],
): string | null {
  if (view.lease !== null || view.environment !== 'creating') return null;
  if (!waiting.some((message) => message.state === 'queued')) return null;
  return 'Starting the environment… The first run in a project waits while its sandbox is made, which can take a minute or more.';
}

/** Why a message is held, in words, by the reason the service gives. */
const HELD: Record<string, string> = {
  [MODEL_UNAVAILABLE]: 'the model service could not be reached, and nothing retries it',
  interrupted: 'its run was interrupted before answering it',
  user_stop: 'you stopped its research before it answered it',
  research_state: 'its research holds more current decisions than its view can show',
};

/** What a held item a response already took in says: it waits for nothing. */
const ANSWERED = 'Answered: a response already took it in, and the service marks it delivered';

/** The other items held for the same research, as `heldWith` quotes them, in words: what a
 * Send again or Discard that stops that research leaves to the user as well. */
function alsoHeld(others: readonly string[]): string {
  if (!others.length) return '';
  const quoted = others
    .slice(0, 3)
    .map((text) => `“${text}”`)
    .join(', ');
  const more = others.length > 3 ? ` and ${others.length - 3} more` : '';
  const which = others.length === 1 ? 'the other item' : `the ${others.length} other items`;
  return `. Either also leaves ${which} held for that research to you: ${quoted}${more}`;
}

/** What a held item's `release` says the user can do with it (RS-11, RS-12). */
function heldText(
  why: string,
  release: NonNullable<HeldRequest['release']>,
  reason: string | null,
  others: readonly string[],
): string {
  switch (release) {
    case 'send_again':
      return `Held: ${why}. Send it again, or discard it`;
    case 'stops_research':
      return `Held: ${why}. Resume would not continue that research now: Send again stops that earlier research and sends it fresh; Discard stops it too${alsoHeld(others)}`;
    case 'tree_resume':
      return reason === MODEL_UNAVAILABLE
        ? `Held: ${why}. Resume sends it once more when the service is back`
        : `Held: ${why}. Resume continues its research, which answers it`;
  }
}

/** The first words of an item's text, for a quote. */
function firstWords(text: string): string {
  const words = text.replace(/\s+/g, ' ').trim();
  return words.length > 40 ? `${words.slice(0, 40).trimEnd()}…` : words;
}

/**
 * The other items held for the research ``root`` than the one ``id``, held messages and
 * work requests alike, by their first words: a Send again or Discard that stops that
 * research (`stops_research`) stops it for them too, and they then wait for the user.
 */
export function heldWith(
  root: string | null,
  id: string,
  messages: readonly ChatMessage[],
  requests: readonly HeldRequest[],
): string[] {
  if (root === null) return [];
  return [
    ...messages
      .filter((item) => item.state === 'held' && item.root === root && item.message_id !== id)
      .map((item) => item.text),
    ...requests
      .filter((item) => item.root === root && item.request_id !== id)
      .map((item) => item.text),
  ].map(firstWords);
}

/** Why an item is held, in words, by the reason the service gives; the service's own
 * reason, such as "5 runs failed in a row", as it is. */
const heldWhy = (reason: string | null) =>
  reason === null
    ? 'its run was cancelled or interrupted before answering it'
    : (HELD[reason] ?? reason);

/**
 * What a message's state says. A held message says what sends it again (RS-11, RS-12): the
 * session's Resume, which continues the research it was offered to and answers it there
 * (`tree_resume`), or the user, who sends it again or discards it (`send_again`), and, for
 * unfinished research the Resume would not continue now, stops that research with either
 * (`stops_research`), which leaves the other items held for it (`others`, `heldWith`) to
 * the user too; a new message never does. One a response already took in has no release:
 * the service marks it delivered. A queued one, while the research it would join waits
 * for the model service (`waitingForModel`), waits for the Resume that answers it with
 * the rest, or for the user's Discard.
 */
export function messageState(
  message: ChatMessage,
  waitingForModel = false,
  others: readonly string[] = [],
): string {
  switch (message.state) {
    case 'queued':
      return waitingForModel && message.offered === null
        ? 'Waiting for the model service: Resume answers it with the rest, in order, or discard it'
        : 'Queued';
    case 'delivered':
      return `Delivered to ${message.run ?? 'a run'}`;
    case 'held':
      return message.release === null
        ? ANSWERED
        : heldText(heldWhy(message.reason), message.release, message.reason, others);
    case 'refused':
      if (message.reason === 'discarded') return 'Discarded';
      return message.reason === 'budget'
        ? 'Refused: the project reached its daily cost limit'
        : `Refused${message.reason ? `: ${message.reason}` : ''}`;
  }
}

/** Whether the user can send a held item again, or discard it: one no Resume would send
 * now, whose unfinished research, if any, either stops (`stops_research`). */
export const settleable = (release: HeldRequest['release'] | null) =>
  release === 'send_again' || release === 'stops_research';

/** What a held work request's state says, as a held message's does (RS-6b, RS-12). */
export function requestState(request: HeldRequest, others: readonly string[] = []): string {
  return request.release === null
    ? ANSWERED
    : heldText(heldWhy(request.reason), request.release, request.reason, others);
}

/** How a work's reason begins when a Resume of its tree was refused for good
 * (continuity/holds.py). */
const UNRESUMABLE = 'unresumable: ';

/** A blocked work's reason, in words where the service marks a Resume refused for good. */
export function blockedText(reason: string | null): string {
  if (reason === null) return 'Review this work before resuming.';
  if (!reason.startsWith(UNRESUMABLE)) return reason;
  return `Resume cannot continue it (${reason.slice(UNRESUMABLE.length)}). Send its held messages again, or discard them: either stops it.`;
}

/** A transient cause of an automatic retry (continuity/transient.py), in words. */
const CAUSES: Record<string, string> = {
  network: 'a lost connection',
  gateway_error: 'a gateway error or rate limit',
  gateway_timeout: 'a gateway timeout',
  model_timeout: 'a model call that timed out',
  incomplete_stream: 'an answer cut off before its end',
  worker_loss: 'the worker lost mid-operation',
  worker_busy: 'a busy worker',
  bridge_loss: 'the agent runtime lost',
  persistence: 'a busy store',
  model: 'a model call that failed',
  turn_limit: 'more turns approved',
  resource_time: 'more time approved',
  resource_storage: 'more storage approved',
  interrupted: 'an interruption',
};

/**
 * What an automatic retry the research waits for says (D100): its cause, when the next
 * attempt starts, and which attempt it is; `now` in seconds since the epoch.
 */
export function retryText(retry: RetryStatus, now: number): string {
  const causes = retry.cause
    .split(',')
    .map((cause) => CAUSES[cause] ?? visible(cause.replaceAll('_', ' ')))
    .join(', ');
  const wait = Math.ceil(retry.at - now);
  const when = wait > 1 ? `in about ${wait} s` : 'now';
  return `A brief failure stopped the research (${causes}). It is tried again automatically ${when}, attempt ${retry.attempts + 1} of at most ${retry.max_attempts}.`;
}
