"""Stage B analyze synchronization orchestration."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from functools import partial
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from metakb.analyze.classifiers.core import run_classifiers_for_fields
from metakb.analyze.context import AnalyzeSyncContext
from metakb.analyze.fingerprint import BatchFingerprinter
from metakb.analyze.sampling import TableSampleStream
from metakb.analyze.selection import (
    AnalyzeTablePlan,
    build_analyze_table_plan,
    chunk_fields,
    select_fields_for_refingerprint,
)
from metakb.constants import (
    ANALYZE_SAMPLE_ROW_CHUNK_SIZE,
    FIELD_METADATA_BATCH_SIZE,
    MAX_REFINGERPRINT_FIELD_COUNT,
    MetaKBSyncPhase,
)
from metakb.drivers.sample_sql import sample_field_from_catalog_field
from metakb.analyze.persist_result import FieldAnalysisPersistResult
from metakb.errors import (
    MetaKBSyncCancelledError,
    classify_warehouse_error,
    is_warehouse_timeout_error,
)
from metakb.storage.analyze_repository import (
    load_active_fields_for_table,
    load_active_tables_for_analysis,
    persist_field_fingerprints,
)
from metakb.storage.reconciliation_repository import mark_analyze_sync_complete
from metakb.storage.run_repository import touch_run_phase

logger = logging.getLogger(__name__)


@dataclass
class AnalyzeSyncResult:
    succeeded: bool
    partial: bool
    error_code: str | None = None
    error_safe: str | None = None
    counters: dict[str, Any] | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _maybe_heartbeat(ctx: AnalyzeSyncContext) -> None:
    if ctx.on_heartbeat is not None:
        await ctx.on_heartbeat()


async def _maybe_commit_work(ctx: AnalyzeSyncContext) -> None:
    if ctx.on_work_commit is not None:
        await ctx.on_work_commit()


def _apply_persist_result(ctx: AnalyzeSyncContext, result: FieldAnalysisPersistResult) -> None:
    ctx.counters.fields_fingerprinted += result.succeeded
    ctx.counters.fields_classified += result.classified
    ctx.counters.fields_generation_skipped += result.generation_skipped
    ctx.counters.fields_failed += result.failed
    ctx.counters.classifier_semantic_type += result.classifier_semantic_type
    ctx.counters.classifier_preview_disabled += result.classifier_preview_disabled


async def _sample_and_fingerprint_field_batch(
    db: AsyncSession,
    ctx: AnalyzeSyncContext,
    *,
    table: Any,
    field_batch: tuple[Any, ...] | list[Any],
    synced_at: datetime,
    table_has_name_field: bool,
) -> tuple[FieldAnalysisPersistResult, bool]:
    sample_fields = [sample_field_from_catalog_field(field) for field in field_batch]
    if not sample_fields:
        return FieldAnalysisPersistResult(), table_has_name_field

    fingerprinter = BatchFingerprinter(list(field_batch))
    stream = TableSampleStream(
        ctx.pool_info["pool"],
        engine=str(ctx.driver.engine),
        schema_name=str(table.schema_name),
        table_name=str(table.name),
        fields=sample_fields,
    )
    try:
        try:
            await asyncio.to_thread(stream.open)
            ctx.counters.warehouse_statements += 1
            while True:
                chunk, exhausted = await asyncio.to_thread(
                    stream.next_chunk,
                    ANALYZE_SAMPLE_ROW_CHUNK_SIZE,
                )
                for row_index, row in enumerate(chunk):
                    fingerprinter.update_row(row)
                    if (row_index + 1) % 25 == 0:
                        await _maybe_heartbeat(ctx)
                if chunk:
                    ctx.counters.rows_sampled += len(chunk)
                await _maybe_heartbeat(ctx)
                if exhausted:
                    break
        except Exception as exc:
            error_kind = classify_warehouse_error(exc)
            if error_kind == "timeout":
                ctx.counters.warehouse_timeouts += 1
            raise
    finally:
        await asyncio.to_thread(stream.close)

    fingerprints = await asyncio.to_thread(fingerprinter.finish)
    classifications, has_name_field = await asyncio.to_thread(
        partial(
            run_classifiers_for_fields,
            table_has_name_field=table_has_name_field,
        ),
        list(field_batch),
        fingerprints,
    )
    result = await persist_field_fingerprints(
        db,
        fingerprints=fingerprints,
        classifications=classifications,
        synced_at=synced_at,
        generation=ctx.generation,
    )
    await _maybe_commit_work(ctx)
    return result, has_name_field


def _should_publish_analyze_completion(ctx: AnalyzeSyncContext, *, partial: bool) -> bool:
    """Stamp ``last_analyze_at`` only when analyze produced durable derived metadata."""
    if not partial:
        return True
    return ctx.counters.fields_fingerprinted > 0


async def _analyze_table_plan(
    db: AsyncSession,
    ctx: AnalyzeSyncContext,
    plan: Any,
    *,
    synced_at: datetime,
) -> bool:
    """Sample warehouse rows and compute fingerprints for each bounded field batch.

    Returns True when the table was skipped due to warehouse permission denial.
    """
    table = plan.table
    table_has_name_field = False
    permission_denied = False
    for batch_index, field_batch in enumerate(plan.field_batches):
        await _maybe_heartbeat(ctx)
        if not field_batch:
            continue
        logger.debug(
            "MetaKB analyze fingerprinting table database_id=%s table_id=%s schema=%s name=%s batch=%s fields=%s",
            ctx.database_id,
            getattr(table, "id", None),
            getattr(table, "schema_name", None),
            getattr(table, "name", None),
            batch_index,
            len(field_batch),
        )
        try:
            persist_result, table_has_name_field = await _sample_and_fingerprint_field_batch(
                db,
                ctx,
                table=table,
                field_batch=field_batch,
                synced_at=synced_at,
                table_has_name_field=table_has_name_field,
            )
            _apply_persist_result(ctx, persist_result)
        except MetaKBSyncCancelledError:
            raise
        except Exception as exc:
            error_kind = classify_warehouse_error(exc)
            if error_kind == "permission":
                permission_denied = True
                logger.warning(
                    "MetaKB analyze permission denied database_id=%s table_id=%s schema=%s name=%s batch=%s fields=%s",
                    ctx.database_id,
                    getattr(table, "id", None),
                    getattr(table, "schema_name", None),
                    getattr(table, "name", None),
                    batch_index,
                    len(field_batch),
                )
                break
            if error_kind == "timeout":
                ctx.counters.warehouse_timeouts += 1
            ctx.counters.field_batches_failed += 1
            ctx.counters.fields_failed += len(field_batch)
            logger.warning(
                "MetaKB analyze field batch failed database_id=%s table_id=%s schema=%s name=%s batch=%s fields=%s",
                ctx.database_id,
                getattr(table, "id", None),
                getattr(table, "schema_name", None),
                getattr(table, "name", None),
                batch_index,
                len(field_batch),
                exc_info=True,
            )
    if permission_denied:
        ctx.counters.tables_permission_denied += 1
    return permission_denied


async def _run_opportunistic_refingerprint(
    db: AsyncSession,
    ctx: AnalyzeSyncContext,
    tables: list[Any],
    *,
    synced_at: datetime,
) -> None:
    """Refresh up to MAX_REFINGERPRINT_FIELD_COUNT already-current fingerprints."""
    remaining = MAX_REFINGERPRINT_FIELD_COUNT
    for table in tables:
        if remaining <= 0:
            break
        await _maybe_heartbeat(ctx)
        fields = await load_active_fields_for_table(db, int(table.id))
        selected, _skipped = select_fields_for_refingerprint(
            fields,
            max_fields=remaining,
            generation=ctx.generation,
        )
        if not selected:
            continue
        remaining -= len(selected)
        batches = tuple(
            tuple(batch)
            for batch in chunk_fields(selected, batch_size=FIELD_METADATA_BATCH_SIZE)
        )
        plan = AnalyzeTablePlan(
            table=table,
            field_batches=batches,
            fields_skipped=0,
            fields_selected=len(selected),
        )
        permission_denied = await _analyze_table_plan(db, ctx, plan, synced_at=synced_at)
        if permission_denied:
            continue


async def run_analyze_phase(
    db: AsyncSession,
    ctx: AnalyzeSyncContext,
) -> AnalyzeSyncResult:
    """Run the analyze phase for a catalog generation."""
    await touch_run_phase(db, ctx.run, MetaKBSyncPhase.ANALYZE.value)
    await _maybe_commit_work(ctx)

    logger.info(
        "MetaKB analyze sync started run_id=%s database_id=%s connection_id=%s generation=%s",
        ctx.run.id,
        ctx.catalog.id,
        ctx.connection_id,
        ctx.generation,
    )

    synced_at = _utcnow()
    tables = await load_active_tables_for_analysis(
        db,
        ctx.database_id,
        schema_filter=ctx.schema_filter,
    )
    for table in tables:
        await _maybe_heartbeat(ctx)

        fields = await load_active_fields_for_table(db, int(table.id))
        plan = build_analyze_table_plan(table, fields, generation=ctx.generation)
        if plan is None:
            ctx.counters.tables_skipped += 1
            logger.debug(
                "MetaKB analyze skipped table database_id=%s table_id=%s entity_type=%s",
                ctx.database_id,
                table.id,
                table.entity_type,
            )
            continue

        ctx.counters.fields_skipped += plan.fields_skipped
        if plan.fields_selected == 0:
            continue

        ctx.counters.tables_analyzed += 1

        await _analyze_table_plan(db, ctx, plan, synced_at=synced_at)

    if ctx.refingerprint:
        logger.info(
            "MetaKB analyze opportunistic refingerprint started run_id=%s database_id=%s generation=%s",
            ctx.run.id,
            ctx.catalog.id,
            ctx.generation,
        )
        await _run_opportunistic_refingerprint(
            db,
            ctx,
            tables,
            synced_at=synced_at,
        )

    partial = ctx.counters.tables_failed > 0 or ctx.counters.field_batches_failed > 0
    analyze_stamped = False
    if _should_publish_analyze_completion(ctx, partial=partial):
        analyze_stamped = await mark_analyze_sync_complete(
            db,
            ctx.catalog,
            generation=ctx.generation,
            synced_at=synced_at,
        )
    await db.flush()

    logger.info(
        "MetaKB analyze sync completed run_id=%s database_id=%s generation=%s analyze_stamped=%s tables_analyzed=%s tables_skipped=%s tables_permission_denied=%s tables_failed=%s field_batches_failed=%s fields_skipped=%s fields_fingerprinted=%s fields_classified=%s fields_generation_skipped=%s fields_failed=%s classifier_semantic_type=%s classifier_preview_disabled=%s rows_sampled=%s",
        ctx.run.id,
        ctx.catalog.id,
        ctx.generation,
        analyze_stamped,
        ctx.counters.tables_analyzed,
        ctx.counters.tables_skipped,
        ctx.counters.tables_permission_denied,
        ctx.counters.tables_failed,
        ctx.counters.field_batches_failed,
        ctx.counters.fields_skipped,
        ctx.counters.fields_fingerprinted,
        ctx.counters.fields_classified,
        ctx.counters.fields_generation_skipped,
        ctx.counters.fields_failed,
        ctx.counters.classifier_semantic_type,
        ctx.counters.classifier_preview_disabled,
        ctx.counters.rows_sampled,
    )

    error_parts: list[str] = []
    if ctx.counters.tables_failed:
        error_parts.append(f"{ctx.counters.tables_failed} table(s) failed during analyze")
    if ctx.counters.field_batches_failed:
        error_parts.append(
            f"{ctx.counters.field_batches_failed} field batch(es) failed during analyze"
        )
    return AnalyzeSyncResult(
        succeeded=not partial,
        partial=partial,
        error_code="analyze_failures" if partial else None,
        error_safe="; ".join(error_parts) if error_parts else None,
        counters=ctx.counters.as_dict(),
    )
