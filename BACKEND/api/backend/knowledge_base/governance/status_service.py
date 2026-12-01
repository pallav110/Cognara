"""Tenant-scoped status projection for governed KB pipeline runs."""

from __future__ import annotations

from datetime import timezone
from inspect import isawaitable
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from knowledge_base.governance.constants import VectorOutboxStatus, WorkflowState
from knowledge_base.governance.run_service import (
    build_cancellation_projection,
    load_company_run,
)
from knowledge_base.governance.utils import safe_json_loads
from knowledge_base.hitl.queue_service import get_pending_questions


_RUNNING_STATES = {
    WorkflowState.SEGMENT_A_RUNNING.value,
    WorkflowState.SEGMENT_A_EXECUTING.value,
    WorkflowState.SEGMENT_B1_RUNNING.value,
    WorkflowState.SEGMENT_B1_EXECUTING.value,
    WorkflowState.SEGMENT_B2_RUNNING.value,
    WorkflowState.SEGMENT_B2_EXECUTING.value,
    WorkflowState.PUBLISHING.value,
}
_QUEUED_STATES = {
    WorkflowState.CREATED.value,
    WorkflowState.SEGMENT_B1_QUEUED.value,
    WorkflowState.SEGMENT_B2_QUEUED.value,
    WorkflowState.PUBLISH_QUEUED.value,
}
_CLARIFICATION_STATES = {
    WorkflowState.JOIN_CLARIFICATION.value,
    WorkflowState.SEMANTIC_CLARIFICATION.value,
}
_TERMINAL_STATES = {
    WorkflowState.COMPLETED.value,
    WorkflowState.FAILED.value,
    WorkflowState.EXPIRED.value,
    WorkflowState.CANCELLED.value,
}
_WORKFLOW_PROGRESS = {
    WorkflowState.CREATED.value: (0, 0),
    WorkflowState.SEGMENT_A_RUNNING.value: (10, 1),
    WorkflowState.SEGMENT_A_EXECUTING.value: (15, 1),
    WorkflowState.JOIN_CLARIFICATION.value: (25, 2),
    WorkflowState.SEGMENT_B1_QUEUED.value: (30, 2),
    WorkflowState.SEGMENT_B1_RUNNING.value: (45, 3),
    WorkflowState.SEGMENT_B1_EXECUTING.value: (50, 3),
    WorkflowState.SEMANTIC_CLARIFICATION.value: (65, 4),
    WorkflowState.SEGMENT_B2_QUEUED.value: (70, 4),
    WorkflowState.SEGMENT_B2_RUNNING.value: (80, 5),
    WorkflowState.SEGMENT_B2_EXECUTING.value: (85, 5),
    WorkflowState.FINAL_REVIEW.value: (90, 6),
    WorkflowState.PUBLISH_QUEUED.value: (92, 6),
    WorkflowState.PUBLISHING.value: (95, 7),
    WorkflowState.COMPLETED.value: (100, 7),
    WorkflowState.CANCEL_REQUESTED.value: (90, 6),
    WorkflowState.CANCELLED.value: (100, 7),
}
_PROGRESS_TOTAL_STEPS = 7
# Executing states that report per-agent sub-progress. The ceiling is the next
# milestone's percentage; interpolation stops one point short of it so a segment
# in flight can never claim the milestone it has not reached.
_WORKFLOW_PROGRESS_BANDS = {
    WorkflowState.SEGMENT_A_EXECUTING.value: (15, 25),
    WorkflowState.SEGMENT_B1_EXECUTING.value: (50, 65),
}

_SEARCH_READY_STATUSES = {"vector_completed", "not_required", "completed"}
_SEARCH_ACTIVE_STATUSES = {"vector_queued", "pending", "embedding", "qdrant_upsert"}
_SEARCH_RETRY_STATUSES = {
    "vector_degraded", "degraded", "vector_failed", "failed", "provider_blocked"
}


def _run_plan_mode(run: Any) -> str:
    """Return a normalized durable execution-plan mode without trusting defaults."""
    plan = safe_json_loads(getattr(run, "plan_json", None), default={}) or {}
    if not isinstance(plan, dict):
        return ""
    return str(plan.get("mode") or "").strip().lower().replace("-", "_")


async def _find_published_graph_search_source(
    db: AsyncSession,
    *,
    run: Any,
) -> tuple[Any | None, dict[str, Any] | None]:
    """Find the prior graph run whose completed search index serves a value refresh.

    A value-only refresh updates sampled values, not the published graph.  Its own
    vector outbox is intentionally empty, so treating that as a missing index
    would make an already searchable connection look unhealthy.
    """
    if _run_plan_mode(run) != "value_update":
        return None, None

    from models import KBPipelineRun

    rows = (
        await db.execute(
            select(KBPipelineRun)
            .where(
                KBPipelineRun.company_code == run.company_code,
                KBPipelineRun.connection_id == run.connection_id,
                KBPipelineRun.workflow_state == WorkflowState.COMPLETED.value,
                KBPipelineRun.run_id != run.run_id,
            )
            .order_by(KBPipelineRun.completed_at.desc(), KBPipelineRun.id.desc())
        )
    ).scalars().all()
    for candidate in rows:
        # A no-op and another value refresh also reuse a graph; only a real
        # graph-publishing run can be the provenance source.
        if _run_plan_mode(candidate) in {"value_update", "no_op"}:
            continue
        if not getattr(candidate, "graph_version", None):
            continue
        vector_indexing = await _build_vector_indexing_payload(
            db,
            company_code=run.company_code,
            connection_id=run.connection_id,
            run_id=candidate.run_id,
            is_completed=True,
        )
        if vector_indexing["status"] in _SEARCH_READY_STATUSES:
            return candidate, vector_indexing
    return None, None


def _not_required_vector_indexing(source_run_id: str, source: dict[str, Any]) -> dict[str, Any]:
    """Describe no indexing work for this run while retaining auditable provenance."""
    return {
        "status": "not_required",
        "phase": "not_required",
        "total": 0,
        "queued": 0,
        "pending": 0,
        "in_progress": 0,
        "completed": 0,
        "failed": 0,
        "percent": 100,
        "batches_completed": 0,
        "batches_total": 0,
        "last_progress_at": source.get("last_progress_at"),
        "oldest_pending_age_seconds": 0,
        "retrying_count": 0,
        "next_retry_at": None,
        "last_error": None,
        "source_graph_run_id": source_run_id,
        "source_vector_status": source.get("status"),
        "source_vector_completed": int(source.get("completed") or 0),
    }


async def _build_vector_indexing_payload(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    is_completed: bool = False,
) -> dict[str, Any]:
    from datetime import timezone
    from models import KBVectorIndexRun, KBVectorOutbox

    run_stmt = select(KBVectorIndexRun).where(
        KBVectorIndexRun.company_code == company_code,
        KBVectorIndexRun.connection_id == connection_id,
        KBVectorIndexRun.run_id == run_id,
    )
    v_run_res = await db.execute(run_stmt)
    v_run_cand = v_run_res.scalar_one_or_none()
    v_run = v_run_cand if isinstance(v_run_cand, KBVectorIndexRun) else None

    if v_run is not None:
        total = int(v_run.total_items or 0)
        completed = int(v_run.completed_items or 0)
        status_val = str(v_run.status or "not_started")
        return {
            "status": status_val,
            "phase": str(v_run.phase or status_val),
            "total": total,
            "queued": int(v_run.queued_items or 0),
            "pending": int(v_run.queued_items or 0),
            "in_progress": int(v_run.in_progress_items or 0),
            "completed": completed,
            "failed": int(v_run.failed_items or 0),
            "percent": round((completed / total) * 100) if total else (100 if is_completed else 0),
            "batches_completed": int(v_run.batches_completed or 0),
            "batches_total": int(v_run.batches_total or 0),
            "last_progress_at": _iso_utc(v_run.last_progress_at),
            "oldest_pending_age_seconds": 0,
            "retrying_count": 0,
            "next_retry_at": None,
            "last_error": safe_json_loads(v_run.last_error_json, default=None),
        }

    rows = (
        await db.execute(
            select(
                KBVectorOutbox.status,
                func.count(KBVectorOutbox.id),
                func.min(KBVectorOutbox.created_at),
                func.min(KBVectorOutbox.next_attempt_at),
            )
            .where(
                KBVectorOutbox.company_code == company_code,
                KBVectorOutbox.connection_id == connection_id,
                KBVectorOutbox.run_id == run_id,
            )
            .group_by(KBVectorOutbox.status)
        )
    ).all()

    counts = {}
    oldest_created = None
    next_retry_dt = None

    for r in rows:
        st_val = r[0]
        count = r[1]
        min_created = r[2] if len(r) > 2 else None
        min_next_retry = r[3] if len(r) > 3 else None

        st_str = str(st_val)
        counts[st_str] = int(count)
        if st_str in (VectorOutboxStatus.PENDING.value, VectorOutboxStatus.IN_PROGRESS.value):
            if min_created and (oldest_created is None or min_created < oldest_created):
                oldest_created = min_created
            if min_next_retry and (next_retry_dt is None or min_next_retry < next_retry_dt):
                next_retry_dt = min_next_retry

    pending = counts.get(VectorOutboxStatus.PENDING.value, 0)
    in_progress = counts.get(VectorOutboxStatus.IN_PROGRESS.value, 0)
    completed = counts.get(VectorOutboxStatus.COMPLETED.value, 0)
    failed = counts.get(VectorOutboxStatus.FAILED.value, 0)
    total = pending + in_progress + completed + failed

    retrying_res = await db.execute(
        select(func.count(KBVectorOutbox.id)).where(
            KBVectorOutbox.company_code == company_code,
            KBVectorOutbox.connection_id == connection_id,
            KBVectorOutbox.run_id == run_id,
            KBVectorOutbox.status == VectorOutboxStatus.PENDING.value,
            KBVectorOutbox.attempts > 0,
        )
    )
    retrying_count = int(retrying_res.scalar() or 0)

    err_res = await db.execute(
        select(KBVectorOutbox.last_error_json)
        .where(
            KBVectorOutbox.company_code == company_code,
            KBVectorOutbox.connection_id == connection_id,
            KBVectorOutbox.run_id == run_id,
            KBVectorOutbox.last_error_json.is_not(None),
        )
        .order_by(KBVectorOutbox.updated_at.desc())
        .limit(1)
    )
    err_row = err_res.scalar_one_or_none()
    last_error = safe_json_loads(err_row, default=None) if isinstance(err_row, str) else (safe_json_loads(v_run.last_error_json, default=None) if v_run and isinstance(v_run.last_error_json, str) else None)

    from knowledge_base.governance.utils import utcnow
    now = utcnow()
    oldest_pending_age_seconds = 0
    if oldest_created:
        ref_c = oldest_created.replace(tzinfo=timezone.utc) if oldest_created.tzinfo is None else oldest_created
        oldest_pending_age_seconds = max(0, int((now - ref_c).total_seconds()))

    phase = v_run.phase if v_run else (
        "vector_queued"
        if (pending or in_progress)
        else ("vector_completed" if total > 0 and not failed else "not_started")
    )

    if v_run:
        status_val = v_run.status
    elif total == 0:
        # A completed workflow without a checkpoint or outbox evidence is not
        # proof that required search indexing completed.
        status_val = "not_started"
    elif pending or in_progress:
        status_val = "pending"
    elif failed and completed:
        status_val = "degraded"
    elif failed:
        status_val = "failed"
    else:
        status_val = "completed"

    percent = round((completed / total) * 100) if total > 0 else (100 if status_val in ("vector_completed", "not_required") else 0)
    batches_total = (total + 99) // 100 if total > 0 else 0
    batches_completed = completed // 100 if completed > 0 else 0

    return {
        "status": status_val,
        "phase": phase,
        "total": total,
        "queued": pending,
        "pending": pending,
        "in_progress": in_progress,
        "completed": completed,
        "failed": failed,
        "percent": percent,
        "batches_completed": v_run.batches_completed if v_run else batches_completed,
        "batches_total": v_run.batches_total if v_run else batches_total,
        "last_progress_at": (v_run.last_progress_at.isoformat() if v_run and v_run.last_progress_at else None),
        "oldest_pending_age_seconds": oldest_pending_age_seconds,
        "retrying_count": retrying_count,
        "next_retry_at": next_retry_dt.isoformat() if next_retry_dt else None,
        "last_error": last_error,
    }


async def _build_publication_summary(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    vector_indexing: dict[str, Any],
    search_ready: bool,
) -> dict[str, Any]:
    """Return deterministic, count-only completion facts for the UI."""
    from models import KBPipelineArtifact

    result = await db.execute(
        select(KBPipelineArtifact).where(
            KBPipelineArtifact.company_code == company_code,
            KBPipelineArtifact.connection_id == connection_id,
            KBPipelineArtifact.run_id == run_id,
        )
    )
    candidate = result.scalar_one_or_none()
    if isawaitable(candidate):
        candidate = await candidate
    artifact = candidate if isinstance(candidate, KBPipelineArtifact) else None
    published = int(artifact.record_count or 0) if artifact else 0
    rejected = int(artifact.rejected_count or 0) if artifact else 0
    vector_total = int(vector_indexing.get("total") or 0)
    vector_completed = int(vector_indexing.get("completed") or 0)
    return {
        "published_records": published,
        "rejected_records": rejected,
        "supported_now": {
            "knowledge_records": published,
            "search_records": vector_completed if search_ready else 0,
        },
        "not_ready": {
            "rejected_records": rejected,
            "search_records": 0 if search_ready else max(vector_total - vector_completed, 0),
        },
    }


def _status_description(state: str, pending_count: int) -> str:
    descriptions = {
        WorkflowState.CREATED.value: "Pipeline run created and waiting for Segment A dispatch.",
        WorkflowState.SEGMENT_A_RUNNING.value: "Discovering schema and profiling source data.",
        WorkflowState.SEGMENT_A_EXECUTING.value: "Profiling schema and constructing join candidates.",
        WorkflowState.JOIN_CLARIFICATION.value: (
            f"Business relationship choices needed ({pending_count} pending question(s))."
        ),
        WorkflowState.SEGMENT_B1_QUEUED.value: "Business-understanding work is queued.",
        WorkflowState.SEGMENT_B1_RUNNING.value: "Proposing business meaning from verified evidence.",
        WorkflowState.SEGMENT_B1_EXECUTING.value: "Proposing and validating business definitions.",
        WorkflowState.SEMANTIC_CLARIFICATION.value: (
            f"Business definition choices needed ({pending_count} pending question(s))."
        ),
        WorkflowState.SEGMENT_B2_QUEUED.value: "Applying your answers is queued.",
        WorkflowState.SEGMENT_B2_RUNNING.value: "Applying your answers to business definitions.",
        WorkflowState.SEGMENT_B2_EXECUTING.value: "Updating business definitions from your answers.",
        WorkflowState.FINAL_REVIEW.value: "Review approved business knowledge before publish.",
        WorkflowState.PUBLISH_QUEUED.value: "Approved knowledge is queued for publication.",
        WorkflowState.PUBLISHING.value: "Publishing approved business knowledge.",
        WorkflowState.COMPLETED.value: "Knowledge is ready for supported questions.",
        WorkflowState.FAILED.value: "Pipeline execution failed.",
        WorkflowState.EXPIRED.value: "Pipeline run expired.",
        WorkflowState.CANCEL_REQUESTED.value: "Cancellation requested; worker cleanup in progress.",
        WorkflowState.CANCELLED.value: "Pipeline run was cancelled.",
    }
    return descriptions.get(state, f"Workflow state: {state}")


def _as_utc(value):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _iso_utc(value) -> str | None:
    normalized = _as_utc(value)
    return normalized.isoformat() if normalized else None


async def build_run_status_payload(
    db: AsyncSession,
    *,
    company_code: str,
    run_id: str,
    run=None,
    include_pending_questions: bool = True,
    include_vector_details: bool = True,
    include_progress_detail: bool = True,
) -> dict[str, Any]:
    """Build a product-facing status payload using authenticated tenant scope."""
    if run is None:
        run = await load_company_run(db, company_code=company_code, run_id=run_id)
    pending_rows = []
    if include_pending_questions and run.workflow_state in _CLARIFICATION_STATES:
        pending_rows = await get_pending_questions(
            db,
            company_code=company_code,
            connection_id=run.connection_id,
            run_id=run_id,
            gate=run.current_gate or run.workflow_state,
        )

    pending_count = len(pending_rows)
    state = run.workflow_state
    failure = safe_json_loads(run.failure_json, default=None)
    if failure is None and run.failure_json:
        failure = {"message": run.failure_json}
    next_action = "none"
    next_endpoint = None

    if state in _CLARIFICATION_STATES:
        next_action = "answer_questions" if pending_count else "waiting_for_questions"
        if pending_count:
            next_endpoint = f"/kb/runs/{run_id}/hitl/pending?gate={state}"
    elif state in _QUEUED_STATES:
        next_action = "waiting_for_worker"
        next_endpoint = f"/kb/runs/{run_id}/resume"
    elif state in _RUNNING_STATES:
        next_action = "processing"
    elif state == WorkflowState.FINAL_REVIEW.value:
        next_action = "review_and_publish"
        next_endpoint = f"/kb/runs/{run_id}/review"
    elif state == WorkflowState.COMPLETED.value:
        # Refined after vector readiness is loaded below.
        next_action = "completed"
    elif state == WorkflowState.FAILED.value:
        if isinstance(failure, dict) and failure.get("retryable") is True:
            next_action = "retry"
            next_endpoint = f"/kb/runs/{run_id}/retry"
        else:
            next_action = "failed"
    elif state == WorkflowState.EXPIRED.value:
        next_action = "expired"
    elif state == WorkflowState.CANCEL_REQUESTED.value:
        next_action = "cancelling"
    elif state == WorkflowState.CANCELLED.value:
        next_action = "resume"
        next_endpoint = f"/kb/runs/{run_id}/resume"

    vector_indexing = {
        "status": "not_started",
        "phase": "not_started",
        "total": 0,
        "queued": 0,
        "pending": 0,
        "in_progress": 0,
        "completed": 0,
        "failed": 0,
        "percent": 0,
        "batches_completed": 0,
        "batches_total": 0,
        "last_progress_at": None,
        "oldest_pending_age_seconds": 0,
        "retrying_count": 0,
        "next_retry_at": None,
        "last_error": None,
    }
    source_graph_run = None
    if include_vector_details and state in {
        WorkflowState.PUBLISHING.value,
        WorkflowState.COMPLETED.value,
    }:
        vector_indexing = await _build_vector_indexing_payload(
            db,
            company_code=run.company_code,
            connection_id=run.connection_id,
            run_id=run.run_id,
            is_completed=(state == WorkflowState.COMPLETED.value),
        )
        source_graph_run, source_vector_indexing = await _find_published_graph_search_source(
            db,
            run=run,
        )
        if source_graph_run is not None and source_vector_indexing is not None:
            vector_indexing = _not_required_vector_indexing(
                source_graph_run.run_id,
                source_vector_indexing,
            )

    status_message = _status_description(state, pending_count)
    if state == WorkflowState.COMPLETED.value:
        v_st = vector_indexing["status"]
        if v_st in {"vector_failed", "failed"}:
            status_message = (
                "Knowledge publication completed, but vector indexing failed."
            )
        elif v_st in {"vector_degraded", "degraded"}:
            status_message = (
                "Knowledge is live; some search records need retry."
            )
        elif v_st == "provider_blocked":
            status_message = (
                "Knowledge is live, but search indexing is paused because the embedding provider is unavailable."
            )
        elif v_st in {"vector_queued", "pending", "embedding", "qdrant_upsert"}:
            status_message = (
                "Knowledge is published; search indexing is still processing."
            )
        elif source_graph_run is not None:
            status_message = "Value refresh completed; existing search index remains ready."

        if v_st in _SEARCH_ACTIVE_STATUSES:
            next_action = "waiting_for_search"
        elif v_st == "not_started":
            next_action = "investigate_search"
        elif v_st in _SEARCH_RETRY_STATUSES:
            next_action = "retry_search"
            next_endpoint = f"/kb/runs/{run_id}/vector-index/retry"

    progress_percent, progress_step = _WORKFLOW_PROGRESS.get(state, (None, None))

    progress_detail = None
    band = _WORKFLOW_PROGRESS_BANDS.get(state)
    if include_progress_detail and band is not None and progress_percent is not None:
        from knowledge_base.governance.progress_tracker import read_segment_progress

        progress_detail = await read_segment_progress(run.run_id, segment=state)
        if progress_detail:
            # Public status never exposes internal agent node IDs.
            progress_detail = {
                key: value
                for key, value in progress_detail.items()
                if key != "current_node"
            }
            floor_percent, ceiling_percent = band
            span = max(0, ceiling_percent - floor_percent - 1)
            progress_percent = floor_percent + round(progress_detail["fraction"] * span)
            label = progress_detail.get("current_label")
            if label:
                unit_total = int(progress_detail.get("unit_total") or 0)
                unit_completed = int(progress_detail.get("unit_completed") or 0)
                status_message = (
                    f"{label} ({unit_completed}/{unit_total})."
                    if unit_total
                    else f"{label} "
                    f"({progress_detail['completed_nodes']}/{progress_detail['total_nodes']} steps done)."
                )

    pub_complete = state == WorkflowState.COMPLETED.value
    post_pub_complete = pub_complete and vector_indexing["status"] in _SEARCH_READY_STATUSES
    publication_summary = None
    if pub_complete and include_vector_details:
        publication_summary = await _build_publication_summary(
            db,
            company_code=run.company_code,
            connection_id=run.connection_id,
            run_id=run.run_id,
            vector_indexing=vector_indexing,
            search_ready=post_pub_complete,
        )
        published = int(publication_summary.get("published_records") or 0)
        if (
            published <= 0
            and source_graph_run is None
            and vector_indexing["status"] not in {
            "vector_failed",
            "failed",
            "vector_degraded",
            "degraded",
            "provider_blocked",
            }
        ):
            status_message = (
                "Run completed with no approved business knowledge promoted. "
                "Supported questions remain limited until definitions are approved."
            )
    from knowledge_base.governance.utils import utcnow
    server_time = utcnow()
    elapsed_start = _as_utc(run.started_at or run.created_at)
    elapsed_end = _as_utc(run.completed_at) or server_time
    elapsed_seconds = max(0, int((elapsed_end - elapsed_start).total_seconds())) if elapsed_start else 0
    stage2_output = safe_json_loads(
        getattr(run, "stage2_output_json", None), default={}
    ) or {}
    plan_payload = safe_json_loads(getattr(run, "plan_json", None), default={}) or {}
    from config.settings import (
        KB_RUN_MAX_RECOVERY_AGE_SECONDS,
        KB_RUN_PUBLISH_LEASE_SECONDS,
        KB_RUN_QUEUE_REDISPATCH_SECONDS,
        KB_RUN_SEGMENT_A_LEASE_SECONDS,
        KB_RUN_SEGMENT_B1_LEASE_SECONDS,
        KB_RUN_SEGMENT_B2_LEASE_SECONDS,
    )
    from knowledge_base.governance.recovery_decision import decide_recovery_action

    recovery_decision = decide_recovery_action(
        workflow_state=state,
        updated_at=run.updated_at or run.created_at or server_time,
        now=server_time,
        queued_after_seconds=KB_RUN_QUEUE_REDISPATCH_SECONDS,
        max_recovery_age_seconds=KB_RUN_MAX_RECOVERY_AGE_SECONDS,
        execution_lease_seconds={
            WorkflowState.SEGMENT_A_RUNNING.value: KB_RUN_SEGMENT_A_LEASE_SECONDS,
            WorkflowState.SEGMENT_A_EXECUTING.value: KB_RUN_SEGMENT_A_LEASE_SECONDS,
            WorkflowState.SEGMENT_B1_EXECUTING.value: KB_RUN_SEGMENT_B1_LEASE_SECONDS,
            WorkflowState.SEGMENT_B2_EXECUTING.value: KB_RUN_SEGMENT_B2_LEASE_SECONDS,
            WorkflowState.PUBLISHING.value: KB_RUN_PUBLISH_LEASE_SECONDS,
        },
        stage2_checkpoint=stage2_output,
    )
    lease_status = {
        "execution_heartbeat_fresh": "active",
        "execution_lease_expired": "expired",
        "maximum_recovery_age_exceeded": "expired",
        "dispatch_grace_active": "queued",
        "queued_dispatch_stalled": "redispatch_due",
        "cancellation_in_progress": "cancelling",
        "cancellation_sweep_due": "cancellation_finalize_due",
    }.get(recovery_decision.reason, "none")
    retryable = bool(
        state == WorkflowState.FAILED.value
        and isinstance(failure, dict)
        and failure.get("retryable") is True
    )
    resume_available = state in _QUEUED_STATES or state == WorkflowState.CANCELLED.value
    cancel_available = state not in _TERMINAL_STATES and state != WorkflowState.CANCEL_REQUESTED.value
    cancellation = build_cancellation_projection(
        workflow_state=state,
        failure_json=failure,
        completed_at=run.completed_at,
    )

    nlsql_readiness = None
    # During an active run, the durable publication/readiness facts are not
    # final and this extra query delays the first SSE status event.  Compute it
    # only once the run is completed and can actually serve analytical chat.
    if state == WorkflowState.COMPLETED.value:
        try:
            from knowledge_base.governance.readiness_service import compute_connection_readiness
            readiness = await compute_connection_readiness(
                db,
                company_code=run.company_code,
                connection_id=run.connection_id,
                run_id=run.run_id,
            )
            nlsql_readiness = readiness.as_dict()
        except Exception:
            nlsql_readiness = None

    from knowledge_base.governance.async_submit_jobs import (
        FINAL_REVIEW_JOB_KEY,
        get_async_submit_job,
        get_async_submit_jobs_for_response,
        job_is_in_flight,
        merge_async_submit_jobs_for_response,
    )

    async_submit_jobs_payload = await merge_async_submit_jobs_for_response(
        run_id,
        get_async_submit_jobs_for_response(run),
    )
    fr_async_entry = async_submit_jobs_payload.get(FINAL_REVIEW_JOB_KEY) or get_async_submit_job(
        run, FINAL_REVIEW_JOB_KEY
    )
    final_review_submit_in_flight = (
        state == WorkflowState.FINAL_REVIEW.value and job_is_in_flight(fr_async_entry)
    )
    if final_review_submit_in_flight:
        total_fr = int(fr_async_entry.get("total") or 0)
        submit_progress = (
            fr_async_entry.get("submit_progress")
            if isinstance(fr_async_entry.get("submit_progress"), dict)
            else {}
        )
        done_fr = int(submit_progress.get("completed_units") or 0)
        total_units = int(submit_progress.get("total_units") or total_fr or 0)
        submit_pct = int(submit_progress.get("percent") or 0)
        phase = str(submit_progress.get("phase") or "").strip()
        if done_fr and total_units:
            status_message = (
                f"Processing review decisions ({done_fr}/{total_units}, {submit_pct}%)"
                + (f" — {phase}" if phase else "")
                + ". Do not submit again."
            )
        elif phase or submit_pct:
            status_message = (
                f"Processing review decisions ({submit_pct}%)"
                + (f" — {phase}" if phase else "")
                + (f" ({total_fr} decisions)" if total_fr else "")
                + ". Do not submit again."
            )
        else:
            status_message = (
                "Processing your review decisions"
                + (f" ({total_fr} items)" if total_fr else "")
                + ". Do not submit again; poll status until this finishes."
            )
        # Map worker submit percent (0–99) into final-review workflow band (~85–99).
        if phase or submit_pct or done_fr:
            progress_percent = max(85, min(99, 85 + (submit_pct * 14) // 99))
        next_action = "waiting_for_worker"
        next_endpoint = f"/kb/runs/{run_id}/status"

    final_review_snapshot = None
    if state == WorkflowState.FINAL_REVIEW.value:
        from knowledge_base.governance.final_review_snapshot_job import get_final_review_snapshot_status
        from knowledge_base.governance.final_review_surface import projected_batch_meta
        from knowledge_base.governance.review_service import load_final_review_snapshot

        snap = load_final_review_snapshot(run)
        snap_meta = get_final_review_snapshot_status(run)
        summary = (snap or {}).get("summary") if isinstance((snap or {}).get("summary"), dict) else None
        total_items = int((summary or {}).get("total") or snap_meta.get("count") or len((snap or {}).get("items") or []))
        final_review_snapshot = {
            **snap_meta,
            "summary_total": total_items,
            "batch": projected_batch_meta(total_items),
            "meta_endpoint": f"/kb/runs/{run_id}/review/meta",
            "review_endpoint": f"/kb/runs/{run_id}/review",
        }
        snap_status = str(snap_meta.get("status") or "").strip().lower()
        build_progress = snap_meta.get("build_progress") if isinstance(snap_meta.get("build_progress"), dict) else None
        from knowledge_base.governance.final_review_snapshot_job import snapshot_is_servable

        final_review_ui_ready = snapshot_is_servable(snap)
        final_review_snapshot["ui_ready"] = final_review_ui_ready
        final_review_snapshot["build_progress"] = build_progress
        if snap_status in {"pending", "building"} and not final_review_submit_in_flight:
            pct = int((build_progress or {}).get("percent") or 0)
            status_message = (
                f"Preparing business definitions for final review ({pct}%). "
                "The review list will open when the snapshot is ready."
            )
            next_action = "waiting_for_worker"
            next_endpoint = f"/kb/runs/{run_id}/review/meta"

    final_review_ui_ready = False
    if final_review_snapshot is not None:
        final_review_ui_ready = bool(final_review_snapshot.get("ui_ready"))

    return {
        "run_id": run.run_id,
        "company_code": run.company_code,
        "connection_id": run.connection_id,
        "async_submit_jobs": async_submit_jobs_payload,
        "final_review_snapshot": final_review_snapshot,
        "created_by": run.created_by,
        "priority": int(getattr(run, "priority", None) or 5),
        "workflow_state": state,
        "queue": getattr(run, "queue_name", None) or "kb_build",
        "dispatch_status": getattr(run, "dispatch_status", None),
        "queued_at": _iso_utc(getattr(run, "queued_at", None)),
        "last_progress_at": _iso_utc(
            getattr(run, "last_progress_at", None) or run.updated_at
        ),
        "knowledge_published": pub_complete,
        "search_ready": post_pub_complete,
        "nlsql_readiness": nlsql_readiness,
        "analytics_ready": bool((nlsql_readiness or {}).get("analytics_ready")),
        "blocking_reason": getattr(run, "blocking_reason", None),
        "last_safe_checkpoint": recovery_decision.last_safe_checkpoint,
        "lease_status": lease_status,
        "retryable": retryable,
        "resume_available": resume_available,
        "cancel_available": cancel_available,
        "cancellation": cancellation,
        "recovery_attempt": int(plan_payload.get("failure_retry_attempts") or 0),
        "status_endpoint": f"/kb/runs/{run_id}/status",
        "events_endpoint": f"/kb/runs/{run_id}/events",
        "current_gate": run.current_gate,
        "current_round": run.current_round,
        "schema_fingerprint": run.schema_fingerprint,
        "technical_discovery": safe_json_loads(
            getattr(run, "discovery_summary_json", None), default=None
        ),
        "technical_discovery_ready": bool(stage2_output.get("complete")),
        "technical_output_counts": stage2_output.get("counts"),
        "graph_version": run.graph_version,
        "source_graph_run_id": (
            source_graph_run.run_id if source_graph_run is not None else None
        ),
        "source_graph_version": (
            source_graph_run.graph_version if source_graph_run is not None else None
        ),
        "has_pending_questions": pending_count > 0,
        "pending_questions_count": pending_count,
        "next_action": next_action,
        "next_endpoint": next_endpoint,
        "status_message": status_message,
        "progress_percent": progress_percent,
        "progress_step": progress_step,
        "progress_total_steps": _PROGRESS_TOTAL_STEPS,
        "progress_detail": progress_detail,
        "action_required": state in _CLARIFICATION_STATES
        or (
            state == WorkflowState.FINAL_REVIEW.value
            and not final_review_submit_in_flight
            and final_review_ui_ready
        )
        or (state == WorkflowState.FAILED.value and next_action == "retry"),
        "final_review_ui_ready": final_review_ui_ready,
        # Failed/expired/cancelled are always terminal for UX (do not wait on vector).
        # Completed stays open until vector indexing is terminal so search_ready can catch up.
        "is_terminal": (
            state in {
                WorkflowState.CANCELLED.value,
                WorkflowState.FAILED.value,
                WorkflowState.EXPIRED.value,
            }
            or (
                state == WorkflowState.COMPLETED.value
                and is_vector_indexing_terminal(vector_indexing["status"])
            )
        ),
        "publication_complete": pub_complete,
        "post_publish_complete": post_pub_complete,
        "publication_summary": publication_summary,
        "has_warnings": vector_indexing["status"] in {"vector_failed", "failed", "vector_degraded", "degraded", "provider_blocked"},
        "vector_indexing": vector_indexing,
        "failure": failure,
        "server_time": server_time.isoformat(),
        "elapsed_seconds": elapsed_seconds,
        "created_at": _iso_utc(run.created_at),
        "updated_at": _iso_utc(run.updated_at),
        "started_at": _iso_utc(run.started_at),
        "completed_at": _iso_utc(run.completed_at),
    }


def is_terminal_state(state: str) -> bool:
    return state in _TERMINAL_STATES


def is_vector_indexing_terminal(status: str) -> bool:
    return status in {
        "vector_completed", "vector_degraded", "vector_failed", "not_required",
        "completed", "failed", "degraded", "provider_blocked",
    }


def is_action_required_state(state: str) -> bool:
    return state in _CLARIFICATION_STATES or state == WorkflowState.FINAL_REVIEW.value
