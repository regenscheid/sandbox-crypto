# SPDX-License-Identifier: MIT
"""Project the server's document parse for the browser's differential tests.

Input is a JSON list of whole source texts on stdin; output preserves every block's
parent, source extent and text, every formula's exact code-point offsets, and every
link's and image's address and title. This test utility runs no model, worker or service.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable, Iterator

from markdown_it.token import Token

from sandbox_science.orchestrator.documents.blocks import parse
from sandbox_science.orchestrator.documents.identity import Allocator, fresh
from sandbox_science.orchestrator.documents.parser import tokens


def links(found: Iterable[Token]) -> Iterator[tuple[str, str, str]]:
    """Each link and image in order, one in an image's description too."""
    for token in found:
        address = {"link_open": "href", "image": "src"}.get(token.type)
        if address is not None:
            title = token.attrGet("title") or ""
            yield token.type, str(token.attrGet(address) or ""), str(title)
        yield from links(token.children or ())


def main() -> None:
    """Read a bounded corpus and emit its complete parser projections."""
    sources: object = json.load(sys.stdin)
    if (
        not isinstance(sources, list)
        or len(sources) > 4096
        or any(not isinstance(text, str) or len(text) > 20000 for text in sources)
    ):
        raise ValueError("expected at most 4096 source texts, each at most 20000 characters")
    results: list[object] = []
    for text in sources:
        parsed = parse(text)
        mapped = fresh(parsed, Allocator(0, 0))
        results.append(
            {
                "blocks": [
                    {
                        "id": mapped.block_ids[b.index],
                        "kind": b.kind,
                        "parent": b.parent,
                        "depth": b.depth,
                        "lines": b.lines,
                        "start": b.start,
                        "end": b.end,
                        "firsts": b.firsts,
                        "text": b.text,
                    }
                    for b in parsed.blocks
                ],
                "spans": [
                    {
                        "id": mapped.span_ids[s.index],
                        "block": s.block,
                        "kind": s.kind,
                        "tex": s.tex,
                        "open": s.open,
                        "close": s.close,
                        "positions": [s.open_start, s.tex_start, s.tex_end, s.close_end],
                    }
                    for s in parsed.spans
                ],
                "links": list(links(tokens(text))),
            }
        )
    json.dump(results, sys.stdout, ensure_ascii=True)


if __name__ == "__main__":
    main()
