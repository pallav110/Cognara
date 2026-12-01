"""Bounded warehouse row sampling for analyze."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from metakb.constants import (
    ANALYZE_SAMPLE_ROW_CHUNK_SIZE,
    MAX_SAMPLE_ROWS,
    TEXT_TRUNCATION_LENGTH,
)
from metakb.drivers.base import SampleField
from metakb.drivers.sample_sql import iter_table_sample_rows


class TableSampleStream:
    """Keeps a warehouse connection open while streaming bounded sample rows."""

    def __init__(
        self,
        pool: Any,
        *,
        engine: str,
        schema_name: str,
        table_name: str,
        fields: list[SampleField],
        max_rows: int = MAX_SAMPLE_ROWS,
        text_truncation_length: int = TEXT_TRUNCATION_LENGTH,
    ) -> None:
        self._pool = pool
        self._engine = engine
        self._schema_name = schema_name
        self._table_name = table_name
        self._fields = fields
        self._max_rows = int(max_rows)
        self._text_truncation_length = int(text_truncation_length)
        self._conn: Any | None = None
        self._iterator: Iterator[dict[str, Any]] | None = None
        self._exhausted = False
        self._rows_emitted = 0

    def open(self) -> None:
        if self._conn is not None:
            return
        if not self._fields:
            self._exhausted = True
            return
        self._conn = self._pool.connect()
        self._iterator = iter(
            iter_table_sample_rows(
                self._engine,
                self._conn,
                schema_name=self._schema_name,
                table_name=self._table_name,
                fields=self._fields,
                max_rows=self._max_rows,
                text_truncation_length=self._text_truncation_length,
            )
        )

    def next_chunk(self, chunk_size: int) -> tuple[list[dict[str, Any]], bool]:
        if self._exhausted:
            return [], True
        if self._iterator is None:
            self.open()
        if self._iterator is None:
            return [], True

        chunk: list[dict[str, Any]] = []
        while len(chunk) < chunk_size and self._rows_emitted < self._max_rows:
            try:
                row = next(self._iterator)
            except StopIteration:
                self._exhausted = True
                break
            chunk.append(row)
            self._rows_emitted += 1
            if self._rows_emitted >= self._max_rows:
                self._exhausted = True
                break
        return chunk, self._exhausted

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        self._iterator = None
        self._exhausted = False
        self._rows_emitted = 0
