import logging
import os
from typing import Optional

from celery.signals import worker_process_init

from config.settings import (
    CHART_REFRESH_TASK_SOFT_TIME_LIMIT_SECONDS,
    CHART_REFRESH_TASK_TIME_LIMIT_SECONDS,
    METAKB_SYNC_SOFT_TIME_LIMIT_SECONDS,
    METAKB_SYNC_TIME_LIMIT_SECONDS,
    REPORT_EMAIL_TASK_SOFT_TIME_LIMIT_SECONDS,
    REPORT_EMAIL_TASK_TIME_LIMIT_SECONDS,
    SCHEMA_REFRESH_TASK_SOFT_TIME_LIMIT_SECONDS,
    SCHEMA_REFRESH_TASK_TIME_LIMIT_SECONDS,
)
from services.agent_pipeline_service import get_agent_stage_queue, get_agent_stage_task_name
from services.background_job_handlers import (
    handle_company_onboarding,
    run_agent_stage_job,
    run_chart_refresh_job,
    run_company_summary_rebuild_job,
    run_connection_schema_refresh_job,
    run_dashboard_email_job,
    run_document_summary_job,
    run_feedback_graph_update_job,
    run_feedback_regenerate_job,
    run_feedback_summary_rebuild_job,
    run_kb_pipeline_job,
    run_report_email_job,
)
from services.celery_async_runtime import run_async_in_worker
from services.job_queue import celery_app


logger = logging.getLogger(__name__)


@worker_process_init.connect
def _prewarm_kb_models(**_kwargs) -> None:
    """Pre-warm models that the KB pipeline loads on first use.

    Runs once per Celery child process. Without this, the very first KB run
    after a worker restart pays a ~2.5s HuggingFace download for the BM25
    sparse-embedding model inside the qdrant_store phase.
    """
    worker_queues = {
        queue.strip()
        for queue in os.getenv("CELERY_WORKER_QUEUES", "").split(",")
        if queue.strip()
    }
    if "kb_build" not in worker_queues:
        return
    try:
        from knowledge_base.storage.qdrant_kb_store import _get_bm25_model
        _get_bm25_model()
    except Exception:
        logger.warning("[WORKER] BM25 pre-warm failed", exc_info=True)


def _enqueue_follow_up_agent_step(result: dict) -> None:
    next_step_id = result.get("next_step_id")
    next_stage = result.get("next_stage")
    if not next_step_id or not next_stage:
        return
    celery_app.send_task(
        get_agent_stage_task_name(next_stage),
        args=[next_step_id],
        queue=get_agent_stage_queue(next_stage),
    )


@celery_app.task(
    name="background.refresh_chart",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
    time_limit=CHART_REFRESH_TASK_TIME_LIMIT_SECONDS,
    soft_time_limit=CHART_REFRESH_TASK_SOFT_TIME_LIMIT_SECONDS,
    # Durable chart state owns recovery; broker redelivery is not normal flow.
    acks_late=False,
)
def refresh_chart_task(chart_id: int):
    return run_async_in_worker(run_chart_refresh_job(chart_id))


@celery_app.task(
    name="background.send_report_email",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=5,
    time_limit=REPORT_EMAIL_TASK_TIME_LIMIT_SECONDS,
    soft_time_limit=REPORT_EMAIL_TASK_SOFT_TIME_LIMIT_SECONDS,
    acks_late=False,
    reject_on_worker_lost=False,
)
def send_report_email_task(schedule_id: int, triggered_at_iso: str):
    return run_async_in_worker(run_report_email_job(schedule_id, triggered_at_iso))


@celery_app.task(
    name="background.send_dashboard_email",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=5,
    time_limit=REPORT_EMAIL_TASK_TIME_LIMIT_SECONDS,
    soft_time_limit=REPORT_EMAIL_TASK_SOFT_TIME_LIMIT_SECONDS,
    acks_late=False,
    reject_on_worker_lost=False,
)
def send_dashboard_email_task(schedule_id: int, triggered_at_iso: str):
    return run_async_in_worker(run_dashboard_email_job(schedule_id, triggered_at_iso))


@celery_app.task(
    name="background.refresh_connection_schema",
    max_retries=0,
    time_limit=SCHEMA_REFRESH_TASK_TIME_LIMIT_SECONDS,
    soft_time_limit=SCHEMA_REFRESH_TASK_SOFT_TIME_LIMIT_SECONDS,
    acks_late=False,
    reject_on_worker_lost=False,
)
def refresh_connection_schema_task(
    connection_id: int,
    connection_user_id: int,
    request_id: Optional[str] = None,
):
    return run_async_in_worker(
        run_connection_schema_refresh_job(
            connection_id,
            connection_user_id,
            request_id,
        )
    )


@celery_app.task(
    name="background.regenerate_feedback_candidates",
    max_retries=0,
    time_limit=600,
    soft_time_limit=540,
)
def regenerate_feedback_candidates_task(feedback_id: int):
    """Run the NL-SQL feedback_regenerate graph variant against a Feedback row.

    No auto-retry — admin retries manually via POST /regenerate. Errors are captured
    on the Feedback row's regeneration_error column by the handler.
    """
    return run_async_in_worker(run_feedback_regenerate_job(feedback_id))


@celery_app.task(
    name="background.apply_feedback_to_graph",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def apply_feedback_to_graph_task(**kwargs):
    return run_async_in_worker(run_feedback_graph_update_job(**kwargs))


@celery_app.task(
    name="background.build_knowledge_base",
    max_retries=0,
    # KB stages checkpoint their durable run state. Do not use broker redelivery
    # as normal pipeline recovery control flow.
    acks_late=False,
    time_limit=3600,        # 60 min hard kill
    soft_time_limit=3300,   # 55 min soft kill (graceful shutdown)
)
def build_knowledge_base_task(
    company_code: str,
    user_id: int,
    connection_id: Optional[int],
    ddl_content: str,
    sop_content: str,
    doc_context_data: Optional[dict] = None,
    sop_doc_hashes: Optional[dict] = None,
):
    return run_async_in_worker(
        run_kb_pipeline_job(company_code, user_id, connection_id, ddl_content, sop_content, doc_context_data, sop_doc_hashes)
    )


@celery_app.task(
    name="background.summarize_document",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=2,
    time_limit=600,
    soft_time_limit=540,
)
def summarize_document_task(document_id: int):
    result = run_async_in_worker(run_document_summary_job(document_id))
    # The task retries on an exception, not on a status. A failed summary
    # returned as a plain dict completed the task successfully, so the
    # broker never retried it and the document kept a stale summary.
    if isinstance(result, dict) and result.get("status") == "failed":
        raise RuntimeError(
            f"document summary failed for document_id={result.get('document_id')}"
        )
    return result


@celery_app.task(
    name="background.rebuild_company_summary",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=2,
    time_limit=300,
    soft_time_limit=270,
)
def rebuild_company_summary_task(company_code: str):
    return run_async_in_worker(run_company_summary_rebuild_job(company_code))


@celery_app.task(
    name="background.rebuild_feedback_connection_summary",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=2,
    time_limit=300,
    soft_time_limit=270,
)
def rebuild_feedback_connection_summary_task(company_code: str, connection_id: int):
    logger.info(
        "[FEEDBACK SUMMARY] celery task start company=%s connection_id=%s",
        company_code, connection_id,
    )
    result = run_async_in_worker(
        run_feedback_summary_rebuild_job(company_code, connection_id)
    )
    logger.info(
        "[FEEDBACK SUMMARY] celery task done company=%s connection_id=%s result=%s",
        company_code, connection_id, result,
    )
    return result


@celery_app.task(
    name="background.company_onboarding_ingest",
    max_retries=0,
    time_limit=900,        # 15 min hard kill — bounded by WEBSITE_PAGE_CAP + doc count
    soft_time_limit=840,
)
def company_onboarding_ingest_task(job_id: str, company_code: str, urls: list, source_files: list):
    return run_async_in_worker(
        handle_company_onboarding(job_id, company_code, urls, source_files)
    )


@celery_app.task(
    name="background.doc_intel_enrich",
    max_retries=0,
    time_limit=300,
    soft_time_limit=240,
)
def doc_intel_enrich_task(job_id: str):
    from document_intelligence.enrichment import run_doc_enrichment

    return run_async_in_worker(run_doc_enrichment(job_id))


@celery_app.task(
    name="background.doc_intel_ingest",
    max_retries=0,
    time_limit=7800,       # parse up to 7200s + chunk/index headroom
    soft_time_limit=7500,
)
def doc_intel_ingest_task(job_id: str):
    import logging

    from document_intelligence.ingest import run_doc_intel_ingest_job
    from document_intelligence.observability import log_phase

    log = logging.getLogger(__name__)
    log_phase(log, "celery_task_start", job_id=job_id, task="background.doc_intel_ingest")
    try:
        result = run_async_in_worker(run_doc_intel_ingest_job(job_id))
        request_id = (result or {}).get("request_id") if isinstance(result, dict) else None
        log_phase(
            log,
            "celery_task_done",
            request_id=request_id,
            job_id=job_id,
            status=(result or {}).get("status") if isinstance(result, dict) else None,
        )
        return result
    except Exception as exc:  # noqa: BLE001
        log_phase(
            log,
            "celery_task_error",
            job_id=job_id,
            error=f"{type(exc).__name__}: {exc}"[:500],
        )
        raise


@celery_app.task(
    name="background.run_kb_segment_a",
    max_retries=0,
    acks_late=False,
    time_limit=7800,
    soft_time_limit=7200,
)
def run_kb_segment_a_task(run_id: str):
    from knowledge_base.orchestrator.governed_jobs import run_segment_a_job
    return run_async_in_worker(run_segment_a_job(run_id=run_id))


@celery_app.task(
    name="background.run_kb_segment_b1",
    max_retries=0,
    acks_late=False,
    time_limit=7800,
    soft_time_limit=7200,
)
def run_kb_segment_b1_task(run_id: str):
    from knowledge_base.orchestrator.governed_jobs import run_segment_b1_job
    return run_async_in_worker(run_segment_b1_job(run_id=run_id))


@celery_app.task(
    name="background.run_kb_final_review_snapshot",
    max_retries=0,
    acks_late=False,
    time_limit=7800,
    soft_time_limit=7200,
)
def run_kb_final_review_snapshot_task(run_id: str, force: bool = False):
    from services.background_job_handlers import run_kb_final_review_snapshot_job

    return run_async_in_worker(
        run_kb_final_review_snapshot_job(run_id=run_id, force=force)
    )


@celery_app.task(
    name="background.run_kb_hitl_display_rewrite",
    max_retries=0,
    acks_late=False,
    time_limit=3600,
    soft_time_limit=3300,
)
def run_kb_hitl_display_rewrite_task(run_id: str, gate: str, force: bool = False):
    from services.background_job_handlers import run_kb_hitl_display_rewrite_job

    return run_async_in_worker(
        run_kb_hitl_display_rewrite_job(run_id=run_id, gate=gate, force=force)
    )


@celery_app.task(
    name="background.run_kb_hitl_answer_batch",
    max_retries=0,
    acks_late=False,
    time_limit=7800,
    soft_time_limit=7200,
)
def run_kb_hitl_answer_batch_task(run_id: str, gate: str):
    from services.background_job_handlers import run_kb_hitl_answer_batch_job

    return run_async_in_worker(run_kb_hitl_answer_batch_job(run_id=run_id, gate=gate))


@celery_app.task(
    name="background.run_kb_final_review_display_rewrite",
    max_retries=0,
    acks_late=False,
    time_limit=3600,
    soft_time_limit=3300,
)
def run_kb_final_review_display_rewrite_task(run_id: str, force: bool = False):
    from services.background_job_handlers import run_kb_final_review_display_rewrite_job

    return run_async_in_worker(
        run_kb_final_review_display_rewrite_job(run_id=run_id, force=force)
    )


@celery_app.task(
    name="background.run_kb_final_review_submit",
    max_retries=0,
    acks_late=False,
    time_limit=7800,
    soft_time_limit=7200,
)
def run_kb_final_review_submit_task(run_id: str):
    from services.background_job_handlers import run_kb_final_review_submit_job

    return run_async_in_worker(run_kb_final_review_submit_job(run_id=run_id))


@celery_app.task(
    name="background.run_kb_segment_c",
    max_retries=0,
    acks_late=False,
    time_limit=7800,
    soft_time_limit=7200,
)
def run_kb_segment_c_task(run_id: str, approved_by: Optional[int] = None):
    from knowledge_base.orchestrator.governed_jobs import run_segment_c_job
    return run_async_in_worker(
        run_segment_c_job(run_id=run_id)
    )


@celery_app.task(
    name="background.process_kb_vector_outbox",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
    time_limit=7800,
    soft_time_limit=7200,
)
def process_kb_vector_outbox_task():
    from knowledge_base.governance.vector_outbox_worker import drain_vector_outbox, log_vector_drain_complete

    async def _run():
        result = await drain_vector_outbox()
        for rid in result.get("run_ids") or []:
            log_vector_drain_complete(rid, result)
        return result

    return run_async_in_worker(_run())


@celery_app.task(
    name="agent.plan",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def agent_plan_task(step_id: int):
    result = run_async_in_worker(run_agent_stage_job(step_id, "plan"))
    _enqueue_follow_up_agent_step(result)
    return result


@celery_app.task(
    name="agent.execute",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def agent_execute_task(step_id: int):
    result = run_async_in_worker(run_agent_stage_job(step_id, "execute"))
    _enqueue_follow_up_agent_step(result)
    return result


@celery_app.task(
    name="agent.validate",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def agent_validate_task(step_id: int):
    result = run_async_in_worker(run_agent_stage_job(step_id, "validate"))
    _enqueue_follow_up_agent_step(result)
    return result


@celery_app.task(
    name="agent.repair",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def agent_repair_task(step_id: int):
    result = run_async_in_worker(run_agent_stage_job(step_id, "repair"))
    _enqueue_follow_up_agent_step(result)
    return result


@celery_app.task(
    name="agent.memory",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def agent_memory_task(step_id: int):
    result = run_async_in_worker(run_agent_stage_job(step_id, "memory"))
    _enqueue_follow_up_agent_step(result)
    return result


@celery_app.task(
    name="agent.notify",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def agent_notify_task(step_id: int):
    result = run_async_in_worker(run_agent_stage_job(step_id, "notify"))
    _enqueue_follow_up_agent_step(result)
    return result


@celery_app.task(
    name="background.run_kb_segment_b2",
    max_retries=0,
    acks_late=False,
    time_limit=600,
    soft_time_limit=540,
)
def run_kb_segment_b2_task(run_id: str, changed_record_keys: Optional[list] = None):
    from knowledge_base.orchestrator.governed_jobs import run_segment_b2_job
    return run_async_in_worker(
        run_segment_b2_job(run_id=run_id, changed_record_keys=changed_record_keys)
    )
@celery_app.task(
    name="background.doc_intel_lifecycle",
    max_retries=0,
    time_limit=600,
    soft_time_limit=540,
)
def doc_intel_lifecycle_task():
    """Periodic retention / stale / S3 orphan pass for document intelligence."""
    from config.database import db_manager
    from document_intelligence.lifecycle import run_lifecycle_once
    from document_intelligence.observability import log_phase
    import logging

    log = logging.getLogger(__name__)

    async def _run():
        if db_manager.SessionLocal is None:
            await db_manager.initialize_connection()
        async with db_manager.SessionLocal() as db:
            return await run_lifecycle_once(db)

    log_phase(log, "lifecycle_task_start")
    try:
        result = run_async_in_worker(_run())
        log_phase(
            log,
            "lifecycle_task_done",
            stale_marked=(result or {}).get("stale", {}).get("marked_failed"),
            s3_cleared=(result or {}).get("s3_orphans", {}).get("cleared_keys"),
        )
        return result
    except Exception as exc:  # noqa: BLE001
        log_phase(
            log,
            "lifecycle_task_error",
            error=f"{type(exc).__name__}: {exc}"[:400],
        )
        raise


@celery_app.task(
    name="background.drain_vector_outbox",
    max_retries=0,
    time_limit=600,
    soft_time_limit=540,
)
def drain_vector_outbox_task(batch_size: int = 50, max_batches: int = 10):
    from knowledge_base.governance.vector_outbox_worker import drain_vector_outbox, log_vector_drain_complete

    async def _run():
        result = await drain_vector_outbox(batch_size=batch_size, max_batches=max_batches)
        for rid in result.get("run_ids") or []:
            log_vector_drain_complete(rid, result)
        return result

    return run_async_in_worker(_run())


@celery_app.task(
    name="background.drain_kb_evaluation_reruns",
    max_retries=0,
    time_limit=1800,
    soft_time_limit=1650,
)
def drain_kb_evaluation_reruns_task(batch_size: int = 20):
    from knowledge_base.governance.evaluation_rerun_worker import (
        drain_evaluation_rerun_queue,
    )

    return run_async_in_worker(drain_evaluation_rerun_queue(batch_size=batch_size))


@celery_app.task(
    name="background.metakb_run_sync",
    max_retries=0,
    time_limit=METAKB_SYNC_TIME_LIMIT_SECONDS,
    soft_time_limit=METAKB_SYNC_SOFT_TIME_LIMIT_SECONDS,
)
def metakb_run_sync_task(outbox_id: int):
    import socket

    from metakb.jobs.handlers import run_metakb_outbox_event
    from metakb.observability.step_logger import log_metakb_event

    async def _run() -> dict:
        await log_metakb_event(
            "celery_task_start",
            step="worker.metakb_run_sync",
            outbox_id=int(outbox_id),
            worker_host=socket.gethostname(),
        )
        return await run_metakb_outbox_event(int(outbox_id))

    return run_async_in_worker(_run())


@celery_app.task(
    name="background.metakb_drain_events",
    max_retries=0,
    time_limit=600,
    soft_time_limit=540,
)
def metakb_drain_events_task(batch_size: int | None = None):
    import socket

    from metakb.lifecycle.outbox_drain import drain_metakb_events
    from metakb.observability.step_logger import log_metakb_event

    async def _run() -> dict:
        await log_metakb_event(
            "celery_task_start",
            step="worker.metakb_drain_events",
            batch_size=batch_size,
            worker_host=socket.gethostname(),
        )
        return await drain_metakb_events(batch_size=batch_size)

    return run_async_in_worker(_run())


@celery_app.task(
    name="background.metakb_claim_due_runs",
    max_retries=0,
    time_limit=300,
    soft_time_limit=270,
)
def metakb_claim_due_runs_task():
    from metakb.scheduler.due_runs import claim_due_runs_standalone

    return run_async_in_worker(claim_due_runs_standalone())


@celery_app.task(
    name="background.metakb_recover_runs",
    max_retries=0,
    time_limit=300,
    soft_time_limit=270,
)
def metakb_recover_runs_task():
    import logging

    from metakb.jobs.recovery import recover_stale_metakb_runs
    from metakb.storage.platform_db_lock import is_platform_db_lock_contention

    try:
        return run_async_in_worker(recover_stale_metakb_runs())
    except Exception as exc:
        if is_platform_db_lock_contention(exc):
            logging.getLogger(__name__).warning(
                "MetaKB recovery sweep aborted due to platform DB lock contention: %s",
                exc,
            )
            return {
                "recovered": 0,
                "requeued": 0,
                "cancelled": 0,
                "lock_contention": True,
            }
        raise
