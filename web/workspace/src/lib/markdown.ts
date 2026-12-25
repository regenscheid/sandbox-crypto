// SPDX-License-Identifier: MIT
/**
 * The workspace's one renderer for text: Markdown with LaTeX math (D25, D65).
 *
 * Everything shown here was written by an agent, a user or a paper, so it is untrusted
 * (threat model, T6). markdown-it runs with `html: false`, which escapes raw HTML; links
 * are kept only for absolute http and https addresses and mailto, and open in a new tab
 * without a referrer; images become links and are never loaded. Math is written with
 * dollars (dollarmath.ts) or LaTeX's own delimiters (mathdelimiters.ts), and goes to
 * KaTeX in its untrusted mode (`trust: false`: no `\href`, `\url`, `\includegraphics`
 * or `\html…`), with limits on sizes and macro expansion. A formula that defines a macro
 * is shown as written: macros come from a document's front matter (macros.ts) and the
 * project (living documents, LD-28), and a definition can multiply KaTeX's work far
 * beyond the formula's length. A formula KaTeX
 * cannot parse goes to the repairs (mathrepair.ts): what is shown then is marked with how
 * it was repaired, beside the formula as written.
 *
 * A text sends at most `MAX_FORMULAS` formulas and `MAX_MATH` characters of math to
 * KaTeX, and a formula at most `MAX_FORMULA`; its repairs send at most `MAX_REPAIR_MATH`
 * characters more. Texts render in goes of at most `MAX_GO_TIME` milliseconds, each a task
 * of the page's thread, as when a page first shows all its texts: a text that comes after
 * a go's time is spent waits for a later go (`whenMathTime`), and so does the math a text
 * had no time for, shown as written meanwhile. Without definitions, the worst formula
 * within these sizes takes KaTeX about 60 to 80 ms. The page keeps KaTeX's result for
 * each formula, so a text rendered again, as when a model repair arrives, sends KaTeX only
 * what is new. Rendering is a view: the text is never changed. A text whose rendering
 * fails is shown as written, with why, so that it does not take its page with it.
 *
 * KaTeX caps only positive sizes, so a formula can still draw outside its own box (with
 * `\smash` or a negative `\raisebox`); the stylesheet clips each rendered text to its
 * own box, so that it cannot cover what the page shows beside it.
 *
 * Living documents render with a parser of their own (`renderDocument`): the same rules,
 * with YAML front matter and theorem-like containers added (documentrules.ts), as the
 * server parses them (LD-4, LD-5). The server's block and math-span IDs are attached to
 * what the browser parses, where both read the document alike (attach.ts, LD-9), and
 * the document's macros (macros.ts, LD-28) render its math, within a bound on what they
 * expand to. A document has limits of its own (`DOCUMENT_LIMITS`): it holds up to 1 MiB,
 * and its math renders a go at a time, as a text's does.
 */
import markdownit from 'markdown-it';
import type { Env, MarkdownIt, Token } from 'markdown-it';
import katex from 'katex';
import type { KatexOptions } from 'katex';
import { KATEX_OPTIONS, MAX_FORMULA } from './mathoptions';
export { KATEX_OPTIONS, MAX_FORMULA } from './mathoptions';
import { attachIds, type Mismatch, type ServerBlock } from './attach';
import { bareTex, blockMap, recordPlaces } from './blockmap';
import { CONTAINER, containerRule, frontMatterRule } from './documentrules';
import { dollarMath, type DollarMathOptions } from './dollarmath';
import { NO_MACROS, TooMuchExpansion, type MacroSet } from './macros';
import { backslashMath, type MathMeta } from './mathdelimiters';
import { Kept } from './kept';
import { OutOfTime, recoveredHtml, recoverMath, repairKey, type MathRenderer } from './mathrepair';
import type { ModelRepairs } from './modelRepairs';
import { referenceLabels } from './referencelabels';
import { definesMacros } from './texDefinitions';
import { visible, visibleOutput } from './text';

/** The dollar math rules; the server's mdit-py-plugins must use the same settings. */
export const MATH_RULES: DollarMathOptions = {
  allowLabels: true,
  allowSpace: false,
  allowBlankLines: false,
  doubleInline: true,
};

/** Longer text is shown as written: rendering it would hold up the page. */
export const MAX_RENDERED = 200_000;
/** The formulas one text renders, and the characters of math in all of them. */
export const MAX_FORMULAS = 1_000;
export const MAX_MATH = 20_000;
/** The characters of repaired math one text may send to KaTeX besides. */
export const MAX_REPAIR_MATH = 20_000;

/** What one text may hold and send to KaTeX. */
export interface Limits {
  /** Longer text is shown as written. */
  rendered: number;
  formulas: number;
  math: number;
  repairs: number;
}

/** A text's: a message, a tool's result. */
export const TEXT_LIMITS: Limits = {
  rendered: MAX_RENDERED,
  formulas: MAX_FORMULAS,
  math: MAX_MATH,
  repairs: MAX_REPAIR_MATH,
};

/**
 * A living document's: as much as the server keeps (1 MiB of text, 20,000 formulas). Its
 * math renders in goes as a text's does, so a long document holds the page's thread no
 * longer, only for more goes.
 */
export const DOCUMENT_LIMITS: Limits = {
  rendered: 1_048_576,
  formulas: 20_000,
  math: 1_048_576,
  repairs: 200_000,
};
/**
 * The milliseconds one go may take: a task of the page's thread in which texts render, one
 * after another, Markdown, KaTeX and the page's update all counted. Once they are spent,
 * no further text starts and KaTeX takes no further formula; but the first text and the
 * first formula of a go always render, so that each go gets further. A go can so run over
 * by one text's Markdown and one formula.
 */
export const MAX_GO_TIME = 250;

const LINK = /^(?:https?:\/\/|mailto:)/i;
const OPENS_APART = 'target="_blank" rel="noopener noreferrer nofollow"';

/** What one text has sent to KaTeX so far. */
interface MathBudget {
  formulas: number;
  characters: number;
  /** Characters of repaired math. */
  repairs: number;
}

/** KaTeX's result for one formula: its HTML, or what it threw. */
type Result = { html: string } | { error: unknown };

/** What a text's component keeps from one rendering to the next (`renderMarkdown`). */
export interface TextState {
  /**
   * KaTeX's results for the text's formulas, while some of its math waits for a go: the
   * next go starts where the last one stopped, whatever the page's cache has dropped.
   */
  results: Map<string, Result>;
  /** Its last rendering, and the source it is of: shown again while the text waits. */
  last: { source: string; rendered: Rendered } | null;
}

export function textState(): TextState {
  return { results: new Map(), last: null };
}

/**
 * KaTeX's results, for the page, by formula, display mode and the macros in force
 * (`repairKey`): KaTeX's settings are the renderer's own, so a formula under the same
 * macros always renders alike. Within a count and a size. The keys of the model repairs
 * hold the macros too, since KaTeX's error, and so the repairs, depend on them.
 */
const results = new Kept<Result>(
  4_000,
  8_000_000,
  (key, result) => key.length + ('html' in result ? result.html.length : 200),
);

/** One go: when it began, and what it has rendered. */
interface Go {
  started: number;
  texts: number;
  formulas: number;
}

/** The go of this task, from its first rendering on; the next task begins another. */
let go: Go | null = null;
let goTimer: ReturnType<typeof setTimeout> | null = null;
/** The texts waiting for a go, in the order they asked. */
const waitingForTime = new Set<{ run: () => void }>();

function scheduleNextGo(): void {
  if (goTimer === null) goTimer = setTimeout(nextGo, 0);
}

/** The go this task renders in, begun by its first rendering; it ends with the task. */
function currentGo(): Go {
  if (go === null) {
    go = { started: performance.now(), texts: 0, formulas: 0 };
    scheduleNextGo();
  }
  return go;
}

function timeLeft(current: Go): boolean {
  return performance.now() - current.started < MAX_GO_TIME;
}

/** A new go: the texts that wait render one at a time while it has time; the rest wait on. */
function nextGo(): void {
  goTimer = null;
  go = null;
  if (waitingForTime.size === 0) return;
  const current = currentGo();
  for (const entry of [...waitingForTime]) {
    if (current.texts > 0 && !timeLeft(current)) break;
    if (waitingForTime.delete(entry)) entry.run();
  }
}

/**
 * Call `callback` once, in its turn in a later go, for a text that waits: it is to render
 * the text then, at once, so that the go counts the time. Returns a function that cancels
 * it.
 */
export function whenMathTime(callback: () => void): () => void {
  const entry = { run: callback };
  waitingForTime.add(entry);
  scheduleNextGo();
  return () => {
    waitingForTime.delete(entry);
  };
}

/** Forget KaTeX's results, and begin a new go; for tests. */
export function forgetResults(): void {
  results.clear();
  go = null;
}

/** A marker: this go's time is spent. */
const OUT_OF_TIME = Symbol('out of time');

/**
 * KaTeX's result for `tex`: the text's own from its last rendering, the page's, or worked
 * out now. A `limited` call works one out only while the go has time left, or when it is
 * the go's first.
 */
function resultFor(
  tex: string,
  display: boolean,
  macros: MacroSet,
  rendering: Rendering | null,
  limited: boolean,
): Result | typeof OUT_OF_TIME {
  const key = repairKey(tex, display, macros.key);
  let result = rendering?.state?.results.get(key) ?? results.get(key);
  if (result === undefined) {
    const current = currentGo();
    if (limited && current.formulas > 0 && !timeLeft(current)) return OUT_OF_TIME;
    const options: KatexOptions = { ...KATEX_OPTIONS, displayMode: display };
    // KaTeX may add to the macros it is given, so each formula gets a set of its own.
    if (macros.key) options.macros = macros.forFormula();
    try {
      result = { html: katex.renderToString(tex, options) };
    } catch (error) {
      result = { error };
    }
    current.formulas += 1;
    results.set(key, result);
  }
  rendering?.used.set(key, result);
  return result;
}

/** One text's rendering, kept in its environment: its budget, and the repairs it uses. */
interface Rendering {
  budget: MathBudget;
  limits: Limits;
  /** The macros the text's math renders with. */
  macros: MacroSet;
  repairs: ModelRepairs | null;
  /** The keys of the model repairs the text shows as pending. */
  waiting: Set<string>;
  /** What the text's component keeps, with KaTeX's results from its last rendering. */
  state: TextState | null;
  /** KaTeX's results in this rendering. */
  used: Map<string, Result>;
  /** Whether some of the text's math waits for a later go. */
  unfinished: boolean;
}

const RENDERING = Symbol('rendering');

function newRendering(
  repairs: ModelRepairs | null,
  state: TextState | null,
  macros: MacroSet = NO_MACROS,
  limits: Limits = TEXT_LIMITS,
): Rendering {
  return {
    budget: { formulas: 0, characters: 0, repairs: 0 },
    limits,
    macros,
    repairs,
    waiting: new Set(),
    state,
    used: new Map(),
    unfinished: false,
  };
}

function renderingOf(env: Env | undefined): Rendering {
  let rendering = env?.[RENDERING] as Rendering | undefined;
  if (rendering === undefined) {
    // renderMarkdown always gives an environment, so a rendering lasts for a whole text.
    rendering = newRendering(null, null);
    if (env !== undefined) env[RENDERING] = rendering;
  }
  return rendering;
}

const escapeHtml = markdownit().utils.escapeHtml;

/**
 * A parser with the renderer's rules: links, images, math and code as above. A document's
 * adds front matter and theorem-like containers, in the server's order, and records where
 * each block lies (blockmap.ts).
 */
function configured(documents: boolean): MarkdownIt {
  const md = markdownit('default', { html: false, linkify: false, typographer: false });
  md.validateLink = (url: string): boolean => LINK.test(url.trim());
  referenceLabels(md);
  if (documents) frontMatterRule(md);
  dollarMath(md, MATH_RULES);
  backslashMath(md);
  if (documents) {
    containerRule(md);
    recordPlaces(md);
  }
  // Code shows hidden characters as code points, as tool calls do (text.ts).
  md.core.ruler.push('visible_controls', (state) => {
    for (const token of state.tokens) {
      if (token.type === 'fence' || token.type === 'code_block') {
        token.content = visibleOutput(token.content);
      }
      for (const child of token.children ?? []) {
        if (child.type === 'code_inline') child.content = visibleOutput(child.content);
      }
    }
  });

  md.renderer.rules.link_open = (tokens, index, options, _env, self) => {
    const token = tokens[index]!;
    token.attrSet('target', '_blank');
    token.attrSet('rel', 'noopener noreferrer nofollow');
    return self.renderToken(tokens, index, options);
  };
  md.renderer.rules.image = (tokens, index, options, env, self) => {
    const token = tokens[index]!;
    const source = String(token.attrGet('src') ?? '');
    const alt = self.renderInlineAsText(token.children ?? [], options, env);
    return `<a class="image-link" href="${escapeHtml(source)}" ${OPENS_APART}>image: ${escapeHtml(alt || source)}</a>`;
  };
  md.renderer.rules.math_inline = (tokens, index, _options, env) =>
    renderMath(tokens[index]!, 'span', false, renderingOf(env));
  md.renderer.rules.math_inline_double = (tokens, index, _options, env) =>
    renderMath(tokens[index]!, 'span', true, renderingOf(env));
  md.renderer.rules.math_block = (tokens, index, _options, env) =>
    renderMath(tokens[index]!, 'div', true, renderingOf(env));
  md.renderer.rules.math_block_label = (tokens, index, _options, env) =>
    renderMath(tokens[index]!, 'div', true, renderingOf(env));
  if (documents) {
    md.renderer.rules.front_matter = (tokens, index, _options, _env, self) => {
      const token = tokens[index]!;
      return (
        `<details class="front-matter"${self.renderAttrs(token)}><summary>Front matter</summary>` +
        `<pre>${escapeHtml(visible(token.content))}</pre></details>\n`
      );
    };
    md.renderer.rules[`container_${CONTAINER}_open`] = (tokens, index, _options, _env, self) => {
      const token = tokens[index]!;
      const [kind = '', ...rest] = token.info.trim().split(' ');
      const label = rest.join(' ').trim();
      const head = `${kind.charAt(0).toUpperCase()}${kind.slice(1)}${label ? ` ${label}` : ''}.`;
      token.attrJoin('class', `theorem theorem-${kind}`);
      return `<section${self.renderAttrs(token)}><p class="theorem-head">${escapeHtml(visible(head))}</p>\n`;
    };
    md.renderer.rules[`container_${CONTAINER}_close`] = () => '</section>\n';
  }
  return md;
}

const md = configured(false);
/** The configured parser, for tests of where math begins and ends. */
export const parser: MarkdownIt = md;
const documentMd = configured(true);
/** The parser for living documents: front matter and containers besides. */
export const documentParser: MarkdownIt = documentMd;

/**
 * Another parser for living documents, with the same rules, for a reader that adds
 * records of its own to the rules (the editor's Rich view, `editor/dialect.ts`): the
 * renderer's parser stays as it is.
 */
export function newDocumentParser(): MarkdownIt {
  return configured(true);
}

/**
 * KaTeX for the repairs, with the renderer's settings, within the text's budget for
 * repaired math and the go's time (`OutOfTime` when it has none left).
 */
function budgeted(rendering: Rendering): MathRenderer {
  const budget = rendering.budget;
  return {
    renderToString(tex, options) {
      if (tex.length > MAX_FORMULA || budget.repairs + tex.length > rendering.limits.repairs) {
        throw new Error('beyond the budget for repairs');
      }
      const result = resultFor(
        tex,
        options.displayMode === true,
        rendering.macros,
        rendering,
        true,
      );
      if (result === OUT_OF_TIME) throw new OutOfTime();
      budget.repairs += tex.length;
      if ('html' in result) return result.html;
      throw result.error;
    },
  };
}

/**
 * KaTeX for checking a model's repair when it arrives, outside any text's rendering: one
 * formula, checked whatever the go's time, since an answer it turned down for want of
 * time would be turned down for the page.
 */
function checkerFor(macros: MacroSet): MathRenderer {
  return {
    renderToString(tex, options) {
      if (tex.length > MAX_FORMULA) throw new Error('the repair is too long to render');
      const result = resultFor(tex, options.displayMode === true, macros, null, false);
      if (result === OUT_OF_TIME) throw new OutOfTime(); // not for an unlimited call
      if ('html' in result) return result.html;
      throw result.error;
    },
  };
}

const checker = checkerFor(NO_MACROS);

/** What a formula left for a later go shows meanwhile. */
const WAITING_FOR_TIME = 'not rendered yet: KaTeX renders a page’s math a part at a time';

/** ` name="value"` for a token's attribute, or nothing when it has none. */
function attribute(token: Token, name: string): string {
  const value = token.attrGet(name);
  return value === null ? '' : ` ${name}="${escapeHtml(String(value))}"`;
}

/** What a document's IDs add to a formula's element: its span's ID, and its block's for
 * a displayed equation, which is a block of its own. */
function withIds(html: string, token: Token): string {
  const meta = token.meta as { span?: string } | null;
  const ids = [
    meta?.span ? ` data-math="${escapeHtml(meta.span)}"` : '',
    attribute(token, 'data-block'),
    attribute(token, 'data-status'),
    attribute(token, 'data-unmatched'),
  ].join('');
  return ids ? html.replace(/^<(span|div) /, `<$1${ids} `) : html;
}

function renderMath(
  token: Token,
  tag: 'span' | 'div',
  display: boolean,
  rendering: Rendering,
): string {
  const close = (token.meta as MathMeta | null)?.close ?? token.markup;
  const body = (token.meta as { tex?: string } | null)?.tex ?? token.content;
  const written = `${token.markup}${body}${close}`;
  // Copy the source, never KaTeX's annotation: a repair's annotation describes the
  // display candidate, and an approximation has no MathML at all (LD-44).
  const html = renderFormula(token, tag, display, rendering).replace(
    /^<(span|div) /,
    (_matched, element: string) =>
      `<${element} data-math-source="${escapeHtml(written).replace(
        /[\u061C\u200E\u200F\u202A-\u202E\u2066-\u2069]/g,
        (control) => `&#${control.codePointAt(0)};`,
      )}" `,
  );
  return withIds(html, token);
}

function renderFormula(
  token: Token,
  tag: 'span' | 'div',
  display: boolean,
  rendering: Rendering,
): string {
  const close = (token.meta as MathMeta | null)?.close ?? token.markup;
  const written = `${token.markup}${token.content}${close}`;
  const budget = rendering.budget;
  const limits = rendering.limits;
  budget.formulas += 1;
  budget.characters += token.content.length;
  if (token.content.length > MAX_FORMULA) {
    return asWritten(tag, written, 'math-skipped', 'not rendered: too long a formula');
  }
  if (budget.formulas > limits.formulas || budget.characters > limits.math) {
    return asWritten(tag, written, 'math-skipped', 'not rendered: this text has too much math');
  }
  // A document's displayed equation renders without the markers of the quote it is in.
  const tex = ((token.meta as { tex?: string } | null)?.tex ?? token.content).trim();
  const definition = definesMacros(tex);
  if (definition !== null) {
    const message = `not rendered: a formula may not define macros (\\${definition})`;
    return asWritten(tag, written, 'math-skipped', escapeHtml(message));
  }
  const macros = rendering.macros;
  const result = resultFor(tex, display, macros, rendering, true);
  if (result === OUT_OF_TIME) {
    rendering.unfinished = true;
    return asWritten(tag, written, 'math-skipped', WAITING_FOR_TIME);
  }
  const label = token.info ? `<span class="math-label">(${escapeHtml(token.info)})</span>` : '';
  if ('html' in result) {
    const kind = display ? 'math-display' : 'math-inline';
    return `<${tag} class="math ${kind}">${result.html}${label}</${tag}>`;
  }
  const error = result.error;
  if (error instanceof TooMuchExpansion) {
    return asWritten(tag, written, 'math-skipped', escapeHtml(`not rendered: ${error.message}`));
  }
  if (!(error instanceof katex.ParseError)) {
    return asWritten(tag, written, 'math-error', escapeHtml(visible(String(error))));
  }
  const recovery = recoverMath(budgeted(rendering), tex, {
    displayMode: display,
    error,
    settings: KATEX_OPTIONS,
    repairs: rendering.repairs,
    check: macros.key ? checkerFor(macros) : checker,
    macros: macros.key,
    scope: macros.repairScope,
  });
  if (recovery.status === 'unfinished') {
    rendering.unfinished = true;
    return asWritten(tag, written, 'math-skipped', WAITING_FOR_TIME);
  }
  if (recovery.status === 'fallback' && recovery.state === 'pending') {
    rendering.waiting.add(repairKey(tex, display, macros.key));
  }
  return recoveredHtml(recovery, tag, display, written, label);
}

/** One formula, as a view that holds formulas as nodes of its own gives it. */
export interface LoneFormula {
  /** The LaTeX KaTeX is to render. */
  tex: string;
  display: boolean;
  /** A displayed equation's label, or nothing. */
  label?: string;
}

/** markdown-it's token class, which a formula outside any parse is given as. */
const LoneToken = new md.core.State('', md, {}).Token;

/**
 * One formula as the renderer shows it in a text, for the editor's Rich view, whose
 * formulas are nodes of its own: KaTeX's settings and the macros in force, the limit on a
 * formula's length, the rule on definitions, the repairs' rules and their marks, and the
 * go's time. `unfinished` asks the caller to render it again in a later go
 * (`whenMathTime`). No model repair is asked for, and a copy gives the formula in dollars.
 */
export function renderFormulaAlone(
  formula: LoneFormula,
  macros: MacroSet = NO_MACROS,
): { html: string; unfinished: boolean } {
  const rendering = newRendering(null, null, macros, DOCUMENT_LIMITS);
  const token = new LoneToken(formula.display ? 'math_block' : 'math_inline', 'math', 0);
  token.content = formula.tex;
  token.markup = formula.display ? '$$' : '$';
  token.info = formula.label ?? '';
  const html = renderMath(token, formula.display ? 'div' : 'span', formula.display, rendering);
  return { html, unfinished: rendering.unfinished };
}

/** Math shown as written, with why it is not rendered, side by side; `message` is HTML. */
function asWritten(tag: 'span' | 'div', written: string, kind: string, message: string): string {
  return (
    `<${tag} class="math ${kind}"><code class="math-source">${escapeHtml(visible(written))}</code>` +
    `<span class="math-message">${message}</span></${tag}>`
  );
}

/** A text rendered: HTML that is safe to insert, and what it waits for. */
export interface Rendered {
  html: string;
  /** Keys (mathrepair.ts, `repairKey`) of the formulas shown until a repair arrives. */
  waiting: ReadonlySet<string>;
  /** Whether the text, or some of its math, waits for a later go (`whenMathTime`). */
  unfinished: boolean;
}

/** A text that is not rendered, as written; `why` is HTML. */
function unrendered(source: string, why: string): string {
  return `<p class="note">${why}, so it is shown as written.</p><pre>${escapeHtml(source)}</pre>`;
}

/** A text no go has had time for yet: shown as written. */
function waitingHtml(source: string): string {
  return `<pre class="markdown-waiting">${escapeHtml(source)}</pre>`;
}

/** A text's HTML, and where the browser's parse and the server's block map disagree. */
interface Produced {
  html: string;
  mismatches: Mismatch[];
}

/** A disagreement about the whole of a text. */
function throughout(source: string, message: string): Mismatch[] {
  return [{ lines: [0, source.split('\n').length], message }];
}

/** A text rendered by `produce` within the go's time, as `renderMarkdown` describes. */
function renderText(
  source: string,
  repairs: ModelRepairs | null,
  state: TextState | null,
  macros: MacroSet,
  limits: Limits,
  produce: (env: Env) => Produced,
): Rendered & { mismatches: Mismatch[] } {
  let rendered: Rendered & { mismatches: Mismatch[] };
  if (source.length > limits.rendered) {
    const why = `This text has ${source.length} characters, more than are rendered`;
    const html = unrendered(source, why);
    rendered = { html, waiting: new Set(), unfinished: false, mismatches: [] };
  } else {
    const current = currentGo();
    if (state !== null && current.texts > 0 && !timeLeft(current)) {
      const last = state.last?.source === source ? state.last.rendered : null;
      return {
        html: last?.html ?? waitingHtml(source),
        waiting: last?.waiting ?? new Set(),
        unfinished: true,
        mismatches: (last as { mismatches?: Mismatch[] } | null)?.mismatches ?? [],
      };
    }
    current.texts += 1;
    const rendering = newRendering(repairs, state, macros, limits);
    try {
      const { html, mismatches } = produce({ [RENDERING]: rendering });
      const { waiting, unfinished } = rendering;
      rendered = { html, waiting, unfinished, mismatches };
    } catch (error) {
      // An error here would stop the page's update, and no text on it would show.
      const reason = visible(String(error));
      const html = unrendered(source, `This text could not be rendered (${escapeHtml(reason)})`);
      const mismatches = throughout(source, `the browser could not render it: ${reason}`);
      rendered = { html, waiting: new Set(), unfinished: false, mismatches };
    }
    if (state !== null && rendered.unfinished) {
      state.results = rendering.used;
      state.last = { source, rendered };
      return rendered;
    }
  }
  if (state !== null) {
    state.results = new Map();
    state.last = { source, rendered };
  }
  return rendered;
}

/**
 * Markdown with math as HTML, asking `repairs` for the formulas nothing else repairs.
 * With the text's `state`, a text that comes after this go's time is spent is not
 * rendered: it shows its last rendering again (or itself, as written, if it has none) and
 * waits for a later go; and a rendering that leaves math for later keeps KaTeX's results
 * for the next.
 */
export function renderMarkdown(
  source: string,
  repairs: ModelRepairs | null = null,
  state: TextState | null = null,
  macros: MacroSet = NO_MACROS,
): Rendered {
  const { html, waiting, unfinished } = renderText(
    source,
    repairs,
    state,
    macros,
    TEXT_LIMITS,
    (env) => ({ html: md.render(source, env), mismatches: [] }),
  );
  return { html, waiting, unfinished };
}

/** What a document's view knows of the revision it renders, besides its text. */
export interface DocumentInput {
  /** The server's block map (living documents, LD-8). */
  blocks: readonly ServerBlock[];
  /** The macros of its front matter. */
  macros: MacroSet;
}

/** A document rendered, with where the two parsers disagree. */
export interface RenderedDocument extends Rendered {
  mismatches: Mismatch[];
}

/**
 * A living document as HTML, as `renderMarkdown` renders a text, with the server's IDs
 * on what it renders (LD-9): each block's element carries `data-block`, its ID, and
 * `data-status`, how the revision changed it when it did; each formula's, `data-math`.
 * A block the server's map has no block for is marked `data-unmatched`, and the disagreements
 * come back as `mismatches`.
 */
export function renderDocument(
  source: string,
  document: DocumentInput,
  repairs: ModelRepairs | null = null,
  state: TextState | null = null,
): RenderedDocument {
  return renderText(source, repairs, state, document.macros, DOCUMENT_LIMITS, (env) => {
    const tokens = documentMd.parse(source, env);
    let mismatches: Mismatch[];
    try {
      const attached = attachIds(blockMap(source, tokens), document.blocks);
      for (const [token, block] of attached.blocks) {
        token.attrSet('data-block', block.id);
        if (block.status !== 'kept') token.attrSet('data-status', block.status);
      }
      for (const token of attached.unmatched) token.attrSet('data-unmatched', '');
      for (const [token, id] of attached.spans) token.meta = { ...(token.meta ?? {}), span: id };
      mismatches = attached.mismatches;
    } catch (error) {
      // The document still renders, without IDs, and says why.
      mismatches = throughout(source, `the browser could not map its parse: ${String(error)}`);
    }
    for (const token of tokens) {
      if (token.type === 'math_block' || token.type === 'math_block_label') {
        token.meta = { ...(token.meta ?? {}), tex: bareTex(source, token) };
      }
    }
    return { html: documentMd.renderer.render(tokens, documentMd.options, env), mismatches };
  });
}
