"""
Idempotent governed KB pipeline job entry points.

Workers accept only durable run identity plus expected state. All execution
context is loaded from kb_pipeline_runs so restarts and retries do not depend on
request memory.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any

from config.settings import KB_RUN_HEARTBEAT_SECONDS
from config.database import db_manager
from knowledge_base.doc_context_extractor import DocContext
from knowledge_base.governance import progress_tracker
from knowledge_base.governance.constants import WorkflowState
from knowledge_base.governance.schema_catalog import SchemaCatalog
from knowledge_base.governance.utils import canonical_json, safe_json_loads
from knowledge_base.hitl.schemas import RunPlan, Stage1RunSnapshot
from knowledge_base.orchestrator.segments import run_segment_a

logger = logging.getLogger(__name__)

from knowledge_base.kb_logger import get_existing_kb_run_log, close_kb_run_log


async def _auto_publish_ddl_only_review(
    db: Any, *, company_code: str, connection_id: int, run_id: str,
) -> bool:
    """Best-effort DDL-only auto-publish of a freshly-arrived final review.

    Only fires when the run just transitioned to FINAL_REVIEW and every staged
    item is a pure-DDL fact (submit_final_review auto_approve_ddl_only).
    Deterministic-inferred and AI-suggested knowledge keeps the run in
    FINAL_REVIEW for the human gate. Returns True when the run moved to
    PUBLISH_QUEUED and Segment C dispatch was queued; False when human review
    is still required or the attempt is not applicable. Never raises — any
    failure keeps the run in FINAL_REVIEW for the standard human gate.
    """
    from knowledge_base.governance.constants import WorkflowState as _WS
    from knowledge_base.governance.review_service import (
        ReviewConflictError,
        ReviewValidationError,
        submit_final_review,
    )
    from knowledge_base.hitl.schemas import FinalReviewSubmission

    try:
        result = await submit_final_review(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            submission=FinalReviewSubmission(decisions=[]),
            actor_id=0,
            auto_approve_ddl_only=True,
        )
    except (ReviewValidationError, ReviewConflictError) as exc:
        await db.rollback()
        logger.info(
            "[GOVERNED JOB] DDL-only auto-publish not applied; human review remains "
            "required run_id=%s: %s", run_id, exc,
        )
        return False
    except Exception as exc:  # pragma: no cover - defensive
        await db.rollback()
        logger.warning(
            "[GOVERNED JOB] DDL-only auto-publish attempt failed (run stays in "
            "final review) run_id=%s: %s", run_id, exc,
        )
        return False

    if result.get("state") != _WS.PUBLISH_QUEUED.value:
        await db.rollback()
        return False

    await db.commit()
    try:
        from services.job_dispatcher import dispatch_kb_segment_c
        dispatch = await dispatch_kb_segment_c(run_id=run_id)
        dispatch_status = dispatch["status"]
    except Exception as exc:
        dispatch_status = "failed"
        logger.warning(
            "[GOVERNED JOB] Failed to dispatch Segment C after DDL-only auto-publish "
            "run_id=%s: %s", run_id, exc,
        )
    logger.info(
        "[GOVERNED JOB] DDL-only auto-publish succeeded run_id=%s dispatch=%s",
        run_id, dispatch_status,
    )
    return True


async def _load_manifest_sop_text(
    db: Any,
    *,
    company_code: str,
    document_manifest: Any,
) -> str:
    """Load the exact extracted document text selected by the Stage 1 snapshot."""
    entries = [
        item for item in (document_manifest if isinstance(document_manifest, list) else [])
        if isinstance(item, dict) and item.get("id") and item.get("content_hash")
    ]
    if not entries:
        return ""

    from sqlalchemy import select
    from models import CompanyConfigDocument

    ids = [int(item["id"]) for item in entries]
    result = await db.execute(
        select(CompanyConfigDocument).where(
            CompanyConfigDocument.company_code == company_code,
            CompanyConfigDocument.id.in_(ids),
        )
    )
    documents = {int(document.id): document for document in result.scalars().all()}
    parts: list[str] = []
    for item in entries:
        document = documents.get(int(item["id"]))
        file_key = str(getattr(document, "file_key", "") or "")
        actual_hash = hashlib.sha256(file_key.encode()).hexdigest() if file_key else None
        if document is None or actual_hash != str(item["content_hash"]):
            raise ValueError(
                f"document snapshot unavailable or changed: {item.get('file_name') or item['id']}"
            )
        name = item.get("file_name") or getattr(document, "file_name", None) or f"document_{item['id']}"
        from services.document_summary_service import load_document_text
        text = await load_document_text(name, document.file_url)
        if not text:
            raise ValueError(f"document content unavailable: {name}")
        parts.append(f"--- {name} ---\n{text}")

    logger.info(
        "[GOVERNED JOB] Loaded persisted document snapshot company=%s documents=%d chars=%d",
        company_code,
        len(parts),
        sum(len(part) for part in parts),
    )
    return "\n\n".join(parts)


def _load_persisted_stage1_plan(run: Any) -> tuple[RunPlan, dict[str, Any]]:
    """Validate the immutable Stage 1 snapshot and return its authoritative plan."""
    if getattr(run, "input_snapshot_version", None) != 1:
        raise ValueError("unsupported or missing Stage 1 snapshot version")
    if not getattr(run, "plan_json", None):
        raise ValueError("persisted execution plan is missing")

    raw_snapshot = safe_json_loads(
        getattr(run, "capability_config_snapshot_json", None), default=None
    )
    snapshot = Stage1RunSnapshot.model_validate(raw_snapshot)
    snapshot_plan_payload = snapshot.execution_plan.model_dump(mode="json")
    snapshot_plan_json = canonical_json(snapshot_plan_payload)
    checksum = hashlib.sha256(snapshot_plan_json.encode("utf-8")).hexdigest()
    if checksum != snapshot.execution_plan_checksum:
        raise ValueError("persisted execution plan checksum mismatch")

    stored_plan = RunPlan.model_validate(safe_json_loads(run.plan_json, default=None))
    stored_plan_payload = stored_plan.model_dump(mode="json")
    if any(
        stored_plan_payload.get(key) != value
        for key, value in snapshot_plan_payload.items()
    ):
        raise ValueError("persisted plan does not match the immutable snapshot")
    return snapshot.execution_plan, snapshot_plan_payload


def _start_run_heartbeat(
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
    expected_state: WorkflowState,
) -> asyncio.Task:
    async def _heartbeat() -> None:
        from knowledge_base.governance import run_service

        while True:
            await asyncio.sleep(KB_RUN_HEARTBEAT_SECONDS)
            try:
                if db_manager.SessionLocal is None:
                    await db_manager.initialize_connection()
                async with db_manager.SessionLocal() as heartbeat_db:
                    active = await run_service.heartbeat_execution(
                        heartbeat_db,
                        run_id=run_id,
                        company_code=company_code,
                        connection_id=connection_id,
                        expected_state=expected_state,
                    )
                    await heartbeat_db.commit()
                if not active:
                    return
            except asyncio.CancelledError:
                return
            except Exception as exc:
                from knowledge_base.governance.run_service import is_mysql_lock_wait_error

                if is_mysql_lock_wait_error(exc):
                    logger.warning(
                        "[GOVERNED JOB] Run heartbeat lock wait run_id=%s state=%s; "
                        "lease refresh deferred to next beat",
                        run_id,
                        expected_state.value,
                    )
                else:
                    logger.warning(
                        "[GOVERNED JOB] Run heartbeat failed run_id=%s state=%s",
                        run_id,
                        expected_state.value,
                        exc_info=True,
                    )

    return asyncio.create_task(_heartbeat(), name=f"kb-heartbeat:{run_id}")


async def _shield_finalize_cancellation_on_cancel(
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
    previous_state: str,
    reason: str,
) -> bool:
    """
    Best-effort finalize cancellation when a worker task receives CancelledError.

    Celery SIGTERM can dispose the worker DB pool before this handler runs;
    re-init when needed and use asyncio.shield so cleanup can finish.
    """
    from knowledge_base.governance import run_service

    cleanup_ok = False

    async def _cleanup() -> None:
        nonlocal cleanup_ok
        if db_manager.SessionLocal is None:
            try:
                await db_manager.initialize_connection()
            except Exception as init_err:
                logger.error(
                    "[GOVERNED JOB] Could not init DB for cancel cleanup run_id=%s: %s",
                    run_id,
                    init_err,
                )
                return
        if db_manager.SessionLocal is None:
            logger.warning(
                "[GOVERNED JOB] Skip cancel cleanup; SessionLocal unavailable run_id=%s",
                run_id,
            )
            return
        try:
            async with db_manager.SessionLocal() as db:
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run_id,
                    company_code=company_code,
                    connection_id=connection_id,
                    previous_state=previous_state,
                    reason=reason,
                )
                await db.commit()
            cleanup_ok = True
        except Exception as exc:
            logger.error(
                "[GOVERNED JOB] Cancel cleanup failed run_id=%s: %s",
                run_id,
                exc,
            )

    try:
        await asyncio.shield(_cleanup())
    except (Exception, asyncio.CancelledError) as shield_err:
        logger.error(
            "[GOVERNED JOB] Shielded cancel cleanup failed run_id=%s: %s",
            run_id,
            shield_err,
        )
    return cleanup_ok


async def run_segment_a_job(
    *,
    run_id: str,
    expected_state: WorkflowState = WorkflowState.CREATED,
) -> dict[str, Any]:
    """
    Claim and execute Segment A for a governed run.

    The job is safe to retry: if the expected compare-and-set does not match,
    the call exits as stale/duplicate work.
    """
    from knowledge_base.governance import run_service

    async with db_manager.SessionLocal() as db:
        run = await run_service.load_run_for_worker(db, run_id)
        if not run:
            logger.warning("[GOVERNED JOB] Run not found for run_id=%s", run_id)
            return {"status": "not_found", "run_id": run_id}

        if run.workflow_state == WorkflowState.CANCELLED.value:
            return {"status": "cancelled", "run_id": run_id}

        if run.workflow_state == WorkflowState.CANCEL_REQUESTED.value:
            await run_service.finalize_cancellation_in_worker(
                db,
                run_id=run.run_id,
                company_code=run.company_code,
                connection_id=run.connection_id,
                previous_state=run.workflow_state,
            )
            await db.commit()
            return {"status": "cancelled", "run_id": run_id}

        try:
            persisted_plan, plan_payload = _load_persisted_stage1_plan(run)
        except Exception as exc:
            reason = "invalid_persisted_stage1_plan"
            await run_service.mark_failed(
                db,
                run_id=run.run_id,
                company_code=run.company_code,
                connection_id=run.connection_id,
                error_class="PersistedPlanValidationError",
                error_message=(
                    "This run is missing a durable Stage 1 plan snapshot and cannot be "
                    "executed or resumed. Start a new Knowledge Base run."
                ),
                failed_state=run.workflow_state,
                blocking_reason=reason,
                # Broken snapshots never become valid by retrying the same run.
                retryable=False,
            )
            await db.commit()
            logger.error("[GOVERNED JOB] %s run_id=%s: %s", reason, run_id, exc)
            return {"status": "failed", "run_id": run_id, "blocking_reason": reason}

        schema_snapshot = safe_json_loads(run.schema_snapshot_json, default={}) or {}
        document_manifest = safe_json_loads(run.document_manifest_json, default=[]) or []
        sop_text = plan_payload.get("sop_text", "") if isinstance(plan_payload, dict) else ""
        doc_context_dict = plan_payload.get("doc_context") if isinstance(plan_payload, dict) else None
        if not sop_text:
            try:
                sop_text = await _load_manifest_sop_text(
                    db,
                    company_code=run.company_code,
                    document_manifest=document_manifest,
                )
            except ValueError as exc:
                reason = "document_snapshot_unavailable"
                await run_service.mark_failed(
                    db,
                    run_id=run.run_id,
                    company_code=run.company_code,
                    connection_id=run.connection_id,
                    error_class="DocumentSnapshotValidationError",
                    error_message=str(exc),
                    failed_state=run.workflow_state,
                    blocking_reason=reason,
                )
                await db.commit()
                logger.error("[GOVERNED JOB] %s run_id=%s: %s", reason, run_id, exc)
                return {"status": "failed", "run_id": run_id, "blocking_reason": reason}

        claimed = await run_service.claim_for_execution(
            db,
            run_id=run.run_id,
            company_code=run.company_code,
            connection_id=run.connection_id,
            expected_waiting_state=expected_state,
            target_running_state=WorkflowState.SEGMENT_A_EXECUTING,
        )
        await db.commit()

        if not claimed:
            await db.refresh(run)
            if run.workflow_state == WorkflowState.CANCEL_REQUESTED.value:
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run.run_id,
                    company_code=run.company_code,
                    connection_id=run.connection_id,
                    previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
                )
                await db.commit()
                return {"status": "cancelled", "run_id": run_id}
            elif run.workflow_state == WorkflowState.CANCELLED.value:
                return {"status": "cancelled", "run_id": run_id}

            logger.info(
                "[GOVERNED JOB] Segment A stale claim ignored run_id=%s expected=%s current=%s",
                run_id,
                expected_state.value,
                run.workflow_state,
            )
            return {"status": "stale", "run_id": run_id}

        run_context = {
            "run_id": run.run_id,
            "company_code": run.company_code,
            "connection_id": run.connection_id,
            "created_by": run.created_by or 0,
            "stage2_checkpoint": safe_json_loads(run.stage2_output_json, default={}) or {},
        }
        _start_run_heartbeat(
            run_id=run.run_id,
            company_code=run.company_code,
            connection_id=run.connection_id,
            expected_state=WorkflowState.SEGMENT_A_EXECUTING,
        )
    from services.job_dispatcher import refresh_governed_kb_celery_task_ttl
    await refresh_governed_kb_celery_task_ttl(run_id)

    catalog = SchemaCatalog.from_snapshot(schema_snapshot)
    ddl = catalog.render_ddl_for_agents()
    plan = RunPlan.model_validate({
        **persisted_plan.model_dump(mode="json"),
        "snapshot": schema_snapshot,
    })

    doc_context = None
    if isinstance(doc_context_dict, dict) and doc_context_dict:
        doc_context = DocContext(
            table_descriptions=doc_context_dict.get("table_descriptions", {}),
            relationships=doc_context_dict.get("relationships", []),
            column_hints=doc_context_dict.get("column_hints", {}),
            source_docs=doc_context_dict.get("source_docs", []),
        )

    if plan.mode in ("no_op", "no-op"):
        logger.info("[GOVERNED JOB] Skipping Segment A execution for no_op run_id=%s", run_id)
        try:
            async with db_manager.SessionLocal() as db:
                from knowledge_base.orchestrator.incremental_pipeline import execute_no_op_run
                res = await execute_no_op_run(
                    db,
                    run_context["run_id"],
                    run_context["company_code"],
                    run_context["connection_id"],
                    plan,
                )
        except asyncio.CancelledError:
            await _shield_finalize_cancellation_on_cancel(
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
                previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
                reason="Worker received cancellation request during no_op run",
            )
            return {"status": "cancelled", "run_id": run_id}
        except Exception as exc:
            async with db_manager.SessionLocal() as db:
                is_cancelling = await run_service.check_cancellation_requested(
                    db,
                    run_id=run_context["run_id"],
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                )
                if is_cancelling:
                    await run_service.finalize_cancellation_in_worker(
                        db,
                        run_id=run_context["run_id"],
                        company_code=run_context["company_code"],
                        connection_id=run_context["connection_id"],
                        previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
                        reason=f"Cancellation during no_op execution: {exc}",
                    )
                    await db.commit()
                    return {"status": "cancelled", "run_id": run_id}
            raise

        async with db_manager.SessionLocal() as db:
            if res.get("status") == "cancelled" or await run_service.check_cancellation_requested(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
            ):
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run_context["run_id"],
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                    previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
                    reason="Cancellation requested during no_op run",
                )
                await db.commit()
                return {"status": "cancelled", "run_id": run_id}
        return res

    if plan.mode == "value_update":
        logger.info(
            "[VALUE_UPDATE][governed_job] value_update — kb_values refresh only "
            "run_id=%s company=%s connection_id=%s affected_tables=%s",
            run_id, run_context["company_code"], run_context["connection_id"],
            getattr(plan, "affected_tables", None),
        )
        try:
            async with db_manager.SessionLocal() as db:
                from knowledge_base.orchestrator.incremental_pipeline import execute_value_update_run
                res = await execute_value_update_run(
                    db,
                    run_context["run_id"],
                    run_context["company_code"],
                    run_context["connection_id"],
                    plan,
                    user_id=run_context["created_by"],
                )
                logger.info(
                    "[VALUE_UPDATE][governed_job] DONE run_id=%s status=%s sampling=%s",
                    run_id, res.get("status"),
                    {k: res.get("value_sampling", {}).get(k)
                     for k in ("skipped", "reason", "replaced_tables", "stored")},
                )
        except asyncio.CancelledError:
            await _shield_finalize_cancellation_on_cancel(
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
                previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
                reason="Worker received cancellation request during value_update run",
            )
            return {"status": "cancelled", "run_id": run_id}
        except Exception as exc:
            async with db_manager.SessionLocal() as db:
                is_cancelling = await run_service.check_cancellation_requested(
                    db,
                    run_id=run_context["run_id"],
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                )
                if is_cancelling:
                    await run_service.finalize_cancellation_in_worker(
                        db,
                        run_id=run_context["run_id"],
                        company_code=run_context["company_code"],
                        connection_id=run_context["connection_id"],
                        previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
                        reason=f"Cancellation during value_update execution: {exc}",
                    )
                    await db.commit()
                    return {"status": "cancelled", "run_id": run_id}
            raise

        async with db_manager.SessionLocal() as db:
            if res.get("status") == "cancelled" or await run_service.check_cancellation_requested(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
            ):
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run_context["run_id"],
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                    previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
                    reason="Cancellation requested during value_update run",
                )
                await db.commit()
                return {"status": "cancelled", "run_id": run_id}
        return res

    try:
        if plan.mode == "ddl_update":
            async with db_manager.SessionLocal() as db:
                from knowledge_base.orchestrator.incremental_pipeline import apply_schema_impact

                impact = await apply_schema_impact(
                    db,
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                    run_id=run_context["run_id"],
                    plan=plan,
                )
            logger.info("[GOVERNED JOB] Applied schema impact run_id=%s result=%s", run_id, impact)
            if impact["vector_deletes_queued"]:
                try:
                    from services.job_dispatcher import dispatch_drain_vector_outbox

                    await dispatch_drain_vector_outbox()
                except Exception:
                    logger.warning(
                        "[GOVERNED JOB] Could not dispatch schema-impact vector deletes run_id=%s",
                        run_id,
                        exc_info=True,
                    )
            if impact["evaluations_queued"]:
                try:
                    from services.job_dispatcher import dispatch_kb_evaluation_reruns

                    await dispatch_kb_evaluation_reruns()
                except Exception:
                    logger.warning(
                        "[GOVERNED JOB] Could not dispatch schema-impact evaluations run_id=%s",
                        run_id,
                        exc_info=True,
                    )

        await progress_tracker.reset_segment_progress(
            run_context["run_id"], WorkflowState.SEGMENT_A_EXECUTING.value
        )
        result = await run_segment_a(
            run_id=run_context["run_id"],
            company_code=run_context["company_code"],
            connection_id=run_context["connection_id"],
            user_id=run_context["created_by"],
            plan=plan,
            ddl=ddl,
            sop=sop_text,
            doc_context=doc_context if doc_context is not None else document_manifest,
            schema_snapshot=schema_snapshot,
            stage2_checkpoint=run_context["stage2_checkpoint"],
            progress_callback=progress_tracker.make_progress_callback(
                run_context["run_id"], WorkflowState.SEGMENT_A_EXECUTING.value
            ),
        )
    except asyncio.CancelledError:
        logger.info("[GOVERNED JOB] Segment A asyncio cancelled run_id=%s", run_id)
        await _shield_finalize_cancellation_on_cancel(
            run_id=run_context["run_id"],
            company_code=run_context["company_code"],
            connection_id=run_context["connection_id"],
            previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
            reason="Worker received cancellation request",
        )
        return {"status": "cancelled", "run_id": run_id}
    except Exception as exc:
        async with db_manager.SessionLocal() as db:
            is_cancelling = await run_service.check_cancellation_requested(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
            )
            if is_cancelling:
                logger.info("[GOVERNED JOB] Segment A exception during cancel run_id=%s", run_id)
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run_context["run_id"],
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                    previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
                    reason=f"Cancellation during execution: {exc}",
                )
                await db.commit()
                return {"status": "cancelled", "run_id": run_id}

            logger.exception("[GOVERNED JOB] Segment A crashed run_id=%s", run_id)
            await run_service.mark_failed(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
                error_class=type(exc).__name__,
                error_message=str(exc),
                failed_state=WorkflowState.SEGMENT_A_EXECUTING.value,
            )
            await db.commit()
        raise

    if result.status == "completed" and plan.new_doc_hashes:
        from knowledge_base.orchestrator.snapshot_helpers import _write_processed_docs_bulk

        async with db_manager.SessionLocal() as db:
            await _write_processed_docs_bulk(
                run_context["company_code"],
                run_context["connection_id"],
                plan.new_doc_hashes,
                db,
            )
        logger.info(
            "[GOVERNED JOB] Persisted processed document fingerprints run_id=%s documents=%d",
            run_id,
            len(plan.new_doc_hashes),
        )

    if result.status == "error":
        async with db_manager.SessionLocal() as db:
            is_cancelling = await run_service.check_cancellation_requested(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
            )
            if is_cancelling:
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run_context["run_id"],
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                    previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
                    reason=result.error or "Segment A cancelled",
                )
                await db.commit()
                return {"status": "cancelled", "run_id": run_id}

            await run_service.mark_failed(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
                error_class="SegmentAError",
                error_message=result.error or "Segment A returned error",
                failed_state=WorkflowState.SEGMENT_A_EXECUTING.value,
            )
            await db.commit()
    elif result.status == "completed" and not result.gate_has_items:
        async with db_manager.SessionLocal() as db:
            is_cancelling = await run_service.check_cancellation_requested(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
            )
            if is_cancelling:
                logger.info("[GOVERNED JOB] Skipping B1 auto-dispatch due to cancel request run_id=%s", run_id)
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run_context["run_id"],
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                    previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
                    reason="Cancellation requested before auto-dispatch",
                )
                await db.commit()
                return {"status": "cancelled", "run_id": run_id}

        from services.job_dispatcher import (
            clear_governed_kb_celery_task_id,
            dispatch_kb_segment_b1,
        )
        await clear_governed_kb_celery_task_id(run_id)
        try:
            await dispatch_kb_segment_b1(run_id)
            logger.info("[GOVERNED JOB] Auto-dispatched Segment B1 for run_id=%s (0 Gate 1 items)", run_id)
        except Exception as _b1_err:
            logger.exception("[GOVERNED JOB] Failed to auto-dispatch Segment B1 for run_id=%s", run_id, exc_info=_b1_err)

    if result.status == "stale":
        async with db_manager.SessionLocal() as db:
            is_cancelling = await run_service.check_cancellation_requested(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
            )
            if is_cancelling:
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run_context["run_id"],
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                    previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
                    reason="Cancellation requested during Segment A execution",
                )
                await db.commit()
                return {"status": "cancelled", "run_id": run_id}
    elif result.status == "cancelled":
        async with db_manager.SessionLocal() as db:
            await run_service.finalize_cancellation_in_worker(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
                previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
                reason=getattr(result, "error", None) or "Segment A execution cancelled",
            )
            await db.commit()
            return {"status": "cancelled", "run_id": run_id}

    return {
        "status": result.status,
        "run_id": run_id,
        "next_gate": result.next_gate,
        "gate_has_items": result.gate_has_items,
    }


async def run_segment_b1_job(
    *,
    run_id: str,
    expected_state: WorkflowState = WorkflowState.SEGMENT_B1_RUNNING,
) -> dict[str, Any]:
    """
    Claim and execute Segment B1 for a governed run.

    The job is safe to retry: if the expected compare-and-set does not match,
    the call exits as stale/duplicate work.
    """
    from knowledge_base.governance import run_service
    from knowledge_base.orchestrator.segments import run_segment_b1

    async with db_manager.SessionLocal() as db:
        run = await run_service.load_run_for_worker(db, run_id)
        if not run:
            logger.warning("[GOVERNED JOB] Run not found for run_id=%s", run_id)
            return {"status": "not_found", "run_id": run_id}

        if run.workflow_state == WorkflowState.CANCELLED.value:
            return {"status": "cancelled", "run_id": run_id}

        if run.workflow_state == WorkflowState.CANCEL_REQUESTED.value:
            await run_service.finalize_cancellation_in_worker(
                db,
                run_id=run.run_id,
                company_code=run.company_code,
                connection_id=run.connection_id,
                previous_state=run.workflow_state,
            )
            await db.commit()
            return {"status": "cancelled", "run_id": run_id}

        actual_expected = (
            WorkflowState.SEGMENT_B1_RUNNING
            if run.workflow_state == WorkflowState.SEGMENT_B1_RUNNING.value
            else expected_state
        )
        claimed = await run_service.claim_for_execution(
            db,
            run_id=run.run_id,
            company_code=run.company_code,
            connection_id=run.connection_id,
            expected_waiting_state=actual_expected,
            target_running_state=WorkflowState.SEGMENT_B1_EXECUTING,
        )
        await db.commit()

        if not claimed:
            await db.refresh(run)
            if run.workflow_state == WorkflowState.CANCEL_REQUESTED.value:
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run.run_id,
                    company_code=run.company_code,
                    connection_id=run.connection_id,
                    previous_state=WorkflowState.SEGMENT_B1_EXECUTING.value,
                )
                await db.commit()
                return {"status": "cancelled", "run_id": run_id}
            elif run.workflow_state == WorkflowState.CANCELLED.value:
                return {"status": "cancelled", "run_id": run_id}

            logger.info(
                "[GOVERNED JOB] Segment B1 stale claim ignored run_id=%s expected=%s current=%s",
                run_id,
                expected_state.value,
                run.workflow_state,
            )
            return {"status": "stale", "run_id": run_id}

        run_context = {
            "run_id": run.run_id,
            "company_code": run.company_code,
            "connection_id": run.connection_id,
            "created_by": run.created_by or 0,
        }
        _start_run_heartbeat(
            run_id=run.run_id,
            company_code=run.company_code,
            connection_id=run.connection_id,
            expected_state=WorkflowState.SEGMENT_B1_EXECUTING,
        )
        schema_snapshot = safe_json_loads(run.schema_snapshot_json, default={}) or {}
        plan_payload = safe_json_loads(run.plan_json, default={}) or {}
        document_manifest = safe_json_loads(run.document_manifest_json, default=[]) or []
        sop_text = plan_payload.get("sop_text", "") if isinstance(plan_payload, dict) else ""
        doc_context_dict = plan_payload.get("doc_context") if isinstance(plan_payload, dict) else None
        # Same handshake as Segment A: reload SOP from manifest when plan_json
        # only stored hashes/names (prevents false schema-only / agent skip).
        if not (isinstance(sop_text, str) and sop_text.strip()):
            try:
                sop_text = await _load_manifest_sop_text(
                    db,
                    company_code=run.company_code,
                    document_manifest=document_manifest,
                )
                if sop_text and isinstance(plan_payload, dict):
                    plan_payload = dict(plan_payload)
                    plan_payload["sop_text"] = sop_text
                    run.plan_json = canonical_json(plan_payload)
                    await db.commit()
                    logger.info(
                        "[GOVERNED JOB] Segment B1 reloaded SOP from manifest "
                        "run_id=%s sop_chars=%d",
                        run_id,
                        len(sop_text),
                    )
            except ValueError as exc:
                logger.warning(
                    "[GOVERNED JOB] Segment B1 SOP manifest reload failed run_id=%s: %s",
                    run_id,
                    exc,
                )
                sop_text = ""
            except Exception:
                logger.exception(
                    "[GOVERNED JOB] Segment B1 SOP manifest reload error run_id=%s",
                    run_id,
                )
                sop_text = sop_text or ""

    from services.job_dispatcher import refresh_governed_kb_celery_task_ttl
    await refresh_governed_kb_celery_task_ttl(run_id)

    catalog = SchemaCatalog.from_snapshot(schema_snapshot)
    ddl = catalog.render_ddl_for_agents()
    plan = None
    if isinstance(plan_payload, dict) and plan_payload:
        plan = RunPlan.model_validate({
            **plan_payload,
            "snapshot": schema_snapshot,
        })

    try:
        await progress_tracker.reset_segment_progress(
            run_context["run_id"], WorkflowState.SEGMENT_B1_EXECUTING.value
        )
        result = await run_segment_b1(
            run_id=run_context["run_id"],
            company_code=run_context["company_code"],
            connection_id=run_context["connection_id"],
            user_id=run_context["created_by"],
            plan=plan,
            ddl=ddl,
            sop=sop_text,
            doc_context=doc_context_dict,
            schema_snapshot=schema_snapshot,
            progress_callback=progress_tracker.make_progress_callback(
                run_context["run_id"], WorkflowState.SEGMENT_B1_EXECUTING.value
            ),
        )
    except asyncio.CancelledError:
        logger.info("[GOVERNED JOB] Segment B1 asyncio cancelled run_id=%s", run_id)
        await _shield_finalize_cancellation_on_cancel(
            run_id=run_context["run_id"],
            company_code=run_context["company_code"],
            connection_id=run_context["connection_id"],
            previous_state=WorkflowState.SEGMENT_B1_EXECUTING.value,
            reason="Worker received cancellation request",
        )
        return {"status": "cancelled", "run_id": run_id}
    except Exception as exc:
        async with db_manager.SessionLocal() as db:
            is_cancelling = await run_service.check_cancellation_requested(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
            )
            if is_cancelling:
                logger.info("[GOVERNED JOB] Segment B1 exception during cancel run_id=%s", run_id)
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run_context["run_id"],
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                    previous_state=WorkflowState.SEGMENT_B1_EXECUTING.value,
                    reason=f"Cancellation during execution: {exc}",
                )
                await db.commit()
                return {"status": "cancelled", "run_id": run_id}

            logger.exception("[GOVERNED JOB] Segment B1 crashed run_id=%s", run_id)
            await run_service.mark_failed(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
                error_class=type(exc).__name__,
                error_message=str(exc),
                failed_state=WorkflowState.SEGMENT_B1_EXECUTING.value,
            )
            await db.commit()
        raise

    if result.status == "error":
        async with db_manager.SessionLocal() as db:
            is_cancelling = await run_service.check_cancellation_requested(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
            )
            if is_cancelling:
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run_context["run_id"],
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                    previous_state=WorkflowState.SEGMENT_B1_EXECUTING.value,
                    reason=result.error or "Segment B1 cancelled",
                )
                await db.commit()
                return {"status": "cancelled", "run_id": run_id}

            await run_service.mark_failed(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
                error_class="SegmentB1Error",
                error_message=result.error or "Segment B1 returned error",
                failed_state=WorkflowState.SEGMENT_B1_EXECUTING.value,
            )
            await db.commit()

    if result.status == "stale":
        async with db_manager.SessionLocal() as db:
            is_cancelling = await run_service.check_cancellation_requested(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
            )
            if is_cancelling:
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run_context["run_id"],
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                    previous_state=WorkflowState.SEGMENT_B1_EXECUTING.value,
                    reason="Cancellation requested during Segment B1 execution",
                )
                await db.commit()
                return {"status": "cancelled", "run_id": run_id}
    elif result.status == "cancelled":
        async with db_manager.SessionLocal() as db:
            await run_service.finalize_cancellation_in_worker(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
                previous_state=WorkflowState.SEGMENT_B1_EXECUTING.value,
                reason=getattr(result, "error", None) or "Segment B1 execution cancelled",
            )
            await db.commit()
            return {"status": "cancelled", "run_id": run_id}

    return {
        "status": result.status,
        "run_id": run_id,
        "next_gate": result.next_gate,
        "gate_has_items": result.gate_has_items,
    }


async def run_segment_b2_job(
    *,
    run_id: str,
    changed_record_keys: list[str] | None = None,
    expected_state: WorkflowState = WorkflowState.SEMANTIC_CLARIFICATION,
) -> dict[str, Any]:
    """
    Claim and execute Segment B2 (Post-Answer Recompute) for a governed run.
    Re-validates affected metric/formula rules and transitions to final_review
    or opens a new semantic_clarification round.
    """
    from knowledge_base.governance import (
        question_service,
        run_service,
        staging_service,
    )
    from knowledge_base.governance.constants import (
        ApprovalStatus,
        Gate,
        GovernanceState,
        WorkflowState,
    )
    from knowledge_base.governance.dependency_graph import affected_records
    from knowledge_base.governance.expression_validator import (
        ExpressionValidation,
        ExpressionValidationStatus,
        validate_metric_expression,
    )
    from knowledge_base.governance.schema_catalog import SchemaCatalog
    from knowledge_base.governance.metric_contract import (
        autofill_metric_contract_fields,
        gate2_metric_finding_codes,
        validate_metric_contract,
    )
    from knowledge_base.governance.rule_validation import RULE_TYPE_TO_GATE2_DOMAIN
    from knowledge_base.governance.utils import safe_json_dumps, safe_json_loads
    from knowledge_base.hitl.queue_service import get_pending_questions

    async with db_manager.SessionLocal() as db:
        run = await run_service.load_run_for_worker(db, run_id)
        if not run:
            logger.warning("[GOVERNED JOB] Run not found for run_id=%s", run_id)
            return {"status": "not_found", "run_id": run_id}

        if run.workflow_state == WorkflowState.CANCELLED.value:
            return {"status": "cancelled", "run_id": run_id}

        if run.workflow_state == WorkflowState.CANCEL_REQUESTED.value:
            await run_service.finalize_cancellation_in_worker(
                db,
                run_id=run.run_id,
                company_code=run.company_code,
                connection_id=run.connection_id,
                previous_state=run.workflow_state,
            )
            await db.commit()
            return {"status": "cancelled", "run_id": run_id}

        actual_expected = (
            WorkflowState.SEGMENT_B2_RUNNING
            if run.workflow_state == WorkflowState.SEGMENT_B2_RUNNING.value
            else expected_state
        )
        claimed = await run_service.claim_for_execution(
            db,
            run_id=run.run_id,
            company_code=run.company_code,
            connection_id=run.connection_id,
            expected_waiting_state=actual_expected,
            target_running_state=WorkflowState.SEGMENT_B2_EXECUTING,
        )
        await db.commit()

        if not claimed:
            await db.refresh(run)
            if run.workflow_state == WorkflowState.CANCEL_REQUESTED.value:
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run.run_id,
                    company_code=run.company_code,
                    connection_id=run.connection_id,
                    previous_state=WorkflowState.SEGMENT_B2_EXECUTING.value,
                )
                await db.commit()
                return {"status": "cancelled", "run_id": run_id}
            elif run.workflow_state == WorkflowState.CANCELLED.value:
                return {"status": "cancelled", "run_id": run_id}

            logger.info(
                "[GOVERNED JOB] Segment B2 stale claim ignored run_id=%s expected=%s current=%s",
                run_id,
                expected_state.value,
                run.workflow_state,
            )
            return {"status": "stale", "run_id": run_id}

        run_context = {
            "run_id": run.run_id,
            "company_code": run.company_code,
            "connection_id": run.connection_id,
            "current_round": run.current_round or 0,
        }
        _start_run_heartbeat(
            run_id=run.run_id,
            company_code=run.company_code,
            connection_id=run.connection_id,
            expected_state=WorkflowState.SEGMENT_B2_EXECUTING,
        )
        schema_snapshot = safe_json_loads(run.schema_snapshot_json, default={}) or {}

    from services.job_dispatcher import refresh_governed_kb_celery_task_ttl
    await refresh_governed_kb_celery_task_ttl(run_id)

    try:
        async with db_manager.SessionLocal() as db:
            catalog = SchemaCatalog.from_snapshot(schema_snapshot)
            staged_entities = await staging_service.list_staged_entities(
                db,
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
                run_id=run_context["run_id"],
            )
            staged_rels = await staging_service.list_staged_relationships(
                db,
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
                run_id=run_context["run_id"],
            )
            all_rules = await staging_service.list_rule_proposals(
                db,
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
                run_id=run_context["run_id"],
            )

            # Build accepted_tables only from pending_approval + approved (is_current) relationships.
            # Rejected or invalid rels must not bleed into the working graph.
            accepted_tables = set(catalog.tables.keys())
            for r in staged_rels:
                if r.governance_state in (
                    GovernanceState.PENDING_APPROVAL.value,
                    GovernanceState.APPROVED.value,
                ) or r.is_current:
                    if r.left_table:
                        accepted_tables.add(r.left_table)
                    if r.right_table:
                        accepted_tables.add(r.right_table)

            changed_keys_set = set(changed_record_keys or [])
            affected_keys = await affected_records(
                db,
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
                run_id=run_context["run_id"],
                changed_keys=changed_keys_set,
                round=run_context["current_round"],
            )

            # Re-evaluate affected entities
            for ent in staged_entities:
                if ent.record_key in affected_keys and ent.governance_state == GovernanceState.PENDING_CLARIFICATION.value:
                    if ent.table_name and ent.table_name in catalog.tables:
                        ent.governance_state = GovernanceState.PENDING_APPROVAL.value

            # Re-evaluate affected relationships
            for rel in staged_rels:
                if rel.record_key in affected_keys and rel.governance_state == GovernanceState.PENDING_CLARIFICATION.value:
                    if rel.left_table in accepted_tables and rel.right_table in accepted_tables:
                        rel.governance_state = GovernanceState.PENDING_APPROVAL.value

            affected_rules = [r for r in all_rules if r.record_key in affected_keys]
            validations_with_findings = []
            for rule in affected_rules:
                # Parked / rejected metrics must never re-enter Gate 2 (hamster wheel).
                if rule.governance_state in {
                    GovernanceState.REJECTED.value,
                    GovernanceState.PENDING_REVIEW_MANUAL.value,
                }:
                    continue
                if rule.formula_sql:
                    # Metric / mandatory_filter / derived_logic: re-run expression validator.
                    val = validate_metric_expression(
                        rule.formula_sql,
                        catalog=catalog,
                        accepted_tables=accepted_tables,
                        target_table=rule.target_table,
                        dialect=catalog.dialect,
                    )
                    rule.validation_json = val.model_dump_json()
                    rule.dependency_keys_json = safe_json_dumps(val.dependency_keys)
                    if (
                        rule.rule_type == "metric"
                        and val.status in (
                            ExpressionValidationStatus.VALID,
                            ExpressionValidationStatus.VALID_WITH_WARNING,
                        )
                    ):
                        filled = autofill_metric_contract_fields(rule)
                        if filled:
                            logger.info(
                                "[GOVERNED JOB][STAGE5] Autofilled metric fields run_id=%s record_key=%s fields=%s",
                                run_context["run_id"],
                                rule.record_key,
                                filled,
                            )
                        contract = validate_metric_contract(rule)
                        if contract.complete:
                            rule.governance_state = GovernanceState.PENDING_APPROVAL.value
                            continue
                        # Soft gaps left after autofill → park for owner, do not quiz.
                        logger.info(
                            "[GOVERNED JOB][STAGE5] Parking incomplete metric run_id=%s record_key=%s missing=%s",
                            run_context["run_id"],
                            rule.record_key,
                            contract.missing_fields,
                        )
                        rule.governance_state = GovernanceState.PENDING_REVIEW_MANUAL.value
                        rule.approval_status = ApprovalStatus.PENDING_REVIEW.value
                        rule.validation_json = safe_json_dumps({
                            "status": "unvalidated",
                            "metric_contract": {
                                "status": contract.status,
                                "missing_fields": contract.missing_fields,
                                "parked": True,
                            },
                        })
                        continue
                    # Expression-level findings only (drop checklist metric_*_unresolved).
                    ask_codes = gate2_metric_finding_codes(getattr(val, "finding_codes", None) or [])
                    if val.status in (
                        ExpressionValidationStatus.VALID,
                        ExpressionValidationStatus.VALID_WITH_WARNING,
                    ):
                        rule.governance_state = GovernanceState.PENDING_APPROVAL.value
                    elif ask_codes:
                        val.finding_codes = ask_codes
                        rule.governance_state = GovernanceState.PENDING_CLARIFICATION.value
                        validations_with_findings.append((rule, val))
                    else:
                        # Invalid with no askable finding → park
                        rule.governance_state = GovernanceState.PENDING_REVIEW_MANUAL.value
                        rule.approval_status = ApprovalStatus.PENDING_REVIEW.value
                elif rule.governance_state == GovernanceState.PENDING_CLARIFICATION.value:
                    # Semantic agents persist their structured contract in
                    # evidence_json; description is intentionally plain prose.
                    # Do not parse it as legacy JSON or turn ordinary AI
                    # proposals into a user-facing Gate-2 questionnaire.
                    rule_type = RULE_TYPE_TO_GATE2_DOMAIN.get(
                        rule.rule_type or "", rule.rule_type or ""
                    )
                    if rule_type in {"kpi", "business_rule"}:
                        from knowledge_base.governance.rule_validation import (
                            validate_semantic_rule_contract,
                        )

                        contract = validate_semantic_rule_contract(rule)
                        rule.governance_state = GovernanceState.PENDING_APPROVAL.value
                        rule.approval_status = ApprovalStatus.PENDING_REVIEW.value
                        validation_payload = safe_json_loads(rule.validation_json, default={}) or {}
                        if not isinstance(validation_payload, dict):
                            validation_payload = {}
                        validation_payload["semantic_contract"] = {
                            "complete": contract.complete,
                            "missing_fields": contract.missing_fields,
                        }
                        # Preserve hard parser errors, otherwise label this as
                        # a reviewable proposal rather than an invalid rule.
                        if not validation_payload.get("status"):
                            validation_payload["status"] = "proposal_pending_review"
                        rule.validation_json = safe_json_dumps(validation_payload)
                    else:
                        # Legacy non-formula domains retain their existing
                        # clarification behavior until they have a dedicated
                        # structured contract.
                        desc = safe_json_loads(rule.description or "", default={}) or {}
                        structurally_valid = bool(desc or rule.description)
                        if structurally_valid:
                            rule.governance_state = GovernanceState.PENDING_APPROVAL.value
                        else:
                            rule.governance_state = GovernanceState.PENDING_CLARIFICATION.value
                            val = ExpressionValidation(
                                status=ExpressionValidationStatus.INVALID,
                                errors=[f"Structural validation failed for non-formula rule '{rule.rule_name}' ({rule_type})"],
                                finding_codes=["invalid_rule_dependency"],
                            )
                            validations_with_findings.append((rule, val))

            # Defense in depth: autofill / park incomplete metrics run-wide.
            # Never reopen Gate 2 for soft checklist gaps or already-parked rows.
            finding_keys = {rule.record_key for rule, _ in validations_with_findings}
            for rule in all_rules:
                if rule.rule_type != "metric":
                    continue
                if rule.governance_state in {
                    GovernanceState.REJECTED.value,
                    GovernanceState.PENDING_REVIEW_MANUAL.value,
                    GovernanceState.APPROVED.value,
                }:
                    continue
                autofill_metric_contract_fields(rule)
                contract = validate_metric_contract(rule)
                if contract.complete:
                    if rule.governance_state == GovernanceState.PENDING_CLARIFICATION.value:
                        # Formula already validated earlier, or no formula path — promote soft-complete.
                        if rule.record_key not in finding_keys:
                            rule.governance_state = GovernanceState.PENDING_APPROVAL.value
                    continue
                # Incomplete after autofill → park (owner review), do not quiz.
                rule.governance_state = GovernanceState.PENDING_REVIEW_MANUAL.value
                rule.approval_status = ApprovalStatus.PENDING_REVIEW.value
                validation_payload = safe_json_loads(rule.validation_json, default={}) or {}
                validation_payload["metric_contract"] = {
                    "status": contract.status,
                    "missing_fields": contract.missing_fields,
                    "parked": True,
                }
                rule.validation_json = safe_json_dumps(validation_payload)
                logger.info(
                    "[GOVERNED JOB][STAGE5] Parking incomplete metric (run-wide) run_id=%s record_key=%s missing=%s",
                    run_context["run_id"],
                    rule.record_key,
                    contract.missing_fields,
                )

            new_q_count = 0
            new_round = run_context["current_round"]
            if validations_with_findings:
                new_round = run_context["current_round"] + 1

                # Build subject_key → answered question_id map for this round so new
                # questions can reference the question they supersede.
                from sqlalchemy import select as sa_select
                from models import KBHitlQueue as _Queue
                answered_stmt = sa_select(_Queue).where(
                    _Queue.company_code == run_context["company_code"],
                    _Queue.connection_id == run_context["connection_id"],
                    _Queue.run_id == run_context["run_id"],
                    _Queue.round == run_context["current_round"],
                    _Queue.status == "answered",
                )
                answered_res = await db.execute(answered_stmt)
                answered_rows = answered_res.scalars().all()
                supersedes_map: dict[str, str] = {
                    r.subject_key: r.question_id
                    for r in answered_rows
                    if r.subject_key and r.question_id
                }

                for rule, val in validations_with_findings:
                    subject_key = rule.record_key or f"{rule.rule_type}:{rule.rule_name}"
                    supersedes_id = supersedes_map.get(subject_key)
                    new_q_count += await question_service.generate_and_persist_gate2_questions(
                        db,
                        company_code=run_context["company_code"],
                        connection_id=run_context["connection_id"],
                        run_id=run_context["run_id"],
                        round=new_round,
                        validations=[(rule, val)],
                        supersedes_question_id=supersedes_id,
                    )

            # Check if any blocking questions remain in queue
            pending_questions = await get_pending_questions(
                db,
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
                run_id=run_context["run_id"],
                gate=Gate.SEMANTIC_CLARIFICATION.value,
            )
            blocking_pending = [q for q in pending_questions if q.blocking]

            # Parked (PENDING_REVIEW_MANUAL) must NOT keep Gate 2 open — that is final-review work.
            has_pending_clarification_rows = any(
                item.governance_state == GovernanceState.PENDING_CLARIFICATION.value
                for container in (staged_entities, staged_rels, all_rules)
                for item in container
            )

            if blocking_pending or new_q_count > 0 or has_pending_clarification_rows:
                transitioned = await run_service.transition(
                    db,
                    run_id=run_context["run_id"],
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                    expected=WorkflowState.SEGMENT_B2_EXECUTING,
                    target=WorkflowState.SEMANTIC_CLARIFICATION,
                    current_gate=Gate.SEMANTIC_CLARIFICATION.value,
                    current_round=new_round if new_q_count > 0 else run_context["current_round"],
                )
                next_state = WorkflowState.SEMANTIC_CLARIFICATION.value
            else:
                transitioned = await run_service.transition(
                    db,
                    run_id=run_context["run_id"],
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                    expected=WorkflowState.SEGMENT_B2_EXECUTING,
                    target=WorkflowState.FINAL_REVIEW,
                    clear_gate=True,
                )
                next_state = WorkflowState.FINAL_REVIEW.value

            if not transitioned:
                await db.rollback()
                async with db_manager.SessionLocal() as cancel_db:
                    is_cancelling = await run_service.check_cancellation_requested(
                        cancel_db,
                        run_id=run_context["run_id"],
                        company_code=run_context["company_code"],
                        connection_id=run_context["connection_id"],
                    )
                    if is_cancelling:
                        await run_service.finalize_cancellation_in_worker(
                            cancel_db,
                            run_id=run_context["run_id"],
                            company_code=run_context["company_code"],
                            connection_id=run_context["connection_id"],
                            previous_state=WorkflowState.SEGMENT_B2_EXECUTING.value,
                            reason="Cancellation requested during Segment B2 transition",
                        )
                        await cancel_db.commit()
                        return {"status": "cancelled", "run_id": run_id}
                return {"status": "stale", "run_id": run_id}

            await db.commit()

            if new_q_count > 0 and next_state == WorkflowState.SEMANTIC_CLARIFICATION.value:
                from knowledge_base.governance.hitl_display_rewrite import (
                    enqueue_hitl_display_rewrite,
                )

                await enqueue_hitl_display_rewrite(
                    run_context["run_id"],
                    Gate.SEMANTIC_CLARIFICATION.value,
                )

            auto_published = False
            if next_state == WorkflowState.FINAL_REVIEW.value:
                auto_published = await _auto_publish_ddl_only_review(
                    db,
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                    run_id=run_context["run_id"],
                )
                if not auto_published:
                    from knowledge_base.governance.final_review_snapshot_job import (
                        enqueue_final_review_snapshot,
                        mark_final_review_snapshot_pending,
                    )
                    from knowledge_base.governance.run_service import load_scoped_run

                    run_row = await load_scoped_run(
                        db,
                        run_id=run_context["run_id"],
                        company_code=run_context["company_code"],
                        connection_id=run_context["connection_id"],
                    )
                    mark_final_review_snapshot_pending(run_row)
                    await db.commit()
                    await enqueue_final_review_snapshot(run_context["run_id"])

            return {
                "status": "success",
                "run_id": run_id,
                "next_state": next_state,
                "affected_records_count": len(affected_keys),
                "new_questions_count": new_q_count,
                "auto_published": auto_published,
            }

    except asyncio.CancelledError:
        logger.info("[GOVERNED JOB] Segment B2 asyncio cancelled run_id=%s", run_id)
        await _shield_finalize_cancellation_on_cancel(
            run_id=run_context["run_id"],
            company_code=run_context["company_code"],
            connection_id=run_context["connection_id"],
            previous_state=WorkflowState.SEGMENT_B2_EXECUTING.value,
            reason="Worker received cancellation request",
        )
        return {"status": "cancelled", "run_id": run_id}
    except Exception as exc:
        async with db_manager.SessionLocal() as db:
            is_cancelling = await run_service.check_cancellation_requested(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
            )
            if is_cancelling:
                logger.info("[GOVERNED JOB] Segment B2 exception during cancel run_id=%s", run_id)
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run_context["run_id"],
                    company_code=run_context["company_code"],
                    connection_id=run_context["connection_id"],
                    previous_state=WorkflowState.SEGMENT_B2_EXECUTING.value,
                    reason=f"Cancellation during execution: {exc}",
                )
                await db.commit()
                return {"status": "cancelled", "run_id": run_id}

            logger.exception("[GOVERNED JOB] Segment B2 crashed run_id=%s", run_id)
            await run_service.mark_failed(
                db,
                run_id=run_context["run_id"],
                company_code=run_context["company_code"],
                connection_id=run_context["connection_id"],
                error_class=type(exc).__name__,
                error_message=str(exc),
                failed_state=WorkflowState.SEGMENT_B2_EXECUTING.value,
            )
            await db.commit()
        raise


async def run_segment_c_job(
    *,
    run_id: str,
    expected_state: WorkflowState = WorkflowState.PUBLISH_QUEUED,
) -> dict[str, Any]:
    """
    Claim and execute Segment C (Publication) for a governed run.
    """
    from knowledge_base.governance import publication_service, run_service

    logger.info("[GOVERNED JOB] Segment C job called for run_id=%s", run_id)

    async with db_manager.SessionLocal() as db:
        run_init = await run_service.load_run_for_worker(db, run_id)
        if not run_init:
            logger.warning("[GOVERNED JOB] Segment C run not found for run_id=%s", run_id)
            return {"status": "not_found", "run_id": run_id}

        if run_init.workflow_state == WorkflowState.CANCELLED.value:
            return {"status": "cancelled", "run_id": run_id}

        if run_init.workflow_state == WorkflowState.CANCEL_REQUESTED.value:
            await run_service.finalize_cancellation_in_worker(
                db,
                run_id=run_init.run_id,
                company_code=run_init.company_code,
                connection_id=run_init.connection_id,
                previous_state=run_init.workflow_state,
            )
            await db.commit()
            return {"status": "cancelled", "run_id": run_id}

        # Lock run row atomically before checking state
        run = await run_service.lock_scoped_run(
            db,
            company_code=run_init.company_code,
            connection_id=run_init.connection_id,
            run_id=run_id,
        )

        if run.workflow_state == WorkflowState.COMPLETED.value:
            logger.info("[GOVERNED JOB] Segment C run_id=%s is already completed", run_id)
            return {"status": "success", "run_id": run_id, "state": WorkflowState.COMPLETED.value}

        if run.workflow_state == WorkflowState.CANCELLED.value:
            return {"status": "cancelled", "run_id": run_id}

        if run.workflow_state == WorkflowState.CANCEL_REQUESTED.value:
            await run_service.finalize_cancellation_in_worker(
                db,
                run_id=run.run_id,
                company_code=run.company_code,
                connection_id=run.connection_id,
                previous_state=run.workflow_state,
            )
            await db.commit()
            return {"status": "cancelled", "run_id": run_id}

        expected_val = expected_state.value if hasattr(expected_state, "value") else str(expected_state)
        if run.workflow_state != expected_val:
            if run.workflow_state == WorkflowState.CANCEL_REQUESTED.value:
                await run_service.finalize_cancellation_in_worker(
                    db,
                    run_id=run.run_id,
                    company_code=run.company_code,
                    connection_id=run.connection_id,
                    previous_state=run.workflow_state,
                )
                await db.commit()
                return {"status": "cancelled", "run_id": run_id}
            elif run.workflow_state == WorkflowState.CANCELLED.value:
                return {"status": "cancelled", "run_id": run_id}

            logger.warning(
                "[GOVERNED JOB] Segment C state mismatch for run_id=%s (expected=%s, current=%s)",
                run_id,
                expected_val,
                run.workflow_state,
            )
            return {"status": "stale", "run_id": run_id, "state": run.workflow_state}

        from services.job_dispatcher import refresh_governed_kb_celery_task_ttl
        await refresh_governed_kb_celery_task_ttl(run_id)

        # Check cancellation before transition/promote
        is_cancelling_pre_promote = await run_service.check_cancellation_requested(
            db,
            run_id=run.run_id,
            company_code=run.company_code,
            connection_id=run.connection_id,
        )
        if is_cancelling_pre_promote:
            await db.rollback()
            async with db_manager.SessionLocal() as cancel_db:
                await run_service.finalize_cancellation_in_worker(
                    cancel_db,
                    run_id=run_id,
                    company_code=run_init.company_code,
                    connection_id=run_init.connection_id,
                    previous_state=WorkflowState.PUBLISHING.value,
                    reason="Cancellation requested before promotion",
                )
                await cancel_db.commit()
            return {"status": "cancelled", "run_id": run_id}

        try:
            if run.workflow_state == WorkflowState.PUBLISH_QUEUED.value:
                await run_service.transition_locked(
                    db,
                    run=run,
                    target=WorkflowState.PUBLISHING,
                    clear_gate=True,
                )

            result = await publication_service.promote_run(
                db,
                company_code=run.company_code,
                connection_id=run.connection_id,
                run_id=run.run_id,
                actor_id=run.created_by,
            )
            await db.commit()
            logger.info(
                "[GOVERNED JOB] Segment C completed for run_id=%s graph_version=%s promoted=%d",
                run_id,
                result.graph_version,
                result.promoted_count,
            )
        except asyncio.CancelledError:
            await db.rollback()
            logger.info("[GOVERNED JOB] Segment C asyncio cancelled before promote commit run_id=%s", run_id)
            await _shield_finalize_cancellation_on_cancel(
                run_id=run_id,
                company_code=run_init.company_code,
                connection_id=run_init.connection_id,
                previous_state=WorkflowState.PUBLISHING.value,
                reason="Worker received cancellation request",
            )
            return {"status": "cancelled", "run_id": run_id}
        except Exception as exc:
            await db.rollback()
            async with db_manager.SessionLocal() as check_db:
                is_cancelling = await run_service.check_cancellation_requested(
                    check_db,
                    run_id=run_id,
                    company_code=run_init.company_code,
                    connection_id=run_init.connection_id,
                )
                if is_cancelling:
                    logger.info("[GOVERNED JOB] Segment C exception during cancel run_id=%s", run_id)
                    await run_service.finalize_cancellation_in_worker(
                        check_db,
                        run_id=run_id,
                        company_code=run_init.company_code,
                        connection_id=run_init.connection_id,
                        previous_state=WorkflowState.PUBLISHING.value,
                        reason=f"Cancellation during publishing: {exc}",
                    )
                    await check_db.commit()
                    return {"status": "cancelled", "run_id": run_id}

            logger.error("[GOVERNED JOB] Segment C failed for run_id=%s: %s", run_id, exc, exc_info=True)
            # ── Narrative log: Segment C FAILED ───────────────────────────────────
            try:
                rl_err = get_existing_kb_run_log(run_id)
                if rl_err:
                    rl_err.section("SEGMENT C — FAILED")
                    rl_err.error(f"Error type    : {type(exc).__name__}")
                    rl_err.error(f"Error message : {exc}")
                    rl_err.error("Failed state  : publishing")
                    rl_err.info("Run has been marked FAILED in the database.")
                    rl_err.info("Check Docker logs for the full traceback.")
                close_kb_run_log(run_id)
            except Exception:
                pass
            async with db_manager.SessionLocal() as fail_db:
                await run_service.mark_failed(
                    fail_db,
                    run_id=run_id,
                    company_code=run_init.company_code,
                    connection_id=run_init.connection_id,
                    error_class=type(exc).__name__,
                    error_message=str(exc),
                    failed_state=WorkflowState.PUBLISHING.value,
                )
                await fail_db.commit()
            raise

        # ── POST-COMMIT SIDE EFFECTS (Completed state is sacred, never demoted) ─────
        try:
            # Invalidate graph planner cache if module present
            try:
                from nlsql.agent_core.graph_join_planner import invalidate_graph_cache
                invalidate_graph_cache(company_code=run.company_code, connection_id=run.connection_id, graph_version=result.graph_version)
            except Exception as ex:
                logger.debug("[GOVERNED JOB] Graph cache invalidation skipped: %s", ex)

            # Kick vector outbox drain
            try:
                from services.job_dispatcher import dispatch_drain_vector_outbox
                await dispatch_drain_vector_outbox()
            except Exception as ex:
                logger.warning("[GOVERNED JOB] Failed to trigger vector outbox drain: %s", ex)

            # ── Narrative log: run COMPLETE (close per-run log file) ────────────────────
            try:
                rl_end = get_existing_kb_run_log(run_id)
                if rl_end:
                    rl_end.section("PIPELINE FULLY DISPATCHED")
                    rl_end.stat("Relational promotion", "COMPLETE")
                    rl_end.stat("Graph version", result.graph_version)
                    rl_end.stat("Items promoted to master", result.promoted_count)
                    rl_end.stat("Outbox entries for Qdrant upsert", result.outbox_count)
                    rl_end.ok(
                        "Segment C complete. Vector upsert worker dispatched. "
                        "Check KB_run_logs.txt for Qdrant indexing progress."
                    )
                close_kb_run_log(run_id)
            except Exception as _le:
                logger.debug("[KBRunLog] governed_jobs segment C close log error: %s", _le)

            return {
                "status": "success",
                "run_id": run_id,
                "graph_version": result.graph_version,
                "promoted_count": result.promoted_count,
                "stale_count": result.stale_count,
                "outbox_count": result.outbox_count,
            }
        except asyncio.CancelledError:
            # Promote already committed — never demote completed; treat as success.
            logger.info(
                "[GOVERNED JOB] Segment C CancelledError after promote commit; "
                "keeping completed run_id=%s",
                run_id,
            )
            try:
                close_kb_run_log(run_id)
            except Exception:
                pass
            return {
                "status": "success",
                "run_id": run_id,
                "graph_version": result.graph_version,
                "promoted_count": result.promoted_count,
                "stale_count": result.stale_count,
                "outbox_count": result.outbox_count,
            }
