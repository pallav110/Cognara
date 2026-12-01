from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Optional

from services.agent_pipeline_service import get_agent_stage_queue, get_agent_stage_task_name
from services.background_job_handlers import (
    handle_company_onboarding,
    run_agent_stage_job,
    run_chart_refresh_job,
    run_company_summary_rebuild_job,
    run_connection_schema_refresh_job,
    run_document_summary_job,
    run_feedback_graph_update_job,
    run_feedback_regenerate_job,
    run_feedback_summary_rebuild_job,
    run_kb_pipeline_job,
    run_report_email_job,
)
from config.database import db_manager
from models import Connection
from sqlalchemy import select
from services.cache import redis_manager
from services.chart_refresh_connection_skip import (
    evaluate_dispatch_gate,
    resolve_chart_connection_ids,
)
from services.chart_refresh_dispatch import (
    acquire_chart_refresh_dispatch_lock,
    release_chart_refresh_dispatch_lock,
)
from services.job_queue import celery_app, is_celery_job_backend


logger = logging.getLogger(__name__)

# Keyed by company_code; holds the asyncio Task for inline (non-Celery) KB pipeline runs.
# Used by cancel_kb_pipeline_worker() to call task.cancel() immediately.
_kb_tasks: dict[str, asyncio.Task] = {}

# Keyed by run_id; holds the asyncio Task for inline (non-Celery) governed KB pipeline runs.
# Used by cancel_governed_run_worker() to call task.cancel() immediately.
_governed_kb_tasks: dict[str, asyncio.Task] = {}


async def _kb_run_celery_priority(run_id: str) -> int:
    """Load governed run queue priority for Celery/RabbitMQ dispatch."""
    from services.priority_manager import PriorityManager

    try:
        async with db_manager.SessionLocal() as session:
            return await PriorityManager.get_priority(session, run_id)
    except Exception as exc:
        logger.warning(
            "dispatch: failed to load priority for run_id=%s, using default: %s",
            run_id,
            exc,
        )
        from services.priority_manager import DEFAULT_KB_RUN_PRIORITY
        return DEFAULT_KB_RUN_PRIORITY


async def cancel_kb_pipeline_worker(company_code: str) -> str:
    """
    Immediately cancel the running KB pipeline worker for the given company.

    For inline asyncio mode: calls task.cancel() which raises CancelledError at the
    current await point (e.g. mid-LLM call), stopping the worker instantly.

    For Celery mode: revokes the task via celery control, sending SIGTERM to the worker.

    Returns a string describing what was done: 'asyncio_cancelled', 'celery_revoked',
    or 'not_found'.
    """
    task = _kb_tasks.get(company_code)
    if task and not task.done():
        task.cancel()
        logger.info("KB cancel: asyncio task cancelled  company=%s", company_code)
        return "asyncio_cancelled"

    from services.cache import redis_manager
    if redis_manager.redis_client is not None:
        raw = await redis_manager.redis_client.get(f"kb_celery_task_id:{company_code}")
        if raw:
            tid = raw if isinstance(raw, str) else raw.decode()
            celery_app.control.revoke(tid, terminate=True, signal="SIGTERM")
            await redis_manager.redis_client.delete(f"kb_celery_task_id:{company_code}")
            logger.info("KB cancel: Celery task revoked  company=%s  task_id=%s", company_code, tid)
            return "celery_revoked"

    logger.debug("KB cancel: no running worker found  company=%s", company_code)
    return "not_found"


async def cancel_governed_run_worker(run_id: str) -> str:
    """
    Immediately cancel the worker executing a governed KB pipeline run for run_id.

    For inline asyncio mode: calls task.cancel() on the task stored in _governed_kb_tasks.
    For Celery mode: revokes the task via Redis lookup key kb_celery_task_id:{run_id}.

    Returns 'asyncio_cancelled', 'celery_revoked', or 'not_found'.
    """
    task = _governed_kb_tasks.get(run_id)
    if task and not task.done():
        task.cancel()
        logger.info("Governed KB cancel: asyncio task cancelled run_id=%s", run_id)
        return "asyncio_cancelled"

    from services.cache import redis_manager
    if redis_manager.redis_client is not None:
        raw = await redis_manager.redis_client.get(f"kb_celery_task_id:{run_id}")
        if raw:
            tid = raw if isinstance(raw, str) else raw.decode()
            celery_app.control.revoke(tid, terminate=True, signal="SIGTERM")
            await redis_manager.redis_client.delete(f"kb_celery_task_id:{run_id}")
            logger.info("Governed KB cancel: Celery task revoked run_id=%s task_id=%s", run_id, tid)
            return "celery_revoked"

    logger.debug("Governed KB cancel: no running worker found run_id=%s", run_id)
    return "not_found"


async def clear_governed_kb_celery_task_id(run_id: str) -> None:
    """Best-effort cleanup of the run-scoped Celery task id after a job finishes."""
    from services.cache import redis_manager

    if redis_manager.redis_client is None:
        return
    try:
        await redis_manager.redis_client.delete(f"kb_celery_task_id:{run_id}")
    except Exception as exc:
        logger.debug("clear_governed_kb_celery_task_id failed run_id=%s: %s", run_id, exc)


async def refresh_governed_kb_celery_task_ttl(run_id: str) -> None:
    """Refresh TTL so long-running segments remain revocable via Redis lookup."""
    from services.cache import redis_manager

    if redis_manager.redis_client is None:
        return
    try:
        await redis_manager.redis_client.expire(
            f"kb_celery_task_id:{run_id}", _KB_DISPATCH_LOCK_TTL
        )
    except Exception as exc:
        logger.debug("refresh_governed_kb_celery_task_ttl failed run_id=%s: %s", run_id, exc)


async def dispatch_chart_refresh(
    chart_id: int,
    connection_id: Optional[int] = None,
):
    resolved_connection_id = connection_id
    try:
        async with db_manager.SessionLocal() as db:
            if resolved_connection_id is None:
                mapping = await resolve_chart_connection_ids(db, [chart_id])
                resolved_connection_id = mapping.get(chart_id)

            if resolved_connection_id is None:
                logger.warning(
                    "Chart refresh dispatch aborted; missing connection_id "
                    "chart_id=%s.",
                    chart_id,
                )
                return {
                    "status": "failed_dispatch",
                    "chart_id": chart_id,
                    "connection_id": None,
                    "reason": "missing_connection_id",
                }

            result = await db.execute(
                select(Connection).where(Connection.id == resolved_connection_id)
            )
            connection = result.scalar_one_or_none()
            if connection is None:
                logger.warning(
                    "Chart refresh dispatch aborted; connection not found "
                    "connection_id=%s chart_id=%s.",
                    resolved_connection_id,
                    chart_id,
                )
                return {
                    "status": "failed_dispatch",
                    "chart_id": chart_id,
                    "connection_id": resolved_connection_id,
                    "reason": "connection_not_found",
                }

            from core.maven_db_guard import (
                build_maven_db_restricted_job_result,
                is_maven_db_access_allowed,
                is_maven_db_connection,
            )

            if is_maven_db_connection(connection) and not is_maven_db_access_allowed():
                logger.info(
                    "Chart refresh restricted connection_id=%s chart_id=%s error_code=MAVEN_DB_OFF_HOURS",
                    resolved_connection_id,
                    chart_id,
                )
                return build_maven_db_restricted_job_result(
                    chart_id=chart_id,
                    connection_id=resolved_connection_id,
                )

            gate = await evaluate_dispatch_gate(
                connection=connection,
                redis_client=redis_manager.redis_client,
                allow_half_open_probe=False,
            )
            if not gate.allow:
                logger.info(
                    "Chart refresh skipped; connection gate=%s "
                    "connection_id=%s chart_id=%s.",
                    gate.outcome,
                    resolved_connection_id,
                    chart_id,
                )
                return {
                    "status": gate.outcome,
                    "chart_id": chart_id,
                    "connection_id": resolved_connection_id,
                    "health_status": gate.health_status,
                }
    except Exception:
        logger.warning(
            "Durable dispatch gate failed chart_id=%s connection_id=%s; "
            "failing closed (no enqueue).",
            chart_id,
            resolved_connection_id,
            exc_info=True,
        )
        return {
            "status": "failed_dispatch",
            "chart_id": chart_id,
            "connection_id": resolved_connection_id,
            "reason": "gate_unavailable",
        }

    if is_celery_job_backend():
        acquired = await acquire_chart_refresh_dispatch_lock(
            redis_manager.redis_client,
            chart_id,
        )
        if not acquired:
            logger.debug(
                "Chart refresh already queued or running; skipping chart_id=%s.",
                chart_id,
            )
            return {
                "status": "already_queued",
                "chart_id": chart_id,
                "connection_id": resolved_connection_id,
            }

        try:
            # Keep broker publish off the scheduler event loop so a slow
            # RabbitMQ handoff cannot stretch ticks into misfires.
            def _enqueue_chart_refresh():
                return celery_app.send_task(
                    "background.refresh_chart",
                    args=[chart_id],
                    queue="chart_refresh",
                )

            await asyncio.to_thread(_enqueue_chart_refresh)
        except Exception:
            await release_chart_refresh_dispatch_lock(
                redis_manager.redis_client,
                chart_id,
            )
            raise
        return {
            "status": "enqueued",
            "chart_id": chart_id,
            "connection_id": resolved_connection_id,
        }

    logger.warning(
        "Chart refresh running inline (JOB_EXECUTION_BACKEND!=celery); "
        "scheduler ticks may block. Prefer celery for production. chart_id=%s",
        chart_id,
    )
    return await run_chart_refresh_job(chart_id)


async def dispatch_report_email(schedule_id: int, run_at: datetime):
    """
    Enqueue the report email task to fire exactly at run_at (ETA-based scheduling).
    The Celery worker holds the message until run_at and executes off the API container.
    In inline mode a short-lived asyncio task sleeps until run_at then fires.
    """
    run_at_iso = run_at.isoformat()
    if is_celery_job_backend():
        celery_app.send_task(
            "background.send_report_email",
            args=[schedule_id, run_at_iso],
            queue="report_email",
            eta=run_at,
        )
        return {"status": "enqueued_eta", "schedule_id": schedule_id, "eta": run_at_iso}

    async def _inline():
        import asyncio as _aio
        from datetime import timezone as _tz
        delay = (run_at.replace(tzinfo=None) - datetime.utcnow()).total_seconds()
        if delay > 0:
            await _aio.sleep(delay)
        await run_report_email_job(schedule_id, run_at_iso)

    asyncio.create_task(_inline())
    return {"status": "inline_scheduled", "schedule_id": schedule_id, "eta": run_at_iso}


async def dispatch_dashboard_email(schedule_id: int, run_at: datetime):
    """
    Enqueue the dashboard email task to fire exactly at run_at (ETA-based scheduling).
    """
    run_at_iso = run_at.isoformat()
    if is_celery_job_backend():
        celery_app.send_task(
            "background.send_dashboard_email",
            args=[schedule_id, run_at_iso],
            queue="report_email",
            eta=run_at,
        )
        return {"status": "enqueued_eta", "schedule_id": schedule_id, "eta": run_at_iso}

    async def _inline():
        import asyncio as _aio
        delay = (run_at.replace(tzinfo=None) - datetime.utcnow()).total_seconds()
        if delay > 0:
            await _aio.sleep(delay)
        from services.background_job_handlers import run_dashboard_email_job as _run
        await _run(schedule_id, run_at_iso)

    asyncio.create_task(_inline())
    return {"status": "inline_scheduled", "schedule_id": schedule_id, "eta": run_at_iso}


async def dispatch_connection_schema_refresh(
    connection_id: int,
    connection_user_id: int,
    requested_by_user_id: Optional[int] = None,
):
    from core.maven_db_guard import (
        build_maven_db_restricted_job_result,
        is_maven_db_access_allowed,
        is_maven_db_connection,
    )

    async with db_manager.SessionLocal() as db:
        connection_result = await db.execute(
            select(Connection).where(
                Connection.id == connection_id,
                Connection.is_deleted == 0,
            )
        )
        connection = connection_result.scalar_one_or_none()
        if (
            connection is not None
            and is_maven_db_connection(connection)
            and not is_maven_db_access_allowed()
        ):
            logger.info(
                "Connection schema refresh restricted connection_id=%s user_id=%s",
                connection_id,
                connection_user_id,
            )
            return build_maven_db_restricted_job_result(
                connection_id=connection_id,
                user_id=connection_user_id,
            )

    from services.schema_refresh_jobs import create_schema_refresh_job

    job, created = await create_schema_refresh_job(
        connection_id=connection_id,
        connection_user_id=connection_user_id,
        requested_by_user_id=requested_by_user_id,
    )
    if not created:
        return {
            **job,
            "status": job.get("status", "queued"),
            "already_active": True,
        }
    request_id = str(job["request_id"])

    if is_celery_job_backend():
        celery_app.send_task(
            "background.refresh_connection_schema",
            args=[connection_id, connection_user_id, request_id],
            queue="schema_refresh",
        )
        return {
            "status": "enqueued",
            "request_id": request_id,
            "connection_id": connection_id,
            "user_id": connection_user_id,
            "progress_percent": 0,
            "message": "Schema refresh is queued.",
        }

    asyncio.create_task(
        run_connection_schema_refresh_job(
            connection_id,
            connection_user_id,
            request_id,
        )
    )
    return {
        "status": "enqueued",
        "request_id": request_id,
        "connection_id": connection_id,
        "user_id": connection_user_id,
        "progress_percent": 0,
        "message": "Schema refresh is queued.",
    }


_KB_DISPATCH_LOCK_TTL = 3600  # seconds — matches task time_limit


async def dispatch_kb_pipeline_build(
    company_code: str,
    user_id: int,
    connection_id: Optional[int],
    ddl_content: str,
    sop_content: str,
    doc_context_data: Optional[dict] = None,
    sop_doc_hashes: Optional[dict] = None,
) -> dict:
    """
    Dispatch the full 13-agent LangGraph KB pipeline.

    Celery mode (production): sends the job to RabbitMQ so the heavy LLM work
    runs on a dedicated worker container.

    Inline mode (local dev without Docker): runs inside an asyncio background
    task in the same process, with the same Redis pub/sub progress path so the
    SSE stream works identically.

    A Redis SET NX lock keyed on company_code prevents duplicate dispatches
    across multiple API containers that each maintain separate in-memory state.
    """
    from services.cache import redis_manager

    lock_key = f"kb_pipeline_lock:{company_code}"
    redis_client = redis_manager.redis_client

    if redis_client is not None:
        acquired = await redis_client.set(
            lock_key, "1", nx=True, ex=_KB_DISPATCH_LOCK_TTL
        )
        if not acquired:
            logger.warning(
                "dispatch_kb_pipeline_build: pipeline already dispatched for company=%s — skipping duplicate",
                company_code,
            )
            return {"status": "already_running", "company_code": company_code}

    logger.info(
        "dispatch_kb_pipeline_build: company=%s connection_id=%s ddl_len=%d sop_len=%d doc_context=%s",
        company_code, connection_id, len(ddl_content), len(sop_content),
        f"{len(doc_context_data.get('relationships', []))} rels / {len(doc_context_data.get('table_descriptions', {}))} table descs" if doc_context_data else "None",
    )

    if is_celery_job_backend():
        celery_result = celery_app.send_task(
            "background.build_knowledge_base",
            args=[company_code, user_id, connection_id, ddl_content, sop_content, doc_context_data, sop_doc_hashes],
            queue="kb_build",
        )
        # Store the task ID so cancel_kb_pipeline_worker() can revoke it immediately.
        if redis_client is not None:
            try:
                await redis_client.set(
                    f"kb_celery_task_id:{company_code}", celery_result.id, ex=_KB_DISPATCH_LOCK_TTL
                )
            except Exception as _se:
                logger.warning(
                    "dispatch_kb_pipeline_build: failed to store celery task id (non-fatal): %s", _se
                )
        return {"status": "enqueued", "company_code": company_code}

    # Inline fallback: store the task handle so cancel_kb_pipeline_worker() can cancel it.
    import time as _time_dispatch
    _task_create_time = _time_dispatch.time()
    task = asyncio.create_task(
        run_kb_pipeline_job(company_code, user_id, connection_id, ddl_content, sop_content, doc_context_data, sop_doc_hashes)
    )
    _kb_tasks[company_code] = task
    print(f"\n[TASK_LIFECYCLE] Task created for company={company_code} at {_task_create_time}")
    logger.critical(f"TASK_CREATED company={company_code} timestamp={_task_create_time} task_id={id(task)}")

    def _task_done_callback(_):
        _task_done_time = _time_dispatch.time()
        _task_duration = _task_done_time - _task_create_time
        _kb_tasks.pop(company_code, None)
        print(f"[TASK_LIFECYCLE] Task completed for company={company_code} at {_task_done_time} duration={_task_duration:.1f}s")
        logger.critical(f"TASK_COMPLETED company={company_code} timestamp={_task_done_time} duration_s={_task_duration:.1f} task_id={id(task)}")

    task.add_done_callback(_task_done_callback)
    return {"status": "spawned", "company_code": company_code}



_ONBOARDING_DISPATCH_LOCK_TTL = 3600  # seconds — matches task time_limit


async def dispatch_company_onboarding(
    job_id: str,
    company_code: str,
    urls: list,
    source_files: list,
) -> dict:
    """Dispatch the onboard_company MapReduce ingestion pipeline for one job.

    A Redis SET NX lock keyed on job_id prevents duplicate dispatch of the same
    job across multiple API containers, mirroring dispatch_kb_pipeline_build.
    """
    from services.cache import redis_manager

    lock_key = f"company_onboarding_lock:{job_id}"
    redis_client = redis_manager.redis_client

    if redis_client is not None:
        acquired = await redis_client.set(
            lock_key, "1", nx=True, ex=_ONBOARDING_DISPATCH_LOCK_TTL
        )
        if not acquired:
            logger.warning(
                "dispatch_company_onboarding: job already dispatched job_id=%s — skipping duplicate",
                job_id,
            )
            return {"status": "already_running", "job_id": job_id}

    if is_celery_job_backend():
        celery_app.send_task(
            "background.company_onboarding_ingest",
            args=[job_id, company_code, urls, source_files],
            queue="company_onboarding",
        )
        return {"status": "enqueued", "job_id": job_id}

    asyncio.create_task(handle_company_onboarding(job_id, company_code, urls, source_files))
    return {"status": "spawned", "job_id": job_id}


async def dispatch_doc_intel_ingest(
    job_id: str, request_id: Optional[str] = None
) -> dict:
    """Enqueue Phase-3 document intelligence parse/chunk/index for one job."""
    from document_intelligence.ingest import run_doc_intel_ingest_job
    from document_intelligence.observability import log_phase

    log = logger
    if is_celery_job_backend():
        celery_app.send_task(
            "background.doc_intel_ingest",
            args=[job_id],
            queue="doc_intel_ingest",
        )
        log_phase(
            log,
            "dispatch_celery",
            request_id=request_id,
            job_id=job_id,
            queue="doc_intel_ingest",
            task="background.doc_intel_ingest",
        )
        return {"status": "enqueued", "job_id": job_id, "request_id": request_id}

    log_phase(
        log,
        "dispatch_inline",
        request_id=request_id,
        job_id=job_id,
        note="JOB_EXECUTION_BACKEND!=celery",
    )
    asyncio.create_task(run_doc_intel_ingest_job(job_id))
    return {"status": "spawned", "job_id": job_id, "request_id": request_id}


async def dispatch_doc_intel_enrich(job_id: str) -> dict:
    """Queue semantic enrichment for a completed document ingest job."""
    from document_intelligence.enrichment import run_doc_enrichment

    if is_celery_job_backend():
        celery_app.send_task(
            "background.doc_intel_enrich",
            args=[job_id],
            queue="document_summary",
        )
        return {"status": "enqueued", "job_id": job_id}
    asyncio.create_task(run_doc_enrichment(job_id))
    return {"status": "spawned", "job_id": job_id}


async def dispatch_document_summary(document_id: int) -> dict:
    """Enqueue a per-document summarization job. The handler also refreshes
    the company-level aggregate markdown when the per-doc summary completes."""
    if is_celery_job_backend():
        celery_app.send_task(
            "background.summarize_document",
            args=[document_id],
            queue="document_summary",
        )
        return {"status": "enqueued", "document_id": document_id}

    asyncio.create_task(run_document_summary_job(document_id))
    return {"status": "spawned", "document_id": document_id}


async def dispatch_company_summary_rebuild(company_code: str) -> dict:
    """Enqueue an aggregate-only rebuild (e.g. after a document delete)."""
    if is_celery_job_backend():
        celery_app.send_task(
            "background.rebuild_company_summary",
            args=[company_code],
            queue="document_summary",
        )
        return {"status": "enqueued", "company_code": company_code}

    asyncio.create_task(run_company_summary_rebuild_job(company_code))
    return {"status": "spawned", "company_code": company_code}


async def dispatch_feedback_regenerate(feedback_id: int) -> dict:
    """Dispatch a feedback regeneration job. Celery in production, asyncio task locally."""
    if is_celery_job_backend():
        celery_app.send_task(
            "background.regenerate_feedback_candidates",
            args=[feedback_id],
            queue="feedback_regen",
        )
        return {"status": "enqueued", "feedback_id": feedback_id}

    asyncio.create_task(run_feedback_regenerate_job(feedback_id))
    return {"status": "spawned", "feedback_id": feedback_id}


async def dispatch_feedback_summary_rebuild(company_code: str, connection_id: int) -> dict:
    """Rebuild the connection-level feedback summary after accept/decline/supersede."""
    company = (company_code or "").strip()
    if not company or not connection_id:
        logger.warning(
            "[FEEDBACK SUMMARY] dispatch skipped missing company_code=%r connection_id=%r",
            company_code, connection_id,
        )
        return {"status": "skipped", "reason": "missing company_code or connection_id"}
    if is_celery_job_backend():
        celery_app.send_task(
            "background.rebuild_feedback_connection_summary",
            args=[company, int(connection_id)],
            queue="feedback_regen",
        )
        logger.info(
            "[FEEDBACK SUMMARY] dispatched celery company=%s connection_id=%s queue=feedback_regen",
            company, connection_id,
        )
        return {
            "status": "enqueued",
            "company_code": company,
            "connection_id": int(connection_id),
        }

    asyncio.create_task(run_feedback_summary_rebuild_job(company, int(connection_id)))
    logger.info(
        "[FEEDBACK SUMMARY] dispatched asyncio task company=%s connection_id=%s",
        company, connection_id,
    )
    return {
        "status": "spawned",
        "company_code": company,
        "connection_id": int(connection_id),
    }


async def dispatch_feedback_graph_update(
    *,
    feedback_id: int,
    company_code: str,
    connection_id: int,
    approved_sql: str = "",
    rule_text: str = "",
    approved_by_user_id: Optional[int] = None,
    operation: str = "apply",
) -> dict:
    kwargs = {
        "feedback_id": feedback_id,
        "company_code": company_code,
        "connection_id": connection_id,
        "approved_sql": approved_sql,
        "rule_text": rule_text,
        "approved_by_user_id": approved_by_user_id,
        "operation": operation,
    }
    if is_celery_job_backend():
        celery_app.send_task(
            "background.apply_feedback_to_graph",
            kwargs=kwargs,
            queue="feedback_graph",
        )
        return {"status": "enqueued", "feedback_id": feedback_id}

    asyncio.create_task(run_feedback_graph_update_job(**kwargs))
    return {"status": "spawned", "feedback_id": feedback_id}


async def dispatch_kb_segment_a(run_id: str) -> dict:
    from knowledge_base.orchestrator.governed_jobs import run_segment_a_job
    from services.cache import redis_manager

    if is_celery_job_backend():
        priority = await _kb_run_celery_priority(run_id)
        celery_result = celery_app.send_task(
            "background.run_kb_segment_a",
            args=[run_id],
            queue="kb_build",
            priority=priority,
        )
        if redis_manager.redis_client is not None:
            try:
                await redis_manager.redis_client.set(
                    f"kb_celery_task_id:{run_id}", celery_result.id, ex=_KB_DISPATCH_LOCK_TTL
                )
            except Exception as _se:
                logger.warning("dispatch_kb_segment_a: failed to store celery task id (non-fatal): %s", _se)
        return {"status": "enqueued", "run_id": run_id}

    task = asyncio.create_task(run_segment_a_job(run_id=run_id))
    _governed_kb_tasks[run_id] = task
    task.add_done_callback(lambda _: _governed_kb_tasks.pop(run_id, None))
    return {"status": "spawned", "run_id": run_id}


async def dispatch_kb_final_review_snapshot(run_id: str, *, force: bool = False) -> dict:
    from services.background_job_handlers import run_kb_final_review_snapshot_job

    if is_celery_job_backend():
        celery_app.send_task(
            "background.run_kb_final_review_snapshot",
            kwargs={"run_id": run_id, "force": force},
            queue="kb_build",
        )
        return {"status": "enqueued", "run_id": run_id}

    task = asyncio.create_task(
        run_kb_final_review_snapshot_job(run_id=run_id, force=force)
    )
    task.add_done_callback(
        lambda t: logger.debug(
            "inline final review snapshot done run_id=%s exc=%s",
            run_id,
            t.exception(),
        )
    )
    return {"status": "spawned", "run_id": run_id}


async def dispatch_kb_hitl_display_rewrite(
    run_id: str,
    gate: str,
    *,
    force: bool = False,
) -> dict:
    from services.background_job_handlers import run_kb_hitl_display_rewrite_job

    if is_celery_job_backend():
        celery_app.send_task(
            "background.run_kb_hitl_display_rewrite",
            kwargs={"run_id": run_id, "gate": gate, "force": force},
            queue="kb_build",
        )
        return {"status": "enqueued", "run_id": run_id, "gate": gate}

    task = asyncio.create_task(
        run_kb_hitl_display_rewrite_job(run_id=run_id, gate=gate, force=force)
    )
    task.add_done_callback(
        lambda t: logger.debug(
            "inline hitl display rewrite done run_id=%s gate=%s exc=%s",
            run_id,
            gate,
            t.exception(),
        )
    )
    return {"status": "spawned", "run_id": run_id, "gate": gate}


async def dispatch_kb_hitl_answer_batch(run_id: str, *, gate: str) -> dict:
    from services.background_job_handlers import run_kb_hitl_answer_batch_job

    if is_celery_job_backend():
        celery_app.send_task(
            "background.run_kb_hitl_answer_batch",
            kwargs={"run_id": run_id, "gate": gate},
            queue="kb_build",
        )
        return {"status": "enqueued", "run_id": run_id, "gate": gate}

    task = asyncio.create_task(run_kb_hitl_answer_batch_job(run_id=run_id, gate=gate))
    task.add_done_callback(
        lambda t: logger.debug(
            "inline hitl answer batch done run_id=%s gate=%s exc=%s",
            run_id,
            gate,
            t.exception(),
        )
    )
    return {"status": "spawned", "run_id": run_id, "gate": gate}


async def dispatch_kb_final_review_display_rewrite(run_id: str, *, force: bool = False) -> dict:
    from services.background_job_handlers import run_kb_final_review_display_rewrite_job

    if is_celery_job_backend():
        celery_app.send_task(
            "background.run_kb_final_review_display_rewrite",
            kwargs={"run_id": run_id, "force": force},
            queue="kb_build",
        )
        return {"status": "enqueued", "run_id": run_id}

    task = asyncio.create_task(
        run_kb_final_review_display_rewrite_job(run_id=run_id, force=force)
    )
    task.add_done_callback(
        lambda t: logger.debug(
            "inline final review display rewrite done run_id=%s exc=%s",
            run_id,
            t.exception(),
        )
    )
    return {"status": "spawned", "run_id": run_id}


async def dispatch_kb_final_review_submit(run_id: str) -> dict:
    from services.background_job_handlers import run_kb_final_review_submit_job

    if is_celery_job_backend():
        celery_app.send_task(
            "background.run_kb_final_review_submit",
            kwargs={"run_id": run_id},
            queue="kb_build",
        )
        return {"status": "enqueued", "run_id": run_id}

    task = asyncio.create_task(run_kb_final_review_submit_job(run_id=run_id))
    task.add_done_callback(
        lambda t: logger.debug(
            "inline final review submit done run_id=%s exc=%s",
            run_id,
            t.exception(),
        )
    )
    return {"status": "spawned", "run_id": run_id}


async def dispatch_kb_segment_b1(run_id: str) -> dict:
    from knowledge_base.orchestrator.governed_jobs import run_segment_b1_job
    from services.cache import redis_manager

    if is_celery_job_backend():
        priority = await _kb_run_celery_priority(run_id)
        celery_result = celery_app.send_task(
            "background.run_kb_segment_b1",
            args=[run_id],
            queue="kb_build",
            priority=priority,
        )
        if redis_manager.redis_client is not None:
            try:
                await redis_manager.redis_client.set(
                    f"kb_celery_task_id:{run_id}", celery_result.id, ex=_KB_DISPATCH_LOCK_TTL
                )
            except Exception as _se:
                logger.warning("dispatch_kb_segment_b1: failed to store celery task id (non-fatal): %s", _se)
        return {"status": "enqueued", "run_id": run_id}

    task = asyncio.create_task(run_segment_b1_job(run_id=run_id))
    _governed_kb_tasks[run_id] = task
    task.add_done_callback(lambda _: _governed_kb_tasks.pop(run_id, None))
    return {"status": "spawned", "run_id": run_id}


async def dispatch_kb_segment_c(run_id: str, approved_by: Optional[int] = None) -> dict:
    from knowledge_base.orchestrator.governed_jobs import run_segment_c_job
    from services.cache import redis_manager

    if is_celery_job_backend():
        priority = await _kb_run_celery_priority(run_id)
        celery_result = celery_app.send_task(
            "background.run_kb_segment_c",
            args=[run_id],
            queue="kb_build",
            priority=priority,
        )
        if redis_manager.redis_client is not None:
            try:
                await redis_manager.redis_client.set(
                    f"kb_celery_task_id:{run_id}", celery_result.id, ex=_KB_DISPATCH_LOCK_TTL
                )
            except Exception as _se:
                logger.warning("dispatch_kb_segment_c: failed to store celery task id (non-fatal): %s", _se)
        return {"status": "enqueued", "run_id": run_id}

    task = asyncio.create_task(run_segment_c_job(run_id=run_id))
    _governed_kb_tasks[run_id] = task
    task.add_done_callback(lambda _: _governed_kb_tasks.pop(run_id, None))
    return {"status": "spawned", "run_id": run_id}


async def dispatch_kb_vector_outbox() -> dict:
    return await dispatch_drain_vector_outbox()


async def dispatch_agent_step(step_id: int, stage_key: str):
    queue_name = get_agent_stage_queue(stage_key)
    task_name = get_agent_stage_task_name(stage_key)

    if is_celery_job_backend():
        celery_app.send_task(
            task_name,
            args=[step_id],
            queue=queue_name,
        )
        return {
            "status": "enqueued",
            "run_id": None,
            "step_id": step_id,
            "stage_key": stage_key,
            "queue_name": queue_name,
        }

    result = await run_agent_stage_job(step_id, stage_key)
    next_step_id = result.get("next_step_id")
    next_stage = result.get("next_stage")
    if next_step_id and next_stage:
        return await dispatch_agent_step(next_step_id, next_stage)
    return result


async def dispatch_kb_segment_b2(run_id: str, changed_record_keys: Optional[list] = None) -> dict:
    """
    Dispatch Segment B2 (Post-Answer Recompute) after Gate 2 answers commit.
    In Celery mode, sends task to 'kb_build' queue.
    In inline mode, dispatches asyncio task via run_segment_b2_job.
    """
    from knowledge_base.orchestrator.governed_jobs import run_segment_b2_job
    from services.cache import redis_manager

    if is_celery_job_backend():
        priority = await _kb_run_celery_priority(run_id)
        celery_result = celery_app.send_task(
            "background.run_kb_segment_b2",
            args=[run_id, changed_record_keys],
            queue="kb_build",
            priority=priority,
        )
        if redis_manager.redis_client is not None:
            try:
                await redis_manager.redis_client.set(
                    f"kb_celery_task_id:{run_id}", celery_result.id, ex=_KB_DISPATCH_LOCK_TTL
                )
            except Exception as _se:
                logger.warning("dispatch_kb_segment_b2: failed to store celery task id (non-fatal): %s", _se)
        return {"status": "enqueued", "run_id": run_id}

    task = asyncio.create_task(run_segment_b2_job(run_id=run_id, changed_record_keys=changed_record_keys))
    _governed_kb_tasks[run_id] = task
    task.add_done_callback(lambda _: _governed_kb_tasks.pop(run_id, None))
    return {"status": "spawned", "run_id": run_id}
async def dispatch_drain_vector_outbox(batch_size: int = 50) -> dict:
    """
    Dispatch vector outbox drain job.
    In Celery mode, sends task to 'kb_build' queue.
    In inline mode, dispatches asyncio task via vector_outbox_worker if available.
    """
    if is_celery_job_backend():
        celery_app.send_task(
            "background.drain_vector_outbox",
            args=[batch_size],
            queue="kb_build",
        )
        return {"status": "enqueued"}

    try:
        from knowledge_base.governance.vector_outbox_worker import drain_vector_outbox, log_vector_drain_complete

        async def _drain_and_log():
            result = await drain_vector_outbox(batch_size=batch_size)
            for rid in result.get("run_ids") or []:
                log_vector_drain_complete(rid, result)

        asyncio.create_task(_drain_and_log())
        return {"status": "spawned"}
    except ImportError:
        return {"status": "noop"}


async def dispatch_kb_evaluation_reruns(batch_size: int = 20) -> dict:
    if is_celery_job_backend():
        celery_app.send_task(
            "background.drain_kb_evaluation_reruns",
            args=[batch_size],
            queue="kb_build",
        )
        return {"status": "enqueued"}

    from knowledge_base.governance.evaluation_rerun_worker import (
        drain_evaluation_rerun_queue,
    )

    asyncio.create_task(drain_evaluation_rerun_queue(batch_size=batch_size))
    return {"status": "spawned"}


async def dispatch_metakb_drain_events(batch_size: int | None = None) -> dict:
    from metakb.jobs.dispatcher import dispatch_metakb_drain_events as _dispatch

    return await _dispatch(batch_size=batch_size)


async def dispatch_metakb_recover_runs() -> dict:
    from metakb.jobs.dispatcher import dispatch_metakb_recover_runs as _dispatch

    return await _dispatch()


async def dispatch_metakb_claim_due_runs() -> dict:
    from metakb.jobs.dispatcher import dispatch_metakb_claim_due_runs as _dispatch

    return await _dispatch()
