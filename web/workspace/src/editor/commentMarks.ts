// SPDX-License-Identifier: MIT
/**
 * Where a revision's blocks and its comments' anchors lie in its text, for the editor's
 * Rich view: the marks it shows on commented text, and the anchor of a comment made on a
 * selection there (living documents, LD-21).
 *
 * An anchor names a block by its ID, and within it a formula by its ID or a range of the
 * block's own text, which is its lines without the markers and indentation of the blocks
 * around it. The Rich view knows places in the whole text. A block's own text is related
 * to the document's line by line: each line of it must be what its line of the document
 * ends with, and a block where that fails has no place, so no anchor is guessed.
 */
import { commentAnchor } from '../lib/commentAnchors';
import type { CommentThread, DocumentRevision } from '../lib/api';
import type { DocumentBlock } from '../lib/api-types';
import type { ReaderAnchor } from '../lib/documentSelection';
import { tryReadDialect } from './dialect';

/** A passage of the document's text, in UTF-16 units. */
export interface TextRange {
  start: number;
  end: number;
}

/** A block with where each line of its own text begins in the document. */
export interface PlacedBlock extends TextRange {
  block: DocumentBlock;
  /** For each line of the block's own text: its offset in the document and its length. */
  lines: { at: number; length: number }[];
}

/** A formula of the document, where the renderer reads it. */
interface PlacedFormula extends TextRange {
  tex: string;
}

/** What the Rich view needs of a revision to place comments in it. */
export interface Placement {
  revision: DocumentRevision;
  blocks: ReadonlyMap<string, PlacedBlock>;
  formulas: readonly PlacedFormula[];
  /** Why the text's formulas could not be read, when the parser threw; else null. Then
   * `formulas` is empty, so no formula anchor is guessed, and the editor shows the
   * Source view (DocumentEditor), where the Rich view's marks do not arise. */
  unread: string | null;
}

/** Place the blocks and formulas of `revision` in its text. */
export function placeRevision(revision: DocumentRevision): Placement {
  const text = revision.text;
  const starts = [0];
  for (let index = 0; index < text.length; index += 1)
    if (text[index] === '\n') starts.push(index + 1);
  const lineEnd = (line: number) =>
    line + 1 < starts.length ? starts[line + 1]! - 1 : text.length;
  const blocks = new Map<string, PlacedBlock>();
  for (const block of revision.blocks) {
    if (block.source === null) continue;
    const own = block.source.split('\n');
    const [first, end] = block.lines;
    if (own.length !== end - first) continue;
    const lines: PlacedBlock['lines'] = [];
    for (let index = 0; index < own.length; index += 1) {
      const line = first + index;
      const from = starts[line];
      if (from === undefined) break;
      const written = text.slice(from, lineEnd(line));
      if (!written.endsWith(own[index]!)) break;
      lines.push({ at: from + written.length - own[index]!.length, length: own[index]!.length });
    }
    if (lines.length !== own.length) continue;
    const last = lines[lines.length - 1]!;
    blocks.set(block.id, { block, lines, start: lines[0]!.at, end: last.at + last.length });
  }
  const { dialect, unread } = tryReadDialect(text);
  if (dialect === null) return { revision, blocks, formulas: [], unread };
  const formulas: PlacedFormula[] = [
    ...[...dialect.spans.values()].map((span) => ({
      start: span.start,
      end: span.end,
      tex: span.tex,
    })),
    ...[...dialect.blocks.values()]
      .filter((block) => block.kind === 'math')
      .map((block) => ({ start: block.start, end: block.end, tex: block.value })),
  ].sort((a, b) => a.start - b.start);
  return { revision, blocks, formulas, unread };
}

/** The document offset of an offset in a block's own text. */
function inDocument(placed: PlacedBlock, offset: number): number | null {
  let before = 0;
  for (const line of placed.lines) {
    if (offset <= before + line.length) return line.at + offset - before;
    before += line.length + 1;
  }
  return null;
}

/** The offset in a block's own text of a document offset, or null in a marker or outside. */
function inBlock(placed: PlacedBlock, offset: number): number | null {
  let before = 0;
  for (const line of placed.lines) {
    if (offset >= line.at && offset <= line.at + line.length) return before + offset - line.at;
    before += line.length + 1;
  }
  return null;
}

/** UTF-16 units for a count of code points from the start of `text`. */
function units(text: string, codePoints: number): number {
  let index = 0;
  for (let count = 0; count < codePoints && index < text.length; count += 1)
    index += text.codePointAt(index)! > 0xffff ? 2 : 1;
  return index;
}

/** The formulas that lie in a block, in order: the block's own, as its map lists them. */
function formulasIn(placement: Placement, placed: PlacedBlock): PlacedFormula[] {
  return placement.formulas.filter((item) => item.start >= placed.start && item.end <= placed.end);
}

/** A mark for the Rich view: the text a comment thread is on. */
export interface CommentMark extends TextRange {
  id: string;
  /** The thread is on its whole block, not on words or a formula of it. */
  whole: boolean;
}

/**
 * Where an open thread is in the revision's text, or null: when it is resolved, when its
 * text changed or went since it was made (the thread itself shows that), or when its
 * place cannot be proved.
 */
export function threadMark(placement: Placement, thread: CommentThread): CommentMark | null {
  if (thread.status !== 'open') return null;
  const status = thread.attachment.status;
  if (status !== 'current' && status !== 'moved') return null;
  const placed = placement.blocks.get(thread.anchor.block);
  if (!placed) return null;
  const own = placed.block.source ?? '';
  const id = thread.thread_id;
  if (thread.anchor.kind === 'block')
    return { id, start: placed.start, end: placed.end, whole: true };
  if (thread.anchor.kind === 'math') {
    const index = placed.block.math.findIndex((span) => span.id === thread.anchor.math);
    const formula = formulasIn(placement, placed)[index];
    return formula ? { id, start: formula.start, end: formula.end, whole: false } : null;
  }
  const from = thread.attachment.start ?? thread.anchor.start;
  const to = thread.attachment.end ?? thread.anchor.end;
  if (from === null || to === null || from === undefined || to === undefined) return null;
  const start = inDocument(placed, units(own, from));
  const end = inDocument(placed, units(own, to));
  if (start === null || end === null || end <= start) return null;
  return { id, start, end, whole: false };
}

/**
 * The anchor of a comment on the passage `range` of the revision's text: the formula it
 * is, the words it covers where they occur once in their block, or else their block, with
 * why. Null when the passage does not lie within one block.
 */
export function selectionAnchor(placement: Placement, range: TextRange): ReaderAnchor | null {
  const { revision } = placement;
  let placed: PlacedBlock | null = null;
  for (const item of placement.blocks.values()) {
    if (item.start > range.start || item.end < range.end) continue;
    if (placed === null || item.block.depth >= placed.block.depth) placed = item;
  }
  if (placed === null) return null;
  const origin = {
    documentId: revision.document.document_id,
    revision: revision.revision.number,
    block: placed.block.id,
  };
  const formulas = formulasIn(placement, placed);
  const index = formulas.findIndex((item) => item.start === range.start && item.end === range.end);
  const span = index < 0 ? undefined : placed.block.math[index];
  if (span) return { ...origin, kind: 'math', math: span.id, quote: '', note: '' };
  const from = inBlock(placed, range.start);
  const to = inBlock(placed, range.end);
  if (from !== null && to !== null && to > from) {
    const quote = (placed.block.source ?? '').slice(from, to);
    try {
      commentAnchor(revision, placed.block.id, 'range', '', quote);
      return { ...origin, kind: 'range', math: '', quote, note: '' };
    } catch {
      // The words occur again in their block, or are too many for a range.
    }
  }
  return {
    ...origin,
    kind: 'block',
    math: '',
    quote: '',
    note: 'The selected text does not match a unique source range, so the comment will attach to this block.',
  };
}
