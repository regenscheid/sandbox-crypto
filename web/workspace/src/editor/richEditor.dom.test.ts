// SPDX-License-Identifier: MIT
import { afterEach, describe, expect, it } from 'vitest';
import { NO_MACROS } from '../lib/macros';
import { readDialect } from './dialect';
import { createRichEditor, type RichCallbacks, type RichEditor } from './richEditor';

interface Opened {
  editor: RichEditor;
  root: HTMLElement;
  /** The draft after the edits made so far, checked as a save checks it. */
  source(): string;
  /** The draft as last given to `onChange`, which typing reaches before its check. */
  unchecked(): string;
  /** The edits refused so far, each with its reason. */
  errors: string[];
  /** Put the caret after the first occurrence of `text` in the source. */
  after(text: string): void;
  /** Select the first occurrence of `text` in the source. */
  select(text: string): void;
  /** Press a key in the editor, as the keyboard does. */
  press(key: string): void;
}

const open: RichEditor[] = [];

async function edit(initial: string, more: Partial<RichCallbacks> = {}): Promise<Opened> {
  const root = document.createElement('div');
  document.body.append(root);
  let source = initial;
  const errors: string[] = [];
  const editor = await createRichEditor(root, initial, {
    onChange: (value) => {
      source = value;
    },
    onError: (message) => errors.push(message),
    onSelect: () => {},
    onEquation: () => {},
    macros: () => NO_MACROS,
    ...more,
  });
  open.push(editor);
  const place = (text: string): number => {
    editor.flush();
    const found = source.indexOf(text);
    if (found < 0) throw new Error(`the source does not hold ${JSON.stringify(text)}`);
    return found;
  };
  return {
    editor,
    root,
    // As a save reads it: what was typed is checked first.
    source: () => {
      editor.flush();
      return source;
    },
    unchecked: () => source,
    errors,
    after: (text) => {
      const end = place(text) + text.length;
      editor.selectRange(end, end);
    },
    select: (text) => editor.selectRange(place(text), place(text) + text.length),
    press: (key) => {
      const surface = root.querySelector('.ProseMirror');
      surface?.dispatchEvent(
        new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true }),
      );
    },
  };
}

afterEach(async () => {
  for (const editor of open.splice(0)) await editor.destroy();
  document.body.replaceChildren();
});

describe('the Rich view shows the draft', () => {
  it('shows headings, text and formulas', async () => {
    const { root, editor } = await edit('# Bounds\n\nLet $n > 0$.\n\n$$\na = b\n$$\n');
    expect(root.querySelector('h1')?.textContent).toBe('Bounds');
    expect(root.querySelectorAll('span.rich-formula').length).toBe(1);
    expect(root.querySelectorAll('div.rich-formula').length).toBe(1);
    expect(root.querySelector('span.rich-formula')?.getAttribute('data-tex')).toBe('n > 0');
    expect(root.querySelector('.katex')).not.toBeNull();
    expect(editor.fidelity()).toEqual({ formulas: 2, differing: 0 });
  });

  it('reads math where the renderer does, and nowhere else', async () => {
    const source = [
      'It costs $5 and $10, with \\(x^2\\) and $$y$$ shown.',
      '',
      '$$\\begin{aligned}',
      'a &= b \\\\',
      '+ c',
      '- d',
      '\\end{aligned}$$',
      '',
      'After.',
    ].join('\n');
    const { root, editor } = await edit(source);
    const formulas = [...root.querySelectorAll('.rich-formula')].map((item) =>
      item.getAttribute('data-tex'),
    );
    expect(formulas).toEqual([
      'x^2',
      'y',
      '\\begin{aligned}\na &= b \\\\\n+ c\n- d\n\\end{aligned}',
    ]);
    // The equation's lines began no list, and the text after it is a paragraph.
    expect(root.querySelector('ul')).toBeNull();
    expect(root.querySelector('.ProseMirror')?.lastElementChild?.textContent).toBe('After.');
    expect(root.querySelector('p')?.textContent).toContain('It costs $5 and $10');
    expect(editor.fidelity()).toEqual({ formulas: 3, differing: 0 });
  });

  it('shows front matter and the marker lines of a theorem-like block', async () => {
    const source = '---\ntitle: T\n---\n\n::: lemma (bound)\nFor $n$.\n:::\n';
    const { root } = await edit(source);
    expect(root.querySelector('.rich-front-matter pre')?.textContent).toBe('title: T');
    expect(root.querySelector('.rich-theorem-head')?.textContent).toBe('Lemma (bound).');
    expect(root.querySelector('.rich-theorem-end')).not.toBeNull();
    expect(root.querySelector('hr')).toBeNull();
  });
});

describe('what the Rich view shows is inert', () => {
  it('loads no image, follows no link and reads raw HTML as text', async () => {
    const source = [
      '![chart](https://example.org/a.png) and ![local](/api/v0/logout)',
      '',
      '[safe](https://example.org/) [script](javascript:alert(1)) [relative](../x)',
      '',
      '<img src="https://example.org/b.png"> and <b>bold</b>',
      '',
      '<script>alert(1)</script>',
    ].join('\n');
    const { root } = await edit(source);
    // The editor's own caret helper is an `img` without an address; nothing else is one.
    expect(
      root.querySelectorAll('img[src], img[alt]:not(.ProseMirror-separator), script, iframe, b')
        .length,
    ).toBe(0);
    expect(root.querySelectorAll('[src], [href]').length).toBe(0);
    expect([...root.querySelectorAll('.rich-image')].map((item) => item.textContent)).toEqual([
      'image: chart',
      'image: local',
    ]);
    const links = [...root.querySelectorAll('a.rich-link')];
    expect(links.map((item) => item.textContent)).toContain('safe');
    expect(links.find((item) => item.textContent === 'safe')?.className).toBe('rich-link');
    expect(root.textContent).toContain('<img src="https://example.org/b.png">');
    expect(root.textContent).toContain('<script>alert(1)</script>');
  });

  it("draws a formula with the renderer's settings: no link, no definition", async () => {
    const { root } = await edit('See $\\href{https://example.org}{x}$ and $\\def\\a{b}\\a$.');
    expect(root.querySelector('.rich-formula a')).toBeNull();
    expect(root.querySelector('.math-skipped')?.textContent).toContain('may not define macros');
  });

  it('reads only the tables and strikethrough of the additions to Markdown', async () => {
    const source = [
      '| a | b |',
      '| - | - |',
      '| 1 | 2 |',
      '',
      '~~gone~~ and ~kept~',
      '',
      '- [ ] a task, https://example.org/bare and a note[^1]',
    ].join('\n');
    const { root } = await edit(source);
    expect(root.querySelector('table')).not.toBeNull();
    expect(root.querySelector('del, s')?.textContent).toBe('gone');
    expect(root.textContent).toContain('~kept~');
    expect(root.querySelector('input')).toBeNull();
    expect(root.querySelector('li')?.textContent).toContain('[ ] a task');
    expect(root.querySelector('li a')).toBeNull();
    expect(root.textContent).toContain('[^1]');
  });
});

describe('an edit changes only what it touched in the source', () => {
  const written = [
    'Setext heading',
    '==============',
    '',
    '__A claim__ with $x+1$, \\(y\\) and [support][ref],',
    'wrapped onto a second line.',
    '',
    '* one',
    '* two',
    '',
    'Final paragraph.',
    '',
    '[ref]: https://example.org/',
    '',
  ].join('\n');

  it('keeps every other character as written when text is typed', async () => {
    const { editor, source, after, errors } = await edit(written);
    after('Final paragraph.');
    editor.insertText(' Extra.');
    expect(source()).toBe(written.replace('Final paragraph.', 'Final paragraph. Extra.'));
    after('second line');
    editor.insertText('!');
    expect(source()).toBe(
      written
        .replace('Final paragraph.', 'Final paragraph. Extra.')
        .replace('second line.', 'second line!.'),
    );
    expect(errors).toEqual([]);
  });

  it('formats a selection', async () => {
    const { editor, source, select } = await edit('Proof outline of the bound.\n');
    select('Proof outline');
    editor.format('bold');
    expect(source()).toBe('**Proof outline** of the bound.\n');
    select('bound');
    editor.format('italic');
    expect(source()).toBe('**Proof outline** of the *bound*.\n');
  });

  it('turns a paragraph into a heading, a list and back', async () => {
    const { editor, source, after } = await edit('One.\n\nTwo.\n\nThree.\n');
    after('Two');
    editor.format('heading', 2);
    expect(source()).toBe('One.\n\n## Two.\n\nThree.\n');
    editor.format('paragraph');
    expect(source()).toBe('One.\n\nTwo.\n\nThree.\n');
    editor.format('bullets');
    expect(source()).toMatch(/^One\.\n\n[*-] Two\.\n\nThree\.\n$/);
  });

  it("adds to a list with the list's own marker", async () => {
    const { editor, source, after, press } = await edit('- one\n- two\n\nLast.\n');
    after('one');
    press('Enter');
    editor.insertText('new');
    expect(source()).toBe('- one\n- new\n- two\n\nLast.\n');
  });

  it('leaves marks that touch as written, in a paragraph with a formula', async () => {
    // The editor's own spelling of `*Then **b*** $x$ end.` has `__b__`.
    const { editor, source, after, select, errors } = await edit(
      'Let us write $x$ here.\n\n*Then **b*** $x$ end.\n\nLast.\n',
    );
    select('Let');
    editor.format('bold');
    select('here');
    editor.format('italic');
    const formatted = '**Let** us write $x$ *here*.\n\n*Then **b*** $x$ end.\n\n';
    expect(source()).toBe(`${formatted}Last.\n`);
    after('Last');
    editor.format('bullets');
    expect(source()).toBe(`${formatted}* Last.\n`);
    expect(errors).toEqual([]);
  });

  it('makes code of a selection, and nothing of a caret', async () => {
    const { editor, source, after, select } = await edit('One two.\n');
    after('One');
    editor.format('code');
    editor.insertText('more');
    expect(source()).toBe('Onemore two.\n');
    select('two');
    editor.format('code');
    expect(source()).toBe('Onemore `two`.\n');
  });

  it("changes a formula's LaTeX and keeps its delimiters", async () => {
    const { editor, source, select, root } = await edit(written);
    select('$x+1$');
    expect(editor.equation()).toEqual({ value: 'x+1', display: false });
    editor.insertEquation('x+2', false);
    expect(source()).toBe(written.replace('$x+1$', '$x+2$'));
    expect(root.querySelector('span.rich-formula')?.getAttribute('data-tex')).toBe('x+2');
    select('\\(y\\)');
    editor.insertEquation('y^2', false);
    expect(source()).toBe(written.replace('$x+1$', '$x+2$').replace('\\(y\\)', '\\(y^2\\)'));
  });

  it('opens a formula on a single click, selected, with where it is drawn', async () => {
    let opened = 0;
    let at: number | undefined;
    const { editor, root, source, select } = await edit(written, {
      onEquation: (place) => {
        opened += 1;
        at = place;
      },
    });
    expect(editor.equation()).toBeNull();
    expect(editor.equationBox()).toBeNull();
    const formula = root.querySelector<HTMLElement>('span.rich-formula')!;
    expect(formula.title).toBe('Click to edit the formula');
    formula.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
    expect(opened).toBe(1);
    expect(editor.equation()).toEqual({ value: 'x+1', display: false });
    expect(editor.equationBox()).not.toBeNull();
    // A click on text opens nothing.
    root
      .querySelector('p')!
      .dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
    expect(opened).toBe(1);
    // The form edits the formula it was opened on, wherever the caret has gone since.
    expect(at).toBeDefined();
    select('\\(y\\)');
    expect(editor.equation(at)).toEqual({ value: 'x+1', display: false });
    editor.insertEquation('x+5', false, at);
    expect(source()).toBe(written.replace('$x+1$', '$x+5$'));
  });

  it('makes a formula of dollars typed around one', async () => {
    const { editor, source, after, root } = await edit('Final paragraph.\n');
    after('paragraph.');
    editor.insertText(' Let $y=1$ hold.');
    expect(root.querySelector('span.rich-formula')?.getAttribute('data-tex')).toBe('y=1');
    expect(source()).toBe('Final paragraph. Let $y=1$ hold.\n');
  });

  it('keeps a typed dollar sign text', async () => {
    const { editor, source, after, root, errors } = await edit('It costs.\n');
    after('costs');
    editor.insertText(' $5 and $10');
    expect(root.querySelector('.rich-formula')).toBeNull();
    expect(source()).toBe('It costs $5 and $10.\n');
    expect(errors).toEqual([]);
  });

  it('escapes a typed dollar that the renderer would read as the start of a formula', async () => {
    const { editor, source, after, root } = await edit('It costs b$ now.\n');
    after('costs ');
    editor.insertText('$');
    // Text in the editor, and text in what is saved: `$b$` unescaped would be math.
    expect(root.querySelector('.rich-formula')).toBeNull();
    expect(root.querySelector('p')?.textContent).toBe('It costs $b$ now.');
    expect(readDialect(source()).formulas).toEqual([]);
    expect(source()).toContain('\\$');
  });

  it('makes no formula over one that is already there', async () => {
    const { editor, source, after, root } = await edit('Costs $5 with $x$ here.\n');
    after('$x$');
    editor.insertText(' and b$');
    expect(
      [...root.querySelectorAll('.rich-formula')].map((item) => item.getAttribute('data-tex')),
    ).toEqual(['x']);
    expect(readDialect(source()).formulas).toEqual([{ tex: 'x', display: false }]);
  });

  it('inserts a displayed equation as a block of its own', async () => {
    const { editor, source, after, root } = await edit('Before.\n\nAfter.\n');
    after('Before.');
    editor.insertEquation('a = b', true);
    expect(root.querySelector('div.rich-formula')?.getAttribute('data-tex')).toBe('a = b');
    expect(source()).toBe('Before.\n\n$$\na = b\n$$\n\nAfter.\n');
  });

  it('writes no placeholder for a blank paragraph', async () => {
    const { editor, source, after, press, errors } = await edit('One.\n\nTwo.\n');
    after('One.');
    press('Enter');
    expect(source()).toBe('One.\n\nTwo.\n');
    editor.insertText('Between.');
    expect(source()).toBe('One.\n\nBetween.\n\nTwo.\n');
    expect(source()).not.toContain('<br');
    expect(errors).toEqual([]);
  });

  it('writes a space typed at the end of a line as a space', async () => {
    const lines = 'First line of the paragraph,\nsecond line of it.\n';
    const { editor, source, after } = await edit(lines);
    after('paragraph,');
    editor.insertText(' and');
    editor.insertText(' ');
    // A save between the space and the next word: Markdown keeps no space there.
    expect(source()).toBe('First line of the paragraph, and \nsecond line of it.\n');
    editor.insertText('more');
    expect(source()).toBe('First line of the paragraph, and more\nsecond line of it.\n');
    after('of it.');
    editor.insertText(' ');
    expect(source()).not.toContain('&#x20;');
  });

  it('checks typing when it rests, and writes what would read otherwise in another way', async () => {
    const { editor, source, unchecked, after, root, errors } = await edit('A product here.\n');
    after('product');
    // A lone star is text in the editor; beside another it would begin emphasis.
    editor.insertText(' of a');
    expect(unchecked()).toBe('A product of a here.\n');
    after('here');
    editor.insertText(' x*y*z');
    expect(root.querySelector('em')?.textContent).toBe('y');
    expect(source()).toBe('A product of a here x*y*z.\n');
    expect(errors).toEqual([]);
  });

  it('sets off what stands between the marker lines of a theorem-like block', async () => {
    const { root } = await edit(
      'Before.\n\n::: lemma (bound)\nFor $n$.\n\nAnd more.\n:::\n\nAfter.\n',
    );
    const inside = [...root.querySelectorAll('.rich-in-theorem')].map((item) => item.textContent);
    expect(inside.length).toBe(2);
    expect(inside[1]).toBe('And more.');
    expect(root.querySelector('.ProseMirror')?.lastElementChild?.className ?? '').not.toContain(
      'rich-in-theorem',
    );
  });

  it('leaves front matter and theorem markers as written', async () => {
    const source =
      '---\ntitle: T\nmacros:\n  \\R: "\\\\mathbb{R}"\n---\n\n::: lemma (bound)\nFor $n$.\n:::\n';
    const opened = await edit(source);
    opened.after('For $n$');
    opened.editor.insertText(' large');
    expect(opened.source()).toBe(source.replace('For $n$.', 'For $n$ large.'));
  });

  it('shows another text when the source is edited elsewhere', async () => {
    const { editor, root, source } = await edit('One.\n');
    const other = '# Title\n\nTwo with $z$.\n';
    editor.setSource(other);
    expect(root.querySelector('h1')?.textContent).toBe('Title');
    const caret = other.indexOf('Two') + 3;
    editor.selectRange(caret, caret);
    editor.insertText('!');
    expect(source()).toBe('# Title\n\nTwo! with $z$.\n');
  });

  it('gives the passage of the source a selection covers', async () => {
    const { editor, select } = await edit(written);
    select('A claim');
    expect(editor.selection()).toEqual({
      start: written.indexOf('A claim'),
      end: written.indexOf('A claim') + 7,
      quote: 'A claim',
    });
    select('$x+1$');
    expect(editor.selection()?.quote).toBe('$x+1$');
  });
});

describe('comments on the text', () => {
  const text = 'A claim about $x+1$ here.\n\n$$\na = b\n$$\n\nLast words.\n';
  const at = (words: string) => ({
    start: text.indexOf(words),
    end: text.indexOf(words) + words.length,
  });

  it('marks the text of threads, the one being read more strongly', async () => {
    const { editor, root } = await edit(text);
    editor.setMarks(
      [
        { id: 't1', ...at('claim about'), whole: false },
        { id: 't2', ...at('$x+1$'), whole: false },
        { id: 't3', ...at('$$\na = b\n$$'), whole: false },
        { id: 't4', ...at('Last words.'), whole: true },
      ],
      't2',
    );
    const marked = (id: string) => [...root.querySelectorAll(`[data-thread="${id}"]`)];
    expect(marked('t1').map((item) => item.textContent)).toEqual(['claim about']);
    expect(marked('t2')[0]?.querySelector('.rich-formula, .katex')).not.toBeNull();
    expect(marked('t2')[0]?.className).toContain('active');
    expect(marked('t3').some((item) => item.matches('div.rich-formula'))).toBe(true);
    expect(marked('t4')[0]?.className).toContain('rich-comment-whole');
    editor.setMarks([], null);
    expect(root.querySelector('[data-thread]')).toBeNull();
  });

  it('takes the marks away once the text is edited, since their places are no longer its', async () => {
    const { editor, root, after } = await edit(text);
    editor.setMarks([{ id: 't1', ...at('claim about'), whole: false }], null);
    expect(root.querySelector('[data-thread]')).not.toBeNull();
    after('here');
    editor.insertText('!');
    expect(root.querySelector('[data-thread]')).toBeNull();
  });

  it('says which thread marked text belongs to when it is chosen', async () => {
    const chosen: string[] = [];
    const { editor, root } = await edit(text, { onThread: (id) => chosen.push(id) });
    editor.setMarks([{ id: 't1', ...at('claim about'), whole: false }], null);
    const mark = root.querySelector<HTMLElement>('[data-thread="t1"]')!;
    mark.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
    expect(chosen).toEqual(['t1']);
  });
});

describe('recorded files and charts', () => {
  it('draws a path image where a file is recorded for it, by its place among such images', async () => {
    const asked: [string, number, string][] = [];
    let removed = 0;
    const { root, editor } = await edit(
      'See ![first](plots/t.svg) and ![second](plots/t.svg), and ![web](https://example.org/a.png).\n',
      {
        figure(path, nth, alt) {
          asked.push([path, nth, alt]);
          if (!path.startsWith('plots/')) return null;
          return (target) => {
            target.textContent = `drawn ${alt}`;
            return () => {
              removed += 1;
            };
          };
        },
      },
    );
    expect(asked).toEqual([
      ['plots/t.svg', 0, 'first'],
      ['plots/t.svg', 1, 'second'],
      ['https://example.org/a.png', 0, 'web'],
    ]);
    expect([...root.querySelectorAll('.rich-figure')].map((item) => item.textContent)).toEqual([
      'drawn first',
      'drawn second',
    ]);
    expect(root.querySelector('.rich-image')?.textContent).toBe('image: web');
    expect(root.querySelector('img[src]')).toBeNull();
    await editor.destroy();
    open.splice(0);
    expect(removed).toBe(2);
  });

  it('draws each chart below its text, given the charts before it', async () => {
    const asked: [string, readonly string[]][] = [];
    const chart = (name: string) => ['```vega-lite', `{"mark":"${name}"}`, '```'].join('\n');
    const { root } = await edit(
      `${chart('bar')}\n\nBetween.\n\n${chart('line')}\n\n\`\`\`python\nx = 1\n\`\`\`\n`,
      {
        chart(source, earlier) {
          asked.push([source, earlier]);
          return (target) => {
            target.textContent = `chart of ${source}`;
            return () => {};
          };
        },
      },
    );
    expect(asked.at(-2)).toEqual(['{"mark":"bar"}', []]);
    expect(asked.at(-1)).toEqual(['{"mark":"line"}', ['{"mark":"bar"}']]);
    expect([...root.querySelectorAll('.rich-chart')].map((item) => item.textContent)).toEqual([
      'chart of {"mark":"bar"}',
      'chart of {"mark":"line"}',
    ]);
  });
});

describe('where the caret is put', () => {
  it('opens with a caret in the text, so that typing never replaces front matter', async () => {
    const text = '---\ntitle: T\n---\n\nFirst words.\n';
    const { editor, source, errors } = await edit(text);
    editor.insertText('Typed. ');
    expect(source()).toBe('---\ntitle: T\n---\n\nTyped. First words.\n');
    expect(errors).toEqual([]);
  });

  it('takes no typing for front matter or a marker line that is selected', async () => {
    const text = '---\ntitle: T\n---\n\n::: lemma (bound)\nFor $n$.\n:::\n';
    const { editor, source, select, root } = await edit(text);
    select('---\ntitle: T\n---');
    editor.insertText('x');
    select('::: lemma (bound)');
    editor.insertText('y');
    expect(source()).toBe(text);
    expect(root.querySelector('.rich-front-matter')).not.toBeNull();
    expect(root.querySelector('.rich-theorem-head')).not.toBeNull();
  });

  it('keeps the caret in its place when another text is shown', async () => {
    const before = '# Title\n\nFirst paragraph.\n\nSecond paragraph.\n';
    const { editor, source, after } = await edit(before);
    after('Second');
    // Another author's revision, which changed text after the caret, and then before it.
    editor.setSource(before.replace('Second paragraph.', 'Second paragraph, changed.'));
    editor.insertText('!');
    expect(source()).toContain('Second! paragraph, changed.');
    editor.setSource(source().replace('# Title', '# A longer title'));
    editor.insertText('?');
    // Near where it was: after the first paragraph, not at the start of the document.
    expect(source().indexOf('?')).toBeGreaterThan(source().indexOf('First paragraph.'));
  });
});
