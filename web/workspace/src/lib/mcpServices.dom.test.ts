// SPDX-License-Identifier: MIT
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import McpServices from '../views/McpServices.svelte';
import { browserState } from './browserState';
import { mcpHref, parseRoute } from './router';

const mounted: ReturnType<typeof mount>[] = [];
afterEach(async () => {
  for (const component of mounted.splice(0)) await unmount(component);
  document.body.innerHTML = '';
  sessionStorage.clear();
  vi.unstubAllGlobals();
});

async function settle() {
  for (let i = 0; i < 6; i++) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
  }
}

it('keeps configured, observed, and unknown service states distinct without live calls', async () => {
  const fetcher = vi.fn(
    async () =>
      new Response(
        JSON.stringify({
          project_id: 'p1',
          policy_revision: 'sha256:' + 'a'.repeat(64),
          inspected_runs: 3,
          skipped_runs: 1,
          observation_scope: 'Bounded sample',
          checks: true,
          services: [
            {
              name: 'papers',
              purpose: 'Find papers',
              observation: {
                session: 's1',
                run: 'r1',
                at: '2026-10-18T12:00:00Z',
                status: 'listed',
                listed_tools: 3,
              },
              listing_state: 'none',
            },
            {
              name: 'archive',
              purpose: 'Find artifacts',
              observation: null,
              listing_state: 'unavailable',
            },
          ],
        }),
      ),
  );
  vi.stubGlobal('innerWidth', 1400);
  vi.stubGlobal('fetch', fetcher);
  expect(parseRoute(mcpHref('p1'))).toEqual({ view: 'mcp', project: 'p1' });
  const target = document.createElement('div');
  document.body.append(target);
  mounted.push(mount(McpServices, { target, props: { projectId: 'p1' } }));
  await settle();
  expect(target.querySelectorAll('.mcp-row')).toHaveLength(2);
  const tabs = [...target.querySelectorAll<HTMLButtonElement>('[role="tab"]')];
  expect(tabs.map((button) => button.textContent)).toEqual([
    'Overview',
    'Tools',
    'Observations',
    'Classification',
  ]);
  tabs.find((button) => button.textContent === 'Tools')!.click();
  flushSync();
  expect(target.textContent).toContain('No listing has been reported yet');
  expect(target.querySelector('.mcp-listing-state')?.textContent).toContain('none reported yet');
  tabs.find((button) => button.textContent === 'Observations')!.click();
  flushSync();
  expect(target.textContent).toContain('r1');
  const filter = target.querySelector<HTMLSelectElement>('select')!;
  filter.value = 'unobserved';
  filter.dispatchEvent(new Event('input', { bubbles: true }));
  filter.dispatchEvent(new Event('change', { bubbles: true }));
  await settle();
  expect(target.querySelectorAll('.mcp-row')).toHaveLength(1);
  expect(target.querySelector('.mcp-detail h2')?.textContent).toBe('papers');
  target.querySelector<HTMLButtonElement>('.mcp-row')!.click();
  flushSync();
  expect(target.querySelector('.mcp-detail h2')?.textContent).toBe('archive');
  expect(target.querySelector('.mcp-row')?.getAttribute('aria-pressed')).toBe('true');
  // Viewing reads the inventory once, the user's settings, the classifications and the
  // managed records; it calls no service.
  const urls = fetcher.mock.calls.map((call) => String((call as unknown[])[0]));
  expect(urls.filter((url) => url.endsWith('/mcp-services'))).toHaveLength(1);
  expect(
    urls.filter(
      (url) => !/\/(mcp-services|mcp-services\/settings|grants|classifications|managed)$/.test(url),
    ),
  ).toEqual([]);
});

it('checks availability only after an explicit action and never calls a tool', async () => {
  const requests: string[] = [];
  const inventory = {
    project_id: 'check-p',
    policy_revision: 'a',
    inspected_runs: 0,
    skipped_runs: 0,
    observation_scope: 'Bounded',
    checks: true,
    services: [
      {
        name: 'papers',
        purpose: 'Papers',
        observation: null,
        listing: null,
        listing_state: 'none',
        availability: null,
      },
    ],
  };
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, options?: RequestInit) => {
      requests.push(`${options?.method ?? 'GET'} ${url}`);
      return new Response(
        JSON.stringify(
          options?.method === 'POST'
            ? { checked_at: '2026-10-18T12:00:00Z', status: 'listed', tool_count: 5 }
            : inventory,
        ),
      );
    }),
  );
  const target = document.createElement('div');
  document.body.append(target);
  mounted.push(mount(McpServices, { target, props: { projectId: 'check-p' } }));
  await settle();
  // Besides its settings, grants, classifications and the managed records, which read.
  expect(
    requests.filter((item) => !/\/(settings|grants|classifications|managed)$/.test(item)),
  ).toEqual(['GET /api/v0/projects/check-p/mcp-services']);
  [...target.querySelectorAll<HTMLButtonElement>('button')]
    .find((button) => button.textContent === 'Check availability')!
    .click();
  await settle();
  expect(requests.filter((item) => item.startsWith('POST'))).toEqual([
    'POST /api/v0/projects/check-p/mcp-services/papers/check',
  ]);
  expect(requests.every((item) => !item.includes('tools/call'))).toBe(true);
});

it("shows the latest scheduled canary beside the user's own check", async () => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date('2026-10-25T12:12:00Z'));
  const service = {
    purpose: 'Papers',
    observation: null,
    listing: null,
    listing_state: 'none',
    availability: null,
  };
  const inventory = {
    project_id: 'canary-p',
    policy_revision: 'a',
    inspected_runs: 0,
    skipped_runs: 0,
    observation_scope: 'Bounded',
    checks: false,
    services: [
      {
        ...service,
        name: 'papers',
        canary: { at: '2026-10-25T12:00:00Z', status: 'listed', tool_count: 12, elapsed_ms: 340 },
      },
      { ...service, name: 'archive', canary: null },
    ],
  };
  const requests: string[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, options?: RequestInit) => {
      requests.push(`${options?.method ?? 'GET'} ${url}`);
      return new Response(JSON.stringify(inventory));
    }),
  );
  try {
    const target = document.createElement('div');
    document.body.append(target);
    mounted.push(mount(McpServices, { target, props: { projectId: 'canary-p' } }));
    await settle();
    const line = () => target.querySelector('.mcp-canary')?.textContent?.replace(/\s+/g, ' ');
    expect(line()).toContain('Canary: listed 12 minutes ago · 12 tools · 340 ms.');
    expect(target.textContent).toContain('Availability: Unknown');
    target.querySelectorAll<HTMLButtonElement>('.mcp-row')[1]!.click();
    flushSync();
    expect(line()).toContain('Canary: none recorded.');
    // Reading the canary calls nothing: no check, no tool.
    expect(requests.filter((item) => item.startsWith('POST'))).toEqual([]);
  } finally {
    vi.useRealTimers();
  }
});

it("shows the runtime's latest reported listing, each tool with its class and decision", async () => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date('2026-10-26T09:05:00Z'));
  const inventory = {
    project_id: 'tools-p',
    policy_revision: 'a',
    inspected_runs: 0,
    skipped_runs: 0,
    observation_scope: 'Bounded',
    checks: false,
    services: [
      {
        name: 'papers',
        purpose: 'Papers',
        observation: null,
        availability: null,
        canary: null,
        listing_state: 'reported',
        listing: {
          server: 'papers',
          reported_at: '2026-10-26T09:00:00Z',
          session: 's1',
          run: 'main-1',
          listing: 'f'.repeat(64),
          drifted: true,
          tools: [
            { name: 'search', hint: 'read', effect: 'read', classified: true, action: 'allow' },
            {
              name: 'submit',
              hint: 'read',
              effect: 'write',
              classified: true,
              action: 'escalate',
            },
            { name: 'reset', hint: 'admin', effect: 'admin', classified: false, action: 'deny' },
          ],
        },
      },
    ],
  };
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => new Response(JSON.stringify(inventory))),
  );
  try {
    const target = document.createElement('div');
    document.body.append(target);
    mounted.push(mount(McpServices, { target, props: { projectId: 'tools-p' } }));
    await settle();
    expect(target.querySelector('.mcp-listing-state')?.textContent?.replace(/\s+/g, ' ')).toContain(
      'reported 5 minutes ago · drifted from its pin',
    );
    // Without a check configured, the button says so and asks nothing.
    const button = [...target.querySelectorAll<HTMLButtonElement>('button')].find(
      (item) => item.textContent === 'Check availability',
    )!;
    expect(button.disabled).toBe(true);
    expect(target.textContent).toContain('The availability check is not configured');
    [...target.querySelectorAll<HTMLButtonElement>('[role="tab"]')]
      .find((item) => item.textContent === 'Tools')!
      .click();
    flushSync();
    const rows = [...target.querySelectorAll('.mcp-tools li')].map((item) =>
      item.textContent?.replace(/\s+/g, ' ').trim(),
    );
    expect(rows).toEqual([
      'search · read · allowed',
      'submit · write · asks you first',
      'reset · admin (by its hint) · denied',
    ]);
    expect(target.textContent).toContain('This listing drifted');
  } finally {
    vi.useRealTimers();
  }
});

const BASE = {
  policy_revision: 'sha256:' + 'a'.repeat(64),
  inspected_runs: 0,
  skipped_runs: 0,
  observation_scope: 'Bounded sample',
  checks: true,
  connector: null,
  status_at: null,
  status_unavailable: null,
};
const SERVICE = {
  observation: null,
  listing: null,
  listing_state: 'none',
  availability: null,
  canary: null,
  state: null,
  since: null,
};
const STATUS_AT = '2026-11-29T10:05:00Z';

/** Two connector projects in different states (CS-20): p1's connector connected, with one
 *  superseded connection draining, papers served with its canary and web out of its
 *  policy; p2's away since 09:00, papers unavailable; p3 has no connector. */
const PROJECTS: Record<string, object> = {
  p1: {
    ...BASE,
    project_id: 'p1',
    path: 'connectors',
    status_at: STATUS_AT,
    connector: {
      connected: true,
      since: '2026-11-29T10:00:00Z',
      draining: [{ since: '2026-11-29T09:58:00Z', requests: 2 }],
    },
    services: [
      {
        ...SERVICE,
        name: 'papers',
        purpose: 'Find papers',
        state: 'served',
        since: '2026-11-29T10:00:00Z',
        canary: { at: '2026-11-29T10:04:00Z', status: 'listed', tool_count: 12, elapsed_ms: 340 },
      },
      { ...SERVICE, name: 'web', purpose: 'Fetch pages', state: 'not_in_policy' },
    ],
  },
  p2: {
    ...BASE,
    project_id: 'p2',
    path: 'connectors',
    status_at: STATUS_AT,
    connector: { connected: false, since: '2026-11-29T09:00:00Z', draining: [] },
    services: [
      {
        ...SERVICE,
        name: 'papers',
        purpose: 'Find papers',
        state: 'connector_unavailable',
        since: '2026-11-29T09:00:00Z',
      },
    ],
  },
  p3: {
    ...BASE,
    project_id: 'p3',
    path: 'none',
    checks: false,
    status_at: STATUS_AT,
    services: [],
  },
};

/** Answer each project's inventory; record every request, and answer a check. */
function serve(projects: Record<string, object>): string[] {
  const asked: string[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, options?: RequestInit) => {
      asked.push(`${options?.method ?? 'GET'} ${url}`);
      if (options?.method === 'POST')
        return new Response(
          JSON.stringify({ checked_at: STATUS_AT, status: 'listed', tool_count: 4 }),
        );
      const project = /\/projects\/([^/]+)\/mcp-services$/.exec(url)?.[1];
      if (project === undefined) return new Response(JSON.stringify({}));
      return new Response(JSON.stringify(projects[project]));
    }),
  );
  return asked;
}

async function show(projectId: string): Promise<HTMLElement> {
  browserState.clear(`mcp:${projectId}`); // an earlier test's filter or selection
  const target = document.createElement('div');
  document.body.append(target);
  mounted.push(mount(McpServices, { target, props: { projectId } }));
  await settle();
  return target;
}

const text = (target: HTMLElement, selector: string) =>
  target.querySelector(selector)?.textContent?.replace(/\s+/g, ' ').trim();
const rows = (target: HTMLElement) =>
  [...target.querySelectorAll('.mcp-row .row-top')].map(
    (row) =>
      `${row.querySelector('strong')?.textContent} ${row.querySelector('.state')?.textContent}`,
  );

it("shows each of a project's services in control's state, with its connection", async () => {
  vi.stubGlobal('innerWidth', 1400);
  serve(PROJECTS);
  const target = await show('p1');
  expect(rows(target)).toEqual(['papers Served', 'web Not in policy']);
  expect(text(target, '.mcp-connection')).toContain("This project's connector: connected since");
  expect(text(target, '.mcp-connection')).toContain("control's status at");
  expect(text(target, '.mcp-draining')).toContain('draining: 2 requests in flight.');
  expect(text(target, '.mcp-state')).toContain("State: served by this project's connector");
  expect(text(target, '.mcp-canary')).toContain('Canary: listed');
  expect(target.textContent).toContain("bounded listing through this project's connector sandbox");
  const button = () =>
    [...target.querySelectorAll<HTMLButtonElement>('button')].find(
      (item) => item.textContent === 'Check availability',
    )!;
  expect(button().disabled).toBe(false);
  target.querySelectorAll<HTMLButtonElement>('.mcp-row')[1]!.click();
  flushSync();
  expect(text(target, '.mcp-state')).toContain("State: not in this project's policy");
  expect(button().disabled).toBe(true);
  expect(target.textContent).toContain("This project's connector does not serve the service");
});

it('keeps two projects in different states apart, and a check names its own project', async () => {
  vi.stubGlobal('innerWidth', 1400);
  const asked = serve(PROJECTS);
  const first = await show('p1');
  const second = await show('p2');
  expect(rows(first)).toEqual(['papers Served', 'web Not in policy']);
  expect(rows(second)).toEqual(['papers Connector unavailable']);
  expect(text(second, '.mcp-connection')).toContain("This project's connector is down since");
  expect(text(second, '.mcp-connection')).toContain('its runs wait for it');
  // A connector that is down is control's to answer for: the check is offered, and says so.
  expect(second.textContent).toContain(
    "This project's connector is down: a check asks control, which answers unavailable",
  );
  expect(text(second, '.mcp-state')).toContain('State: connector unavailable since');
  expect(second.querySelector('.mcp-draining')).toBeNull();
  expect(second.textContent).not.toContain('web');
  expect(text(second, '.mcp-canary')).toContain('Canary: none recorded.');
  [...second.querySelectorAll<HTMLButtonElement>('button')]
    .find((item) => item.textContent === 'Check availability')!
    .click();
  await settle();
  expect(asked.filter((item) => item.startsWith('POST'))).toEqual([
    'POST /api/v0/projects/p2/mcp-services/papers/check',
  ]);
  // Each page asked for its own project's inventory, p2's again after its check.
  expect(asked.filter((item) => item.endsWith('/mcp-services'))).toEqual([
    'GET /api/v0/projects/p1/mcp-services',
    'GET /api/v0/projects/p2/mcp-services',
    'GET /api/v0/projects/p2/mcp-services',
  ]);
  expect(text(first, '.mcp-detail')).not.toContain('Availability: listed');
});

it('says when control cannot be asked, and shows nothing in place of its word', async () => {
  vi.stubGlobal('innerWidth', 1400);
  serve({
    p1: {
      ...BASE,
      project_id: 'p1',
      path: 'unknown',
      checks: false,
      status_at: STATUS_AT,
      status_unavailable: 'control cannot be reached',
      services: [],
    },
  });
  const target = await show('p1');
  const said = text(target, '.mcp-connection')!;
  expect(said).toContain('Control cannot be asked which services this project gets (');
  expect(said).toContain('): control cannot be reached.'); // when it was asked, and why not
  expect(target.querySelector('.mcp-connection')?.getAttribute('role')).toBe('status');
  expect(rows(target)).toEqual([]);
  expect(text(target, '.mcp-list')).toContain(
    'The services named for this project are unknown while control cannot be asked.',
  );
  expect(target.textContent).not.toContain('Served');
});

it('says a project whose policy leaves every service out has no connector', async () => {
  vi.stubGlobal('innerWidth', 1400);
  serve({
    p4: {
      ...BASE,
      project_id: 'p4',
      path: 'connectors',
      status_at: STATUS_AT,
      connector: { connected: false, since: '2026-11-29T08:00:00Z', draining: [] },
      services: [{ ...SERVICE, name: 'papers', purpose: 'Find papers', state: 'not_in_policy' }],
    },
  });
  const target = await show('p4');
  expect(rows(target)).toEqual(['papers Not in policy']);
  expect(text(target, '.mcp-connection')).toContain(
    'This project has no connector: its policy leaves every service out',
  );
  expect(
    [...target.querySelectorAll<HTMLButtonElement>('button')].find(
      (item) => item.textContent === 'Check availability',
    )!.disabled,
  ).toBe(true);
});

it('says when the deployment names no service for a project', async () => {
  vi.stubGlobal('innerWidth', 1400);
  serve(PROJECTS);
  const target = await show('p3');
  expect(rows(target)).toEqual([]);
  expect(target.querySelector('.mcp-connection')).toBeNull();
  expect(text(target, '.mcp-list')).toContain(
    'This project has no connector: the deployment names no MCP service for it, so its runs are offered none.',
  );
});

it("shows a direct-path site's services as before, with no state of control's", async () => {
  vi.stubGlobal('innerWidth', 1400);
  const asked = serve({
    p1: {
      ...BASE,
      project_id: 'p1',
      path: 'direct',
      services: [
        {
          ...SERVICE,
          name: 'papers',
          purpose: 'Find papers',
          observation: {
            session: 's1',
            run: 'r1',
            at: '2026-10-18T12:00:00Z',
            status: 'listed',
            listed_tools: 3,
          },
        },
      ],
    },
    p2: { ...BASE, project_id: 'p2', path: 'none', checks: false, services: [] },
  });
  const target = await show('p1');
  expect(rows(target)).toEqual(['papers Listed before']);
  expect(target.querySelector('.mcp-connection')).toBeNull();
  expect(target.querySelector('.mcp-state')).toBeNull();
  expect(target.textContent).toContain("bounded listing through the agent runtime's own client");
  expect(target.textContent).toContain('it needs the runtime connected');
  [...target.querySelectorAll<HTMLButtonElement>('button')]
    .find((item) => item.textContent === 'Check availability')!
    .click();
  await settle();
  expect(asked.filter((item) => item.startsWith('POST'))).toEqual([
    'POST /api/v0/projects/p1/mcp-services/papers/check',
  ]);
  const other = await show('p2');
  expect(text(other, '.mcp-list')).toContain('No MCP services are configured for this project');
});

it('after a check that control cannot be asked for, no older state stays shown', async () => {
  // Control's word, or none: a refused check reads the state again (CS-20).
  vi.stubGlobal('innerWidth', 1400);
  let reachable = true;
  const UNKNOWN = {
    ...BASE,
    project_id: 'p1',
    checks: false,
    path: 'unknown',
    status_at: STATUS_AT,
    status_unavailable: 'control cannot be reached',
    connector: null,
    services: [],
  };
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, options?: RequestInit) => {
      if (options?.method === 'POST') {
        reachable = false;
        return new Response(
          JSON.stringify({
            error: {
              kind: 'unavailable',
              message: 'control cannot be asked which services this project gets',
            },
          }),
          { status: 503 },
        );
      }
      if (/\/mcp-services$/.test(url))
        return new Response(JSON.stringify(reachable ? PROJECTS.p1 : UNKNOWN));
      return new Response(JSON.stringify({}));
    }),
  );
  const target = await show('p1');
  expect(target.querySelector('.mcp-row .state')?.textContent).toBe('Served');
  [...target.querySelectorAll<HTMLButtonElement>('button')]
    .find((item) => item.textContent === 'Check availability')!
    .click();
  await settle();
  expect(target.textContent).toContain('control cannot be asked');
  // The state read before control went away is not shown.
  expect(target.querySelector('.mcp-row .state')?.textContent).toBeUndefined();
  expect(target.textContent).not.toContain('connected since');
});

it('lists a service the workspace was not given by its name, and counts the draining', async () => {
  vi.stubGlobal('innerWidth', 1400);
  serve({
    p1: {
      ...BASE,
      project_id: 'p1',
      path: 'connectors',
      status_at: STATUS_AT,
      connector: {
        connected: true,
        since: '2026-11-29T10:00:00Z',
        draining: [{ since: '2026-11-29T09:58:00Z', requests: 1 }],
        more_draining: 3,
      },
      services: [
        {
          ...SERVICE,
          name: 'notes',
          purpose: '',
          state: 'served',
          since: '2026-11-29T10:00:00Z',
          unlisted: true,
        },
      ],
    },
  });
  const target = await show('p1');
  expect(rows(target)).toEqual(['notes Served']);
  expect(text(target, '.mcp-row')).toContain(
    "Not given to this workspace: control's status names it",
  );
  expect(text(target, '.mcp-detail')).toContain(
    'this workspace was not given it, so no purpose is known',
  );
  expect(text(target, '.mcp-draining')).toContain('draining: 1 request in flight.');
  expect(text(target, '.mcp-draining')).toContain('And 3 more superseded connections draining.');
});

it("reads control's state again every 30 seconds while shown, and marks it stale meanwhile", async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'Date'] });
  vi.setSystemTime(new Date('2026-11-29T10:05:10Z'));
  try {
    vi.stubGlobal('innerWidth', 1400);
    let up = true;
    const asked: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        asked.push(url);
        if (!/\/mcp-services$/.test(url)) return new Response(JSON.stringify({}));
        if (!up) return new Response('', { status: 502 });
        return new Response(JSON.stringify(PROJECTS.p1));
      }),
    );
    const target = await show('p1');
    const reads = () => asked.filter((url) => url.endsWith('/mcp-services')).length;
    expect(reads()).toBe(1);
    expect(text(target, '.mcp-connection')).not.toContain('stale');
    up = false; // the workspace server is away: what it read last stays, marked stale
    vi.advanceTimersByTime(30_000);
    await settle();
    expect(reads()).toBe(2);
    expect(text(target, '.mcp-connection')).not.toContain('stale');
    vi.advanceTimersByTime(30_000);
    await settle();
    expect(reads()).toBe(3);
    expect(text(target, '.mcp-connection')).toContain(', stale: it could not be read again since');
    expect(target.textContent).toContain('Inventory refresh failed');
  } finally {
    vi.useRealTimers();
  }
});
