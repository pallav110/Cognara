"""Top-level MetaKB sync orchestrator."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Coroutine

from sqlalchemy.ext.asyncio import AsyncSession

from metakb.analyze.context import AnalyzeSyncContext
from metakb.analyze.phase import AnalyzeSyncResult, run_analyze_phase
from metakb.constants import MetaKBSyncPhase
from metakb.drivers import get_driver
from metakb.jobs.cancellation import ensure_run_not_cancelled
from metakb.observability.step_logger import metakb_step
from metakb.storage.reconciliation_repository import (
    mark_analyze_sync_complete,
    mark_catalog_generation_published,
    mark_field_values_sync_complete,
)
from metakb.storage.run_repository import touch_run_phase
from metakb.sync.context import MetadataSyncContext
from metakb.sync.metadata import MetadataSyncResult, run_metadata_phase
from metakb.sync.field_values import FieldValuesSyncContext, run_field_values_phase
from metakb.sync.modes import (
    catalog_agent_eager_values_enabled,
    mode_defers_generation_publication,
    mode_includes_analyze,
    mode_includes_field_values,
    mode_includes_sensitivity,
    mode_is_field_values_only,
)
from metakb.sync.engine_profiles import metadata_only_catalog_publish, sync_engine
from metakb.sync.sensitivity import SensitivitySyncContext, run_sensitivity_phase
from models import Connection, MetaKBDatabase, MetaKBSyncRun

logger = logging.getLogger(__name__)

HeartbeatCallback = Callable[[], Coroutine[Any, Any, None]]


@dataclass
class CatalogSyncResult:
    succeeded: bool
    partial: bool
    error_code: str | None = None
    error_safe: str | None = None
    counters: dict[str, Any] | None = None
    analyze_ran: bool = False
    sensitivity_ran: bool = False
    field_values_ran: bool = False


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _merge_counters(*parts: dict[str, Any] | None) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for part in parts:
        if not part:
            continue
        for key, value in part.items():
            existing = merged.get(key)
            if isinstance(existing, (int, float)) and isinstance(value, (int, float)):
                merged[key] = existing + value
            else:
                merged[key] = value
    return merged


async def _publish_deferred_generation(
    db: AsyncSession,
    *,
    catalog: MetaKBDatabase,
    generation: int,
    synced_at: datetime,
    stamp_field_values: bool = False,
) -> None:
    await mark_catalog_generation_published(
        db,
        catalog,
        generation=int(generation),
    )
    await mark_analyze_sync_complete(
        db,
        catalog,
        generation=int(generation),
        synced_at=synced_at,
    )
    if stamp_field_values:
        await mark_field_values_sync_complete(
            db,
            catalog,
            generation=int(generation),
            synced_at=synced_at,
        )


async def run_metadata_sync(
    db: AsyncSession,
    *,
    connection: Connection,
    catalog: MetaKBDatabase,
    run: MetaKBSyncRun,
    pool_info: dict[str, Any],
    generation: int,
    defer_generation_publication: bool = False,
    on_heartbeat: HeartbeatCallback | None = None,
    on_work_commit: HeartbeatCallback | None = None,
) -> MetadataSyncResult:
    if int(getattr(catalog, "completed_generation", 0) or 0) < 1:
        catalog.initial_sync_status = "running"

    schema_filter = getattr(connection, "schema_name", None)
    driver = get_driver(str(catalog.engine or connection.type))

    ctx = MetadataSyncContext(
        connection=connection,
        catalog=catalog,
        run=run,
        generation=int(generation),
        driver=driver,
        pool_info=pool_info,
        schema_filter=str(schema_filter).strip() if schema_filter else None,
        defer_generation_publication=defer_generation_publication,
        on_heartbeat=on_heartbeat,
        on_work_commit=on_work_commit,
    )

    await touch_run_phase(db, run, MetaKBSyncPhase.METADATA.value)
    if on_work_commit is not None:
        await on_work_commit()

    logger.info(
        "MetaKB metadata sync started run_id=%s database_id=%s connection_id=%s generation=%s defer_publication=%s",
        run.id,
        catalog.id,
        connection.id,
        generation,
        defer_generation_publication,
    )

    return await run_metadata_phase(db, ctx)


async def _sync_checkpoint(
    db: AsyncSession,
    run: MetaKBSyncRun,
    *,
    on_heartbeat: HeartbeatCallback | None = None,
) -> None:
    if on_heartbeat is not None:
        await on_heartbeat()
        return
    await ensure_run_not_cancelled(
        db,
        run,
        now=_utcnow(),
        reason_safe="Sync cancelled",
    )


async def run_field_values_only_sync(
    db: AsyncSession,
    *,
    connection: Connection,
    catalog: MetaKBDatabase,
    run: MetaKBSyncRun,
    pool_info: dict[str, Any],
    generation: int,
    on_heartbeat: HeartbeatCallback | None = None,
) -> CatalogSyncResult:
    """Refresh recently used FieldValues without metadata/analyze/sensitivity phases."""
    await _sync_checkpoint(db, run, on_heartbeat=on_heartbeat)
    schema_filter = getattr(connection, "schema_name", None)
    driver = get_driver(str(catalog.engine or connection.type))
    field_values_ctx = FieldValuesSyncContext(
        connection=connection,
        catalog=catalog,
        run=run,
        generation=int(generation),
        driver=driver,
        pool_info=pool_info,
        schema_filter=str(schema_filter).strip() if schema_filter else None,
        eager_create=False,
        on_heartbeat=on_heartbeat,
    )
    async with metakb_step(
        "sync.field_values_only",
        generation=generation,
        run_id=int(run.id),
    ):
        field_values_result = await run_field_values_phase(db, field_values_ctx)
    counters = field_values_result.counters or {}
    if not field_values_result.succeeded:
        return CatalogSyncResult(
            succeeded=False,
            partial=field_values_result.partial,
            error_code=field_values_result.error_code,
            error_safe=field_values_result.error_safe,
            counters=counters,
            analyze_ran=False,
            sensitivity_ran=False,
            field_values_ran=True,
        )
    return CatalogSyncResult(
        succeeded=True,
        partial=False,
        counters=counters,
        analyze_ran=False,
        sensitivity_ran=False,
        field_values_ran=True,
    )


async def run_catalog_sync(
    db: AsyncSession,
    *,
    connection: Connection,
    catalog: MetaKBDatabase,
    run: MetaKBSyncRun,
    pool_info: dict[str, Any],
    generation: int,
    requested_mode: str,
    refingerprint: bool = False,
    on_heartbeat: HeartbeatCallback | None = None,
    on_work_commit: HeartbeatCallback | None = None,
) -> CatalogSyncResult:
    if mode_is_field_values_only(requested_mode):
        return await run_field_values_only_sync(
            db,
            connection=connection,
            catalog=catalog,
            run=run,
            pool_info=pool_info,
            generation=generation,
            on_heartbeat=on_heartbeat,
        )

    await _sync_checkpoint(db, run, on_heartbeat=on_heartbeat)

    defer_publication = mode_defers_generation_publication(requested_mode)
    async with metakb_step(
        "sync.metadata",
        generation=generation,
        requested_mode=requested_mode,
        run_id=int(run.id),
    ):
        metadata_result = await run_metadata_sync(
            db,
            connection=connection,
            catalog=catalog,
            run=run,
            pool_info=pool_info,
            generation=generation,
            defer_generation_publication=defer_publication,
            on_heartbeat=on_heartbeat,
            on_work_commit=on_work_commit,
        )
    if not metadata_result.succeeded:
        return CatalogSyncResult(
            succeeded=False,
            partial=metadata_result.partial,
            error_code=metadata_result.error_code,
            error_safe=metadata_result.error_safe,
            counters=metadata_result.counters,
            analyze_ran=False,
            sensitivity_ran=False,
        )

    if defer_publication:
        await mark_catalog_generation_published(
            db,
            catalog,
            generation=int(generation),
        )
        if on_work_commit is not None:
            await on_work_commit()

    engine = sync_engine(catalog, connection)
    if metadata_only_catalog_publish(engine):
        await mark_analyze_sync_complete(
            db,
            catalog,
            generation=int(generation),
            synced_at=_utcnow(),
        )
        return CatalogSyncResult(
            succeeded=True,
            partial=False,
            counters=metadata_result.counters,
            analyze_ran=False,
            sensitivity_ran=False,
            field_values_ran=False,
        )

    await _sync_checkpoint(db, run, on_heartbeat=on_heartbeat)

    if not mode_includes_analyze(requested_mode):
        return CatalogSyncResult(
            succeeded=True,
            partial=False,
            counters=metadata_result.counters,
            analyze_ran=False,
            sensitivity_ran=False,
        )

    schema_filter = getattr(connection, "schema_name", None)
    driver = get_driver(str(catalog.engine or connection.type))
    analyze_ctx = AnalyzeSyncContext(
        connection=connection,
        catalog=catalog,
        run=run,
        generation=int(generation),
        driver=driver,
        pool_info=pool_info,
        schema_filter=str(schema_filter).strip() if schema_filter else None,
        refingerprint=refingerprint,
        on_heartbeat=on_heartbeat,
        on_work_commit=on_work_commit,
    )
    async with metakb_step(
        "sync.analyze",
        generation=generation,
        run_id=int(run.id),
        refingerprint=refingerprint,
    ):
        analyze_result = await run_analyze_phase(db, analyze_ctx)
    counters = _merge_counters(metadata_result.counters, analyze_result.counters)

    if not analyze_result.succeeded:
        return CatalogSyncResult(
            succeeded=False,
            partial=analyze_result.partial,
            error_code=analyze_result.error_code,
            error_safe=analyze_result.error_safe,
            counters=counters,
            analyze_ran=True,
            sensitivity_ran=False,
        )

    await _sync_checkpoint(db, run, on_heartbeat=on_heartbeat)

    if not mode_includes_sensitivity(requested_mode):
        return CatalogSyncResult(
            succeeded=True,
            partial=False,
            counters=counters,
            analyze_ran=True,
            sensitivity_ran=False,
        )

    sensitivity_ctx = SensitivitySyncContext(
        connection=connection,
        catalog=catalog,
        run=run,
        generation=int(generation),
        schema_filter=str(schema_filter).strip() if schema_filter else None,
        on_heartbeat=on_heartbeat,
    )
    async with metakb_step(
        "sync.sensitivity",
        generation=generation,
        run_id=int(run.id),
    ):
        sensitivity_result = await run_sensitivity_phase(db, sensitivity_ctx)
    counters = _merge_counters(counters, sensitivity_result.counters)
    sensitivity_continuable = (
        sensitivity_result.succeeded
        or sensitivity_result.partial
        or sensitivity_result.skipped
    )

    field_values_result = None
    field_values_ran = False
    if mode_includes_field_values(requested_mode) and sensitivity_continuable:
        await _sync_checkpoint(db, run, on_heartbeat=on_heartbeat)
        field_values_ctx = FieldValuesSyncContext(
            connection=connection,
            catalog=catalog,
            run=run,
            generation=int(generation),
            driver=driver,
            pool_info=pool_info,
            schema_filter=str(schema_filter).strip() if schema_filter else None,
            eager_create=catalog_agent_eager_values_enabled(catalog),
            on_heartbeat=on_heartbeat,
        )
        async with metakb_step(
            "sync.field_values",
            generation=generation,
            run_id=int(run.id),
            eager_create=catalog_agent_eager_values_enabled(catalog),
        ):
            field_values_result = await run_field_values_phase(db, field_values_ctx)
        counters = _merge_counters(counters, field_values_result.counters)
        field_values_ran = True

    should_publish = defer_publication and sensitivity_continuable
    if mode_includes_field_values(requested_mode):
        should_publish = should_publish and field_values_result is not None and (
            field_values_result.succeeded or field_values_result.partial
        )
    if should_publish:
        await _publish_deferred_generation(
            db,
            catalog=catalog,
            generation=int(generation),
            synced_at=_utcnow(),
            stamp_field_values=field_values_ran,
        )

    if not sensitivity_continuable:
        return CatalogSyncResult(
            succeeded=False,
            partial=False,
            error_code=sensitivity_result.error_code,
            error_safe=sensitivity_result.error_safe,
            counters=counters,
            analyze_ran=True,
            sensitivity_ran=True,
            field_values_ran=False,
        )

    if field_values_result is not None and not field_values_result.succeeded:
        return CatalogSyncResult(
            succeeded=False,
            partial=field_values_result.partial,
            error_code=field_values_result.error_code,
            error_safe=field_values_result.error_safe,
            counters=counters,
            analyze_ran=True,
            sensitivity_ran=not sensitivity_result.skipped,
            field_values_ran=True,
        )

    if not sensitivity_result.succeeded:
        return CatalogSyncResult(
            succeeded=False,
            partial=True,
            error_code=sensitivity_result.error_code,
            error_safe=sensitivity_result.error_safe,
            counters=counters,
            analyze_ran=True,
            sensitivity_ran=True,
            field_values_ran=field_values_ran,
        )

    return CatalogSyncResult(
        succeeded=True,
        partial=False,
        counters=counters,
        analyze_ran=True,
        sensitivity_ran=not sensitivity_result.skipped,
        field_values_ran=field_values_ran,
    )
