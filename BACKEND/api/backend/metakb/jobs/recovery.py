"""Recover stale MetaKB sync runs."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from config.database import db_manager
from metakb.constants import MetaKBEventType, MetaKBSyncRunStatus
from metakb.settings import METAKB_DUE_RUN_BATCH_SIZE, METAKB_RUN_RECOVERY_SECONDS
from metakb.storage.outbox_repository import enqueue_event
from metakb.storage.reconciliation_repository import mark_metadata_sync_aborted
from metakb.storage.run_repository import (
    list_recoverable_runs,
    list_stale_cancel_requested_runs,
    mark_run_cancel_requested,
    mark_run_cancelled,
    mark_run_finished,
)
from models import MetaKBDatabase

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _enqueue_run_recovery(db, run) -> None:
    next_attempt = int(run.attempt or 0) + 1
    await enqueue_event(
        db,
        event_type=MetaKBEventType.RUN_RECOVERY.value,
        company_code=run.company_code,
        connection_id=int(run.connection_id),
        mutation_token=f"recovery:{run.id}:{next_attempt}",
        database_id=int(run.database_id),
        payload={
            "requested_mode": run.requested_mode,
            "generation": int(run.generation or 0),
            "prior_run_id": int(run.id),
            "prior_attempt": int(run.attempt or 0),
        },
    )


async def recover_stale_metakb_runs() -> dict:
    now = _utcnow()
    stale_before = now - timedelta(seconds=METAKB_RUN_RECOVERY_SECONDS)
    cancel_requested = 0
    requeued = 0
    cancelled_user = 0

    async with db_manager.SessionLocal() as db:
        stale_runs = await list_recoverable_runs(
            db,
            stale_before=stale_before,
            limit=METAKB_DUE_RUN_BATCH_SIZE,
        )
        for run in stale_runs:
            await mark_run_cancel_requested(
                db,
                run,
                now=now,
                reason_safe="Run heartbeat expired; marked for recovery",
                error_code="stale_run",
            )
            cancel_requested += 1

        cancel_runs = await list_stale_cancel_requested_runs(
            db,
            stale_before=stale_before,
            limit=METAKB_DUE_RUN_BATCH_SIZE,
        )
        for run in cancel_runs:
            if run.error_code == "stale_run":
                catalog = await db.get(MetaKBDatabase, int(run.database_id))
                if catalog is not None:
                    await mark_metadata_sync_aborted(db, catalog)
                await mark_run_finished(
                    db,
                    run,
                    status=MetaKBSyncRunStatus.FAILED.value,
                    finished_at=now,
                    error_code="stale_run",
                    error_safe=run.error_safe
                    or "Run heartbeat expired; marked failed for recovery",
                    force=True,
                )
                await _enqueue_run_recovery(db, run)
                requeued += 1
            else:
                await mark_run_cancelled(
                    db,
                    run,
                    finished_at=now,
                    error_code="cancelled",
                    error_safe=run.error_safe or "Sync cancelled",
                )
                cancelled_user += 1

        if cancel_requested or requeued or cancelled_user:
            await db.commit()

    if cancel_requested or requeued or cancelled_user:
        logger.info(
            "MetaKB recovery sweep cancel_requested=%s requeued=%s cancelled_user=%s",
            cancel_requested,
            requeued,
            cancelled_user,
        )
    return {
        "cancel_requested": cancel_requested,
        "requeued": requeued,
        "cancelled_user": cancelled_user,
    }
