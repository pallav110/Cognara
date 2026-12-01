"""Dispatch MetaKB Celery/inline background jobs."""

from __future__ import annotations

import asyncio
import logging

from services.job_queue import celery_app, is_celery_job_backend

logger = logging.getLogger(__name__)

METAKB_QUEUE = "metakb_sync"


async def dispatch_metakb_run_sync(*, outbox_id: int) -> dict:
    if is_celery_job_backend():
        celery_app.send_task(
            "background.metakb_run_sync",
            args=[outbox_id],
            queue=METAKB_QUEUE,
        )
        return {"status": "enqueued", "outbox_id": outbox_id}

    from metakb.jobs.handlers import run_metakb_outbox_event

    asyncio.create_task(run_metakb_outbox_event(outbox_id))
    return {"status": "spawned", "outbox_id": outbox_id}


async def dispatch_metakb_drain_events(*, batch_size: int | None = None) -> dict:
    if is_celery_job_backend():
        celery_app.send_task(
            "background.metakb_drain_events",
            kwargs={"batch_size": batch_size},
            queue=METAKB_QUEUE,
        )
        return {"status": "enqueued"}

    from metakb.lifecycle.outbox_drain import drain_metakb_events

    asyncio.create_task(drain_metakb_events(batch_size=batch_size))
    return {"status": "spawned"}


async def dispatch_metakb_recover_runs() -> dict:
    if is_celery_job_backend():
        celery_app.send_task(
            "background.metakb_recover_runs",
            queue=METAKB_QUEUE,
        )
        return {"status": "enqueued"}

    from metakb.jobs.recovery import recover_stale_metakb_runs

    asyncio.create_task(recover_stale_metakb_runs())
    return {"status": "spawned"}


async def dispatch_metakb_claim_due_runs() -> dict:
    """Claim due catalogs and enqueue scheduled metadata sync outbox events."""
    if is_celery_job_backend():
        celery_app.send_task(
            "background.metakb_claim_due_runs",
            queue=METAKB_QUEUE,
        )
        return {"status": "enqueued"}

    from metakb.scheduler.due_runs import claim_due_runs_standalone

    result = await claim_due_runs_standalone()
    return {"status": "claimed", **result}
