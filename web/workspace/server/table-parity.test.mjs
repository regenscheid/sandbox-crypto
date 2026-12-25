// SPDX-License-Identifier: MIT
/** Whole documents, not isolated tokens: compare the actual pinned parsers, on tables and on
 * references. */
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { expect, it } from 'vitest';
import { attachIds } from '../src/lib/attach';
import { blockMap } from '../src/lib/blockmap';
import { documentParser } from '../src/lib/markdown';
import tables from '../src/lib/tables.fixtures.json';

function corpus() {
  const sources = tables.cases.map(({ markdown }) => markdown);
  const whitespace = ['\ufeff', '\x1c', '\x1d', '\x1e', '\x1f', '\x85', '\xa0', ' ', '\t', ''];
  let seed = 0x174d;
  const choose = (items) => {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return items[seed % items.length];
  };
  for (let i = 0; i < 1024; i += 1) {
    const edge = choose(whitespace);
    const cell = choose(whitespace);
    const lead = choose(['', '> ', '  ']);
    const header = `${edge}| ${cell}$h_{${i}}$${cell} | right |${edge}`;
    const align = choose(['| --- | --- |', '| :--- | ---: |', '| ---\x85 | --- |']);
    const body = choose([
      `${edge}| ${cell}$b_{${i}}$${cell} | value |${edge}`,
      `| $b_{${i}}$ |`,
      `| $b_{${i}}$ | value | ignored |`,
      `| ${cell}$b_{${i}}$\\${cell} | value |`,
      edge,
    ]);
    let table = [header, align, body].map((line) => lead + line).join('\n');
    if (choose([false, true])) {
      table = '- ' + table.replaceAll('\n', '\n  ');
    }
    const wrapper = choose(['', '::: lemma\n']);
    const separation = choose(['\n', '\n\n']);
    sources.push(
      `# Case ${i} 😀\n\nBefore $p_{${i}}$ and \\(q_{${i}}\\).` + separation +
        wrapper + table + (wrapper ? '\n:::' : '') +
        `\n\n\`\`\`text\n| $code$ |\n\`\`\`\n\nAfter $$a_{${i}}$$.\n`,
    );
  }
  return sources;
}

/** Documents of references and definitions, their labels alike but for white space of every
 * kind, or of nothing else. A formula in a label shows only where the label finds nothing. */
function references() {
  const whitespace = [
    '\ufeff', '\x1c', '\x1f', '\x85', '\x0b', '\f', '\xa0', '\u2009', '\u202f', '\u3000',
    ' ', '  ', '\t', '\n', '',
  ];
  let seed = 0x2f1b;
  const choose = (items) => {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return items[(seed >>> 12) % items.length];
  };
  const space = () => choose(whitespace);
  const sources = [];
  for (let i = 0; i < 1024; i += 1) {
    const words = choose([['Table', '1'], ['Lemma', `$l_{${i}}$`], ['\u03a3\u03c3', 'STRASSE'], ['', '']]);
    const label = () => space() + words.join(space()) + space();
    const use = () =>
      choose([
        `[${label()}]`, `[${label()}][]`, `[the $t_{${i}}$][${label()}]`, `![${label()}]`,
        `![a figure][${label()}]`, `[a $x][${label()}] b$`, `[**b][${label()}]**`,
      ]);
    const address = choose([`https://example.org/${i}`, `<https://example.org/${i}>`, 'notes.md']);
    const title = choose(['', ' "A title"', '\n(a title)', ' "A title" and more']);
    const definition = `[${label()}]:${choose([' ', '\n', '\xa0', ''])}${address}${title}`;
    const placed = choose([
      (text) => text,
      (text) => '> ' + text.replaceAll('\n', '\n> '),
      (text) => '- ' + text.replaceAll('\n', '\n  '),
      (text) => `::: lemma\n${text}\n:::`,
    ]);
    const blocks = [`# Case ${i} ${use()}`, `Text ${use()}, then ${use()}.`, `| ${use()} | b |\n| - | - |`];
    blocks.splice(choose([0, 1, 2, 3]), 0, placed(definition));
    sources.push(blocks.join(choose(['\n', '\n\n'])) + '\n');
  }
  return sources;
}

/** The links and images of a parse, in order, each with its address and title. */
function links(tokens) {
  return tokens.flatMap((token) => {
    const address = { link_open: 'href', image: 'src' }[token.type];
    const own = address
      ? [[token.type, token.attrGet(address) ?? '', token.attrGet('title') ?? '']]
      : [];
    return [...own, ...links(token.children ?? [])];
  });
}

/** Compare the two parsers on each source; those from `unique` on hold each formula once. */
function compare(sources, unique) {
  const root = fileURLToPath(new URL('../../../', import.meta.url));
  const expected = JSON.parse(
    execFileSync('uv', ['run', '--locked', 'python', 'scripts/document_parser_parity.py'], {
      cwd: root,
      input: JSON.stringify(sources),
      encoding: 'utf8',
      maxBuffer: 32 * 1024 * 1024,
      timeout: 30000,
    }),
  );
  sources.forEach((source, index) => {
    const tokens = documentParser.parse(source, {});
    const browser = blockMap(source, tokens);
    const server = expected[index];
    const points = (offset) => Array.from(source.slice(0, offset)).length;
    const starts = [0];
    for (let at = 0; at < source.length; at += 1) if (source[at] === '\n') starts.push(at + 1);
    const end = (line) => line + 1 < starts.length ? starts[line + 1] - 1 : source.length;
    const blocks = browser.blocks.map((block) => {
      const place = block.token.meta.place;
      const firsts = place.firsts.slice(0, block.lines[1] - block.lines[0]);
      return {
        id: server.blocks[block.index]?.id,
        kind: block.kind,
        parent: block.parent,
        depth: block.depth,
        lines: block.lines,
        start: points(firsts[0]),
        end: points(end(block.lines[1] - 1)),
        firsts: firsts.map(points),
        text: firsts.map((first, row) => source.slice(first, end(block.lines[0] + row))).join('\n'),
      };
    });
    expect(blocks, `case ${index}: ${JSON.stringify(source)}`).toEqual(server.blocks);
    expect(browser.spans.map(({ block, kind, tex }) => ({ block, kind, tex }))).toEqual(
      server.spans.map(({ block, kind, tex }) => ({ block, kind, tex })),
    );
    expect(links(tokens), `case ${index}: ${JSON.stringify(source)}`).toEqual(server.links);
    // The generated tables' formula bodies are unique within each document. Locate the
    // actual browser token's delimited source independently, including escaped pipes.
    // Fixed fixtures with repeated formula text use their separately pinned positions.
    if (index >= unique) {
      browser.spans.forEach((span, at) => {
        const saved = server.spans[at];
        const open = span.token.markup;
        const close = typeof span.token.meta?.close === 'string' ? span.token.meta.close : open;
        expect([saved.open, saved.close]).toEqual([open, close]);
        const raw = `${open}${span.tex}${close}`;
        const begin = source.indexOf(raw);
        expect(begin).toBeGreaterThanOrEqual(0);
        expect(source.indexOf(raw, begin + 1)).toBe(-1);
        expect(saved.positions).toEqual([
          points(begin), points(begin + open.length),
          points(begin + open.length + span.tex.length), points(begin + raw.length),
        ]);
      });
    }
    const attached = attachIds(browser, server.blocks.map((block, at) => ({
      ...block,
      status: 'added',
      math: server.spans.filter((span) => span.block === at),
    })));
    expect(attached.mismatches).toEqual([]);
    expect([...attached.spans.values()]).toEqual(server.spans.map(({ id }) => id));
  });
}

it('matches full blocks, math, source extents and attached IDs in a seeded Unicode corpus', () => {
  compare(corpus(), tables.cases.length);
}, 30000);

it('matches references and their definitions, whatever white space their labels hold', () => {
  const sources = references();
  compare(sources, sources.length);
}, 30000);
