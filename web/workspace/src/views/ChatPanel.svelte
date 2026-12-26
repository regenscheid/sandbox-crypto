<!-- SPDX-License-Identifier: MIT -->
<!--
  Chat with the session's main agent (docs/specs/run-service.md): the messages written and
  their states, the run that holds the session with its events as they arrive, and the
  run service's state. All text is shown as text, or as Markdown for the user's and the
  agent's own words, as the run view shows them. The conversation stays quiet: the steps
  between messages fold into one line each (conversation.ts), and the run's state shows in
  the session header (`signals`). The agent's questions to the user (docs/QUESTIONS.md)
  show above the message box while open, and where they were asked once closed; while the
  run that holds the session waits for an answer, a message answers its oldest open
  question, and the box says so.
-->
<script lang="ts">
  import { tick, untrack } from 'svelte';
  import {
    CONTINUATION_AUTHOR,
    ChatFeed,
    chatApi,
    forgetMessage,
    heldWith,
    MAX_MESSAGE_BYTES,
    messageBytes,
    pendingMessages,
    shownMessages,
    startedBy,
    sendMessage,
    startingText,
    type ChatMessage,
    type ChatView,
    type HeldRequest,
    type SettleAction,
    type WatchedRun,
  } from '../lib/chat';
  import { ChatPlace, type ChatLeft } from '../lib/chatPlace';
  import { ChatScroll } from '../lib/chatScroll';
  import { attachmentDrafts, attachmentMessage } from '../lib/uploads';
  import { uploadDraft } from '../lib/uploadDrafts.svelte';
  import ChatAttachments from './ChatAttachments.svelte';
  import Icon from './Icon.svelte';
  import ModelPicker from './ModelPicker.svelte';
  import { chatDrafts } from '../lib/drafts';
  import { places } from '../lib/places';
  import { initialPoll, Poller, type PollState } from '../lib/poller';
  import {
    answerChars,
    answering,
    hintText,
    MAX_ANSWER_CHARS,
    openQuestions,
    questionsApi,
    type AnswerBody,
    type Question,
  } from '../lib/questions';
  import type { ChatSignals } from '../lib/sessionStatus';
  import { idle, submit } from '../lib/submit';
  import ChatHold from './ChatHold.svelte';
  import ChatPermission from './ChatPermission.svelte';
  import ChatQuestion from './ChatQuestion.svelte';
  import { api, type PermissionDecision } from '../lib/api';
  import type { PendingApproval, RunTree } from '../lib/api-types';
  import { requestCall } from '../lib/conversation';
  import ChatRecovery from './ChatRecovery.svelte';
  import ChatRun from './ChatRun.svelte';
  import ChatWaiting from './ChatWaiting.svelte';
  import HeldRequests from './HeldRequests.svelte';
  import BrandMark from './BrandMark.svelte';
  import ErrorMessage from './ErrorMessage.svelte';
  import HiddenBanner from './HiddenBanner.svelte';
  import PollStatus from './PollStatus.svelte';
  import type { ArtifactEntry } from '../lib/api-types';
  import { readRunArtifacts, RunArtifacts, type RunListing } from '../lib/artifactStrip';
  import { emptyFindings, onFindingChange, SessionFindings } from '../lib/findingRows';
  import { reviews } from '../lib/reviews';
  import {
    closedCompletion,
    Completer,
    projectSessions,
    projectSkills,
    sessionArtifacts,
  } from '../lib/completion';
  import CompletionList from './CompletionList.svelte';

  /** The cards at the foot of the conversation that wait for the user: the queued and held
   * messages, the held work requests, the stopped research, the requests to approve and the
   * open questions. Their buttons act at once, so a press on one is watched (`pressed`). */
  const CARDS = '.waiting-messages, .stopped-card, .permission, .hold, .question.open';

  let {
    projectId,
    sessionId,
    closed,
    signals = $bindable(null),
    subagents = null,
    showAgents = null,
    showArtifact = null,
    tree = null,
    showAgent = null,
    modelUnavailable = null,
  }: {
    projectId: string;
    sessionId: string;
    closed: boolean;
    signals?: ChatSignals | null;
    /** "2 active subagents", while any run. */
    subagents?: string | null;
    showAgents?: (() => void) | null;
    /** Open an artifact from a strip in the session's Artifacts panel (B10, item 6). */
    showArtifact?: ((entry: ArtifactEntry) => void) | null;
    /** The session's run tree, for agents' names and children's outcomes (B10). */
    tree?: RunTree | null;
    /** Opens a delegation's card in the Agents panel. */
    showAgent?: ((delegation: string) => void) | null;
    /** What failed, while the research its Resume continues waits for the model service:
     * what the user writes meanwhile waits for that Resume (D100). */
    modelUnavailable?: string | null;
  } = $props();
  let attach = $state<ReturnType<typeof ChatAttachments> | null>(null);
  let box = $state<HTMLTextAreaElement | null>(null);
  // `@` artifacts, `#` sessions and `/` skills (B10, item 6): client-side text only.
  const completion = $state(closedCompletion());
  const completer = untrack(
    () =>
      new Completer(completion, {
        artifacts: () => sessionArtifacts(projectId, sessionId),
        sessions: () => projectSessions(projectId),
        skills: () => projectSkills(projectId),
      }),
  );
  const matches = $derived(completion.trigger ? completer.matches() : []);
  const listbox = untrack(() => `completion-${projectId}-${sessionId}`);
  /** Follows the box's text and caret, opening, filtering or closing the list. */
  function follow() {
    if (box) completer.update(box.value, box.selectionStart ?? box.value.length);
  }
  function complete(index?: number) {
    if (!box) return;
    const done = completer.choose(draft.text, box.selectionStart ?? draft.text.length, index);
    if (!done) return;
    draft.text = done.text;
    const field = box;
    // The caret goes after the inserted text once the box shows it.
    queueMicrotask(() => {
      field.focus();
      field.setSelectionRange(done.caret, done.caret);
    });
  }
  /** The list's keys: arrows move, Enter chooses, Escape closes. */
  function completionKey(event: KeyboardEvent): boolean {
    if (!completion.trigger || event.ctrlKey || event.metaKey || event.altKey) return false;
    if (event.key === 'Escape') completer.dismiss();
    else if (!matches.length) return false;
    else if (event.key === 'ArrowDown') completer.move(1);
    else if (event.key === 'ArrowUp') completer.move(-1);
    else if (event.key === 'Enter' && !event.shiftKey) complete();
    else return false;
    event.preventDefault();
    event.stopPropagation();
    return true;
  }
  let attachMenu = $state(false);
  const scope = untrack(() => `${projectId}:${sessionId}`);
  let draft = $state(chatDrafts.load(scope).draft ?? { text: '' });
  let persisted = $state(true);
  /** The text of a send that failed: its ID is kept for a retry until the draft changes. */
  let failed: { text: string; attachments: string[] } | null = null;
  const uploads = untrack(() => uploadDraft(projectId, sessionId));
  const attachments = $derived(uploads.files);
  const uploading = $derived(uploads.busy);
  const incomplete = $derived(uploads.pending.length > 0);
  const attached = $derived(attachments.map((file) => file.upload_id));
  let attachmentsPersisted = $state(true);
  $effect(() => {
    attachmentsPersisted = attachments.length
      ? attachmentDrafts.save(scope, $state.snapshot(attachments))
      : attachmentDrafts.clear(scope);
  });
  // Raw, so that a run nothing was read of stays the same object: its transcript is not made
  // again at each poll.
  let view = $state.raw<PollState<ChatView>>(initialPoll());
  let feed: ChatFeed | null = null;
  let feedPoller: Poller<ChatView> | null = null;
  /** The message being sent, shown at once until the chat reads it back (`id`). */
  let outgoing = $state<{ text: string; id: string | null } | null>(null);
  const sending = $state(idle());
  const asking = $state(idle());
  const chat = $derived(view.data);
  const echo = $derived(
    outgoing !== null &&
      !(outgoing.id !== null && chat?.messages.some((item) => item.message_id === outgoing?.id))
      ? outgoing.text
      : null,
  );
  // Messages not yet in a run's transcript: queued, held or refused. Each message shows
  // once, however many runs it was given to (the owner, 2026-12-15).
  const waiting = $derived(chat ? pendingMessages(chat.messages, chat.runs) : []);
  const runs = $derived(chat?.runs ?? null);
  const transcripts = $derived(runs ? shownMessages(runs) : null);
  // The messages the current run was started for go above it, the rest under it.
  const before = $derived(chat ? startedBy(waiting, chat.runs.at(-1)) : []);
  const after = $derived(waiting.filter((message) => !before.includes(message)));
  /** The held messages, by ID: listed, or marked held where a transcript shows them. */
  const heldMessages = $derived(
    new Map(
      (chat?.messages ?? [])
        .filter((message) => message.state === 'held')
        .map((message) => [message.message_id, message]),
    ),
  );
  /** The session's work requests held for the user, as its held messages are. */
  const requests = $derived(chat?.requests ?? []);
  const held = $derived(heldMessages.size > 0 || requests.length > 0);
  /** The roots of the research held items wait on: their research offers Stop this research. */
  const heldRoots = $derived(
    new Set(
      [
        ...(chat?.messages ?? []).filter((item) => item.state === 'held').map((item) => item.root),
        ...requests.map((item) => item.root),
      ].filter((root): root is string => root !== null),
    ),
  );
  /** The other items held for the same research as a held one (`heldWith`). */
  const others = (root: string | null, id: string) =>
    heldWith(root, id, chat?.messages ?? [], requests);
  /** The messages whose bubble in a transcript says how they wait: the held ones, and those
   * sent again and not yet answered. */
  const marked = $derived(
    new Map(
      (chat?.messages ?? [])
        .filter(
          (message) =>
            message.state === 'held' ||
            (message.state === 'queued' && message.reason === 'sent_again'),
        )
        .map((message) => [message.message_id, message]),
    ),
  );
  const starting = $derived(chat ? startingText(chat, waiting) : null);
  const combined = $derived(attachmentMessage(draft.text, attachments));
  const bytes = $derived(messageBytes(combined));
  const questions = $derived(chat?.questions ?? null);
  /** The closed questions of each run that has any. */
  const closedQuestions = $derived.by(() => {
    const found = new Map<string, Question[]>();
    for (const question of questions ?? [])
      if (question.state !== 'open')
        found.set(question.run, [...(found.get(question.run) ?? []), question]);
    return found;
  });
  const open = $derived(chat ? openQuestions(chat.questions) : []);
  /** The question a message answers now: the oldest open one of the run holding the session. */
  const next = $derived(chat ? answering(chat.questions, chat.lease) : null);
  const waitingOn = $derived(open.filter((question) => question.run === chat?.lease?.run).length);
  // Read again with each poll, so the questions' ages move on.
  const now = $derived(chat ? Date.now() : 0);
  /** A message that answers a question holds no more than an answer may. */
  const chars = $derived(next ? answerChars(combined) : 0);
  const tooLong = $derived(bytes > MAX_MESSAGE_BYTES || chars > MAX_ANSWER_CHARS);
  const cannotSend = $derived(
    sending.busy ||
      uploading ||
      incomplete ||
      (!draft.text.trim() && !attachments.length) ||
      tooLong,
  );
  // Requests that wait for the user's answer (D76, D97): connector calls the middleware holds,
  // and research code's network and package requests, polled with the chat.
  let permissions = $state<PendingApproval[]>([]);
  /** How many more of the project's requests wait than the listing carries. */
  let unlisted = $state(0);
  $effect(() => {
    const project = projectId,
      session = sessionId;
    let read: object | null = null;
    return new Poller(
      (signal) => api.permissionRequests(project, session, signal),
      (value) => {
        // Each read that came back, once. A read that begins, one that failed and one the
        // hidden page paused all carry the last list again, with the requests answered since.
        if (value.phase !== 'observed' || !value.data || value.data === read) return;
        read = value.data;
        // A workspace without approvals answers no list: none wait.
        const requests = value.data.requests;
        if (Array.isArray(requests)) permissions = requests.filter((item) => !item.timed_out);
        const truncated = value.data.truncated;
        unlisted = typeof truncated === 'number' && truncated > 0 ? truncated : 0;
      },
      { intervalMs: 2000 },
    ).watch();
  });
  /** The cards that wait for an answer at the foot: which they are, and where the lowest of
   * them sits. One that comes or goes, and anything that moves them without the reader's
   * doing — a held message above them, the box grown shorter — may put a button under a
   * press meant for another's (`pressed`, `cardsPlaced`). */
  const cards = $derived(
    [
      ...waiting.map((message) => message.message_id),
      ...requests.map((request) => request.request_id),
      ...permissions.map((request) => `${request.source}:${request.kind}:${request.seq}`),
      ...open.map((question) => question.question_id),
    ].join(' '),
  );
  let cardsAt = -1;
  let cardsMoved = -Infinity;
  /** Take where the cards are now. `moved` where the reader did not put them there: a scroll
   * of theirs leaves what they are about to press where their eyes have it. */
  function cardsPlaced(moved: boolean): void {
    // The lowest of them, which every card above moves with: each is a child of the
    // conversation, and they are its last, so the look is a few matches long.
    const shown = [...(content?.children ?? [])];
    const last = shown.reverse().find((item) => item.matches(CARDS)) ?? null;
    const at = last ? Math.round(last.getBoundingClientRect().top) : -1;
    if (at === cardsAt) return;
    cardsAt = at;
    if (moved) cardsMoved = performance.now();
  }
  $effect(() => {
    void cards;
    cardsMoved = performance.now();
    cardsPlaced(false);
  });
  /** The session's automatic continuations, which the conversation shows folded. */
  const continuations = $derived(
    new Set(
      (chat?.messages ?? [])
        .filter((message) => message.author === CONTINUATION_AUTHOR)
        .map((message) => message.message_id),
    ),
  );
  async function answerPermission(request: PendingApproval, decision: PermissionDecision) {
    await api.answerPermission(projectId, request, decision, sessionId);
    permissions = permissions.filter(
      (item) =>
        !(item.seq === request.seq && item.kind === request.kind && item.source === request.source),
    );
  }
  $effect(() => {
    signals = chat
      ? {
          service: chat.service,
          lease: chat.lease?.run ?? null,
          questions: waitingOn + permissions.length,
          held,
        }
      : null;
  });
  // The reviewer's findings the conversation shows (B10, item 4): each read when first
  // shown, again at the chat's cadence while a run holds the session, and again whenever
  // the review panel changes one.
  const findingState = $state(emptyFindings());
  let findingPoller: Poller<void> | null = null;
  const findings = untrack(
    () =>
      new SessionFindings(
        findingState,
        (finding) => reviews.finding(projectId, sessionId, finding),
        () => findingPoller?.poke(),
      ),
  );
  $effect(() => {
    const project = projectId,
      session = sessionId;
    const poller = (findingPoller = new Poller(
      (signal) =>
        findings.refresh(
          untrack(() => (chat?.lease ?? null) !== null),
          untrack(() => (chat?.runs ?? []).map((run) => run.run)),
          signal,
        ),
      () => {},
      { intervalMs: 1500 },
    ));
    const off = onFindingChange(project, session, () => findings.invalidate());
    const stop = poller.watch();
    return () => {
      off();
      stop();
    };
  });
  // The runs' artifact lists, for the strips of files under the work groups (B10, item 6).
  const artifactState = $state<Record<string, RunListing>>({});
  const artifacts = untrack(
    () => new RunArtifacts(artifactState, (run) => readRunArtifacts(projectId, sessionId, run)),
  );
  /** Whether a run is working now, rather than waiting for an answer. */
  const live = (run: WatchedRun) =>
    run.state === 'active' && chat?.lease?.run === run.run && waitingOn === 0;

  // The conversation follows its newest output while the reader is there (chatScroll.ts),
  // and otherwise keeps their place as the runs above it change (chatPlace.ts). Cards,
  // pictures and math take their heights at times of their own, so its size is watched, and
  // its box's, rather than the chat's reads. Back and Forward bring the reader back to what
  // they left: the runs shown, and their place in them or at the newest output.
  let history = $state<HTMLDivElement | null>(null);
  let content = $state<HTMLDivElement | null>(null);
  const left = places.kept<ChatLeft>('chat');
  const scroll = new ChatScroll(!left?.item);
  const place = new ChatPlace(left?.item);
  $effect(() =>
    places.keep('chat', () => {
      const from = chat?.runs[0]?.run;
      if (!chat || !history || !from) return left;
      const item = scroll.following ? null : place.leave(history);
      return { from, opened: chat.opened, item } satisfies ChatLeft;
    }),
  );
  let following = $state(true);
  /** Show whether new output is followed. Jump to latest goes once it is: a keyboard that
   * was on it goes on in the conversation. */
  function showFollowing(): void {
    if (scroll.following && document.activeElement?.matches('.jump-latest'))
      history?.focus({ preventScroll: true });
    following = scroll.following;
  }
  /** When the reader last set out upwards, or moved a finger. A smooth scroll takes a moment
   * to get anywhere: what arrives in it is not to take them down first. */
  let setOut = -Infinity;
  const settingOut = () => performance.now() - setOut < 200;
  /** Whether text is selected in the conversation, or from it past its edge. */
  function selecting(): boolean {
    const selection = window.getSelection();
    return (
      history !== null &&
      selection !== null &&
      !selection.isCollapsed &&
      selection.getRangeAt(0).intersectsNode(history)
    );
  }
  function scrolled(): void {
    if (!history) return;
    place.scrolled(history);
    scroll.scrolled(history);
    cardsPlaced(false);
    showFollowing();
  }
  /** The conversation or its box changed size. */
  function resized(): void {
    if (!history) return;
    scroll.grewAbove(place.keep(history));
    const to = scroll.resized(history, selecting() || settingOut());
    if (to !== null) {
      // From a pixel above: a browser that had to scroll back as the last lines went, such
      // as "Loading…", would else return to where it was once the conversation grows.
      history.scrollTop = to - 1;
      history.scrollTop = to;
      place.forget();
    }
    cardsPlaced(true);
    showFollowing();
  }
  /** Go to the newest output and follow it again. */
  function toLatest(): void {
    if (!history) return;
    // Text left selected further up would keep the page from following.
    if (selecting()) window.getSelection()?.removeAllRanges();
    place.forget();
    setOut = -Infinity;
    history.scrollTop = scroll.latest(history);
    showFollowing();
  }
  /** Whether a fold is open. A button that gives way to what it opens, as Draw this figure
   * does, is gone. */
  const isOpen = (fold: Element) =>
    !fold.isConnected || fold.matches('[open] > summary, [aria-expanded="true"]');
  $effect(() => {
    const box = history,
      inside = content;
    if (!box || !inside) return;
    const sizes = new ResizeObserver(resized);
    sizes.observe(box);
    sizes.observe(inside);
    let pointerDown = -Infinity;
    /** The reader goes on from the place kept for them; there is none before the
     * conversation is read. */
    const goesOn = () => {
      if (chat) place.forget();
    };
    const pressed = (event: MouseEvent) => {
      // Begun after the cards' last move and within half a second of it: meant for what was
      // there before. A key's press has no detail, and answers the card that has the focus.
      if (
        event.detail > 0 &&
        cardsMoved <= pointerDown &&
        pointerDown - cardsMoved < 500 &&
        (event.target as Element).closest(`:is(${CARDS}) button`)
      ) {
        event.stopPropagation();
        return;
      }
      goesOn();
      // A menu opens over the conversation and is no fold of it.
      const fold = (event.target as Element).closest(
        'summary, [aria-expanded]:not([aria-haspopup])',
      );
      // In the next frame it is open or closed, and the observer above not yet told.
      if (fold)
        requestAnimationFrame(() => {
          scroll.folded(box, isOpen(fold));
          showFollowing();
        });
    };
    const moved = (event: Event) => {
      const { deltaX, deltaY, ctrlKey } = event as WheelEvent;
      // Sideways a wheel goes nowhere here, as at the end of the swipe that went back.
      if (Math.abs(deltaX) > Math.abs(deltaY)) return;
      goesOn();
      // With Ctrl held, a wheel changes the size of the page's text and goes nowhere.
      if (event.type === 'touchmove' || (deltaY < 0 && !ctrlKey)) setOut = performance.now();
      if (event.type === 'pointerdown') pointerDown = performance.now();
    };
    const typed = (event: KeyboardEvent) => {
      goesOn();
      if (['PageUp', 'Home', 'ArrowUp'].includes(event.key)) setOut = performance.now();
      // The browser's own scroll to the end stops short of what is written meanwhile.
      if (event.key !== 'End' || event.target !== box || event.shiftKey) return;
      event.preventDefault();
      toLatest();
    };
    const listening = new AbortController();
    const { signal } = listening;
    // Before the cards' own handlers.
    box.addEventListener('click', pressed, { signal, capture: true });
    box.addEventListener('keydown', typed, { signal });
    for (const input of ['wheel', 'touchmove', 'pointerdown'])
      box.addEventListener(input, moved, { signal, passive: true });
    return () => {
      sizes.disconnect();
      listening.abort();
    };
  });
  /** The runs the user asked to see are being read. */
  let readingEarlier = $state(false);
  /** Add the runs before the oldest shown, read at once. */
  function showEarlier(): void {
    feed?.showEarlier();
    readingEarlier = true;
    feedPoller?.poke();
  }
  // Just before an update that changes which runs are above, as earlier ones arrive, and
  // just after it.
  $effect.pre(() => {
    const oldest = chat?.runs[0]?.run;
    const box = untrack(() => history);
    if (!box) return;
    const changing = box.querySelector<HTMLElement>('.transcript')?.dataset.run !== oldest;
    if (changing || untrack(() => readingEarlier)) place.mark(box);
  });
  $effect(() => {
    const box = untrack(() => history);
    if (!chat || !box) return;
    // The observer is not told when what came below is as tall as what left above.
    if (place.kept) untrack(resized);
    // The button goes once the first run is shown and read, and leaves its focus to the box.
    if (!chat.reading && !chat.earlier && document.activeElement?.matches('.show-earlier'))
      box.focus({ preventScroll: true });
    readingEarlier = chat.reading;
  });

  $effect(() => {
    const project = projectId,
      session = sessionId;
    view = initialPoll();
    const reading = new ChatFeed(
      {
        messages: (after, signal) => chatApi.messages(project, session, after, signal),
        events: (run, after, signal) => chatApi.events(project, session, run, after, signal),
        questions: (open, signal) => questionsApi.list(project, session, open, signal),
        runs: (signal) => api.session(project, session, signal).then((detail) => detail.runs),
      },
      () => !scroll.following,
      left,
    );
    feed = reading;
    const poller = (feedPoller = new Poller(
      (signal) => reading.read(signal),
      (value) => {
        view = value;
      },
      { intervalMs: 1500 },
    ));
    return poller.watch();
  });
  $effect(() => {
    if (draft.text) persisted = chatDrafts.save(scope, $state.snapshot(draft));
    else chatDrafts.clear(scope);
    // A changed draft gives up the failed send: the same text later is a new message.
    if (
      failed !== null &&
      (draft.text !== failed.text ||
        JSON.stringify(attached) !== JSON.stringify(failed.attachments))
    ) {
      void forgetMessage(projectId, sessionId, failed.text, failed.attachments);
      failed = null;
    }
  });

  async function send() {
    const text = draft.text;
    const files = [...attached];
    // The question the box said the message answers: a different one now refuses it, and
    // the draft stays for the user to read the chat again.
    const answers = next?.question_id ?? null;
    outgoing = { text, id: null };
    // The message goes to the foot of the conversation, and the reader with it.
    void tick().then(toLatest);
    const sent = await submit(sending, async () => {
      const answer = await sendMessage(projectId, sessionId, text, undefined, answers, files);
      // An answer to a question shows with the question, not as a message.
      outgoing = answer.message ? { text, id: answer.message.message_id } : null;
    });
    failed = sent ? null : { text, attachments: files };
    if (!sent) outgoing = null;
    if (sent) {
      // A new message sends no held input (RS-12): read the chat again now, for its place.
      feedPoller?.poke();
      if (draft.text === text) draft.text = '';
      uploads.files = attachments.filter((file) => !files.includes(file.upload_id));
    }
  }
  async function resume() {
    if (await submit(asking, () => chatApi.resume(projectId, sessionId).then(() => undefined)))
      feed?.recheck();
  }
  /** Send a held message again, once, as fresh input, or discard it (RS-11, RS-12). */
  async function settle(message: ChatMessage, action: SettleAction) {
    const request = () =>
      chatApi.settle(projectId, sessionId, message.message_id, action).then(() => undefined);
    if (await submit(asking, request)) {
      feed?.recheck();
      feedPoller?.poke();
    }
  }
  /** The same for a held work request (RS-6b, RS-12). */
  async function settleRequest(item: HeldRequest, action: SettleAction) {
    const request = () =>
      chatApi.settleRequest(projectId, sessionId, item.request_id, action).then(() => undefined);
    if (await submit(asking, request)) {
      feed?.recheck();
      feedPoller?.poke();
    }
  }
  /** Stop the research, and with it any automatic retry, queued or waiting (D100). */
  async function stop() {
    if (await submit(asking, () => chatApi.stop(projectId, sessionId).then(() => undefined)))
      feed?.recheck();
  }
  /** Stop one research alone, whose latest Resume failed (RS-11, RS-12). */
  async function stopResearch(root: string) {
    const request = () => chatApi.stopResearch(projectId, sessionId, root).then(() => undefined);
    if (await submit(asking, request)) feed?.recheck();
  }
  async function answer(question: Question, body: AnswerBody) {
    await questionsApi.answer(projectId, sessionId, question.question_id, body);
  }
</script>

{#snippet closedQuestion(question: Question)}
  <ChatQuestion {question} {now} answer={(body) => answer(question, body)} />
{/snippet}
{#snippet transcript(run: WatchedRun)}
  <ChatRun
    {run}
    {projectId}
    questions={closedQuestions.get(run.run)}
    question={closedQuestion}
    live={live(run)}
    {now}
    {subagents}
    {showAgents}
    {continuations}
    {sessionId}
    {findings}
    {artifacts}
    {showArtifact}
    {tree}
    {showAgent}
    repeated={transcripts?.repeated.get(run.run)}
    held={marked}
    {settle}
    busy={asking.busy}
    {others}
  />
{/snippet}

<svelte:window
  onpointerdown={(event) => {
    if (attachMenu && !(event.target as Element).closest?.('.composer-bar')) attachMenu = false;
  }}
  onbeforeunload={(event) => {
    if ((draft.text && !persisted) || (attachments.length && !attachmentsPersisted))
      event.preventDefault();
  }}
/>
<section class="chat" aria-label="Chat with the main agent">
  <!-- The scroll region must be keyboard reachable without moving focus to every message. -->
  <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
  <div
    class="chat-history"
    role="log"
    aria-label="Conversation"
    tabindex="0"
    bind:this={history}
    onscroll={scrolled}
  >
    <div bind:this={content}>
      {#if chat}
        {#if chat.earlier > 0 || readingEarlier}
          <button type="button" class="show-earlier" onclick={showEarlier}>
            {#if readingEarlier}Reading earlier messages…{:else}Show earlier messages<span
                class="muted"
              >
                &nbsp;· {chat.earlier}
                {chat.earlier === 1 ? 'exchange' : 'exchanges'}
              </span>{/if}
          </button>
        {/if}
        {#if chat.runs.length === 0 && waiting.length === 0}
          <div class="chat-welcome">
            <BrandMark size={48} />
            <h2>Where shall we begin?</h2>
            <p>Explore a problem, investigate a paper, or develop a new research direction.</p>
            <p class="muted">
              Your plan, documents, and research agents stay alongside the conversation.
            </p>
          </div>
        {/if}
        <!-- A screen reader reads out what is added to the log. The earlier runs are added
             in here instead, a part that is there before them and is not read out. -->
        <div class="earlier-runs" aria-live="off">
          {#each chat.runs.slice(0, chat.opened) as run (run.run)}{@render transcript(run)}{/each}
        </div>
        {#each chat.runs.slice(chat.opened) as run (run.run)}
          {#if run === chat.runs.at(-1) && before.length}<ChatWaiting messages={before} />{/if}
          {@render transcript(run)}
        {/each}
        <ChatWaiting
          messages={after}
          {starting}
          sending={echo}
          waitingForModel={modelUnavailable !== null}
          {settle}
          busy={asking.busy}
          {others}
        />
        <HeldRequests {requests} settle={settleRequest} busy={asking.busy} {others} />
        <ChatRecovery
          {projectId}
          {sessionId}
          {held}
          busy={asking.busy}
          {closed}
          {resume}
          {stop}
          {stopResearch}
          {heldRoots}
        />
        {#if asking.error}<ErrorMessage error={asking.error} />{/if}
      {/if}
      {#each permissions as request (`${request.source}:${request.kind}:${request.seq}`)}
        {#if request.kind === 'hold'}
          <ChatHold {request} answer={(decision) => answerPermission(request, decision)} />
        {:else}
          <ChatPermission
            {request}
            call={requestCall(chat?.runs ?? [], request)}
            answer={(decision) => answerPermission(request, decision)}
          />
        {/if}
      {/each}
      {#if unlisted}<p role="status" class="muted unlisted">
          {unlisted} more {unlisted === 1 ? 'request' : 'requests'} not shown: the project has more waiting
          than one listing carries, and they show as earlier ones are answered.
        </p>{/if}
      {#each open as question (question.question_id)}
        <ChatQuestion
          {question}
          {now}
          byMessage={!closed && next?.question_id === question.question_id}
          live={question.run === chat?.lease?.run}
          answer={(body) => answer(question, body)}
        />
      {/each}
    </div>
  </div>
  <div class="chat-composer">
    <!-- Here it shows wherever in the conversation the reader is. -->
    <PollStatus phase={view.phase} hasData={chat !== null} what="Chat views" />
    {#if !following}
      <button type="button" class="jump-latest" onclick={toLatest}>Jump to latest</button>
    {/if}
    {#if !closed}
      {#if next}<p role="status" class="hint">
          Your message will answer: <q>{hintText(next.text)}</q>{#if waitingOn > 1}
            (the oldest of the {waitingOn} open questions){/if}
        </p>{/if}
      <div class="composer-box">
        <ChatAttachments
          bind:this={attach}
          {projectId}
          {sessionId}
          disabled={sending.busy}
          actions={false}
        />
        <CompletionList
          id={listbox}
          state={completion}
          {matches}
          choose={(index) => complete(index)}
        />
        <label>
          <span class="sr-only">Message to the main agent</span><textarea
            aria-label="Message to the main agent"
            aria-autocomplete="list"
            aria-controls={completion.trigger ? listbox : undefined}
            aria-activedescendant={completion.trigger && matches.length
              ? `${listbox}-${completion.active}`
              : undefined}
            bind:this={box}
            bind:value={draft.text}
            placeholder={next
              ? 'Answer in your own words…'
              : 'Ask a question or guide the research… (@ artifact, # session, / skill)'}
            oninput={follow}
            onclick={follow}
            onblur={() => completer.close()}
            onkeyup={(event) => {
              if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') follow();
            }}
            onkeydown={(event) => {
              if (completionKey(event)) return;
              if ((event.ctrlKey || event.metaKey) && event.key === 'Enter' && !cannotSend) {
                event.preventDefault();
                void send();
              }
            }}
            rows="2"></textarea>
        </label>
        <div class="composer-bar">
          <div class="model-picker">
            <button
              type="button"
              class="round-button"
              aria-label="Attach files"
              aria-haspopup="menu"
              aria-expanded={attachMenu}
              disabled={sending.busy}
              onclick={() => (attachMenu = !attachMenu)}
            >
              <Icon name="plus" size={18} />
            </button>
            {#if attachMenu}<div class="model-popover attach-menu" role="menu">
                <button
                  type="button"
                  role="menuitem"
                  class="model-option"
                  onclick={() => {
                    attachMenu = false;
                    attach?.pick();
                  }}
                >
                  Upload files…
                </button><button
                  type="button"
                  role="menuitem"
                  class="model-option"
                  onclick={() => {
                    attachMenu = false;
                    attach?.stored();
                  }}
                >
                  Attach a stored file
                </button>
                <div class="composer-note">Or drop files on the box · up to 100 MiB each</div>
              </div>{/if}
          </div>
          <span class="spacer"></span>
          <ModelPicker {projectId} />
          <button
            type="button"
            class="send-button"
            disabled={cannotSend}
            title="Send (Ctrl / ⌘ + Enter)"
            onclick={send}
          >
            {#if sending.busy}Sending…{:else if next}Send as the answer{:else}<Icon
                name="send"
                size={16}
              /><span class="sr-only">Send message</span>{/if}
          </button>
        </div>
      </div>
      <HiddenBanner text={draft.text} />
      {#if bytes > MAX_MESSAGE_BYTES}<p role="alert">
          The message is {bytes.toLocaleString('en-US')} bytes; a message holds at most {MAX_MESSAGE_BYTES.toLocaleString(
            'en-US',
          )}.
        </p>{/if}
      {#if chars > MAX_ANSWER_CHARS}<p role="alert">
          As an answer, the message is {chars.toLocaleString('en-US')} characters; {'an answer holds at most'}
          {MAX_ANSWER_CHARS.toLocaleString('en-US')}.
        </p>{/if}
      <div class="composer-note">
        The agent reads your message at its next step · LaTeX supported · @ artifact, # session, /
        skill · Ctrl / ⌘ + Enter to send
      </div>
      {#if sending.error}<ErrorMessage error={sending.error} />{/if}
      {#if !persisted || !attachmentsPersisted}<p role="alert">
          Browser storage is unavailable. Keep this tab open or copy your message.
        </p>{/if}
    {:else}
      <p class="muted">The session is closed; it takes no messages.</p>
    {/if}
  </div>
</section>

<style>
  .chat {
    display: flex;
    flex-direction: column;
    min-height: 0;
    height: 100%;
  }
  .chat-composer {
    position: relative;
  }
  /* Over the foot of the conversation, which ends where the message box begins. */
  .jump-latest {
    position: absolute;
    bottom: 100%;
    left: 50%;
    transform: translateX(-50%);
    margin-bottom: 10px;
    border-radius: 16px;
    box-shadow: var(--shadow);
    font-size: 13px;
  }
  .show-earlier {
    display: block;
    margin: 0 auto 22px;
    font-size: 13px;
    border-radius: 16px;
  }
  label {
    display: block;
  }
  .unlisted {
    margin: 12px 0 0;
  }
  .attach-menu {
    left: 0;
    right: auto;
    width: 240px;
    gap: 4px;
  }
</style>
