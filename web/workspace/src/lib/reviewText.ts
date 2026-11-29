// SPDX-License-Identifier: MIT
/**
 * What the consistency reviews panel says about a review, its evidence and records, the
 * windows left unreviewed and the math checks, in words (E-11; docs/specs/consistency-
 * review.md). Every value comes from the server's records and is shown as text; the raw
 * record stays available behind a toggle in the views.
 */
import type { Json } from './api';
import { formatTime } from './format';
import type { Evidence, MathJob, MathQueue, Review } from './reviews';

/** A record's time: epoch seconds today, ISO text once the answers are typed (E-13). */
export function when(value: number | string | null | undefined): string {
  if (typeof value !== 'number') return formatTime(value);
  const time = new Date(value * 1000);
  return Number.isNaN(time.getTime()) ? String(value) : formatTime(time.toISOString());
}

const OUTCOMES: Readonly<Record<string, string>> = {
  pending: 'waiting to run',
  running: 'running',
  passed: 'passed: no inconsistency found in the reviewed evidence (not a proof)',
  findings: 'reported findings',
  inconclusive: 'inconclusive: the main claims could not be evaluated',
  capped:
    'capped: a limit ended it, which its summary names; the findings it recorded stand, ' +
    'and a window a limit cut short is reviewed again',
  failed: 'failed: reviewer error',
  dropped: 'dropped: lost to a restart',
};

/**
 * What a review's state means (CR-33); only `passed` reads as a pass. A failed or dropped
 * review's window is reviewed again, at most twice, and then left unreviewed (CR-34):
 * `unreviewed` says which.
 */
export function outcomeText(state: string, unreviewed = false): string {
  const said = Object.hasOwn(OUTCOMES, state) ? OUTCOMES[state]! : state;
  if (state !== 'failed' && state !== 'dropped') return said;
  return unreviewed
    ? `${said}; its window was left unreviewed after bounded retries`
    : `${said}; its window is due to be reviewed again`;
}

/** Whether the windows left unreviewed name this review. */
export function leftUnreviewed(windows: readonly Json[], review: string): boolean {
  return windows.some(
    (window) =>
      typeof window === 'object' &&
      window !== null &&
      !Array.isArray(window) &&
      window['review'] === review,
  );
}

/** States in which a review recorded what it covered. */
const COMPLETED = new Set(['passed', 'findings', 'inconclusive', 'capped']);

const KINDS: Readonly<Record<string, string>> = {
  checkpoint: 'Checkpoint review',
  terminal: 'Terminal review',
  confirmation: 'Confirmation review',
};

/** A review in one line: its kind, its outcome and when it was recorded. */
export function reviewLine(review: Review): string {
  const kind = Object.hasOwn(KINDS, review.kind) ? KINDS[review.kind]! : `${review.kind} review`;
  return `${kind}, ${review.state} · ${when(review.created)}`;
}

/** What a review covered: its feed range or pinned scope, coverage and cap (CR-14, CR-19). */
export function coverageText(review: Review): string {
  const scope =
    review.kind === 'confirmation'
      ? 'the pinned finding and its fix'
      : `feed entries ${review.start_seq} to ${review.end_seq}`;
  if (!COMPLETED.has(review.state))
    return `Its window was ${scope}; nothing was recorded as covered.`;
  const coverage = review.coverage_complete
    ? 'coverage complete within the available evidence'
    : 'coverage incomplete';
  const cap = review.cap_reached ? 'a limit was reached' : 'no limit was reached';
  return `Covered ${scope}; ${coverage}; ${cap}.`;
}

/** Which model reviewed, what it used, and of which limits (lab 38). */
export function usageText(review: Review): string {
  const model = review.resolved_model ?? 'an unknown model';
  const alias = review.alias ? ` (alias ${review.alias})` : '';
  const calls = `${review.calls} model ${review.calls === 1 ? 'call' : 'calls'}`;
  const tokens = `${review.input_tokens} input and ${review.output_tokens} output tokens`;
  const limits = review.config;
  if (limits === undefined)
    return (
      `Reviewed by ${model}${alias} with rubric ${review.rubric}: ${calls}, ${tokens} ` +
      `(${review.estimated_tokens} counted against its budget).`
    );
  return (
    `Reviewed by ${model}${alias} with rubric ${review.rubric}: ${calls} of at most ` +
    `${limits.max_turns}, ${tokens}; ${review.estimated_tokens} of its ` +
    `${limits.token_budget}-token budget counted, in at most ${limits.time_seconds} s. ` +
    `The project's reviewer makes at most ${limits.calls_per_hour} calls an hour.`
  );
}

const text = (value: Json | undefined): string =>
  typeof value === 'string' || typeof value === 'number' ? String(value) : '';

/**
 * Where a piece of evidence points, in words: a document block, a transcript message, an
 * execution or an artifact, as its locator names it.
 */
export function locatorText(locator: Record<string, Json>): string {
  if (text(locator['document'])) {
    const block = text(locator['block']) ? `, block ${text(locator['block'])}` : '';
    return `document ${text(locator['document'])} revision ${text(locator['revision'])}${block}`;
  }
  if (text(locator['execution'])) {
    const run = text(locator['run']) ? ` in run ${text(locator['run'])}` : '';
    return `execution ${text(locator['execution'])}${run}`;
  }
  if (locator['message'] !== undefined && text(locator['run']))
    return `message ${text(locator['message'])} of run ${text(locator['run'])}`;
  if (text(locator['finding']) && locator['response_revision'] === undefined)
    return `finding ${text(locator['finding'])} revision ${text(locator['revision'])}`;
  if (text(locator['entry']) && text(locator['field']))
    return `the ${text(locator['field'])} of ledger entry ${text(locator['handle']) || text(locator['entry'])}`;
  if (text(locator['entry']))
    return `ledger entry ${text(locator['handle']) || text(locator['entry'])} revision ${text(locator['revision'])}`;
  if (locator['artifact'] !== undefined)
    return `an artifact published by run ${text(locator['run']) || 'unknown'}`;
  return 'a pinned record';
}

/** A snapshot item in one line: what it is, where it points and whether it is whole. */
export function evidenceText(item: Evidence): string {
  const complete = item.complete ? 'complete' : 'incomplete: some content is not pinned';
  return `${item.kind}: ${locatorText(item.locator)} (${complete})`;
}

/** A window the reviews could not cover after bounded retries (CR-34). */
export function unreviewedText(window: Json): string {
  const found =
    typeof window === 'object' && window !== null && !Array.isArray(window) ? window : {};
  const failures = text(found['failures']) || 'several';
  if (found['type'] === 'confirmation')
    return `A confirmation review failed ${failures} times; its finding's fix stays unconfirmed.`;
  return `Feed entries ${text(found['start'])} to ${text(found['end'])} were left unreviewed after ${failures} failed reviews.`;
}

/**
 * Why the session's next review waits (lab 38): the reviewer's hourly calls are spent. A
 * re-check waits for every call it may make; once a review of the session's work took
 * its place, that work waits too, until it can leave the re-check its calls (CR-42).
 */
export function waitingText(waiting: Json): string {
  const found =
    typeof waiting === 'object' && waiting !== null && !Array.isArray(waiting) ? waiting : {};
  const used =
    `The project's reviewer used ${text(found['calls'])} of its ${text(found['limit'])} ` +
    `calls in the hour before ${when(found['since'] as number | undefined)}.`;
  if (found['type'] === 'confirmation') {
    const work = found['work'];
    const behind =
      typeof work === 'object' && work !== null && !Array.isArray(work)
        ? ` The session's work has waited behind it since ${when(work['since'] as number | undefined)}, ` +
          `needing ${text(work['needed'])} calls with the re-check's; once it has waited 30 ` +
          'minutes, one review of it starts on its own calls.'
        : '';
    return (
      `${used} A re-check of the session's findings waits for the ${text(found['needed'])} ` +
      "calls it may make, and starts at the next run once they are left; the session's " +
      `work is reviewed in its place at most once meanwhile.${behind}`
    );
  }
  const reserved = text(found['reserved']);
  return (
    `${used} The session's work since its last review waits for one review, which starts ` +
    'at the next run once calls are left' +
    (reserved ? `, with ${reserved} of them left for the re-check waiting before it.` : '.')
  );
}

/**
 * Why the session's reviews are off (lab 43's B6): no reviewer model is configured, so its
 * work is not reviewed; the run service said so once, with the time.
 */
export function offText(off: Json): string {
  const found = typeof off === 'object' && off !== null && !Array.isArray(off) ? off : {};
  const reason = text(found['reason']) || 'Consistency reviews are off.';
  return `${reason} (since ${when(found['since'] as number | undefined)})`;
}

/** An audit record in one line. */
export function recordText(record: Json): string {
  const found =
    typeof record === 'object' && record !== null && !Array.isArray(record) ? record : {};
  const head = `#${text(found['sequence'])} ${text(found['kind'])}`;
  const time = when(found['created'] as number | string | undefined);
  // What the reviewer checked and found consistent (CR-7).
  const payload = found['payload'];
  const checked =
    typeof payload === 'object' && payload !== null && !Array.isArray(payload)
      ? payload['checked']
      : undefined;
  const statement =
    typeof checked === 'object' && checked !== null && !Array.isArray(checked)
      ? text(checked['statement'])
      : '';
  return statement ? `${head}: ${statement} · ${time}` : `${head} · ${time}`;
}

/**
 * The configuration a review ran under (CR-35), and the classifier's label for the turn's
 * final message (CR-11), in words.
 */
export function identityText(review: Review): string {
  const classifier =
    typeof review.classifier === 'object' &&
    review.classifier !== null &&
    !Array.isArray(review.classifier)
      ? review.classifier
      : {};
  const config = `Configuration revision ${review.config_revision}.`;
  const label = text(classifier['label']);
  if (!label) return config;
  const reasons = [
    classifier['effects'] ? 'the turn had effects' : '',
    classifier['unresolved'] ? 'findings were unresolved' : '',
    classifier['completion_claim'] ? 'the agent claimed the work complete' : '',
  ].filter(Boolean);
  const why = reasons.length ? `, because ${reasons.join(' and ')}` : '';
  return `${config} The final message was classified ${label} by classifier ${text(classifier['version'])}${why}.`;
}

/** A math check in one line: what it checked and what it found. */
export function mathCheckText(check: MathJob): string {
  const what =
    check.kind === 'comment'
      ? 'Comment body'
      : check.kind === 'response'
        ? 'Finding explanation'
        : check.kind === 'statement'
          ? `Statement of ${check.statement?.handle ?? 'a ledger entry'}`
          : 'Document';
  return (
    `${what} revision ${check.revision}: ${check.state}, ${check.rejected} rejected, ` +
    `${check.unavailable} unavailable`
  );
}

/** A source waiting for, or held from, its math checks. */
export function queueText(item: MathQueue): string {
  const what =
    item.kind === 'comment'
      ? `comment ${item.entry ?? ''}`.trim()
      : item.kind === 'response'
        ? `finding ${item.finding ?? ''} response`.trim()
        : item.kind === 'statement'
          ? `statement of ${item.handle ?? item.entry ?? ''}`.trim()
          : `document ${item.document ?? ''}`.trim();
  const state = item.blocked ? `held: ${item.blocked}` : item.running ? 'running' : 'queued';
  return `${what} to revision ${item.target} (${item.completed} checked): ${state}`;
}
