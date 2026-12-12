// SPDX-License-Identifier: MIT
/**
 * Where the Rich view's text lies in the Markdown it shows, and how an edit made there is
 * written back (living documents, LD-13, LD-27).
 *
 * The draft is Markdown, and stays as its author spelled it: the Rich view is a second
 * reading of it, and an edit there changes only the characters it touched. Three steps
 * find that change, each tried only when the one before cannot be proved right:
 *
 * - `passageMap` relates each character the Rich view shows to its place in the source.
 *   Markdown's own marks and a link's address are never text there, and a formula or an
 *   image is one node that stands for its whole source. A binding the two readings do not
 *   agree on character for character is refused whole, so no position is ever guessed.
 * - `projectEdit` takes what changed between the editor's own spelling of the document
 *   before and after, and applies it where the source spells that text the same way.
 * - `replaceChangedBlocks` rewrites only the top-level blocks that changed, in the
 *   editor's spelling, and keeps every other block as written.
 *
 * Adapted from the owner's cscience-crypto (`native/editor/markdown-map.js`, MIT), without
 * its carriage-return handling: a document's line ends are stored as line feeds.
 */
import type { Node as ProseNode } from '@milkdown/prose/model';
import { diffChars } from 'diff';
import type { Nodes, Root } from 'mdast';
import { DIALECT_ATOMS } from './dialectSyntax';

/** A stretch that two texts share: `length` characters from `a` in one, `b` in the other. */
interface Run {
  a: number;
  b: number;
  length: number;
}

/** A passage of the source: its offsets in UTF-16 units and its text. */
export interface SourceRange {
  start: number;
  end: number;
  quote: string;
}

/** What `passageMap` answers; every answer is null where the binding is not certain. */
export interface PassageMap {
  /** The source offset of a position inside text. */
  sourcePoint(position: number): number | null;
  /**
   * The source of a range that lies within one stretch of text, where each character
   * shown is one character written: nothing of Markdown's own is between its ends.
   */
  sourceSpan(from: number, to: number): { start: number; end: number } | null;
  /** The source a selection covers, with the Markdown marks between its ends. */
  sourceRange(from: number, to: number): SourceRange | null;
  /** The positions that show a passage of the source. */
  richRange(start: number, end: number): { from: number; to: number } | null;
  /** Whether the two readings agree, character for character. */
  readonly bound: boolean;
}

/** A node the Rich view shows as one thing, whatever its source holds. */
const ATOMS: ReadonlySet<string> = new Set([
  ...DIALECT_ATOMS,
  'html',
  'image',
  'imageReference',
  'break',
]);
const TEXTS: ReadonlySet<string> = new Set(['inlineCode', 'text', 'code']);
/** What stands for a node without text of its own (U+FFFC, the object replacement). */
const OBJECT = '￼';
const FENCE = /^ {0,3}(?:`{3,}|~{3,})[^\n]*\n/;

/**
 * The stretches `a` and `b` share, in order. The comparison is bounded (60 ms and 3,000
 * edits): past either bound it finds nothing, and the caller falls back.
 */
function commonRuns(a: string, b: string): Run[] {
  if (a === b) return [{ a: 0, b: 0, length: a.length }];
  const parts = diffChars(a, b, { timeout: 60, maxEditLength: 3000 }) ?? [];
  const runs: Run[] = [];
  let i = 0;
  let j = 0;
  for (const part of parts) {
    if (!part.added && !part.removed) runs.push({ a: i, b: j, length: part.value.length });
    if (!part.added) i += part.value.length;
    if (!part.removed) j += part.value.length;
  }
  return runs;
}

interface Piece {
  /** Where the piece begins in the flat text both readings must share. */
  flat: number;
  length: number;
}
interface RichPiece extends Piece {
  position: number;
}
interface SourcePiece extends Piece {
  start: number;
  end: number;
  atom: boolean;
}
interface Bound {
  from: number;
  to: number;
  start: number;
  end: number;
  atom: boolean;
}

/** Relate the Rich view's document to `source`, which `tree` is the parse of. */
export function passageMap(doc: ProseNode, tree: Root, source: string): PassageMap {
  let visible = '';
  let parsed = '';
  const rich: RichPiece[] = [];
  const raw: SourcePiece[] = [];
  const bounds: Bound[] = [];

  doc.descendants((node, position) => {
    if (!node.isText && !node.isLeaf) return;
    if (node.type.name === 'hr') return;
    const value = node.text ?? (node.type.name === 'hardbreak' ? '\n' : OBJECT);
    rich.push({ flat: visible.length, position, length: value.length });
    visible += value;
  });

  const walk = (node: Nodes): void => {
    if ('children' in node) {
      for (const child of node.children) walk(child);
      return;
    }
    const start = node.position?.start.offset;
    const end = node.position?.end.offset;
    if (start === undefined || end === undefined) return;
    if (ATOMS.has(node.type)) {
      raw.push({ flat: parsed.length, length: 1, start, end, atom: true });
      parsed += node.type === 'break' ? '\n' : OBJECT;
    } else if (TEXTS.has(node.type) && 'value' in node) {
      const value = node.value;
      const fragment = source.slice(start, end);
      // A fenced block's first line is its fence, even when its label repeats the code.
      const fence = node.type === 'code' ? (FENCE.exec(fragment)?.[0].length ?? 0) : 0;
      const at = fragment.indexOf(value, fence);
      const runs = at >= 0 ? [{ a: 0, b: at, length: value.length }] : commonRuns(value, fragment);
      for (const run of runs)
        raw.push({
          flat: parsed.length + run.a,
          length: run.length,
          start: start + run.b,
          end: start + run.b + run.length,
          atom: false,
        });
      parsed += value;
    }
  };
  walk(tree);

  // An uncertain binding, as of a construct only one reading knows, binds nothing.
  const bound = visible === parsed;
  if (bound) {
    let i = 0;
    let j = 0;
    while (i < rich.length && j < raw.length) {
      const r = rich[i]!;
      const s = raw[j]!;
      const from = Math.max(r.flat, s.flat);
      const to = Math.min(r.flat + r.length, s.flat + s.length);
      if (to > from)
        bounds.push({
          from: r.position + from - r.flat,
          to: r.position + to - r.flat,
          start: s.atom ? s.start : s.start + from - s.flat,
          end: s.atom ? s.end : s.start + to - s.flat,
          atom: s.atom,
        });
      if (r.flat + r.length <= s.flat + s.length) i += 1;
      if (s.flat + s.length <= r.flat + r.length) j += 1;
    }
  }

  return {
    bound,
    sourcePoint(position) {
      const found = bounds.find(
        (item) => !item.atom && item.from <= position && position <= item.to,
      );
      return found ? found.start + position - found.from : null;
    },
    sourceSpan(from, to) {
      const found = bounds.find((item) => !item.atom && item.from <= from && to <= item.to);
      if (!found) return null;
      return { start: found.start + from - found.from, end: found.start + to - found.from };
    },
    sourceRange(from, to) {
      const first = bounds.find((item) => item.to > from && item.from < to);
      const last = bounds.findLast((item) => item.from < to && item.to > from);
      if (!first || !last) return null;
      const start = first.start + (first.atom ? 0 : Math.max(0, from - first.from));
      const end = last.end - (last.atom ? 0 : Math.max(0, last.to - to));
      return { start, end, quote: source.slice(start, end) };
    },
    richRange(start, end) {
      const first = bounds.find((item) => item.end > start && item.start < end);
      const last = bounds.findLast((item) => item.start < end && item.end > start);
      if (!first || !last) return null;
      return {
        from: first.from + (first.atom ? 0 : Math.max(0, start - first.start)),
        to: last.to - (last.atom ? 0 : Math.max(0, last.end - end)),
      };
    },
  };
}

/**
 * `source` with the change from `before` to `after` applied to it, where `before` and
 * `after` are the editor's spelling of the document before and after an edit. Null when
 * the changed text is not spelled in `source` as in `before`, so the change has no certain
 * place there.
 */
export function projectEdit(before: string, after: string, source: string): string | null {
  if (before === after) return source;
  if (before === source) return after;
  let first = 0;
  while (first < before.length && first < after.length && before[first] === after[first])
    first += 1;
  let oldEnd = before.length;
  let newEnd = after.length;
  while (oldEnd > first && newEnd > first && before[oldEnd - 1] === after[newEnd - 1]) {
    oldEnd -= 1;
    newEnd -= 1;
  }
  const runs = commonRuns(before, source);
  const left =
    runs.find((run) => run.a <= first && first < run.a + run.length) ??
    runs.findLast((run) => run.a + run.length === first);
  const right = runs.findLast((run) => run.a < oldEnd && oldEnd <= run.a + run.length) ?? left;
  if (!left || !right) return null;
  const start = left.b + first - left.a;
  const end = oldEnd === first ? start : right.b + oldEnd - right.a;
  if (source.slice(start, end) !== before.slice(first, oldEnd)) return null;
  return source.slice(0, start) + after.slice(first, newEnd) + source.slice(end);
}

/**
 * `source` with the top-level blocks that differ between `before` and `after` written in
 * the editor's spelling (`serialize`), and all else as it stands: every other block, and
 * what lies between blocks, such as a link's definition, which the document does not
 * show. Null when the source's blocks are not the document's, one for one.
 */
export function replaceChangedBlocks(
  source: string,
  tree: Root,
  before: ProseNode,
  after: ProseNode,
  serialize: (doc: ProseNode) => string,
): string | null {
  const old = before.content.content;
  const next = after.content.content;
  const written = tree.children.filter((node) => node.type !== 'definition');
  if (written.length !== old.length) return null;
  let first = 0;
  while (first < old.length && first < next.length && old[first]!.eq(next[first]!)) first += 1;
  let a = old.length;
  let b = next.length;
  while (a > first && b > first && old[a - 1]!.eq(next[b - 1]!)) {
    a -= 1;
    b -= 1;
  }
  if (a === first && b === first) return source;
  const middle = next.slice(first, b);
  const replacement = middle.length
    ? serialize(after.type.create(null, middle)).replace(/\n+$/, '')
    : '';
  if (a > first) {
    // Blocks changed or went: their own characters are replaced, or go with the blank
    // lines that kept them from the next block.
    const left = written[first]!.position?.start.offset;
    let right = written[a - 1]!.position?.end.offset;
    if (left === undefined || right === undefined) return null;
    if (!replacement) {
      const following = a < written.length ? written[a]!.position?.start.offset : source.length;
      if (following === undefined || source.slice(right, following).trim()) return null;
      right = following;
    }
    return source.slice(0, left) + replacement + source.slice(right);
  }
  // Blocks came between two that stand: before the one that follows, or at the end.
  const at = first < written.length ? written[first]!.position?.start.offset : undefined;
  if (at !== undefined) return `${source.slice(0, at)}${replacement}\n\n${source.slice(at)}`;
  const body = source.replace(/\n+$/, '');
  return `${body}${body ? '\n\n' : ''}${replacement}\n`;
}
