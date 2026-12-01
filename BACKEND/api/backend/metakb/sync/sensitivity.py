"""Stage C sensitivity synchronization orchestration."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Coroutine

from sqlalchemy.ext.asyncio import AsyncSession

from metakb.analyze.classifiers.data_sensitivity import TableContext
from metakb.analyze.selection import chunk_fields, filter_fields_for_generation
from metakb.constants import FIELD_METADATA_BATCH_SIZE, MetaKBSyncPhase
from metakb.observability.safe_logging import format_field_reference, safe_exception_summary
from metakb.sensitivity.policy import catalog_needs_policy_reevaluation
from metakb.settings import METAKB_DATA_SENSITIVITY_ENABLED
from metakb.storage.analyze_repository import (
    load_active_fields_for_table,
    load_active_tables_for_analysis,
)
from metakb.storage.sensitivity_repository import (
    classify_and_persist_field_sensitivity,
    mark_sensitivity_policy_applied,
    persist_field_sensitivity_failure,
    quarantine_field_values_when_sensitivity_disabled,
    reevaluate_and_persist_field_enforcement,
)
from metakb.storage.run_repository import touch_run_phase
from metakb.sync.counters import SensitivitySyncCounters
from models import Connection, MetaKBDatabase, MetaKBSyncRun

logger = logging.getLogger(__name__)

HeartbeatCallback = Callable[[], Coroutine[Any, Any, None]]


@dataclass
class SensitivitySyncContext:
    connection: Connection
    catalog: MetaKBDatabase
    run: MetaKBSyncRun
    generation: int
    schema_filter: str | None = None
    counters: SensitivitySyncCounters = field(default_factory=SensitivitySyncCounters)
    on_heartbeat: HeartbeatCallback | None = None

    @property
    def connection_id(self) -> int:
        return int(self.connection.id)

    @property
    def database_id(self) -> int:
        return int(self.catalog.id)


@dataclass
class SensitivitySyncResult:
    succeeded: bool
    partial: bool
    skipped: bool = False
    error_code: str | None = None
    error_safe: str | None = None
    counters: dict[str, Any] | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _maybe_heartbeat(ctx: SensitivitySyncContext) -> None:
    if ctx.on_heartbeat is not None:
        await ctx.on_heartbeat()


def _table_context(table: Any) -> TableContext:
    return TableContext(
        name=str(getattr(table, "name", "") or "") or None,
        entity_type=str(getattr(table, "entity_type", None) or "").strip() or None,
    )


def _record_status_counter(ctx: SensitivitySyncContext, status: str) -> None:
    normalized = str(status or "unknown").strip().lower()
    if normalized == "safe":
        ctx.counters.sensitivity_safe += 1
    elif normalized == "restricted":
        ctx.counters.sensitivity_restricted += 1
    elif normalized == "failed":
        ctx.counters.sensitivity_failed += 1
    else:
        ctx.counters.sensitivity_unknown += 1


def _apply_persist_result(ctx: SensitivitySyncContext, result: Any, field: Any) -> None:
    ctx.counters.fields_classified += result.classified
    ctx.counters.fields_failed += result.failed
    ctx.counters.fields_generation_skipped += result.generation_skipped
    ctx.counters.fields_unchanged += result.unchanged
    ctx.counters.fields_policy_reevaluated += result.policy_reevaluated
    ctx.counters.field_values_deleted += result.field_values_deleted
    if result.classified or (
        result.policy_reevaluated and result.status_changed
    ):
        _record_status_counter(ctx, getattr(field, "sensitivity_status", "unknown"))
        ctx.counters.record_sensitivity_category(getattr(field, "data_sensitivity", None))


async def _run_policy_reevaluation_pass(
    db: AsyncSession,
    ctx: SensitivitySyncContext,
) -> None:
    """Re-apply enforcement policy to every active field when the catalog is stale."""
    tables = await load_active_tables_for_analysis(
        db,
        ctx.database_id,
        schema_filter=ctx.schema_filter,
    )
    for table in tables:
        await _maybe_heartbeat(ctx)
        fields = await load_active_fields_for_table(db, int(table.id))
        for field_batch in chunk_fields(
            fields,
            batch_size=FIELD_METADATA_BATCH_SIZE,
        ):
            await _maybe_heartbeat(ctx)
            for field in field_batch:
                try:
                    persist_result = await reevaluate_and_persist_field_enforcement(
                        db,
                        field,
                    )
                except Exception as exc:
                    ctx.counters.fields_failed += 1
                    try:
                        persist_result = await persist_field_sensitivity_failure(db, field)
                    except Exception:
                        logger.warning(
                            "MetaKB sensitivity policy reevaluation failed %s error_type=%s",
                            format_field_reference(
                                field_id=getattr(field, "id", None),
                                table_id=getattr(table, "id", None),
                            ),
                            safe_exception_summary(exc),
                        )
                        continue
                    _apply_persist_result(ctx, persist_result, field)
                    logger.warning(
                        "MetaKB sensitivity policy reevaluation failed %s error_type=%s",
                        format_field_reference(
                            field_id=getattr(field, "id", None),
                            table_id=getattr(table, "id", None),
                        ),
                        safe_exception_summary(exc),
                    )
                    continue
                _apply_persist_result(ctx, persist_result, field)


async def run_sensitivity_phase(
    db: AsyncSession,
    ctx: SensitivitySyncContext,
) -> SensitivitySyncResult:
    """Classify active fields and persist enforcement status for one generation."""
    if not METAKB_DATA_SENSITIVITY_ENABLED:
        logger.info(
            "MetaKB sensitivity sync skipped (disabled) run_id=%s database_id=%s",
            ctx.run.id,
            ctx.catalog.id,
        )
        ctx.counters.sensitivity_skipped = 1
        ctx.counters.field_values_deleted += await quarantine_field_values_when_sensitivity_disabled(
            db,
            database_id=ctx.database_id,
            schema_filter=ctx.schema_filter,
        )
        return SensitivitySyncResult(
            succeeded=True,
            partial=False,
            skipped=True,
            counters=ctx.counters.as_dict(),
        )

    await touch_run_phase(db, ctx.run, MetaKBSyncPhase.SENSITIVITY.value)

    policy_stale = catalog_needs_policy_reevaluation(ctx.catalog)
    logger.info(
        "MetaKB sensitivity sync started run_id=%s database_id=%s connection_id=%s generation=%s policy_stale=%s",
        ctx.run.id,
        ctx.catalog.id,
        ctx.connection_id,
        ctx.generation,
        policy_stale,
    )

    if policy_stale:
        await _run_policy_reevaluation_pass(db, ctx)

    tables = await load_active_tables_for_analysis(
        db,
        ctx.database_id,
        schema_filter=ctx.schema_filter,
    )
    for table in tables:
        await _maybe_heartbeat(ctx)
        table_context = _table_context(table)

        fields = await load_active_fields_for_table(db, int(table.id))
        generation_fields, generation_skipped = filter_fields_for_generation(
            fields,
            generation=ctx.generation,
        )
        ctx.counters.fields_generation_skipped += generation_skipped

        for field_batch in chunk_fields(
            generation_fields,
            batch_size=FIELD_METADATA_BATCH_SIZE,
        ):
            await _maybe_heartbeat(ctx)
            for field in field_batch:
                try:
                    persist_result = await classify_and_persist_field_sensitivity(
                        db,
                        field,
                        table_context=table_context,
                        generation=ctx.generation,
                    )
                except Exception as exc:
                    ctx.counters.fields_failed += 1
                    try:
                        persist_result = await persist_field_sensitivity_failure(db, field)
                    except Exception:
                        logger.warning(
                            "MetaKB sensitivity persistence failed %s error_type=%s",
                            format_field_reference(
                                field_id=getattr(field, "id", None),
                                table_id=getattr(table, "id", None),
                            ),
                            safe_exception_summary(exc),
                        )
                        continue
                    _apply_persist_result(ctx, persist_result, field)
                    logger.warning(
                        "MetaKB sensitivity persistence failed %s error_type=%s",
                        format_field_reference(
                            field_id=getattr(field, "id", None),
                            table_id=getattr(table, "id", None),
                        ),
                        safe_exception_summary(exc),
                    )
                    continue
                _apply_persist_result(ctx, persist_result, field)

    await mark_sensitivity_policy_applied(db, ctx.catalog)
    await db.flush()

    partial = ctx.counters.fields_failed > 0
    logger.info(
        "MetaKB sensitivity sync completed run_id=%s database_id=%s generation=%s fields_classified=%s fields_failed=%s fields_generation_skipped=%s fields_unchanged=%s fields_policy_reevaluated=%s field_values_deleted=%s sensitivity_skipped=%s sensitivity_unknown=%s sensitivity_safe=%s sensitivity_restricted=%s sensitivity_failed=%s sensitivity_category_count=%s",
        ctx.run.id,
        ctx.catalog.id,
        ctx.generation,
        ctx.counters.fields_classified,
        ctx.counters.fields_failed,
        ctx.counters.fields_generation_skipped,
        ctx.counters.fields_unchanged,
        ctx.counters.fields_policy_reevaluated,
        ctx.counters.field_values_deleted,
        ctx.counters.sensitivity_skipped,
        ctx.counters.sensitivity_unknown,
        ctx.counters.sensitivity_safe,
        ctx.counters.sensitivity_restricted,
        ctx.counters.sensitivity_failed,
        len(ctx.counters.sensitivity_categories),
    )

    error_safe = None
    if partial:
        error_safe = f"{ctx.counters.fields_failed} field(s) failed during sensitivity"

    return SensitivitySyncResult(
        succeeded=not partial,
        partial=partial,
        counters=ctx.counters.as_dict(),
        error_code="sensitivity_failures" if partial else None,
        error_safe=error_safe,
    )
