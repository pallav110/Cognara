"""Drain MetaKB lifecycle outbox and dispatch sync work."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from config.database import db_manager, rollback_db_session
from metakb.jobs.dispatcher import dispatch_metakb_run_sync
from metakb.observability.step_logger import metakb_run_trace, metakb_step
from metakb.settings import METAKB_EVENT_BATCH_SIZE
from metakb.storage.outbox_repository import claim_outbox_batch

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def drain_metakb_events(
    *,
    batch_size: int | None = None,
    max_batches: int = 10,
    worker_id: str | None = None,
) -> dict[str, Any]:
    """Claim outbox rows and dispatch per-event sync tasks."""
    limit = batch_size or METAKB_EVENT_BATCH_SIZE
    wid = worker_id or f"metakb-drain:{uuid.uuid4().hex[:12]}"
    claimed_total = 0
    dispatched = 0

    async with metakb_run_trace(f"drain:{wid}", worker_id=wid):
        for _ in range(max_batches):
            async with metakb_step(
                "outbox.claim_batch",
                worker_id=wid,
                batch_limit=limit,
            ):
                async with db_manager.SessionLocal() as db:
                    try:
                        rows = await claim_outbox_batch(
                            db,
                            limit=limit,
                            worker_id=wid,
                            now=_utcnow(),
                        )
                        await db.commit()
                    except Exception:
                        await rollback_db_session(db)
                        raise
                    if not rows:
                        break

                    claimed_total += len(rows)
                    for row in rows:
                        async with metakb_step(
                            "outbox.dispatch_event",
                            outbox_id=int(row.id),
                            event_type=row.event_type,
                            company_code=row.company_code,
                            connection_id=int(row.connection_id),
                        ):
                            result = await dispatch_metakb_run_sync(outbox_id=int(row.id))
                        if result.get("status") != "noop":
                            dispatched += 1

    result = {
        "claimed": claimed_total,
        "dispatched": dispatched,
        "worker_id": wid,
    }
    from metakb.observability.step_logger import log_metakb_event

    await log_metakb_event(
        "outbox_drain_complete",
        step="outbox.drain_complete",
        **result,
    )
    return result
