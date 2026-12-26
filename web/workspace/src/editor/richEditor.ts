// SPDX-License-Identifier: MIT
/**
 * The document editor's Rich view: a living document's Markdown, edited as it reads.
 *
 * The draft stays Markdown, and the server still takes it as a source edit (living
 * documents, LD-13). This view is Milkdown, ProseMirror over a remark syntax tree, laid
 * over that text: it shows the draft as a document, and writes each edit back as the
 * smallest change to the source that gives the document the editor holds (sourceMap.ts),
 * so that a save touches only the blocks the user changed. Where no such change can be
 * proved, the edit is refused and the Source view is named, never a guess saved.
 *
 * What it shows was written by agents as well as the user, so it is untrusted, and the
 * renderer's rules hold here too (workspace, "showing untrusted text"):
 *
 * - raw HTML is text; an image is its description and address, never loaded; a link is
 *   its text with its address in a tooltip, and is never followed from here;
 * - formulas are the ones the renderer's own parser reads, where it reads them
 *   (dialect.ts), drawn by the renderer's KaTeX with its settings, limits and macros
 *   (`renderFormulaAlone`), a go at a time;
 * - GitHub's additions are the renderer's alone: tables and double-tilde strikethrough.
 *   Bare addresses, task lists and footnotes stay text.
 *
 * Adapted from the owner's cscience-crypto (`native/editor/writing-editor.js`, MIT).
 */
import {
  Editor,
  commandsCtx,
  defaultValueCtx,
  editorStateOptionsCtx,
  editorViewCtx,
  editorViewOptionsCtx,
  prosePluginsCtx,
  remarkCtx,
  rootCtx,
  schemaCtx,
  serializerCtx,
} from '@milkdown/core';
import { history } from '@milkdown/plugin-history';
import {
  commonmark,
  imageSchema,
  linkSchema,
  remarkPreserveEmptyLinePlugin,
  syncHeadingIdPlugin,
  toggleEmphasisCommand,
  toggleInlineCodeCommand,
  toggleStrongCommand,
  turnIntoTextCommand,
  wrapInBlockquoteCommand,
  wrapInBulletListCommand,
  wrapInHeadingCommand,
  wrapInOrderedListCommand,
} from '@milkdown/preset-commonmark';
import {
  autoInsertSpanPlugin,
  commands as tableCommands,
  insertTableInputRule,
  keepTableAlignPlugin,
  strikethroughAttr,
  strikethroughInputRule,
  strikethroughKeymap,
  strikethroughSchema,
  tableCellSchema,
  tableEditingPlugin,
  tableHeaderRowSchema,
  tableHeaderSchema,
  tableKeymap,
  tablePasteRule,
  tableRowSchema,
  tableSchema,
} from '@milkdown/preset-gfm';
import { InputRule } from '@milkdown/prose/inputrules';
import { Fragment, type Attrs, type Node as ProseNode } from '@milkdown/prose/model';
import {
  EditorState,
  NodeSelection,
  Selection,
  TextSelection,
  type Transaction,
} from '@milkdown/prose/state';
import { ReplaceStep } from '@milkdown/prose/transform';
import { Decoration, DecorationSet, type EditorView, type NodeView } from '@milkdown/prose/view';
import { ParserState, type MarkdownNode } from '@milkdown/transformer';
import { $inputRule, $nodeSchema, $remark, $view, callCommand } from '@milkdown/utils';
import type { Root } from 'mdast';
import {
  gfmStrikethroughFromMarkdown,
  gfmStrikethroughToMarkdown,
} from 'mdast-util-gfm-strikethrough';
import { gfmTableFromMarkdown, gfmTableToMarkdown } from 'mdast-util-gfm-table';
import { gfmStrikethrough } from 'micromark-extension-gfm-strikethrough';
import { gfmTable } from 'micromark-extension-gfm-table';
import type { Processor } from 'unified';
import type { MacroSet } from '../lib/macros';
import { renderFormulaAlone, whenMathTime } from '../lib/markdown';
import { MAX_RICH_SOURCE, type FormatName } from '../lib/richDraft';
import { tryReadDialect, type Dialect } from './dialect';
import {
  dialectFromMarkdown,
  dialectSyntax,
  dialectToMarkdown,
  type ContainerMarkerNode,
  type InlineMathNode,
  type MathNode,
  type Reading,
  type YamlNode,
} from './dialectSyntax';
import {
  passageMap,
  projectEdit,
  replaceChangedBlocks,
  type PassageMap,
  type SourceRange,
} from './sourceMap';
import './richEditor.css';

export interface Equation {
  value: string;
  display: boolean;
}

/** How far the view's formulas are the renderer's. */
export interface Fidelity {
  /** The formulas the renderer reads in the draft. */
  formulas: number;
  /** Those the view does not show as that formula. */
  differing: number;
}

export interface RichCallbacks {
  /** The draft after an edit made here. */
  onChange(source: string): void;
  /** An edit was refused, and why. */
  onError(message: string): void;
  /** The selection or the document changed. */
  onSelect(): void;
  /** The user asked to edit a formula: the one at `at` they clicked, else the selected one. */
  onEquation(at?: number): void;
  /** The macros formulas render with (LD-28). */
  macros(): MacroSet;
  /** The user chose marked text: the comment thread it belongs to. */
  onThread?(id: string): void;
  /**
   * Draw the recorded file a path image names, the `nth` such image of that path, in the
   * place the returned function is given, which returns what takes it away again; null
   * when the path names no file to draw, and the image shows as its description.
   */
  figure?(path: string, nth: number, alt: string): Draw | null;
  /**
   * Draw a `vega-lite` chart below its text, given the charts written before it, whose
   * data comes first; null when charts are not drawn.
   */
  chart?(source: string, earlier: readonly string[]): Draw | null;
}

/** Draws into a place, and returns what removes the drawing. */
export type Draw = (target: HTMLElement) => () => void;

/** Text a comment thread is on, in the source; `active` for the thread being read. */
export interface Mark {
  id: string;
  start: number;
  end: number;
  whole: boolean;
}

export interface RichEditor {
  /** Show another text, as after an edit of the source or a newer revision. */
  setSource(value: string): void;
  /**
   * Check what was typed since typing last rested, now: after it, the draft given to
   * `onChange` reads as the document shown. A save calls it first.
   */
  flush(): void;
  /** The passage of the source the selection covers, or null without a selection. */
  selection(): SourceRange | null;
  /**
   * Select what shows a passage of the source; a caret when the passage is empty. With
   * `show`, the view takes the focus, so the selection is seen and scrolled to.
   */
  selectRange(start: number, end: number, show?: boolean): void;
  format(name: FormatName, level?: number): void;
  /** The formula at `at`, or else the selected one, when there is one. */
  equation(at?: number): Equation | null;
  /** Where that formula is drawn, in the window. */
  equationBox(at?: number): DOMRect | null;
  /** Put a formula in place of the one at `at`, while it is there, or of the selection: a
   * form opened on a formula edits that formula wherever the caret has gone since. */
  insertEquation(value: string, display: boolean, at?: number): void;
  /** Put text in place of the selection, as typing it does. */
  insertText(text: string): void;
  setEditable(editable: boolean): void;
  /**
   * Mark the text of comment threads, the `active` one more strongly. The marks are
   * places in the source the view was last given or made, and show while that stands.
   */
  setMarks(marks: readonly Mark[], active: string | null): void;
  fidelity(): Fidelity;
  focus(): void;
  destroy(): Promise<void>;
}

const LINK = /^(?:https?:\/\/|mailto:)/i;
/** What stands, in the text an input rule reads, for a node that is not text (U+FFFC). */
const OBJECT = '\uFFFC';
const FORMULAS: ReadonlySet<string> = new Set(['inlineMath', 'math']);
/** Blocks the view shows and does not edit. */
const SHOWN_ONLY: ReadonlySet<string> = new Set(['frontMatter', 'containerMarker']);

/** The plugins left out of the presets, each for a reason given where it is used. */
function without<T>(list: readonly T[], ...left: readonly (readonly T[])[]): T[] {
  const out = new Set(left.flat());
  return list.filter((item) => !out.has(item));
}

// An image is never loaded: text here cannot make the browser ask for an address.
const inertImage = imageSchema.extendSchema((prev) => (ctx) => ({
  ...prev(ctx),
  draggable: false,
  toDOM: (node) => [
    'span',
    {
      class: 'rich-image',
      title: String(node.attrs.src),
      'data-src': String(node.attrs.src),
      'data-alt': String(node.attrs.alt),
      'data-title': String(node.attrs.title),
    },
    `image: ${String(node.attrs.alt || node.attrs.src)}`,
  ],
  parseDOM: [
    {
      tag: 'span.rich-image[data-src]',
      getAttrs: (dom) => ({
        src: dom.getAttribute('data-src') ?? '',
        alt: dom.getAttribute('data-alt') ?? '',
        title: dom.getAttribute('data-title') ?? '',
      }),
    },
  ],
}));

// A link has no address to follow here; an address the renderer would refuse is marked.
const inertLink = linkSchema.extendSchema((prev) => (ctx) => ({
  ...prev(ctx),
  toDOM: (mark) => {
    const href = String(mark.attrs.href ?? '');
    const admitted = LINK.test(href.trim());
    return [
      'a',
      {
        class: admitted ? 'rich-link' : 'rich-link rich-link-refused',
        title: admitted ? href : `Not a link in the document: ${href}`,
        'data-href': href,
        'data-title': mark.attrs.title === null ? '' : String(mark.attrs.title),
      },
      0,
    ];
  },
  parseDOM: [
    {
      tag: 'a.rich-link[data-href]',
      getAttrs: (dom) => ({
        href: dom.getAttribute('data-href') ?? '',
        title: dom.getAttribute('data-title') || null,
      }),
    },
    // Pasted from elsewhere: the address is kept as text of the link, never followed.
    {
      tag: 'a[href]',
      getAttrs: (dom) => ({
        href: dom.getAttribute('href') ?? '',
        title: dom.getAttribute('title'),
      }),
    },
  ],
}));

/** How many images of `path` come before `position` in the document. */
function imagesBefore(doc: ProseNode, position: number, path: string): number {
  let count = 0;
  doc.nodesBetween(0, Math.min(position, doc.content.size), (node, at) => {
    if (node.type.name === 'image' && at < position && node.attrs.src === path) count += 1;
    return !node.isTextblock || at < position;
  });
  return count;
}

/**
 * An image: its description and address, never loaded from here, or, where it names a
 * recorded file of the project, that file as the renderer draws it (`figure`).
 */
class ImageView implements NodeView {
  readonly dom: HTMLElement;
  private remove: (() => void) | null = null;

  constructor(
    private node: ProseNode,
    private readonly nth: () => number,
    private readonly figure: RichCallbacks['figure'],
  ) {
    this.dom = document.createElement('span');
    this.dom.contentEditable = 'false';
    this.draw();
  }

  private draw(): void {
    this.remove?.();
    this.remove = null;
    const src = String(this.node.attrs.src);
    const alt = String(this.node.attrs.alt);
    this.dom.replaceChildren();
    this.dom.title = src;
    const draw = this.figure?.(src, this.nth(), alt) ?? null;
    this.dom.className = draw ? 'rich-figure' : 'rich-image';
    if (draw) this.remove = draw(this.dom);
    else this.dom.textContent = `image: ${alt || src}`;
  }

  update(node: ProseNode): boolean {
    if (node.type !== this.node.type) return false;
    const changed = !node.sameMarkup(this.node);
    this.node = node;
    if (changed) this.draw();
    return true;
  }

  ignoreMutation(): boolean {
    return true;
  }

  // A drawn file's own controls take their clicks.
  stopEvent(event: Event): boolean {
    return event.target instanceof Element && event.target.closest('a, button, iframe') !== null;
  }

  destroy(): void {
    this.remove?.();
  }
}

const inlineMath = $nodeSchema('inlineMath', () => ({
  group: 'inline',
  inline: true,
  atom: true,
  selectable: true,
  marks: '',
  attrs: { value: { default: '' }, display: { default: false } },
  toDOM: (node) => [
    'span',
    {
      class: 'rich-formula',
      'data-tex': String(node.attrs.value),
      'data-display': String(node.attrs.display),
    },
  ],
  parseDOM: [
    {
      tag: 'span.rich-formula[data-tex]',
      getAttrs: (dom) => ({
        value: dom.getAttribute('data-tex') ?? '',
        display: dom.getAttribute('data-display') === 'true',
      }),
    },
  ],
  leafText: (node) =>
    node.attrs.display ? `$$${String(node.attrs.value)}$$` : `$${String(node.attrs.value)}$`,
  parseMarkdown: {
    match: (node) => node.type === 'inlineMath',
    runner: (state, node, type) => {
      const math = node as unknown as InlineMathNode;
      state.addNode(type, { value: math.value, display: math.data.display });
    },
  },
  toMarkdown: {
    match: (node) => node.type.name === 'inlineMath',
    runner: (state, node) => {
      state.addNode('inlineMath', undefined, String(node.attrs.value), {
        data: { display: Boolean(node.attrs.display) },
      });
    },
  },
}));

const displayMath = $nodeSchema('math', () => ({
  group: 'block',
  atom: true,
  selectable: true,
  attrs: { value: { default: '' }, label: { default: '' } },
  toDOM: (node) => [
    'div',
    {
      class: 'rich-formula',
      'data-tex': String(node.attrs.value),
      'data-label': String(node.attrs.label),
    },
  ],
  parseDOM: [
    {
      tag: 'div.rich-formula[data-tex]',
      getAttrs: (dom) => ({
        value: dom.getAttribute('data-tex') ?? '',
        label: dom.getAttribute('data-label') ?? '',
      }),
    },
  ],
  leafText: (node) => `$$\n${String(node.attrs.value)}\n$$`,
  parseMarkdown: {
    match: (node) => node.type === 'math',
    runner: (state, node, type) => {
      const math = node as unknown as MathNode;
      state.addNode(type, { value: math.value, label: math.meta ?? '' });
    },
  },
  toMarkdown: {
    match: (node) => node.type.name === 'math',
    runner: (state, node) => {
      state.addNode('math', undefined, String(node.attrs.value), {
        meta: String(node.attrs.label) || null,
      });
    },
  },
}));

// Front matter is YAML, and has no rich form: it is shown, and edited in the Source view.
const frontMatter = $nodeSchema('frontMatter', () => ({
  group: 'block',
  atom: true,
  selectable: true,
  attrs: { value: { default: '' } },
  toDOM: (node) => [
    'div',
    { class: 'rich-front-matter', 'data-value': String(node.attrs.value) },
    ['span', { class: 'rich-note' }, 'Front matter · edit it in Source'],
    ['pre', {}, String(node.attrs.value)],
  ],
  parseDOM: [
    {
      tag: 'div.rich-front-matter[data-value]',
      getAttrs: (dom) => ({ value: dom.getAttribute('data-value') ?? '' }),
    },
  ],
  parseMarkdown: {
    match: (node) => node.type === 'yaml',
    runner: (state, node, type) => {
      state.addNode(type, { value: (node as unknown as YamlNode).value });
    },
  },
  toMarkdown: {
    match: (node) => node.type.name === 'frontMatter',
    runner: (state, node) => {
      state.addNode('yaml', undefined, String(node.attrs.value));
    },
  },
}));

/** A theorem-like block's heading, as the renderer words it: "Lemma (bound)." */
function theoremHead(label: string): string {
  const [kind = '', ...rest] = label.split(' ');
  const name = rest.join(' ').trim();
  return `${kind.charAt(0).toUpperCase()}${kind.slice(1)}${name ? ` ${name}` : ''}.`;
}

// A theorem-like block's marker lines stand at its start and end; what is between them
// is edited as any other text.
const containerMarker = $nodeSchema('containerMarker', () => ({
  group: 'block',
  atom: true,
  selectable: true,
  attrs: { value: { default: ':::' }, open: { default: false }, label: { default: '' } },
  toDOM: (node) => [
    'div',
    {
      class: node.attrs.open ? 'rich-theorem rich-theorem-head' : 'rich-theorem rich-theorem-end',
      title: String(node.attrs.value),
      'data-value': String(node.attrs.value),
      'data-open': String(node.attrs.open),
      'data-label': String(node.attrs.label),
    },
    node.attrs.open ? theoremHead(String(node.attrs.label)) : '',
  ],
  parseDOM: [
    {
      tag: 'div.rich-theorem[data-value]',
      getAttrs: (dom) => ({
        value: dom.getAttribute('data-value') ?? ':::',
        open: dom.getAttribute('data-open') === 'true',
        label: dom.getAttribute('data-label') ?? '',
      }),
    },
  ],
  parseMarkdown: {
    match: (node) => node.type === 'containerMarker',
    runner: (state, node, type) => {
      const marker = node as unknown as ContainerMarkerNode;
      state.addNode(type, {
        value: marker.value,
        open: marker.data.open,
        label: marker.data.label,
      });
    },
  },
  toMarkdown: {
    match: (node) => node.type.name === 'containerMarker',
    runner: (state, node) => {
      state.addNode('containerMarker', undefined, String(node.attrs.value), {
        data: { open: Boolean(node.attrs.open), label: String(node.attrs.label) },
      });
    },
  },
}));

// Typing a formula between dollars makes it one, as the renderer would read it: no space
// just inside either dollar.
const inlineRule = $inputRule(
  () =>
    new InputRule(
      /(?:^|[^\\$])(\$((?:\\.|[^\s\\$])(?:\\.|[^$\n])*?)\$)$/,
      (state, match, start, end) => {
        const [whole, written = '', tex = ''] = match;
        const from = start + whole.length - written.length;
        if (state.doc.resolve(from).parent.type.spec.code || /\s$/.test(tex)) return null;
        // Only text may lie between the dollars: another formula there stays its own.
        if (tex.includes(OBJECT)) return null;
        const type = state.schema.nodes.inlineMath;
        return type ? state.tr.replaceWith(from, end, type.create({ value: tex })) : null;
      },
    ),
);
const displayRule = $inputRule(
  () =>
    new InputRule(/^\$\$(.+?)\$\$$/, (state, match, start, end) => {
      const type = state.schema.nodes.math;
      if (!type || state.doc.resolve(start).parent.type.name !== 'paragraph') return null;
      return state.tr.replaceRangeWith(start, end, type.create({ value: (match[1] ?? '').trim() }));
    }),
);

const COMMANDS = {
  bold: toggleStrongCommand,
  italic: toggleEmphasisCommand,
  code: toggleInlineCodeCommand,
  heading: wrapInHeadingCommand,
  paragraph: turnIntoTextCommand,
  bullets: wrapInBulletListCommand,
  numbers: wrapInOrderedListCommand,
  quote: wrapInBlockquoteCommand,
} as const;

/** A formula, drawn by the renderer: again when its LaTeX changes, or its go comes. */
class FormulaView implements NodeView {
  readonly dom: HTMLElement;
  private waiting: (() => void) | null = null;

  constructor(
    private node: ProseNode,
    private readonly macros: () => MacroSet,
  ) {
    this.dom = document.createElement(node.type.name === 'math' ? 'div' : 'span');
    this.dom.className = 'rich-formula';
    this.dom.title = 'Click to edit the formula';
    this.draw();
  }

  private draw(): void {
    this.waiting?.();
    this.waiting = null;
    const { node } = this;
    const block = node.type.name === 'math';
    const tex = String(node.attrs.value);
    this.dom.dataset.tex = tex;
    if (block) this.dom.dataset.label = String(node.attrs.label);
    else this.dom.dataset.display = String(node.attrs.display);
    const { html, unfinished } = renderFormulaAlone(
      {
        tex,
        display: block || Boolean(node.attrs.display),
        label: block ? String(node.attrs.label) : '',
      },
      this.macros(),
    );
    // markdown.ts's HTML, which escapes all of the formula and is what every text shows.
    this.dom.innerHTML = html;
    if (unfinished) this.waiting = whenMathTime(() => this.draw());
  }

  update(node: ProseNode): boolean {
    if (node.type !== this.node.type) return false;
    const changed = !node.sameMarkup(this.node);
    this.node = node;
    if (changed) this.draw();
    return true;
  }

  ignoreMutation(): boolean {
    return true;
  }

  destroy(): void {
    this.waiting?.();
  }
}

/**
 * A document without its blank paragraphs, which Markdown cannot say: the paragraph a
 * new line opens is in the editor before anything is typed in it, and in the source only
 * once it holds text. A list item keeps its first paragraph, which it must have, and
 * nothing is left without a block.
 */
function solid(node: ProseNode): ProseNode {
  if (node.isTextblock || node.isLeaf || node.type.name === 'table') return node;
  const kept: ProseNode[] = [];
  let changed = false;
  node.forEach((child, _offset, index) => {
    const blank = child.type.name === 'paragraph' && child.content.size === 0;
    if (blank && !(node.type.name === 'list_item' && index === 0)) {
      changed = true;
      return;
    }
    const next = solid(child);
    if (next !== child) changed = true;
    kept.push(next);
  });
  if (!changed || (kept.length === 0 && node.type.name !== 'doc')) return node;
  return node.copy(Fragment.fromArray(kept));
}

/** Attributes without which of Markdown's markers a list or a mark is written with. */
const unmarked = ({ marker, delimiter, ...attrs }: Attrs): Attrs => attrs;

/**
 * A document as Markdown is read, to compare it with another. Left out is what Markdown
 * does not keep, or can write in more ways than one: the spaces that end a block or a line
 * of one, and those that begin the next line (typing puts one there before the word that
 * follows it, and the source that holds it reads without it), and the markers of lists
 * and marks, such as `-` or `*` for a list.
 */
function asRead(node: ProseNode): ProseNode {
  if (node.isLeaf || node.type.spec.code) return node;
  const soft = (item: ProseNode | null) => item?.type.name === 'hardbreak' && item.attrs.isInline;
  const kept: ProseNode[] = [];
  node.forEach((child, _offset, index) => {
    if (!node.isTextblock) {
      kept.push(asRead(child));
      return;
    }
    const marks = child.marks.map((mark) => mark.type.create(unmarked(mark.attrs)));
    if (!child.isText) {
      kept.push(child.mark(marks));
      return;
    }
    let text = child.text ?? '';
    if (index === 0 || soft(node.child(index - 1))) text = text.replace(/^[ \t]+/, '');
    if (index === node.childCount - 1 || soft(node.child(index + 1)))
      text = text.replace(/[ \t]+$/, '');
    if (text) kept.push(child.type.schema.text(text, marks));
  });
  return node.type.create(unmarked(node.attrs), kept);
}

/** A chart below its text: drawn once for the same text in the same place among charts. */
function chartWidget(position: number, source: string, nth: number, draw: Draw): Decoration {
  const removals = new WeakMap<Node, () => void>();
  return Decoration.widget(
    position,
    () => {
      const place = document.createElement('div');
      place.className = 'rich-chart';
      place.contentEditable = 'false';
      removals.set(place, draw(place));
      return place;
    },
    {
      key: `chart:${nth}:${source}`,
      side: 1,
      ignoreSelection: true,
      destroy: (node) => removals.get(node)?.(),
    },
  );
}

interface Read {
  tree: Root;
  doc: ProseNode;
  dialect: Dialect;
}

/** A document and the source that reads as it, with where each character lies. */
interface Settled {
  doc: ProseNode;
  source: string;
  map: PassageMap | null;
}

/**
 * Text typed since the document last settled: in the settled document it replaces the
 * range `from` to `to`, which lies within one stretch of text, and in the settled source
 * the same characters, `start` to `end`.
 */
interface Typed {
  from: number;
  to: number;
  start: number;
  end: number;
  text: string;
}

/** The selection a document opens with: a caret in its first text, not a block selected. */
function firstCaret(doc: ProseNode): Selection {
  return Selection.findFrom(doc.resolve(0), 1, true) ?? Selection.atStart(doc);
}

/** A transaction that only puts text in place of a range, as typing and erasing do. */
function textChange(transaction: Transaction): { from: number; to: number; text: string } | null {
  const step = transaction.steps.length === 1 ? transaction.steps[0] : null;
  if (!(step instanceof ReplaceStep)) return null;
  const { slice } = step;
  if (slice.openStart !== 0 || slice.openEnd !== 0) return null;
  let text = '';
  let plain = true;
  slice.content.forEach((node) => {
    if (node.isText) text += node.text ?? '';
    else plain = false;
  });
  return plain ? { from: step.from, to: step.to, text } : null;
}

/** How long typing rests before what was typed is checked against the source. */
const SETTLE_AFTER = 250;

/** The formula at `at`, while one is there, or else the selected one; null for neither. */
function formulaAt(view: EditorView, at?: number): { node: ProseNode; position: number } | null {
  if (at !== undefined) {
    const node = at <= view.state.doc.content.size ? view.state.doc.nodeAt(at) : null;
    return node && FORMULAS.has(node.type.name) ? { node, position: at } : null;
  }
  const selection = view.state.selection;
  return selection instanceof NodeSelection && FORMULAS.has(selection.node.type.name)
    ? { node: selection.node, position: selection.from }
    : null;
}
/** The longest that typing goes on unchecked. */
const SETTLE_WITHIN = 2000;

/** Why the Rich view has no reading of a text to show it by. */
const UNREAD = (why: string | null): string =>
  why === null ? 'this document was not read' : `this document could not be read (${why})`;

/** Open the Rich view on `initial` in `root`. */
export async function createRichEditor(
  root: HTMLElement,
  initial: string,
  callbacks: RichCallbacks,
): Promise<RichEditor> {
  let source = initial;
  // Until the view stands: its plugins' first transactions are no edits of the user's.
  let replacing = true;
  /** The view and what it keeps of the document are set up: it may be decorated. */
  let standing = false;
  let editable = true;
  const reading: Reading = { dialect: null, unread: null };

  // The Rich view shows a document by the renderer's reading of it (dialect.ts), so a text
  // that reading cannot be had of has no view here, and the Source view stands in: this
  // document's current revision lands in the editor, and the renderer shows such a text as
  // written rather than stopping the page (markdown.ts). Read before the view is built,
  // since an error thrown while Milkdown builds it leaves `create` pending for good.
  const first = tryReadDialect(initial);
  if (first.dialect === null) throw new Error(UNREAD(first.unread));

  // The renderer's own reading of each text goes before the parse that takes it.
  const dialect = $remark(
    'documentDialect',
    () =>
      function attach(this: Processor) {
        const data = this.data();
        (data.micromarkExtensions ??= []).push(
          gfmTable(),
          gfmStrikethrough({ singleTilde: false }),
          dialectSyntax(reading),
        );
        (data.fromMarkdownExtensions ??= []).push(
          gfmTableFromMarkdown(),
          gfmStrikethroughFromMarkdown(),
          dialectFromMarkdown(reading),
        );
        (data.toMarkdownExtensions ??= []).push(
          gfmTableToMarkdown(),
          gfmStrikethroughToMarkdown(),
          dialectToMarkdown,
        );
        const parse = this.parser;
        if (parse === undefined) throw new Error('the Markdown parser is not set up');
        this.parser = (document, file) => {
          // Never throws: an error raised while Milkdown builds or updates the view leaves
          // it half made. `read` below stops instead, with the reason, and the caller shows
          // the Source view. The first text was read above, and reading one is pure, so the
          // parse the view is built from takes that reading rather than making it again.
          const got = document === initial ? first : tryReadDialect(document);
          reading.dialect = got.dialect;
          reading.unread = got.unread;
          return parse(document, file);
        };
      },
  );

  const formulaView = (node: ProseNode): NodeView => new FormulaView(node, callbacks.macros);
  /** Select the formula an event is on and open its form: false when it is on none. */
  const openFormula = (view: EditorView, event: Event): boolean => {
    const target = event.target instanceof Element ? event.target : null;
    const formula = target?.closest('.rich-formula');
    if (!formula) return false;
    const position = view.posAtDOM(formula, 0);
    const node = view.state.doc.nodeAt(position);
    if (!node || !FORMULAS.has(node.type.name)) return false;
    event.preventDefault();
    view.dispatch(view.state.tr.setSelection(NodeSelection.create(view.state.doc, position)));
    callbacks.onEquation(position);
    return true;
  };

  const editor = Editor.make()
    .config((ctx) => {
      ctx.set(rootCtx, root);
      ctx.set(defaultValueCtx, initial);
      ctx.set(editorViewOptionsCtx, {
        attributes: {
          class: 'markdown',
          role: 'textbox',
          'aria-label': 'Rich document editor',
          'aria-multiline': 'true',
          spellcheck: 'true',
        },
        editable: () => editable,
        dispatchTransaction(this: EditorView, transaction) {
          dispatch(this, transaction);
        },
        decorations: (state) => (standing ? decorate(state.doc) : DecorationSet.empty),
        // Front matter and a theorem-like block's marker lines are edited in the Source
        // view: text typed while one is selected does not take its place.
        handleTextInput(shown) {
          const selection = shown.state.selection;
          return selection instanceof NodeSelection && SHOWN_ONLY.has(selection.node.type.name);
        },
        handleDOMEvents: {
          // Choosing marked text names its thread; the click still places the caret. A
          // click on a formula opens its form beside it (the owner's comment of 2026-12-14:
          // a double-click was not found).
          click(view, event) {
            if (openFormula(view, event)) return true;
            const target = event.target instanceof Element ? event.target : null;
            const id = target?.closest('[data-thread]')?.getAttribute('data-thread');
            if (id) callbacks.onThread?.(id);
            return false;
          },
          dblclick: openFormula,
        },
      });
    })
    // A blank paragraph is no Markdown: the preset would write one as `<br />`, which
    // the renderer shows as text. Images and links are replaced by their inert forms.
    // Headings get no anchor names here: nothing links to them, and a document that is
    // read again must equal the one being edited.
    .use(
      without(commonmark, remarkPreserveEmptyLinePlugin, imageSchema, linkSchema, [
        syncHeadingIdPlugin,
      ]),
    )
    .use(inertImage)
    .use(inertLink)
    // Of GitHub's additions, only the renderer's: tables and strikethrough.
    .use(
      [
        tableSchema,
        tableHeaderRowSchema,
        tableRowSchema,
        tableHeaderSchema,
        tableCellSchema,
        strikethroughAttr,
        strikethroughSchema,
        insertTableInputRule,
        strikethroughInputRule,
        tablePasteRule,
        strikethroughKeymap,
        tableKeymap,
        tableCommands,
        keepTableAlignPlugin,
        autoInsertSpanPlugin,
        tableEditingPlugin,
      ].flat(),
    )
    .use(history)
    .use(dialect)
    .use(inlineMath)
    .use(displayMath)
    .use(frontMatter)
    .use(containerMarker)
    .use(
      $view(
        inertImage.node,
        () => (node, shown, getPos) =>
          new ImageView(
            node,
            () => imagesBefore(shown.state.doc, getPos() ?? 0, String(node.attrs.src)),
            callbacks.figure,
          ),
      ),
    )
    .use($view(inlineMath.node, () => formulaView))
    .use($view(displayMath.node, () => formulaView))
    .use(inlineRule)
    .use(displayRule);
  await editor.create();

  const view = editor.ctx.get(editorViewCtx);
  const schema = editor.ctx.get(schemaCtx);
  const remark = editor.ctx.get(remarkCtx);
  const serialize = editor.ctx.get(serializerCtx);

  // Code is made of a selection. With a caret the preset's command makes code of the next
  // letter typed, and of no more: text put after code is not code.
  const commands = editor.ctx.get(commandsCtx);
  const toggleCode = commands.get(toggleInlineCodeCommand.key);
  commands.create(
    toggleInlineCodeCommand.key,
    () => (state, run) => !state.selection.empty && toggleCode()(state, run),
  );

  /** The last few texts read: a check reads the text before an edit, and the one after. */
  const reads = new Map<string, Read>();
  function read(text: string): Read {
    let found = reads.get(text);
    if (found) {
      reads.delete(text);
    } else {
      const tree = remark.parse(text) as Root;
      if (reading.dialect === null) throw new Error(UNREAD(reading.unread));
      // The tree as parsed keeps each character's place; the preset's own passes, which
      // rewrite it, run on a copy.
      const shown = remark.runSync(structuredClone(tree), text) as MarkdownNode;
      const state = new ParserState(schema);
      state.next(shown);
      found = { tree, doc: state.toDoc(), dialect: reading.dialect };
      if (reads.size >= 4) reads.delete(reads.keys().next().value!);
    }
    reads.set(text, found);
    return found;
  }

  const spelled = new WeakMap<ProseNode, string>();
  /** The editor's own spelling of a document, without its blank paragraphs. */
  function serialized(doc: ProseNode): string {
    let text = spelled.get(doc);
    if (text === undefined) {
      // The preset parses each block with marks again as it writes it, to choose their
      // markers, and not through `this.parser` above: it would look for formulas where
      // the text read last has them.
      reading.dialect = null;
      reading.unread = null;
      text = serialize(solid(doc));
      spelled.set(doc, text);
    }
    return text;
  }

  /**
   * Whether `text` reads as `doc`. Markdown spells one document in many ways, so a
   * candidate is judged by what it reads as, not by how it is written: as the document
   * itself, or as what the document's own spelling reads as.
   */
  function readsAs(text: string, doc: ProseNode): boolean {
    const got = read(text).doc;
    const held = solid(doc);
    if (got.eq(held) || asRead(got).eq(asRead(held))) return true;
    const own = serialized(doc);
    return text === own || asRead(got).eq(asRead(read(own).doc));
  }

  let settled: Settled = { doc: view.state.doc, source, map: null };
  let typed: Typed | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let typingSince = 0;

  function settledMap(): PassageMap {
    settled.map ??= passageMap(settled.doc, read(settled.source).tree, settled.source);
    return settled.map;
  }

  /**
   * The source for `next`, made from `before`, which `from` reads as: the smallest change
   * that can be proved, or null. Three ways are tried (sourceMap.ts), and a candidate is
   * taken only when it reads as `next`, whatever it leaves as written.
   */
  function rewrite(
    before: ProseNode,
    next: ProseNode,
    from: string,
    map: PassageMap,
  ): string | null {
    const previous = serialized(before);
    const current = serialized(next);
    if (previous === current) return from;
    const taken = (candidate: string | null): candidate is string =>
      candidate !== null && readsAs(candidate, next);
    let value: string | null = null;
    const start = before.content.findDiffStart(next.content);
    const end = before.content.findDiffEnd(next.content);
    if (start !== null && end) {
      const overlap = Math.max(0, start - Math.min(end.a, end.b));
      const a = end.a + overlap;
      const b = end.b + overlap;
      if (
        before.resolve(start).sameParent(before.resolve(a)) &&
        next.resolve(start).sameParent(next.resolve(b))
      ) {
        // Text changed within one block: the same characters change in the source.
        const left = map.sourcePoint(start);
        const right = map.sourcePoint(a);
        const text = next.textBetween(start, b, '\n', '\0');
        if (left !== null && right !== null && !text.includes('\0'))
          value = from.slice(0, left) + text + from.slice(right);
      }
    }
    if (!taken(value)) value = projectEdit(previous, current, from);
    if (!taken(value))
      value = replaceChangedBlocks(from, read(from).tree, solid(before), solid(next), serialized);
    return taken(value) ? value : null;
  }

  const REFUSED = 'This change needs the Source view, to keep the Markdown around it as written.';

  /**
   * Check what was typed since the document settled: the source must read as the
   * document. Where it does not, as when a typed `*` would begin emphasis, the source is
   * made again from the settled one; and where that cannot be proved either, the
   * document goes back to the settled one, and the text typed is given back in the error.
   */
  function settle(): boolean {
    if (timer !== null) clearTimeout(timer);
    timer = null;
    if (typed === null) return true;
    const pending = typed;
    typed = null;
    const doc = view.state.doc;
    let value: string | null = source;
    if (!readsAs(value, doc)) value = rewrite(settled.doc, doc, settled.source, settledMap());
    if (value === null) {
      source = settled.source;
      replacing = true;
      try {
        const { tr } = view.state;
        view.updateState(
          view.state.apply(tr.replaceWith(0, doc.content.size, settled.doc.content)),
        );
      } finally {
        replacing = false;
      }
      settled = { doc: view.state.doc, source, map: null };
      callbacks.onChange(source);
      callbacks.onError(`${REFUSED} Not kept: “${pending.text}”.`);
      return false;
    }
    if (value !== source) {
      source = value;
      callbacks.onChange(source);
    }
    settled = { doc, source, map: null };
    return true;
  }

  /** Take a change of text as typed, if it joins what is being typed or begins it. */
  function type(change: { from: number; to: number; text: string }): boolean {
    let from = change.from;
    let to = change.to;
    let text = change.text;
    if (typed !== null) {
      // In the document as it is now, the typed text lies from `head` to `tail`.
      const head = typed.from;
      const tail = typed.from + typed.text.length;
      if (change.to < head || change.from > tail) return false;
      from = Math.min(change.from, head);
      to = change.to > tail ? typed.to + (change.to - tail) : typed.to;
      text =
        typed.text.slice(0, Math.max(0, change.from - head)) +
        change.text +
        typed.text.slice(Math.max(0, Math.min(typed.text.length, change.to - head)));
    }
    const span = settledMap().sourceSpan(from, to);
    if (span === null) return false;
    typed = { from, to, start: span.start, end: span.end, text };
    source = settled.source.slice(0, span.start) + text + settled.source.slice(span.end);
    return true;
  }

  let marks: readonly Mark[] = [];
  let activeMark: string | null = null;
  /** The source the marks are places in: they show while the document still reads as it. */
  let marked: ProseNode | null = null;
  let decorated: { doc: ProseNode; version: number; set: DecorationSet } | null = null;
  let version = 0;

  /**
   * What the view shows beyond the document: the body of a theorem-like block set off,
   * the text of comment threads marked, and each chart drawn below its text.
   */
  function decorate(doc: ProseNode): DecorationSet {
    if (decorated?.doc === doc && decorated.version === version) return decorated.set;
    const found: Decoration[] = [];
    let depth = 0;
    doc.forEach((node, offset) => {
      if (node.type.name === 'containerMarker') depth += node.attrs.open ? 1 : depth ? -1 : 0;
      else if (depth > 0)
        found.push(Decoration.node(offset, offset + node.nodeSize, { class: 'rich-in-theorem' }));
    });
    if (marks.length > 0 && typed === null && marked === doc && settled.doc === doc) {
      const map = settledMap();
      for (const mark of marks) {
        const range = map.richRange(mark.start, mark.end);
        if (!range) continue;
        const attrs = {
          class: `rich-comment${mark.whole ? ' rich-comment-whole' : ''}${mark.id === activeMark ? ' active' : ''}`,
          'data-thread': mark.id,
        };
        found.push(Decoration.inline(range.from, range.to, attrs));
        // A displayed equation is a block of its own, which no mark on text covers.
        doc.nodesBetween(range.from, range.to, (node, at) => {
          if (node.isBlock && node.isAtom && at >= range.from && at + node.nodeSize <= range.to)
            found.push(Decoration.node(at, at + node.nodeSize, attrs));
          return !node.isTextblock;
        });
      }
    }
    if (callbacks.chart) {
      const earlier: string[] = [];
      doc.descendants((node, at) => {
        if (node.type.name !== 'code_block') return !node.isTextblock;
        if (node.attrs.language !== 'vega-lite') return false;
        const source = node.textContent;
        const draw = callbacks.chart?.(source, [...earlier]) ?? null;
        earlier.push(source);
        if (draw) found.push(chartWidget(at + node.nodeSize, source, earlier.length, draw));
        return false;
      });
    }
    const set = found.length ? DecorationSet.create(doc, found) : DecorationSet.empty;
    decorated = { doc, version, set };
    return set;
  }

  function dispatch(shown: EditorView, transaction: Transaction): void {
    const prior = shown.state;
    if (!transaction.docChanged || replacing) {
      shown.updateState(prior.apply(transaction));
      if (transaction.selectionSet) callbacks.onSelect();
      return;
    }
    // Typing is taken at once, and checked when it rests (`settle`).
    const change = textChange(transaction);
    if (change !== null) {
      if (
        typed !== null &&
        (change.to < typed.from || change.from > typed.from + typed.text.length)
      )
        if (!settle()) return;
      const began = typed === null;
      if (type(change)) {
        shown.updateState(prior.apply(transaction));
        callbacks.onChange(source);
        const now = performance.now();
        if (began) typingSince = now;
        if (timer !== null) clearTimeout(timer);
        if (now - typingSince > SETTLE_WITHIN) settle();
        else timer = setTimeout(settle, SETTLE_AFTER);
        callbacks.onSelect();
        return;
      }
    }
    // Any other change is written at once, from a settled document.
    if (!settle()) return;
    const next = prior.apply(transaction);
    const value = rewrite(prior.doc, next.doc, source, settledMap());
    if (value === null || value.length > MAX_RICH_SOURCE) {
      // The edit is not kept; what the browser already drew of it is drawn over.
      shown.updateState(prior);
      callbacks.onError(
        value === null
          ? REFUSED
          : `The Rich view edits at most ${MAX_RICH_SOURCE.toLocaleString()} characters.`,
      );
      return;
    }
    shown.updateState(next);
    settled = { doc: next.doc, source: value, map: null };
    if (value !== source) {
      source = value;
      callbacks.onChange(source);
    }
    callbacks.onSelect();
  }

  // The view stands: what its plugins made of the first text is the settled document.
  view.updateState(view.state.apply(view.state.tr.setSelection(firstCaret(view.state.doc))));
  settled = { doc: view.state.doc, source, map: null };
  replacing = false;
  standing = true;
  view.updateState(view.state);

  return {
    setSource(value) {
      if (value === source) return;
      if (timer !== null) clearTimeout(timer);
      timer = null;
      // Where the caret is in the text now, to put it there again in the text shown next:
      // the same place when the text changed after it, and near it otherwise.
      const { head } = view.state.selection;
      const kept =
        typed === null && settled.doc === view.state.doc
          ? (settledMap().sourceRange(head - 1, head)?.end ??
            settledMap().sourceRange(head, head + 1)?.start ??
            null)
          : null;
      typed = null;
      const { doc } = read(value);
      replacing = true;
      try {
        const options = editor.ctx.get(editorStateOptionsCtx);
        const plugins = editor.ctx.get(prosePluginsCtx);
        const state = EditorState.create(options({ schema, doc, plugins }));
        view.updateState(state.apply(state.tr.setSelection(firstCaret(state.doc))));
        source = value;
        settled = { doc: view.state.doc, source, map: null };
        const map = settledMap();
        const at =
          kept === null
            ? undefined
            : (map.richRange(kept - 1, kept)?.to ?? map.richRange(kept, kept + 1)?.from);
        if (at !== undefined) {
          const caret = TextSelection.near(view.state.doc.resolve(at));
          view.updateState(view.state.apply(view.state.tr.setSelection(caret)));
        }
      } finally {
        replacing = false;
      }
    },
    flush() {
      settle();
    },
    selection() {
      const { from, to, empty } = view.state.selection;
      if (empty || !settle()) return null;
      return settledMap().sourceRange(from, to);
    },
    selectRange(start, end, show = false) {
      if (!settle()) return;
      if (show) view.focus();
      const map = settledMap();
      const { doc, tr } = view.state;
      if (start === end) {
        // A caret: after the character before it, or before the one after.
        const at = map.richRange(start - 1, start)?.to ?? map.richRange(start, start + 1)?.from;
        if (at !== undefined)
          view.dispatch(tr.setSelection(TextSelection.near(doc.resolve(at))).scrollIntoView());
        return;
      }
      const range = map.richRange(start, end);
      if (!range) return;
      const node = doc.nodeAt(range.from);
      const whole = node?.isAtom && !node.isText && node.nodeSize === range.to - range.from;
      const selection = whole
        ? NodeSelection.create(doc, range.from)
        : TextSelection.between(doc.resolve(range.from), doc.resolve(range.to));
      view.dispatch(tr.setSelection(selection).scrollIntoView());
    },
    format(name, level) {
      editor.action(callCommand(COMMANDS[name].key, name === 'heading' ? (level ?? 2) : undefined));
      view.focus();
    },
    equation(at) {
      const node = formulaAt(view, at)?.node;
      if (!node) return null;
      return {
        value: String(node.attrs.value),
        display: node.type.name === 'math' || Boolean(node.attrs.display),
      };
    },
    equationBox(at) {
      const found = formulaAt(view, at);
      const shown = found ? view.nodeDOM(found.position) : null;
      return shown instanceof Element ? shown.getBoundingClientRect() : null;
    },
    insertEquation(value, display, at) {
      const type = view.state.schema.nodes[display ? 'math' : 'inlineMath'];
      if (!type) return;
      const made = type.create({ value: value.trim() });
      const found = at === undefined ? null : formulaAt(view, at);
      const tr = found
        ? view.state.tr.replaceWith(found.position, found.position + found.node.nodeSize, made)
        : view.state.tr.replaceSelectionWith(made);
      view.dispatch(tr.scrollIntoView());
      view.focus();
    },
    insertText(text) {
      // A character at a time, through the rules typing goes through.
      for (const character of text) {
        const { from, to } = view.state.selection;
        const made = () => view.state.tr.insertText(character, from, to);
        const handled = view.someProp('handleTextInput', (handle) =>
          handle(view, from, to, character, made),
        );
        if (!handled) view.dispatch(made().scrollIntoView());
      }
    },
    setEditable(next) {
      editable = next;
      view.setProps({ editable: () => editable });
    },
    setMarks(next, active) {
      marks = next;
      activeMark = active;
      marked = next.length > 0 && settle() ? view.state.doc : null;
      version += 1;
      // Decorations are read again from the same state.
      view.updateState(view.state);
    },
    fidelity() {
      settle();
      const { tree, dialect: found } = read(source);
      let whole = 0;
      const walk = (node: { type: string; children?: unknown[]; position?: Root['position'] }) => {
        const start = node.position?.start.offset;
        if (FORMULAS.has(node.type) && start !== undefined) {
          const placed = found.spans.get(start) ?? found.blocks.get(start);
          if (placed?.end === node.position?.end.offset) whole += 1;
        }
        for (const child of node.children ?? []) walk(child as Parameters<typeof walk>[0]);
      };
      walk(tree);
      return { formulas: found.formulas.length, differing: found.formulas.length - whole };
    },
    focus() {
      view.focus();
    },
    destroy() {
      if (timer !== null) clearTimeout(timer);
      timer = null;
      return editor.destroy().then(() => undefined);
    },
  };
}
