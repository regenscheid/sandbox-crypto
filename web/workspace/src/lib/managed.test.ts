// SPDX-License-Identifier: MIT
// The managed records' states in words (docs/specs/managed-connectors-and-skills.md, MC-15,
// MC-16, MC-46): control's reason where its status names one, the records' own state
// otherwise, who moves each on, the summary's counts, every approval with its change, the
// entry as YAML a policy takes, and the revision a change names.
import { describe, expect, it } from 'vitest';
import {
  approvals,
  assignmentState,
  countText,
  credentialLine,
  entryYaml,
  eventDetail,
  expectedOf,
  fetchLine,
  fileBlock,
  licenseLine,
  passLine,
  readOverview,
  serverState,
  slots,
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
    expect(credentialLine(oauth!)).toContain('lane M7');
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
    expect(fetchLine(pack!.fetches[0]!, pack!.host)).toMatch(/^Fetched c{12} /);
    expect(fetchLine(site!.fetches[0]!, site!.host)).toContain(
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
