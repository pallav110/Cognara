"""Eager MetaKB outbox drain after connection lifecycle writes."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import BackgroundTasks

from metakb.settings import METAKB_ENABLED
from metakb.storage.identity import is_metakb_supported_engine

logger = logging.getLogger(__name__)


async def run_metakb_outbox_drain_once(*, batch_size: int = 20) -> dict[str, Any]:
    """Claim pending lifecycle outbox rows and dispatch sync work once."""
    from services.job_dispatcher import dispatch_metakb_drain_events

    result = await dispatch_metakb_drain_events(batch_size=batch_size)
    logger.info("MetaKB eager outbox drain finished: %s", result)
    return result if isinstance(result, dict) else {"status": str(result)}


def schedule_metakb_outbox_drain(
    background_tasks: BackgroundTasks,
    *,
    connection: Any | None = None,
) -> None:
    """Schedule an immediate outbox drain (same path scheduler uses every minute)."""
    if not METAKB_ENABLED:
        return
    if connection is not None and not is_metakb_supported_engine(
        getattr(connection, "type", None)
    ):
        return

    async def _runner() -> None:
        try:
            await run_metakb_outbox_drain_once()
        except Exception as exc:
            logger.warning("MetaKB eager outbox drain failed: %s", exc, exc_info=True)

    background_tasks.add_task(_runner)
