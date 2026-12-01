"""Cooperative MetaKB sync cancellation helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Coroutine

from sqlalchemy.ext.asyncio import AsyncSession

from metakb.constants import MetaKBSyncRunStatus
from metakb.errors import MetaKBSyncCancelledError
from metakb.orm_utils import sync_in_memory_orm_attrs
from metakb.storage.outbox_repository import cancel_pending_outbox_for_connection
from metakb.storage.run_heartbeat import touch_run_heartbeat_isolated
from metakb.storage.run_repository import (
    list_active_runs_for_catalog,
    list_active_runs_for_connection,
    mark_run_cancelled,
    reload_run_row,
    request_cancel_active_run,
)
from models import MetaKBSyncRun

CheckpointCallback = Callable[[], Coroutine[Any, Any, None]]


_TERMINAL_RUN_STATUSES = frozenset(
    {
        MetaKBSyncRunStatus.SUCCEEDED.value,
        MetaKBSyncRunStatus.PARTIAL.value,
        MetaKBSyncRunStatus.FAILED.value,
        MetaKBSyncRunStatus.CANCELLED.value,
    }
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _mirror_run_state(
    db: AsyncSession | None,
    run: MetaKBSyncRun,
    fresh: MetaKBSyncRun,
) -> None:
    if fresh is run:
        return
    sync_in_memory_orm_attrs(
        db,
        run,
        status=fresh.status,
        finished_at=fresh.finished_at,
        error_code=fresh.error_code,
        error_safe=fresh.error_safe,
        heartbeat_at=fresh.heartbeat_at,
    )


def make_cooperative_checkpoint(
    _sync_db: AsyncSession,
    run: MetaKBSyncRun,
    *,
    reason_safe: str = "Sync cancelled",
) -> CheckpointCallback:
    """Return a heartbeat callback that also cooperatively finalizes cancellation.

    Heartbeat and cancellation checks use a dedicated short-lived session so
    background lock renewals do not race the long-lived sync session.
    """
    from metakb.orm_utils import stable_orm_pk

    run_id = stable_orm_pk(run)

    async def checkpoint() -> None:
        from config.database import db_manager

        now = _utcnow()
        await touch_run_heartbeat_isolated(run_id)
        sync_in_memory_orm_attrs(_sync_db, run, heartbeat_at=now)

        if db_manager.SessionLocal is None:
            await db_manager.initialize_connection()
        async with db_manager.SessionLocal() as hb_db:
            fresh = await reload_run_row(hb_db, run)
            if fresh is None:
                return
            try:
                await ensure_run_not_cancelled(
                    hb_db,
                    fresh,
                    now=now,
                    reason_safe=reason_safe,
                )
            except MetaKBSyncCancelledError:
                await hb_db.commit()
                raise
            await hb_db.commit()

    return checkpoint


async def _refresh_run_state(db: AsyncSession, run: MetaKBSyncRun) -> None:
    fresh = await reload_run_row(db, run)
    if fresh is None or fresh is run:
        return
    _mirror_run_state(db, run, fresh)


async def ensure_run_not_cancelled(
    db: AsyncSession,
    run: MetaKBSyncRun,
    *,
    now: datetime,
    reason_safe: str = "Sync cancelled",
) -> None:
    """Raise when a durable run has cooperative cancellation requested."""
    fresh = await reload_run_row(db, run)
    if fresh is None:
        return
    if fresh is not run:
        _mirror_run_state(db, run, fresh)

    status = getattr(fresh, "status", None)
    if status == MetaKBSyncRunStatus.CANCELLED.value:
        raise MetaKBSyncCancelledError(reason_safe)
    if status == MetaKBSyncRunStatus.FAILED.value:
        raise MetaKBSyncCancelledError(
            run.error_safe or reason_safe,
        )
    if status != MetaKBSyncRunStatus.CANCEL_REQUESTED.value:
        return
    await mark_run_cancelled(
        db,
        fresh,
        finished_at=now,
        error_code="cancelled",
        error_safe=reason_safe,
    )
    _mirror_run_state(db, run, fresh)
    raise MetaKBSyncCancelledError(reason_safe)


async def cancel_connection_metakb_work(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    catalog_id: int | None = None,
    exclude_outbox_id: int | None = None,
    reason_safe: str,
    now: datetime,
) -> dict[str, int]:
    """Cancel pending outbox rows and active sync runs for one connection."""
    cancelled_outbox = await cancel_pending_outbox_for_connection(
        db,
        company_code=company_code,
        connection_id=connection_id,
        exclude_outbox_id=exclude_outbox_id,
        reason_safe=reason_safe,
        now=now,
    )

    cancelled_runs = 0
    requested_runs = 0
    if catalog_id is not None:
        active_runs = await list_active_runs_for_catalog(db, int(catalog_id))
    else:
        active_runs = await list_active_runs_for_connection(
            db,
            company_code=company_code,
            connection_id=connection_id,
        )

    for run in active_runs:
        updated = await request_cancel_active_run(
            db,
            run,
            now=now,
            reason_safe=reason_safe,
        )
        if updated.status == MetaKBSyncRunStatus.CANCELLED.value:
            cancelled_runs += 1
        elif updated.status == MetaKBSyncRunStatus.CANCEL_REQUESTED.value:
            requested_runs += 1

    return {
        "cancelled_outbox": cancelled_outbox,
        "cancelled_runs": cancelled_runs,
        "cancel_requested_runs": requested_runs,
    }


async def finalize_cancelled_run_if_needed(
    db: AsyncSession,
    run: MetaKBSyncRun,
    *,
    now: datetime,
    reason_safe: str = "Sync cancelled",
) -> MetaKBSyncRun:
    """Finalize ``cancel_requested`` runs without forcing cancellation on active work."""
    await _refresh_run_state(db, run)
    status = getattr(run, "status", None)
    if status in _TERMINAL_RUN_STATUSES:
        return run
    if status != MetaKBSyncRunStatus.CANCEL_REQUESTED.value:
        return run
    return await mark_run_cancelled(
        db,
        run,
        finished_at=now,
        error_code="cancelled",
        error_safe=reason_safe,
    )
