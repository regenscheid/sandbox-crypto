// SPDX-License-Identifier: MIT
/** A document revision for tests, with the block map the server would give its text. */
import type { DocumentRevision } from '../lib/api';
import type { DocumentBlock } from '../lib/api-types';
import { blockMap } from '../lib/blockmap';
import { documentParser } from '../lib/markdown';

/**
 * A revision of `text` with the block map the server would give it: the browser's own map,
 * which the shared cases hold equal to the server's, with IDs in order and each block's
 * own text, its lines without the markers and indentation of the blocks around it.
 */
export function revisionOf(text: string, number = 3): DocumentRevision {
  const parsed = blockMap(text, documentParser.parse(text, {}));
  const starts = [0];
  for (let index = 0; index < text.length; index += 1)
    if (text[index] === '\n') starts.push(index + 1);
  const lineEnd = (line: number) =>
    line + 1 < starts.length ? starts[line + 1]! - 1 : text.length;
  let formula = 0;
  const blocks: DocumentBlock[] = parsed.blocks.map((item) => {
    const place = (item.token.meta as { place: { lines: [number, number]; firsts: number[] } })
      .place;
    const own: string[] = [];
    for (let line = item.lines[0]; line < item.lines[1]; line += 1)
      own.push(text.slice(place.firsts[line - place.lines[0]], lineEnd(line)));
    return {
      id: `b${item.index + 1}`,
      kind: item.kind,
      source: own.join('\n'),
      parent: item.parent === null ? null : `b${item.parent + 1}`,
      depth: item.depth,
      lines: item.lines,
      status: 'kept',
      structural: null,
      attrs: {},
      math: parsed.spans
        .filter((span) => span.block === item.index)
        .map((span) => ({
          id: `m${(formula += 1)}`,
          kind: span.kind,
          status: 'kept',
          tex: span.tex,
        })),
    };
  });
  return {
    document: { document_id: 'doc-1', head: number } as DocumentRevision['document'],
    revision: { number } as DocumentRevision['revision'],
    text,
    title: null,
    macros: {},
    macro_context: {} as DocumentRevision['macro_context'],
    matched: true,
    blocks,
    removed: [],
    removed_math: [],
    pins: [],
    figure_checks: [],
  };
}
