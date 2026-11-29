# SPDX-License-Identifier: MIT
"""An exec session's output as the runtime manager reads it: bounded lines, the pipe always
drained, since a process blocked on a full pipe would still look alive."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Final

LINE_BYTES: Final = 64 * 1024
"""The longest output line relayed whole; a longer one is cut there."""


class Lines:
    """The exec's output as lines, read in bounded chunks until its end. A line longer
    than ``LINE_BYTES`` is cut there, with a notice, and its rest dropped: the pipe is
    always drained, since a process blocked on a full pipe would still look alive."""

    def __init__(self, stream: asyncio.StreamReader) -> None:
        self.stream = stream
        self.buffer = bytearray()
        self.cutting = False
        self.ended = False

    async def next(self) -> str | None:
        """The next line, without its end; None once the output has ended."""
        while True:
            end = self.buffer.find(b"\n", 0, LINE_BYTES + 1)
            if end >= 0:
                line = bytes(self.buffer[:end])
                del self.buffer[: end + 1]
                if self.cutting:
                    self.cutting = False
                    continue
                return _text(line)
            if len(self.buffer) > LINE_BYTES:
                line = bytes(self.buffer[:LINE_BYTES])
                del self.buffer[:LINE_BYTES]
                if self.cutting:
                    continue
                self.cutting = True
                return _text(line) + f" [line cut at {LINE_BYTES} bytes]"
            if self.ended:
                line, cut = bytes(self.buffer), self.cutting
                self.buffer.clear()
                self.cutting = False
                if line and not cut:
                    return _text(line)
                return None
            chunk = await self.stream.read(LINE_BYTES)
            if chunk:
                self.buffer += chunk
            else:
                self.ended = True


def _text(line: bytes) -> str:
    return line.decode("utf-8", errors="replace").rstrip()


async def relay(lines: Lines, relayed: Callable[[str], str]) -> None:
    """Pass the exec's output on to the manager's own, for the Pod's log, until it ends."""
    while (text := await lines.next()) is not None:
        print(relayed(text), flush=True)
