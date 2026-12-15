// SPDX-License-Identifier: MIT
/**
 * The document editor's decisions about its views, apart from the view
 * (DocumentEditor.svelte): which view a draft opens in, when the Rich view cannot take
 * it, and what the toolbar writes into the Markdown of the Source view.
 */

/** The editor's views: the document to write on, its Markdown, or both. The Rich view is
 * the document as it reads (the owner's decision of 2026-12-15), so there is no preview; a
 * view kept from before, such as `preview`, reads as Rich. */
export type EditorMode = 'rich' | 'source' | 'split';
export const EDITOR_MODES: readonly EditorMode[] = ['rich', 'source', 'split'];

/** What the toolbar formats. */
export type FormatName =
  'bold' | 'italic' | 'code' | 'heading' | 'paragraph' | 'bullets' | 'numbers' | 'quote';

/** The longest draft the Rich view opens: its checks read the whole text again. */
export const MAX_RICH_SOURCE = 300_000;

const KEY = 'document-editor-mode';

/** The view chosen last, kept for the next visit where storage allows; Rich at first. */
export function readMode(storage: Pick<Storage, 'getItem'> | null = browserStorage()): EditorMode {
  try {
    const kept = storage?.getItem(KEY);
    return EDITOR_MODES.find((mode) => mode === kept) ?? 'rich';
  } catch {
    return 'rich';
  }
}

export function keepMode(
  mode: EditorMode,
  storage: Pick<Storage, 'setItem'> | null = browserStorage(),
): void {
  try {
    storage?.setItem(KEY, mode);
  } catch {
    // The choice lasts for this page only.
  }
}

function browserStorage(): Storage | null {
  try {
    return typeof localStorage === 'undefined' ? null : localStorage;
  } catch {
    return null;
  }
}

/** Why the Rich view does not open on `text`, or null when it does. */
export function richRefusal(text: string): string | null {
  if (text.length > MAX_RICH_SOURCE)
    return (
      `This draft has ${text.length.toLocaleString('en')} characters, more than the Rich ` +
      `view edits (${MAX_RICH_SOURCE.toLocaleString('en')}).`
    );
  if (text.includes('\r'))
    return 'This draft has carriage returns, which the Rich view would not keep.';
  if (/^---[ \t]*\n/.test(text) && frontMatterOnly(text))
    return 'This draft is front matter alone, which is YAML.';
  return null;
}

/** Whether a text that begins as front matter holds nothing after its closing line. */
function frontMatterOnly(text: string): boolean {
  const closed = /\n(?:---|\.\.\.)[ \t]*(?:\n|$)/.exec(text);
  return closed !== null && text.slice(closed.index + closed[0].length).trim() === '';
}

/** A text box's value and selection. */
export interface Edited {
  value: string;
  start: number;
  end: number;
}

const WRAPS: Partial<Record<FormatName, string>> = { bold: '**', italic: '*', code: '`' };
const LINE_MARK = /^(?:#{1,6}[ \t]+|[-*+][ \t]+|\d{1,9}[.)][ \t]+|>[ \t]?)/;

/**
 * The toolbar's formatting, written as Markdown around or before the selection of the
 * Source view: marks wrap the selected text, and a heading, a list or a quote marks each
 * selected line, in place of the mark it has.
 */
export function formatSource(edited: Edited, name: FormatName, level = 2): Edited {
  const { value, start, end } = edited;
  const wrap = WRAPS[name];
  if (wrap !== undefined)
    return {
      value: value.slice(0, start) + wrap + value.slice(start, end) + wrap + value.slice(end),
      start: start + wrap.length,
      end: end + wrap.length,
    };
  const first = value.lastIndexOf('\n', start - 1) + 1;
  const found = value.indexOf('\n', end);
  const last = found < 0 ? value.length : found;
  const marked = value
    .slice(first, last)
    .split('\n')
    .map((line, index) => {
      const bare = line.replace(LINE_MARK, '');
      if (name === 'heading') return `${'#'.repeat(Math.min(6, Math.max(1, level)))} ${bare}`;
      if (name === 'bullets') return `- ${bare}`;
      if (name === 'numbers') return `${index + 1}. ${bare}`;
      if (name === 'quote') return `> ${bare}`;
      return bare;
    })
    .join('\n');
  return {
    value: value.slice(0, first) + marked + value.slice(last),
    start: first,
    end: first + marked.length,
  };
}

/** Why a formula cannot be written between dollars as given, or null when it can. */
export function equationRefusal(tex: string): string | null {
  const trimmed = tex.trim();
  if (!trimmed) return 'Enter the LaTeX of the formula.';
  // A dollar sign that no backslash escapes would end the formula early.
  if (/(?<!\\)(?:\\\\)*\$/.test(trimmed)) return 'Write a dollar sign inside a formula as \\$.';
  if (/\n[ \t]*\n/.test(trimmed)) return 'A formula cannot hold a blank line.';
  return null;
}

/** A formula as the Source view takes it: between dollars, displayed on lines of its own. */
export function equationSource(edited: Edited, tex: string, display: boolean): Edited {
  const { value, start, end } = edited;
  const trimmed = tex.trim();
  let written = `$${trimmed}$`;
  if (display) {
    const before = value.slice(0, start);
    const after = value.slice(end);
    const lead =
      before === '' || before.endsWith('\n\n') ? '' : before.endsWith('\n') ? '\n' : '\n\n';
    const tail =
      after === '' || after.startsWith('\n\n') ? '' : after.startsWith('\n') ? '\n' : '\n\n';
    written = `${lead}$$\n${trimmed}\n$$${tail}`;
  }
  const caret = start + written.length;
  return { value: value.slice(0, start) + written + value.slice(end), start: caret, end: caret };
}
