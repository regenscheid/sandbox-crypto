// SPDX-License-Identifier: MIT
import { describe, expect, it } from 'vitest';
import type { EntryFinding, EvidenceLink } from './api-types';
import {
  evidenceKind,
  evidenceState,
  evidenceTarget,
  findingLink,
  findingText,
  requesterNote,
} from './ledgerEvidence';

const SHA = 'ab'.repeat(32);
const link = (fields: Partial<EvidenceLink>): EvidenceLink => ({
  evidence_id: 'ev-1',
  role: 'supports',
  type: 'exact_computation',
  target: 'entry',
  target_id: 'entry-0123456789abcdef01234567',
  revision: 3,
  block: null,
  span: null,
  sha256: null,
  checked: null,
  locator: null,
  scope: null,
  added: 2,
  handle: 'C-4',
  ...fields,
});

describe('an evidence link', () => {
  it('to an entry leads to it at the revision it pins', () => {
    expect(evidenceTarget('p 1', link({}))).toEqual({
      text: 'C-4 r3',
      href: '#/projects/p%201/ledger/C-4/revisions/3',
    });
    expect(evidenceTarget('p1', link({ handle: null })).href).toBe(
      '#/projects/p1/ledger/entry-0123456789abcdef01234567/revisions/3',
    );
    expect(evidenceTarget('p1', link({ handle: 'C-4/../x' }))).toEqual({
      text: 'C-4/../x',
      href: null,
    });
  });

  it('to a document block or math span leads to the block at its revision', () => {
    const block = link({ target: 'block', target_id: 'doc-1', block: 'b7', span: 'm2' });
    expect(evidenceTarget('p1', block)).toEqual({
      text: 'doc-1 r3, block b7, math span m2',
      href: '#/projects/p1/documents/doc-1/revisions/3/blocks/b7',
    });
    expect(evidenceTarget('p1', { ...block, block: null }).href).toBeNull();
  });

  it('to a file leads to it at the revision it pins, named by its path', () => {
    const file = link({ target: 'artifact', target_id: 'artifact-9', sha256: SHA });
    const named = (path: string) => ({ sessions: {}, paths: { 'artifact-9@3': path } });
    expect(evidenceTarget('p 1', file, named('sessions/s1/ff.json'))).toEqual({
      text: 'sessions/s1/ff.json r3 (sha256 abababababab…)',
      href: '#/projects/p%201/artifacts/artifact-9/revisions/3',
    });
    // A path is shown as text: a character a person may not see is its code point.
    expect(evidenceTarget('p1', file, named('ff\u202e.json')).text).toBe(
      'ff⟦U+202E⟧.json r3 (sha256 abababababab…)',
    );
    // Without a path from the server, its ID names it, and it still leads to its page.
    expect(evidenceTarget('p1', file)).toEqual({
      text: 'artifact artifact-9 r3 (sha256 abababababab…)',
      href: '#/projects/p1/artifacts/artifact-9/revisions/3',
    });
    expect(evidenceTarget('p1', { ...file, revision: null }).href).toBeNull();
  });

  it('to a review leads to the session it is in, with that review chosen', () => {
    const review = link({ target: 'review', target_id: 'rev-1', revision: null });
    expect(evidenceTarget('p 1', review, { sessions: { 'rev-1': 's/1' }, paths: {} })).toEqual({
      text: 'review rev-1',
      href: '#/projects/p%201/sessions/s%2F1/reviews/rev-1',
    });
    // One the project does not hold is named without a link, never with a broken one.
    expect(evidenceTarget('p1', review, { sessions: { 'rev-2': 's1' }, paths: {} })).toEqual({
      text: 'review rev-1',
      href: null,
    });
  });

  it('to a quote leads to the reference, with where the quote is in its source', () => {
    const pdf = link({
      target: 'quote',
      target_id: 'entry-1',
      handle: 'REF-1',
      revision: 2,
      sha256: SHA,
      locator: { source: 'pdf', page: 3, label: '2', first_line: 30, last_line: 31, text: 't' },
    });
    expect(evidenceTarget('p1', pdf)).toEqual({
      text: 'quote of REF-1 r2, PDF page 3 (printed 2), lines 30–31',
      href: '#/projects/p1/ledger/REF-1/revisions/2',
    });
    const eprint = {
      ...pdf,
      sha256: null,
      locator: { source: 'eprint', dated: '2015-06-30', named: { eprint: '2015/625' }, text: 't' },
    };
    expect(evidenceTarget('p1', eprint).text).toBe(
      'quote of REF-1 r2, ePrint 2015/625 dated 2015-06-30',
    );
    const library = {
      ...eprint,
      locator: {
        source: 'library',
        page: 7,
        revision: '3fa2c1d0e9b8',
        named: { eprint: '2015/625' },
        text: 't',
      },
    };
    expect(evidenceTarget('p1', library).text).toBe(
      'quote of REF-1 r2, library text of eprint 2015/625, page 7, revision 3fa2c1d0e9b8',
    );
  });

  it("to a delegation's outcome says what the check returned, leading to its card", () => {
    const outcome = { run: 'r', ended: 'returned', verdict: 'confirmed', status: 'complete' };
    const check = link({ target: 'delegation', target_id: 'dlg-1', revision: null });
    const targets = { sessions: { 'dlg-1': 's1' }, paths: {} };
    expect(evidenceTarget('p1', { ...check, locator: outcome }, targets)).toEqual({
      text: 'delegation dlg-1 (confirmed, complete)',
      href: '#/projects/p1/sessions/s1/agents/dlg-1',
    });
    expect(evidenceTarget('p1', { ...check, locator: outcome })).toEqual({
      text: 'delegation dlg-1 (confirmed, complete)',
      href: null,
    });
    const cancelled = { ...outcome, ended: 'cancelled', verdict: null, status: null };
    expect(evidenceTarget('p1', { ...check, locator: cancelled }).text).toBe(
      'delegation dlg-1 (cancelled)',
    );
    // The note its parent gave the checker stands after the link, and is no part of it.
    const noted = { ...check, locator: { ...outcome, note: 'Files are in proofs/\u202e.' } };
    expect(evidenceTarget('p1', noted, targets).text).toBe(
      'delegation dlg-1 (confirmed, complete)',
    );
    expect(requesterNote(noted)).toBe(
      "; the requester's note, not evidence: “Files are in proofs/⟦U+202E⟧.”",
    );
    expect(requesterNote({ ...check, locator: outcome })).toBe('');
  });

  it('reads its role and type, and the revision a check examined', () => {
    expect(evidenceKind(link({}))).toBe('Supports, exact computation');
    expect(evidenceKind(link({ role: 'independent_check', type: 'proof', checked: 5 }))).toBe(
      'Independent check, proof, of revision 5',
    );
  });
});

it('an entry holds evidence, is asserted only, or is of a type that holds none', () => {
  expect(evidenceState({ asserted_only: false, evidence: [link({})] })).toBe('held');
  expect(evidenceState({ asserted_only: true, evidence: [] })).toBe('asserted');
  expect(evidenceState({ asserted_only: null, evidence: [] })).toBe('none');
});

describe('a finding on an entry', () => {
  const finding: EntryFinding = {
    finding_id: 'finding-1',
    session: 's/1',
    status: 'fixed',
    severity: 'fail',
    category: 'unsupported_claim',
    origin: 'review',
    field: 'statement',
    revision: 4,
  };

  it('reads its severity, category, status, field and revision', () => {
    expect(findingText(finding)).toBe('fail · unsupported claim · fixed, on its statement at r4');
    expect(findingText({ ...finding, field: null, revision: null })).toBe(
      'fail · unsupported claim · fixed',
    );
  });

  it("names a math finding's revision as the statement's text revision", () => {
    expect(findingText({ ...finding, category: 'math' })).toBe(
      "fail · math · fixed, on its statement at the statement's text revision 4",
    );
  });

  it('leads to the finding in its session', () => {
    expect(findingLink('p1', finding)).toBe('#/projects/p1/sessions/s%2F1/findings/finding-1');
  });
});
