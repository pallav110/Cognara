"""Claim due MetaKB catalog runs and enqueue scheduled sync work."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from config.database import db_manager, rollback_db_session
from metakb.constants import MetaKBEventType, MetaKBSyncMode
from metakb.scheduler.cron import advance_field_values_due_at, advance_metadata_due_at
from metakb.settings import METAKB_DUE_RUN_BATCH_SIZE
from metakb.storage.catalog_repository import (
    list_due_field_values_catalogs,
    list_due_metadata_catalogs,
    set_catalog_schedule_timestamps,
)
from metakb.storage.outbox_repository import enqueue_event

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def claim_due_metadata_runs(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    limit: int | None = None,
) -> dict[str, int]:
    """Claim catalogs due for scheduled metadata sync and enqueue outbox work."""
    now = now or _utcnow()
    batch_size = max(1, int(limit or METAKB_DUE_RUN_BATCH_SIZE))
    due_catalogs = await list_due_metadata_catalogs(db, now=now, limit=batch_size)

    claimed = 0
    enqueued = 0
    for catalog, _connection in due_catalogs:
        due_at = catalog.next_metadata_sync_at or now
        mutation_token = f"scheduled_metadata:{int(catalog.id)}:{due_at.isoformat()}"
        row = await enqueue_event(
            db,
            event_type=MetaKBEventType.SCHEDULED_SYNC.value,
            company_code=str(catalog.company_code),
            connection_id=int(catalog.connection_id),
            mutation_token=mutation_token,
            payload={
                "requested_mode": MetaKBSyncMode.METADATA_ANALYZE.value,
                "sync_trigger": "scheduled_metadata",
            },
            database_id=int(catalog.id),
        )
        if row is None:
            continue
        await set_catalog_schedule_timestamps(
            db,
            int(catalog.id),
            next_metadata_sync_at=advance_metadata_due_at(catalog, now=now),
        )
        claimed += 1
        enqueued += 1

    if claimed:
        logger.info(
            "MetaKB claimed due metadata runs claimed=%s enqueued=%s batch_size=%s",
            claimed,
            enqueued,
            batch_size,
        )
    return {"claimed": claimed, "enqueued": enqueued}


async def claim_due_field_values_runs(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    limit: int | None = None,
) -> dict[str, int]:
    """Claim catalogs due for scheduled FieldValues refresh and enqueue outbox work."""
    now = now or _utcnow()
    batch_size = max(1, int(limit or METAKB_DUE_RUN_BATCH_SIZE))
    due_catalogs = await list_due_field_values_catalogs(db, now=now, limit=batch_size)

    claimed = 0
    enqueued = 0
    for catalog, _connection in due_catalogs:
        due_at = catalog.next_field_values_sync_at or now
        mutation_token = f"scheduled_field_values:{int(catalog.id)}:{due_at.isoformat()}"
        row = await enqueue_event(
            db,
            event_type=MetaKBEventType.SCHEDULED_SYNC.value,
            company_code=str(catalog.company_code),
            connection_id=int(catalog.connection_id),
            mutation_token=mutation_token,
            payload={
                "requested_mode": MetaKBSyncMode.FIELD_VALUES.value,
                "sync_trigger": "scheduled_field_values",
            },
            database_id=int(catalog.id),
        )
        if row is None:
            continue
        await set_catalog_schedule_timestamps(
            db,
            int(catalog.id),
            next_field_values_sync_at=advance_field_values_due_at(catalog, now=now),
        )
        claimed += 1
        enqueued += 1

    if claimed:
        logger.info(
            "MetaKB claimed due FieldValues runs claimed=%s enqueued=%s batch_size=%s",
            claimed,
            enqueued,
            batch_size,
        )
    return {"claimed": claimed, "enqueued": enqueued}


async def claim_due_runs(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    limit: int | None = None,
) -> dict[str, int]:
    """Claim catalogs due for scheduled metadata and FieldValues sync work."""
    metadata_result = await claim_due_metadata_runs(db, now=now, limit=limit)
    field_values_result = await claim_due_field_values_runs(db, now=now, limit=limit)
    return {
        "metadata_claimed": metadata_result["claimed"],
        "metadata_enqueued": metadata_result["enqueued"],
        "field_values_claimed": field_values_result["claimed"],
        "field_values_enqueued": field_values_result["enqueued"],
        "claimed": metadata_result["claimed"] + field_values_result["claimed"],
        "enqueued": metadata_result["enqueued"] + field_values_result["enqueued"],
    }


async def claim_due_metadata_runs_standalone() -> dict[str, int]:
    """Entry point for scheduler/Celery workers (metadata only)."""
    async with db_manager.SessionLocal() as db:
        try:
            result = await claim_due_metadata_runs(db)
            await db.commit()
            return result
        except Exception:
            await rollback_db_session(db)
            raise


async def claim_due_runs_standalone() -> dict[str, int]:
    """Entry point for scheduler/Celery workers (metadata + FieldValues)."""
    async with db_manager.SessionLocal() as db:
        try:
            result = await claim_due_runs(db)
            await db.commit()
            return result
        except Exception:
            await rollback_db_session(db)
            raise
