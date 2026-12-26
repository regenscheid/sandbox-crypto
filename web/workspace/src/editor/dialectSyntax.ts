// SPDX-License-Identifier: MIT
/**
 * The document's own constructs, for the Rich view's parser: formulas, front matter and
 * the marker lines of theorem-like blocks, taken where the renderer's parser found them
 * (dialect.ts), never by rules of this parser's own.
 *
 * The Rich view parses Markdown with micromark, through remark. Two constructs are added
 * to it, one for whole blocks and one for formulas within text. Each asks, at the
 * character where it is tried, whether the renderer found one of the document's own
 * things beginning exactly there, and if so takes its characters, to its last, as that
 * thing. Markdown inside is never read: a `*` in a formula is no emphasis, and a line of
 * a displayed equation that begins with `+` or `-` starts no list. Nothing else of the
 * dialect is read: raw HTML is text here too, as in the renderer.
 */
import type { CompileContext, Extension as FromMarkdown, Token } from 'mdast-util-from-markdown';
import type { Options as ToMarkdown } from 'mdast-util-to-markdown';
import type {
  Code,
  Construct,
  Effects,
  Extension as Syntax,
  State,
  TokenizeContext,
} from 'micromark-util-types';
import type { Dialect } from './dialect';

declare module 'micromark-util-types' {
  interface TokenTypeMap {
    documentBlock: 'documentBlock';
    documentSpan: 'documentSpan';
    documentChunk: 'documentChunk';
  }
}

/** A formula within text; `display` when it is shown displayed in its paragraph. */
export interface InlineMathNode {
  type: 'inlineMath';
  value: string;
  data: { display: boolean };
}
/** A displayed equation, with its label when it has one. */
export interface MathNode {
  type: 'math';
  value: string;
  meta: string | null;
}
/** Front matter: its YAML, without the marker lines. */
export interface YamlNode {
  type: 'yaml';
  value: string;
}
/** A marker line of a theorem-like block, as written; `label` names the block it opens. */
export interface ContainerMarkerNode {
  type: 'containerMarker';
  value: string;
  data: { open: boolean; label: string };
}
export type DialectNode = InlineMathNode | MathNode | YamlNode | ContainerMarkerNode;

/** The node types above, which stand for all of their source (sourceMap.ts). */
export const DIALECT_ATOMS: readonly string[] = ['inlineMath', 'math', 'yaml', 'containerMarker'];

/**
 * What the parse in progress reads. A parse is synchronous, so the parser's own wrapper
 * sets this before each one (richEditor.ts), and the constructs read it. It is null while
 * the document is written, when the preset parses what it wrote without that wrapper.
 */
export interface Reading {
  dialect: Dialect | null;
  /** Why the renderer's parser could not read the text, when that is why `dialect` is
   * null; null when nothing was read for another reason, as while a document is written. */
  unread: string | null;
}

/** micromark's codes for a line ending: a carriage return, a line feed, or both. */
const lineEnding = (code: Code): boolean => code !== null && code < -2;

function blockConstruct(reading: Reading): Construct {
  function tokenize(this: TokenizeContext, effects: Effects, ok: State, nok: State): State {
    const at = (): number => this.now().offset;
    const interrupting = (): boolean => this.interrupt === true;
    let end = 0;
    const line: State = (code) => {
      if (code === null || at() >= end) {
        effects.exit('documentBlock');
        return ok(code);
      }
      if (lineEnding(code)) {
        effects.enter('lineEnding');
        effects.consume(code);
        effects.exit('lineEnding');
        return line;
      }
      effects.enter('documentChunk');
      return chunk(code);
    };
    const chunk: State = (code) => {
      if (code === null || lineEnding(code) || at() >= end) {
        effects.exit('documentChunk');
        return line(code);
      }
      effects.consume(code);
      return chunk;
    };
    return (code) => {
      const block = reading.dialect?.blocks.get(at());
      if (block === undefined) return nok(code);
      // Asked only whether a paragraph ends here: it does, since a block begins.
      if (interrupting()) return ok(code);
      end = block.end;
      effects.enter('documentBlock');
      return line(code);
    };
  }
  // Concrete: no list or quote can begin on a line inside it.
  return { name: 'documentBlock', concrete: true, tokenize };
}

function spanConstruct(reading: Reading): Construct {
  function tokenize(this: TokenizeContext, effects: Effects, ok: State, nok: State): State {
    const at = (): number => this.now().offset;
    let end = 0;
    const between: State = (code) => {
      if (at() >= end) {
        effects.exit('documentSpan');
        return ok(code);
      }
      // The text ends before the formula does: this parser reads the lines otherwise.
      if (code === null) return nok(code);
      if (lineEnding(code)) {
        effects.enter('lineEnding');
        effects.consume(code);
        effects.exit('lineEnding');
        return between;
      }
      effects.enter('documentChunk');
      return chunk(code);
    };
    const chunk: State = (code) => {
      if (code === null || lineEnding(code) || at() >= end) {
        effects.exit('documentChunk');
        return between(code);
      }
      effects.consume(code);
      return chunk;
    };
    return (code) => {
      const span = reading.dialect?.spans.get(at());
      if (span === undefined) return nok(code);
      end = span.end;
      effects.enter('documentSpan');
      return between(code);
    };
  }
  return { name: 'documentSpan', tokenize };
}

const DOLLAR = 36;
const BACKSLASH = 92;
const DASH = 45;
const COLON = 58;

/** The constructs, and raw HTML off: tags are text, as the renderer shows them. */
export function dialectSyntax(reading: Reading): Syntax {
  const block = blockConstruct(reading);
  const span = spanConstruct(reading);
  return {
    flow: { [DOLLAR]: block, [BACKSLASH]: block, [DASH]: block, [COLON]: block },
    text: { [DOLLAR]: span, [BACKSLASH]: span },
    disable: { null: ['htmlFlow', 'htmlText'] },
  };
}

/** The syntax tree's nodes for what the constructs took. */
export function dialectFromMarkdown(reading: Reading): FromMarkdown {
  function enterSpan(this: CompileContext, token: Token): void {
    const span = reading.dialect?.spans.get(token.start.offset);
    const node: InlineMathNode = {
      type: 'inlineMath',
      value: span?.tex ?? '',
      data: { display: span?.display ?? false },
    };
    this.enter(node as never, token);
  }
  function enterBlock(this: CompileContext, token: Token): void {
    const block = reading.dialect?.blocks.get(token.start.offset);
    // A block this parser ended early, as where a list item began inside it, holds
    // only the text it took: its formula then differs from the renderer's, which shows.
    const whole = block !== undefined && token.end.offset === block.end;
    const value = whole ? block.value : this.sliceSerialize(token);
    let node: DialectNode;
    if (block?.kind === 'front_matter') node = { type: 'yaml', value };
    else if (block?.kind === 'container_open' || block?.kind === 'container_close')
      node = {
        type: 'containerMarker',
        value: this.sliceSerialize(token),
        data: { open: block.kind === 'container_open', label: block.label },
      };
    else node = { type: 'math', value, meta: (whole && block.label) || null };
    this.enter(node as never, token);
  }
  function exit(this: CompileContext, token: Token): void {
    this.exit(token);
  }
  return {
    enter: { documentSpan: enterSpan, documentBlock: enterBlock },
    exit: { documentSpan: exit, documentBlock: exit },
  };
}

/** Constructs in which a character is already literal (mdast-util-to-markdown's list). */
const LITERAL = [
  'autolink',
  'destinationLiteral',
  'destinationRaw',
  'reference',
  'titleQuote',
  'titleApostrophe',
] as const;

/**
 * How the nodes are written, and what must be escaped in text so that it stays text: a
 * dollar sign, the backslash of a display environment, and three colons that begin a line.
 */
export const dialectToMarkdown: ToMarkdown = {
  unsafe: [
    { character: '$', inConstruct: 'phrasing', notInConstruct: [...LITERAL] },
    { character: '\\', after: 'begin\\{', inConstruct: 'phrasing', notInConstruct: [...LITERAL] },
    { atBreak: true, character: ':', after: '::' },
  ],
  handlers: {
    inlineMath: (node: InlineMathNode) =>
      node.data.display ? `$$${node.value}$$` : `$${node.value}$`,
    math: (node: MathNode) => `$$\n${node.value}\n$$${node.meta ? ` (${node.meta})` : ''}`,
    yaml: (node: YamlNode) => `---\n${node.value}\n---`,
    containerMarker: (node: ContainerMarkerNode) => node.value,
  } as never,
};
