"""MetaKB sync run repository."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from config.database import db_manager
from metakb.constants import MetaKBSyncRunStatus
from metakb.errors import MetaKBLockContentionError
from metakb.orm_utils import stable_orm_pk
from metakb.storage.platform_db_lock import (
    flush_session_with_lock_retry,
    is_platform_db_lock_contention,
)
from models import MetaKBSyncRun


def build_run_key(
    *,
    company_code: str,
    connection_id: int,
    requested_mode: str,
    generation: int,
    source: str,
) -> str:
    return f"{company_code}:{connection_id}:{requested_mode}:{generation}:{source}"


async def get_run_by_key(db: AsyncSession, run_key: str) -> Optional[MetaKBSyncRun]:
    result = await db.execute(
        select(MetaKBSyncRun).where(MetaKBSyncRun.run_key == run_key)
    )
    return result.scalar_one_or_none()


async def create_run(
    db: AsyncSession,
    *,
    run_key: str,
    database_id: int,
    company_code: str,
    connection_id: int,
    requested_mode: str,
    generation: int,
    worker_id: str | None = None,
    lock_token: str | None = None,
    attempt: int | None = None,
) -> MetaKBSyncRun:
    existing = await get_run_by_key(db, run_key)
    if existing is not None:
        return existing

    run = MetaKBSyncRun(
        run_key=run_key,
        database_id=database_id,
        company_code=company_code,
        connection_id=connection_id,
        requested_mode=requested_mode,
        generation=generation,
        status=MetaKBSyncRunStatus.PENDING.value,
        attempt=int(attempt if attempt is not None else 0),
        worker_id=worker_id,
        lock_token=lock_token,
    )
    db.add(run)
    try:
        await flush_session_with_lock_retry(db)
    except Exception as exc:
        if is_platform_db_lock_contention(exc):
            await db.rollback()
            raise MetaKBLockContentionError(
                "MetaKB sync run insert blocked by platform DB lock contention"
            ) from exc
        raise
    return run


async def mark_run_running(
    db: AsyncSession,
    run: MetaKBSyncRun,
    *,
    current_phase: str,
    worker_id: str,
    lock_token: str,
    now: datetime,
) -> MetaKBSyncRun:
    run.status = MetaKBSyncRunStatus.RUNNING.value
    run.current_phase = current_phase
    run.worker_id = worker_id
    run.lock_token = lock_token
    run.attempt = int(run.attempt or 0) + 1
    run.started_at = run.started_at or now
    run.heartbeat_at = now
    return run


_NON_FINISHABLE_STATUSES = frozenset(
    {
        MetaKBSyncRunStatus.CANCEL_REQUESTED.value,
        MetaKBSyncRunStatus.CANCELLED.value,
    }
)

_ACTIVE_RUN_STATUSES = frozenset(
    {
        MetaKBSyncRunStatus.PENDING.value,
        MetaKBSyncRunStatus.CLAIMED.value,
        MetaKBSyncRunStatus.RUNNING.value,
        MetaKBSyncRunStatus.CANCEL_REQUESTED.value,
    }
)


async def finish_run_in_new_session(
    run_id: int,
    *,
    status: str,
    finished_at: datetime,
    error_code: str | None = None,
    error_safe: str | None = None,
    counters: dict[str, Any] | None = None,
) -> None:
    """Persist terminal run state in a committed transaction (survives handler rollback)."""
    from config.database import db_manager

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()
    async with db_manager.SessionLocal() as db:
        run = await db.get(MetaKBSyncRun, int(run_id))
        if run is None:
            return
        await mark_run_finished(
            db,
            run,
            status=status,
            finished_at=finished_at,
            error_code=error_code,
            error_safe=error_safe,
            counters=counters,
        )
        await db.commit()


async def reload_run_row(
    db: AsyncSession,
    run: MetaKBSyncRun,
) -> MetaKBSyncRun | None:
    """Re-load a run row without ``db.refresh`` (safe after long Celery worker phases)."""
    if not hasattr(run, "__mapper__"):
        return run
    from metakb.orm_utils import stable_orm_pk

    run_id = stable_orm_pk(run)
    result = await db.execute(
        select(MetaKBSyncRun).where(MetaKBSyncRun.id == run_id)
    )
    return result.scalar_one_or_none()


async def mark_run_finished(
    db: AsyncSession,
    run: MetaKBSyncRun,
    *,
    status: str,
    finished_at: datetime,
    error_code: str | None = None,
    error_safe: str | None = None,
    counters: dict[str, Any] | None = None,
    force: bool = False,
) -> MetaKBSyncRun:
    current = await reload_run_row(db, run)
    if current is None:
        return run
    if not force and current.status in _NON_FINISHABLE_STATUSES:
        return current
    current.status = status
    current.finished_at = finished_at
    current.error_code = error_code
    current.error_safe = error_safe
    if counters is not None:
        current.counters_json = json.dumps(counters, sort_keys=True)
    return current


async def persist_run_failure_if_still_active(
    run: MetaKBSyncRun,
    *,
    finished_at: datetime,
    error_safe: str,
    error_code: str | None = None,
    counters: dict[str, Any] | None = None,
) -> None:
    """Commit terminal run state in a fresh session after handler rollback."""
    run_id = stable_orm_pk(run)
    async with db_manager.SessionLocal() as db:
        row = await db.get(MetaKBSyncRun, run_id)
        if row is None:
            return
        if row.status not in _ACTIVE_RUN_STATUSES:
            return
        await mark_run_finished(
            db,
            row,
            status=MetaKBSyncRunStatus.FAILED.value,
            finished_at=finished_at,
            error_code=error_code,
            error_safe=error_safe,
            counters=counters,
        )
        await db.commit()


async def mark_run_cancel_requested(
    db: AsyncSession,
    run: MetaKBSyncRun,
    *,
    now: datetime,
    reason_safe: str | None = None,
    error_code: str = "cancel_requested",
) -> MetaKBSyncRun:
    if run.status in {
        MetaKBSyncRunStatus.SUCCEEDED.value,
        MetaKBSyncRunStatus.PARTIAL.value,
        MetaKBSyncRunStatus.FAILED.value,
        MetaKBSyncRunStatus.CANCELLED.value,
    }:
        return run
    run.status = MetaKBSyncRunStatus.CANCEL_REQUESTED.value
    run.heartbeat_at = now
    if reason_safe:
        run.error_code = error_code
        run.error_safe = reason_safe[:512]
    return run


async def mark_run_cancelled(
    db: AsyncSession,
    run: MetaKBSyncRun,
    *,
    finished_at: datetime,
    error_code: str = "cancelled",
    error_safe: str = "Sync cancelled",
) -> MetaKBSyncRun:
    current = await reload_run_row(db, run)
    target = current if current is not None else run
    target.status = MetaKBSyncRunStatus.CANCELLED.value
    target.finished_at = finished_at
    target.error_code = error_code
    target.error_safe = error_safe[:512]
    if target is not run:
        from metakb.orm_utils import sync_in_memory_orm_attrs

        sync_in_memory_orm_attrs(
            db,
            run,
            status=target.status,
            finished_at=target.finished_at,
            error_code=target.error_code,
            error_safe=target.error_safe,
        )
    return target


async def request_cancel_active_run(
    db: AsyncSession,
    run: MetaKBSyncRun,
    *,
    now: datetime,
    reason_safe: str,
    error_code: str = "cancel_requested",
) -> MetaKBSyncRun:
    """Cancel immediately or request cooperative cancellation for running work."""
    if run.status in {
        MetaKBSyncRunStatus.SUCCEEDED.value,
        MetaKBSyncRunStatus.PARTIAL.value,
        MetaKBSyncRunStatus.FAILED.value,
        MetaKBSyncRunStatus.CANCELLED.value,
    }:
        return run
    if run.status in {
        MetaKBSyncRunStatus.PENDING.value,
        MetaKBSyncRunStatus.CLAIMED.value,
    }:
        return await mark_run_cancelled(
            db,
            run,
            finished_at=now,
            error_safe=reason_safe,
        )
    return await mark_run_cancel_requested(
        db,
        run,
        now=now,
        reason_safe=reason_safe,
        error_code=error_code,
    )


async def touch_run_heartbeat(
    db: AsyncSession,
    run_id: int,
    *,
    heartbeat_at: datetime,
) -> None:
    await db.execute(
        update(MetaKBSyncRun)
        .where(MetaKBSyncRun.id == run_id)
        .values(heartbeat_at=heartbeat_at)
    )


async def touch_run_phase(
    db: AsyncSession,
    run: Any,
    phase: str,
) -> None:
    """Persist ``current_phase`` in a short-lived session without locking the sync session."""
    from metakb.orm_utils import sync_in_memory_orm_attrs

    run_id = stable_orm_pk(run)
    session_factory = getattr(db_manager, "SessionLocal", None)

    async def _persist_phase(session: AsyncSession) -> None:
        await session.execute(
            update(MetaKBSyncRun)
            .where(MetaKBSyncRun.id == run_id)
            .values(current_phase=phase)
        )

    if callable(session_factory):
        async with session_factory() as phase_db:
            await _persist_phase(phase_db)
            await phase_db.commit()

    sync_in_memory_orm_attrs(db, run, current_phase=phase)


async def get_latest_run_for_catalog(
    db: AsyncSession,
    database_id: int,
) -> Optional[MetaKBSyncRun]:
    result = await db.execute(
        select(MetaKBSyncRun)
        .where(MetaKBSyncRun.database_id == database_id)
        .order_by(MetaKBSyncRun.created_at.desc(), MetaKBSyncRun.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_active_run_for_catalog(
    db: AsyncSession,
    database_id: int,
) -> Optional[MetaKBSyncRun]:
    runs = await list_active_runs_for_catalog(db, database_id, limit=1)
    return runs[0] if runs else None


async def list_active_runs_for_catalog(
    db: AsyncSession,
    database_id: int,
    *,
    limit: int | None = None,
) -> list[MetaKBSyncRun]:
    active_statuses = (
        MetaKBSyncRunStatus.PENDING.value,
        MetaKBSyncRunStatus.CLAIMED.value,
        MetaKBSyncRunStatus.RUNNING.value,
        MetaKBSyncRunStatus.CANCEL_REQUESTED.value,
    )
    stmt = (
        select(MetaKBSyncRun)
        .where(
            MetaKBSyncRun.database_id == database_id,
            MetaKBSyncRun.status.in_(active_statuses),
        )
        .order_by(MetaKBSyncRun.created_at.desc(), MetaKBSyncRun.id.desc())
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def list_active_runs_for_connection(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    limit: int | None = None,
) -> list[MetaKBSyncRun]:
    active_statuses = (
        MetaKBSyncRunStatus.PENDING.value,
        MetaKBSyncRunStatus.CLAIMED.value,
        MetaKBSyncRunStatus.RUNNING.value,
        MetaKBSyncRunStatus.CANCEL_REQUESTED.value,
    )
    stmt = (
        select(MetaKBSyncRun)
        .where(
            MetaKBSyncRun.company_code == company_code,
            MetaKBSyncRun.connection_id == connection_id,
            MetaKBSyncRun.status.in_(active_statuses),
        )
        .order_by(MetaKBSyncRun.created_at.desc(), MetaKBSyncRun.id.desc())
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def list_recoverable_runs(
    db: AsyncSession,
    *,
    stale_before: datetime,
    limit: int,
) -> list[MetaKBSyncRun]:
    result = await db.execute(
        select(MetaKBSyncRun)
        .where(
            MetaKBSyncRun.status.in_(
                [
                    MetaKBSyncRunStatus.RUNNING.value,
                    MetaKBSyncRunStatus.CLAIMED.value,
                ]
            ),
            MetaKBSyncRun.heartbeat_at.is_not(None),
            MetaKBSyncRun.heartbeat_at < stale_before,
        )
        .order_by(MetaKBSyncRun.heartbeat_at.asc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def list_stale_cancel_requested_runs(
    db: AsyncSession,
    *,
    stale_before: datetime,
    limit: int,
) -> list[MetaKBSyncRun]:
    result = await db.execute(
        select(MetaKBSyncRun)
        .where(
            MetaKBSyncRun.status == MetaKBSyncRunStatus.CANCEL_REQUESTED.value,
            MetaKBSyncRun.heartbeat_at.is_not(None),
            MetaKBSyncRun.heartbeat_at < stale_before,
        )
        .order_by(MetaKBSyncRun.heartbeat_at.asc())
        .limit(limit)
    )
    return list(result.scalars().all())
