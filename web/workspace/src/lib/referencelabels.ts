// SPDX-License-Identifier: MIT
/**
 * Which labels name one reference: `[Table 1]` finds `[table  1]: https://…`, since labels
 * are compared without regard to case or to how much white space they hold, and a label of
 * white space alone names nothing.
 *
 * What counts as white space there is Python's (`str.isspace()`), as for dollar math, since
 * the server's parser reads labels so (markdown-it-py 4.2). markdown-it counts only spaces,
 * tabs and line ends, as CommonMark does; before 15.1 it counted JavaScript's white space,
 * nearly Python's. Text pasted from a web page or a PDF has no-break spaces, so without this
 * rule a link with one in its label would show as bracketed text here and be a link on the
 * server, and a line `[ ]: https://…` with a no-break space between its brackets would show
 * nowhere here and be a paragraph there: other blocks and formulas than the server's (LD-5,
 * LD-9).
 *
 * markdown-it keeps a text's definitions in the parse's environment, by label, and looks each
 * reference up there. The rule that reads a definition is wrapped, so that both use the label
 * as the server has it.
 */
import type { Env, MarkdownIt } from 'markdown-it';
import { PY_SPACES } from './dollarmath';

/** A label as the server compares it, of one markdown-it has made ready to compare. */
function asCompared(label: unknown): string {
  return String(label).replace(PY_SPACES, ' ').replace(/^ | $/g, '');
}

/** A text's definitions, kept and found by the label as the server compares it. */
function definitions(): NonNullable<Env['references']> {
  return new Proxy<NonNullable<Env['references']>>(
    {},
    {
      get: (kept, label) => kept[asCompared(label)],
      set(kept, label, definition) {
        const name = asCompared(label);
        if (name !== '') kept[name] = definition;
        return true;
      },
    },
  );
}

export function referenceLabels(md: MarkdownIt): void {
  const ruler = md.block.ruler;
  // markdown-it keeps its rules in `__rules__`, with each rule's function in `fn`.
  const rule = ruler.__rules__.find(({ name }) => name === 'reference')!;
  const read = rule.fn;
  rule.fn = (state, startLine, endLine, silent) => {
    state.env.references ??= definitions();
    const before = state.tokens.length;
    if (!read(state, startLine, endLine, silent)) return false;
    // The token the rule leaves for a definition holds its label; only a silent call leaves none.
    const made = state.tokens[before];
    if (made === undefined || asCompared(made.meta?.label) !== '') return true;
    // White space alone: no definition, so the lines are read as any others.
    state.tokens.length = before;
    state.line = startLine;
    return false;
  };
  ruler.__cache__ = null;
}
