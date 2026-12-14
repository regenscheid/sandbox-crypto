// SPDX-License-Identifier: MIT
import { describe, expect, it } from 'vitest';
import documents from '../lib/documents.fixtures.json';
import dollars from '../lib/dollarmath.fixtures.json';
import delimiters from '../lib/mathdelimiters.fixtures.json';
import { readDialect } from './dialect';

/** Each placed formula as the source writes it, in order. */
function written(source: string): string[] {
  return [...readDialect(source).spans.values()].map((span) => source.slice(span.start, span.end));
}

/** Each placed block's kind and text, in order. */
function blocks(source: string): [string, string][] {
  return [...readDialect(source).blocks.values()].map((block) => [
    block.kind,
    source.slice(block.start, block.end),
  ]);
}

describe('where the renderer reads formulas within text', () => {
  it('places formulas in a paragraph, also across its lines', () => {
    const source = 'Let $a$ and $b = 2$,\n  with $$c$$ shown and $d\n  = e$ split.';
    expect(written(source)).toEqual(['$a$', '$b = 2$', '$$c$$', '$d\n  = e$']);
    expect(readDialect(source).unplaced).toBe(0);
  });

  it('reads an amount as text, as the renderer does', () => {
    expect(written('It costs $5 and $10, or \\$7.')).toEqual([]);
    expect(readDialect('It costs $5 and $10.').formulas).toEqual([]);
  });

  it('keeps an escaped dollar inside a formula', () => {
    expect(written('The price $p = \\$3$ holds.')).toEqual(['$p = \\$3$']);
  });

  it("places LaTeX's own delimiters", () => {
    const source = 'Inline \\(x^2\\) and shown \\[ y = 1 \\] here.';
    expect(written(source)).toEqual(['\\(x^2\\)', '\\[ y = 1 \\]']);
    expect([...readDialect(source).spans.values()].map((span) => span.display)).toEqual([
      false,
      true,
    ]);
  });

  it('places formulas in list items, quotes and nested blocks', () => {
    const source = [
      '- first $a$',
      '  continued $b$',
      '- second',
      '',
      '  > quoted $c$',
      '  > and $d$',
      '',
      '1. numbered $e$',
    ].join('\n');
    expect(written(source)).toEqual(['$a$', '$b$', '$c$', '$d$', '$e$']);
    expect(readDialect(source).unplaced).toBe(0);
  });

  it('places formulas in headings and table cells', () => {
    const source = [
      '# The bound $n^2$',
      '',
      'Setext $s$',
      '======',
      '',
      '| name | cost |',
      '| --- | --- |',
      '| $a$ | $2^{80}$ |',
      '| $b$ | $a$ |',
    ].join('\n');
    expect(written(source)).toEqual(['$n^2$', '$s$', '$a$', '$2^{80}$', '$b$', '$a$']);
    expect(readDialect(source).unplaced).toBe(0);
  });

  it('leaves code as code', () => {
    expect(written('Code `$x$` and\n\n    $y$\n\n```\n$z$\n```\n')).toEqual([]);
  });

  it('does not read a formula in an image description', () => {
    const reading = readDialect('![a $x$ b](https://example.org/a.png) and $y$');
    expect([...reading.spans.values()].map((span) => span.tex)).toEqual(['y']);
    expect(reading.unplaced).toBe(0);
  });
});

describe("where the renderer reads the document's own blocks", () => {
  it('places displayed equations, however their delimiters are laid out', () => {
    const source = [
      '$$',
      'a = b',
      '$$',
      '',
      '$$c = d$$',
      '',
      '$$\\begin{aligned}',
      'e &= f \\\\',
      '+ g',
      '\\end{aligned}$$',
      '',
      '\\[',
      'h',
      '\\]',
      '',
      '\\begin{align}',
      'i',
      '\\end{align}',
      '',
      '$$j$$ (eq:1)',
    ].join('\n');
    const found = readDialect(source);
    expect(blocks(source).map(([kind]) => kind)).toEqual([
      'math',
      'math',
      'math',
      'math',
      'math',
      'math',
    ]);
    expect([...found.blocks.values()].map((block) => block.value)).toEqual([
      'a = b',
      'c = d',
      '\\begin{aligned}\ne &= f \\\\\n+ g\n\\end{aligned}',
      'h',
      '\\begin{align}\ni\n\\end{align}',
      'j',
    ]);
    expect([...found.blocks.values()].at(-1)?.label).toBe('eq:1');
    expect(found.unplaced).toBe(0);
  });

  it('places an equation inside a list item and a quote without their markers', () => {
    const source = '- item\n\n  $$\n  a\n  $$\n\n> $$\n> b\n> $$\n';
    const found = [...readDialect(source).blocks.values()];
    expect(found.map((block) => block.value)).toEqual(['a', 'b']);
    expect(found.map((block) => source.slice(block.start, block.start + 2))).toEqual(['$$', '$$']);
  });

  it('places front matter and the marker lines of a theorem-like block', () => {
    const source = [
      '---',
      'title: Bounds',
      '---',
      '',
      '::: lemma (bound)',
      'For $n > 0$.',
      ':::',
      '',
      '::: proof',
      'Open to the end.',
    ].join('\n');
    expect(blocks(source)).toEqual([
      ['front_matter', '---\ntitle: Bounds\n---'],
      ['container_open', '::: lemma (bound)'],
      ['container_close', ':::'],
      ['container_open', '::: proof'],
    ]);
    const found = [...readDialect(source).blocks.values()];
    expect(found[0]?.value).toBe('title: Bounds');
    expect(found[1]?.label).toBe('lemma (bound)');
    expect(written(source)).toEqual(['$n > 0$']);
  });
});

describe('the shared cases of both parsers', () => {
  const sources: string[] = [
    ...(dollars as { cases: { markdown: string }[] }).cases.map((item) => item.markdown),
    ...(delimiters as { cases: { markdown: string }[] }).cases.map((item) => item.markdown),
    ...(documents as { cases: { markdown: string }[] }).cases.map((item) => item.markdown),
  ];

  it('gives each placed formula and block the text the source holds there', () => {
    expect(sources.length).toBeGreaterThan(100);
    let formulas = 0;
    let unplaced = 0;
    for (const source of sources) {
      const reading = readDialect(source);
      formulas += reading.formulas.length;
      unplaced += reading.unplaced;
      // Nothing overlaps: each thing owns its characters.
      const taken = [...reading.blocks.values(), ...reading.spans.values()].sort(
        (a, b) => a.start - b.start,
      );
      for (let index = 1; index < taken.length; index += 1)
        expect(taken[index]!.start, source).toBeGreaterThanOrEqual(taken[index - 1]!.end);
      // Every formula is placed or counted.
      const placed =
        reading.spans.size +
        [...reading.blocks.values()].filter((block) => block.kind === 'math').length;
      expect(placed + reading.unplaced, source).toBe(reading.formulas.length);
    }
    expect(formulas).toBeGreaterThan(100);
    // The share the Rich view cannot show as math: quirks of the rules, such as a `$$`
    // block that ends in the next list item.
    expect(unplaced / formulas).toBeLessThan(0.1);
  });
});
