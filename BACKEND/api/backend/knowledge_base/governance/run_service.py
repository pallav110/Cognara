"""
Governed Run Service for the KB Pipeline.

Manages durable pipeline run lifecycle, compare-and-set state transitions,
locking, failure recording, and execution scoping.

Only this service is allowed to mutate `workflow_state` on `KBPipelineRun`.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models import KBPipelineRun
from knowledge_base.governance.constants import WorkflowState, Gate
from knowledge_base.governance.recovery_decision import decide_recovery_action
from knowledge_base.governance.utils import (
    utcnow,
    canonical_json,
    compute_schema_fingerprint,
    safe_json_dumps,
    safe_json_loads,
)

logger = logging.getLogger(__name__)

_MYSQL_RETRYABLE_LOCK_ERRORS = {1205, 1213}


def _mysql_error_code(exc: BaseException) -> Optional[int]:
    original = getattr(exc, "orig", None)
    args = getattr(original, "args", ())
    if not args:
        return None
    try:
        return int(args[0])
    except (TypeError, ValueError):
        return None


def is_mysql_lock_wait_error(exc: BaseException) -> bool:
    """True for InnoDB lock wait timeout (1205) or deadlock (1213)."""
    return _mysql_error_code(exc) in _MYSQL_RETRYABLE_LOCK_ERRORS


class RunNotFoundError(Exception):
    """Raised when a run cannot be found for the given scope."""
    pass


class InvalidStateTransitionError(Exception):
    """Raised when an illegal or stale workflow transition is attempted."""
    pass


class ActiveRunConflictError(Exception):
    """Raised when resuming a cancelled run would conflict with another active run."""

    def __init__(self, active_run_id: str):
        self.active_run_id = active_run_id
        super().__init__(f"Another active KB run is already active: {active_run_id}")


class ResumeCancelledRunError(Exception):
    """Raised when a cancelled run cannot be restored to a resumable workflow state."""
    pass


class RetryFailedRunError(Exception):
    """Raised when a failed run cannot be restored to a retryable checkpoint."""
    pass


def build_cancellation_projection(
    *,
    workflow_state: str,
    failure_json: Any = None,
    completed_at: Any = None,
) -> dict[str, Any]:
    """Return one additive source of truth for cancellation UI and APIs."""
    failure = (
        failure_json
        if isinstance(failure_json, dict)
        else safe_json_loads(failure_json, default={}) or {}
    )
    requested = workflow_state == WorkflowState.CANCEL_REQUESTED.value
    cancelled = workflow_state == WorkflowState.CANCELLED.value
    requested_at = failure.get("cancel_requested_at") if requested or cancelled else None
    cancelled_at = failure.get("cancelled_at") if cancelled else None
    if cancelled and not cancelled_at and completed_at is not None:
        value = completed_at
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            cancelled_at = value.isoformat()

    duration_ms = None
    if requested_at and cancelled_at:
        try:
            start = datetime.fromisoformat(str(requested_at).replace("Z", "+00:00"))
            end = datetime.fromisoformat(str(cancelled_at).replace("Z", "+00:00"))
            duration_ms = max(0, int((end - start).total_seconds() * 1000))
        except (TypeError, ValueError):
            duration_ms = None

    return {
        "status": "cancelled" if cancelled else "requested" if requested else "not_requested",
        "is_final": cancelled,
        "previous_state": failure.get("previous_state") if requested or cancelled else None,
        "requested_at": requested_at,
        "cancelled_at": cancelled_at,
        "duration_ms": duration_ms,
    }


async def heartbeat_execution(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
    expected_state: WorkflowState,
) -> bool:
    """Refresh an active worker lease without changing pipeline state."""
    result = await db.execute(
        update(KBPipelineRun)
        .where(
            KBPipelineRun.run_id == run_id,
            KBPipelineRun.company_code == company_code,
            KBPipelineRun.connection_id == connection_id,
            KBPipelineRun.workflow_state == expected_state.value,
        )
        .values(updated_at=utcnow(), last_progress_at=utcnow())
    )
    await db.flush()
    refreshed = bool(result.rowcount)
    if not refreshed:
        logger.warning(
            "KB_RUN_HEARTBEAT_SKIPPED run_id=%s connection_id=%s expected_state=%s",
            run_id,
            connection_id,
            expected_state.value,
        )
    return refreshed


async def create_run(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
    created_by: Optional[int],
    schema_snapshot: dict[str, Any] | str,
    document_manifest: list[dict[str, Any]] | str,
    plan_json: Optional[dict[str, Any] | str] = None,
    capability_config_snapshot: Optional[dict[str, Any] | str] = None,
    input_snapshot_version: Optional[int] = None,
    queue_name: str = "kb_build",
    dispatch_status: str = "pending",
    queued_at: Optional[Any] = None,
    graph_version: Optional[str] = None,
    priority: int = 5,
) -> KBPipelineRun:
    """
    Create and persist a new KBPipelineRun in the 'created' state.
    """
    snapshot_str = schema_snapshot if isinstance(schema_snapshot, str) else canonical_json(schema_snapshot)
    manifest_str = document_manifest if isinstance(document_manifest, str) else canonical_json(document_manifest)
    if plan_json is None:
        raise ValueError("A persisted execution plan is required")
    plan_str = plan_json if isinstance(plan_json, str) else canonical_json(plan_json)
    capability_config_str = (
        capability_config_snapshot
        if isinstance(capability_config_snapshot, str)
        else safe_json_dumps(capability_config_snapshot)
    )
    fingerprint = compute_schema_fingerprint(snapshot_str)

    from services.priority_manager import normalize_kb_run_priority

    run = KBPipelineRun(
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
        priority=normalize_kb_run_priority(priority),
        created_by=created_by,
        workflow_state=WorkflowState.CREATED.value,
        current_gate=None,
        current_round=0,
        schema_fingerprint=fingerprint,
        schema_snapshot_json=snapshot_str,
        document_manifest_json=manifest_str,
        plan_json=plan_str,
        input_snapshot_version=input_snapshot_version,
        capability_config_snapshot_json=capability_config_str,
        queue_name=queue_name,
        dispatch_status=dispatch_status,
        queued_at=queued_at,
        last_progress_at=utcnow(),
        graph_version=graph_version,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(run)
    await db.flush()
    logger.info(
        "KB_RUN_CREATED run_id=%s connection_id=%s state=%s queue=%s "
        "dispatch_status=%s priority=%s snapshot_version=%s",
        run_id,
        connection_id,
        WorkflowState.CREATED.value,
        queue_name,
        dispatch_status,
        run.priority,
        input_snapshot_version,
    )
    return run


async def load_scoped_run(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
) -> KBPipelineRun:
    """
    Load a run by run_id, scoped strictly by company_code and connection_id.
    Raises RunNotFoundError if not found (or if cross-tenant access).
    """
    stmt = select(KBPipelineRun).where(
        KBPipelineRun.run_id == run_id,
        KBPipelineRun.company_code == company_code,
        KBPipelineRun.connection_id == connection_id,
    )
    result = await db.execute(stmt)
    run = result.scalar_one_or_none()
    if not run:
        raise RunNotFoundError(f"Run '{run_id}' not found for scope ({company_code}, {connection_id})")
    return run


async def load_company_run(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
) -> KBPipelineRun:
    """Load a run using authenticated tenant scope and derive its connection."""
    stmt = select(KBPipelineRun).where(
        KBPipelineRun.run_id == run_id,
        KBPipelineRun.company_code == company_code,
    )
    result = await db.execute(stmt)
    run = result.scalar_one_or_none()
    if not run:
        raise RunNotFoundError(f"Run '{run_id}' not found for company '{company_code}'")
    return run


async def lock_scoped_run(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
) -> KBPipelineRun:
    """
    Load and lock a run using FOR UPDATE, scoped strictly by company_code and connection_id.
    """
    stmt = (
        select(KBPipelineRun)
        .where(
            KBPipelineRun.run_id == run_id,
            KBPipelineRun.company_code == company_code,
            KBPipelineRun.connection_id == connection_id,
        )
        .with_for_update()
    )
    result = await db.execute(stmt)
    run = result.scalar_one_or_none()
    if not run:
        raise RunNotFoundError(f"Run '{run_id}' not found for scope ({company_code}, {connection_id})")
    return run


async def load_run_for_worker(
    db: AsyncSession,
    run_id: str,
) -> KBPipelineRun:
    """
    Load a run by run_id for worker execution boundaries.
    """
    stmt = select(KBPipelineRun).where(KBPipelineRun.run_id == run_id)
    result = await db.execute(stmt)
    run = result.scalar_one_or_none()
    if not run:
        raise RunNotFoundError(f"Run '{run_id}' not found for worker processing")
    return run


async def transition(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
    expected: WorkflowState,
    target: WorkflowState,
    current_gate: Optional[str] = None,
    current_round: Optional[int] = None,
    clear_gate: bool = False,
) -> bool:
    """
    Atomic compare-and-set state transition.
    Returns True if row was updated (1 row match), False if state changed concurrently.
    """
    expected_val = expected.value if hasattr(expected, "value") else str(expected)
    target_val = target.value if hasattr(target, "value") else str(target)

    values_dict: dict[str, Any] = {
        "workflow_state": target_val,
        "updated_at": utcnow(),
        "last_progress_at": utcnow(),
    }
    if clear_gate:
        values_dict["current_gate"] = None
    elif current_gate is not None:
        values_dict["current_gate"] = current_gate
    if current_round is not None:
        values_dict["current_round"] = current_round

    if target_val in (WorkflowState.SEGMENT_A_RUNNING.value, WorkflowState.SEGMENT_A_EXECUTING.value) and expected_val == WorkflowState.CREATED.value:
        values_dict["started_at"] = utcnow()
    elif target_val in (WorkflowState.COMPLETED.value, WorkflowState.FAILED.value, WorkflowState.EXPIRED.value, WorkflowState.CANCELLED.value):
        values_dict["completed_at"] = utcnow()

    stmt = (
        update(KBPipelineRun)
        .where(
            KBPipelineRun.run_id == run_id,
            KBPipelineRun.company_code == company_code,
            KBPipelineRun.connection_id == connection_id,
            KBPipelineRun.workflow_state == expected_val,
        )
        .values(**values_dict)
    )
    result = await db.execute(stmt)
    transitioned = result.rowcount == 1
    log = logger.info if transitioned else logger.warning
    log(
        "KB_RUN_TRANSITION run_id=%s connection_id=%s expected_state=%s "
        "target_state=%s result=%s gate=%s round=%s",
        run_id,
        connection_id,
        expected_val,
        target_val,
        "applied" if transitioned else "stale_noop",
        current_gate,
        current_round,
    )
    return transitioned


async def transition_locked(
    db: AsyncSession,
    run: KBPipelineRun,
    target: WorkflowState | str,
    *,
    current_gate: Optional[str] = None,
    current_round: Optional[int] = None,
    clear_gate: bool = False,
) -> bool:
    """
    Transition a run that is already loaded and locked in the current session.
    """
    previous_state = run.workflow_state
    target_val = target.value if hasattr(target, "value") else str(target)
    run.workflow_state = target_val
    if clear_gate:
        run.current_gate = None
    elif current_gate is not None:
        run.current_gate = current_gate
    if current_round is not None:
        run.current_round = current_round

    if target_val in (WorkflowState.COMPLETED.value, WorkflowState.FAILED.value, WorkflowState.EXPIRED.value, WorkflowState.CANCELLED.value):
        run.completed_at = utcnow()

    run.updated_at = utcnow()
    run.last_progress_at = utcnow()
    await db.flush()
    logger.info(
        "KB_RUN_TRANSITION_LOCKED run_id=%s connection_id=%s previous_state=%s "
        "target_state=%s gate=%s round=%s",
        run.run_id,
        run.connection_id,
        previous_state,
        target_val,
        current_gate,
        current_round,
    )
    return True


async def claim_for_execution(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
    expected_waiting_state: WorkflowState,
    target_running_state: WorkflowState,
) -> bool:
    """
    Claim execution state transition for worker start (e.g. created -> segment_a_running).
    """
    return await transition(
        db,
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
        expected=expected_waiting_state,
        target=target_running_state,
    )


async def mark_failed(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
    error_class: str,
    error_message: str,
    failed_state: str,
    blocking_reason: Optional[str] = None,
    retryable: Optional[bool] = None,
) -> bool:
    """
    Sanitize and record a run failure payload, transitioning state to 'failed'.
    Refuses to mutate if state is already terminal or cancellation requested.
    Credentials or raw prompts must NOT be stored in failure_json.
    """
    retry_target = map_cancelled_previous_state_to_resume_target(failed_state)
    auto_retryable = bool(
        retry_target and is_dispatchable_resume_state(retry_target)
    )
    sanitized_failure = {
        "error_class": error_class,
        "error_message": error_message[:1024],  # truncate long error traces
        "failed_state": failed_state,
        "failed_at": utcnow().isoformat(),
        "retryable": auto_retryable if retryable is None else bool(retryable),
    }
    failure_values = {
        "workflow_state": WorkflowState.FAILED.value,
        "failure_json": canonical_json(sanitized_failure),
        "completed_at": utcnow(),
        "updated_at": utcnow(),
        "last_progress_at": utcnow(),
    }
    if blocking_reason:
        failure_values["blocking_reason"] = blocking_reason[:255]

    stmt = (
        update(KBPipelineRun)
        .where(
            KBPipelineRun.run_id == run_id,
            KBPipelineRun.company_code == company_code,
            KBPipelineRun.connection_id == connection_id,
            KBPipelineRun.workflow_state.notin_([
                WorkflowState.CANCEL_REQUESTED.value,
                WorkflowState.CANCELLED.value,
                WorkflowState.COMPLETED.value,
                WorkflowState.FAILED.value,
                WorkflowState.EXPIRED.value,
            ]),
        )
        .values(**failure_values)
    )
    result = await db.execute(stmt)
    marked = result.rowcount == 1
    log = logger.error if marked else logger.warning
    log(
        "KB_RUN_FAILURE_RECORDED run_id=%s connection_id=%s failed_state=%s "
        "error_class=%s retryable=%s blocking_reason=%s result=%s",
        run_id,
        connection_id,
        failed_state,
        error_class,
        sanitized_failure["retryable"],
        blocking_reason,
        "applied" if marked else "terminal_or_stale_noop",
    )
    return marked


_TERMINAL_STATES = frozenset({
    WorkflowState.COMPLETED.value,
    WorkflowState.FAILED.value,
    WorkflowState.EXPIRED.value,
    WorkflowState.CANCELLED.value,
})

_CANCELLABLE_STATES = frozenset({
    WorkflowState.CREATED.value,
    WorkflowState.SEGMENT_A_RUNNING.value,
    WorkflowState.SEGMENT_A_EXECUTING.value,
    WorkflowState.JOIN_CLARIFICATION.value,
    WorkflowState.SEGMENT_B1_QUEUED.value,
    WorkflowState.SEGMENT_B1_RUNNING.value,
    WorkflowState.SEGMENT_B1_EXECUTING.value,
    WorkflowState.SEMANTIC_CLARIFICATION.value,
    WorkflowState.SEGMENT_B2_QUEUED.value,
    WorkflowState.SEGMENT_B2_RUNNING.value,
    WorkflowState.SEGMENT_B2_EXECUTING.value,
    WorkflowState.FINAL_REVIEW.value,
    WorkflowState.PUBLISH_QUEUED.value,
    WorkflowState.PUBLISHING.value,
})

_IMMEDIATE_CANCEL_STATES = frozenset({
    WorkflowState.JOIN_CLARIFICATION.value,
    WorkflowState.SEMANTIC_CLARIFICATION.value,
    WorkflowState.FINAL_REVIEW.value,
})

_WORKER_CANCEL_STATES = frozenset({
    WorkflowState.SEGMENT_A_EXECUTING.value,
    WorkflowState.SEGMENT_B1_EXECUTING.value,
    WorkflowState.SEGMENT_B2_EXECUTING.value,
    WorkflowState.PUBLISHING.value,
})

_EXECUTING_TO_DISPATCHABLE: dict[str, str] = {
    WorkflowState.SEGMENT_A_EXECUTING.value: WorkflowState.CREATED.value,
    WorkflowState.SEGMENT_A_RUNNING.value: WorkflowState.CREATED.value,
    WorkflowState.SEGMENT_B1_EXECUTING.value: WorkflowState.SEGMENT_B1_RUNNING.value,
    WorkflowState.SEGMENT_B2_EXECUTING.value: WorkflowState.SEGMENT_B2_RUNNING.value,
    WorkflowState.PUBLISHING.value: WorkflowState.PUBLISH_QUEUED.value,
}

_HITL_RESUME_STATES = frozenset({
    WorkflowState.JOIN_CLARIFICATION.value,
    WorkflowState.SEMANTIC_CLARIFICATION.value,
    WorkflowState.FINAL_REVIEW.value,
})

_QUEUED_RESUME_STATES = frozenset({
    WorkflowState.CREATED.value,
    WorkflowState.SEGMENT_B1_QUEUED.value,
    WorkflowState.SEGMENT_B1_RUNNING.value,
    WorkflowState.SEGMENT_B2_QUEUED.value,
    WorkflowState.SEGMENT_B2_RUNNING.value,
    WorkflowState.PUBLISH_QUEUED.value,
})

_DISPATCHABLE_RESUME_STATES = _QUEUED_RESUME_STATES


def map_cancelled_previous_state_to_resume_target(previous_state: str) -> str | None:
    """
    Map a pre-cancel workflow state to the state a cancelled run should restore to.

    Executing states map to their dispatchable predecessor (same as stalled-run recovery).
    HITL/review and already-queued states restore as-is.
    """
    if previous_state in _EXECUTING_TO_DISPATCHABLE:
        return _EXECUTING_TO_DISPATCHABLE[previous_state]
    if previous_state in _HITL_RESUME_STATES:
        return previous_state
    if previous_state in _QUEUED_RESUME_STATES:
        return previous_state
    return None


def is_dispatchable_resume_state(state: str) -> bool:
    return state in _DISPATCHABLE_RESUME_STATES


async def request_cancellation(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
) -> tuple[bool, str]:
    """
    Atomic CAS transition from any cancellable state to 'cancel_requested'.
    Returns (True, previous_state) if successful, or (False, current_state).
    """
    run = await load_scoped_run(
        db,
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
    )
    current_state = run.workflow_state
    if current_state in _TERMINAL_STATES or current_state == WorkflowState.CANCEL_REQUESTED.value:
        logger.info(
            "KB_RUN_CANCEL_REQUEST_NOOP run_id=%s connection_id=%s state=%s reason=terminal_or_pending",
            run_id,
            connection_id,
            current_state,
        )
        return False, current_state

    if current_state not in _CANCELLABLE_STATES:
        logger.warning(
            "KB_RUN_CANCEL_REQUEST_REJECTED run_id=%s connection_id=%s state=%s reason=unsupported_state",
            run_id,
            connection_id,
            current_state,
        )
        return False, current_state

    cancel_requested_at = utcnow()
    cancel_requested_payload = {
        "reason": "cancel_requested",
        "previous_state": current_state,
        "cancel_requested_at": cancel_requested_at.isoformat(),
    }
    stmt = (
        update(KBPipelineRun)
        .where(
            KBPipelineRun.run_id == run_id,
            KBPipelineRun.company_code == company_code,
            KBPipelineRun.connection_id == connection_id,
            KBPipelineRun.workflow_state == current_state,
        )
        .values(
            workflow_state=WorkflowState.CANCEL_REQUESTED.value,
            failure_json=canonical_json(cancel_requested_payload),
            updated_at=cancel_requested_at,
            last_progress_at=cancel_requested_at,
        )
    )
    result = await db.execute(stmt)
    if result.rowcount == 1:
        logger.info(
            "KB_RUN_CANCEL_REQUESTED run_id=%s connection_id=%s previous_state=%s",
            run_id,
            connection_id,
            current_state,
        )
        return True, current_state
    logger.warning(
        "KB_RUN_CANCEL_REQUEST_STALE run_id=%s connection_id=%s expected_state=%s",
        run_id,
        connection_id,
        current_state,
    )
    return False, current_state


async def mark_cancelled(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
    reason: Optional[str] = "cancelled",
    detail: Optional[str] = None,
    previous_state: Optional[str] = None,
    cancel_requested_at: Optional[str] = None,
) -> bool:
    """
    Finalize run state to 'cancelled', clearing gate and recording failure_json.
    Requires workflow_state to be 'cancel_requested'. Returns True if updated or
    if state is already 'cancelled' (idempotent), False otherwise.
    """
    existing_res = await db.execute(
        select(KBPipelineRun.workflow_state, KBPipelineRun.failure_json).where(
            KBPipelineRun.run_id == run_id,
            KBPipelineRun.company_code == company_code,
            KBPipelineRun.connection_id == connection_id,
        ).with_for_update()
    )
    existing_row = existing_res.first()
    existing_state = existing_row[0] if existing_row else None
    existing_data = safe_json_loads(existing_row[1], default={}) if existing_row else {}
    existing_data = existing_data if isinstance(existing_data, dict) else {}
    if existing_state == WorkflowState.CANCELLED.value:
        logger.info(
            "KB_RUN_CANCEL_FINALIZE_NOOP run_id=%s connection_id=%s current_state=%s idempotent=True",
            run_id,
            connection_id,
            existing_state,
        )
        return True

    resolved_previous_state = previous_state
    stored_previous = existing_data.get("previous_state")
    if stored_previous and stored_previous != WorkflowState.CANCEL_REQUESTED.value:
        resolved_previous_state = stored_previous
    cancelled_at = utcnow()

    sanitized_cancellation = {
        "reason": reason or "cancelled",
        "detail": (detail[:1024] if detail else "Pipeline run cancelled by user request"),
        "previous_state": resolved_previous_state,
        "cancel_requested_at": (
            cancel_requested_at or existing_data.get("cancel_requested_at")
        ),
        "cancelled_at": cancelled_at.isoformat(),
    }
    stmt = (
        update(KBPipelineRun)
        .where(
            KBPipelineRun.run_id == run_id,
            KBPipelineRun.company_code == company_code,
            KBPipelineRun.connection_id == connection_id,
            KBPipelineRun.workflow_state == WorkflowState.CANCEL_REQUESTED.value,
        )
        .values(
            workflow_state=WorkflowState.CANCELLED.value,
            current_gate=None,
            failure_json=canonical_json(sanitized_cancellation),
            completed_at=cancelled_at,
            updated_at=cancelled_at,
        )
    )
    result = await db.execute(stmt)
    if result.rowcount == 1:
        projection = build_cancellation_projection(
            workflow_state=WorkflowState.CANCELLED.value,
            failure_json=sanitized_cancellation,
            completed_at=cancelled_at,
        )
        logger.info(
            "KB_RUN_CANCELLED run_id=%s connection_id=%s previous_state=%s duration_ms=%s",
            run_id,
            connection_id,
            resolved_previous_state,
            projection["duration_ms"],
        )
        return True

    stmt_check = select(KBPipelineRun.workflow_state).where(
        KBPipelineRun.run_id == run_id,
        KBPipelineRun.company_code == company_code,
        KBPipelineRun.connection_id == connection_id,
    )
    res = await db.execute(stmt_check)
    current_state = res.scalar_one_or_none()
    idempotent = current_state == WorkflowState.CANCELLED.value
    logger.info(
        "KB_RUN_CANCEL_FINALIZE_NOOP run_id=%s connection_id=%s current_state=%s idempotent=%s",
        run_id,
        connection_id,
        current_state,
        idempotent,
    )
    return idempotent


async def expire_stalled_runs(
    db: AsyncSession,
    *,
    older_than_seconds: int = 24 * 60 * 60,
) -> int:
    """
    Expire non-terminal runs that have not been updated within the configured age.
    """
    cutoff = utcnow() - timedelta(seconds=older_than_seconds)
    stmt = (
        update(KBPipelineRun)
        .where(
            KBPipelineRun.workflow_state.notin_([
                WorkflowState.COMPLETED.value,
                WorkflowState.FAILED.value,
                WorkflowState.EXPIRED.value,
                WorkflowState.CANCELLED.value,
                WorkflowState.CANCEL_REQUESTED.value,
            ]),
            KBPipelineRun.updated_at < cutoff,
        )
        .values(
            workflow_state=WorkflowState.EXPIRED.value,
            completed_at=utcnow(),
            updated_at=utcnow(),
        )
    )
    result = await db.execute(stmt)
    stopped_count = result.rowcount or 0
    logger.info(
        "KB_RUN_CANCEL_OUTBOX_STOPPED run_id=%s connection_id=%s row_count=%s",
        run_id,
        connection_id,
        stopped_count,
    )
    return stopped_count


def resume_request_for_state(state: str | WorkflowState) -> dict[str, WorkflowState] | None:
    """
    Return the expected/target transition needed to resume work from a waiting state.
    """
    value = state.value if isinstance(state, WorkflowState) else str(state)
    if value == WorkflowState.CREATED.value:
        return {
            "expected_state": WorkflowState.CREATED,
            "target_state": WorkflowState.SEGMENT_A_RUNNING,
        }
    if value == WorkflowState.JOIN_CLARIFICATION.value:
        return {
            "expected_state": WorkflowState.JOIN_CLARIFICATION,
            "target_state": WorkflowState.SEGMENT_B1_RUNNING,
        }
    if value == WorkflowState.SEMANTIC_CLARIFICATION.value:
        return {
            "expected_state": WorkflowState.SEMANTIC_CLARIFICATION,
            "target_state": WorkflowState.SEGMENT_B2_RUNNING,
        }
    return None


async def recover_stalled_runs(
    db: AsyncSession,
    *,
    now=None,
    queued_after_seconds: int,
    max_recovery_age_seconds: int,
    segment_a_lease_seconds: int,
    segment_b1_lease_seconds: int,
    segment_b2_lease_seconds: int,
    publish_lease_seconds: int,
    limit: int = 50,
) -> list[dict[str, str]]:
    """Atomically reclaim queued or executing runs whose worker lease expired.

    Executing states are reset to their dispatchable predecessor only after the
    corresponding Celery hard time limit plus grace. Queued states are merely
    touched before re-dispatch so repeated scheduler ticks cannot flood RabbitMQ.
    """
    current_time = now or utcnow()
    queued_cutoff = current_time - timedelta(seconds=queued_after_seconds)
    execution_lease_seconds = {
        WorkflowState.SEGMENT_A_RUNNING.value: segment_a_lease_seconds,
        WorkflowState.SEGMENT_A_EXECUTING.value: segment_a_lease_seconds,
        WorkflowState.SEGMENT_B1_EXECUTING.value: segment_b1_lease_seconds,
        WorkflowState.SEGMENT_B2_EXECUTING.value: segment_b2_lease_seconds,
        WorkflowState.PUBLISHING.value: publish_lease_seconds,
    }
    execution_recovery = {
        state: (
            map_cancelled_previous_state_to_resume_target(state),
            current_time - timedelta(seconds=lease_seconds),
        )
        for state, lease_seconds in execution_lease_seconds.items()
    }
    queued_states = (
        WorkflowState.CREATED.value,
        WorkflowState.SEGMENT_B1_QUEUED.value,
        WorkflowState.SEGMENT_B1_RUNNING.value,
        WorkflowState.SEGMENT_B2_QUEUED.value,
        WorkflowState.SEGMENT_B2_RUNNING.value,
        WorkflowState.PUBLISH_QUEUED.value,
    )
    stale_clauses = [
        and_(
            KBPipelineRun.workflow_state.in_(queued_states),
            KBPipelineRun.updated_at < queued_cutoff,
        ),
        and_(
            KBPipelineRun.workflow_state == WorkflowState.CANCEL_REQUESTED.value,
            KBPipelineRun.updated_at < queued_cutoff,
        ),
    ]
    stale_clauses.extend(
        and_(
            KBPipelineRun.workflow_state == state,
            KBPipelineRun.updated_at < cutoff,
        )
        for state, (_, cutoff) in execution_recovery.items()
    )

    # Identify stale PKs without locking so a live executing row is not
    # next-key locked by a table scan while Gemini/LLM work is in flight.
    id_result = await db.execute(
        select(KBPipelineRun.id)
        .where(or_(*stale_clauses))
        .order_by(KBPipelineRun.updated_at.asc(), KBPipelineRun.id.asc())
        .limit(limit)
    )
    stale_ids = [row[0] for row in id_result.all()]
    if not stale_ids:
        return []

    result = await db.execute(
        select(KBPipelineRun)
        .where(KBPipelineRun.id.in_(stale_ids))
        .order_by(KBPipelineRun.updated_at.asc(), KBPipelineRun.id.asc())
        .with_for_update(skip_locked=True)
    )
    runs = list(result.scalars().all())
    recovered: list[dict[str, str]] = []
    for run in runs:
        previous_state = run.workflow_state
        decision = decide_recovery_action(
            workflow_state=previous_state,
            updated_at=run.updated_at,
            now=current_time,
            queued_after_seconds=queued_after_seconds,
            max_recovery_age_seconds=max_recovery_age_seconds,
            execution_lease_seconds=execution_lease_seconds,
            stage2_checkpoint=safe_json_loads(run.stage2_output_json, default={}) or {},
        )
        if decision.action == "wait":
            continue
        logger.info(
            "KB_RUN_RECOVERY_DECISION run_id=%s previous_state=%s action=%s "
            "dispatch_state=%s checkpoint=%s reason=%s",
            run.run_id,
            previous_state,
            decision.action,
            decision.dispatch_state,
            decision.last_safe_checkpoint,
            decision.reason,
        )

        if decision.action == "cancel":
            failure_data = safe_json_loads(run.failure_json, default={}) or {}
            actual_previous = failure_data.get("previous_state") or previous_state
            await finalize_cancellation_in_worker(
                db,
                run_id=run.run_id,
                company_code=run.company_code,
                connection_id=run.connection_id,
                previous_state=actual_previous,
                cancel_requested_at=failure_data.get("cancel_requested_at"),
                reason="Stuck cancellation request swept to cancelled",
            )
            logger.info(
                "KB_RUN_CANCEL_SCHEDULER_FINALIZED run_id=%s connection_id=%s previous_state=%s",
                run.run_id,
                run.connection_id,
                actual_previous,
            )
            recovered.append({
                "run_id": run.run_id,
                "previous_state": previous_state,
                "dispatch_state": WorkflowState.CANCELLED.value,
                "action": "cancelled",
                "last_safe_checkpoint": decision.last_safe_checkpoint,
                "reason": decision.reason,
            })
            continue

        if decision.action == "expire":
            run.workflow_state = WorkflowState.EXPIRED.value
            run.completed_at = current_time
            run.failure_json = canonical_json({
                "reason": "stalled_run_expired",
                "previous_state": previous_state,
            })
            run.updated_at = current_time
            recovered.append({
                "run_id": run.run_id,
                "previous_state": previous_state,
                "dispatch_state": "",
                "action": "expired",
                "last_safe_checkpoint": decision.last_safe_checkpoint,
                "reason": decision.reason,
            })
            continue
        if decision.action != "redispatch" or not decision.dispatch_state:
            logger.error(
                "Unsupported KB recovery decision run_id=%s state=%s action=%s reason=%s",
                run.run_id,
                previous_state,
                decision.action,
                decision.reason,
            )
            continue
        target_state = decision.dispatch_state
        run.workflow_state = target_state
        run.updated_at = current_time
        recovered.append({
            "run_id": run.run_id,
            "previous_state": previous_state,
            "dispatch_state": target_state,
            "action": "redispatched",
            "last_safe_checkpoint": decision.last_safe_checkpoint,
            "reason": decision.reason,
        })
    await db.flush()
    return recovered


async def fail_run_outbox_on_cancel(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
    reason: str = "Pipeline run cancelled",
) -> int:
    """
    Mark pending or in_progress vector outbox rows for run_id as failed due to cancellation.
    """
    from models import KBVectorOutbox
    from knowledge_base.governance.constants import VectorOutboxStatus

    sanitized_failure = {
        "reason": "cancelled",
        "detail": reason[:1024],
        "failed_at": utcnow().isoformat(),
    }
    stmt = (
        update(KBVectorOutbox)
        .where(
            KBVectorOutbox.company_code == company_code,
            KBVectorOutbox.connection_id == connection_id,
            KBVectorOutbox.run_id == run_id,
            KBVectorOutbox.status.in_([
                VectorOutboxStatus.PENDING.value,
                VectorOutboxStatus.IN_PROGRESS.value,
            ]),
        )
        .values(
            status=VectorOutboxStatus.FAILED.value,
            last_error_json=canonical_json(sanitized_failure),
            updated_at=utcnow(),
        )
    )
    result = await db.execute(stmt)
    return result.rowcount or 0


async def check_cancellation_requested(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
) -> bool:
    """Check whether execution must stop for requested or finalized cancellation."""
    stmt = select(KBPipelineRun.workflow_state).where(
        KBPipelineRun.run_id == run_id,
        KBPipelineRun.company_code == company_code,
        KBPipelineRun.connection_id == connection_id,
    )
    res = await db.execute(stmt)
    st = res.scalar_one_or_none()
    must_stop = st in {
        WorkflowState.CANCEL_REQUESTED.value,
        WorkflowState.CANCELLED.value,
    }
    if must_stop:
        logger.info(
            "KB_RUN_CANCEL_WORKER_OBSERVED run_id=%s connection_id=%s state=%s",
            run_id,
            connection_id,
            st,
        )
    return must_stop


async def finalize_cancellation_in_worker(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
    previous_state: Optional[str] = None,
    cancel_requested_at: Optional[str] = None,
    reason: str = "Pipeline run cancelled",
) -> bool:
    """
    Worker-side helper to complete two-phase cancellation:
    1. Marks run state as CANCELLED in DB
    2. Marks pending/in_progress vector outbox rows for run_id as failed
    3. Closes the per-run log file
    """
    from knowledge_base.kb_logger import close_kb_run_log

    cancelled_ok = await mark_cancelled(
        db,
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
        reason="cancelled",
        detail=reason,
        previous_state=previous_state,
        cancel_requested_at=cancel_requested_at,
    )
    # Only touch outbox/log when cancel actually finalized (or was already cancelled).
    # Avoid failing outbox for a run that already reached completed/failed/expired.
    if cancelled_ok:
        stopped_count = await fail_run_outbox_on_cancel(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            reason=reason,
        )
        logger.info(
            "KB_RUN_CANCEL_FINALIZED run_id=%s connection_id=%s previous_state=%s "
            "outbox_stopped=%s",
            run_id,
            connection_id,
            previous_state,
            stopped_count,
        )
        try:
            close_kb_run_log(run_id)
        except Exception as log_err:
            logger.debug(
                "[KBRunLog] Error closing run log on worker cancellation for run_id=%s: %s",
                run_id,
                log_err,
            )

    return cancelled_ok


async def requeue_run_outbox_after_cancel_resume(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    run_id: str,
) -> int:
    """Reset vector outbox rows failed due to cancellation back to pending.

    Matches ``canonical_json`` compact encoding (``"reason":"cancelled"``) and
    a spaced variant for defensive compatibility.
    """
    from models import KBVectorOutbox
    from knowledge_base.governance.constants import VectorOutboxStatus

    stmt = (
        update(KBVectorOutbox)
        .where(
            KBVectorOutbox.company_code == company_code,
            KBVectorOutbox.connection_id == connection_id,
            KBVectorOutbox.run_id == run_id,
            KBVectorOutbox.status == VectorOutboxStatus.FAILED.value,
            or_(
                KBVectorOutbox.last_error_json.like('%"reason":"cancelled"%'),
                KBVectorOutbox.last_error_json.like('%"reason": "cancelled"%'),
            ),
        )
        .values(
            status=VectorOutboxStatus.PENDING.value,
            last_error_json=None,
            updated_at=utcnow(),
        )
    )
    result = await db.execute(stmt)
    return result.rowcount or 0


async def _lock_connection_for_resume(
    db: AsyncSession,
    *,
    connection_id: int,
) -> None:
    """Serialize resume against create/other resumes via the same connection row lock."""
    from models import Connection

    conn_res = await db.execute(
        select(Connection.id)
        .where(Connection.id == connection_id)
        .with_for_update()
    )
    if conn_res.scalar_one_or_none() is None:
        raise ResumeCancelledRunError(
            f"Connection '{connection_id}' not found; cannot resume cancelled run"
        )


async def _lock_connection_for_failed_retry(
    db: AsyncSession,
    *,
    connection_id: int,
) -> None:
    """Serialize failed-run retry against create and other restart operations."""
    from models import Connection

    conn_res = await db.execute(
        select(Connection.id)
        .where(Connection.id == connection_id)
        .with_for_update()
    )
    if conn_res.scalar_one_or_none() is None:
        raise RetryFailedRunError(
            f"Connection '{connection_id}' not found; cannot retry failed run"
        )


async def resume_cancelled_run(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
) -> dict[str, Any]:
    """
    Restore a cancelled run to its pre-cancel workflow state.

    Lock order matches run creation: connection row first, then pipeline runs.
    Raises RunNotFoundError, ActiveRunConflictError, ResumeCancelledRunError.
    """
    await _lock_connection_for_resume(db, connection_id=connection_id)

    run = await lock_scoped_run(
        db,
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
    )
    if run.workflow_state != WorkflowState.CANCELLED.value:
        raise ResumeCancelledRunError(
            f"Run is in '{run.workflow_state}', expected '{WorkflowState.CANCELLED.value}'"
        )

    failure_data = safe_json_loads(run.failure_json, default={}) or {}
    previous_state = failure_data.get("previous_state")
    if not previous_state or previous_state == WorkflowState.CANCEL_REQUESTED.value:
        raise ResumeCancelledRunError(
            "Cancelled run is missing a resumable previous_state"
        )

    target_state = map_cancelled_previous_state_to_resume_target(previous_state)
    if not target_state:
        raise ResumeCancelledRunError(
            f"Cannot resume from previous_state '{previous_state}'"
        )

    active_stmt = (
        select(KBPipelineRun.run_id)
        .where(
            KBPipelineRun.company_code == company_code,
            KBPipelineRun.connection_id == connection_id,
            KBPipelineRun.run_id != run_id,
            KBPipelineRun.workflow_state.notin_([
                WorkflowState.COMPLETED.value,
                WorkflowState.FAILED.value,
                WorkflowState.EXPIRED.value,
                WorkflowState.CANCELLED.value,
            ]),
        )
        .order_by(KBPipelineRun.id.asc())
        .limit(1)
    )
    active_res = await db.execute(active_stmt)
    active_run_id = active_res.scalar_one_or_none()
    if active_run_id:
        raise ActiveRunConflictError(str(active_run_id))

    # Archive resume metadata on plan_json; clear failure_json so status does not
    # surface a false failure after a successful resume.
    plan_payload = safe_json_loads(run.plan_json, default={}) or {}
    if not isinstance(plan_payload, dict):
        plan_payload = {}
    history = list(plan_payload.get("cancellation_resume_history") or [])
    history.append({
        "previous_state": previous_state,
        "target_state": target_state,
        "resumed_at": utcnow().isoformat(),
    })
    plan_payload["cancellation_resume_history"] = history[-20:]

    values_dict: dict[str, Any] = {
        "workflow_state": target_state,
        "completed_at": None,
        "failure_json": None,
        "plan_json": safe_json_dumps(plan_payload),
        "updated_at": utcnow(),
    }
    if target_state == WorkflowState.JOIN_CLARIFICATION.value:
        values_dict["current_gate"] = Gate.JOIN_CLARIFICATION.value
    elif target_state == WorkflowState.SEMANTIC_CLARIFICATION.value:
        values_dict["current_gate"] = Gate.SEMANTIC_CLARIFICATION.value
    else:
        values_dict["current_gate"] = None

    stmt = (
        update(KBPipelineRun)
        .where(
            KBPipelineRun.run_id == run_id,
            KBPipelineRun.company_code == company_code,
            KBPipelineRun.connection_id == connection_id,
            KBPipelineRun.workflow_state == WorkflowState.CANCELLED.value,
        )
        .values(**values_dict)
    )
    result = await db.execute(stmt)
    if result.rowcount != 1:
        raise ResumeCancelledRunError("Run state changed during resume; reload and retry")

    requeued_outbox_count = 0
    if target_state == WorkflowState.PUBLISH_QUEUED.value:
        requeued_outbox_count = await requeue_run_outbox_after_cancel_resume(
            db,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
        )

    logger.info(
        "KB_RUN_RESUMED run_id=%s connection_id=%s previous_state=%s "
        "target_state=%s requeued_outbox_count=%s",
        run_id,
        connection_id,
        previous_state,
        target_state,
        requeued_outbox_count,
    )

    return {
        "target_state": target_state,
        "previous_state": previous_state,
        "requeued_outbox_count": requeued_outbox_count,
    }


async def retry_failed_run(
    db: AsyncSession,
    *,
    run_id: str,
    company_code: str,
    connection_id: int,
) -> dict[str, Any]:
    """Restore a failed run to its last safe dispatchable checkpoint."""
    from config.settings import KB_RUN_MAX_RETRY_ATTEMPTS

    await _lock_connection_for_failed_retry(db, connection_id=connection_id)
    run = await lock_scoped_run(
        db,
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
    )
    if run.workflow_state != WorkflowState.FAILED.value:
        raise RetryFailedRunError(
            f"Run is in '{run.workflow_state}', expected '{WorkflowState.FAILED.value}'"
        )

    failure_data = safe_json_loads(run.failure_json, default={}) or {}
    failed_state = failure_data.get("failed_state")
    target_state = (
        map_cancelled_previous_state_to_resume_target(str(failed_state))
        if failed_state
        else None
    )
    retryable = failure_data.get("retryable")
    if retryable is False or not target_state or not is_dispatchable_resume_state(target_state):
        raise RetryFailedRunError(
            f"Failure checkpoint '{failed_state or 'unknown'}' is not safely retryable"
        )

    active_stmt = (
        select(KBPipelineRun.run_id)
        .where(
            KBPipelineRun.company_code == company_code,
            KBPipelineRun.connection_id == connection_id,
            KBPipelineRun.run_id != run_id,
            KBPipelineRun.workflow_state.notin_([
                WorkflowState.COMPLETED.value,
                WorkflowState.FAILED.value,
                WorkflowState.EXPIRED.value,
                WorkflowState.CANCELLED.value,
            ]),
        )
        .order_by(KBPipelineRun.id.asc())
        .limit(1)
    )
    active_res = await db.execute(active_stmt)
    active_run_id = active_res.scalar_one_or_none()
    if active_run_id:
        raise ActiveRunConflictError(str(active_run_id))

    plan_payload = safe_json_loads(run.plan_json, default={}) or {}
    if not isinstance(plan_payload, dict):
        plan_payload = {}
    retry_attempt = int(plan_payload.get("failure_retry_attempts") or 0) + 1
    if retry_attempt > KB_RUN_MAX_RETRY_ATTEMPTS:
        raise RetryFailedRunError(
            f"Retry limit reached ({KB_RUN_MAX_RETRY_ATTEMPTS} attempts)"
        )

    retry_history = list(plan_payload.get("failure_retry_history") or [])
    retry_history.append({
        "attempt": retry_attempt,
        "failed_state": failed_state,
        "target_state": target_state,
        "failure": failure_data,
        "retried_at": utcnow().isoformat(),
    })
    plan_payload["failure_retry_attempts"] = retry_attempt
    plan_payload["failure_retry_history"] = retry_history[-20:]

    stmt = (
        update(KBPipelineRun)
        .where(
            KBPipelineRun.run_id == run_id,
            KBPipelineRun.company_code == company_code,
            KBPipelineRun.connection_id == connection_id,
            KBPipelineRun.workflow_state == WorkflowState.FAILED.value,
        )
        .values(
            workflow_state=target_state,
            current_gate=None,
            completed_at=None,
            failure_json=None,
            plan_json=safe_json_dumps(plan_payload),
            updated_at=utcnow(),
        )
    )
    result = await db.execute(stmt)
    if result.rowcount != 1:
        raise RetryFailedRunError("Run state changed during retry; reload and retry")

    logger.info(
        "KB_RUN_RETRIED run_id=%s connection_id=%s failed_state=%s "
        "target_state=%s retry_attempt=%s max_retry_attempts=%s",
        run_id,
        connection_id,
        failed_state,
        target_state,
        retry_attempt,
        KB_RUN_MAX_RETRY_ATTEMPTS,
    )

    return {
        "target_state": target_state,
        "failed_state": failed_state,
        "retry_attempt": retry_attempt,
        "max_retry_attempts": KB_RUN_MAX_RETRY_ATTEMPTS,
    }
