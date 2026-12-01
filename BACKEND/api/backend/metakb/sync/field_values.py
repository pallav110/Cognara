"""Stage D FieldValues synchronization orchestration."""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Coroutine

from sqlalchemy.ext.asyncio import AsyncSession

from metakb.constants import DISTINCT_BATCH_SIZE, MetaKBSyncPhase
from metakb.field_values.distinct_batch import chunk_distinct_batch_fields
from metakb.field_values.fetch import (
    DistinctBatchFetchOutcome,
    distinct_batch_field_from_catalog,
    fetch_distinct_batch_async,
    outcome_had_timeout,
)
from metakb.observability.safe_logging import format_field_reference, safe_exception_summary
from metakb.storage.field_values_repository import (
    FieldValuesWorkItem,
    build_field_values_work_items,
    load_cached_field_value_rows,
    load_fields_missing_field_values,
    persist_fetched_field_values,
    quarantine_ineligible_cached_field_values,
)
from metakb.storage.reconciliation_repository import mark_field_values_sync_complete
from metakb.storage.run_repository import touch_run_phase
from metakb.sync.counters import FieldValuesSyncCounters
from models import Connection, MetaKBDatabase, MetaKBSyncRun

logger = logging.getLogger(__name__)

HeartbeatCallback = Callable[[], Coroutine[Any, Any, None]]


@dataclass
class FieldValuesSyncContext:
    connection: Connection
    catalog: MetaKBDatabase
    run: MetaKBSyncRun
    generation: int
    driver: Any
    pool_info: dict[str, Any]
    schema_filter: str | None = None
    eager_create: bool = False
    counters: FieldValuesSyncCounters = field(default_factory=FieldValuesSyncCounters)
    on_heartbeat: HeartbeatCallback | None = None

    @property
    def connection_id(self) -> int:
        return int(self.connection.id)

    @property
    def database_id(self) -> int:
        return int(self.catalog.id)

    @property
    def connection_active(self) -> bool:
        return bool(int(getattr(self.catalog, "is_active", 0) or 0) == 1)


@dataclass
class FieldValuesSyncResult:
    succeeded: bool
    partial: bool
    skipped: bool = False
    error_code: str | None = None
    error_safe: str | None = None
    counters: dict[str, Any] | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _maybe_heartbeat(ctx: FieldValuesSyncContext) -> None:
    if ctx.on_heartbeat is not None:
        await ctx.on_heartbeat()


def _group_work_items_by_table(
    work_items: list[FieldValuesWorkItem],
) -> dict[tuple[int, str, str], list[FieldValuesWorkItem]]:
    grouped: dict[tuple[int, str, str], list[FieldValuesWorkItem]] = defaultdict(list)
    for item in work_items:
        key = (
            int(item.table.id),
            str(item.table.schema_name or ""),
            str(item.table.name or ""),
        )
        grouped[key].append(item)
    return grouped


def _record_persist_outcome(ctx: FieldValuesSyncContext, action: str) -> None:
    if action == "created":
        ctx.counters.field_values_created += 1
    elif action == "updated":
        ctx.counters.field_values_updated += 1
    elif action == "deleted":
        ctx.counters.field_values_deleted += 1
    else:
        ctx.counters.field_values_skipped += 1


def _apply_fetch_outcome(
    ctx: FieldValuesSyncContext,
    outcome: DistinctBatchFetchOutcome,
    *,
    batch_size: int,
) -> None:
    ctx.counters.warehouse_statements += 1
    if outcome_had_timeout(outcome):
        ctx.counters.warehouse_timeouts += 1
    if not outcome.succeeded:
        ctx.counters.field_values_failed += batch_size


async def _persist_field_fetch_result(
    db: AsyncSession,
    ctx: FieldValuesSyncContext,
    *,
    item: FieldValuesWorkItem,
    raw_values: tuple[Any, ...] | list[Any],
) -> None:
    try:
        outcome = await persist_fetched_field_values(
            db,
            item.field,
            table=item.table,
            connection_active=ctx.connection_active,
            raw_values=raw_values,
            existing=item.existing,
        )
    except Exception as exc:
        ctx.counters.field_values_failed += 1
        logger.warning(
            "MetaKB FieldValues persistence failed %s error_type=%s",
            format_field_reference(
                field_id=getattr(item.field, "id", None),
                table_id=getattr(item.table, "id", None),
            ),
            safe_exception_summary(exc),
        )
        return
    _record_persist_outcome(ctx, outcome.action)


async def _sync_table_field_values(
    db: AsyncSession,
    ctx: FieldValuesSyncContext,
    *,
    table_id: int,
    schema_name: str,
    table_name: str,
    work_items: list[FieldValuesWorkItem],
) -> None:
    work_by_field_id = {int(item.field.id): item for item in work_items}
    distinct_fields = [
        distinct_batch_field_from_catalog(item.field) for item in work_items
    ]

    for batch in chunk_distinct_batch_fields(distinct_fields, batch_size=DISTINCT_BATCH_SIZE):
        await _maybe_heartbeat(ctx)
        ctx.counters.field_values_queried += len(batch)

        outcome = await fetch_distinct_batch_async(
            ctx.pool_info["pool"],
            str(ctx.driver.engine),
            schema_name=schema_name,
            table_name=table_name,
            fields=batch,
            statement_timeout_ms=getattr(ctx.connection, "statement_timeout_ms", None),
        )
        _apply_fetch_outcome(ctx, outcome, batch_size=len(batch))
        if not outcome.succeeded:
            continue

        for distinct_field in batch:
            item = work_by_field_id.get(int(distinct_field.field_id))
            if item is None:
                continue
            result = outcome.results.get(int(distinct_field.field_id))
            if result is None:
                continue
            await _persist_field_fetch_result(
                db,
                ctx,
                item=item,
                raw_values=result.values,
            )


async def run_field_values_phase(
    db: AsyncSession,
    ctx: FieldValuesSyncContext,
) -> FieldValuesSyncResult:
    """Refresh recently used FieldValues and optionally create eager caches."""
    await touch_run_phase(db, ctx.run, MetaKBSyncPhase.FIELD_VALUES.value)

    logger.info(
        "MetaKB FieldValues sync started run_id=%s database_id=%s connection_id=%s generation=%s eager_create=%s",
        ctx.run.id,
        ctx.catalog.id,
        ctx.connection_id,
        ctx.generation,
        ctx.eager_create,
    )

    ctx.counters.field_values_ineligible_quarantined += (
        await quarantine_ineligible_cached_field_values(
            db,
            ctx.database_id,
            schema_filter=ctx.schema_filter,
            connection_active=ctx.connection_active,
        )
    )

    cached_rows = await load_cached_field_value_rows(
        db,
        ctx.database_id,
        schema_filter=ctx.schema_filter,
    )
    missing_rows = (
        await load_fields_missing_field_values(
            db,
            ctx.database_id,
            schema_filter=ctx.schema_filter,
        )
        if ctx.eager_create
        else []
    )
    work_items = build_field_values_work_items(
        cached_rows=cached_rows,
        missing_rows=missing_rows,
        connection_active=ctx.connection_active,
        eager_create=ctx.eager_create,
    )

    if not work_items:
        await mark_field_values_sync_complete(
            db,
            ctx.catalog,
            generation=ctx.generation,
            synced_at=_utcnow(),
        )
        logger.info(
            "MetaKB FieldValues sync completed with no work run_id=%s database_id=%s",
            ctx.run.id,
            ctx.catalog.id,
        )
        return FieldValuesSyncResult(
            succeeded=True,
            partial=False,
            counters=ctx.counters.as_dict(),
        )

    grouped = _group_work_items_by_table(work_items)
    for (_table_id, schema_name, table_name), table_items in grouped.items():
        await _maybe_heartbeat(ctx)
        await _sync_table_field_values(
            db,
            ctx,
            table_id=_table_id,
            schema_name=schema_name,
            table_name=table_name,
            work_items=table_items,
        )

    await mark_field_values_sync_complete(
        db,
        ctx.catalog,
        generation=ctx.generation,
        synced_at=_utcnow(),
    )

    partial = ctx.counters.field_values_failed > 0
    logger.info(
        "MetaKB FieldValues sync completed run_id=%s database_id=%s generation=%s queried=%s created=%s updated=%s deleted=%s skipped=%s failed=%s quarantined=%s",
        ctx.run.id,
        ctx.catalog.id,
        ctx.generation,
        ctx.counters.field_values_queried,
        ctx.counters.field_values_created,
        ctx.counters.field_values_updated,
        ctx.counters.field_values_deleted,
        ctx.counters.field_values_skipped,
        ctx.counters.field_values_failed,
        ctx.counters.field_values_ineligible_quarantined,
    )

    error_safe = None
    if partial:
        error_safe = f"{ctx.counters.field_values_failed} field(s) failed during FieldValues sync"

    return FieldValuesSyncResult(
        succeeded=not partial,
        partial=partial,
        counters=ctx.counters.as_dict(),
        error_code="field_values_failures" if partial else None,
        error_safe=error_safe,
    )
