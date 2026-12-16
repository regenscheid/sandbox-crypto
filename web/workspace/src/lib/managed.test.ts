// SPDX-License-Identifier: MIT
// The managed records' states in words (docs/specs/managed-connectors-and-skills.md, MC-15,
// MC-16, MC-46): control's reason where its status names one, the records' own state
// otherwise, who moves each on, the summary's counts, every approval with its change, the
// entry as YAML a policy takes, and the revision a change names.
import { describe, expect, it } from 'vitest';
import { ApiError } from './http';
import {
  approvals,
  approvalsUnknown,
  assignmentState,
  countText,
  credentialLine,
  entryYaml,
  eventDetail,
  expectedOf,
  fetchedOrigins,
  fetchLine,
  fileBlock,
  licenseLine,
  looksSecret,
  passLine,
  readOverview,
  revisionLine,
  serverState,
  slots,
  stale,
  stateWords,
  summary,
} from './managed';
import { COMMAND, ENTRY, managedOverview, meta } from './managedTesting';

describe('a managed server’s state', () => {
  it('is control’s reason for a project, else what the records alone tell', () => {
    const found = managedOverview();
    const [notes, portal, oauth] = found.servers;
    expect(assignmentState(notes!.assignments[0]!)).toMatchObject({
      key: 'awaiting_policy',
      label: 'Awaiting policy approval',
      mover: 'operator',
    });
    expect(assignmentState(portal!.assignments[0]!)).toMatchObject({ key: 'served', tone: 'ok' });
    expect(serverState(oauth!)).toMatchObject({ key: 'awaiting_connection', mover: 'admin' });
    // Without control's status, the assignment shows its server's record state.
    const alone = {
      ...notes!.assignments[0]!,
      control: null,
      meta: meta(1, 'interactive', 'awaiting_credential'),
    };
    expect(assignmentState(alone).key).toBe('awaiting_credential');
    const unknown = { ...alone, meta: meta(1) };
    expect(assignmentState(unknown).label).toBe('State unknown');
  });

  it('names every reason the owners give, and who moves it on', () => {
    const movers = Object.fromEntries(
      [
        'awaiting_policy',
        'awaiting_ceiling',
        'refused_floor',
        'awaiting_credential',
        'awaiting_connection',
        'awaiting_slot',
        'provider_not_attached',
        'invalid_record',
        'awaiting_classification',
        'not_in_policy',
      ].map((key) => [key, stateWords(key).mover]),
    );
    expect(movers).toEqual({
      awaiting_policy: 'operator',
      awaiting_ceiling: 'operator',
      refused_floor: 'none',
      awaiting_credential: 'admin',
      awaiting_connection: 'admin',
      awaiting_slot: 'operator',
      provider_not_attached: 'operator',
      invalid_record: 'operator',
      awaiting_classification: 'admin',
      not_in_policy: 'operator',
    });
    expect(stateWords('some_new_reason').label).toBe('some new reason');
  });

  it('says a credential’s metadata and never more', () => {
    const [notes, portal, oauth] = managedOverview().servers;
    expect(credentialLine(notes!)).toMatch(/^Set .* by authentik:carol; applied /);
    expect(credentialLine(portal!)).toContain('operator in the provider crypto-portal');
    expect(credentialLine(oauth!)).toContain('sign-in at its authorization server');
    const failed = {
      ...notes!,
      credential: { ...notes!.credential!, state: 'failed', reason: 'the provider refused it' },
    };
    expect(credentialLine(failed)).toContain('could not apply it: the provider refused it');
    expect(credentialLine(failed)).toContain('The value applied before still serves');
    expect(credentialLine({ ...notes!, credential: null })).toBe('Awaiting credential.');
  });
});

describe('the summary and the approvals', () => {
  it('counts the states, each linking to its first row', () => {
    const found = summary(managedOverview());
    expect(found.map(countText)).toEqual([
      '1 awaiting connection',
      '1 awaiting policy approval',
      '1 awaiting the source’s host',
      '1 served',
    ]);
    expect(found.find((item) => item.key === 'awaiting_policy')?.anchor).toBe('server:notes');
  });

  it('lists what waits for the operator with its entry and command', () => {
    const found = approvals(managedOverview());
    expect(found.map((item) => [item.title, item.words.key])).toEqual([
      ['notes in p1', 'awaiting_policy'],
      ['site-pack from git.example.org', 'awaiting_source_host'],
    ]);
    expect(found[0]).toMatchObject({ entry: ENTRY, command: COMMAND, project: 'p1' });
    expect(found[1]!.words.detail).toContain('policy add --helpers');
  });

  it('writes the entry as the YAML a policy takes, quoting what YAML would misread', () => {
    expect(entryYaml(ENTRY)).toBe(
      [
        'mcp:',
        '  servers:',
        '    notes:',
        '      url: "https://notes.example.test/mcp"',
        '      revision: "2025-11-25"',
        '      auth:',
        '        mode: bearer',
        '        provider: ss-mcp-notes',
        '        header: Authorization',
        '        key: NOTES_TOKEN',
        '      classification: accepted',
        '',
      ].join('\n'),
    );
    const headers = entryYaml({
      'mcp.servers.portal': {
        auth: { mode: 'headers', headers: { 'CF-Access-Client-Id': '${provider:p.CF_ID}' } },
        index: true,
        off: 'yes',
      },
    });
    expect(headers).toContain('CF-Access-Client-Id: "${provider:p.CF_ID}"');
    expect(headers).toContain('index: true');
    expect(headers).toContain('"off": "yes"'); // a key YAML 1.1 reads as false, quoted too
  });
});

describe('what a change names', () => {
  it('names the live revision, a removed record’s last, or 0', () => {
    const found = managedOverview();
    expect(expectedOf(found, 'server', 'notes', found.servers[0]!.meta)).toBe(1);
    expect(expectedOf(found, 'assignment', 'p2/notes', null)).toBe(2);
    expect(expectedOf(found, 'assignment', 'p2/portal', null)).toBe(0);
  });

  it('keeps a file’s record read-only, naming the file', () => {
    expect(fileBlock(meta(1, 'file:atlas-test'))).toContain('the file atlas-test');
    expect(fileBlock(meta(1))).toBeNull();
    expect(fileBlock(null)).toBeNull();
  });

  it('reads only an answer that is the managed records', () => {
    expect(readOverview(managedOverview())).not.toBeNull();
    expect(readOverview({})).toBeNull();
    expect(readOverview({ project_id: 'p1', services: [] })).toBeNull();
    expect(readOverview(null)).toBeNull();
  });
});

describe('fetches, licenses, slots and events', () => {
  it('says how a fetch went and a revision’s license', () => {
    const [pack, site] = managedOverview().sources;
    expect(fetchLine(pack!.fetches[0]!, pack!.host, ['https', 'ssh'])).toMatch(/^Fetched c{12} /);
    expect(fetchLine(site!.fetches[0]!, site!.host, ['https', 'ssh'])).toContain(
      'Waiting for the helper policy to list git.example.org',
    );
    expect(licenseLine(pack!.revisions[0]!.license)).toBe('LICENSE: MIT License');
    expect(licenseLine({ file: null })).toBe('No license file.');
    expect(slots(managedOverview())).toBe('1 of 8 slots');
  });

  it('says what a fetch’s import pass took, or why it did not run', () => {
    expect(passLine({})).toBeNull();
    expect(passLine({ pass: { estimated: 92580, derived: { cost: 0.25 } } })).toBe(
      `Model pass: about ${(92580).toLocaleString()} tokens, $0.25`,
    );
    expect(passLine({ pass: { skipped: 'no model connection' } })).toBe(
      'Model pass skipped: no model connection',
    );
    expect(passLine({ pass: { refused: 'past the budget', estimated: 120000 } })).toContain(
      'refused: past the budget',
    );
  });

  it('describes an event by what it changed, never by a value', () => {
    const base = {
      event: 3,
      at: '2026-12-15T10:00:00+00:00',
      actor: 'authentik:carol',
      way: 'app',
      kind: 'server',
      name: 'notes',
      before: 1,
      after: 2,
      undo: true,
    };
    expect(
      eventDetail({
        ...base,
        operation: 'change',
        outcome: 'done',
        detail: { changes: { about: ['a', 'b'] }, status: ['active', 'disabled'] },
      }),
    ).toBe('changed about · status active → disabled');
    expect(
      eventDetail({ ...base, operation: 'add', outcome: 'refused', detail: { reason: 'stale' } }),
    ).toBe('Refused: stale');
    expect(
      eventDetail({
        ...base,
        operation: 'pin',
        outcome: 'done',
        detail: { project: 'p1', revision: 'c'.repeat(40) },
      }),
    ).toBe(`project p1 · revision ${'c'.repeat(12)}`);
  });
});

describe('the review of M6', () => {
  it('tells a revision the record moved past from any other refusal', () => {
    // MC-3: the store names the revision a record is at when it refuses a stale one.
    expect(
      stale(new ApiError(409, 'conflict', 'server notes is at revision 3, not 2', { revision: 3 })),
    ).toBe(true);
    expect(stale(new ApiError(409, 'conflict', 'source pack is pinned in p1'))).toBe(false);
    expect(stale(new ApiError(404, 'not_found', 'there is no server notes', { revision: 3 }))).toBe(
      false,
    );
    expect(stale(new Error('conflict'))).toBe(false);
  });

  it('says what waits for the operator is not known while control’s status is not read', () => {
    const read = managedOverview();
    expect(approvalsUnknown(read)).toBeNull();
    const unread = { ...read, status_unavailable: 'control did not answer' };
    expect(approvalsUnknown(unread)).toBe(
      'What the servers wait for the operator to approve is not known here: control did not answer.',
    );
  });

  it('names a waiting source’s host through visible(), and only an https or SSH one', () => {
    const found = managedOverview();
    const site = found.sources[1]!;
    const hidden = { ...site, host: 'git.example.org\u202e' };
    const [, waiting] = approvals({ ...found, sources: [found.sources[0]!, hidden] });
    expect(waiting!.words.detail).toContain('git.example.org⟦U+202E⟧');
    expect(waiting!.words.detail).toContain('This deployment fetches https and SSH origins alone');
    // An origin with no host a fetch owner fetches from waits for no approval of the operator.
    const plain = { ...site, origin: 'http://git.example.org/site/pack.git', host: null };
    const read = { ...found, sources: [found.sources[0]!, plain] };
    expect(approvals(read).map((item) => item.words.key)).toEqual(['awaiting_policy']);
    expect(fetchLine(plain.fetches[0]!, null, ['https', 'ssh'])).toBe(
      'Not fetched: this deployment fetches https and SSH origins alone, and its origin is none of them. An admin changes its origin.',
    );
    expect(summary(read).map(countText)).toContain('1 origin not fetched');
  });

  it('says where a fetched revision came from, first when it is another origin', () => {
    const [revision] = managedOverview().sources[0]!.revisions;
    expect(revisionLine(revision!)).toMatch(
      /^c{12} · .+ · 2 skills · from https:\/\/github\.com\/owner\/pack at main$/,
    );
    const elsewhere = { ...revision!, other_origin: true, origin: 'old.zip', ref: null };
    expect(revisionLine(elsewhere)).toMatch(/ · from another origin, old\.zip$/);
  });

  it('tells a header name or a key that looks like a pasted value', () => {
    for (const name of ['Authorization', 'CF-Access-Client-Id', 'NOTES_TOKEN', 'X-Api-Key'])
      expect(looksSecret(name)).toBe(false);
    for (const name of ['0123456789abcdef0123456789abcdef', 'ghp1aB2cD3eF4gH5iJ6kL7mN8oP9'])
      expect(looksSecret(name)).toBe(true);
    expect(looksSecret('abcdefghijklmnopqrstuvwxyz')).toBe(false); // letters alone: a name
  });
});

describe('the origins a deployment fetches', () => {
  it('says https alone in Kubernetes, and https and SSH on a host', () => {
    expect(fetchedOrigins(['https'])).toBe('https');
    expect(fetchedOrigins(['https', 'ssh'])).toBe('https and SSH');
    expect(fetchedOrigins(['https', 'ssh'], 'or')).toBe('https or SSH');
    const found = managedOverview();
    const site = found.sources[1]!;
    const kubernetes = { ...found, source_schemes: ['https' as const] };
    const [, waiting] = approvals(kubernetes);
    expect(waiting!.words.detail).toContain('This deployment fetches https origins alone');
    expect(fetchLine(site.fetches[0]!, null, ['https'])).toContain(
      'this deployment fetches https origins alone',
    );
  });
});
