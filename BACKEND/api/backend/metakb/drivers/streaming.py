"""Bounded warehouse cursor streaming helpers."""

from __future__ import annotations

from typing import Any, Callable, Generic, Iterator, TypeVar

T = TypeVar("T")


def iter_rows_in_chunks(
    cursor: Any,
    *,
    chunk_size: int,
    row_factory: Callable[[Any], T],
) -> Iterator[list[T]]:
    chunk: list[T] = []
    for raw_row in cursor:
        chunk.append(row_factory(raw_row))
        if len(chunk) >= chunk_size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def exhaust_cursor(cursor: Any) -> int:
    count = 0
    for _ in cursor:
        count += 1
    return count


class WarehouseCursorStream(Generic[T]):
    """Keeps a warehouse connection open while pulling bounded iterator chunks."""

    def __init__(
        self,
        pool: Any,
        iterator_factory: Callable[[Any], Iterator[T]],
    ) -> None:
        self._pool = pool
        self._iterator_factory = iterator_factory
        self._conn: Any | None = None
        self._iterator: Iterator[T] | None = None
        self._exhausted = False

    def open(self) -> None:
        if self._conn is not None:
            return
        self._conn = self._pool.connect()
        self._iterator = iter(self._iterator_factory(self._conn))

    def next_chunk(self, chunk_size: int) -> tuple[list[T], bool]:
        if self._exhausted:
            return [], True
        if self._iterator is None:
            self.open()

        chunk: list[T] = []
        assert self._iterator is not None
        while len(chunk) < chunk_size:
            try:
                chunk.append(next(self._iterator))
            except StopIteration:
                self._exhausted = True
                break
        return chunk, self._exhausted

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        self._iterator = None
        self._exhausted = False
