"""Pure recovery decisions for durable governed KB runs.

Execution ownership is the workflow-state compare-and-set. ``updated_at`` is
the persisted heartbeat/expiry clock; there is intentionally no second lease
owner or broker-authoritative state.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Mapping, Optional

from knowledge_base.governance.constants import WorkflowState


@dataclass(frozen=True)
class RecoveryDecision:
    action: str
    dispatch_state: Optional[str]
    last_safe_checkpoint: str
    reason: str


TERMINAL_STATES = frozenset({
    WorkflowState.COMPLETED.value,
    WorkflowState.FAILED.value,
    WorkflowState.EXPIRED.value,
    WorkflowState.CANCELLED.value,
})

HUMAN_WAIT_STATES = frozenset({
    WorkflowState.JOIN_CLARIFICATION.value,
    WorkflowState.SEMANTIC_CLARIFICATION.value,
    WorkflowState.FINAL_REVIEW.value,
})

QUEUED_DISPATCH_STATES = frozenset({
    WorkflowState.CREATED.value,
    WorkflowState.SEGMENT_B1_QUEUED.value,
    WorkflowState.SEGMENT_B1_RUNNING.value,
    WorkflowState.SEGMENT_B2_QUEUED.value,
    WorkflowState.SEGMENT_B2_RUNNING.value,
    WorkflowState.PUBLISH_QUEUED.value,
})

EXECUTING_PREDECESSORS = {
    WorkflowState.SEGMENT_A_RUNNING.value: WorkflowState.CREATED.value,
    WorkflowState.SEGMENT_A_EXECUTING.value: WorkflowState.CREATED.value,
    WorkflowState.SEGMENT_B1_EXECUTING.value: WorkflowState.SEGMENT_B1_RUNNING.value,
    WorkflowState.SEGMENT_B2_EXECUTING.value: WorkflowState.SEGMENT_B2_RUNNING.value,
    WorkflowState.PUBLISHING.value: WorkflowState.PUBLISH_QUEUED.value,
}

CHECKPOINTS = {
    WorkflowState.CREATED.value: "run_created",
    WorkflowState.SEGMENT_A_RUNNING.value: "segment_a_start",
    WorkflowState.SEGMENT_A_EXECUTING.value: "segment_a_start",
    WorkflowState.JOIN_CLARIFICATION.value: "gate1_questions_persisted",
    WorkflowState.SEGMENT_B1_QUEUED.value: "gate1_answers_committed",
    WorkflowState.SEGMENT_B1_RUNNING.value: "gate1_answers_committed",
    WorkflowState.SEGMENT_B1_EXECUTING.value: "gate1_answers_committed",
    WorkflowState.SEMANTIC_CLARIFICATION.value: "gate2_questions_persisted",
    WorkflowState.SEGMENT_B2_QUEUED.value: "gate2_answers_committed",
    WorkflowState.SEGMENT_B2_RUNNING.value: "gate2_answers_committed",
    WorkflowState.SEGMENT_B2_EXECUTING.value: "gate2_answers_committed",
    WorkflowState.FINAL_REVIEW.value: "semantic_layer_staged",
    WorkflowState.PUBLISH_QUEUED.value: "final_review_approved",
    WorkflowState.PUBLISHING.value: "final_review_approved",
    WorkflowState.COMPLETED.value: "relational_publish_complete",
    WorkflowState.FAILED.value: "failure_recorded",
    WorkflowState.EXPIRED.value: "run_expired",
    WorkflowState.CANCEL_REQUESTED.value: "cancellation_requested",
    WorkflowState.CANCELLED.value: "run_cancelled",
}


def _older_than(value: datetime, *, now: datetime, seconds: int) -> bool:
    if value.tzinfo is None and now.tzinfo is not None:
        value = value.replace(tzinfo=now.tzinfo)
    elif value.tzinfo is not None and now.tzinfo is None:
        value = value.replace(tzinfo=None)
    return value < now - timedelta(seconds=seconds)


def _checkpoint(state: str, stage2_checkpoint: Optional[Mapping[str, object]]) -> str:
    if state in {WorkflowState.SEGMENT_A_RUNNING.value, WorkflowState.SEGMENT_A_EXECUTING.value}:
        stage2_status = str((stage2_checkpoint or {}).get("status") or "").strip()
        if stage2_status:
            return f"stage2_{stage2_status}"
    return CHECKPOINTS.get(state, "unknown")


def checkpoint_for_state(
    state: str | WorkflowState,
    stage2_checkpoint: Optional[Mapping[str, object]] = None,
) -> str:
    value = state.value if isinstance(state, WorkflowState) else str(state)
    return _checkpoint(value, stage2_checkpoint)


def decide_recovery_action(
    *,
    workflow_state: str,
    updated_at: datetime,
    now: datetime,
    queued_after_seconds: int,
    max_recovery_age_seconds: int,
    execution_lease_seconds: Mapping[str, int],
    stage2_checkpoint: Optional[Mapping[str, object]] = None,
) -> RecoveryDecision:
    """Return the single safe action for the persisted state and heartbeat."""
    checkpoint = _checkpoint(workflow_state, stage2_checkpoint)

    if workflow_state in TERMINAL_STATES:
        return RecoveryDecision("no_op", None, checkpoint, "terminal_state")
    if workflow_state in HUMAN_WAIT_STATES:
        return RecoveryDecision("wait", None, checkpoint, "human_input_required")

    if workflow_state == WorkflowState.CANCEL_REQUESTED.value:
        if _older_than(updated_at, now=now, seconds=queued_after_seconds):
            return RecoveryDecision(
                "cancel", WorkflowState.CANCELLED.value, checkpoint, "cancellation_sweep_due"
            )
        return RecoveryDecision("wait", None, checkpoint, "cancellation_in_progress")

    if workflow_state in QUEUED_DISPATCH_STATES:
        if not _older_than(updated_at, now=now, seconds=queued_after_seconds):
            return RecoveryDecision("wait", None, checkpoint, "dispatch_grace_active")
        if _older_than(updated_at, now=now, seconds=max_recovery_age_seconds):
            return RecoveryDecision("expire", None, checkpoint, "maximum_recovery_age_exceeded")
        return RecoveryDecision("redispatch", workflow_state, checkpoint, "queued_dispatch_stalled")

    predecessor = EXECUTING_PREDECESSORS.get(workflow_state)
    lease_seconds = execution_lease_seconds.get(workflow_state)
    if predecessor and lease_seconds is not None:
        if not _older_than(updated_at, now=now, seconds=lease_seconds):
            return RecoveryDecision("wait", None, checkpoint, "execution_heartbeat_fresh")
        if _older_than(updated_at, now=now, seconds=max_recovery_age_seconds):
            return RecoveryDecision("expire", None, checkpoint, "maximum_recovery_age_exceeded")
        return RecoveryDecision("redispatch", predecessor, checkpoint, "execution_lease_expired")

    return RecoveryDecision("investigate", None, checkpoint, "unsupported_or_inconsistent_state")
