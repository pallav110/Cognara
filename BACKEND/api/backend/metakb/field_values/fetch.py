"""Async warehouse fetch helpers for FieldValues distinct batches."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Sequence

from metakb.errors import classify_warehouse_error, is_warehouse_timeout_error, sanitize_error_message
from metakb.field_values.distinct_batch import (
    DistinctBatchField,
    DistinctBatchFieldResult,
    chunk_distinct_batch_fields,
    run_distinct_batch,
)
from metakb.observability.safe_logging import format_field_reference, safe_exception_summary
from utils.query_timeout import apply_statement_timeout

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DistinctBatchFetchOutcome:
    succeeded: bool
    results: dict[int, DistinctBatchFieldResult]
    error_kind: str | None = None
    error_safe: str | None = None


def statement_timeout_seconds(statement_timeout_ms: int | None) -> int:
    """Convert a connection timeout budget to whole seconds."""
    try:
        timeout_ms = int(statement_timeout_ms or 0)
    except (TypeError, ValueError):
        timeout_ms = 0
    if timeout_ms <= 0:
        timeout_ms = 30_000
    return max(1, timeout_ms // 1000)


def distinct_batch_field_from_catalog(field: Any) -> DistinctBatchField:
    return DistinctBatchField(
        field_id=int(field.id),
        name=str(getattr(field, "name", "") or ""),
        base_type=str(getattr(field, "base_type", "") or ""),
    )


def _empty_results(fields: Sequence[DistinctBatchField]) -> dict[int, DistinctBatchFieldResult]:
    return {
        int(field.field_id): DistinctBatchFieldResult(values=(), raw_count=0)
        for field in fields
    }


def fetch_distinct_batch_sync(
    pool: Any,
    engine: str,
    *,
    schema_name: str,
    table_name: str,
    fields: Sequence[DistinctBatchField],
    statement_timeout_ms: int | None = None,
) -> DistinctBatchFetchOutcome:
    """Execute one distinct-batch query in the current worker thread.

    Warehouse failures return ``succeeded=False`` with empty results so callers
    can preserve any previously cached FieldValues.
    """
    if not fields:
        return DistinctBatchFetchOutcome(succeeded=True, results={})

    conn = pool.connect()
    try:
        apply_statement_timeout(conn, statement_timeout_seconds(statement_timeout_ms))
        results = run_distinct_batch(
            conn,
            engine,
            schema_name=schema_name,
            table_name=table_name,
            fields=fields,
        )
        return DistinctBatchFetchOutcome(succeeded=True, results=results)
    except Exception as exc:
        error_kind = classify_warehouse_error(exc)
        logger.warning(
            "MetaKB FieldValues distinct batch failed table=%s.%s fields=%s error=%s kind=%s",
            schema_name,
            table_name,
            len(fields),
            safe_exception_summary(exc),
            error_kind or "warehouse",
        )
        return DistinctBatchFetchOutcome(
            succeeded=False,
            results=_empty_results(fields),
            error_kind=error_kind,
            error_safe=sanitize_error_message(str(exc)),
        )
    finally:
        conn.close()


async def fetch_distinct_batch_async(
    pool: Any,
    engine: str,
    *,
    schema_name: str,
    table_name: str,
    fields: Sequence[DistinctBatchField],
    statement_timeout_ms: int | None = None,
) -> DistinctBatchFetchOutcome:
    """Run a distinct-batch warehouse query without blocking the event loop."""
    return await asyncio.to_thread(
        fetch_distinct_batch_sync,
        pool,
        engine,
        schema_name=schema_name,
        table_name=table_name,
        fields=fields,
        statement_timeout_ms=statement_timeout_ms,
    )


class TableDistinctBatchFetcher:
    """Reuse one warehouse connection while fetching multiple field batches."""

    def __init__(
        self,
        pool: Any,
        *,
        engine: str,
        statement_timeout_ms: int | None = None,
    ) -> None:
        self._pool = pool
        self._engine = engine
        self._statement_timeout_ms = statement_timeout_ms
        self._conn: Any | None = None

    def open(self) -> None:
        if self._conn is not None:
            return
        self._conn = self._pool.connect()
        apply_statement_timeout(
            self._conn,
            statement_timeout_seconds(self._statement_timeout_ms),
        )

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def fetch_batch(
        self,
        *,
        schema_name: str,
        table_name: str,
        fields: Sequence[DistinctBatchField],
    ) -> DistinctBatchFetchOutcome:
        if not fields:
            return DistinctBatchFetchOutcome(succeeded=True, results={})

        if self._conn is None:
            self.open()

        try:
            results = run_distinct_batch(
                self._conn,
                self._engine,
                schema_name=schema_name,
                table_name=table_name,
                fields=fields,
            )
            return DistinctBatchFetchOutcome(succeeded=True, results=results)
        except Exception as exc:
            error_kind = classify_warehouse_error(exc)
            logger.warning(
                "MetaKB FieldValues distinct batch failed table=%s.%s fields=%s error=%s kind=%s",
                schema_name,
                table_name,
                len(fields),
                safe_exception_summary(exc),
                error_kind or "warehouse",
            )
            return DistinctBatchFetchOutcome(
                succeeded=False,
                results=_empty_results(fields),
                error_kind=error_kind,
                error_safe=sanitize_error_message(str(exc)),
            )

    def fetch_all_batches(
        self,
        *,
        schema_name: str,
        table_name: str,
        fields: Sequence[DistinctBatchField],
        batch_size: int | None = None,
    ) -> list[DistinctBatchFetchOutcome]:
        outcomes: list[DistinctBatchFetchOutcome] = []
        for batch in chunk_distinct_batch_fields(fields, batch_size=batch_size or 50):
            outcomes.append(
                self.fetch_batch(
                    schema_name=schema_name,
                    table_name=table_name,
                    fields=batch,
                )
            )
        return outcomes


async def fetch_table_field_values_batches_async(
    pool: Any,
    engine: str,
    *,
    schema_name: str,
    table_name: str,
    fields: Sequence[DistinctBatchField],
    statement_timeout_ms: int | None = None,
    batch_size: int | None = None,
) -> list[DistinctBatchFetchOutcome]:
    """Fetch all bounded distinct batches for one table in a worker thread."""

    def _run() -> list[DistinctBatchFetchOutcome]:
        fetcher = TableDistinctBatchFetcher(
            pool,
            engine=engine,
            statement_timeout_ms=statement_timeout_ms,
        )
        try:
            fetcher.open()
            return fetcher.fetch_all_batches(
                schema_name=schema_name,
                table_name=table_name,
                fields=fields,
                batch_size=batch_size,
            )
        finally:
            fetcher.close()

    return await asyncio.to_thread(_run)


def merge_distinct_batch_outcomes(
    outcomes: Sequence[DistinctBatchFetchOutcome],
) -> dict[int, DistinctBatchFieldResult]:
    """Merge per-batch fetch results keyed by field ID."""
    merged: dict[int, DistinctBatchFieldResult] = {}
    for outcome in outcomes:
        if not outcome.succeeded:
            continue
        for field_id, result in outcome.results.items():
            existing = merged.get(field_id)
            if existing is None:
                merged[field_id] = result
                continue
            combined_values = tuple(existing.values) + tuple(result.values)
            merged[field_id] = DistinctBatchFieldResult(
                values=combined_values,
                raw_count=int(existing.raw_count) + int(result.raw_count),
            )
    return merged


def outcome_had_timeout(outcome: DistinctBatchFetchOutcome) -> bool:
    return outcome.error_kind == "timeout"


def log_fetch_failure_for_field(field: Any, outcome: DistinctBatchFetchOutcome) -> None:
    if outcome.succeeded:
        return
    logger.info(
        "MetaKB FieldValues fetch skipped %s kind=%s",
        format_field_reference(
            field_id=getattr(field, "id", None),
            table_id=getattr(field, "table_id", None),
        ),
        outcome.error_kind or "warehouse",
    )


__all__ = [
    "DistinctBatchFetchOutcome",
    "TableDistinctBatchFetcher",
    "distinct_batch_field_from_catalog",
    "fetch_distinct_batch_async",
    "fetch_distinct_batch_sync",
    "fetch_table_field_values_batches_async",
    "log_fetch_failure_for_field",
    "merge_distinct_batch_outcomes",
    "outcome_had_timeout",
    "statement_timeout_seconds",
]
