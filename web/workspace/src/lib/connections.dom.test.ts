// SPDX-License-Identifier: MIT
// An `oauth` server's connection on the pages (docs/specs/managed-connectors-and-skills.md,
// MC-46, MC-47, MC-51 to MC-60, M7 as built): every user sees each state with its facts, a
// project's servers too; an admin connects (a discovery followed until the server is
// registered, then Continue to sign in, a deliberate click), the sign-in opened in a new tab
// with no opener, https alone, from the click that asked it, never in the workspace's tab;
// reconnects asking only the scopes ticked, none of itself and at most 32; disconnects after
// a confirmation that says what becomes of the grant, then sees the registrar's outcome; a
// connection that moved since it was read is read again and said; and without an admin
// group (D104) nobody connects or disconnects here.
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ManagedPage from '../views/ManagedPage.svelte';
import ProjectServers from '../views/ProjectServers.svelte';
import type { ManagedOverview, Shown, Viewer } from './api-types';
import { connected, managedOverview, meta, REGISTRATION, shown } from './managedTesting';
import { endedSignIn } from './connections';
import { places } from './places';
import { setViewer } from './viewer.svelte';

const MEMBER: Viewer = { user: 'bob', login: 'forward', admin: false, admin_group: 'atlas-admins' };
const ADMIN: Viewer = { ...MEMBER, user: 'carol', admin: true };
const REASON = 'Only members of the Authentik group atlas-admins can do this.';
const SIGN_IN = 'https://auth.example.test/authorize?client_id=client-1&state=test-state-0123';
const LATER = () => new Date(Date.now() + 600_000).toISOString();

const mounted: ReturnType<typeof mount>[] = [];
afterEach(async () => {
  for (const component of mounted.splice(0)) await unmount(component);
  document.body.innerHTML = '';
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  setViewer(null);
  endedSignIn('oauth-server');
  endedSignIn('other');
});

async function settle() {
  for (let i = 0; i < 10; i++) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
  }
}

function place(component: any, props: Record<string, unknown> = {}): HTMLElement {
  const target = document.createElement('div');
  document.body.append(target);
  mounted.push(mount(component, { target, props }));
  flushSync();
  return target;
}

const buttons = (target: ParentNode, text: string) =>
  [...target.querySelectorAll<HTMLButtonElement>('button')].filter(
    (item) => item.textContent?.trim() === text,
  );
const button = (target: ParentNode, text: string) => buttons(target, text)[0]!;
const card = (target: HTMLElement, name = 'oauth-server') =>
  target.querySelector<HTMLElement>(`[aria-label="Server ${name}"]`)!;
const text = (element: Element) => element.textContent!.replace(/\s+/g, ' ');

interface Sent {
  method: string;
  url: string;
  body: Record<string, unknown> | null;
}

/** A 409 of the store: with `revision`, a connection read before it moved (MC-3). */
function conflict(message: string, revision?: number): Response {
  const details = revision === undefined ? {} : { revision };
  return new Response(JSON.stringify({ error: { kind: 'conflict', message, details } }), {
    status: 409,
  });
}

/** The workspace: the records, and the connections `world.found` holds by server, which a
 * test moves as the registrar and the authorization server would; a POST to connect or
 * disconnect answers its route's answer, from the body sent. */
function serve(
  world: { found: Shown; others?: Shown[] },
  answers: Record<string, (body: Record<string, unknown>) => unknown> = {},
  overview: ManagedOverview = managedOverview(),
): Sent[] {
  const sent: Sent[] = [];
  vi.stubGlobal('innerWidth', 1400);
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, options?: RequestInit) => {
      const method = options?.method ?? 'GET';
      const body = options?.body
        ? (JSON.parse(String(options.body)) as Record<string, unknown>)
        : null;
      sent.push({ method, url, body });
      const path = url.replace(/^\/api\/v0/, '').replace(/\?.*$/, '');
      const listed = [world.found, ...(world.others ?? [])];
      if (path === '/managed') return new Response(JSON.stringify(overview));
      if (path === '/managed/events')
        return new Response(JSON.stringify({ events: [], next_before: null }));
      if (path === '/managed/connections')
        return new Response(JSON.stringify({ connections: listed }));
      const one = /^\/managed\/servers\/([^/]+)\/(connection|connect|disconnect)$/.exec(path);
      if (one && one[2] === 'connection')
        return new Response(JSON.stringify(listed.find((item) => item.server === one[1])));
      if (one && method === 'POST') {
        const made = answers[one[2]!]?.(body ?? {});
        if (made instanceof Response) return made;
        return new Response(JSON.stringify(made ?? {}));
      }
      return new Response(JSON.stringify({}));
    }),
  );
  return sent;
}

/** The overview with a second OAuth server, `other`, beside the first. */
function twoServers(): ManagedOverview {
  const overview = managedOverview();
  overview.servers.push({ ...overview.servers[2]!, name: 'other', provider: 'ss-mcp-other' });
  return overview;
}

const posts = (sent: Sent[]) => sent.filter((item) => item.method === 'POST');

describe('a connection, for every user to read', () => {
  const later = LATER();
  const states: [string, Shown, string, string[]][] = [
    ['awaiting', shown(1), 'Awaiting connection', ['Not connected: an admin connects it']],
    [
      'discovering',
      shown(2, { state: 'connecting', step: 'discovering' }),
      'Connecting',
      ['finding its authorization server and registering a client'],
    ],
    [
      'ready',
      shown(3, { state: 'connecting', step: 'ready', registration: REGISTRATION }),
      'Connecting',
      ['ready for an admin to sign in', 'https://auth.example.test', 'client-1'],
    ],
    [
      'signing in, begun by the CLI',
      shown(
        4,
        { state: 'connecting', step: 'signing_in', registration: REGISTRATION },
        {
          attempt: { by: 'cli:andy', way: 'cli', expires: later, outcome: 'open' },
        },
      ),
      'Connecting',
      ['begun by cli:andy with the CLI', 'managed connect --wait'],
    ],
    [
      'exchanging',
      shown(5, { state: 'connecting', step: 'exchanging', registration: REGISTRATION }),
      'Connecting',
      ['exchanging the sign-in for its tokens'],
    ],
    [
      'connected',
      connected(6, { scopes: ['read', 'write'] }),
      'Connected',
      ['by authentik:carol', 'Granted: read write', 'Expires', 'refreshed'],
    ],
    [
      'scope needed',
      connected(7, { state: 'scope_needed', wanted: ['admin'] }),
      'Scope needed',
      ['Refused to a call, not granted: admin'],
    ],
    [
      'reconnect needed',
      connected(8, {
        state: 'reconnect_needed',
        reason: 'the refresh token was refused (invalid_grant): connect it again',
        refresh_failure: 'the refresh token was refused (invalid_grant)',
      }),
      'Reconnect needed',
      ['Reconnect needed: the refresh token was refused (invalid_grant)', 'Expires'],
    ],
    [
      'disconnecting',
      shown(9, { step: 'disconnecting', registration: REGISTRATION, revoking: 2 }),
      'Awaiting connection',
      ['Disconnecting: the registrar revokes its grant', 'revoking 2 old grants'],
    ],
    [
      'not revoked',
      shown(10, {
        registration: { ...REGISTRATION, revocation_endpoint: null },
        revocation:
          "not revoked: the authorization server names no revocation endpoint, so the grant stays valid there until its owner revokes it, in the account's own settings for connected apps",
      }),
      'Awaiting connection',
      [
        'not revoked: the authorization server names no revocation endpoint',
        'names no revocation endpoint, so a disconnect cannot revoke',
      ],
    ],
  ];
  for (const [name, found, pill, said] of states) {
    it(`shows a member a connection ${name}, its actions disabled with the reason`, async () => {
      setViewer(MEMBER);
      serve({ found });
      const target = place(ManagedPage);
      await settle();
      const server = card(target);
      expect(server.querySelector('header .pill')?.textContent).toBe(pill);
      for (const words of said) expect(text(server)).toContain(words);
      const verb = ['connected', 'scope needed', 'reconnect needed'].includes(name)
        ? 'Reconnect'
        : 'Connect';
      expect(button(server, verb).disabled).toBe(true);
      expect(button(server, verb).title).toBe(REASON);
      const unplug = buttons(server, 'Disconnect')[0];
      if (['awaiting', 'ready', 'not revoked'].includes(name)) expect(unplug).toBeUndefined();
      else expect(unplug!.disabled).toBe(true);
    });
  }

  it('says a revocation that left a grant valid as a warning', async () => {
    setViewer(MEMBER);
    serve({ found: states[9]![1] });
    const target = place(ManagedPage);
    await settle();
    expect(card(target).querySelector('.warn-text')?.textContent).toContain('not revoked');
  });

  it('lists a sign-in waiting for its auth host among the approvals, with the command', async () => {
    setViewer(MEMBER);
    serve({
      found: shown(2, {
        state: 'connecting',
        step: 'awaiting_auth_hosts',
        host: 'auth.example.test',
      }),
    });
    const target = place(ManagedPage);
    await settle();
    expect(card(target).querySelector('header .pill')?.textContent).toBe('Awaiting the auth host');
    expect(text(card(target))).toContain('reaches auth.example.test');
    const approvals = text(target.querySelector('#managed-approvals')!);
    expect(approvals).toContain("oauth-server's sign-in at auth.example.test");
    expect(approvals).toContain('sandbox-science-worker policy add --helpers');
    expect(text(target.querySelector('.managed-summary')!)).toContain('1 awaiting the auth host');
  });

  it('shows the server’s text as text, never as markup', async () => {
    setViewer(MEMBER);
    serve({
      found: connected(3, {
        state: 'reconnect_needed',
        reason: '<img src=x onerror=alert(1)>',
        revocation: '<b>revoked</b>',
        registration: { ...REGISTRATION, issuer: 'https://auth.example.test/<i>x</i>' },
      }),
    });
    const target = place(ManagedPage);
    await settle();
    const server = card(target);
    expect(server.querySelector('img')).toBeNull();
    expect(server.querySelector('b')).toBeNull();
    expect(server.querySelector('i')).toBeNull();
    expect(text(server)).toContain('<img src=x onerror=alert(1)>');
  });

  it('refuses Connect and Disconnect without an admin group, to the login link too (D104)', async () => {
    for (const viewer of [
      { user: 'user', login: 'token', admin: true, admin_group: null },
      { user: 'bob', login: 'forward', admin: true, admin_group: null },
    ] as Viewer[]) {
      setViewer(viewer);
      serve(
        { found: connected(3) },
        {},
        { ...managedOverview(), admin_group: null, app_credentials: false },
      );
      const target = place(ManagedPage);
      await settle();
      for (const label of ['Reconnect', 'Disconnect']) {
        const control = button(card(target), label);
        expect(control.disabled).toBe(true);
        expect(control.title).toContain('need an admin group (D104)');
      }
      expect(text(target.querySelector('.notice')!)).toContain('managed connect');
      for (const component of mounted.splice(0)) await unmount(component);
      document.body.innerHTML = '';
    }
  });
});

describe('an admin’s Connect', () => {
  it('follows a discovery, then signs in on a deliberate click, in a new tab', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    setViewer(ADMIN);
    const opened = vi.spyOn(window, 'open').mockImplementation(() => null);
    const home = window.location.href;
    const world = { found: shown(1) };
    const sent = serve(world, {
      connect: (body) => {
        if (body.expected === 1) {
          world.found = shown(2, { state: 'connecting', step: 'discovering' });
          return { ...world.found, authorization_url: null, authorization_expires: null };
        }
        world.found = shown(4, {
          state: 'connecting',
          step: 'signing_in',
          registration: REGISTRATION,
          attempt: 'a'.repeat(32),
        });
        return { ...world.found, authorization_url: SIGN_IN, authorization_expires: LATER() };
      },
    });
    const target = place(ManagedPage);
    await settle();
    button(card(target), 'Connect').click();
    flushSync();
    expect(text(card(target))).toContain('First the registrar finds its authorization server');
    button(card(target), 'Connect it').click();
    await settle();
    expect(posts(sent).map((item) => item.body)).toEqual([{ expected: 1, scopes: [] }]);
    expect(opened).not.toHaveBeenCalled();
    expect(text(card(target))).toContain('Continue to sign in appears here once it is ready');
    expect(buttons(card(target), 'Continue to sign in')).toHaveLength(0);
    // The page reads the connection until its discovery stands.
    world.found = shown(3, { state: 'connecting', step: 'ready', registration: REGISTRATION });
    vi.advanceTimersByTime(2_000);
    await settle();
    expect(
      sent.some((item) => item.url === '/api/v0/managed/servers/oauth-server/connection'),
    ).toBe(true);
    const next = button(card(target), 'Continue to sign in');
    expect(next).toBeDefined();
    expect(opened).not.toHaveBeenCalled(); // nothing opens but from the admin's click
    expect(posts(sent)).toHaveLength(1);
    // The second step is the admin's click: the attempt asked, its page opened from it.
    next.click();
    await settle();
    expect(posts(sent).map((item) => item.body)).toEqual([
      { expected: 1, scopes: [] },
      { expected: 3, scopes: [] },
    ]);
    expect(opened).toHaveBeenCalledWith(SIGN_IN, '_blank', 'noopener,noreferrer');
    expect(window.location.href).toBe(home);
    expect(text(card(target))).toContain('Sign in in the tab this opened');
    // No tab? The same sign-in again, with no new attempt.
    button(card(target), 'Continue to sign in').click();
    await settle();
    expect(opened).toHaveBeenCalledTimes(2);
    expect(posts(sent)).toHaveLength(2);
    // The authorization server sends the tab back, and the registrar connects it.
    world.found = connected(6);
    button(target, 'Refresh').click();
    await settle();
    expect(card(target).querySelector('header .pill')?.textContent).toBe('Connected');
    expect(buttons(card(target), 'Continue to sign in')).toHaveLength(0);
    expect(window.location.href).toBe(home);
  });

  it('takes no read begun before its answer as the end of what it began', async () => {
    setViewer(ADMIN);
    const world = { found: shown(1) };
    let lag = false;
    serve(world, {
      connect: () => {
        // The listing read next is the one from before the change.
        lag = true;
        return {
          ...shown(2, { state: 'connecting', step: 'discovering' }),
          authorization_url: null,
          authorization_expires: null,
        };
      },
    });
    const listing = globalThis.fetch;
    vi.stubGlobal('fetch', async (url: string, options?: RequestInit) => {
      if (lag && url.endsWith('/managed/connections')) {
        lag = false;
        world.found = shown(2, { state: 'connecting', step: 'discovering' });
        return new Response(JSON.stringify({ connections: [shown(1)] }));
      }
      return listing(url, options);
    });
    const target = place(ManagedPage);
    await settle();
    button(card(target), 'Connect').click();
    flushSync();
    button(card(target), 'Connect it').click();
    await settle();
    expect(text(card(target))).toContain('Continue to sign in appears here once it is ready');
    button(target, 'Refresh').click();
    await settle();
    expect(text(card(target))).toContain('Continue to sign in appears here once it is ready');
  });

  it('opens the sign-in from the click that asked it once the server is registered', async () => {
    setViewer(ADMIN);
    const opened = vi.spyOn(window, 'open').mockImplementation(() => null);
    const world = {
      found: shown(3, { state: 'connecting', step: 'ready', registration: REGISTRATION }),
    };
    const sent = serve(world, {
      connect: () => {
        world.found = shown(4, {
          state: 'connecting',
          step: 'signing_in',
          registration: REGISTRATION,
          attempt: 'b'.repeat(32),
        });
        return { ...world.found, authorization_url: SIGN_IN, authorization_expires: LATER() };
      },
    });
    const target = place(ManagedPage);
    await settle();
    button(card(target), 'Connect').click();
    flushSync();
    expect(text(card(target))).toContain(
      'It asks read. The sign-in completes only in this browser',
    );
    button(card(target), 'Connect it').click();
    await settle();
    expect(posts(sent).map((item) => item.body)).toEqual([{ expected: 3, scopes: [] }]);
    expect(opened).toHaveBeenCalledTimes(1);
    expect(opened).toHaveBeenCalledWith(SIGN_IN, '_blank', 'noopener,noreferrer');
    // No URL with its state is shown, nor kept in a link.
    expect(target.innerHTML).not.toContain('test-state-0123');
  });

  it('never opens a sign-in address that is not https', async () => {
    setViewer(ADMIN);
    const opened = vi.spyOn(window, 'open').mockImplementation(() => null);
    const world = {
      found: shown(3, { state: 'connecting', step: 'ready', registration: REGISTRATION }),
    };
    serve(world, {
      connect: () => ({
        ...shown(4, { state: 'connecting', step: 'signing_in' }),
        authorization_url: 'javascript:alert(document.cookie)',
        authorization_expires: LATER(),
      }),
    });
    const target = place(ManagedPage);
    await settle();
    button(card(target), 'Connect').click();
    flushSync();
    button(card(target), 'Connect it').click();
    await settle();
    expect(opened).not.toHaveBeenCalled();
    expect(text(card(target))).toContain('not https: it was not opened');
    expect(buttons(card(target), 'Continue to sign in')).toHaveLength(0);
  });

  it('reads a connection that moved again, says so, and asks again at its revision', async () => {
    setViewer(ADMIN);
    const opened = vi.spyOn(window, 'open').mockImplementation(() => null);
    const world = {
      found: shown(3, { state: 'connecting', step: 'ready', registration: REGISTRATION }),
    };
    const sent = serve(world, {
      connect: (body) => {
        if (body.expected !== 5) {
          world.found = shown(5, {
            state: 'connecting',
            step: 'ready',
            registration: REGISTRATION,
          });
          return conflict(
            "server oauth-server's connection is at revision 5, not 3: read it again",
            5,
          );
        }
        return {
          ...shown(6, { state: 'connecting', step: 'signing_in' }),
          authorization_url: SIGN_IN,
          authorization_expires: LATER(),
        };
      },
    });
    const target = place(ManagedPage);
    await settle();
    button(card(target), 'Connect').click();
    flushSync();
    button(card(target), 'Connect it').click();
    await settle();
    expect(text(card(target))).toContain('It changed since this opened, and nothing was done');
    expect(opened).not.toHaveBeenCalled();
    button(card(target), 'Connect it').click();
    await settle();
    expect(posts(sent).map((item) => item.body?.expected)).toEqual([3, 5]);
    expect(opened).toHaveBeenCalledTimes(1);
  });

  it('says a refusal that is no stale revision as it is: disconnect it first', async () => {
    setViewer(ADMIN);
    const said =
      "server oauth-server's registration no longer fits its callback, or its client was refused: disconnect it first, which revokes its grant, then connect it again";
    serve({ found: connected(3) }, { connect: () => conflict(said) });
    const target = place(ManagedPage);
    await settle();
    button(card(target), 'Reconnect').click();
    flushSync();
    button(card(target), 'Reconnect it').click();
    await settle();
    expect(text(card(target))).toContain('disconnect it first');
    expect(text(card(target))).not.toContain('It changed since this opened');
  });

  it('says another server’s sign-in this browser holds, which a Connect leaves', async () => {
    setViewer(ADMIN);
    vi.spyOn(window, 'open').mockImplementation(() => null);
    const world = {
      found: shown(3, { state: 'connecting', step: 'ready', registration: REGISTRATION }),
      others: [{ ...shown(1), server: 'other' }],
    };
    serve(
      world,
      {
        connect: () => ({
          ...shown(4, { state: 'connecting', step: 'signing_in', attempt: 'c'.repeat(32) }),
          authorization_url: SIGN_IN,
          authorization_expires: LATER(),
        }),
      },
      twoServers(),
    );
    const target = place(ManagedPage);
    await settle();
    button(card(target), 'Connect').click();
    flushSync();
    button(card(target), 'Connect it').click();
    await settle();
    button(card(target, 'other'), 'Connect').click();
    flushSync();
    expect(text(card(target, 'other'))).toContain(
      "This browser's sign-in to oauth-server is still open",
    );
  });
});

describe('a Connect that only starts a discovery', () => {
  it('leaves no sign-in open for another server’s Connect to warn of', async () => {
    setViewer(ADMIN);
    vi.spyOn(window, 'open').mockImplementation(() => null);
    const world = {
      found: shown(3),
      others: [{ ...shown(1), server: 'other' }],
    };
    serve(
      world,
      {
        connect: () => ({
          ...shown(4, { state: 'connecting', step: 'discovering' }),
          authorization_url: null,
          authorization_expires: null,
        }),
      },
      twoServers(),
    );
    const target = place(ManagedPage);
    await settle();
    button(card(target), 'Connect').click();
    flushSync();
    button(card(target), 'Connect it').click();
    await settle();
    button(card(target, 'other'), 'Connect').click();
    flushSync();
    expect(text(card(target, 'other'))).not.toContain('is still open');
    expect(window.open).not.toHaveBeenCalled();
  });
});

describe('an admin’s Reconnect', () => {
  it('offers the scopes a call was refused for, unticked, and asks only those ticked', async () => {
    setViewer(ADMIN);
    vi.spyOn(window, 'open').mockImplementation(() => null);
    const world = {
      found: connected(4, {
        state: 'scope_needed',
        scopes: ['read'],
        wanted: ['write', 'admin', 'beyond', 'read'],
      }),
    };
    const sent = serve(world, {
      connect: () => ({
        ...world.found,
        authorization_url: SIGN_IN,
        authorization_expires: LATER(),
      }),
    });
    const target = place(ManagedPage);
    await settle();
    button(card(target), 'Reconnect').click();
    flushSync();
    const boxes = [...card(target).querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
    // Within scopes_supported, none granted: write and admin, neither ticked.
    expect(boxes.map((box) => box.parentElement!.textContent)).toEqual(['write', 'admin']);
    expect(boxes.every((box) => !box.checked)).toBe(true);
    expect(text(card(target))).toContain('It asks read, and those you tick');
    button(card(target), 'Reconnect it').click();
    await settle();
    button(card(target), 'Reconnect').click();
    flushSync();
    const again = [...card(target).querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
    expect(again.every((box) => !box.checked)).toBe(true); // each opening asks afresh
    again[1]!.click();
    flushSync();
    button(card(target), 'Reconnect it').click();
    await settle();
    expect(posts(sent).map((item) => item.body)).toEqual([
      { expected: 4, scopes: [] },
      { expected: 4, scopes: ['admin'] },
    ]);
  });

  it('lets no more be ticked than an attempt asks, the record’s own among them', async () => {
    setViewer(ADMIN);
    const overview = managedOverview();
    overview.servers[2]!.scopes = Array.from({ length: 31 }, (_, at) => `own${at}`);
    serve(
      {
        found: connected(4, {
          state: 'scope_needed',
          wanted: ['w1', 'w2', 'w3'],
          registration: { ...REGISTRATION, supported: null },
        }),
      },
      {},
      overview,
    );
    const target = place(ManagedPage);
    await settle();
    button(card(target), 'Reconnect').click();
    flushSync();
    const boxes = [...card(target).querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
    expect(boxes.every((box) => !box.disabled)).toBe(true);
    boxes[0]!.click();
    flushSync();
    const after = [...card(target).querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
    expect(after.map((box) => box.disabled)).toEqual([false, true, true]);
    expect(text(card(target))).toContain('at most 32 scopes');
  });
});

describe('an admin’s Disconnect', () => {
  it('says the grant is revoked upstream, then shows what the registrar answered', async () => {
    setViewer(ADMIN);
    const world = { found: connected(6) };
    const sent = serve(world, {
      disconnect: () => {
        world.found = shown(7, { step: 'disconnecting', registration: REGISTRATION });
        return {
          ...world.found,
          upstream:
            'Disconnected: its grant is revoked at the authorization server (RFC 7009) once its calls drain; the connection shows what came of it.',
        };
      },
    });
    const target = place(ManagedPage);
    await settle();
    button(card(target), 'Disconnect').click();
    flushSync();
    const asked = text(card(target));
    expect(asked).toContain('held back from every project at once');
    expect(asked).toContain('revokes its grant at the authorization server (RFC 7009)');
    button(card(target), 'Disconnect it').click();
    await settle();
    expect(posts(sent).map((item) => [item.url, item.body])).toEqual([
      ['/api/v0/managed/servers/oauth-server/disconnect', { expected: 6 }],
    ]);
    expect(text(card(target))).toContain('Disconnected: its grant is revoked');
    // A second Disconnect is not offered while the registrar revokes the grant.
    expect(button(card(target), 'Disconnect').disabled).toBe(true);
    expect(button(card(target), 'Connect').disabled).toBe(true);
    world.found = shown(8, {
      registration: REGISTRATION,
      revocation:
        "not revoked: HTTP 503; the grant stays valid there until its owner revokes it, in the account's own settings",
    });
    button(target, 'Refresh').click();
    await settle();
    expect(text(card(target))).not.toContain('Disconnected: its grant is revoked');
    expect(card(target).querySelector('.warn-text')?.textContent).toContain(
      'not revoked: HTTP 503',
    );
  });

  it('says a grant stays valid upstream when no revocation endpoint is named', async () => {
    setViewer(ADMIN);
    serve({
      found: connected(6, { registration: { ...REGISTRATION, revocation_endpoint: null } }),
    });
    const target = place(ManagedPage);
    await settle();
    button(card(target), 'Disconnect').click();
    flushSync();
    expect(text(card(target))).toContain(
      'names no revocation endpoint: the grant stays valid there until its owner revokes it',
    );
  });

  it('reads a connection that moved again, and asks again', async () => {
    setViewer(ADMIN);
    const world = { found: connected(6) };
    const sent = serve(world, {
      disconnect: (body) => {
        if (body.expected === 6) {
          world.found = connected(7);
          return conflict(
            "server oauth-server's connection is at revision 7, not 6: read it again",
            7,
          );
        }
        return { ...shown(8, { step: 'disconnecting' }), upstream: 'Disconnected.' };
      },
    });
    const target = place(ManagedPage);
    await settle();
    button(card(target), 'Disconnect').click();
    flushSync();
    button(card(target), 'Disconnect it').click();
    await settle();
    expect(text(card(target))).toContain('It changed since this opened, and nothing was done');
    button(card(target), 'Disconnect it').click();
    await settle();
    expect(posts(sent).map((item) => item.body)).toEqual([{ expected: 6 }, { expected: 7 }]);
  });

  it('ends a sign-in under way, which holds no grant yet', async () => {
    setViewer(ADMIN);
    serve({
      found: shown(4, { state: 'connecting', step: 'signing_in', registration: REGISTRATION }),
    });
    const target = place(ManagedPage);
    await settle();
    button(card(target), 'Disconnect').click();
    flushSync();
    expect(text(card(target))).toContain('What is under way ends: it holds no grant yet');
  });
});

describe('a project’s servers', () => {
  function assigned(): ManagedOverview {
    const overview = managedOverview();
    overview.servers[2]!.assignments = [
      {
        project: 'p1',
        meta: meta(1, 'interactive', 'connected'),
        control: { state: 'served', reason: null, since: null, approval: null },
      },
    ];
    return overview;
  }

  it('shows an assigned OAuth server’s connection, linking to its card for the actions', async () => {
    setViewer(ADMIN);
    serve({ found: connected(6, { state: 'scope_needed', wanted: ['admin'] }) }, {}, assigned());
    const target = place(ProjectServers, { projectId: 'p1' });
    await settle();
    const row = [...target.querySelectorAll('.assigned li')].find((item) =>
      item.textContent?.includes('oauth-server'),
    )!;
    expect(text(row)).toContain('Connected');
    expect(text(row)).toContain('Refused to a call, not granted: admin');
    expect(text(row)).toContain('A call was refused for scopes its grant lacks: Reconnect asks');
    expect(text(row)).toContain('https://auth.example.test');
    const link = row.querySelector<HTMLAnchorElement>('a[href^="#/settings"]')!;
    expect(link.getAttribute('href')).toBe('#/settings/connectors/servers/oauth-server');
    for (const label of ['Connect', 'Reconnect', 'Disconnect'])
      expect(buttons(row, label)).toHaveLength(0);
  });

  it('names a connection’s state beside the project without repeating what it means', async () => {
    setViewer(MEMBER);
    const overview = assigned();
    overview.servers[2]!.assignments[0]!.control = null;
    overview.servers[2]!.assignments[0]!.meta = meta(1, 'interactive', 'scope_needed');
    serve({ found: connected(6, { state: 'scope_needed', wanted: ['admin'] }) }, {}, overview);
    const target = place(ProjectServers, { projectId: 'p1' });
    await settle();
    const row = [...target.querySelectorAll('.assigned li')].find((item) =>
      item.textContent?.includes('oauth-server'),
    )!;
    expect(row.querySelector('.pill')?.textContent).toBe('Scope needed');
    expect(text(row)).not.toContain('ticking the scopes to ask');
    const page = place(ManagedPage);
    await settle();
    expect(text(card(page))).not.toContain('ticking the scopes to ask');
    expect(text(card(page))).toContain('Reconnect asks those an admin ticks');
  });

  it('reads no connection when no OAuth server is assigned', async () => {
    setViewer(ADMIN);
    const sent = serve({ found: connected(6) });
    place(ProjectServers, { projectId: 'p1' });
    await settle();
    expect(sent.some((item) => item.url.endsWith('/managed/connections'))).toBe(false);
  });

  it('opens the Settings page at the server the address names', async () => {
    setViewer(MEMBER);
    const scrolled = vi.spyOn(HTMLElement.prototype, 'scrollIntoView').mockImplementation(() => {});
    serve({ found: connected(6) });
    place(ManagedPage, { server: 'oauth-server' });
    await settle();
    expect(scrolled.mock.contexts.map((element) => (element as HTMLElement).id)).toContain(
      'server:oauth-server',
    );
    // One who comes back to it is brought to the place they left instead.
    scrolled.mockClear();
    vi.spyOn(places, 'holds').mockReturnValue(true);
    place(ManagedPage, { server: 'oauth-server' });
    await settle();
    expect(scrolled).not.toHaveBeenCalled();
  });
});
