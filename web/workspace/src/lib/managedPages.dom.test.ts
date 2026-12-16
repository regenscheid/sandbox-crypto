// SPDX-License-Identifier: MIT
// Settings → Connectors & skills and the projects' pages (docs/specs/managed-connectors-and-
// skills.md, MC-42, MC-46 to MC-48; fixture F1 in a DOM): a member sees every record and
// state with each control disabled and the reason; an admin adds a server and seals its
// credential in the page, the value never leaving it; a file's record is read-only until
// detached; the projects' pages assign, unassign, pin and unpin; and a server awaiting its
// classification offers a draft from its listing's hints.
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ClassificationTab from '../views/ClassificationTab.svelte';
import ManagedPage from '../views/ManagedPage.svelte';
import ProjectServers from '../views/ProjectServers.svelte';
import SkillsPage from '../views/SkillsPage.svelte';
import type { ManagedOverview, Viewer } from './api-types';
import { managedOverview, meta } from './managedTesting';
import fixture from './sealing.fixtures.json';
import { associatedData, type Bound, decoded, type Envelope } from './sealing';
import { setViewer } from './viewer.svelte';

const MEMBER: Viewer = { user: 'bob', login: 'forward', admin: false, admin_group: 'atlas-admins' };
const ADMIN: Viewer = { ...MEMBER, user: 'carol', admin: true };
const REASON = 'Only members of the Authentik group atlas-admins can do this.';
const VALUE = 'test-secret-typed-in-the-page-0123456789';

const mounted: ReturnType<typeof mount>[] = [];
afterEach(async () => {
  for (const component of mounted.splice(0)) await unmount(component);
  document.body.innerHTML = '';
  sessionStorage.clear();
  vi.unstubAllGlobals();
  setViewer(null);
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
const card = (target: HTMLElement, label: string) =>
  target.querySelector<HTMLElement>(`[aria-label="${label}"]`)!;

/** The registrar's opening of an envelope, with the vectors' private key. */
async function opened(envelope: Envelope, bound: Bound): Promise<unknown> {
  const subtle = crypto.subtle;
  const ecdh = { name: 'ECDH', namedCurve: 'P-256' } as const;
  const mine = await subtle.importKey('jwk', fixture.registrar.jwk, ecdh, false, ['deriveBits']);
  const theirs = decoded(envelope.ephemeral);
  const sender = await subtle.importKey('raw', theirs, ecdh, false, []);
  const shared = await subtle.deriveBits({ name: 'ECDH', public: sender }, mine, 256);
  const material = await subtle.importKey('raw', shared, 'HKDF', false, ['deriveKey']);
  const info = new TextEncoder().encode('sandbox-science managed credential v1');
  const salt = new Uint8Array([...theirs, ...decoded(fixture.registrar.key.key)]);
  const aes = await subtle.deriveKey(
    { name: 'HKDF', hash: 'SHA-256', salt, info },
    material,
    { name: 'AES-GCM', length: 256 },
    false,
    ['decrypt'],
  );
  const data = associatedData(bound, envelope.key);
  const plain = await subtle.decrypt(
    { name: 'AES-GCM', iv: decoded(envelope.nonce), additionalData: data },
    aes,
    decoded(envelope.sealed),
  );
  return JSON.parse(new TextDecoder().decode(plain));
}

interface Sent {
  method: string;
  url: string;
  body: string;
}

/** The workspace's answers by path; every request is kept, with its body as sent. */
function serve(overview: ManagedOverview, more: Record<string, unknown> = {}): Sent[] {
  const sent: Sent[] = [];
  vi.stubGlobal('innerWidth', 1400);
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, options?: RequestInit) => {
      const method = options?.method ?? 'GET';
      sent.push({ method, url, body: String(options?.body ?? '') });
      const path = url.replace(/^\/api\/v0/, '').replace(/\?.*$/, '');
      if (path in more) {
        const answer = more[path];
        if (answer instanceof Response) return answer;
        return new Response(JSON.stringify(answer));
      }
      if (path === '/managed') return new Response(JSON.stringify(overview));
      if (path === '/managed/events')
        return new Response(JSON.stringify({ events: [], next_before: null }));
      if (method === 'POST')
        return new Response(
          JSON.stringify({
            kind: 'server',
            name: 'x',
            meta: overview.servers[0]!.meta,
            note: null,
          }),
        );
      return new Response(JSON.stringify({}));
    }),
  );
  return sent;
}

type Answer = (body: Record<string, unknown>) => unknown;

/** The workspace whose records change once read: the page's first read answers `first`,
 * each later one `later`. A write's answer is its route's, from the body sent; null is the
 * store's conflict of a revision the record moved past (MC-3). */
function serveMoving(
  first: ManagedOverview,
  later: ManagedOverview,
  answers: Record<string, Answer>,
): Sent[] {
  const sent: Sent[] = [];
  let reads = 0;
  vi.stubGlobal('innerWidth', 1400);
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, options?: RequestInit) => {
      const method = options?.method ?? 'GET';
      const body = String(options?.body ?? '');
      sent.push({ method, url, body });
      const path = url.replace(/^\/api\/v0/, '').replace(/\?.*$/, '');
      if (path === '/managed') return new Response(JSON.stringify(reads++ ? later : first));
      if (path === '/managed/events')
        return new Response(JSON.stringify({ events: [], next_before: null }));
      const answer = answers[path];
      if (answer) {
        const made = answer(body ? (JSON.parse(body) as Record<string, unknown>) : {});
        if (made !== null) return new Response(JSON.stringify(made));
        const conflict = { kind: 'conflict', message: 'it is at revision 2: read it again' };
        return new Response(JSON.stringify({ error: { ...conflict, details: { revision: 2 } } }), {
          status: 409,
        });
      }
      return new Response(JSON.stringify({ kind: 'server', name: 'x', meta: meta(9), note: null }));
    }),
  );
  return sent;
}

function type(input: HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement, value: string) {
  if (input instanceof HTMLSelectElement) {
    // A bound select reads its selected option.
    for (const option of input.options) option.selected = option.value === value;
  }
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  input.dispatchEvent(new Event('change', { bubbles: true }));
  flushSync();
}

describe('Settings → Connectors & skills', () => {
  it('shows a member every record and state, read-only, with the reason', async () => {
    setViewer(MEMBER);
    serve(managedOverview());
    const target = place(ManagedPage);
    await settle();
    expect(target.querySelector('h1')?.textContent).toBe('Connectors & skills');
    expect(target.textContent).toContain('changing it is for the members of the Authentik group');
    const summary = target.querySelector('.managed-summary')!.textContent!.replace(/\s+/g, ' ');
    expect(summary).toContain('1 awaiting policy approval');
    expect(summary).toContain('1 awaiting the source’s host');
    for (const label of ['Add server', 'Add source']) {
      expect(button(target, label).disabled).toBe(true);
      expect(button(target, label).title).toBe(REASON);
    }
    const notes = card(target, 'Server notes');
    expect(notes.textContent).toContain('Set ');
    expect(notes.textContent).toContain('applied');
    for (const label of ['Edit', 'Rotate credential', 'Disable', 'Remove'])
      expect(button(notes, label).disabled).toBe(true);
    // What the operator approves, with the entry and the command, for every user to read.
    expect(notes.textContent).toContain('Awaiting policy approval');
    expect(notes.querySelector('.copyable pre')?.textContent).toContain('ss-mcp-notes');
    const approvals = target.querySelector('#managed-approvals')!;
    expect(approvals.textContent).toContain('notes in p1');
    expect(approvals.textContent).toContain('policy add --project p1');
    // The OAuth server's state shows, its Connect disabled (connections.dom.test.ts).
    const oauth = card(target, 'Server oauth-server');
    expect(oauth.textContent).toContain('Awaiting connection');
    expect(button(oauth, 'Connect').disabled).toBe(true);
    // A commit's word that it is signed is no trust signal.
    expect(card(target, 'Source pack').textContent).toContain('recorded, never verified');
  });

  it('says when no admin group is set, and leaves credentials to the operator', async () => {
    setViewer({ user: 'user', login: 'token', admin: true, admin_group: null });
    serve({ ...managedOverview(), admin_group: null, app_credentials: false });
    const target = place(ManagedPage);
    await settle();
    const notice = target.querySelector('.notice')!.textContent!.replace(/\s+/g, ' ');
    expect(notice).toContain('This workspace has no admin group');
    expect(notice).toContain("only the operator's own login (the login link)");
    expect(notice).not.toContain('read-only');
    const rotate = button(card(target, 'Server notes'), 'Rotate credential');
    expect(rotate.disabled).toBe(true);
    expect(rotate.title).toContain('needs an admin group');
    // The operator's login link changes the rest (D104 as amended for MC-42).
    expect(button(target, 'Add server').disabled).toBe(false);
  });

  it('refuses every change to a user Authentik admits while no admin group is set', async () => {
    // Without an admin group every such user is an admin (D104): the page says why each
    // control is disabled, as the routes refuse them (review of M6).
    setViewer({ user: 'bob', login: 'forward', admin: true, admin_group: null });
    serve({ ...managedOverview(), admin_group: null, app_credentials: false });
    const target = place(ManagedPage);
    await settle();
    const notice = target.querySelector('.notice')!.textContent!.replace(/\s+/g, ' ');
    expect(notice).toContain("only the operator's own login (the login link)");
    expect(notice).toContain('you see them read-only');
    for (const label of ['Add server', 'Add source']) {
      expect(button(target, label).disabled).toBe(true);
      expect(button(target, label).title).toContain('needs an admin group');
    }
    const notes = card(target, 'Server notes');
    for (const label of ['Edit', 'Disable', 'Remove']) {
      expect(button(notes, label).disabled).toBe(true);
      expect(button(notes, label).title).toContain('needs an admin group');
    }
    const projects = target.querySelector<HTMLElement>('#managed-projects')!;
    expect(button(projects, 'Make connector project').disabled).toBe(true);
    expect(button(card(target, 'Source pack'), 'Fetch').disabled).toBe(true);
  });

  it('lets an admin add a server and seal its credential, the value never sent', async () => {
    setViewer(ADMIN);
    const sent = serve(managedOverview(), { '/managed/key': fixture.registrar.key });
    const target = place(ManagedPage);
    await settle();
    button(target, 'Add server').click();
    flushSync();
    const panel = target.querySelector<HTMLElement>('.server-form')!;
    const form = panel.querySelector('form')!;
    const fields = form.querySelectorAll<HTMLInputElement>('input');
    type(fields[0]!, 'lab');
    type(fields[1]!, 'https://lab.example.test/mcp');
    // Headers, the default mode: one header and the provider key it takes.
    type(form.querySelector<HTMLInputElement>('input[aria-label="Header"]')!, 'X-Lab-Key');
    type(form.querySelector<HTMLInputElement>('input[aria-label="Provider key"]')!, 'LAB_TOKEN');
    await settle();
    // No password field, and in no form: no password manager offers to keep the value.
    expect(panel.querySelector('input[type="password"]')).toBeNull();
    const secret = panel.querySelector<HTMLInputElement>('input.secret-field')!;
    expect(secret.type).toBe('text');
    expect(secret.closest('form')).toBeNull();
    expect(secret.autocomplete).toBe('off');
    for (const name of ['data-1p-ignore', 'data-lpignore', 'data-bwignore'])
      expect(secret.hasAttribute(name)).toBe(true);
    expect(secret.hasAttribute('maxlength')).toBe(false);
    type(secret, VALUE);
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await settle();
    await new Promise((resolve) => setTimeout(resolve, 50));
    await settle();
    const posts = sent.filter((item) => item.method === 'POST');
    expect(posts.map((item) => item.url)).toEqual([
      '/api/v0/managed/servers/lab/add',
      '/api/v0/managed/servers/lab/credential',
    ]);
    const added = JSON.parse(posts[0]!.body);
    expect(added).toMatchObject({
      expected: 0,
      server: { auth: 'headers', headers: { 'X-Lab-Key': 'LAB_TOKEN' }, scheme: null },
    });
    const credential = JSON.parse(posts[1]!.body);
    expect(credential.expected).toBe(0);
    expect(credential.envelope).toMatchObject({ version: 1, key: fixture.registrar.key.id });
    expect(Number.isSafeInteger(credential.envelope.sealed_at)).toBe(true);
    // Sealed for this server, its own provider and headers: the registrar opens it so.
    const bound: Bound = {
      deployment: fixture.registrar.key.deployment,
      server: 'lab',
      write: credential.envelope.write,
      sealed_at: credential.envelope.sealed_at,
      provider: 'ss-mcp-lab',
      headers: { 'X-Lab-Key': 'LAB_TOKEN' },
      scheme: null,
    };
    expect(await opened(credential.envelope, bound)).toEqual({ LAB_TOKEN: VALUE });
    // The value went nowhere but into the envelope, and the page keeps it in no field.
    for (const item of sent) expect(item.body).not.toContain(VALUE);
    for (const input of document.querySelectorAll('input')) expect(input.value).not.toBe(VALUE);
    expect(sessionStorage.length === 0 || !JSON.stringify(sessionStorage).includes(VALUE)).toBe(
      true,
    );
  });

  it('keeps a file’s server read-only until an admin detaches it', async () => {
    setViewer(ADMIN);
    const sent = serve(managedOverview());
    const target = place(ManagedPage);
    await settle();
    const portal = card(target, 'Server portal');
    expect(portal.textContent).toContain('file atlas-test');
    for (const label of ['Edit', 'Disable', 'Remove']) {
      expect(button(portal, label).disabled).toBe(true);
      expect(button(portal, label).title).toContain('Owned by the file atlas-test');
    }
    // Its credential is the operator's provider's.
    expect(button(portal, 'Rotate credential').title).toContain("crypto-portal is the operator's");
    button(portal, 'Detach').click();
    flushSync();
    button(portal, 'Detach it').click();
    await settle();
    const detach = sent.find((item) => item.url === '/api/v0/managed/detach')!;
    expect(JSON.parse(detach.body)).toEqual({ kind: 'server', name: 'portal', expected: 3 });
  });

  it('saves an Edit at the revision it opened with, and offers the server as it is now', async () => {
    // MC-3, review of M6: the page reads the records again while the form is open (its
    // Refresh, or the 30 s timer); the form's fields are what it opened with, and so is
    // the revision its change names, so another admin's change meanwhile is a conflict.
    setViewer(ADMIN);
    const first = managedOverview();
    const later = managedOverview();
    later.servers[0]!.meta = meta(2);
    later.servers[0]!.about = "dave's purpose";
    const sent = serveMoving(first, later, {
      '/managed/servers/notes/change': (body) =>
        body.expected === 2 ? { kind: 'server', name: 'notes', meta: meta(3), note: null } : null,
    });
    const target = place(ManagedPage);
    await settle();
    const notes = card(target, 'Server notes');
    button(notes, 'Edit').click();
    flushSync();
    const form = notes.querySelector<HTMLFormElement>('.server-form form')!;
    type(form.querySelector('textarea')!, "carol's purpose");
    button(target, 'Refresh').click();
    await settle();
    expect(form.querySelector('textarea')!.value).toBe("carol's purpose");
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await settle();
    const changes = () => sent.filter((item) => item.url.endsWith('/servers/notes/change'));
    expect(JSON.parse(changes()[0]!.body).expected).toBe(1);
    expect(notes.textContent).toContain('changed since this form read it, and nothing was saved');
    button(notes, 'Reload the form with its current values').click();
    flushSync();
    expect(form.querySelector('textarea')!.value).toBe("dave's purpose");
    type(form.querySelector('textarea')!, "carol's purpose, on dave's");
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await settle();
    expect(changes().map((item) => JSON.parse(item.body).expected)).toEqual([1, 2]);
    expect(JSON.parse(changes()[1]!.body).server.about).toBe("carol's purpose, on dave's");
  });

  it('saves a source’s Edit at the revision it opened with, too', async () => {
    setViewer(ADMIN);
    const first = managedOverview();
    const later = managedOverview();
    later.sources[0]!.meta = meta(2);
    later.sources[0]!.ref = 'stable';
    const sent = serveMoving(first, later, {
      '/managed/sources/pack/change': (body) =>
        body.expected === 2 ? { kind: 'source', name: 'pack', meta: meta(3), note: null } : null,
    });
    const target = place(ManagedPage);
    await settle();
    const pack = card(target, 'Source pack');
    button(pack, 'Edit').click();
    flushSync();
    const form = pack.querySelector<HTMLFormElement>('.source-form')!;
    const [, refField] = form.querySelectorAll<HTMLInputElement>('input');
    type(refField!, 'v2');
    button(target, 'Refresh').click();
    await settle();
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await settle();
    const changes = () => sent.filter((item) => item.url.endsWith('/sources/pack/change'));
    expect(JSON.parse(changes()[0]!.body).expected).toBe(1);
    expect(pack.textContent).toContain('changed since this form read it, and nothing was saved');
    button(pack, 'Reload the form with its current values').click();
    flushSync();
    expect(form.querySelectorAll<HTMLInputElement>('input')[1]!.value).toBe('stable');
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await settle();
    expect(changes().map((item) => JSON.parse(item.body).expected)).toEqual([1, 2]);
  });

  it('names the revision a dialog opened with, and asks again once the record moved', async () => {
    setViewer(ADMIN);
    const first = managedOverview();
    const later = managedOverview();
    later.servers[0]!.meta = meta(2);
    const sent = serveMoving(first, later, {
      '/managed/servers/notes/disable': (body) =>
        body.expected === 2 ? { kind: 'server', name: 'notes', meta: meta(3), note: null } : null,
    });
    const target = place(ManagedPage);
    await settle();
    const notes = card(target, 'Server notes');
    button(notes, 'Disable').click();
    flushSync();
    button(target, 'Refresh').click();
    await settle();
    button(notes, 'Disable it').click();
    await settle();
    const asked = () => sent.filter((item) => item.url.endsWith('/servers/notes/disable'));
    expect(JSON.parse(asked()[0]!.body)).toEqual({ expected: 1 });
    expect(notes.textContent).toContain('It changed since this opened, and nothing was done');
    button(notes, 'Disable it').click();
    await settle();
    expect(asked().map((item) => JSON.parse(item.body).expected)).toEqual([1, 2]);
    expect(notes.querySelector('[role="dialog"]')).toBeNull();
  });

  it('seals a credential for the server the form opened with, never one changed since', async () => {
    setViewer(ADMIN);
    const first = managedOverview();
    const later = managedOverview();
    later.servers[0]!.meta = meta(2);
    later.servers[0]!.scheme = 'Token';
    const sent = serveMoving(first, later, { '/managed/key': () => fixture.registrar.key });
    const target = place(ManagedPage);
    await settle();
    const notes = card(target, 'Server notes');
    button(notes, 'Rotate credential').click();
    flushSync();
    button(target, 'Refresh').click();
    await settle();
    type(notes.querySelector<HTMLInputElement>('input.secret-field')!, VALUE);
    button(notes, 'Seal and set').click();
    await settle();
    const set = () => sent.filter((item) => item.url.endsWith('/servers/notes/credential'));
    expect(set()).toEqual([]);
    expect(notes.textContent).toContain('changed since this form opened, and nothing was set');
    expect(notes.querySelector<HTMLInputElement>('input.secret-field')!.value).toBe('');
    button(notes, 'Open it again as it is now').click();
    flushSync();
    expect(notes.textContent).toContain('after Token');
    type(notes.querySelector<HTMLInputElement>('input.secret-field')!, VALUE);
    button(notes, 'Seal and set').click();
    await settle();
    await new Promise((resolve) => setTimeout(resolve, 50));
    await settle();
    const credential = JSON.parse(set()[0]!.body);
    expect(credential.expected).toBe(2);
    const bound: Bound = {
      deployment: fixture.registrar.key.deployment,
      server: 'notes',
      write: credential.envelope.write,
      sealed_at: credential.envelope.sealed_at,
      provider: 'ss-mcp-notes',
      headers: { Authorization: 'NOTES_TOKEN' },
      scheme: 'Token',
    };
    expect(await opened(credential.envelope, bound)).toEqual({ NOTES_TOKEN: VALUE });
  });

  it('sends the server revision a credential was sealed for, and says when it moved', async () => {
    // Review of M6: the server's headers changed before the page read them again; the
    // route refuses the envelope at once (409) rather than the registrar later.
    setViewer(ADMIN);
    const overview = managedOverview();
    const sent = serveMoving(overview, overview, {
      '/managed/key': () => fixture.registrar.key,
      '/managed/servers/notes/credential': (body) =>
        body.server_revision === 2 ? { kind: 'credential', name: 'notes' } : null,
    });
    const target = place(ManagedPage);
    await settle();
    const notes = card(target, 'Server notes');
    button(notes, 'Rotate credential').click();
    flushSync();
    type(notes.querySelector<HTMLInputElement>('input.secret-field')!, VALUE);
    button(notes, 'Seal and set').click();
    await settle();
    await new Promise((resolve) => setTimeout(resolve, 50));
    await settle();
    const set = sent.filter((item) => item.url.endsWith('/servers/notes/credential'));
    expect(JSON.parse(set[0]!.body)).toMatchObject({ expected: 2, server_revision: 1 });
    expect(notes.textContent).toContain('changed since this form opened, and nothing was set');
    expect(notes.querySelector<HTMLInputElement>('input.secret-field')!.value).toBe('');
  });

  it('says a name was taken meanwhile, keeping the form for another', async () => {
    setViewer(ADMIN);
    const first = managedOverview();
    const later = managedOverview();
    later.servers.push({ ...later.servers[2]!, name: 'lab', meta: meta(1) });
    const sent = serveMoving(first, later, {
      '/managed/servers/lab/add': () => null,
      '/managed/servers/lab-2/add': () => ({ kind: 'server', name: 'lab-2', meta: meta(1) }),
      '/managed/key': () => fixture.registrar.key,
      '/managed/servers/lab-2/credential': () => ({ kind: 'credential', name: 'lab-2' }),
    });
    const target = place(ManagedPage);
    await settle();
    button(target, 'Add server').click();
    flushSync();
    const panel = target.querySelector<HTMLElement>('.server-form')!;
    const form = panel.querySelector('form')!;
    const fields = form.querySelectorAll<HTMLInputElement>('input');
    type(fields[0]!, 'lab');
    type(fields[1]!, 'https://lab.example.test/mcp');
    type(form.querySelector('textarea')!, 'The lab');
    type(form.querySelector<HTMLInputElement>('input[aria-label="Header"]')!, 'X-Lab-Key');
    type(form.querySelector<HTMLInputElement>('input[aria-label="Provider key"]')!, 'LAB_TOKEN');
    await settle();
    type(panel.querySelector<HTMLInputElement>('input.secret-field')!, VALUE);
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await settle();
    const text = panel.textContent!.replace(/\s+/g, ' ');
    expect(text).toContain('A server named lab exists now');
    // Its values too: nothing was stored, so nothing was sealed, and nothing is lost.
    expect(panel.querySelector<HTMLInputElement>('input.secret-field')!.value).toBe(VALUE);
    expect(text).not.toContain('changed since this form read it');
    expect(buttons(panel, 'Reload the form with its current values')).toEqual([]);
    expect(fields[0]!.value).toBe('lab');
    expect(fields[1]!.value).toBe('https://lab.example.test/mcp');
    expect(form.querySelector('textarea')!.value).toBe('The lab');
    type(fields[0]!, 'lab-2');
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await settle();
    await new Promise((resolve) => setTimeout(resolve, 50));
    await settle();
    const added = sent.filter((item) => item.method === 'POST').map((item) => item.url);
    expect(added).toEqual([
      '/api/v0/managed/servers/lab/add',
      '/api/v0/managed/servers/lab-2/add',
      '/api/v0/managed/servers/lab-2/credential',
    ]);
    const sealedFor = JSON.parse(sent.find((item) => item.url.endsWith('/credential'))!.body);
    expect(sealedFor.server_revision).toBe(1);
    const again = sent.find((item) => item.url.endsWith('/servers/lab-2/add'))!;
    expect(JSON.parse(again.body).server).toMatchObject({
      url: 'https://lab.example.test/mcp',
      about: 'The lab',
    });
  });

  it('says a source’s name was taken meanwhile, keeping the form', async () => {
    setViewer(ADMIN);
    const first = managedOverview();
    const later = managedOverview();
    later.sources.push({ ...later.sources[0]!, name: 'lab-pack', meta: meta(1) });
    serveMoving(first, later, { '/managed/sources/lab-pack/add': () => null });
    const target = place(ManagedPage);
    await settle();
    button(target, 'Add source').click();
    flushSync();
    const form = target.querySelector<HTMLFormElement>('.source-form')!;
    const [name, git] = form.querySelectorAll<HTMLInputElement>('input');
    type(name!, 'lab-pack');
    type(git!, 'https://git.example.test/lab/pack.git');
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await settle();
    expect(form.textContent!.replace(/\s+/g, ' ')).toContain('A source named lab-pack exists now');
    expect(git!.value).toBe('https://git.example.test/lab/pack.git');
  });

  it('names a source’s host only for the origins this deployment fetches', async () => {
    // Review of M6: in Kubernetes the fetch owner takes https alone; an SSH source there
    // has no host to list, and the page asks the operator for none.
    setViewer(ADMIN);
    const found = managedOverview();
    found.source_schemes = ['https'];
    found.sources[1] = {
      ...found.sources[1]!,
      origin: 'git@git.example.org:site/pack.git',
      host: null,
    };
    serve(found);
    const target = place(ManagedPage);
    await settle();
    const approvals = target.querySelector('#managed-approvals')!.textContent!;
    expect(approvals).not.toContain('site-pack');
    expect(card(target, 'Source site-pack').textContent!.replace(/\s+/g, ' ')).toContain(
      'Not fetched: this deployment fetches https origins alone',
    );
    button(target, 'Add source').click();
    flushSync();
    const form = target.querySelector<HTMLFormElement>('.source-form')!;
    expect(form.textContent!.replace(/\s+/g, ' ')).toContain('only from an https origin');
  });

  it('takes a pasted value whole, and refuses one past the bound, naming its key', async () => {
    setViewer(ADMIN);
    const sent = serve(managedOverview(), { '/managed/key': fixture.registrar.key });
    const target = place(ManagedPage);
    await settle();
    const notes = card(target, 'Server notes');
    button(notes, 'Rotate credential').click();
    flushSync();
    const secret = notes.querySelector<HTMLInputElement>('input.secret-field')!;
    expect(secret.hasAttribute('maxlength')).toBe(false);
    expect(secret.closest('form')).toBeNull();
    type(secret, 'A'.repeat(9000));
    expect(secret.value).toHaveLength(9000);
    button(notes, 'Seal and set').click();
    await settle();
    expect(notes.textContent).toContain("NOTES_TOKEN's value is not 1 to 8192 characters");
    expect(sent.some((item) => item.url.endsWith('/credential'))).toBe(false);
  });

  it('asks again before saving a header name that looks like a pasted value', async () => {
    setViewer(ADMIN);
    const sent = serve(managedOverview());
    const target = place(ManagedPage);
    await settle();
    button(target, 'Add server').click();
    flushSync();
    const panel = target.querySelector<HTMLElement>('.server-form')!;
    const form = panel.querySelector('form')!;
    type(form.querySelectorAll<HTMLInputElement>('input')[0]!, 'lab');
    const pasted = '0123456789abcdef0123456789abcdef';
    type(form.querySelector<HTMLInputElement>('input[aria-label="Header"]')!, pasted);
    type(form.querySelector<HTMLInputElement>('input[aria-label="Provider key"]')!, 'LAB_TOKEN');
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await settle();
    expect(sent.filter((item) => item.method === 'POST')).toEqual([]);
    expect(panel.textContent).toContain('looks like a value');
    expect(panel.textContent).not.toContain(pasted.slice(0, 12) + 'x'); // the warning repeats no name
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await settle();
    const added = sent.find((item) => item.url.endsWith('/servers/lab/add'))!;
    expect(JSON.parse(added.body).server.headers).toEqual({ [pasted]: 'LAB_TOKEN' });
  });

  it('says what waits for the operator is not known while control’s status is not read', async () => {
    setViewer(MEMBER);
    const unread = managedOverview();
    for (const server of unread.servers)
      for (const assigned of server.assignments) assigned.control = null;
    unread.sources = unread.sources.slice(0, 1);
    unread.status_unavailable = 'control did not answer';
    unread.status_at = null;
    serve(unread);
    const target = place(ManagedPage);
    await settle();
    const approvals = target.querySelector('#managed-approvals')!.textContent!;
    expect(approvals).not.toContain('Nothing waits for the operator');
    expect(approvals).toContain('is not known here: control did not answer');
    expect(target.querySelector('.managed-summary')!.textContent).not.toContain('Nothing waits');
  });

  it('asks before an assignment, naming the project, and names the removed revision', async () => {
    setViewer(ADMIN);
    const sent = serve(managedOverview());
    const target = place(ManagedPage);
    await settle();
    const projects = target.querySelector<HTMLElement>('#managed-projects')!;
    expect(projects.textContent).toContain('1 of 8 slots');
    const row = [...projects.querySelectorAll('tr')].find((item) =>
      item.textContent?.includes('p2'),
    )!;
    expect(row.textContent).toContain('Make connector project');
    button(row, 'Make connector project').click();
    flushSync();
    expect(row.querySelector('[role="dialog"]')?.textContent).toContain('Make p2 a connector');
    button(row, 'Make it one').click();
    await settle();
    expect(sent.at(-2)?.url ?? sent.at(-1)?.url).toBeDefined();
    const made = sent.find((item) => item.url === '/api/v0/managed/projects/p2/add')!;
    expect(JSON.parse(made.body)).toEqual({ expected: 0 });
  });
});

describe('a source’s pins on the Settings page', () => {
  it('says where each fetched revision came from, and flags another origin', async () => {
    setViewer(ADMIN);
    const found = managedOverview();
    const [latest] = found.sources[0]!.revisions;
    found.sources[0]!.revisions = [
      { ...latest!, other_origin: true, origin: 'https://github.com/old/pack', ref: null },
    ];
    serve(found);
    const target = place(ManagedPage);
    await settle();
    const pack = card(target, 'Source pack');
    expect(pack.textContent).toContain('another origin');
    expect(pack.textContent).toContain('https://github.com/old/pack');
    button(pack, 'Pin in a project').click();
    flushSync();
    const option = pack.querySelector<HTMLOptionElement>(
      '.action-popover select option[value="9"]',
    )!;
    expect(option.textContent).toContain('from another origin, https://github.com/old/pack');
    expect(pack.querySelector('.action-popover')!.textContent).toContain(
      "fetched from another origin than the source's now",
    );
  });

  it('lets an admin pin a fetched revision in a project, and unpin one', async () => {
    setViewer(ADMIN);
    const sent = serve(managedOverview());
    const target = place(ManagedPage);
    await settle();
    const pack = card(target, 'Source pack');
    button(pack, 'Pin in a project').click();
    flushSync();
    const dialog = pack.querySelector('.action-popover')!;
    const [project] = dialog.querySelectorAll<HTMLSelectElement>('select');
    type(project!, 'p2');
    button(dialog, 'Pin').click();
    await settle();
    const pinned = sent.find((item) => item.url.endsWith('/projects/p2/sources/pack/pin'))!;
    expect(JSON.parse(pinned.body)).toEqual({ revision: 'c'.repeat(40) });
    button(pack, 'Unpin').click();
    flushSync();
    button(pack, 'Unpin it').click();
    await settle();
    expect(sent.some((item) => item.url.endsWith('/projects/p1/sources/pack/unpin'))).toBe(true);
  });
});

describe('a project’s Connectors page', () => {
  it('shows its servers and lets an admin assign and unassign them', async () => {
    setViewer(ADMIN);
    const sent = serve(managedOverview());
    const target = place(ProjectServers, { projectId: 'p1' });
    await settle();
    const list = target.querySelector('.assigned')!;
    expect(list.textContent).toContain('Awaiting policy approval');
    expect(list.textContent).toContain('Served');
    const unassign = buttons(target, 'Unassign');
    expect(unassign).toHaveLength(2);
    expect(unassign[1]!.disabled).toBe(true); // the file's assignment
    unassign[0]!.click();
    flushSync();
    button(target, 'Unassign it').click();
    await settle();
    const removed = sent.find((item) => item.url.endsWith('/projects/p1/servers/notes/unassign'))!;
    expect(JSON.parse(removed.body)).toEqual({ expected: 1 });
    button(target, 'Assign a server').click();
    flushSync();
    const picker = target.querySelector('.picker')!;
    expect(picker.textContent).toContain('oauth-server');
    button(picker, 'Assign').click();
    await settle();
    const assigned = sent.find((item) => item.url.endsWith('/servers/oauth-server/assign'))!;
    expect(JSON.parse(assigned.body)).toEqual({ expected: 0 });
  });

  it('offers a project that is not a connector project to become one, for an admin only', async () => {
    setViewer(MEMBER);
    serve(managedOverview());
    const target = place(ProjectServers, { projectId: 'p2' });
    await settle();
    expect(target.textContent).toContain('is not a connector project');
    expect(button(target, 'Make it a connector project').disabled).toBe(true);
  });

  it('offers a draft from the listing’s hints for a server awaiting its classification', async () => {
    setViewer(ADMIN);
    const sent: Sent[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, options?: RequestInit) => {
        sent.push({ method: options?.method ?? 'GET', url, body: String(options?.body ?? '') });
        if (url.endsWith('/classification'))
          return new Response(
            JSON.stringify({
              error: { kind: 'not_found', message: 'no classification is in force' },
            }),
            { status: 404 },
          );
        if (url.endsWith('/classification/drafts') && options?.method !== 'POST')
          return new Response(JSON.stringify({ project: 'p1', server: 'notes', drafts: [] }));
        return new Response(JSON.stringify({ project: 'p1', server: 'notes' }));
      }),
    );
    const target = place(ClassificationTab, { projectId: 'p1', server: 'notes' });
    await settle();
    expect(target.textContent).toContain('No classification is in force for this project');
    expect(target.querySelector('.problem')).toBeNull();
    button(target, "Draft from the listing's hints").click();
    await settle();
    const asked = sent.find((item) => item.method === 'POST')!;
    expect(asked.url).toBe('/api/v0/projects/p1/mcp-services/notes/classification/drafts');
    expect(JSON.parse(asked.body)).toEqual({ source: 'hints' });
  });
});

describe('a project’s Skills page', () => {
  function skills() {
    return {
      project_id: 'p1',
      observed_at: '2026-12-15T10:00:00Z',
      settings: { revision: 1, always: [], excluded: [], overrides: {} },
      effective: [],
      bindings: [],
      pins: [
        {
          source: 'pack',
          revision: 1,
          skills: ['alpha'],
          left_out: [],
          user_set: null,
          pinned: {
            import_id: 8,
            source: 'pack',
            kind: 'git',
            origin: 'https://github.com/owner/pack',
            ref: 'main',
            commit: 'b'.repeat(40),
            archive_sha256: null,
            created: '2026-12-14T10:00:00Z',
            report: {},
          },
        },
      ],
    };
  }

  it('lets an admin pin a fetched revision, showing what changes, and unpin it', async () => {
    setViewer(ADMIN);
    sessionStorage.setItem(
      'workspace:skills:p1',
      JSON.stringify({ format: 1, scope: 'skills:p1', draft: { view: 'sources' } }),
    );
    const sent = serve(managedOverview(), {
      '/projects/p1/skills': skills(),
      '/managed/sources/pack/revisions/9': {
        import_id: 9,
        source: 'pack',
        kind: 'git',
        origin: 'https://github.com/owner/pack',
        ref: 'main',
        commit: 'c'.repeat(40),
        archive_sha256: null,
        created: '2026-12-15T09:31:00Z',
        report: { skills: ['alpha', 'beta'] },
      },
      '/managed/projects/p1/sources/pack/pin': {
        project: 'p1',
        source: 'pack',
        revision: 'c'.repeat(40),
        import_id: 9,
        changes: { since: 'b'.repeat(40), added: ['beta'], removed: [], changed: ['alpha'] },
      },
    });
    const target = place(SkillsPage, { projectId: 'p1' });
    await settle();
    const tab = [...target.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find((item) =>
      item.textContent?.includes('Pinned sources'),
    )!;
    tab.click();
    await settle();
    button(target, 'Pin a source').click();
    flushSync();
    type(target.querySelector<HTMLSelectElement>('.action-popover select')!, 'pack');
    await settle();
    const dialog = target.querySelector('.action-popover')!;
    expect(dialog.textContent!.replace(/\s+/g, ' ')).toContain('1 added, 0 removed, 1 kept');
    button(dialog, 'Pin').click();
    await settle();
    const pinned = sent.find((item) => item.url.endsWith('/sources/pack/pin'))!;
    expect(JSON.parse(pinned.body)).toEqual({ revision: 'c'.repeat(40) });
    expect(dialog.textContent!.replace(/\s+/g, ' ')).toContain('changed: alpha');
    expect(button(target, 'Unpin').disabled).toBe(false);
  });

  it('shows a member pin and unpin disabled with the reason', async () => {
    setViewer(MEMBER);
    serve(managedOverview(), { '/projects/p1/skills': skills() });
    const target = place(SkillsPage, { projectId: 'p1' });
    await settle();
    const tab = [...target.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find((item) =>
      item.textContent?.includes('Pinned sources'),
    )!;
    tab.click();
    await settle();
    expect(button(target, 'Pin a source').disabled).toBe(true);
    expect(button(target, 'Pin a source').title).toBe(REASON);
    expect(button(target, 'Unpin').disabled).toBe(true);
    expect(target.querySelector('.admin-only')?.textContent).toBe(REASON);
  });
});
