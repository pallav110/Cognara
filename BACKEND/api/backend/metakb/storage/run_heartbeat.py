"""Isolated run heartbeat writes (avoid coupling to long catalog transactions)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from metakb.storage.platform_db_lock import is_platform_db_lock_contention
from metakb.storage.run_repository import touch_run_heartbeat

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def touch_run_heartbeat_isolated(run_id: int) -> bool:
    """Update ``heartbeat_at`` in a short committed transaction.

    Returns False when the row is temporarily locked (1205/1213); sync continues.
    """
    from config.database import db_manager

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    now = _utcnow()
    try:
        async with db_manager.SessionLocal() as db:
            await touch_run_heartbeat(db, run_id, heartbeat_at=now)
            await db.commit()
        return True
    except Exception as exc:
        if is_platform_db_lock_contention(exc):
            logger.warning(
                "MetaKB heartbeat skipped due to platform DB lock contention run_id=%s",
                run_id,
            )
            return False
        raise
