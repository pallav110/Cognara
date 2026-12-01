from datetime import timedelta

import pytest

from knowledge_base.governance.constants import WorkflowState
from knowledge_base.governance.recovery_decision import decide_recovery_action
from knowledge_base.governance.utils import utcnow


LEASES = {
    WorkflowState.SEGMENT_A_RUNNING.value: 3900,
    WorkflowState.SEGMENT_A_EXECUTING.value: 3900,
    WorkflowState.SEGMENT_B1_EXECUTING.value: 3900,
    WorkflowState.SEGMENT_B2_EXECUTING.value: 900,
    WorkflowState.PUBLISHING.value: 1500,
}


def decide(state: WorkflowState, age_seconds: int, **kwargs):
    now = utcnow()
    return decide_recovery_action(
        workflow_state=state.value,
        updated_at=now - timedelta(seconds=age_seconds),
        now=now,
        queued_after_seconds=180,
        max_recovery_age_seconds=86400,
        execution_lease_seconds=LEASES,
        **kwargs,
    )


@pytest.mark.parametrize("state", [
    WorkflowState.COMPLETED,
    WorkflowState.FAILED,
    WorkflowState.EXPIRED,
    WorkflowState.CANCELLED,
])
def test_terminal_delivery_is_a_no_op(state):
    decision = decide(state, 200000)
    assert decision.action == "no_op"
    assert decision.dispatch_state is None


@pytest.mark.parametrize("state", [
    WorkflowState.JOIN_CLARIFICATION,
    WorkflowState.SEMANTIC_CLARIFICATION,
    WorkflowState.FINAL_REVIEW,
])
def test_human_gates_are_never_recovered_by_age(state):
    assert decide(state, 200000).action == "wait"


def test_fresh_execution_keeps_cas_heartbeat_lease():
    decision = decide(WorkflowState.SEGMENT_A_EXECUTING, 60)
    assert decision.action == "wait"
    assert decision.reason == "execution_heartbeat_fresh"


def test_expired_execution_returns_dispatchable_predecessor_and_checkpoint():
    decision = decide(
        WorkflowState.SEGMENT_A_EXECUTING,
        4000,
        stage2_checkpoint={"status": "profiling"},
    )
    assert decision.action == "redispatch"
    assert decision.dispatch_state == WorkflowState.CREATED.value
    assert decision.last_safe_checkpoint == "stage2_profiling"


def test_stalled_pre_execution_segment_a_state_is_recoverable():
    decision = decide(WorkflowState.SEGMENT_A_RUNNING, 4000)
    assert decision.action == "redispatch"
    assert decision.dispatch_state == WorkflowState.CREATED.value


def test_stale_queued_work_is_redispatched_but_old_work_expires():
    assert decide(WorkflowState.SEGMENT_B1_RUNNING, 181).action == "redispatch"
    assert decide(WorkflowState.SEGMENT_B1_RUNNING, 90000).action == "expire"


def test_stuck_cancel_request_is_finalized_not_redispatched():
    decision = decide(WorkflowState.CANCEL_REQUESTED, 181)
    assert decision.action == "cancel"
    assert decision.dispatch_state == WorkflowState.CANCELLED.value
