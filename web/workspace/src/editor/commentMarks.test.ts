// SPDX-License-Identifier: MIT
import { describe, expect, it } from 'vitest';
import type { CommentThread } from '../lib/api';
import { placeRevision, selectionAnchor, threadMark } from './commentMarks';
import { revisionOf } from './revisionTesting';

const text = [
  '# Bounds for $n$',
  '',
  'The **first** claim holds for the claim $x+1$ and for $y$.',
  '',
  '- item one with $a$',
  '  continued here',
  '- item two',
  '',
  '> quoted words',
  '> on two lines',
  '',
  '$$',
  'z = 1',
  '$$',
  '',
  'Last paragraph.',
].join('\n');
const revision = revisionOf(text);
const placement = placeRevision(revision);
const range = (words: string, from = 0) => {
  const start = text.indexOf(words, from);
  return { start, end: start + words.length };
};
const blockOf = (words: string) =>
  [...placement.blocks.values()]
    .filter((item) => (item.block.source ?? '').includes(words))
    .sort((a, b) => b.block.depth - a.block.depth)[0]!.block;

function thread(
  anchor: Partial<CommentThread['anchor']>,
  more: Partial<CommentThread> = {},
): CommentThread {
  return {
    thread_id: 'thread-1',
    status: 'open',
    anchor: { block: '', math: null, start: null, end: null, kind: 'block', quote: '', ...anchor },
    attachment: { status: 'current', quote: '', current: null },
    ...more,
  } as CommentThread;
}

describe("a block's place in the document's text", () => {
  it('is its own text, without the markers of the blocks around it', () => {
    const shown = (words: string) => {
      const placed = placement.blocks.get(blockOf(words).id)!;
      return text.slice(placed.start, placed.end);
    };
    expect(shown('Last paragraph')).toBe('Last paragraph.');
    expect(shown('quoted words')).toBe('quoted words\n> on two lines');
    expect(shown('item one')).toBe('item one with $a$\n  continued here');
    expect(placement.formulas.map((item) => text.slice(item.start, item.end))).toEqual([
      '$n$',
      '$x+1$',
      '$y$',
      '$a$',
      '$$\nz = 1\n$$',
    ]);
  });

  it('is none where the text and the block map are not of one revision', () => {
    const other = placeRevision({ ...revision, text: text.replace('Last paragraph.', 'Changed.') });
    expect(other.blocks.has(blockOf('Last paragraph').id)).toBe(false);
    expect(other.blocks.has(blockOf('quoted words').id)).toBe(true);
  });
});

describe('the anchor of a comment on a selection', () => {
  it('is the words, where they occur once in their block', () => {
    const anchor = selectionAnchor(placement, range('first** claim holds'));
    expect(anchor).toMatchObject({
      documentId: 'doc-1',
      revision: 3,
      block: blockOf('first').id,
      kind: 'range',
      quote: 'first** claim holds',
      note: '',
    });
  });

  it('is the formula, when the selection is one', () => {
    const block = blockOf('first');
    expect(selectionAnchor(placement, range('$x+1$'))).toMatchObject({
      block: block.id,
      kind: 'math',
      math: block.math[0]!.id,
    });
    expect(selectionAnchor(placement, range('$y$'))).toMatchObject({ math: block.math[1]!.id });
    expect(selectionAnchor(placement, range('$$\nz = 1\n$$'))).toMatchObject({
      kind: 'math',
      block: blockOf('z = 1').id,
    });
  });

  it('is the block, with why, when the words occur again in it', () => {
    const anchor = selectionAnchor(placement, range('claim', text.indexOf('for the claim')));
    expect(anchor).toMatchObject({ block: blockOf('first').id, kind: 'block', quote: '' });
    expect(anchor?.note).toContain('does not match a unique source range');
  });

  it('is in the innermost block, by its own text', () => {
    expect(selectionAnchor(placement, range('quoted words'))).toMatchObject({
      block: blockOf('quoted words').id,
      kind: 'range',
      quote: 'quoted words',
    });
    // The second line's indentation is the list's, not the paragraph's own text.
    expect(selectionAnchor(placement, range('one with $a$\n  continued'))).toMatchObject({
      block: blockOf('item one').id,
      kind: 'range',
      quote: 'one with $a$\ncontinued',
    });
  });

  it('is none across blocks', () => {
    const start = text.indexOf('for $y$');
    expect(selectionAnchor(placement, { start, end: text.indexOf('item one') + 4 })).toBeNull();
  });
});

describe('where a thread is marked', () => {
  const block = blockOf('first');
  const own = block.source ?? '';

  it('marks the words of a range, counted in code points of the block', () => {
    const start = Array.from(own.slice(0, own.indexOf('claim holds'))).length;
    const mark = threadMark(
      placement,
      thread({ block: block.id, kind: 'range', start, end: start + 11 }),
    );
    expect(mark && text.slice(mark.start, mark.end)).toBe('claim holds');
    expect(mark?.whole).toBe(false);
  });

  it('marks a range where it now is, when the thread was made on an earlier revision', () => {
    const start = Array.from(own.slice(0, own.indexOf('holds'))).length;
    const moved = thread(
      { block: block.id, kind: 'range', start: 0, end: 5 },
      { attachment: { status: 'moved', quote: 'holds', current: null, start, end: start + 5 } },
    );
    const mark = threadMark(placement, moved);
    expect(mark && text.slice(mark.start, mark.end)).toBe('holds');
  });

  it('marks a formula and a whole block', () => {
    const formula = threadMark(
      placement,
      thread({ block: block.id, kind: 'math', math: block.math[1]!.id }),
    );
    expect(formula && text.slice(formula.start, formula.end)).toBe('$y$');
    const whole = threadMark(
      placement,
      thread({ block: blockOf('quoted words').id, kind: 'block' }),
    );
    expect(whole && text.slice(whole.start, whole.end)).toBe('quoted words\n> on two lines');
    expect(whole?.whole).toBe(true);
  });

  it('marks nothing for a thread that is resolved, stale or on a block that is gone', () => {
    const anchor = { block: block.id, kind: 'block' as const };
    expect(threadMark(placement, thread(anchor, { status: 'resolved' }))).toBeNull();
    for (const status of ['stale', 'orphaned'] as const)
      expect(
        threadMark(placement, thread(anchor, { attachment: { status, quote: '', current: null } })),
      ).toBeNull();
    expect(threadMark(placement, thread({ block: 'b999', kind: 'block' }))).toBeNull();
  });
});
