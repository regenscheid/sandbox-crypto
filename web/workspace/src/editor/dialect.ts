// SPDX-License-Identifier: MIT
/**
 * What the workspace's own parser reads in a document beyond CommonMark, and where: its
 * formulas, its front matter and the marker lines of its theorem-like blocks (living
 * documents, LD-4).
 *
 * The editor's Rich view (richEditor.ts) reads Markdown with another parser, which knows
 * none of these. Rather than teach it rules of its own for them, which would have to
 * match the renderer's and the server's case for case (LD-9), it is told where the
 * renderer's parser found each one, and takes exactly those characters as that thing
 * (dialectSyntax.ts). So a formula is math in the Rich view where, and only where, it is
 * math in the rendered document.
 *
 * markdown-it records lines for blocks and nothing for what is inside a line. A block's
 * place comes from the block map's own records (blockmap.ts). A formula inside a
 * paragraph is placed by where its rule found it in the paragraph's text, mapped back
 * through the same records; one in a heading or a table cell, by looking for it as
 * written, in order. Every place is checked against the text there, character for
 * character, and one that does not match is left out and counted, never guessed.
 */
import type { MarkdownIt, StateInline, Token } from 'markdown-it';
import { bareTex } from '../lib/blockmap';
import { CONTAINER } from '../lib/documentrules';
import { newDocumentParser } from '../lib/markdown';
import type { MathMeta } from '../lib/mathdelimiters';
import { visible } from '../lib/text';

/** What one of the document's own blocks is. */
export type DialectKind = 'math' | 'front_matter' | 'container_open' | 'container_close';

/** A block the Rich view shows as one thing: its characters, from `start` to `end`. */
export interface DialectBlock {
  kind: DialectKind;
  start: number;
  end: number;
  /** A displayed equation's LaTeX, front matter's YAML, or a marker line as written. */
  value: string;
  /** An equation's label, or a theorem-like block's kind and label, or nothing. */
  label: string;
}

/** A formula within a line of text. */
export interface DialectSpan {
  start: number;
  end: number;
  tex: string;
  /** Displayed within its paragraph (`$$…$$`, `\[…\]`). */
  display: boolean;
}

/** A formula as the renderer reads it, placed or not. */
export interface Formula {
  tex: string;
  display: boolean;
}

export interface Dialect {
  /** By the offset of each block's first character. */
  blocks: ReadonlyMap<number, DialectBlock>;
  /** By the offset of each formula's opening delimiter. */
  spans: ReadonlyMap<number, DialectSpan>;
  /** Every formula of the document, in order. */
  formulas: readonly Formula[];
  /** The formulas whose place could not be proved. */
  unplaced: number;
}

interface Place {
  lines: [number, number];
  firsts: number[];
}
type InlineRule = (state: StateInline, silent: boolean) => boolean;

const INLINE: Record<string, boolean> = { math_inline: false, math_inline_double: true };
const OPEN = `container_${CONTAINER}_open`;

/** Note, on each formula a rule makes, where the rule found it in the text it read. */
function recordFormulas(md: MarkdownIt): void {
  const ruler = md.inline.ruler;
  for (const rule of ruler.__rules__) {
    const inner: InlineRule = rule.fn;
    rule.fn = (state, silent) => {
      const from = state.pos;
      const before = state.tokens.length;
      const found = inner(state, silent);
      // A rule first makes a token of the text before it, then its own, the last.
      const made = state.tokens.length > before ? state.tokens[state.tokens.length - 1] : undefined;
      if (found && !silent && made !== undefined && made.type in INLINE)
        made.meta = { ...(made.meta ?? {}), at: [from, state.pos] };
      return found;
    };
  }
  ruler.__cache__ = null;
}

let parser: MarkdownIt | null = null;

function placeOf(token: Token): Place | null {
  return (token.meta as { place?: Place } | null)?.place ?? null;
}

/** What `source` holds beyond CommonMark, as the renderer's parser reads it. */
export function readDialect(source: string): Dialect {
  if (parser === null) {
    parser = newDocumentParser();
    recordFormulas(parser);
  }
  const tokens = parser.parse(source, {});
  const lineStarts = [0];
  for (let index = 0; index < source.length; index += 1)
    if (source[index] === '\n') lineStarts.push(index + 1);
  const lineEnd = (line: number): number =>
    line + 1 < lineStarts.length ? lineStarts[line + 1]! - 1 : source.length;
  /** The first character of a line's own text that is not a space or a tab. */
  const firstInk = (from: number, line: number): number => {
    let position = from;
    const end = lineEnd(line);
    while (position < end && (source[position] === ' ' || source[position] === '\t')) position += 1;
    return position;
  };

  const blocks = new Map<number, DialectBlock>();
  const spans = new Map<number, DialectSpan>();
  const formulas: Formula[] = [];
  let unplaced = 0;

  const block = (kind: DialectKind, from: number, line: number, last: number, token: Token) => {
    const start = firstInk(from, line);
    const end = lineEnd(last);
    if (end <= start) return false;
    const value =
      kind === 'math'
        ? (token.markup === '$$' ? bareTex(source, token) : token.content).trim()
        : kind === 'front_matter'
          ? token.content
          : source.slice(start, end);
    const label = kind === 'math' ? token.info : kind === 'container_open' ? token.info.trim() : '';
    blocks.set(start, { kind, start, end, value, label });
    return true;
  };

  /** A formula's place, if the text there is the formula as its token writes it. */
  const span = (child: Token, start: number, end: number): boolean => {
    const close = (child.meta as MathMeta | null)?.close ?? child.markup;
    if (source.slice(start, end) !== `${child.markup}${child.content}${close}`) return false;
    spans.set(start, { start, end, tex: child.content, display: INLINE[child.type]! });
    return true;
  };

  /** Place the formulas of a paragraph's text, which is its lines' own text, trimmed. */
  const inParagraph = (token: Token, children: Token[]): void => {
    const place = placeOf(token);
    const [begin, end] = place?.lines ?? [0, 0];
    const starts: number[] = [];
    let raw = '';
    for (let line = begin; place && line < end; line += 1) {
      starts.push(raw.length);
      raw += source.slice(place.firsts[line - begin], lineEnd(line)) + (line + 1 < end ? '\n' : '');
    }
    const lead = raw.length - raw.trimStart().length;
    const known = place !== null && raw.trim() === token.content;
    /** The offset in the document of an offset in the paragraph's text. */
    const inDocument = (offset: number): number => {
      let line = starts.length - 1;
      while (line > 0 && starts[line]! > offset + lead) line -= 1;
      return place!.firsts[line]! + offset + lead - starts[line]!;
    };
    for (const child of children) {
      const at = (child.meta as { at?: [number, number] } | null)?.at;
      if (!known || !at || !span(child, inDocument(at[0]), inDocument(at[1]))) unplaced += 1;
    }
  };

  /** Place formulas by looking for each as written, in order, from `cursor.at` on. */
  const inOrder = (children: Token[], cursor: { at: number }, limit: number): void => {
    for (const child of children) {
      const close = (child.meta as MathMeta | null)?.close ?? child.markup;
      const written = `${child.markup}${child.content}${close}`;
      const found = source.indexOf(written, cursor.at);
      if (
        found < 0 ||
        found + written.length > limit ||
        !span(child, found, found + written.length)
      )
        unplaced += 1;
      else cursor.at = found + written.length;
    }
  };

  /** The block each inline text belongs to: the token that opened it, innermost last. */
  const open: Token[] = [];
  let table: { at: number; limit: number } | null = null;
  for (const token of tokens) {
    if (token.type === 'inline') {
      const children = (token.children ?? []).filter((child) => child.type in INLINE);
      for (const child of children)
        formulas.push({ tex: child.content, display: INLINE[child.type]! });
      if (children.length === 0) continue;
      const parent = open[open.length - 1];
      if (table) inOrder(children, table, table.limit);
      else if (parent?.type === 'heading_open' && parent.markup.startsWith('#') && token.map)
        inOrder(children, { at: lineStarts[token.map[0]]! }, lineEnd(token.map[0]));
      else inParagraph(token, children);
      continue;
    }
    if (token.nesting === 1) {
      open.push(token);
      if (token.type === 'table_open' && token.map && table === null)
        table = { at: lineStarts[token.map[0]]!, limit: lineEnd(token.map[1] - 1) };
      const place = placeOf(token);
      if (token.type === OPEN && place && token.map) {
        const [first, inside] = token.map;
        block('container_open', place.firsts[0]!, first, first, token);
        // The container's own map leaves out its closing marker, which `endLine` counts.
        const closed = (token.meta as { endLine?: number } | null)?.endLine === inside + 1;
        const from = place.firsts[inside - first];
        if (closed && from !== undefined) block('container_close', from, inside, inside, token);
      }
      continue;
    }
    if (token.nesting === -1) {
      if (open.pop()?.type === 'table_open' && !open.some((item) => item.type === 'table_open'))
        table = null;
      continue;
    }
    if (token.type === 'front_matter' && token.map) {
      block('front_matter', 0, 0, token.map[1] - 1, token);
    } else if (token.type === 'math_block' || token.type === 'math_block_label') {
      formulas.push({ tex: token.content, display: true });
      const place = placeOf(token);
      const placed =
        place !== null &&
        token.map !== null &&
        block('math', place.firsts[0]!, token.map[0], token.map[1] - 1, token);
      if (!placed) unplaced += 1;
    }
  }
  return { blocks, spans, formulas, unplaced };
}

/** What `readDialect` read, or why it could not. */
export interface DialectReading {
  dialect: Dialect | null;
  /** Why the renderer's parser could not read the text, when it could not; else null. */
  unread: string | null;
}

/**
 * `readDialect`, guarded as the renderer is (markdown.ts, `renderText`). An error here
 * would stop the page's update and no text on it would show, and the Rich view is where a
 * document's current revision lands. A text it cannot read has no dialect to place things
 * by, so the editor shows the Source view, which places nothing, and says why.
 */
export function tryReadDialect(source: string): DialectReading {
  try {
    return { dialect: readDialect(source), unread: null };
  } catch (error) {
    return { dialect: null, unread: visible(String(error)) };
  }
}
