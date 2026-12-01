from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Dict, Optional


class PipelineCancelledError(Exception):
    """Raised inside the KB worker when kb_cancel_requested:{company} is found in Redis."""

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from config.database import db_manager
from models import AgentRun, AgentStep, Connection, User
from services.agent_pipeline_service import (
    build_agent_stage_placeholder_result,
    create_agent_event,
    dump_json,
    get_next_agent_stage,
    get_agent_stage_queue,
    utcnow,
)
from services.cache import redis_manager
from services.chart_refresh_dispatch import release_chart_refresh_dispatch_lock
from services.chart_refresh import process_scheduled_chart_refresh
from services.connection_metadata_service import (
    refresh_connection_table_metadata_from_source,
)
from services.runtime_settings import refresh_runtime_settings_cache
from services.agent_stages import PIPELINE_STAGE_HANDLERS

logger = logging.getLogger(__name__)


async def ensure_background_task_runtime() -> None:
    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    await refresh_runtime_settings_cache()

    if not redis_manager.redis_client:
        await redis_manager.connect()


async def run_chart_refresh_job(chart_id: int):
    await ensure_background_task_runtime()
    try:
        return await process_scheduled_chart_refresh(chart_id)
    finally:
        await release_chart_refresh_dispatch_lock(
            redis_manager.redis_client,
            chart_id,
        )


async def run_report_email_job(schedule_id: int, triggered_at_iso: str):
    await ensure_background_task_runtime()
    from services.scheduled_tasks import process_scheduled_report_email

    return await process_scheduled_report_email(
        schedule_id,
        triggered_at=datetime.fromisoformat(triggered_at_iso),
    )


async def run_dashboard_email_job(schedule_id: int, triggered_at_iso: str):
    await ensure_background_task_runtime()
    from services.scheduled_tasks import process_scheduled_dashboard_email

    return await process_scheduled_dashboard_email(
        schedule_id,
        triggered_at=datetime.fromisoformat(triggered_at_iso),
    )


async def run_connection_schema_refresh_job(
    connection_id: int,
    connection_user_id: int,
    request_id: Optional[str] = None,
) -> dict:
    from core.maven_db_guard import (
        MavenDBAccessRestrictedError,
        build_maven_db_restricted_job_result,
    )

    await ensure_background_task_runtime()
    if request_id:
        from services.schema_refresh_jobs import update_schema_refresh_job
        await update_schema_refresh_job(
            request_id,
            status="running",
            progress_percent=10,
            message="Reading source schema and comparing metadata.",
        )

    try:
        async with db_manager.SessionLocal() as refresh_db:
            user_result = await refresh_db.execute(
                select(User).where(User.id == connection_user_id)
            )
            user = user_result.scalar_one_or_none()
            if user is None:
                result = {
                    "status": "missing_owner",
                    "connection_id": connection_id,
                    "user_id": connection_user_id,
                }
                if request_id:
                    await update_schema_refresh_job(
                        request_id,
                        status="failed",
                        progress_percent=100,
                        message="Schema refresh failed because the connection owner is missing.",
                        result=result,
                        error="missing_owner",
                    )
                return result

            connection_result = await refresh_db.execute(
                select(Connection).where(
                    Connection.id == connection_id,
                    Connection.is_deleted == 0,
                    Connection.isConnected == 1,
                )
            )
            connection = connection_result.scalar_one_or_none()
            if connection is None:
                result = {
                    "status": "skipped_inactive",
                    "connection_id": connection_id,
                    "user_id": connection_user_id,
                }
                if request_id:
                    await update_schema_refresh_job(
                        request_id,
                        status="skipped",
                        progress_percent=100,
                        message="Schema refresh skipped because the connection is inactive.",
                        result=result,
                    )
                return result

            try:
                refresh_result = await refresh_connection_table_metadata_from_source(
                    refresh_db,
                    user=user,
                    connection=connection,
                    refresh_recommendations=True,
                )
            except MavenDBAccessRestrictedError:
                logger.info(
                    "Connection schema refresh restricted in worker connection_id=%s user_id=%s",
                    connection_id,
                    connection_user_id,
                )
                result = build_maven_db_restricted_job_result(
                    connection_id=connection_id,
                    user_id=connection_user_id,
                )
                if request_id:
                    await update_schema_refresh_job(
                        request_id,
                        status="restricted",
                        progress_percent=100,
                        message="Schema refresh is restricted by the connection access policy.",
                        result=result,
                    )
                return result

            from jev_nlsql.onboarding import retry_failed_jev_schema_snapshot

            jev_snapshot = refresh_result.get("jev_snapshot") or {}
            if jev_snapshot.get("status") == "failed":
                retry_result = await retry_failed_jev_schema_snapshot(
                    refresh_db,
                    connection=connection,
                    user_id=connection_user_id,
                )
                if retry_result.get("status") == "ready":
                    jev_snapshot = retry_result

            result = {
                "status": "refreshed" if refresh_result.get("schema_changed") else "unchanged",
                "connection_id": connection_id,
                "user_id": connection_user_id,
                "schema_changed": bool(refresh_result.get("schema_changed")),
                "schema_source": refresh_result.get("schema_source"),
                "table_count": len(refresh_result.get("tables", [])),
                "jev_snapshot": jev_snapshot,
            }
            if request_id:
                await update_schema_refresh_job(
                    request_id,
                    status="completed",
                    progress_percent=100,
                    message="Schema refresh completed.",
                    result=result,
                )
            return result
    except Exception as exc:
        if request_id:
            await update_schema_refresh_job(
                request_id,
                status="failed",
                progress_percent=100,
                message="Schema refresh failed.",
                error=str(exc),
            )
        raise
    finally:
        if request_id:
            from services.schema_refresh_jobs import release_schema_refresh_job
            await release_schema_refresh_job(connection_id, request_id)


async def run_agent_stage_job(step_id: int, stage_key: str) -> dict:
    await ensure_background_task_runtime()

    async with db_manager.SessionLocal() as db:
        step_result = await db.execute(
            select(AgentStep)
            .options(selectinload(AgentStep.run))
            .where(AgentStep.id == step_id)
        )
        step = step_result.scalar_one_or_none()
        if step is None:
            return {
                "status": "missing_step",
                "step_id": step_id,
                "stage_key": stage_key,
            }

        run = step.run
        if run is None:
            return {
                "status": "missing_run",
                "step_id": step_id,
                "stage_key": stage_key,
            }

        if step.stage_key != stage_key:
            return {
                "status": "stage_mismatch",
                "step_id": step_id,
                "expected_stage": step.stage_key,
                "received_stage": stage_key,
            }

        if step.status == "completed":
            next_step_result = await db.execute(
                select(AgentStep).where(
                    AgentStep.run_id == run.id,
                    AgentStep.step_order == (step.step_order or 0) + 1,
                )
            )
            next_step = next_step_result.scalar_one_or_none()
            return {
                "status": "already_completed",
                "run_id": run.id,
                "step_id": step_id,
                "stage_key": stage_key,
                "next_stage": next_step.stage_key if next_step else None,
                "next_step_id": next_step.id if next_step else None,
            }

        start_time = utcnow()
        step.attempt_count = (step.attempt_count or 0) + 1
        step.status = "running"
        step.started_at = step.started_at or start_time
        run.status = "running"
        run.current_stage = stage_key
        run.started_at = run.started_at or start_time
        await create_agent_event(
            db,
            run=run,
            step=step,
            actor_type="system",
            event_type="step_started",
            message=f"{stage_key} stage started",
            payload={"attempt_count": step.attempt_count},
        )
        await db.commit()

        next_stage = get_next_agent_stage(stage_key)

        # Route to a real pipeline handler if one is registered; else use placeholder.
        handler = PIPELINE_STAGE_HANDLERS.get(run.pipeline_key, {}).get(stage_key)
        if handler:
            result_payload = await handler(run, step)
            # Ensure standard bookkeeping fields are present.
            result_payload.setdefault("run_id", run.id)
            result_payload.setdefault("step_id", step.id)
            result_payload.setdefault("stage_key", stage_key)
            result_payload.setdefault("status", "completed")
            result_payload.setdefault("pipeline_key", run.pipeline_key)
            result_payload.setdefault("next_stage", next_stage)
        else:
            result_payload = build_agent_stage_placeholder_result(
                run=run,
                step=step,
                next_stage=next_stage,
            )

        completion_time = utcnow()

        try:
            step.status = "completed"
            step.completed_at = completion_time
            step.result_json = dump_json(result_payload, default={})

            await create_agent_event(
                db,
                run=run,
                step=step,
                actor_type="system",
                event_type="step_completed",
                message=f"{stage_key} stage completed",
                payload=result_payload,
            )

            if next_stage:
                next_step = AgentStep(
                    run_id=run.id,
                    company_code=run.company_code,
                    step_key=next_stage,
                    stage_key=next_stage,
                    queue_name=get_agent_stage_queue(next_stage),
                    status="queued",
                    step_order=(step.step_order or 0) + 1,
                    attempt_count=0,
                    max_attempts=step.max_attempts or 3,
                    input_json=dump_json(
                        {
                            "upstream_step_id": step.id,
                            "upstream_stage": stage_key,
                            "upstream_result": result_payload,
                        },
                        default={},
                    ),
                    result_json=dump_json({}, default={}),
                    error_json=dump_json({}, default={}),
                    scheduled_at=completion_time,
                )
                db.add(next_step)
                await db.flush()

                run.status = "queued"
                run.current_stage = next_stage
                await create_agent_event(
                    db,
                    run=run,
                    step=next_step,
                    actor_type="system",
                    event_type="step_enqueued",
                    message=f"{next_stage} stage queued",
                    payload={"queue_name": next_step.queue_name},
                )
                await db.commit()

                return {
                    "status": "completed",
                    "run_id": run.id,
                    "step_id": step.id,
                    "stage_key": stage_key,
                    "next_stage": next_stage,
                    "next_step_id": next_step.id,
                }

            run.status = "completed"
            run.current_stage = stage_key
            run.completed_at = completion_time
            run.output_json = dump_json(
                {
                    "status": "completed",
                    "final_stage": stage_key,
                    "completed_step_id": step.id,
                    "pipeline_key": run.pipeline_key,
                },
                default={},
            )
            completion_payload = {
                "final_stage": stage_key,
                "completed_step_id": step.id,
            }
            await create_agent_event(
                db,
                run=run,
                actor_type="system",
                event_type="run_completed",
                message="Agent run completed",
                payload=completion_payload,
            )
            await db.commit()
            return {
                "status": "completed",
                "run_id": run.id,
                "step_id": step.id,
                "stage_key": stage_key,
                "next_stage": None,
                "next_step_id": None,
            }
        except Exception as exc:
            await db.rollback()

            failure_time = utcnow()
            rerun = await db.get(AgentRun, run.id)
            rerun_step = await db.get(AgentStep, step.id)
            if rerun is not None and rerun_step is not None:
                error_payload = {
                    "stage_key": stage_key,
                    "error": str(exc),
                }
                rerun.status = "failed"
                rerun.current_stage = stage_key
                rerun.error_json = dump_json(error_payload, default={})
                rerun_step.status = "failed"
                rerun_step.completed_at = failure_time
                rerun_step.error_json = dump_json(error_payload, default={})
                await create_agent_event(
                    db,
                    run=rerun,
                    step=rerun_step,
                    actor_type="system",
                    event_type="step_failed",
                    message=f"{stage_key} stage failed",
                    payload=error_payload,
                )
                await db.commit()
            raise


async def run_kb_pipeline_job(
    company_code: str,
    user_id: int,
    connection_id: Optional[int],
    ddl_content: str,
    sop_content: str,
    doc_context_data: Optional[dict] = None,
    sop_doc_hashes: Optional[Dict[str, str]] = None,
) -> dict:
    """
    Execute the full 13-agent LangGraph KB pipeline inside a Celery worker.

    Progress events are published to Redis pub/sub so the API container can
    relay them to the browser via SSE without the pipeline running on the
    user-facing container.
    """
    await ensure_background_task_runtime()

    _lock_key = f"kb_pipeline_lock:{company_code}"
    _running_key = f"kb_pipeline_running:{company_code}"

    from knowledge_base.orchestrator.run_smart_pipeline import run_smart_pipeline
    from knowledge_base.storage.artifact_store import upsert_kb_artifact, upsert_pipeline_progress
    from knowledge_base.kb_logger import get_kb_run_logger, close_kb_run_logger
    from services.kb_pipeline_pubsub import publish_kb_event

    redis_client = redis_manager.redis_client
    start_time = utcnow()
    import time as _time_pipeline
    _pipeline_start = _time_pipeline.time()

    logger.info("KB pipeline started  company=%s  connection=%s  user=%s", company_code, connection_id, user_id)

    # ── Worker-level deduplication ─────────────────────────────────────────
    # The dispatcher's Redis NX lock prevents duplicate dispatches but can be
    # bypassed when Redis is unavailable at dispatch time, leaving multiple
    # jobs in the RabbitMQ queue.  A second NX key acquired HERE ensures only
    # the first worker to execute wins; subsequent workers skip rather than
    # running the full pipeline in parallel.
    if redis_client is not None:
        running_acquired = await redis_client.set(
            _running_key, "1", nx=True, ex=3600
        )
        if not running_acquired:
            logger.warning(
                "run_kb_pipeline_job: duplicate execution skipped for company=%s"
                " — another worker is already running this pipeline",
                company_code,
            )
            return {"status": "skipped_duplicate", "company_code": company_code}

    # ── Database-level deduplication ───────────────────────────────────────
    # The Redis lock is skipped entirely when Redis is unreachable, so with
    # Redis down two workers could run the full 13-agent pipeline for the
    # same company concurrently -- double-indexing into Qdrant and
    # double-writing the pipeline artifacts. The artifact row's
    # `started_at` is a durable marker, so it does not depend on Redis.
    from services.kb_pipeline_claim import claim_kb_pipeline

    if not await claim_kb_pipeline(
        db, company_code=company_code, connection_id=connection_id
    ):
        logger.warning(
            "run_kb_pipeline_job: duplicate execution skipped for company=%s"
            " — another worker is already running this pipeline (db guard)",
            company_code,
        )
        return {"status": "skipped_duplicate", "company_code": company_code}

    # ── Dedicated KB run logger ────────────────────────────────────────────
    # Uses a named logger (propagate=False, DEBUG level) so the root logger's
    # WARNING filter never silences our messages.
    # redis_client is passed so every line is also pushed to Redis, making
    # worker-container logs visible from the API container via GET /kb/logs.
    kb_log = get_kb_run_logger(
        company_code=company_code,
        run_id=f"conn{connection_id or 0}",
        redis_client=redis_client,
    )
    kb_log.info("WORKER START  company=%s  connection_id=%s  user_id=%s",
                company_code, connection_id, user_id)
    kb_log.info(
        "INPUT SUMMARY  ddl_len=%d  sop_len=%d  has_create_table=%s",
        len(ddl_content), len(sop_content),
        bool(ddl_content and "CREATE TABLE" in ddl_content.upper()),
    )
    if ddl_content:
        kb_log.info("DDL PREVIEW (first 500 chars): %r", ddl_content[:500])
    else:
        kb_log.warning("DDL IS EMPTY — pipeline will halt at Agent 0!")

    # Percent checkpoints keyed by (event_type, agent_name) — mirrors
    # _KB_STAGE_PERCENT in kb_creator.py so the DB-backed polling endpoint
    # reflects live progress even when no SSE client is connected. Both
    # agent_start and agent_complete carry a percent so the bar advances
    # incrementally during long agents (e.g. 122s on agent10) instead of
    # idling at the previous agent's completion percent.
    _AGENT_PERCENT = {
        ("agent_start",    "agent0"):                12,
        ("agent_complete", "agent0"):                16,
        ("agent_start",    "agent1"):                17,
        ("agent_complete", "agent1"):                23,
        ("agent_start",    "agent2"):                24,
        ("agent_complete", "agent2"):                30,
        ("agent_start",    "agent3"):                31,
        ("agent_complete", "agent3"):                37,
        ("agent_start",    "graph_builder_temp"):    38,
        ("agent_complete", "graph_builder_temp"):    41,
        ("agent_start",    "table_recommendations"): 42,
        ("agent_complete", "table_recommendations"): 44,
        ("agent_start",    "agent4"):                44,
        ("agent_complete", "agent4"):                47,
        ("agent_start",    "agent5"):                44,
        ("agent_complete", "agent5"):                50,
        ("agent_start",    "agent6"):                44,
        ("agent_complete", "agent6"):                53,
        ("agent_start",    "agent7"):                44,
        ("agent_complete", "agent7"):                56,
        ("agent_start",    "agent8"):                44,
        ("agent_complete", "agent8"):                59,
        ("agent_start",    "agent9"):                44,
        ("agent_complete", "agent9"):                62,
        ("agent_start",    "agent10"):               63,
        ("agent_complete", "agent10"):               70,
        ("agent_start",    "agent12"):               71,
        ("agent_complete", "agent12"):               77,
        ("agent_start",    "graph_persist_final"):   78,
        ("agent_complete", "graph_persist_final"):   82,
        ("agent_start",    "kb_persist_final"):      83,
        ("agent_complete", "kb_persist_final"):      88,
    }
    _step_counter = [0]
    _last_percent = [0]

    # Sub-ranges for non-LangGraph phases that emit agent_progress events.
    # Qdrant storage runs after kb_persist_final (93%) and ends just before "done" (100%).
    _SUBRANGE_PERCENT = {
        "gemini_embed":  (94, 97),
        "qdrant_upsert": (97, 99),
    }

    async def _progress_callback(evt: dict) -> None:
        _step_counter[0] += 1
        event_type = evt.get("event", "")
        agent_name = evt.get("agent", "")
        elapsed = evt.get("elapsed")
        batch_done = evt.get("batch_done", 0)
        batch_total = evt.get("batch_total", 0)

        # Log all progress events
        if event_type == "agent_progress":
            logger.debug(f"WORKER_AGENT_PROGRESS company={company_code} agent={agent_name} batch={batch_done}/{batch_total} step={_step_counter[0]}")
        elif event_type == "agent_start":
            print(f"[WORKER_PROGRESS] agent_start: {agent_name}")
            logger.info(f"WORKER_AGENT_START company={company_code} agent={agent_name} step={_step_counter[0]}")
        elif event_type == "agent_complete":
            print(f"[WORKER_PROGRESS] agent_complete: {agent_name} (elapsed={elapsed}s)")
            logger.info(f"WORKER_AGENT_COMPLETE company={company_code} agent={agent_name} elapsed={elapsed}s step={_step_counter[0]}")

        # Write to KB_run_logs.txt (and Redis mirror)
        kb_log.info(
            "PIPELINE EVENT  step=%02d  event=%-16s  agent=%-25s  elapsed=%s",
            _step_counter[0], event_type, agent_name,
            f"{elapsed:.3f}s" if elapsed is not None else "—",
        )
        logger.info(
            "PIPELINE EVENT  step=%d  event=%s  agent=%s  elapsed=%s",
            _step_counter[0], event_type, agent_name, elapsed,
        )

        # Agent 0 verbose summary — log trigger decisions + sop_flags after complete
        if event_type == "agent_complete" and agent_name == "agent0":
            cm = evt.get("capabilitymap") or {}
            print(f"[AGENT0_CALLBACK] capabilitymap present={bool(cm)} keys={list(cm.keys()) if cm else []}", flush=True)
            if cm:
                msg_cap = (
                    f"AGENT0 CAPABILITY  ddl_valid={cm.get('ddl_valid')!s:<5}  "
                    f"has_sop={cm.get('has_sop')!s:<5}  "
                    f"sop_chars={cm.get('sop_chars', 0)}  "
                    f"sop_chunks={cm.get('sop_chunk_count', 0)}"
                )
                kb_log.info(msg_cap)
                print(f"[AGENT0_CALLBACK] {msg_cap}", flush=True)

                triggers = cm.get("trigger_decisions", {})
                triggered = [k for k, v in triggers.items() if v]
                skipped   = [k for k, v in triggers.items() if not v]

                msg_trig = f"AGENT0 TRIGGERED   {('  '.join(triggered)) or '(none)'}"
                kb_log.info(msg_trig)
                print(f"[AGENT0_CALLBACK] {msg_trig}", flush=True)

                if skipped:
                    msg_skip = f"AGENT0 SKIPPED     {'  '.join(skipped)}"
                    kb_log.info(msg_skip)
                    print(f"[AGENT0_CALLBACK] {msg_skip}", flush=True)

                sop_flags = cm.get("sop_flags", {})
                if sop_flags:
                    flags_str = "  ".join(f"{k}={'Y' if v else 'N'}" for k, v in sop_flags.items())
                    msg_flags = f"AGENT0 SOP_FLAGS   {flags_str}"
                    kb_log.info(msg_flags)
                    print(f"[AGENT0_CALLBACK] {msg_flags}", flush=True)
            else:
                kb_log.warning("AGENT0 CAPABILITY  capabilitymap missing from event — pipeline node may not have injected it")
                print("[AGENT0_CALLBACK] WARNING: capabilitymap missing from agent_complete event", flush=True)

        # Enrich the event with percent so SSE clients don't have to recompute it.
        percent = _AGENT_PERCENT.get((event_type, agent_name), 0)

        # For agent_progress events, interpolate between agent_start and agent_complete percent
        # so the bar moves smoothly within long-running parallel agents (4/5/6) and within
        # the Qdrant storage sub-phases (gemini_embed / qdrant_upsert).
        if event_type == "agent_progress":
            batch_done = evt.get("batch_done") or 0
            batch_total = evt.get("batch_total") or 0
            if agent_name in _SUBRANGE_PERCENT:
                p_start, p_end = _SUBRANGE_PERCENT[agent_name]
            else:
                p_start = _AGENT_PERCENT.get(("agent_start", agent_name), 0)
                p_end = _AGENT_PERCENT.get(("agent_complete", agent_name), p_start)
            if batch_total > 0 and p_end > p_start:
                fraction = max(0.0, min(1.0, batch_done / batch_total))
                percent = int(round(p_start + fraction * (p_end - p_start)))

        if percent:
            _last_percent[0] = percent
            evt = {**evt, "percent": percent, "step": _step_counter[0]}

        await publish_kb_event(redis_client, company_code, evt)

        # Write intermediate progress to DB so /kb/pipeline-status reflects
        # live state even when no SSE client is connected.
        if percent and event_type in ("agent_start", "agent_complete", "agent_progress"):
            try:
                async with db_manager.SessionLocal() as _prog_db:
                    await upsert_pipeline_progress(
                        _prog_db,
                        company_code,
                        connection_id or 0,
                        status="running",
                        percent=percent,
                        step=_step_counter[0],
                    )
            except Exception as _pe:
                logger.warning("run_kb_pipeline_job: progress upsert failed: %s", _pe)

        # Check for a cancel request set by POST /kb/pipeline-cancel or force=True restart.
        # Only poll on meaningful boundaries (not every agent_progress tick) to keep Redis
        # load low while still stopping within one agent of the request.
        if event_type in ("agent_start", "agent_complete") and redis_client is not None:
            import time as _time_module
            _flag_check_start = _time_module.time()
            try:
                _cancel_flag = await redis_client.get(f"kb_cancel_requested:{company_code}")
                _flag_check_latency = (_time_module.time() - _flag_check_start) * 1000
                if _cancel_flag:
                    await redis_client.delete(f"kb_cancel_requested:{company_code}")
                    print(f"\n[WORKER_CANCEL] FLAG DETECTED at {event_type}/{agent_name} percent={percent}")
                    logger.critical(f"WORKER_CANCEL_FLAG_DETECTED company={company_code} event={event_type} agent={agent_name} percent={percent} redis_latency_ms={_flag_check_latency:.2f}")
                    kb_log.critical(
                        "CANCEL REQUESTED  company=%s  at_event=%s/%s  percent=%d  redis_latency_ms=%.2f",
                        company_code, event_type, agent_name, percent, _flag_check_latency,
                    )
                    await publish_kb_event(
                        redis_client,
                        company_code,
                        {
                            "event": "cancelled",
                            "status": "cancelled",
                            "percent": percent,
                            "agent": agent_name,
                            "label": f"Pipeline cancelled at {percent}%",
                        },
                    )
                    print(f"[WORKER_CANCEL] SSE event published from worker")
                    logger.critical(f"WORKER_CANCEL_EXCEPTION_RAISING company={company_code}")
                    raise PipelineCancelledError(
                        f"Cancelled at {event_type}/{agent_name} ({percent}%)"
                    )
                else:
                    logger.debug(f"WORKER_CANCEL_FLAG_CHECK_CLEAR company={company_code} event={event_type} agent={agent_name} redis_latency_ms={_flag_check_latency:.2f}")
            except PipelineCancelledError:
                logger.critical(f"WORKER_CANCEL_EXCEPTION_CAUGHT company={company_code} event={event_type}")
                raise
            except Exception as _cf:
                logger.error(f"WORKER_CANCEL_FLAG_CHECK_FAILED company={company_code} error={_cf}")
                logger.debug("run_kb_pipeline_job: cancel-flag check failed (non-fatal): %s", _cf)

    # Mark running in DB so the API polling endpoint shows correct status.
    async with db_manager.SessionLocal() as _db:
        await upsert_pipeline_progress(
            _db,
            company_code,
            connection_id or 0,
            status="running",
            percent=0,
            step=0,
            started_at=start_time,
        )

    try:
        # Load user and connection in a short-lived session that closes before
        # the pipeline starts, so we don't hold a DB connection for the full
        # 10+ minute pipeline duration.
        async with db_manager.SessionLocal() as _load_db:
            user_result = await _load_db.execute(select(User).where(User.id == user_id))
            user = user_result.scalar_one_or_none()

            connection = None
            if connection_id:
                conn_result = await _load_db.execute(
                    select(Connection).where(Connection.id == connection_id)
                )
                connection = conn_result.scalar_one_or_none()

        # Pipeline runs without a caller-supplied session; TABLE_RECOMMENDER_NODE
        # opens its own short-lived session internally when needed.
        #
        # The 13-agent KB state is huge (often >60MB on big schemas) — well over
        # LangSmith's 26MB upload limit. Disable tracing for the KB pipeline run
        # only; other LangChain calls in the worker still trace normally.
        try:
            from langsmith import tracing_context
            _tracing_ctx = tracing_context(enabled=False)
        except Exception:
            from contextlib import nullcontext
            _tracing_ctx = nullcontext()

        # Reconstruct DocContext from the JSON-safe dict passed through the queue
        doc_context = None
        if doc_context_data:
            try:
                from knowledge_base.doc_context_extractor import DocContext
                doc_context = DocContext(**doc_context_data)
                kb_log.info(
                    "DOC_CONTEXT received: %d relationships, %d table descriptions, %d col-hint tables, sources=%s",
                    len(doc_context.relationships), len(doc_context.table_descriptions),
                    len(doc_context.column_hints), doc_context.source_docs,
                )
                print(f"[KB_WORKER] doc_context reconstructed: {len(doc_context.relationships)} rels, "
                      f"{len(doc_context.table_descriptions)} table descs, {len(doc_context.column_hints)} col-hint tables")
            except Exception as _dce:
                logger.warning("run_kb_pipeline_job: could not reconstruct DocContext (non-fatal): %s", _dce)
                print(f"[KB_WORKER] WARNING: could not reconstruct DocContext (non-fatal): {_dce}")
        else:
            kb_log.info("DOC_CONTEXT not provided — pipeline runs without doc enrichment")
            print("[KB_WORKER] No doc_context_data — pipeline runs without doc enrichment")

        with _tracing_ctx:
            result = await run_smart_pipeline(
                ddl=ddl_content,
                sop=sop_content,
                doc_context=doc_context,
                user=user,
                connection=connection,
                connection_id=connection_id,
                company_code=company_code,
                db=None,
                sop_doc_hashes=sop_doc_hashes,
                progress_callback=_progress_callback,
            )

        # ── Granular result logging ────────────────────────────────────────
        _timings = result.get("_agent_timings") or {}
        _capmap  = result.get("capabilitymap") or {}
        kb_log.info(
            "PIPELINE RESULT  halt=%s  error=%r  tables=%d  columns=%d  "
            "relationships=%d  metrics=%d  kpis=%d  knowledgebase=%d  issueslog=%d",
            result.get("halt"),
            result.get("error"),
            len(result.get("tables") or []),
            len(result.get("columns") or []),
            len(result.get("relationships") or []),
            len(result.get("metrics") or []),
            len(result.get("kpis") or []),
            len(result.get("knowledgebase") or []),
            len(result.get("issueslog") or []),
        )
        if _timings:
            kb_log.info("AGENT TIMINGS: %s",
                        {k: f"{v:.2f}s" for k, v in sorted(_timings.items())})
        if _capmap:
            kb_log.info(
                "CAPABILITY MAP  confidence=%.3f  halt=%s  triggers=%s  merged=%s",
                _capmap.get("overall_confidence", 0),
                result.get("halt"),
                {k: v for k, v in (_capmap.get("trigger_decisions") or {}).items() if v},
                _capmap.get("merged_scores") or {},
            )
        logger.info(
            "PIPELINE RESULT  halt=%s  error=%r  tables=%d  columns=%d  relationships=%d  "
            "metrics=%d  kpis=%d  knowledgebase=%d  issueslog=%d  timings=%s",
            result.get("halt"),
            result.get("error"),
            len(result.get("tables") or []),
            len(result.get("columns") or []),
            len(result.get("relationships") or []),
            len(result.get("metrics") or []),
            len(result.get("kpis") or []),
            len(result.get("knowledgebase") or []),
            len(result.get("issueslog") or []),
            _timings,
        )

        completion_time = utcnow()
        knowledgebase = result.get("knowledgebase") or []
        issueslog = result.get("issueslog") or []
        agent_timings = result.get("_agent_timings") or {}
        total_time = round(sum(agent_timings.values()), 3)

        # Re-inject user-defined KB records so they survive the pipeline overwrite.
        # Pipeline records are the base; user-defined wins on inputhash collision.
        try:
            from knowledge_base.storage.artifact_store import load_kb_records_db
            async with db_manager.SessionLocal() as _merge_db:
                existing_records = await load_kb_records_db(_merge_db, company_code, connection_id or 0)
            user_defined = [r for r in existing_records if r.get("sourceagent") == "user_defined"]
            if user_defined:
                pipeline_map = {r["inputhash"]: r for r in knowledgebase if r.get("inputhash")}
                for ur in user_defined:
                    ih = ur.get("inputhash")
                    if ih:
                        pipeline_map[ih] = ur
                no_hash = [r for r in knowledgebase if not r.get("inputhash")]
                knowledgebase = list(pipeline_map.values()) + no_hash
                result["knowledgebase"] = knowledgebase
                logger.info(
                    "run_kb_pipeline_job: merged %d user-defined records into pipeline output company=%s",
                    len(user_defined), company_code,
                )
        except Exception as _merge_err:
            logger.warning("run_kb_pipeline_job: user-defined join merge failed (non-fatal): %s", _merge_err)

        # ── Rejection detail ────────────────────────────────────────────────────────
        # Relay every Agent-12 rejection reason into KB_run_logs.txt via kb_log.
        if issueslog:
            kb_log.warning(
                "REJECTION SUMMARY  count=%d  (from Agent 12 schema validation)",
                len(issueslog),
            )
            _rej_groups: dict = {}
            for _idx, _rej in enumerate(issueslog, start=1):
                _rtype  = _rej.get("type", "unknown")
                _rid    = _rej.get("id", "?") or _rej.get("inputhash", "?")
                _src    = _rej.get("sourceagent", "?")
                _err    = _rej.get("_validation_error", "unknown error")
                _vtype  = _rej.get("_validation_type", "schema")
                kb_log.warning(
                    "  [REJECTED %03d] type=%-16s  sourceagent=%-8s  validation_type=%s  "
                    "id=%s  reason=%s",
                    _idx, _rtype, _src, _vtype, _rid, _err,
                )
                _gk = f"{_rtype} → {_err}"
                _rej_groups.setdefault(_gk, []).append(str(_rid))

            kb_log.warning("REJECTION GROUPS (sorted by count desc):")
            for _gk, _ids in sorted(_rej_groups.items(), key=lambda x: -len(x[1])):
                _sample = _ids[:5]
                _more = len(_ids) - len(_sample)
                _sample_str = ", ".join(_sample) + (f" …+{_more} more" if _more else "")
                kb_log.warning(
                    "  • %-60s  count=%d  ids=[%s]", _gk, len(_ids), _sample_str
                )
        else:
            kb_log.info("REJECTION SUMMARY  count=0  all records passed schema validation")

        if result.get("halt"):
            kb_log.warning(
                "PIPELINE HALTED  reason=%r  company=%s  connection_id=%s",
                result.get("error", "unknown"), company_code, connection_id,
            )
            logger.warning(
                "run_kb_pipeline_job: pipeline halted — reason=%r company=%s connection=%s",
                result.get("error", "unknown"),
                company_code,
                connection_id,
            )

        # run_smart_pipeline returns {} for no-op (no DDL or SOP changes).
        # Calling upsert_kb_artifact with an empty result would overwrite graph_data and
        # kb_records with empty values, destroying the existing artifact. Skip both the
        # Qdrant store and the artifact upsert when the pipeline did nothing.
        # run_smart_pipeline returns {} (falsy) for no-op only. Fresh runs return the full
        # LangGraph state dict (many keys, truthy) but never set pipeline_mode, so
        # checking pipeline_mode would wrongly treat fresh runs as no-ops.
        _is_noop = not result
        if _is_noop:
            kb_log.info(
                "run_kb_pipeline_job: NO-OP — pipeline returned empty result, "
                "skipping Qdrant store and artifact upsert to preserve existing data"
            )
            logger.info(
                "run_kb_pipeline_job: no-op — skipping upsert for company=%s connection=%s",
                company_code, connection_id,
            )
            store_result = {}
            collection_stats = {}
        else:
            # Store embeddings in Qdrant (same as was done inline in the SSE endpoint).
            try:
                from knowledge_base.storage.qdrant_kb_store import (
                    get_kb_collection_stats,
                    store_kb_records,
                    GeminiEmbeddingFatalError,
                )
                store_result = await store_kb_records(
                    knowledgebase,
                    company_code=company_code,
                    connection_id=connection_id,
                    progress_callback=_progress_callback,
                    kb_run_logger=kb_log,
                )
                collection_stats = await get_kb_collection_stats(company_code, connection_id)
                logger.info(
                    "run_kb_pipeline_job: Qdrant stored %d records for company=%s",
                    store_result.get("stored_records", 0),
                    company_code,
                )
            except GeminiEmbeddingFatalError:
                raise
            except Exception as _qe:
                logger.warning("run_kb_pipeline_job: Qdrant store failed (non-fatal): %s", _qe)
                store_result = {}
                collection_stats = {}

        async with db_manager.SessionLocal() as _db:
            if not _is_noop:
                await upsert_kb_artifact(_db, company_code, connection_id or 0, result)
        if not _is_noop:
            from services.feedback_graph import reconcile_feedback_joins_after_rebuild
            await reconcile_feedback_joins_after_rebuild(
                company_code,
                connection_id or 0,
            )

        async with db_manager.SessionLocal() as _db:
            await upsert_pipeline_progress(
                _db,
                company_code,
                connection_id or 0,
                status="complete",
                percent=100,
                step=18,
                completed_at=completion_time,
            )

        # Send completion email — fetch fresh user for email address.
        try:
            async with db_manager.SessionLocal() as _db:
                user_for_email_result = await _db.execute(
                    select(User).where(User.id == user_id)
                )
                user_for_email = user_for_email_result.scalar_one_or_none()
            if user_for_email:
                recipient = (
                    getattr(user_for_email, "notification_email", None)
                    or getattr(user_for_email, "email", None)
                )
                if recipient:
                    from services.email import send_kb_ready_email
                    await send_kb_ready_email(
                        recipient_email=recipient,
                        user_name=getattr(user_for_email, "name", None)
                            or getattr(user_for_email, "username", None)
                            or "there",
                        total_records=len(knowledgebase),
                    )
        except Exception as _ee:
            logger.warning("run_kb_pipeline_job: email notification failed (non-fatal): %s", _ee)

        await publish_kb_event(
            redis_client,
            company_code,
            {
                "event": "done",
                "status": "complete",
                "record_count": len(knowledgebase),
                "rejected_count": len(issueslog),
                "total_pipeline_seconds": total_time,
                "validation_summary": result.get("validation_summary") or {},
                "qdrant_stored": store_result.get("stored_records", 0),
                "qdrant_failed": store_result.get("failed_records", 0),
                "halt_reason": result.get("error") if result.get("halt") else None,
            },
        )
        kb_log.info(
            "PIPELINE COMPLETE  records=%d  rejected=%d  qdrant_stored=%d  "
            "qdrant_failed=%d  total_time=%.2fs",
            len(knowledgebase), len(issueslog),
            store_result.get("stored_records", 0),
            store_result.get("failed_records", 0),
            total_time,
        )
        logger.info(
            "run_kb_pipeline_job: completed company=%s connection=%s",
            company_code,
            connection_id,
        )
        try:
            from nlsql.agent_core.kb_health import invalidate_cache
            invalidate_cache(company_code, connection_id)
        except Exception:
            pass

        logger.info(
            "KB pipeline completed  company=%s  connection=%s  duration=%.1fs",
            company_code, connection_id, _time_pipeline.time() - _pipeline_start,
        )
        return {"status": "completed", "company_code": company_code, "connection_id": connection_id}

    except PipelineCancelledError as _ce:
        _elapsed = (_time_pipeline.time() - _pipeline_start)
        logger.warning(
            "KB worker cancelled (cooperative)  company=%s  percent=%d  elapsed=%.1fs",
            company_code, _last_percent[0], _elapsed,
        )
        try:
            async with db_manager.SessionLocal() as _db:
                await upsert_pipeline_progress(
                    _db,
                    company_code,
                    connection_id or 0,
                    status="cancelled",
                    percent=_last_percent[0],
                    step=_step_counter[0],
                    completed_at=utcnow(),
                )
        except Exception as _db_pce_err:
            logger.error("KB worker: DB write after cooperative cancel failed: %s", _db_pce_err)
        # cancelled SSE event already published by _progress_callback
        return {"status": "cancelled", "company_code": company_code, "connection_id": connection_id}

    except asyncio.CancelledError:
        _pct = _last_percent[0]
        _elapsed = (_time_pipeline.time() - _pipeline_start)
        logger.warning(
            "KB worker force-cancelled (SIGTERM)  company=%s  percent=%d  elapsed=%.1fs",
            company_code, _pct, _elapsed,
        )

        _shield_db_ok = False
        _shield_sse_ok = False

        async def _force_cancel_cleanup():
            nonlocal _shield_db_ok, _shield_sse_ok
            # db_manager.SessionLocal can be None if the Celery worker's DB engine was
            # already disposed when SIGTERM fired — keep DB and SSE publish independent.
            if db_manager.SessionLocal is not None:
                try:
                    async with db_manager.SessionLocal() as _db:
                        await upsert_pipeline_progress(
                            _db,
                            company_code,
                            connection_id or 0,
                            status="cancelled",
                            percent=_pct,
                            step=_step_counter[0],
                            completed_at=utcnow(),
                        )
                    _shield_db_ok = True
                except Exception as _db_err:
                    logger.error("KB worker: DB write after force-cancel failed: %s", _db_err)
            await publish_kb_event(
                redis_client,
                company_code,
                {
                    "event": "cancelled",
                    "status": "cancelled",
                    "percent": _pct,
                    "label": f"Pipeline force-cancelled at {_pct}%",
                },
            )
            _shield_sse_ok = True

        # asyncio.shield() runs cleanup in a new task unaffected by the outer
        # task's cancellation — guarantees DB write + SSE publish complete.
        try:
            await asyncio.shield(_force_cancel_cleanup())
        except (Exception, asyncio.CancelledError) as _shield_err:
            logger.error("KB worker: shielded cleanup failed  company=%s  error=%s", company_code, _shield_err)

        logger.info(
            "KB worker force-cancel cleanup done  company=%s  db_ok=%s  sse_ok=%s",
            company_code, _shield_db_ok, _shield_sse_ok,
        )
        raise  # asyncio requires CancelledError to propagate

    except Exception as exc:
        logger.exception(
            "KB pipeline failed  company=%s  connection=%s  error=%s",
            company_code, connection_id, exc,
        )
        async with db_manager.SessionLocal() as _db:
            await upsert_pipeline_progress(
                _db,
                company_code,
                connection_id or 0,
                status="failed",
                percent=0,
                step=0,
                completed_at=utcnow(),
            )
        await publish_kb_event(
            redis_client,
            company_code,
            {"event": "error", "error": str(exc)},
        )
        raise
    finally:
        try:
            if redis_client is not None:
                await redis_client.delete(_lock_key, _running_key)
        except Exception:
            pass
        kb_log.info("WORKER END  company=%s  connection_id=%s", company_code, connection_id)
        close_kb_run_logger(kb_log)


# =============================================================================
# Feedback regeneration — runs the NL-SQL agent's feedback_regenerate variant
# against a stored Feedback row, persists candidates back to MySQL, and
# publishes a WebSocket status update so the admin queue UI refreshes live.
# =============================================================================

async def run_feedback_regenerate_job(feedback_id: int) -> dict:
    """Generate up to N corrected SQL candidates for a feedback row.

    Status flow on the Feedback row:
        pending  → running  → done | failed

    Always best-effort: any failure is captured in regeneration_error and the
    Feedback row remains valid for manual admin retry.
    """
    import json
    from datetime import datetime, timezone
    from uuid import uuid4

    from sqlalchemy import update as _update
    from sqlalchemy.ext.asyncio import AsyncSession

    from models import Connection, Feedback
    from services.agent_connection_utils import ensure_connection_pool_and_langchain_db
    from services.schema_cache import get_cached_table_names
    from services.table_recommendation_service import get_effective_table_names
    from nlsql.graph import get_graph
    from nlsql.state import NLSQLState

    from nlsql.agent_core.tools import register_langchain_db
    from nlsql.agent_core.kb_adapter import KBAdapter
    from utils.feedback_sql import serialize_proposed_sql_entries

    await ensure_background_task_runtime()

    async def _set_status(db: AsyncSession, status: str, *, error: Optional[str] = None) -> None:
        values = {"regeneration_status": status}
        if error is not None:
            values["regeneration_error"] = error[:2000]
        if status == "done":
            values["regenerated_at"] = datetime.now(timezone.utc)
        await db.execute(
            _update(Feedback).where(Feedback.id == feedback_id).values(**values)
        )
        await db.commit()

    async def _publish(company_code: str, status: str, *, candidates=None, error=None) -> None:
        try:
            from core.websocket_manager import publish_feedback_regen_status  # type: ignore
        except Exception:
            return
        try:
            await publish_feedback_regen_status(
                company_code,
                feedback_id,
                status,
                candidates=candidates,
                error=error,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("feedback regen WS publish failed: %s", exc)

    async with db_manager.SessionLocal() as db:
        feedback = (
            await db.execute(select(Feedback).where(Feedback.id == feedback_id))
        ).scalar_one_or_none()
        if feedback is None:
            return {"status": "missing_feedback", "feedback_id": feedback_id}

        company_code = feedback.company_id
        connection_id = feedback.connection_id
        connection = (
            await db.execute(select(Connection).where(Connection.id == connection_id))
        ).scalar_one_or_none()
        if connection is None or getattr(connection, "is_deleted", 0):
            await _set_status(db, "failed", error="connection unavailable")
            await _publish(company_code, "failed", error="connection unavailable")
            return {"status": "missing_connection", "feedback_id": feedback_id}

        await _set_status(db, "running", error=None)
        await _publish(company_code, "running")

        try:
            langchain_db, err = await ensure_connection_pool_and_langchain_db(connection)
            if err or langchain_db is None:
                raise RuntimeError(err or "failed to initialize langchain_db")

            sql_dialect = getattr(langchain_db, "dialect", (connection.type or "mysql")).lower()
            raw_tables = await get_cached_table_names(connection.id, langchain_db, feedback.user_id)
            effective_tables = await get_effective_table_names(
                db,
                user_id=feedback.user_id,
                connection_id=connection.id,
                available_table_names=raw_tables,
            )
            register_langchain_db(connection.id, langchain_db)

            try:
                approved_feedback_rules = await KBAdapter().get_feedback_rules(
                    feedback.original_query or "",
                    company_code,
                    connection_id=connection.id,
                    top_k=5,
                )
            except Exception:
                approved_feedback_rules = []

            try:
                _fb_ctx = await KBAdapter().get_all_feedback_context(
                    feedback.original_query or "",
                    company_code,
                    connection_id=connection.id,
                )
                feedback_instructions = _fb_ctx.get("instructions", [])
                feedback_sql_examples = _fb_ctx.get("sql_examples", [])
            except Exception:
                feedback_instructions = []
                feedback_sql_examples = []

            initial_state: NLSQLState = {
                "query": (feedback.original_query or "").strip() or "(no original query — see feedback context)",
                "connection_id": connection.id,
                "user_id": feedback.user_id,
                "user_name": "feedback_regen_worker",
                "company_code": company_code,
                "db_type": (connection.type or "mysql").lower(),
                "chat_history": [],
                "conversation_summary": "",
                "db_session_id": feedback.session_id,
                "user_time_context": "",
                "sql_dialect": sql_dialect,
                "available_tables": effective_tables,
                "sql_only": True,
                "user_pinned_tables": [],
                "prompt_context_block": "",

                "current_step_index": 0,
                "plan_chain_of_thought": "",
                "reflection_count": 0,
                "replan_count": 0,
                "structured_intent": None,
                "intent_classification": None,
                "clarification_needed": False,
                "clarification_question": "",
                "clarification_options": [],
                "clarification_questions": [],
                "clarification_answers": [],
                "pending_plan": [],
                "business_plan_markdown": "",
                "plan_revision_count": 0,
                "plan_approved": False,
                "plan_feedback": "",
                "plan_changes_summary": [],
                "scratchpad": [],
                "feedback_rules": [],
                "approved_feedback_rules": approved_feedback_rules,
                "feedback_instructions": feedback_instructions,
                "feedback_sql_examples": feedback_sql_examples,
                "feedback_context": {
                    "original_query": feedback.original_query or "",
                    "original_sql": feedback.original_sql or "",
                    "user_comment": feedback.user_comment or "",
                    "rule_text": feedback.rule_text or "",
                    "feedback_id": feedback.id,
                },
                "n_best": 3,
                "candidates": [],
                "grounded_tables": [],
                "required_join_tables": [],
                "schema_ddl": "",
                "column_map": {},
                "kb_transformed_queries": {},
                "kb_tables": [],
                "kb_columns": [],
                "kb_joins": [],
                "kb_metrics": [],
                "kb_constraints": [],
                "kb_derived_logic": [],
                "kb_business_rules": [],
                "kb_role_mappings": [],
                "kb_flows": [],
                "kb_kpis": [],
                "mandatory_filters": [],
                "assembled_context": "",
                "sql_technical_plan": "",
                "context_gap_hint": "",
                "grounding_attempts": 0,
                "validation_attempts": 0,
                "plan_adherence_issues": [],
                "generated_sql": "",
                "eval_errors": [],
                "retry_count": 0,
                "is_learning": False,
                "extracted_rule": "",
                "learning_type": "none",
                "query_result": None,
                "final_response": "",
                "error_message": None,
            }

            graph = get_graph()
            thread_id = f"feedback_regen:{feedback.id}:{uuid4()}"
            config = {"configurable": {"thread_id": thread_id}}
            final_state: dict = await graph.ainvoke(initial_state, config=config)
            candidates = list(final_state.get("candidates") or [])

            payload = serialize_proposed_sql_entries(candidates)
            await db.execute(
                _update(Feedback)
                .where(Feedback.id == feedback_id)
                .values(
                    proposed_sql=payload,
                    regeneration_status="done",
                    regenerated_at=datetime.now(timezone.utc),
                    regeneration_error=None,
                )
            )
            await db.commit()
            await _publish(company_code, "done", candidates=candidates)
            confidences = [round(float(c.get("confidence") or 0.0), 3) for c in candidates]
            print(
                f"[REGEN DONE] feedback_id={feedback_id} "
                f"company={company_code} candidate_count={len(candidates)} "
                f"confidences={confidences}",
                flush=True,
            )
            return {
                "status": "done",
                "feedback_id": feedback_id,
                "candidate_count": len(candidates),
            }
        except Exception as exc:  # noqa: BLE001
            logger.exception("[feedback_regen] job failed for feedback_id=%s", feedback_id)
            print(
                f"[REGEN FAILED] feedback_id={feedback_id} company={company_code} error={exc!r}",
                flush=True,
            )
            try:
                await _set_status(db, "failed", error=str(exc))
            except Exception:
                pass
            await _publish(company_code, "failed", error=str(exc))
            return {"status": "failed", "feedback_id": feedback_id, "error": str(exc)}


async def run_feedback_graph_update_job(
    feedback_id: int,
    company_code: str,
    connection_id: int,
    approved_sql: str = "",
    rule_text: str = "",
    approved_by_user_id: Optional[int] = None,
    operation: str = "apply",
) -> dict:
    await ensure_background_task_runtime()
    from services.feedback_graph import apply_feedback_to_graph, deactivate_feedback_graph

    if operation == "deactivate":
        return await deactivate_feedback_graph(
            company_code=company_code,
            connection_id=connection_id,
            feedback_id=feedback_id,
            approved_by_user_id=approved_by_user_id,
        )
    if operation != "apply":
        raise ValueError(f"Unsupported feedback graph operation: {operation}")

    return await apply_feedback_to_graph(
        company_code=company_code,
        connection_id=connection_id,
        approved_sql=approved_sql,
        rule_text=rule_text,
        feedback_id=feedback_id,
        approved_by_user_id=approved_by_user_id,
    )


async def run_document_summary_job(document_id: int) -> dict:
    """Generate a plain-English summary for an uploaded document and refresh
    the company-level aggregate markdown.

    Best-effort: per-doc failures are recorded on the document row; the
    company aggregate is rebuilt either way so the export endpoint stays in
    sync with whatever summaries currently exist.
    """
    from models import CompanyConfigDocument
    from services.document_summary_service import (
        rebuild_company_readable_summary,
        summarize_document,
    )

    await ensure_background_task_runtime()

    async with db_manager.SessionLocal() as db:
        document = (
            await db.execute(
                select(CompanyConfigDocument).where(
                    CompanyConfigDocument.id == document_id
                )
            )
        ).scalar_one_or_none()
        if document is None:
            return {"status": "missing_document", "document_id": document_id}

        company_code = document.company_code
        summary_failed = False
        try:
            summary_status = await summarize_document(db, document)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "run_document_summary_job: summarize_document raised for id=%s",
                document_id,
            )
            summary_status = "failed"
            summary_failed = True
            document.readable_summary_status = "failed"
            document.readable_summary_error = str(exc)[:1000]

        try:
            await rebuild_company_readable_summary(db, company_code)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "run_document_summary_job: aggregate rebuild failed for company=%s",
                company_code,
            )
            await db.commit()
            return {
                "status": "summary_only",
                "document_id": document_id,
                "company_code": company_code,
                "summary_status": summary_status,
                "aggregate_error": str(exc)[:500],
            }

        await db.commit()
        if summary_failed:
            # The job must not report success when the summary failed: the
            # Celery task completes on a "completed" status, so a failed
            # summary was never retried by the broker and the document kept
            # its stale summary for good.
            return {
                "status": "failed",
                "document_id": document_id,
                "company_code": company_code,
                "summary_status": summary_status,
            }
        return {
            "status": "completed",
            "document_id": document_id,
            "company_code": company_code,
            "summary_status": summary_status,
        }


async def handle_company_onboarding(
    job_id: str,
    company_code: str,
    urls: list,
    source_files: list,
) -> dict:
    """Run the onboard_company MapReduce ingestion pipeline and persist progress
    onto the CompanyOnboardingJob row so GET /admin/onboarding/status/{task_id} can poll it.

    Best-effort: extraction/pipeline failures mark the job FAILED with the error
    message rather than raising, since this always runs off the request path.
    """
    from models import CompanyOnboardingJob, OrganizationOnboardingProfile
    from onboard_company.constants import JobStatus
    from onboard_company.extraction.document_extractor import extract_document
    from onboard_company.extraction.web_extractor import extract_pages
    from onboard_company.pipeline.ingest import run_ingestion
    from services.s3_storage import download_company_document_from_s3

    await ensure_background_task_runtime()

    async def _update_job(status_value: str, percent: int, step: str) -> None:
        async with db_manager.SessionLocal() as progress_db:
            job = (
                await progress_db.execute(
                    select(CompanyOnboardingJob).where(CompanyOnboardingJob.id == job_id)
                )
            ).scalar_one_or_none()
            if job is None:
                return
            job.status = status_value
            job.percent = percent
            job.step = step
            await progress_db.commit()

    try:
        items = []
        if urls:
            items.extend(
                {**page, "source_type": "website"} for page in await extract_pages(urls)
            )
        for file_ref in source_files:
            content = await download_company_document_from_s3(file_ref["s3_key"])
            text = extract_document(file_ref["filename"], content)
            if text and text.strip():
                items.append({"source": file_ref["filename"], "source_type": "document", "text": text})

        async def _progress_cb(status_value: str, percent: int, step: str) -> None:
            await _update_job(JobStatus.PROCESSING.value, percent, step)

        result = await run_ingestion(job_id, company_code, items, progress_cb=_progress_cb)
    except Exception as exc:  # noqa: BLE001
        logger.exception("handle_company_onboarding: ingestion failed for job=%s", job_id)
        async with db_manager.SessionLocal() as db:
            job = (
                await db.execute(
                    select(CompanyOnboardingJob).where(CompanyOnboardingJob.id == job_id)
                )
            ).scalar_one_or_none()
            if job is not None:
                job.status = JobStatus.FAILED.value
                job.error = str(exc)[:1000]
                job.completed_at = utcnow()
                await db.commit()
        return {"status": "failed", "job_id": job_id, "error": str(exc)[:500]}

    async with db_manager.SessionLocal() as db:
        job = (
            await db.execute(
                select(CompanyOnboardingJob).where(CompanyOnboardingJob.id == job_id)
            )
        ).scalar_one_or_none()
        if job is not None:
            job.status = JobStatus.COMPLETE.value
            job.percent = 100
            job.step = "complete"
            job.company_profile = result.get("company_profile")
            job.glossary_preview = result.get("glossary")
            job.completed_at = utcnow()

            profile = (
                await db.execute(
                    select(OrganizationOnboardingProfile).where(
                        OrganizationOnboardingProfile.company_code == company_code
                    )
                )
            ).scalar_one_or_none()
            if profile:
                profile.has_onboarded = 1
            else:
                profile = OrganizationOnboardingProfile(
                    company_code=company_code,
                    has_onboarded=1,
                    onboarding_status="completed",
                    subscription_tier_key="starter",
                )
                db.add(profile)

            await db.commit()

    return {"status": "completed", "job_id": job_id, "company_code": company_code}


async def run_company_summary_rebuild_job(company_code: str) -> dict:
    """Rebuild the company-level aggregate markdown without re-summarizing
    any individual document. Used after a document is deleted."""
    from services.document_summary_service import rebuild_company_readable_summary

    await ensure_background_task_runtime()

    async with db_manager.SessionLocal() as db:
        try:
            await rebuild_company_readable_summary(db, company_code)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "run_company_summary_rebuild_job: failed for company=%s", company_code
            )
            await db.rollback()
            return {
                "status": "failed",
                "company_code": company_code,
                "error": str(exc)[:500],
            }
        await db.commit()
        return {"status": "completed", "company_code": company_code}


async def run_kb_final_review_display_rewrite_job(run_id: str, force: bool = False) -> dict:
    from knowledge_base.governance.final_review_display_rewrite import (
        execute_final_review_display_rewrite,
    )

    return await execute_final_review_display_rewrite(run_id=run_id, force=force)


async def run_kb_final_review_snapshot_job(run_id: str, force: bool = False) -> dict:
    """Background final review snapshot build (Issues 3 & 4)."""
    await ensure_background_task_runtime()
    from knowledge_base.governance.final_review_snapshot_job import (
        execute_build_final_review_snapshot,
    )

    return await execute_build_final_review_snapshot(run_id=run_id, force=force)


async def run_kb_hitl_display_rewrite_job(
    run_id: str,
    gate: str,
    force: bool = False,
) -> dict:
    """Background business-language rewrite for HITL pending questions (Issue 1)."""
    await ensure_background_task_runtime()
    from knowledge_base.governance.hitl_display_rewrite import execute_hitl_display_rewrite

    return await execute_hitl_display_rewrite(run_id=run_id, gate=gate, force=force)


async def run_kb_hitl_answer_batch_job(run_id: str, gate: str) -> dict:
    """Process Gate 1 / Gate 2 answer batch off the HTTP thread (Issue 2)."""
    await ensure_background_task_runtime()
    from knowledge_base.governance.async_submit_jobs import execute_process_hitl_answer_batch

    return await execute_process_hitl_answer_batch(run_id=run_id, gate=gate)


async def run_kb_final_review_submit_job(run_id: str) -> dict:
    """Process final review submit off the HTTP thread (Issue 2c)."""
    await ensure_background_task_runtime()
    from knowledge_base.governance.async_submit_jobs import execute_process_final_review_submit

    return await execute_process_final_review_submit(run_id=run_id)


async def run_feedback_summary_rebuild_job(company_code: str, connection_id: int) -> dict:
    """Rebuild the connection-level feedback summary from all live accepted rules."""
    from services.feedback_summary_service import rebuild_connection_feedback_summary

    await ensure_background_task_runtime()
    logger.info(
        "[FEEDBACK SUMMARY] job start company=%s connection_id=%s",
        company_code, connection_id,
    )
    async with db_manager.SessionLocal() as db:
        try:
            row = await rebuild_connection_feedback_summary(
                db, company_code=company_code, connection_id=int(connection_id),
            )
            await db.commit()
            result = {
                "status": "completed",
                "company_code": company_code,
                "connection_id": int(connection_id),
                "summary_status": row.status,
                "feedback_count": int(row.feedback_count or 0),
                "summary_chars": len(row.summary_text or ""),
            }
            logger.info("[FEEDBACK SUMMARY] job done %s", result)
            if row.status == "failed":
                raise RuntimeError(row.error or "Feedback summary rebuild failed")
            return result
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "[FEEDBACK SUMMARY] job failed company=%s connection_id=%s",
                company_code, connection_id,
            )
            await db.rollback()
            raise
