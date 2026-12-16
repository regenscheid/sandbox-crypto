// SPDX-License-Identifier: MIT
// An `oauth` server's connection in words (docs/specs/managed-connectors-and-skills.md,
// MC-46, MC-51 to MC-60): its states and steps, its facts as text, an open sign-in and how it
// is completed, the scopes a Reconnect offers (those a call was refused for, within the
// server's `scopes_supported`, at most 32, none ticked of itself), who may connect and
// disconnect it and when, the summary and approvals it joins, and a sign-in page opened in a
// new tab, https alone, with no opener.
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ManagedServer } from './api-types';
import {
  askedScopes,
  attemptLine,
  beganSignIn,
  connectBlock,
  connectionLine,
  connectionWords,
  disconnectBlock,
  endedSignIn,
  heldSignIn,
  isLive,
  MAX_SCOPES,
  notRevoked,
  offeredScopes,
  openAttempt,
  openSignIn,
  readConnections,
  scopeRoom,
  stepLine,
  tokenLine,
} from './connections';
import { approvals, countText, eventDetail, summary } from './managed';
import { connected, managedOverview, meta, REGISTRATION, shown } from './managedTesting';

const oauth = (): ManagedServer => managedOverview().servers[2]!;
const HIDDEN = 'evil‮txt';

afterEach(() => {
  vi.unstubAllGlobals();
  endedSignIn('oauth-server');
  endedSignIn('other');
});

describe('a connection’s state', () => {
  it('reads a listing, and refuses an answer that is none', () => {
    const listed = readConnections({ connections: [shown(3), { server: 'x' }, null] });
    expect([...listed!.keys()]).toEqual(['oauth-server']);
    expect(readConnections({})).toBeNull();
    expect(readConnections(null)).toBeNull();
  });

  it('says each state and step, the operator’s host as such', () => {
    expect(connectionWords(shown(1))).toMatchObject({ key: 'awaiting_connection', mover: 'admin' });
    const waiting = shown(2, { state: 'connecting', step: 'awaiting_auth_hosts', host: 'auth.x' });
    expect(connectionWords(waiting)).toMatchObject({
      key: 'awaiting_auth_hosts',
      mover: 'operator',
    });
    expect(stepLine(waiting)).toContain('reaches auth.x, which the helper policy does not list');
    expect(connectionWords(connected(3))).toMatchObject({ key: 'connected', tone: 'ok' });
    expect(connectionWords(connected(3, { state: 'scope_needed' }))).toMatchObject({
      key: 'scope_needed',
      mover: 'admin',
    });
    expect(connectionWords(connected(3, { state: 'reconnect_needed' }))).toMatchObject({
      key: 'reconnect_needed',
      tone: 'failed',
    });
    const steps = ['discovering', 'ready', 'signing_in', 'exchanging'] as const;
    for (const step of steps) {
      const found = shown(2, { state: 'connecting', step });
      expect(connectionWords(found).key).toBe('connecting');
      expect(connectionLine(found)).toBe(stepLine(found));
    }
    expect(connectionLine(shown(2, { step: 'disconnecting' }))).toContain(
      'the registrar revokes its grant',
    );
    // A live connection's step is a reconnect's, its own state kept meanwhile.
    expect(stepLine(connected(4, { step: 'signing_in' }))).toMatch(/^A reconnect is under way/);
    expect(isLive(connected(4))).toBe(true);
    expect(isLive(shown(4, { state: 'connecting', step: 'exchanging' }))).toBe(false);
  });

  it('says who connected it, the scopes, the token and why it needs reconnecting', () => {
    expect(connectionLine(connected(3))).toMatch(/^Connected .* by authentik:carol\.$/);
    const wanting = connected(3, { state: 'scope_needed', wanted: ['write'] });
    expect(connectionLine(wanting)).toContain('refused for scopes its grant lacks: Reconnect asks');
    const refused = connected(3, {
      state: 'reconnect_needed',
      reason: 'the refresh token was refused (invalid_grant): connect it again',
    });
    expect(connectionLine(refused)).toBe(
      'Reconnect needed: the refresh token was refused (invalid_grant): connect it again.',
    );
    expect(tokenLine(connected(3))).toMatch(/^Expires .*; refreshed /);
    const failing = connected(3, { refresh_failure: 'no answer', expires_at: 1 });
    expect(tokenLine(failing)).toContain('Expired');
    expect(tokenLine(failing)).toContain(
      'the last refresh failed (no answer); the registrar tries again',
    );
    // One that needs reconnecting says why in its line, and is not tried again.
    expect(
      tokenLine({ ...failing, connection: { ...failing.connection, state: 'reconnect_needed' } }),
    ).not.toContain('refresh failed');
    expect(tokenLine(shown(1))).toBeNull();
    expect(
      connectionLine(shown(1, { reason: 'its callback did not come within ten minutes' })),
    ).toBe(
      'Not connected: an admin connects it, signing in at its authorization server. The last attempt: its callback did not come within ten minutes.',
    );
  });

  it('shows the server’s text as text, its hidden characters as code points', () => {
    const found = connected(3, { state: 'reconnect_needed', reason: HIDDEN });
    expect(connectionLine(found)).toContain('evil⟦U+202E⟧txt');
    expect(connectionLine(connected(3, { connected_by: HIDDEN }))).toContain('⟦U+202E⟧');
  });

  it('says an open sign-in, who began it and how it is completed', () => {
    const later = new Date(Date.now() + 300_000).toISOString();
    const app = shown(
      5,
      { state: 'connecting', step: 'signing_in' },
      {
        attempt: { by: 'authentik:carol', way: 'app', expires: later, outcome: 'open' },
      },
    );
    expect(openAttempt(app)).toEqual({ by: 'authentik:carol', way: 'app', expires: later });
    expect(attemptLine(app)).toContain('only the browser that began it completes it');
    const cli = shown(
      5,
      { state: 'connecting', step: 'signing_in' },
      {
        attempt: { by: 'cli:andy', way: 'cli', expires: later, outcome: 'open' },
      },
    );
    expect(attemptLine(cli)).toContain('begun by cli:andy with the CLI');
    expect(attemptLine(cli)).toContain('confirming it on the page the sign-in returns to');
    expect(attemptLine(cli)).toContain('managed connect --wait');
    const gone = shown(
      5,
      {},
      {
        attempt: { by: 'cli:andy', way: 'cli', expires: '2026-01-01T00:00:00Z', outcome: 'open' },
      },
    );
    expect(attemptLine(gone)).toContain('expired');
    // One whose answer came back is the exchange's, said by its step.
    const back = shown(
      5,
      {},
      {
        attempt: { by: 'cli:andy', way: 'cli', expires: later, outcome: 'called_back' },
      },
    );
    expect(openAttempt(back)).toBeNull();
    expect(openAttempt(shown(5, {}, { attempt: { by: 1 } }))).toBeNull();
  });

  it('says a revocation that left the grant valid upstream', () => {
    expect(notRevoked('not revoked: the authorization server names no revocation endpoint')).toBe(
      true,
    );
    expect(notRevoked('the old grant was not revoked (HTTP 400), so it stays valid')).toBe(true);
    expect(notRevoked('revoked at the authorization server (RFC 7009)')).toBe(false);
  });
});

describe('the scopes a Reconnect asks', () => {
  it('offers those a call was refused for, within scopes_supported, none granted or named', () => {
    const found = connected(3, {
      state: 'scope_needed',
      scopes: ['read'],
      wanted: ['read', 'write', 'admin', 'beyond', 'write', 'bad"scope'],
    });
    const server = { ...oauth(), scopes: ['admin'] };
    // Granted and the record's own are asked anyway; one the metadata does not support,
    // or no scope token, is never offered.
    expect(offeredScopes(found, server)).toEqual(['write']);
    expect(offeredScopes(found, { ...server, scopes: [] })).toEqual(['write', 'admin']);
    const unlisted = {
      ...found,
      connection: { ...found.connection, registration: { ...REGISTRATION, supported: null } },
    };
    expect(offeredScopes(unlisted, { ...server, scopes: [] })).toEqual([
      'write',
      'admin',
      'beyond',
    ]);
  });

  it('offers at most 32, and leaves room for the record’s own', () => {
    const many = Array.from({ length: 40 }, (_, at) => `s${at}`);
    const found = connected(3, {
      state: 'scope_needed',
      wanted: many,
      registration: { ...REGISTRATION, supported: null },
    });
    expect(offeredScopes(found, oauth())).toHaveLength(MAX_SCOPES);
    expect(scopeRoom({ ...oauth(), scopes: [] })).toBe(32);
    expect(scopeRoom({ ...oauth(), scopes: ['a', 'b', 'a'] })).toBe(30);
  });

  it('says the scopes an attempt asks besides those ticked, as control asks them', () => {
    const server = { ...oauth(), scopes: [] };
    expect(askedScopes(shown(1, { registration: REGISTRATION }), server)).toEqual(['read']);
    expect(
      askedScopes(connected(2, { scopes: ['read', 'write'] }), { ...server, scopes: ['x'] }),
    ).toEqual(['x', 'read', 'write']);
    expect(askedScopes(null, server)).toEqual([]);
  });
});

describe('who connects and disconnects', () => {
  const overview = managedOverview();
  it('refuses a member, and everyone without an admin group, as the routes do', () => {
    expect(connectBlock(oauth(), shown(1), overview, 'Only members of atlas-admins')).toBe(
      'Only members of atlas-admins',
    );
    const ungrouped = { ...overview, admin_group: null, app_credentials: false };
    for (const block of [
      connectBlock(oauth(), shown(1), ungrouped, null),
      disconnectBlock(connected(2), ungrouped, null),
    ])
      expect(block).toContain('need an admin group (D104)');
    expect(connectBlock(oauth(), shown(1), overview, null)).toBeNull();
    expect(disconnectBlock(connected(2), overview, null)).toBeNull();
  });

  it('says why a server cannot be connected now, and never a second disconnect', () => {
    const server = oauth();
    expect(
      connectBlock(
        { ...server, meta: { ...meta(2), status: 'disabled' } },
        shown(1),
        overview,
        null,
      ),
    ).toContain('restore it first');
    expect(connectBlock({ ...server, url: null }, shown(1), overview, null)).toContain('no URL');
    expect(connectBlock({ ...server, adopted: true }, shown(1), overview, null)).toContain(
      'adopts',
    );
    expect(connectBlock(server, null, overview, null)).toContain('not known here');
    const exchanging = shown(4, { state: 'connecting', step: 'exchanging' });
    expect(connectBlock(server, exchanging, overview, null)).toContain('exchanging');
    const unplugging = shown(5, { step: 'disconnecting' });
    expect(connectBlock(server, unplugging, overview, null)).toContain('revoking its grant');
    expect(disconnectBlock(unplugging, overview, null)).toContain('being disconnected');
    expect(disconnectBlock(shown(1), overview, null)).toBe('It is not connected.');
    // A sign-in under way may be ended.
    expect(
      disconnectBlock(shown(3, { state: 'connecting', step: 'signing_in' }), overview, null),
    ).toBeNull();
  });
});

describe('the summary and the approvals', () => {
  it('lists a sign-in waiting for an auth host, with the operator’s command', () => {
    const found = approvals(
      managedOverview(),
      new Map([
        [
          'oauth-server',
          shown(2, { state: 'connecting', step: 'awaiting_auth_hosts', host: 'auth.example.test' }),
        ],
      ]),
    );
    const waiting = found.find((item) => item.words.key === 'awaiting_auth_hosts')!;
    expect(waiting.title).toBe("oauth-server's sign-in at auth.example.test");
    expect(waiting.anchor).toBe('server:oauth-server');
    expect(waiting.words.mover).toBe('operator');
    expect(waiting.words.detail).toContain('reached auth.example.test');
    expect(waiting.words.detail).toContain('sandbox-science-worker policy add --helpers');
    expect(waiting.words.detail).toContain('[mcp_direct] auth_hosts');
    // A disabled server's waits for nothing.
    const off = managedOverview();
    off.servers[2]!.meta.status = 'disabled';
    expect(
      approvals(
        off,
        new Map([['oauth-server', shown(2, { step: 'awaiting_auth_hosts', host: 'a.b' })]]),
      ).map((item) => item.words.key),
    ).not.toContain('awaiting_auth_hosts');
  });

  it('counts a connection that waits, beside its projects’ states', () => {
    const overview = managedOverview();
    const server = overview.servers[2]!;
    server.assignments = [
      {
        project: 'p1',
        meta: meta(1, 'interactive', 'connected'),
        control: { state: 'served', reason: null, since: null, approval: null },
      },
    ];
    const needs = new Map([['oauth-server', connected(4, { state: 'reconnect_needed' })]]);
    expect(summary(overview, needs).map(countText)).toContain('1 reconnect needed');
    expect(summary(overview, needs).map(countText)).toContain('2 served');
    expect(summary(overview).map(countText)).not.toContain('1 reconnect needed');
    const waiting = new Map([
      ['oauth-server', shown(2, { state: 'connecting', step: 'awaiting_auth_hosts', host: 'a.b' })],
    ]);
    expect(summary(overview, waiting).map(countText)).toContain('1 awaiting the auth host');
    // Without control's status a project's state is its record's, the connection's own:
    // counted once.
    server.assignments[0]!.control = null;
    server.assignments[0]!.meta = meta(1, 'interactive', 'reconnect_needed');
    expect(summary(overview, needs).map(countText)).toContain('1 reconnect needed');
  });

  it('names a connection event’s step, host and outcome, never more', () => {
    const event = {
      event: 9,
      at: '2026-12-15T10:00:00Z',
      actor: 'registrar',
      way: 'owner',
      operation: 'discovered',
      kind: 'server',
      name: 'oauth-server',
      before: 1,
      after: 2,
      outcome: 'done' as const,
      detail: { by: 'registrar', outcome: 'awaiting_auth_hosts', host: 'auth.example.test' },
      undo: false,
    };
    expect(eventDetail(event)).toBe(
      'host auth.example.test · awaiting_auth_hosts · reported by the registrar',
    );
    expect(
      eventDetail({ ...event, operation: 'disconnected', detail: { revocation: 'not_named' } }),
    ).toBe('revocation not_named');
  });
});

describe('the sign-in page', () => {
  it('opens an https URL alone, in a new tab with no opener and no referrer', () => {
    const opened = vi.fn();
    vi.stubGlobal('window', { open: opened });
    const url = 'https://auth.example.test/authorize?client_id=c&state=s';
    expect(openSignIn(url)).toBe(true);
    expect(opened).toHaveBeenCalledWith(url, '_blank', 'noopener,noreferrer');
    for (const wrong of [
      'javascript:alert(1)',
      'http://auth.example.test/a',
      'not a url',
      'data:,x',
    ])
      expect(openSignIn(wrong)).toBe(false);
    expect(opened).toHaveBeenCalledTimes(1);
  });

  it('says another server’s sign-in this browser holds, which a Connect would end here', () => {
    expect(heldSignIn('oauth-server')).toBeNull();
    beganSignIn('other', new Date(Date.now() + 60_000).toISOString());
    expect(heldSignIn('oauth-server')).toBe('other');
    expect(heldSignIn('other')).toBeNull();
    endedSignIn('other');
    expect(heldSignIn('oauth-server')).toBeNull();
    beganSignIn('other', '2026-01-01T00:00:00Z');
    expect(heldSignIn('oauth-server')).toBeNull(); // expired
  });
});
