// SPDX-License-Identifier: MIT
/**
 * A managed `oauth` server's connection as the pages show it
 * (docs/specs/managed-connectors-and-skills.md, MC-46, MC-51 to MC-60, M7 as built): its
 * state and what is under way in words, its facts, the scopes a Reconnect may ask, an open
 * sign-in, why an admin may not connect or disconnect it here, and the opening of the
 * authorization server's sign-in page in a new tab of this browser, never this one. Every
 * value is the server's text, which the pages show as text through `visible()`.
 */
import type { ManagedOverview, ManagedServer, Shown } from './api-types';
import { formatTime } from './format';
import { stateWords, type StateWords } from './managed';
import { visible } from './text';

/** The most scopes one attempt asks, the record's own among them (MC-58). */
export const MAX_SCOPES = 32;
/** An OAuth scope token (RFC 6749, 3.3), as control takes one. */
const SCOPE = /^[\x21\x23-\x5B\x5D-\x7E]{1,128}$/;
const LIVE = new Set(['connected', 'scope_needed', 'reconnect_needed']);

/** The connections a listing answers, by server; null for an answer that is none, such
 * as an older workspace's. */
export function readConnections(found: unknown): Map<string, Shown> | null {
  const listed = (found as { connections?: unknown } | null)?.connections;
  if (!Array.isArray(listed)) return null;
  const shown = new Map<string, Shown>();
  for (const item of listed as Shown[]) {
    if (
      item !== null &&
      typeof item === 'object' &&
      typeof item.server === 'string' &&
      typeof item.revision === 'number' &&
      item.connection !== null &&
      typeof item.connection === 'object'
    )
      shown.set(item.server, item);
  }
  return shown;
}

/** Whether the connection holds a grant its server's connectors use. */
export function isLive(found: Shown | null): boolean {
  return found !== null && LIVE.has(found.connection.state);
}

/** The connection's state in words, for its pill: a sign-in waiting for the operator's
 * auth host is said as such. */
export function connectionWords(found: Shown): StateWords {
  const held = found.connection;
  return held.step === 'awaiting_auth_hosts' && !isLive(found)
    ? stateWords('awaiting_auth_hosts')
    : stateWords(held.state);
}

const STEPS: Record<string, (host: string) => string> = {
  discovering: () =>
    'The registrar is finding its authorization server and registering a client for this workspace.',
  awaiting_auth_hosts: (host) =>
    `Its sign-in reaches ${host}, which the helper policy does not list: the operator's to approve (Awaiting approval). The registrar goes on once it is listed.`,
  ready: () => 'Registered with its authorization server: ready for an admin to sign in.',
  signing_in: () => 'Signing in: waiting for the authorization server to send the browser back.',
  exchanging: () => 'The registrar is exchanging the sign-in for its tokens.',
  disconnecting: () =>
    'Disconnecting: the registrar revokes its grant once its calls in flight end, then its provider is deleted.',
};

/** What is under way, in words; null when nothing is. A live connection's is a reconnect's. */
export function stepLine(found: Shown): string | null {
  const held = found.connection;
  const said = held.step === null ? undefined : STEPS[held.step];
  if (said === undefined) return null;
  const step = said(held.host ? visible(held.host) : 'a host');
  return isLive(found) && held.step !== 'disconnecting'
    ? `A reconnect is under way. ${step}`
    : step;
}

/** The connection in a line (MC-46): "Connected 15 Dec by alice", or what it waits for. */
export function connectionLine(found: Shown): string {
  const held = found.connection;
  const by = held.connected_by ? ` by ${visible(held.connected_by)}` : '';
  const at = held.connected_at ? ` ${formatTime(held.connected_at)}` : '';
  switch (held.state) {
    case 'connected':
      return `Connected${at}${by}.`;
    case 'scope_needed':
      return `Connected${at}${by}. A call was refused for scopes its grant lacks: Reconnect asks those an admin ticks.`;
    case 'reconnect_needed':
      return `Reconnect needed: ${visible(held.reason ?? held.refresh_failure ?? 'its grant or client was refused')}.`;
    default:
      if (held.step !== null) return stepLine(found) ?? 'Connecting.';
      return `Not connected: an admin connects it, signing in at its authorization server.${held.reason ? ` The last attempt: ${visible(held.reason)}.` : ''}`;
  }
}

/** The access token's expiry and its refresh, for a live connection; null otherwise. */
export function tokenLine(found: Shown, now = Date.now()): string | null {
  const held = found.connection;
  if (!isLive(found)) return null;
  const parts: string[] = [];
  if (held.expires_at !== null) {
    const at = formatTime(new Date(held.expires_at).toISOString());
    parts.push(
      held.expires_at <= now
        ? `Expired ${at}: its calls are refused until it is refreshed or reconnected`
        : `Expires ${at}`,
    );
  } else parts.push('Its token response named no expiry');
  if (held.refreshed_at) parts.push(`refreshed ${formatTime(held.refreshed_at)}`);
  // One that needs reconnecting says why in its line: no refresh mends it.
  if (held.refresh_failure && held.state !== 'reconnect_needed')
    parts.push(
      `the last refresh failed (${visible(held.refresh_failure)}); the registrar tries again`,
    );
  return `${parts.join('; ')}.`;
}

export interface OpenAttempt {
  /** Who began it, by name. */
  by: string;
  /** The way it was begun: `app` or `cli`. */
  way: string;
  /** Until when its callback is taken. */
  expires: string;
}

/** The connection's sign-in still open (MC-55), as its answer names it: who began it, which
 * way and until when; null when none is, or its answer came back already. */
export function openAttempt(found: Shown): OpenAttempt | null {
  const attempt = found.attempt;
  if (attempt === null || typeof attempt !== 'object') return null;
  const { by, way, expires, outcome } = attempt as Record<string, unknown>;
  if (typeof by !== 'string' || typeof way !== 'string' || typeof expires !== 'string') return null;
  return outcome === 'open' ? { by, way, expires } : null;
}

/** An open sign-in in words, and how it is completed: one the app began only in the browser
 * session that began it; one the operator's CLI began by an admin's confirmation on the
 * page the authorization server returns to, or by the operator pasting that page's address
 * into the CLI (M7 as built: no route of the app takes it, as the address alone holds its
 * state). */
export function attemptLine(found: Shown, now = Date.now()): string | null {
  const attempt = openAttempt(found);
  if (attempt === null) return null;
  const until = formatTime(attempt.expires);
  const by = visible(attempt.by);
  if (Date.parse(attempt.expires) < now)
    return `The sign-in ${by} began expired ${until}: connect again.`;
  if (attempt.way === 'cli')
    return `Open until ${until}, begun by ${by} with the CLI: an admin signed in here completes it by opening the address the CLI printed and confirming it on the page the sign-in returns to; or the operator pastes that page's address into managed connect --wait.`;
  return `Open until ${until}, begun by ${by} in the app: only the browser that began it completes it.`;
}

/** The scopes a Connect or Reconnect offers to tick (MC-58, review M4): those a call was
 * refused for (`wanted`), each an OAuth scope token, within the server's
 * `scopes_supported` when its metadata lists them, less those granted and the record's own
 * (asked anyway); at most `MAX_SCOPES`. None is ticked unless an admin ticks it. */
export function offeredScopes(found: Shown, server: ManagedServer): string[] {
  const held = found.connection;
  const supported = held.registration?.supported ?? null;
  const asked = new Set([...held.scopes, ...server.scopes]);
  const offered: string[] = [];
  for (const scope of held.wanted) {
    if (offered.length === MAX_SCOPES) break;
    if (!SCOPE.test(scope) || asked.has(scope) || offered.includes(scope)) continue;
    if (supported !== null && !supported.includes(scope)) continue;
    offered.push(scope);
  }
  return offered;
}

/** The scopes an attempt asks besides those ticked, as control asks them (MC-54, MC-58):
 * the record's own; while live, those granted; and, when the record lists none, those the
 * server asks, within its `scopes_supported` when listed. */
export function askedScopes(found: Shown | null, server: ManagedServer): string[] {
  const held = found?.connection;
  const registration = held?.registration ?? null;
  const supported = registration?.supported ?? null;
  const granted = held !== undefined && isLive(found) ? held.scopes : [];
  const named = server.scopes.length
    ? []
    : (registration?.scopes ?? []).filter(
        (scope) => supported === null || supported.includes(scope),
      );
  return [...new Set([...server.scopes, ...granted, ...named])].slice(0, MAX_SCOPES);
}

/** How many more scopes an admin may tick: an attempt asks the record's own too. */
export function scopeRoom(server: ManagedServer): number {
  return Math.max(0, MAX_SCOPES - new Set(server.scopes).size);
}

const NO_ADMIN_GROUP =
  'Connecting and disconnecting a server through the app need an admin group (D104), which this workspace has not: every user would be an admin. The operator does it with managed connect and managed disconnect.';

/** Why this user may not connect or disconnect a server here at all: without an admin
 * group, everyone's, the login link's too, as the routes refuse it
 * (`require_credential_admin`); with one, a member's (`blocked`). */
function writeBlock(overview: ManagedOverview, blocked: string | null): string | null {
  return overview.app_credentials ? blocked : NO_ADMIN_GROUP;
}

/** Why Connect or Reconnect is not this user's here, or not now; null when it is. */
export function connectBlock(
  server: ManagedServer,
  found: Shown | null,
  overview: ManagedOverview,
  blocked: string | null,
): string | null {
  const write = writeBlock(overview, blocked);
  if (write !== null) return write;
  if (server.meta.status !== 'active') return 'It is disabled: restore it first.';
  if (server.url === null) return 'Its record names no URL: edit it first.';
  if (server.adopted)
    return `It adopts the provider ${visible(server.provider)}: an OAuth server's provider is the registrar's own.`;
  if (found === null) return 'Its connection is not known here: refresh the page.';
  if (found.connection.step === 'exchanging')
    return 'The registrar is exchanging its sign-in: wait for it.';
  if (found.connection.step === 'disconnecting')
    return 'The registrar is revoking its grant: wait for it.';
  return null;
}

/** Why Disconnect is not this user's here, or not now; null when it is. A second
 * Disconnect while the registrar revokes the grant is not offered. */
export function disconnectBlock(
  found: Shown | null,
  overview: ManagedOverview,
  blocked: string | null,
): string | null {
  const write = writeBlock(overview, blocked);
  if (write !== null) return write;
  if (found === null) return 'Its connection is not known here: refresh the page.';
  const held = found.connection;
  if (held.step === 'disconnecting')
    return 'It is being disconnected: the registrar is revoking its grant.';
  if (!isLive(found) && held.step === null) return 'It is not connected.';
  return null;
}

/** Whether a revocation's outcome says a grant was left valid upstream (MC-59): the admin
 * revokes it at the provider then. */
export function notRevoked(revocation: string): boolean {
  return /not revoked/.test(revocation);
}

/**
 * Opens the authorization server's sign-in page in a new tab of this browser: an https URL
 * alone, with no opener and no referrer, so that the page cannot reach or navigate the
 * workspace's tab, which is never sent away. Called from the click that asked it, as a
 * browser's popup blocker allows, and the tab is this browser's, whose binding cookie the
 * workspace's callback reads. `noopener` makes `window.open` answer null whether or not the
 * browser opened it, so the page keeps a way to open it again.
 */
export function openSignIn(url: string): boolean {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return false;
  }
  if (parsed.protocol !== 'https:') return false;
  window.open(parsed.href, '_blank', 'noopener,noreferrer');
  return true;
}

/** The server whose Connect this page asked last, and until when its sign-in is open: the
 * binding cookie each Connect sets is one for the browser, so a Connect of another server
 * leaves that sign-in unable to complete here. */
let began: { server: string; until: number } | null = null;

/** This page began a sign-in of `server`, open until `expires`: a Connect that only
 * started a discovery begins none, and sets no binding. */
export function beganSignIn(server: string, expires: string | null): void {
  const until = expires === null ? Number.NaN : Date.parse(expires);
  began = { server, until: Number.isFinite(until) ? until : Date.now() + 10 * 60_000 };
}

/** `server`'s sign-in begun here ended: done, superseded or expired. */
export function endedSignIn(server: string): void {
  if (began?.server === server) began = null;
}

/** Another server's sign-in this browser holds open, which a Connect of `server` would
 * leave unable to complete here; null when there is none. */
export function heldSignIn(server: string, now = Date.now()): string | null {
  return began !== null && began.server !== server && began.until > now ? began.server : null;
}
