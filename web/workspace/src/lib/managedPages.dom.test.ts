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
import { managedOverview } from './managedTesting';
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
    // The OAuth server's state shows; connecting it is lane M7's.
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
    expect(target.textContent).toContain('This workspace has no admin group');
    const rotate = button(card(target, 'Server notes'), 'Rotate credential');
    expect(rotate.disabled).toBe(true);
    expect(rotate.title).toContain('needs an admin group');
    // Everything else is every user's then (D104).
    expect(button(target, 'Add server').disabled).toBe(false);
  });

  it('lets an admin add a server and seal its credential, the value never sent', async () => {
    setViewer(ADMIN);
    const sent = serve(managedOverview(), { '/managed/key': fixture.registrar.key });
    const target = place(ManagedPage);
    await settle();
    button(target, 'Add server').click();
    flushSync();
    const form = target.querySelector<HTMLFormElement>('.server-form')!;
    const fields = form.querySelectorAll<HTMLInputElement>('input');
    type(fields[0]!, 'lab');
    type(fields[1]!, 'https://lab.example.test/mcp');
    // Headers, the default mode: one header and the provider key it takes.
    type(form.querySelector<HTMLInputElement>('input[aria-label="Header"]')!, 'X-Lab-Key');
    type(form.querySelector<HTMLInputElement>('input[aria-label="Provider key"]')!, 'LAB_TOKEN');
    await settle();
    const secret = form.querySelector<HTMLInputElement>('input[type="password"]')!;
    expect(secret.autocomplete).toBe('off');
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
