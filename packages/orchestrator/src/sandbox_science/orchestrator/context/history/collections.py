# SPDX-License-Identifier: MIT
"""Scoped disk-backed run collections; slicing never loads the historical prefix."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator, MutableSequence, MutableSet, Sequence
from typing import Any, Final, cast, overload

from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.documents import DocumentStore

from .operations import CHUNK_BYTES, RecordChunk

SPAN: Final = 64
"""The values one read of a run's history takes at most (``Collection.values``)."""


class Slice[T](MutableSequence[T]):
    """An immutable index view, including reversed slices, with constant resident size."""

    def __init__(self, source: Sequence[T], indices: range) -> None:
        self.source, self.indices = source, indices

    def __len__(self) -> int:
        return len(self.indices)

    @overload
    def __getitem__(self, index: int) -> T: ...
    @overload
    def __getitem__(self, index: slice) -> MutableSequence[T]: ...
    def __getitem__(self, index: int | slice) -> T | MutableSequence[T]:
        if isinstance(index, slice):
            return Slice(self.source, self.indices[index])
        return self.source[self.indices[index]]

    @overload
    def __setitem__(self, index: int, value: T) -> None: ...
    @overload
    def __setitem__(self, index: slice, value: Iterable[T]) -> None: ...
    def __setitem__(self, index: int | slice, value: T | Iterable[T]) -> None:
        raise TypeError("history slices are read-only")

    def __delitem__(self, index: int | slice) -> None:
        raise TypeError("history slices are read-only")

    def insert(self, index: int, value: T) -> None:
        raise TypeError("history slices are read-only")


class Collection[T](MutableSequence[T]):
    """Append-oriented run metadata, paged one value at a time from the control store.

    Message entries can be archive references; their decoder reconstructs the exact
    AssistantMessage (including native provider data) only when a consumer reads it.
    """

    def __init__(
        self,
        control: ControlStore | DocumentStore,
        scope: tuple[str, str, str],
        name: str,
        *,
        encode: Callable[[T], object] = lambda value: value,
        decode: Callable[[Any], T] | None = None,
    ) -> None:
        control = control.control if isinstance(control, DocumentStore) else control
        self.control, self.scope, self.name = control, scope, name
        self.current: tuple[int, T] | None = None
        self.encode = encode

        def identity(value: Any) -> T:
            return cast(T, value)

        self.decode: Callable[[Any], T] = decode if decode is not None else identity
        with control.read() as tx:
            self.length = tx.sql.execute(
                "SELECT count(*) FROM run_collections WHERE project=? AND session=? AND run=? "
                "AND collection=?",
                (*scope, name),
            ).fetchone()[0]

    def __len__(self) -> int:
        return self.length

    @overload
    def __getitem__(self, index: int) -> T: ...
    @overload
    def __getitem__(self, index: slice) -> MutableSequence[T]: ...
    def __getitem__(self, index: int | slice) -> T | MutableSequence[T]:
        if isinstance(index, slice):
            return Slice(self, range(*index.indices(self.length)))
        position = self._index(index)
        if self.current is not None and self.current[0] == position:
            return self.current[1]
        with self.control.read() as tx:
            row = tx.sql.execute(
                "SELECT item FROM run_collections WHERE project=? AND session=? AND run=? "
                "AND collection=? AND position=?",
                (*self.scope, self.name, position),
            ).fetchone()
        if row is None:
            raise IndexError(index)
        return self.decode(json.loads(row[0]))

    def values(self, start: int, stop: int) -> Iterator[T]:
        """The values from position ``start`` up to ``stop``, read ``SPAN`` at a time in
        one transaction each (``span``), so that only that many are held at once."""
        stop = min(stop, self.length)
        for first in range(max(start, 0), stop, SPAN):
            yield from self.span(first, min(first + SPAN, stop))

    def span(self, start: int, stop: int) -> list[T]:
        """The values from position ``start`` up to ``stop``, read in one transaction,
        where indexing reads one value in each."""
        start, stop = max(start, 0), min(stop, self.length)
        if start >= stop:
            return []
        with self.control.read() as tx:
            rows = tx.sql.execute(
                "SELECT position,item FROM run_collections WHERE project=? AND session=? "
                "AND run=? AND collection=? AND position>=? AND position<? ORDER BY position",
                (*self.scope, self.name, start, stop),
            ).fetchall()
        if [position for position, _ in rows] != list(range(start, stop)):
            raise IndexError(start)
        current = self.current
        return [
            current[1]
            if current is not None and current[0] == position
            else self.decode(json.loads(item))
            for position, item in rows
        ]

    def _index(self, index: int) -> int:
        position = index if index >= 0 else self.length + index
        if not 0 <= position < self.length:
            raise IndexError(index)
        return position

    def expose_current(self, index: int, value: T) -> None:
        """Keep only the current tool identity intact through live observers."""
        self.current = (self._index(index), value)

    def release_current(self, index: int) -> None:
        """Release an observed tool; its bounded representation is already persisted."""
        if self.current is not None and self.current[0] == self._index(index):
            self.current = None

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Sequence):
            return NotImplemented
        values = cast(Sequence[object], other)
        return len(self) == len(values) and all(a == b for a, b in zip(self, values, strict=True))

    def append_encoded(self, value: object) -> None:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
        with self.control.write() as tx:
            tx.sql.execute(
                "INSERT INTO run_collections VALUES (?,?,?,?,?,?)",
                (*self.scope, self.name, self.length, text),
            )
        self.length += 1

    def append(self, value: T) -> None:
        self.append_encoded(self.encode(value))

    def extend(self, values: Iterable[T]) -> None:
        for value in values:
            self.append(value)

    @overload
    def __setitem__(self, index: int, value: T) -> None: ...
    @overload
    def __setitem__(self, index: slice, value: Iterable[T]) -> None: ...
    def __setitem__(self, index: int | slice, value: T | Iterable[T]) -> None:
        raise TypeError("run history is immutable after append")

    def __delitem__(self, index: int | slice) -> None:
        raise TypeError("run evidence cannot be deleted")

    def insert(self, index: int, value: T) -> None:
        if index != self.length:
            raise TypeError("run collections only append")
        self.append(value)

    def __iter__(self) -> Iterator[T]:
        for index in range(self.length):
            yield self[index]

    def chunk(self, position: int, *, offset: int = 0, limit: int = CHUNK_BYTES) -> RecordChunk:
        """Exact immutable stored bytes, checked in scope before bounded incremental I/O."""
        if position < 0 or offset < 0 or not 1 <= limit <= CHUNK_BYTES:
            raise ControlError("invalid_request", "invalid collection byte page")
        with self.control.isolated_read() as tx:
            row = tx.sql.execute(
                "SELECT rowid FROM run_collections WHERE project=? AND session=? AND run=? "
                "AND collection=? AND position=?",
                (*self.scope, self.name, position),
            ).fetchone()
            if row is None:
                raise ControlError("not_found", "no collection item in this scope")
            with tx.sql.blobopen("run_collections", "item", row[0], readonly=True) as blob:
                total = len(blob)
                if offset > total:
                    raise ControlError("invalid_request", "collection offset exceeds its byte size")
                blob.seek(offset)
                data = blob.read(min(limit, total - offset))
        return RecordChunk(offset, total, data)

    def page(self, *, offset: int = 0, limit: int = 100) -> tuple[list[dict[str, Any]], int | None]:
        """At most 128 KiB of raw JSON and 100 items; larger fields use ``chunk``."""
        if offset < 0 or not 1 <= limit <= 100:
            raise ControlError("invalid_request", "invalid collection page")
        if not self.length:
            raise ControlError("not_found", "no paged collection in this scope")
        items: list[dict[str, Any]] = []
        used, position = 0, offset
        while position < self.length and len(items) < limit:
            chunk = self.chunk(position, limit=CHUNK_BYTES)
            if chunk.total > CHUNK_BYTES:
                if items:
                    break
                raise ControlError(
                    "unsupported",
                    "collection item requires byte paging",
                    {"position": position, "bytes": chunk.total},
                )
            if used + chunk.total > 128 * 1024:
                break
            items.append({"position": position, "value": json.loads(chunk.data)})
            used += chunk.total
            position += 1
        return items, position if position < self.length else None


class Members(MutableSet[str]):
    """An indexed set with no resident identity cache."""

    def __init__(self, control: ControlStore, scope: tuple[str, str, str], name: str) -> None:
        self.control, self.scope, self.name = control, scope, name

    def __contains__(self, value: object) -> bool:
        if not isinstance(value, str):
            return False
        with self.control.read() as tx:
            return (
                tx.sql.execute(
                    "SELECT 1 FROM run_members WHERE project=? AND session=? AND run=? "
                    "AND collection=? AND value=?",
                    (*self.scope, self.name, value),
                ).fetchone()
                is not None
            )

    def __len__(self) -> int:
        with self.control.read() as tx:
            return tx.sql.execute(
                "SELECT count(*) FROM run_members WHERE project=? AND session=? AND run=? "
                "AND collection=?",
                (*self.scope, self.name),
            ).fetchone()[0]

    def __iter__(self) -> Iterator[str]:
        after = ""
        while True:
            with self.control.read() as tx:
                page = tx.sql.execute(
                    "SELECT value FROM run_members WHERE project=? AND session=? AND run=? "
                    "AND collection=? AND value>? ORDER BY value LIMIT 100",
                    (*self.scope, self.name, after),
                ).fetchall()
            if not page:
                return
            for (value,) in page:
                yield value
            after = page[-1][0]

    def add(self, value: str) -> None:
        with self.control.write() as tx:
            tx.sql.execute(
                "INSERT OR IGNORE INTO run_members VALUES (?,?,?,?,?)",
                (*self.scope, self.name, value),
            )

    def discard(self, value: str) -> None:
        with self.control.write() as tx:
            tx.sql.execute(
                "DELETE FROM run_members WHERE project=? AND session=? AND run=? "
                "AND collection=? AND value=?",
                (*self.scope, self.name, value),
            )

    def update(self, values: Iterable[str]) -> None:
        if isinstance(values, Members) and values.control is self.control:
            with self.control.write() as tx:
                tx.sql.execute(
                    "INSERT OR IGNORE INTO run_members SELECT ?,?,?,?,value FROM run_members "
                    "WHERE project=? AND session=? AND run=? AND collection=?",
                    (*self.scope, self.name, *values.scope, values.name),
                )
            return
        for value in values:
            self.add(value)
