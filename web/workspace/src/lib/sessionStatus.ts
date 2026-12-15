// SPDX-License-Identifier: MIT
/**
 * The one status the session header shows: whether anything is running and what the user
 * needs to do. Working counts the subagents (delegated tasks and independent checks) that
 * run now, and says nothing of them when none do.
 */
import type { RunTree, StatusPage } from './api-types';

/** What the session header needs from the chat panel's reads. */
export interface ChatSignals {
  service: boolean;
  /** The run that holds the session, by name. */
  lease: string | null;
  /** Questions the run holding the session waits on. */
  questions: number;
  /** Messages or work requests held for the user. */
  held: boolean;
}

export type StatusTone = 'working' | 'waiting' | 'stopped' | 'idle' | 'offline' | 'closed';

export interface SessionStatus {
  tone: StatusTone;
  label: string;
  /** More words after the label, such as "2 active subagents"; null for none. */
  detail: string | null;
}

export interface StatusInput {
  closed: boolean;
  /** Whether the run service is running. */
  service: boolean;
  /** Whether a run holds the session now. */
  running: boolean;
  /** Questions the run holding the session waits on. */
  questions: number;
  /** Messages or work requests held for the user. */
  held: boolean;
  /** The recovery status: unfinished work, a Resume or run in progress, an automatic retry
   * it waits for, and what failed when the model service could not be reached. */
  recovery:
    | (Pick<StatusPage, 'unfinished' | 'active'> &
        Partial<Pick<StatusPage, 'retry' | 'unavailable'>>)
    | null;
  subagents: number;
}

/** How many subagents run now: delegated runs the tree records as running. */
export function activeSubagents(tree: Pick<RunTree, 'runs'> | null): number {
  return (
    tree?.runs.filter((run) => run.role === 'delegated' && run.state === 'running').length ?? 0
  );
}

export function subagentText(count: number): string | null {
  return count > 0 ? `${count} active ${count === 1 ? 'subagent' : 'subagents'}` : null;
}

export function sessionStatus(input: StatusInput): SessionStatus {
  if (input.closed) return { tone: 'closed', label: 'Closed', detail: null };
  if (!input.service) return { tone: 'offline', label: 'Offline', detail: 'messages will wait' };
  if (input.questions > 0) return { tone: 'waiting', label: 'Needs your answer', detail: null };
  if (input.running || input.recovery?.active || input.subagents > 0)
    return { tone: 'working', label: 'Working', detail: subagentText(input.subagents) };
  // Between automatic attempts after a brief failure: Stop ends the retries (D100).
  if (input.recovery?.retry)
    return { tone: 'working', label: 'Retrying', detail: 'after a brief failure' };
  // Nothing retries a model service that could not be reached (the owner, 2026-12-15).
  if (input.recovery?.unavailable != null && input.recovery.unfinished > 0)
    return { tone: 'stopped', label: 'Model unavailable', detail: null };
  if (input.held || (input.recovery?.unfinished ?? 0) > 0)
    return { tone: 'stopped', label: 'Stopped', detail: null };
  return { tone: 'idle', label: 'Idle', detail: null };
}

/**
 * Whether the header offers Stop: while a run holds the session, a Resume is queued or runs,
 * an automatic retry waits for its next attempt, the research waits for the model service,
 * which holds back what the user writes meanwhile, or the latest Resume of the research
 * failed (`resumeRefused`). Stop always ends the retries (D100, the owner's decision of
 * 2026-12-15), and a stopped research's input waits for the user, so new messages are
 * answered on their own.
 */
export function canStop(
  input: Pick<StatusInput, 'closed' | 'running'> & {
    recovery: (StatusInput['recovery'] & Partial<Pick<StatusPage, 'root' | 'resumes'>>) | null;
  },
): boolean {
  const waits = input.recovery?.unavailable != null && input.recovery.unfinished > 0;
  return (
    !input.closed &&
    (input.running ||
      Boolean(input.recovery?.active) ||
      Boolean(input.recovery?.retry) ||
      waits ||
      resumeRefused(input.recovery) !== null)
  );
}

/**
 * Why the latest Resume of the research the recovery status shows did not start, when it
 * failed for any cause but the user's Stop and that research is unfinished: Stop is then
 * offered too, which stops it, so that research a Resume cannot continue always has a
 * way out (the coordinator's design).
 */
export function resumeRefused(
  recovery: (Pick<StatusPage, 'unfinished'> & Partial<Pick<StatusPage, 'root' | 'resumes'>>) | null,
): string | null {
  if (!recovery || recovery.unfinished === 0) return null;
  const latest = [...(recovery.resumes ?? [])]
    .filter((item) => item.root === recovery.root)
    .sort((a, b) => b.created - a.created)[0];
  return latest?.status === 'blocked' && latest.reason && latest.reason !== 'user_stop'
    ? latest.reason
    : null;
}
