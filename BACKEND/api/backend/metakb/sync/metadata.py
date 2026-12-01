"""Stage A metadata synchronization orchestration."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from metakb.constants import (
    BULK_FIELD_ENUMERATION_MAX_TABLES,
    FIELD_METADATA_BATCH_SIZE,
    SYNC_MAX_FIELDS_PER_TABLE,
    TABLE_METADATA_BATCH_SIZE,
)
from metakb.drivers.base import ObservedField, ObservedForeignKey, ObservedTable, TableIdentity
from metakb.drivers.identifiers import normalize_table_identity
from metakb.drivers.streaming import WarehouseCursorStream
from metakb.errors import classify_warehouse_error, sanitize_error_message
from metakb.observability.step_logger import metakb_step
from metakb.storage.reconciliation_repository import (
    deactivate_unobserved_fields_for_table,
    deactivate_unobserved_relationships,
    deactivate_unobserved_tables,
    load_field_map,
    load_relationship_map,
    load_table_map,
    mark_metadata_sync_aborted,
    mark_metadata_sync_complete,
    reconcile_observed_fields,
    reconcile_observed_foreign_keys,
    reconcile_observed_tables,
    resolve_table_identities,
    update_database_metadata,
)
from metakb.sync.context import MetadataSyncContext
from models import MetaKBTable

logger = logging.getLogger(__name__)


@dataclass
class MetadataSyncResult:
    succeeded: bool
    partial: bool
    error_code: str | None = None
    error_safe: str | None = None
    counters: dict[str, Any] | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _maybe_heartbeat(ctx: MetadataSyncContext) -> None:
    if ctx.on_heartbeat is not None:
        await ctx.on_heartbeat()


async def _maybe_commit_work(ctx: MetadataSyncContext) -> None:
    if ctx.on_work_commit is not None:
        await ctx.on_work_commit()


def should_use_bulk_field_enumeration(engine: str, active_table_count: int) -> bool:
    """Bulk field stream is fast for small catalogs; large MySQL catalogs use per-table reads."""
    normalized = str(engine or "").strip().lower()
    if normalized == "mongodb":
        return False
    if normalized != "mysql":
        return True
    return int(active_table_count) <= BULK_FIELD_ENUMERATION_MAX_TABLES


def _warehouse_snapshot(ctx: MetadataSyncContext) -> dict[str, Any]:
    from metakb.drivers.mongo.connection import wrap_pool_for_metakb
    from metakb.storage.identity import normalize_engine

    pool = ctx.pool_info["pool"]
    engine = normalize_engine(getattr(ctx.driver, "engine", None) or getattr(ctx.connection, "type", None))
    if engine == "mongodb":
        pool = wrap_pool_for_metakb(pool, str(ctx.connection.database or ""))
    return {
        "driver": ctx.driver,
        "pool": pool,
        "schema_filter": ctx.schema_filter,
    }


def _collect_database_metadata(
    snapshot: dict[str, Any],
) -> tuple[Any, str | None, bool, str | None]:
    driver = snapshot["driver"]
    pool = snapshot["pool"]
    try:
        with pool.connect() as conn:
            version = driver.fetch_database_version(conn)
            timezone = driver.fetch_database_timezone(conn)
        return version, timezone, True, None
    except Exception as exc:
        return None, None, False, sanitize_error_message(str(exc))


def _open_table_stream(snapshot: dict[str, Any]) -> WarehouseCursorStream[ObservedTable]:
    driver = snapshot["driver"]
    pool = snapshot["pool"]
    schema_filter = snapshot["schema_filter"]

    def _factory(conn: Any):
        return driver.iter_tables(conn, schema_filter=schema_filter)

    return WarehouseCursorStream(pool, _factory)


def _open_field_stream(
    snapshot: dict[str, Any],
    *,
    table_identities: list[TableIdentity] | None,
) -> WarehouseCursorStream[ObservedField]:
    driver = snapshot["driver"]
    pool = snapshot["pool"]
    schema_filter = snapshot["schema_filter"]

    def _factory(conn: Any):
        return driver.iter_fields(
            conn,
            schema_filter=schema_filter,
            table_identities=table_identities,
            max_fields_per_table=SYNC_MAX_FIELDS_PER_TABLE,
        )

    return WarehouseCursorStream(pool, _factory)


def _open_foreign_key_stream(
    snapshot: dict[str, Any],
    *,
    table_identities: list[TableIdentity],
) -> WarehouseCursorStream[ObservedForeignKey]:
    driver = snapshot["driver"]
    pool = snapshot["pool"]
    schema_filter = snapshot["schema_filter"]

    def _factory(conn: Any):
        return driver.iter_foreign_keys(
            conn,
            schema_filter=schema_filter,
            table_identities=table_identities or None,
        )

    return WarehouseCursorStream(pool, _factory)


async def _stream_and_reconcile_tables(
    db: AsyncSession,
    ctx: MetadataSyncContext,
    table_map: dict[tuple[str, str], MetaKBTable],
) -> tuple[dict[tuple[str, str], MetaKBTable], bool, str | None]:
    snapshot = _warehouse_snapshot(ctx)
    stream = _open_table_stream(snapshot)
    error: str | None = None

    try:
        await asyncio.to_thread(stream.open)
        while True:
            chunk, exhausted = await asyncio.to_thread(
                stream.next_chunk,
                TABLE_METADATA_BATCH_SIZE,
            )
            if chunk:
                table_map = await reconcile_observed_tables(
                    db,
                    database_id=ctx.database_id,
                    generation=ctx.generation,
                    observed_tables=chunk,
                    table_map=table_map,
                    counters=ctx.counters,
                )
                await db.flush()
                await _maybe_commit_work(ctx)
                await _maybe_heartbeat(ctx)
            if exhausted:
                break
        return table_map, True, None
    except Exception as exc:
        if classify_warehouse_error(exc) == "timeout":
            ctx.counters.warehouse_timeouts += 1
        error = sanitize_error_message(str(exc))
        return table_map, False, error
    finally:
        await asyncio.to_thread(stream.close)


async def _flush_field_batch(
    db: AsyncSession,
    ctx: MetadataSyncContext,
    *,
    table: MetaKBTable,
    observed_fields: list[ObservedField],
    field_maps: dict[int, dict[str, Any]],
) -> None:
    if not observed_fields:
        return
    table_id = int(table.id)
    field_map = field_maps.get(table_id)
    if field_map is None:
        field_map = await load_field_map(db, table_id)
        field_maps[table_id] = field_map
    for chunk in _chunk_fields(observed_fields, FIELD_METADATA_BATCH_SIZE):
        await reconcile_observed_fields(
            db,
            table_id=table_id,
            generation=ctx.generation,
            observed_fields=chunk,
            field_map=field_map,
            counters=ctx.counters,
        )
        await db.flush()
        await _maybe_commit_work(ctx)


async def _stream_bulk_fields_and_reconcile(
    db: AsyncSession,
    ctx: MetadataSyncContext,
    *,
    active_tables: list[MetaKBTable],
) -> tuple[bool, str | None]:
    snapshot = _warehouse_snapshot(ctx)
    active_by_key = {
        normalize_table_identity(table.schema_name, table.name): table
        for table in active_tables
    }
    field_maps: dict[int, dict[str, Any]] = {}
    field_counts: dict[TableIdentity, int] = defaultdict(int)
    pending_by_key: dict[TableIdentity, list[ObservedField]] = defaultdict(list)
    stream = _open_field_stream(snapshot, table_identities=None)
    error: str | None = None

    try:
        await asyncio.to_thread(stream.open)
        while True:
            chunk, exhausted = await asyncio.to_thread(
                stream.next_chunk,
                FIELD_METADATA_BATCH_SIZE,
            )
            for field in chunk:
                key = normalize_table_identity(field.schema_name, field.table_name)
                table = active_by_key.get(key)
                if table is None:
                    continue
                pending_by_key[key].append(field)
                field_counts[key] += 1
                if len(pending_by_key[key]) >= FIELD_METADATA_BATCH_SIZE:
                    await _flush_field_batch(
                        db,
                        ctx,
                        table=table,
                        observed_fields=pending_by_key[key],
                        field_maps=field_maps,
                    )
                    pending_by_key[key] = []
            if exhausted:
                break

        for key, table in sorted(active_by_key.items(), key=lambda item: item[0]):
            await _flush_field_batch(
                db,
                ctx,
                table=table,
                observed_fields=pending_by_key.get(key, []),
                field_maps=field_maps,
            )
            if field_counts.get(key, 0) >= SYNC_MAX_FIELDS_PER_TABLE:
                ctx.counters.fields_capped_tables += 1
            await deactivate_unobserved_fields_for_table(
                db,
                table_id=int(table.id),
                generation=ctx.generation,
                counters=ctx.counters,
            )
            await _maybe_commit_work(ctx)
            await _maybe_heartbeat(ctx)

        ctx.counters.warehouse_statements += 1
        return True, None
    except Exception as exc:
        if classify_warehouse_error(exc) == "timeout":
            ctx.counters.warehouse_timeouts += 1
        error = sanitize_error_message(str(exc))
        return False, error
    finally:
        await asyncio.to_thread(stream.close)


async def _stream_fields_per_table_and_reconcile(
    db: AsyncSession,
    ctx: MetadataSyncContext,
    *,
    active_tables: list[MetaKBTable],
) -> tuple[bool, str | None, str | None]:
    snapshot = _warehouse_snapshot(ctx)
    fields_error: str | None = None

    for table in sorted(active_tables, key=lambda row: (row.schema_name, row.name)):
        table_key = normalize_table_identity(table.schema_name, table.name)
        stream = _open_field_stream(
            snapshot,
            table_identities=[table_key],
        )
        field_maps: dict[int, dict[str, Any]] = {}
        field_count = 0
        pending: list[ObservedField] = []

        try:
            await asyncio.to_thread(stream.open)
            while True:
                chunk, exhausted = await asyncio.to_thread(
                    stream.next_chunk,
                    FIELD_METADATA_BATCH_SIZE,
                )
                for field in chunk:
                    pending.append(field)
                    field_count += 1
                    if len(pending) >= FIELD_METADATA_BATCH_SIZE:
                        await _flush_field_batch(
                            db,
                            ctx,
                            table=table,
                            observed_fields=pending,
                            field_maps=field_maps,
                        )
                        pending = []
                if exhausted:
                    break

            await _flush_field_batch(
                db,
                ctx,
                table=table,
                observed_fields=pending,
                field_maps=field_maps,
            )
            if field_count >= SYNC_MAX_FIELDS_PER_TABLE:
                ctx.counters.fields_capped_tables += 1
            await deactivate_unobserved_fields_for_table(
                db,
                table_id=int(table.id),
                generation=ctx.generation,
                counters=ctx.counters,
            )
            ctx.counters.warehouse_statements += 1
            await _maybe_commit_work(ctx)
            await _maybe_heartbeat(ctx)
        except Exception as exc:
            if classify_warehouse_error(exc) == "timeout":
                ctx.counters.warehouse_timeouts += 1
            fields_error = sanitize_error_message(str(exc))
            logger.warning(
                "MetaKB field enumeration failed database_id=%s table=%s.%s error=%s",
                ctx.database_id,
                table.schema_name,
                table.name,
                fields_error,
            )
            return False, fields_error, fields_error
        finally:
            await asyncio.to_thread(stream.close)

    return True, None, None


async def _stream_foreign_keys_and_reconcile(
    db: AsyncSession,
    ctx: MetadataSyncContext,
    *,
    table_map: dict[tuple[str, str], MetaKBTable],
    relationship_map: dict[tuple[str, int, int], Any],
    table_identities: list[TableIdentity],
) -> tuple[dict[tuple[str, int, int], Any], bool, str | None]:
    snapshot = _warehouse_snapshot(ctx)
    stream = _open_foreign_key_stream(snapshot, table_identities=table_identities)
    pending: list[ObservedForeignKey] = []
    error: str | None = None

    try:
        await asyncio.to_thread(stream.open)
        while True:
            chunk, exhausted = await asyncio.to_thread(
                stream.next_chunk,
                TABLE_METADATA_BATCH_SIZE,
            )
            if chunk:
                pending.extend(chunk)
            if exhausted:
                break

        if pending:
            relationship_map = await reconcile_observed_foreign_keys(
                db,
                database_id=ctx.database_id,
                generation=ctx.generation,
                observed_fks=pending,
                table_map=table_map,
                relationship_map=relationship_map,
                counters=ctx.counters,
            )
            await db.flush()
            await _maybe_commit_work(ctx)

        ctx.counters.warehouse_statements += 1
        return relationship_map, True, None
    except Exception as exc:
        if classify_warehouse_error(exc) == "timeout":
            ctx.counters.warehouse_timeouts += 1
        error = sanitize_error_message(str(exc))
        return relationship_map, False, error
    finally:
        await asyncio.to_thread(stream.close)


async def run_metadata_phase(
    db: AsyncSession,
    ctx: MetadataSyncContext,
) -> MetadataSyncResult:
    counters = ctx.counters

    async with metakb_step(
        "metadata.database_version",
        database_id=ctx.database_id,
        generation=ctx.generation,
    ):
        version, timezone, version_ok, version_error = await asyncio.to_thread(
            _collect_database_metadata,
            _warehouse_snapshot(ctx),
        )
    counters.warehouse_statements += 2
    await _maybe_heartbeat(ctx)

    if not version_ok:
        await mark_metadata_sync_aborted(db, ctx.catalog)
        return MetadataSyncResult(
            succeeded=False,
            partial=False,
            error_code="database_metadata_failed",
            error_safe=version_error,
            counters=counters.as_dict(),
        )

    await update_database_metadata(
        db,
        ctx.catalog,
        version_info=version,
        timezone=timezone,
    )
    await _maybe_commit_work(ctx)

    table_map = await load_table_map(db, ctx.database_id)
    async with metakb_step(
        "metadata.tables_enumeration",
        database_id=ctx.database_id,
        generation=ctx.generation,
    ):
        table_map, tables_complete, tables_error = await _stream_and_reconcile_tables(
            db,
            ctx,
            table_map,
        )
    counters.warehouse_statements += 1
    await _maybe_heartbeat(ctx)

    if not tables_complete:
        await mark_metadata_sync_aborted(db, ctx.catalog)
        return MetadataSyncResult(
            succeeded=False,
            partial=True,
            error_code="table_enumeration_failed",
            error_safe=tables_error,
            counters=counters.as_dict(),
        )

    async with metakb_step(
        "metadata.tables_deactivate_unobserved",
        database_id=ctx.database_id,
        generation=ctx.generation,
    ):
        await deactivate_unobserved_tables(
            db,
            database_id=ctx.database_id,
            generation=ctx.generation,
            counters=counters,
        )
    await _maybe_commit_work(ctx)

    active_tables = [
        table
        for table in table_map.values()
        if int(table.active or 0) == 1
        and int(table.observed_generation or 0) == ctx.generation
    ]

    async with metakb_step(
        "metadata.fields_enumeration",
        database_id=ctx.database_id,
        generation=ctx.generation,
        active_tables=len(active_tables),
    ):
        fields_partial = False
        use_bulk = should_use_bulk_field_enumeration(
            ctx.driver.engine,
            len(active_tables),
        )
        if use_bulk:
            fields_complete, fields_error = await _stream_bulk_fields_and_reconcile(
                db,
                ctx,
                active_tables=active_tables,
            )
            if not fields_complete:
                (
                    fields_complete,
                    fields_error,
                    per_table_error,
                ) = await _stream_fields_per_table_and_reconcile(
                    db,
                    ctx,
                    active_tables=active_tables,
                )
                fields_partial = not fields_complete
                fields_error = per_table_error or fields_error
        else:
            (
                fields_complete,
                fields_error,
                per_table_error,
            ) = await _stream_fields_per_table_and_reconcile(
                db,
                ctx,
                active_tables=active_tables,
            )
            fields_partial = not fields_complete
            fields_error = per_table_error or fields_error

    if not fields_complete:
        await mark_metadata_sync_aborted(db, ctx.catalog)
        return MetadataSyncResult(
            succeeded=False,
            partial=True,
            error_code="field_enumeration_partial" if fields_partial else "field_enumeration_failed",
            error_safe=fields_error,
            counters=counters.as_dict(),
        )

    table_identities = await resolve_table_identities(table_map)
    relationship_map = await load_relationship_map(db, ctx.database_id)
    async with metakb_step(
        "metadata.foreign_keys_enumeration",
        database_id=ctx.database_id,
        generation=ctx.generation,
    ):
        relationship_map, fks_complete, fks_error = await _stream_foreign_keys_and_reconcile(
            db,
            ctx,
            table_map=table_map,
            relationship_map=relationship_map,
            table_identities=table_identities,
        )
    await _maybe_heartbeat(ctx)

    if not fks_complete:
        await mark_metadata_sync_aborted(db, ctx.catalog)
        return MetadataSyncResult(
            succeeded=False,
            partial=True,
            error_code="fk_enumeration_failed",
            error_safe=fks_error,
            counters=counters.as_dict(),
        )

    async with metakb_step(
        "metadata.relationships_deactivate_unobserved",
        database_id=ctx.database_id,
        generation=ctx.generation,
    ):
        await deactivate_unobserved_relationships(
            db,
            database_id=ctx.database_id,
            generation=ctx.generation,
            counters=counters,
        )
    await _maybe_commit_work(ctx)

    async with metakb_step(
        "metadata.complete",
        database_id=ctx.database_id,
        generation=ctx.generation,
    ):
        await mark_metadata_sync_complete(
            db,
            ctx.catalog,
            generation=ctx.generation,
            synced_at=_utcnow(),
            publish_generation=not ctx.defer_generation_publication,
        )
        await _maybe_commit_work(ctx)
    return MetadataSyncResult(
        succeeded=True,
        partial=False,
        counters=counters.as_dict(),
    )


def _chunk_fields(fields: list[ObservedField], chunk_size: int) -> list[list[ObservedField]]:
    if not fields:
        return []
    return [
        fields[index : index + chunk_size]
        for index in range(0, len(fields), chunk_size)
    ]
