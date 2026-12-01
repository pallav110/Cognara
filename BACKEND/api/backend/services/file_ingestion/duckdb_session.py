from __future__ import annotations

from contextlib import AbstractContextManager
from time import perf_counter
from typing import Any, Dict, Iterable, List

import duckdb
import pandas as pd

from services.file_ingestion.models import ExecutionResult, ParseResult
from services.file_ingestion.query import normalize_safe_select_sql


class DuckDBSessionManager(AbstractContextManager):
    def __init__(
        self,
        *,
        memory_limit_mb: int = 256,
        row_limit: int = 1000,
        timeout_seconds: int = 15,
    ) -> None:
        self.memory_limit_mb = max(memory_limit_mb, 64)
        self.row_limit = max(row_limit, 1)
        self.timeout_seconds = max(timeout_seconds, 1)
        self.connection = None

    def __enter__(self):
        self.connection = duckdb.connect(database=":memory:")
        self.connection.execute(f"SET memory_limit='{self.memory_limit_mb}MB'")
        self.connection.execute("SET threads=1")
        try:
            self.connection.execute(f"SET statement_timeout='{self.timeout_seconds}s'")
        except Exception:
            pass
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def register_parse_result(self, parse_result: ParseResult) -> list[str]:
        table_names: list[str] = []
        for table in parse_result.tables:
            frame = pd.DataFrame(table.rows, columns=[column.name for column in table.columns])
            self.connection.register(table.table_name, frame)
            table_names.append(table.table_name)
        return table_names

    def execute(self, *, query: str, parse_result: ParseResult) -> ExecutionResult:
        normalized_query = normalize_safe_select_sql(
            query,
            allowed_table_names=[table.table_name for table in parse_result.tables],
            row_limit=self.row_limit,
        )
        registered_tables = self.register_parse_result(parse_result)
        started_at = perf_counter()
        cursor = self.connection.execute(normalized_query)
        rows = cursor.fetchmany(self.row_limit + 1)
        columns = [column[0] for column in cursor.description or []]
        truncated = len(rows) > self.row_limit
        limited_rows = rows[: self.row_limit]
        payload = [dict(zip(columns, row)) for row in limited_rows]
        duration_ms = int((perf_counter() - started_at) * 1000)
        return ExecutionResult(
            columns=columns,
            rows=payload,
            row_count=len(payload),
            truncated=truncated,
            duration_ms=duration_ms,
            query=query,
            normalized_query=normalized_query,
            table_names=registered_tables,
        )

