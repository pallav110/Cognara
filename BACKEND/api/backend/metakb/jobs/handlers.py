"""MetaKB lifecycle handlers (probe + metadata synchronization)."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import db_manager
from core.connection_pool import connection_pool
from metakb.constants import (
    MetaKBEventType,
    MetaKBSyncMode,
    MetaKBSyncPhase,
    MetaKBSyncRunStatus,
)
from metakb.errors import (
    MetaKBLockContentionError,
    MetaKBLockUnavailableError,
    MetaKBSyncCancelledError,
    MetaKBSyncFenceLostError,
    sanitize_error_message,
)
from metakb.jobs.cancellation import (
    cancel_connection_metakb_work,
    ensure_run_not_cancelled,
    finalize_cancelled_run_if_needed,
    make_cooperative_checkpoint,
)
from metakb.jobs.locks import acquire_sync_lock, maintain_sync_lock, release_sync_lock
from metakb.observability.step_logger import metakb_run_trace, metakb_step
from metakb.settings import (
    METAKB_ENABLED,
    METAKB_LOCK_HEARTBEAT_SECONDS,
    METAKB_LOCK_LEASE_SECONDS,
)
from metakb.storage.platform_db_lock import commit_session_with_lock_retry
from metakb.storage.catalog_repository import (
    apply_catalog_schedule_config,
    deactivate_catalog,
    ensure_catalog_for_connection,
    get_catalog_by_connection,
    mark_catalog_visibility_changed,
    reload_catalog_row,
)
from metakb.storage.identity import is_metakb_supported_connection
from metakb.lifecycle.reconnect_skip import should_skip_connection_reconnected_sync
from metakb.storage.outbox_repository import mark_outbox_failed, mark_outbox_processed
from metakb.storage.reconciliation_repository import (
    allocate_sync_generation,
    mark_metadata_sync_aborted,
)
from metakb.sync.generation import (
    recovery_generation_from_payload,
    should_allocate_metadata_generation,
)
from metakb.storage.run_repository import (
    build_run_key,
    create_run,
    finish_run_in_new_session,
    get_active_run_for_catalog,
    mark_run_cancelled,
    mark_run_finished,
    mark_run_running,
    reload_run_row,
)
from metakb.sync.modes import should_opportunistic_refingerprint
from metakb.sync.orchestrator import run_catalog_sync
from models import Connection, MetaKBEventOutbox, MetaKBSyncRun
from services.background_job_handlers import ensure_background_task_runtime
from services.chart_refresh_connection_skip import probe_connection_for_refresh

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _worker_id() -> str:
    return f"{socket.gethostname()}:{uuid.uuid4().hex[:8]}"


def _connection_details(connection: Connection) -> dict[str, Any]:
    raw_read_only = getattr(connection, "is_read_only", 1)
    raw_timeout = getattr(connection, "statement_timeout_ms", 30000)
    return {
        "type": connection.type,
        "host": connection.host,
        "port": connection.port,
        "database": connection.database,
        "username": connection.username,
        "encrypted_password": connection.encrypted_password,
        "schema_name": getattr(connection, "schema_name", None),
        "ssl_mode": getattr(connection, "ssl_mode", "prefer") or "prefer",
        "is_read_only": bool(raw_read_only if raw_read_only is not None else 1),
        "statement_timeout_ms": int(raw_timeout if raw_timeout is not None else 30000),
    }


def _requested_mode_for_event(
    event_type: str,
    payload: dict[str, Any],
    *,
    connection: Connection,
    catalog: Any,
) -> str:
    if event_type == MetaKBEventType.RUN_RECOVERY.value:
        return str(payload.get("requested_mode") or MetaKBSyncMode.PROBE.value)

    override = payload.get("requested_mode")
    if override:
        return str(override)

    if event_type == MetaKBEventType.CONNECTION_CREATED.value:
        if catalog is not None and bool(int(getattr(catalog, "is_full_sync", 0) or 0)):
            return MetaKBSyncMode.FULL.value
        return MetaKBSyncMode.METADATA.value

    if event_type == MetaKBEventType.CONNECTION_VISIBILITY_CHANGED.value:
        return MetaKBSyncMode.FULL.value

    if event_type == MetaKBEventType.CONNECTION_RECONNECTED.value:
        return MetaKBSyncMode.METADATA.value

    if event_type == MetaKBEventType.CONNECTION_CREDENTIALS_CHANGED.value:
        return MetaKBSyncMode.PROBE.value
    return MetaKBSyncMode.PROBE.value


async def _resolve_sync_generation(
    db: AsyncSession,
    *,
    event_type: str,
    payload: dict[str, Any],
    catalog: Any,
    requested_mode: str,
) -> int:
    recovery_generation = recovery_generation_from_payload(payload)
    if recovery_generation is not None:
        return recovery_generation
    if event_type == MetaKBEventType.CONNECTION_VISIBILITY_CHANGED.value:
        return int(catalog.current_generation or 0)
    if should_allocate_metadata_generation(event_type, payload, requested_mode):
        return await allocate_sync_generation(db, catalog)
    return int(catalog.current_generation or 0)


async def _load_connection(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> Optional[Connection]:
    result = await db.execute(
        select(Connection).where(
            Connection.id == connection_id,
            Connection.company_code == company_code,
        )
    )
    return result.scalar_one_or_none()


async def _handle_deleted(
    db: AsyncSession,
    connection: Connection | None,
    *,
    row: MetaKBEventOutbox,
) -> dict[str, Any]:
    company_code = connection.company_code if connection is not None else row.company_code
    connection_id = int(connection.id) if connection is not None else int(row.connection_id)
    now = _utcnow()

    await deactivate_catalog(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    catalog = await get_catalog_by_connection(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    catalog_id = int(catalog.id) if catalog is not None else row.database_id
    cancel_stats = await cancel_connection_metakb_work(
        db,
        company_code=company_code,
        connection_id=connection_id,
        catalog_id=int(catalog_id) if catalog_id is not None else None,
        exclude_outbox_id=int(row.id),
        reason_safe="Connection deleted",
        now=now,
    )
    return {
        "action": "catalog_deactivated",
        "catalog_id": int(catalog.id) if catalog is not None else None,
        **cancel_stats,
    }


async def _handle_paused(
    db: AsyncSession,
    connection: Connection,
    *,
    row: MetaKBEventOutbox,
) -> dict[str, Any]:
    catalog = await get_catalog_by_connection(
        db,
        company_code=connection.company_code,
        connection_id=int(connection.id),
    )
    if catalog is None:
        return {"action": "noop_no_catalog"}

    now = _utcnow()
    cancel_stats = await cancel_connection_metakb_work(
        db,
        company_code=connection.company_code,
        connection_id=int(connection.id),
        catalog_id=int(catalog.id),
        exclude_outbox_id=int(row.id),
        reason_safe="Connection paused",
        now=now,
    )
    return {
        "action": "pause_recorded",
        "catalog_id": int(catalog.id),
        **cancel_stats,
    }


async def _handle_schedule_changed(
    db: AsyncSession,
    connection: Connection,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Recompute due timestamps from persisted schedule config; no warehouse scan."""
    catalog = await get_catalog_by_connection(
        db,
        company_code=connection.company_code,
        connection_id=int(connection.id),
    )
    if catalog is None:
        catalog = await ensure_catalog_for_connection(db, connection)

    await apply_catalog_schedule_config(
        db,
        catalog,
        metadata_schedule_cron=payload.get("metadata_schedule_cron"),
        field_values_schedule_cron=payload.get("field_values_schedule_cron"),
        is_full_sync=payload.get("is_full_sync"),
        agent_eager_values=payload.get("agent_eager_values"),
        now=_utcnow(),
    )
    return {
        "action": "schedule_recomputed",
        "catalog_id": int(catalog.id),
        "next_metadata_sync_at": catalog.next_metadata_sync_at.isoformat()
        if catalog.next_metadata_sync_at
        else None,
        "next_field_values_sync_at": catalog.next_field_values_sync_at.isoformat()
        if catalog.next_field_values_sync_at
        else None,
    }


async def _abort_catalog_if_initial_sync_incomplete(
    db: AsyncSession,
    catalog_id: int,
) -> None:
    catalog = await reload_catalog_row(db, catalog_id)
    if catalog is None:
        return
    if int(catalog.completed_generation or 0) >= 1:
        return
    await mark_metadata_sync_aborted(db, catalog)
    await db.commit()


async def _probe_connection(connection: Connection) -> tuple[bool, str | None]:
    # Reuse a live process-local pool. Closing Mongo SRV clients on every
    # probe poisons Celery prefork workers: the first connect works, every
    # later MongoClient+ping dies at serverSelectionTimeoutMS.
    details = _connection_details(connection)
    established = await connection_pool.establish_connection(int(connection.id), details)
    if not established:
        return False, "Could not establish warehouse connection in worker"
    probe_ok, probe_error = await probe_connection_for_refresh(connection)
    if not probe_ok:
        return False, probe_error or "Warehouse probe failed"
    return True, None


async def _run_sync(
    db: AsyncSession,
    *,
    row: MetaKBEventOutbox,
    connection: Connection,
    payload: dict[str, Any],
    lock_token: str,
    worker_id: str,
    now: datetime,
) -> dict[str, Any]:
    run_ref: list[MetaKBSyncRun | None] = [None]
    try:
        return await _execute_run_sync(
            db,
            row=row,
            connection=connection,
            payload=payload,
            lock_token=lock_token,
            worker_id=worker_id,
            now=now,
            run_ref=run_ref,
        )
    except asyncio.CancelledError:
        active_run = run_ref[0]
        if active_run is not None:
            await finalize_cancelled_run_if_needed(
                db,
                active_run,
                now=_utcnow(),
                reason_safe="Sync cancelled",
            )
            await db.commit()
        raise


async def _execute_run_sync(
    db: AsyncSession,
    *,
    row: MetaKBEventOutbox,
    connection: Connection,
    payload: dict[str, Any],
    lock_token: str,
    worker_id: str,
    now: datetime,
    run_ref: list[MetaKBSyncRun | None],
) -> dict[str, Any]:
    async with metakb_step(
        "handler.ensure_catalog",
        outbox_id=int(row.id),
        event_type=row.event_type,
        company_code=row.company_code,
        connection_id=int(row.connection_id),
    ):
        catalog = await ensure_catalog_for_connection(db, connection)
    if not int(catalog.is_active or 0):
        run = await create_run(
            db,
            run_key=build_run_key(
                company_code=row.company_code,
                connection_id=int(row.connection_id),
                requested_mode=MetaKBSyncMode.PROBE.value,
                generation=int(catalog.current_generation or 0),
                source=f"outbox:{row.id}:inactive",
            ),
            database_id=int(catalog.id),
            company_code=row.company_code,
            connection_id=int(row.connection_id),
            requested_mode=MetaKBSyncMode.PROBE.value,
            generation=int(catalog.current_generation or 0),
            worker_id=worker_id,
            lock_token=lock_token,
        )
        await mark_run_cancelled(
            db,
            run,
            finished_at=now,
            error_safe="Catalog inactive",
        )
        return {"action": "sync_skipped_inactive_catalog", "catalog_id": int(catalog.id)}

    if row.event_type == MetaKBEventType.CONNECTION_VISIBILITY_CHANGED.value:
        await mark_catalog_visibility_changed(db, catalog, connection)

    requested_mode = _requested_mode_for_event(
        row.event_type,
        payload,
        connection=connection,
        catalog=catalog,
    )
    sync_generation = await _resolve_sync_generation(
        db,
        event_type=row.event_type,
        payload=payload,
        catalog=catalog,
        requested_mode=requested_mode,
    )
    await db.commit()
    refreshed_catalog = await reload_catalog_row(db, int(catalog.id))
    if refreshed_catalog is not None:
        catalog = refreshed_catalog
    run_key = build_run_key(
        company_code=row.company_code,
        connection_id=int(row.connection_id),
        requested_mode=requested_mode,
        generation=sync_generation,
        source=f"outbox:{row.id}",
    )
    recovery_attempt: int | None = None
    if payload.get("prior_run_id") is not None:
        recovery_attempt = int(payload.get("prior_attempt") or 0)
    async with metakb_step(
        "handler.create_run",
        requested_mode=requested_mode,
        generation=sync_generation,
        catalog_id=int(catalog.id),
    ):
        run = await create_run(
            db,
            run_key=run_key,
            database_id=int(catalog.id),
            company_code=row.company_code,
            connection_id=int(row.connection_id),
            requested_mode=requested_mode,
            generation=sync_generation,
            worker_id=worker_id,
            lock_token=lock_token,
            attempt=recovery_attempt,
        )
    run_ref[0] = run
    await mark_run_running(
        db,
        run,
        current_phase=MetaKBSyncPhase.PROBE.value,
        worker_id=worker_id,
        lock_token=lock_token,
        now=now,
    )
    await db.commit()
    refreshed_run = await reload_run_row(db, run)
    if refreshed_run is not None:
        run = refreshed_run
        run_ref[0] = run
    await ensure_run_not_cancelled(
        db,
        run,
        now=now,
        reason_safe="Sync cancelled before probe",
    )

    async def commit_sync_work() -> None:
        nonlocal catalog, run
        await commit_session_with_lock_retry(db)
        next_catalog = await reload_catalog_row(db, int(catalog.id))
        if next_catalog is not None:
            catalog = next_catalog
        next_run = await reload_run_row(db, run)
        if next_run is not None:
            run = next_run
            run_ref[0] = run

    catalog_id = int(catalog.id)
    checkpoint = make_cooperative_checkpoint(
        db,
        run,
        reason_safe="Sync cancelled",
    )

    async def cooperative_heartbeat() -> None:
        if fence_lost.is_set():
            raise MetaKBSyncFenceLostError(
                "MetaKB sync Redis lease lost; stopping cooperative work"
            )
        await checkpoint()

    try:
        async with maintain_sync_lock(
            company_code=row.company_code,
            connection_id=int(row.connection_id),
            token=lock_token,
            lease_seconds=METAKB_LOCK_LEASE_SECONDS,
            heartbeat_seconds=METAKB_LOCK_HEARTBEAT_SECONDS,
            on_heartbeat=cooperative_heartbeat,
        ) as fence_lost:
            async with metakb_step(
                "handler.probe_connection",
                connection_id=int(connection.id),
            ):
                probe_ok, probe_error = await _probe_connection(connection)
            if not probe_ok:
                counters = {"probe_success": 0}
                await mark_metadata_sync_aborted(db, catalog)
                await db.commit()
                finished_at = _utcnow()
                await finish_run_in_new_session(
                    int(run.id),
                    status=MetaKBSyncRunStatus.FAILED.value,
                    finished_at=finished_at,
                    error_code="probe_failed",
                    error_safe=sanitize_error_message(probe_error or "probe failed"),
                    counters=counters,
                )
                raise RuntimeError(probe_error or "probe failed")

            if requested_mode == MetaKBSyncMode.PROBE.value:
                counters = {"probe_success": 1}
                await mark_run_finished(
                    db,
                    run,
                    status=MetaKBSyncRunStatus.SUCCEEDED.value,
                    finished_at=_utcnow(),
                    counters=counters,
                )
                row.database_id = int(catalog.id)
                return {"action": "probe_succeeded", "catalog_id": int(catalog.id)}

            await ensure_run_not_cancelled(
                db,
                run,
                now=_utcnow(),
                reason_safe="Sync cancelled after probe",
            )

            pool_info = connection_pool.pools.get(int(connection.id))
            if pool_info is None:
                await mark_metadata_sync_aborted(db, catalog)
                await db.commit()
                finished_at = _utcnow()
                await finish_run_in_new_session(
                    int(run.id),
                    status=MetaKBSyncRunStatus.FAILED.value,
                    finished_at=finished_at,
                    error_code="pool_missing",
                    error_safe="Warehouse pool unavailable after probe",
                    counters={"probe_success": 1},
                )
                raise RuntimeError("Warehouse pool unavailable after probe")

            refingerprint = should_opportunistic_refingerprint(
                requested_mode=requested_mode,
                event_type=row.event_type,
                payload=payload,
                catalog=catalog,
            )
            async with metakb_step(
                "handler.run_catalog_sync",
                requested_mode=requested_mode,
                generation=sync_generation,
                run_id=int(run.id),
            ):
                sync_result = await run_catalog_sync(
                    db,
                    connection=connection,
                    catalog=catalog,
                    run=run,
                    pool_info=pool_info,
                    generation=sync_generation,
                    requested_mode=requested_mode,
                    refingerprint=refingerprint,
                    on_heartbeat=cooperative_heartbeat,
                    on_work_commit=commit_sync_work,
                )
            counters = {"probe_success": 1, **(sync_result.counters or {})}
            if sync_result.succeeded:
                catalog_id = int(catalog.id)
                catalog_generation = int(catalog.current_generation or 0)
                if getattr(sync_result, "field_values_ran", False) and not sync_result.analyze_ran:
                    action = "field_values_sync_succeeded"
                elif getattr(sync_result, "sensitivity_ran", False):
                    action = "full_sync_succeeded"
                elif sync_result.analyze_ran:
                    action = "catalog_sync_succeeded"
                else:
                    action = "metadata_succeeded"
                await mark_run_finished(
                    db,
                    run,
                    status=MetaKBSyncRunStatus.SUCCEEDED.value,
                    finished_at=_utcnow(),
                    counters=counters,
                )
                row.database_id = catalog_id
                return {
                    "action": action,
                    "catalog_id": catalog_id,
                    "generation": catalog_generation,
                }

            status = (
                MetaKBSyncRunStatus.PARTIAL.value
                if sync_result.partial
                else MetaKBSyncRunStatus.FAILED.value
            )
            finished_at = _utcnow()
            await finish_run_in_new_session(
                int(run.id),
                status=status,
                finished_at=finished_at,
                error_code=sync_result.error_code,
                error_safe=sync_result.error_safe,
                counters=counters,
            )
            if sync_result.field_values_ran and not sync_result.analyze_ran:
                phase_label = "field_values"
            elif sync_result.analyze_ran:
                phase_label = "analyze"
            else:
                phase_label = "metadata"
            raise RuntimeError(sync_result.error_safe or f"{phase_label} sync failed")
    except (MetaKBSyncCancelledError, MetaKBSyncFenceLostError):
        await db.rollback()
        await _abort_catalog_if_initial_sync_incomplete(db, catalog_id)
        raise


async def _process_outbox_row(db: AsyncSession, row: MetaKBEventOutbox) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    try:
        payload = json.loads(row.payload_json or "{}")
    except json.JSONDecodeError:
        payload = {}

    connection = await _load_connection(
        db,
        company_code=row.company_code,
        connection_id=int(row.connection_id),
    )

    if row.event_type == MetaKBEventType.CONNECTION_DELETED.value:
        return await _handle_deleted(db, connection, row=row)

    if connection is None or not is_metakb_supported_connection(connection):
        return {"action": "skipped_unsupported_or_missing"}

    if row.event_type == MetaKBEventType.CONNECTION_SCHEDULE_CHANGED.value:
        return await _handle_schedule_changed(db, connection, payload)

    if row.event_type == MetaKBEventType.CONNECTION_PAUSED.value:
        return await _handle_paused(db, connection, row=row)

    existing_catalog = await get_catalog_by_connection(
        db,
        company_code=row.company_code,
        connection_id=int(row.connection_id),
    )
    if (
        existing_catalog is not None
        and row.event_type == MetaKBEventType.CONNECTION_CREATED.value
    ):
        active_run = await get_active_run_for_catalog(db, int(existing_catalog.id))
        if active_run is not None:
            return {
                "action": "skipped_duplicate_connection_created",
                "catalog_id": int(existing_catalog.id),
                "active_run_id": int(active_run.id),
            }

    if row.event_type == MetaKBEventType.CONNECTION_RECONNECTED.value:
        skip, skip_reason = await should_skip_connection_reconnected_sync(
            db,
            row=row,
            connection=connection,
            catalog=existing_catalog,
        )
        if skip:
            return {
                "action": "skipped_redundant_connection_reconnected",
                "reason": skip_reason,
                "catalog_id": int(existing_catalog.id) if existing_catalog else None,
            }

    async with metakb_step(
        "handler.acquire_lock",
        company_code=row.company_code,
        connection_id=int(row.connection_id),
    ):
        lock_token = await acquire_sync_lock(
            company_code=row.company_code,
            connection_id=int(row.connection_id),
            lease_seconds=METAKB_LOCK_LEASE_SECONDS,
        )
    worker_id = _worker_id()
    now = _utcnow()
    try:
        return await _run_sync(
            db,
            row=row,
            connection=connection,
            payload=payload,
            lock_token=lock_token,
            worker_id=worker_id,
            now=now,
        )
    finally:
        await release_sync_lock(
            company_code=row.company_code,
            connection_id=int(row.connection_id),
            token=lock_token,
        )


def _retry_delay_for_error(exc: Exception, attempts: int) -> datetime | None:
    if attempts >= 5:
        return None
    if isinstance(exc, MetaKBLockUnavailableError):
        return _utcnow() + timedelta(minutes=min(attempts * 5, 30))
    if isinstance(exc, MetaKBLockContentionError):
        return _utcnow() + timedelta(minutes=min(attempts * 2, 15))
    return _utcnow() + timedelta(minutes=min(attempts * 2, 30))


async def run_metakb_outbox_event(outbox_id: int) -> dict[str, Any]:
    now = _utcnow()

    async with db_manager.SessionLocal() as db:
        row = await db.get(MetaKBEventOutbox, outbox_id)
        if row is None:
            return {"status": "missing", "outbox_id": outbox_id}

        if not METAKB_ENABLED:
            await mark_outbox_processed(db, row, processed_at=now)
            await db.commit()
            return {
                "status": "skipped_disabled",
                "outbox_id": outbox_id,
                "action": "metakb_disabled",
            }

        await ensure_background_task_runtime()

        trace_id = f"outbox:{outbox_id}"
        try:
            async with metakb_run_trace(
                trace_id,
                outbox_id=outbox_id,
                event_type=row.event_type,
                company_code=row.company_code,
                connection_id=int(row.connection_id),
            ):
                async with metakb_step("handler.process_outbox_row"):
                    result = await _process_outbox_row(db, row)
                await mark_outbox_processed(db, row, processed_at=now)
                await db.commit()
            return {"status": "processed", "outbox_id": outbox_id, **result}
        except MetaKBSyncCancelledError as exc:
            await mark_outbox_processed(db, row, processed_at=now)
            await db.commit()
            return {
                "status": "processed",
                "outbox_id": outbox_id,
                "action": "sync_cancelled",
                "message": sanitize_error_message(str(exc)),
            }
        except asyncio.CancelledError:
            await db.rollback()
            raise
        except (
            MetaKBLockContentionError,
            MetaKBLockUnavailableError,
            MetaKBSyncFenceLostError,
        ) as exc:
            await db.rollback()
            async with db_manager.SessionLocal() as retry_db:
                row = await retry_db.get(MetaKBEventOutbox, outbox_id)
                if row is None:
                    return {"status": "missing", "outbox_id": outbox_id}
                safe = sanitize_error_message(str(exc))
                attempts = int(row.attempts or 0)
                retry_at = _retry_delay_for_error(exc, attempts)
                await mark_outbox_failed(
                    retry_db,
                    row,
                    error_safe=safe,
                    next_attempt_at=retry_at,
                )
                await retry_db.commit()
            logger.warning(
                "MetaKB outbox lock failure outbox_id=%s attempts=%s code=%s error=%s",
                outbox_id,
                attempts,
                getattr(exc, "code", "lock_error"),
                safe,
            )
            return {
                "status": "failed",
                "outbox_id": outbox_id,
                "error": safe,
                "error_code": getattr(exc, "code", "lock_error"),
            }
        except Exception as exc:
            await db.rollback()
            async with db_manager.SessionLocal() as retry_db:
                row = await retry_db.get(MetaKBEventOutbox, outbox_id)
                if row is None:
                    return {"status": "missing", "outbox_id": outbox_id}
                safe = sanitize_error_message(str(exc))
                attempts = int(row.attempts or 0)
                retry_at = _retry_delay_for_error(exc, attempts)
                await mark_outbox_failed(
                    retry_db,
                    row,
                    error_safe=safe,
                    next_attempt_at=retry_at,
                )
                await retry_db.commit()
            logger.warning(
                "MetaKB outbox processing failed outbox_id=%s attempts=%s error=%s",
                outbox_id,
                attempts,
                safe,
            )
            return {"status": "failed", "outbox_id": outbox_id, "error": safe}
