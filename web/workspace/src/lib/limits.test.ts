// SPDX-License-Identifier: MIT
// What a short text may make. In a reply of 80 KB, a definition with a long address used
// many times made 400 million characters of HTML, and one of 200 KB more than a string holds,
// so that the chat showed nothing (GHSA-jhpg-x5vq-g93g). The server runs the same texts
// through its parser (packages/orchestrator, test_document_parser.py).
import { beforeEach, describe, expect, it } from 'vitest';
import { linksIn } from './approval';
import type { ServerBlock } from './attach';
import { blockMap } from './blockmap';
import limits from './limits.fixtures.json';
import { NO_MACROS } from './macros';
import {
  DOCUMENT_LIMITS,
  documentParser,
  forgetResults,
  MAX_RENDERED,
  renderDocument,
  renderMarkdown,
} from './markdown';

type Part = string | (Part | number)[];
/** A block's kind, depth, first line and end line. */
type Row = [string, number, number, number];
/** A formula's block, kind and TeX. */
type Formula = [number, 'inline' | 'display', string];
interface Case {
  name: string;
  text: Part[];
  blocks?: Row[];
  browser?: Row[];
  server?: Row[];
  math?: { browser: Formula[]; server: Formula[] };
  links: { browser: number; server: number };
}
const cases = limits.cases as Case[];

function written(parts: Part[]): string {
  return parts
    .map((part) =>
      typeof part === 'string'
        ? part
        : written(part.slice(0, -1) as Part[]).repeat(part[part.length - 1] as number),
    )
    .join('');
}

/** What a text may make at most: 4 million characters of cells filled in for short rows, and
 * twenty for each of its own, escaped, in an address shown or in a link's element. */
function most(text: string): number {
  return 4_000_000 + 20 * text.length;
}

/** The formulas of one block. */
function inBlock(formulas: Formula[], index: number): Formula[] {
  return formulas.filter(([block]) => block === index);
}

/** The server's block map of these blocks and formulas, `b1-m2` the second one of `b1`. */
function serverBlocks(rows: Row[], formulas: Formula[]): ServerBlock[] {
  return rows.map(([kind, depth, first, end], index) => ({
    id: `b${index + 1}`,
    kind,
    depth,
    lines: [first, end],
    status: 'added',
    math: inBlock(formulas, index).map(([, how, tex], at) => ({
      id: `b${index + 1}-m${at + 1}`,
      kind: how,
      tex,
    })),
  }));
}

beforeEach(() => forgetResults());

describe('texts at the limits', () => {
  for (const { name, text: parts, blocks, browser, server, math, links } of cases) {
    const text = written(parts);
    const mine = browser ?? blocks!;
    const theirs = server ?? blocks!;
    const formulas = math ?? { browser: [], server: [] };

    it(`reads ${name} within them`, () => {
      const tokens = documentParser.parse(text, {});
      const found = blockMap(text, tokens);
      expect(found.blocks.map((block) => [block.kind, block.depth, ...block.lines])).toEqual(mine);
      expect(found.spans.map((span) => [span.block, span.kind, span.tex])).toEqual(
        formulas.browser,
      );
      const made = tokens
        .flatMap((token) => token.children ?? [])
        .filter((token) => token.type === 'link_open' || token.type === 'image');
      expect(made.length).toBe(links.browser);
      // The list beside a reply names each of them, and the definition.
      expect(linksIn(text).length).toBe(links.browser + (links.server > 0 ? 1 : 0));
    });

    it(`shows ${name} in a reply and in a document`, () => {
      expect(text.length).toBeLessThanOrEqual(MAX_RENDERED);
      expect(renderMarkdown(text).html.length).toBeLessThan(most(text));
      const saved = serverBlocks(theirs, formulas.server);
      const input = { blocks: saved, macros: NO_MACROS };
      const { html, mismatches } = renderDocument(text, input);
      expect(html.length).toBeLessThan(most(text));
      // Only what both read alike has an ID (LD-9).
      const alike = mine.filter((row) => theirs.some((other) => String(other) === String(row)));
      expect(html.match(/ data-block="/g)?.length ?? 0).toBe(alike.length);
      const kept = saved.filter(
        (_, at) => String(inBlock(formulas.browser, at)) === String(inBlock(formulas.server, at)),
      );
      expect([...html.matchAll(/ data-math="([^"]*)"/g)].map(([, id]) => id)).toEqual(
        kept.flatMap((block) => block.math.map(({ id }) => id)),
      );
      expect(mismatches.length > 0).toBe(alike.length < mine.length || kept.length < saved.length);
    });
  }

  it('shows a reply of many wide tables, and a document as long as one may be', () => {
    const row = (cell: string) => `|${cell.repeat(250)}\n`;
    const table = `${row('a|')}${row(':-:|')}${'|a|\n'.repeat(262)}\n`;
    const reply = table.repeat(Math.floor(MAX_RENDERED / table.length));
    expect(renderMarkdown(reply).html.length).toBeLessThan(most(reply));
    const half = DOCUMENT_LIMITS.rendered / 2;
    const definition = `[a]: https://example.org/ '${'"'.repeat(half - 100)}'\n\n`;
    const long = definition + '![][a]'.repeat(Math.floor(half / 6));
    const { html } = renderDocument(long, { blocks: [], macros: NO_MACROS });
    expect(html.length).toBeLessThan(most(long));
    expect(html).not.toContain('shown as written');
  });
});
