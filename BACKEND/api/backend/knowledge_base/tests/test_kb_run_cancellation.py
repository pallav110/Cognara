from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from knowledge_base.governance.constants import WorkflowState, VectorOutboxStatus
from knowledge_base.governance.run_service import (
    build_cancellation_projection,
    request_cancellation,
    mark_cancelled,
    fail_run_outbox_on_cancel,
    finalize_cancellation_in_worker,
    resume_cancelled_run,
    retry_failed_run,
    requeue_run_outbox_after_cancel_resume,
    map_cancelled_previous_state_to_resume_target,
    ActiveRunConflictError,
    ResumeCancelledRunError,
    RetryFailedRunError,
)
from knowledge_base.governance.utils import canonical_json, utcnow
from models import Base, Connection, KBPipelineRun, KBVectorOutbox
from services.job_dispatcher import cancel_governed_run_worker, _governed_kb_tasks


class AsyncSessionAdapter:
    def __init__(self, session):
        self.session = session

    async def execute(self, statement, *args, **kwargs):
        return self.session.execute(statement, *args, **kwargs)

    async def flush(self):
        self.session.flush()

    async def commit(self):
        self.session.commit()

    async def rollback(self):
        self.session.rollback()

    async def refresh(self, instance):
        self.session.refresh(instance)

    def add(self, row):
        self.session.add(row)

    def add_all(self, rows):
        self.session.add_all(rows)


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield AsyncSessionAdapter(session)
    session.close()


def _create_connection(connection_id: int = 1):
    """Minimal connection row so resume can take the create-compatible FOR UPDATE lock."""
    return Connection(
        id=connection_id,
        type="mysql",
        connection_name=f"conn_{connection_id}",
        host="localhost",
        port=3306,
        database="db",
        username="user",
        encrypted_password="x",
        user_id=1,
        company_code="COMP1",
    )


def _create_run(run_id: str, state: WorkflowState, created_by: int = 10):
    now = utcnow()
    return KBPipelineRun(
        id=hash(run_id) % 100000,
        run_id=run_id,
        company_code="COMP1",
        connection_id=1,
        created_by=created_by,
        workflow_state=state.value,
        schema_fingerprint="fp123",
        schema_snapshot_json='{"dialect":"mysql","tables":{}}',
        document_manifest_json="[]",
        created_at=now,
        updated_at=now,
    )


def test_cancellation_projection_distinguishes_requested_from_final():
    requested = build_cancellation_projection(
        workflow_state=WorkflowState.CANCEL_REQUESTED.value,
        failure_json={
            "previous_state": WorkflowState.SEGMENT_A_EXECUTING.value,
            "cancel_requested_at": "2026-08-31T12:00:00+00:00",
        },
    )
    assert requested == {
        "status": "requested",
        "is_final": False,
        "previous_state": WorkflowState.SEGMENT_A_EXECUTING.value,
        "requested_at": "2026-08-31T12:00:00+00:00",
        "cancelled_at": None,
        "duration_ms": None,
    }

    final = build_cancellation_projection(
        workflow_state=WorkflowState.CANCELLED.value,
        failure_json={
            "previous_state": WorkflowState.SEGMENT_A_EXECUTING.value,
            "cancel_requested_at": "2026-08-31T12:00:00+00:00",
            "cancelled_at": "2026-08-31T12:00:04+00:00",
        },
    )
    assert final["status"] == "cancelled"
    assert final["is_final"] is True
    assert final["duration_ms"] == 4000


@pytest.mark.asyncio
async def test_request_cancellation_cas_success(db_session):
    run = _create_run("run_cas", WorkflowState.SEGMENT_A_EXECUTING)
    db_session.add(run)
    await db_session.commit()

    ok, prev = await request_cancellation(
        db_session,
        run_id="run_cas",
        company_code="COMP1",
        connection_id=1,
    )
    assert ok is True
    assert prev == WorkflowState.SEGMENT_A_EXECUTING.value

    rows = db_session.session.query(KBPipelineRun).filter_by(run_id="run_cas").all()
    assert rows[0].workflow_state == WorkflowState.CANCEL_REQUESTED.value
    assert "segment_a_executing" in rows[0].failure_json
    assert "previous_state" in rows[0].failure_json


@pytest.mark.asyncio
async def test_request_cancellation_terminal_fails(db_session):
    run = _create_run("run_term", WorkflowState.COMPLETED)
    db_session.add(run)
    await db_session.commit()

    ok, prev = await request_cancellation(
        db_session,
        run_id="run_term",
        company_code="COMP1",
        connection_id=1,
    )
    assert ok is False
    assert prev == WorkflowState.COMPLETED.value


@pytest.mark.asyncio
async def test_mark_cancelled_finalizes_run(db_session):
    run = _create_run("run_mc", WorkflowState.CANCEL_REQUESTED)
    run.current_gate = "join_clarification"
    run.failure_json = canonical_json({
        "reason": "cancel_requested",
        "previous_state": "join_clarification",
        "cancel_requested_at": "2026-08-31T12:00:00+00:00",
    })
    db_session.add(run)
    await db_session.commit()

    ok = await mark_cancelled(
        db_session,
        run_id="run_mc",
        company_code="COMP1",
        connection_id=1,
        reason="cancelled",
        detail="User cancelled run",
        previous_state="join_clarification",
    )
    assert ok is True

    rows = db_session.session.query(KBPipelineRun).filter_by(run_id="run_mc").all()
    res = rows[0]
    assert res.workflow_state == WorkflowState.CANCELLED.value
    assert res.current_gate is None
    assert res.completed_at is not None
    assert "User cancelled run" in res.failure_json
    assert "2026-08-31T12:00:00+00:00" in res.failure_json
    assert "cancelled_at" in res.failure_json


@pytest.mark.asyncio
async def test_fail_run_outbox_on_cancel(db_session):
    outbox1 = KBVectorOutbox(
        id=1,
        company_code="COMP1",
        connection_id=1,
        run_id="run_ob",
        record_key="rule:101",
        record_version=1,
        operation="upsert",
        idempotency_key="idemp_1",
        payload_json="{}",
        status=VectorOutboxStatus.PENDING.value,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    outbox2 = KBVectorOutbox(
        id=2,
        company_code="COMP1",
        connection_id=1,
        run_id="run_ob",
        record_key="rule:102",
        record_version=1,
        operation="upsert",
        idempotency_key="idemp_2",
        payload_json="{}",
        status=VectorOutboxStatus.IN_PROGRESS.value,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add_all([outbox1, outbox2])
    await db_session.commit()

    count = await fail_run_outbox_on_cancel(
        db_session,
        company_code="COMP1",
        connection_id=1,
        run_id="run_ob",
        reason="Cancelled",
    )
    assert count == 2

    rows = db_session.session.query(KBVectorOutbox).filter_by(run_id="run_ob").all()
    for row in rows:
        assert row.status == VectorOutboxStatus.FAILED.value
        assert "Cancelled" in row.last_error_json


@pytest.mark.asyncio
async def test_cancel_governed_run_worker_asyncio():
    run_id = "run_asyncio_worker"
    mock_task = MagicMock()
    mock_task.done.return_value = False

    _governed_kb_tasks[run_id] = mock_task
    try:
        res = await cancel_governed_run_worker(run_id)
        assert res == "asyncio_cancelled"
        mock_task.cancel.assert_called_once()
    finally:
        _governed_kb_tasks.pop(run_id, None)


@pytest.mark.asyncio
async def test_cancel_governed_run_worker_celery():
    run_id = "run_celery_worker"
    mock_redis = AsyncMock()
    mock_redis.get.return_value = b"celery-task-id-123"

    from services.cache import redis_manager
    from unittest.mock import PropertyMock
    with patch.object(type(redis_manager), "redis_client", new_callable=PropertyMock, return_value=mock_redis), \
         patch("services.job_dispatcher.celery_app.control.revoke") as mock_revoke:
        res = await cancel_governed_run_worker(run_id)
        assert res == "celery_revoked"
        mock_revoke.assert_called_once_with("celery-task-id-123", terminate=True, signal="SIGTERM")
        mock_redis.delete.assert_awaited_once_with("kb_celery_task_id:run_celery_worker")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        WorkflowState.CREATED,
        WorkflowState.SEGMENT_A_RUNNING,
        WorkflowState.SEGMENT_B1_RUNNING,
        WorkflowState.SEGMENT_B2_RUNNING,
        WorkflowState.PUBLISH_QUEUED,
    ],
)
async def test_cancel_endpoint_finalizes_non_executing_run_after_celery_revoke(
    db_session, state
):
    from routers.kb_creator import cancel_governed_kb_run

    run = _create_run(f"run_cancel_{state.value}", state, created_by=10)
    db_session.add(run)
    await db_session.commit()
    user = MagicMock(id=10, company_id="COMP1")

    with (
        patch("routers.kb_creator._load_accessible_run_or_404", return_value=run),
        patch(
            "services.job_dispatcher.cancel_governed_run_worker",
            new=AsyncMock(return_value="celery_revoked"),
        ),
        patch("knowledge_base.kb_logger.close_kb_run_log"),
    ):
        response = await cancel_governed_kb_run(
            run_id=run.run_id,
            current_user=user,
            db=db_session,
        )

    assert response["workflow_state"] == WorkflowState.CANCELLED.value
    assert response["cancel_status"] == "cancelled"
    assert response["is_final"] is True
    assert response["previous_state"] == state.value
    assert response["cancel_requested_at"] is not None
    assert response["cancelled_at"] is not None
    assert response["revoke_result"] == "celery_revoked"


@pytest.mark.asyncio
async def test_cancel_endpoint_keeps_executing_revoke_pending(db_session):
    from routers.kb_creator import cancel_governed_kb_run

    run = _create_run("run_cancel_executing", WorkflowState.SEGMENT_A_EXECUTING, created_by=10)
    db_session.add(run)
    await db_session.commit()
    user = MagicMock(id=10, company_id="COMP1")

    with (
        patch("routers.kb_creator._load_accessible_run_or_404", return_value=run),
        patch(
            "services.job_dispatcher.cancel_governed_run_worker",
            new=AsyncMock(return_value="celery_revoked"),
        ),
    ):
        response = await cancel_governed_kb_run(
            run_id=run.run_id,
            current_user=user,
            db=db_session,
        )

    assert response["workflow_state"] == WorkflowState.CANCEL_REQUESTED.value
    assert response["cancel_status"] == "requested"
    assert response["is_final"] is False
    assert response["previous_state"] == WorkflowState.SEGMENT_A_EXECUTING.value
    assert response["cancel_requested_at"] is not None
    assert response["cancelled_at"] is None
    assert "Waiting for worker cleanup" in response["message"]


@pytest.mark.asyncio
async def test_duplicate_cancel_returns_original_state_and_timestamp(db_session):
    from routers.kb_creator import cancel_governed_kb_run

    requested_at = "2026-08-31T12:00:00+00:00"
    run = _create_run("run_cancel_duplicate", WorkflowState.CANCEL_REQUESTED, created_by=10)
    run.failure_json = canonical_json({
        "reason": "cancel_requested",
        "previous_state": WorkflowState.SEGMENT_B1_EXECUTING.value,
        "cancel_requested_at": requested_at,
    })
    db_session.add(run)
    await db_session.commit()

    with patch("routers.kb_creator._load_accessible_run_or_404", return_value=run):
        response = await cancel_governed_kb_run(
            run_id=run.run_id,
            current_user=MagicMock(id=10, company_id="COMP1"),
            db=db_session,
        )

    assert response["cancel_status"] == "requested"
    assert response["is_final"] is False
    assert response["previous_state"] == WorkflowState.SEGMENT_B1_EXECUTING.value
    assert response["cancel_requested_at"] == requested_at




@pytest.mark.asyncio
async def test_finalize_cancellation_in_worker(db_session):
    run = _create_run("run_worker_fin", WorkflowState.CANCEL_REQUESTED)
    db_session.add(run)
    await db_session.commit()

    with patch("knowledge_base.kb_logger.close_kb_run_log") as mock_close_log:
        ok = await finalize_cancellation_in_worker(
            db_session,
            run_id="run_worker_fin",
            company_code="COMP1",
            connection_id=1,
            previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
        )
        assert ok is True
        mock_close_log.assert_called_once_with("run_worker_fin")

    row = db_session.session.query(KBPipelineRun).filter_by(run_id="run_worker_fin").one()
    assert row.workflow_state == WorkflowState.CANCELLED.value


@pytest.mark.asyncio
async def test_mark_cancelled_cas_guards(db_session):
    # From COMPLETED -> mark_cancelled should fail
    run_comp = _create_run("run_comp_mc", WorkflowState.COMPLETED)
    db_session.add(run_comp)
    await db_session.commit()

    ok = await mark_cancelled(
        db_session,
        run_id="run_comp_mc",
        company_code="COMP1",
        connection_id=1,
    )
    assert ok is False
    row_comp = db_session.session.query(KBPipelineRun).filter_by(run_id="run_comp_mc").one()
    assert row_comp.workflow_state == WorkflowState.COMPLETED.value

    # Second call when already CANCELLED -> idempotent True
    run_canc = _create_run("run_canc_mc", WorkflowState.CANCEL_REQUESTED)
    db_session.add(run_canc)
    await db_session.commit()

    ok1 = await mark_cancelled(
        db_session,
        run_id="run_canc_mc",
        company_code="COMP1",
        connection_id=1,
    )
    assert ok1 is True

    ok2 = await mark_cancelled(
        db_session,
        run_id="run_canc_mc",
        company_code="COMP1",
        connection_id=1,
    )
    assert ok2 is True


@pytest.mark.asyncio
async def test_mark_failed_guarded_when_cancel_requested(db_session):
    from knowledge_base.governance.run_service import mark_failed

    run_cr = _create_run("run_cr_mf", WorkflowState.CANCEL_REQUESTED)
    db_session.add(run_cr)
    await db_session.commit()

    ok = await mark_failed(
        db_session,
        run_id="run_cr_mf",
        company_code="COMP1",
        connection_id=1,
        error_class="TestError",
        error_message="Failure attempt during cancel",
        failed_state="segment_a_executing",
    )
    assert ok is False
    row_cr = db_session.session.query(KBPipelineRun).filter_by(run_id="run_cr_mf").one()
    assert row_cr.workflow_state == WorkflowState.CANCEL_REQUESTED.value


@pytest.mark.asyncio
async def test_status_service_progress_map_includes_cancel():
    from knowledge_base.governance.status_service import _WORKFLOW_PROGRESS

    assert WorkflowState.CANCEL_REQUESTED.value in _WORKFLOW_PROGRESS
    assert WorkflowState.CANCELLED.value in _WORKFLOW_PROGRESS

    cr_pct, cr_step = _WORKFLOW_PROGRESS[WorkflowState.CANCEL_REQUESTED.value]
    c_pct, c_step = _WORKFLOW_PROGRESS[WorkflowState.CANCELLED.value]

    assert cr_pct == 90 and cr_step == 6
    assert c_pct == 100 and c_step == 7


@pytest.mark.asyncio
async def test_retry_governed_kb_vector_indexing_409_guard():
    from routers.kb_creator import retry_governed_kb_vector_indexing

    mock_run = MagicMock()
    mock_run.workflow_state = WorkflowState.CANCELLED.value

    mock_user = MagicMock()
    mock_user.company_id = "COMP1"

    mock_db = AsyncMock()

    with patch("routers.kb_creator._load_accessible_run_or_404", return_value=mock_run), \
         patch("routers.kb_creator._require_run_creator"):
        with pytest.raises(HTTPException) as exc_info:
            await retry_governed_kb_vector_indexing(
                run_id="run_cancel_retry",
                current_user=mock_user,
                db=mock_db,
            )
        assert exc_info.value.status_code == 409
        assert "Cannot retry vector indexing for run in state 'cancelled'" in exc_info.value.detail


@pytest.mark.asyncio
async def test_execute_no_op_refuses_cancel_requested(db_session):
    from knowledge_base.orchestrator.incremental_pipeline import execute_no_op_run
    from knowledge_base.hitl.schemas import RunPlan

    run = _create_run("run_noop_cancel", WorkflowState.CANCEL_REQUESTED)
    db_session.add(run)
    await db_session.commit()

    plan = RunPlan.model_validate({
        "mode": "no_op",
        "snapshot": {"dialect": "mysql", "tables": {}},
    })
    res = await execute_no_op_run(
        db_session,
        "run_noop_cancel",
        "COMP1",
        1,
        plan,
    )
    assert res["status"] == "cancelled"
    row = db_session.session.query(KBPipelineRun).filter_by(run_id="run_noop_cancel").one()
    assert row.workflow_state == WorkflowState.CANCEL_REQUESTED.value


@pytest.mark.asyncio
async def test_execute_no_op_cas_race_with_cancel(db_session):
    from knowledge_base.orchestrator.incremental_pipeline import execute_no_op_run
    from knowledge_base.hitl.schemas import RunPlan

    run = _create_run("run_noop_race", WorkflowState.SEGMENT_A_EXECUTING)
    db_session.add(run)
    await db_session.commit()

    # Flip to cancel_requested before CAS complete can succeed.
    await request_cancellation(
        db_session,
        run_id="run_noop_race",
        company_code="COMP1",
        connection_id=1,
    )
    await db_session.commit()

    plan = RunPlan.model_validate({
        "mode": "no_op",
        "snapshot": {"dialect": "mysql", "tables": {}},
    })
    res = await execute_no_op_run(
        db_session,
        "run_noop_race",
        "COMP1",
        1,
        plan,
    )
    assert res["status"] == "cancelled"
    row = db_session.session.query(KBPipelineRun).filter_by(run_id="run_noop_race").one()
    assert row.workflow_state == WorkflowState.CANCEL_REQUESTED.value


@pytest.mark.asyncio
async def test_finalize_skips_outbox_when_cancel_cas_fails(db_session):
    run = _create_run("run_fin_comp", WorkflowState.COMPLETED)
    db_session.add(run)
    outbox = KBVectorOutbox(
        id=10,
        company_code="COMP1",
        connection_id=1,
        run_id="run_fin_comp",
        record_key="rule:10",
        record_version=1,
        operation="upsert",
        idempotency_key="idemp_fin",
        payload_json="{}",
        status=VectorOutboxStatus.PENDING.value,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add(outbox)
    await db_session.commit()

    with patch("knowledge_base.kb_logger.close_kb_run_log") as mock_close_log:
        ok = await finalize_cancellation_in_worker(
            db_session,
            run_id="run_fin_comp",
            company_code="COMP1",
            connection_id=1,
            previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
        )
        assert ok is False
        mock_close_log.assert_not_called()

    row = db_session.session.query(KBPipelineRun).filter_by(run_id="run_fin_comp").one()
    assert row.workflow_state == WorkflowState.COMPLETED.value
    outbox_row = db_session.session.query(KBVectorOutbox).filter_by(run_id="run_fin_comp").one()
    assert outbox_row.status == VectorOutboxStatus.PENDING.value


@pytest.mark.asyncio
async def test_mark_failed_still_works_from_executing(db_session):
    from knowledge_base.governance.run_service import mark_failed

    run = _create_run("run_mf_ok", WorkflowState.SEGMENT_A_EXECUTING)
    db_session.add(run)
    await db_session.commit()

    ok = await mark_failed(
        db_session,
        run_id="run_mf_ok",
        company_code="COMP1",
        connection_id=1,
        error_class="Boom",
        error_message="real failure",
        failed_state="segment_a_executing",
    )
    assert ok is True
    row = db_session.session.query(KBPipelineRun).filter_by(run_id="run_mf_ok").one()
    assert row.workflow_state == WorkflowState.FAILED.value
    assert '"retryable":true' in row.failure_json


@pytest.mark.asyncio
async def test_reject_if_run_cancelled_helper():
    from routers.kb_creator import _reject_if_run_cancelled

    run = MagicMock()
    run.workflow_state = WorkflowState.CANCEL_REQUESTED.value
    with pytest.raises(HTTPException) as exc_info:
        _reject_if_run_cancelled(run, action="resume")
    assert exc_info.value.status_code == 409
    assert "cancel_requested" in exc_info.value.detail

    run.workflow_state = WorkflowState.CANCELLED.value
    with pytest.raises(HTTPException) as exc_info:
        _reject_if_run_cancelled(run, action="publish")
    assert exc_info.value.status_code == 409

    run.workflow_state = WorkflowState.FINAL_REVIEW.value
    _reject_if_run_cancelled(run, action="publish")  # no raise


@pytest.mark.asyncio
async def test_resume_rejects_cancel_requested_state():
    from routers.kb_creator import resume_governed_kb_run

    mock_run = MagicMock()
    mock_run.workflow_state = WorkflowState.CANCEL_REQUESTED.value
    mock_run.plan_json = "{}"
    mock_user = MagicMock()
    mock_user.company_id = "COMP1"
    mock_db = AsyncMock()

    with patch("routers.kb_creator._load_accessible_run_or_404", return_value=mock_run), \
         patch("routers.kb_creator._require_run_creator"):
        with pytest.raises(HTTPException) as exc_info:
            await resume_governed_kb_run(
                run_id="run_resume_cancel",
                current_user=mock_user,
                db=mock_db,
            )
        assert exc_info.value.status_code == 409
        assert "Cancellation still in progress" in exc_info.value.detail


@pytest.mark.asyncio
async def test_map_cancelled_previous_state_to_resume_target():
    assert map_cancelled_previous_state_to_resume_target(
        WorkflowState.SEGMENT_A_EXECUTING.value,
    ) == WorkflowState.CREATED.value
    assert map_cancelled_previous_state_to_resume_target(
        WorkflowState.SEGMENT_A_RUNNING.value,
    ) == WorkflowState.CREATED.value
    assert map_cancelled_previous_state_to_resume_target(
        WorkflowState.SEGMENT_B1_EXECUTING.value,
    ) == WorkflowState.SEGMENT_B1_RUNNING.value
    assert map_cancelled_previous_state_to_resume_target(
        WorkflowState.PUBLISHING.value,
    ) == WorkflowState.PUBLISH_QUEUED.value
    assert map_cancelled_previous_state_to_resume_target(
        WorkflowState.JOIN_CLARIFICATION.value,
    ) == WorkflowState.JOIN_CLARIFICATION.value
    assert map_cancelled_previous_state_to_resume_target(
        WorkflowState.SEGMENT_B2_QUEUED.value,
    ) == WorkflowState.SEGMENT_B2_QUEUED.value
    assert map_cancelled_previous_state_to_resume_target(
        WorkflowState.COMPLETED.value,
    ) is None


@pytest.mark.asyncio
async def test_resume_cancelled_run_restores_executing_state(db_session):
    run = _create_run("run_resume_exec", WorkflowState.CANCELLED)
    run.failure_json = (
        '{"reason":"cancelled","previous_state":"segment_a_executing","detail":"User cancelled"}'
    )
    run.completed_at = utcnow()
    db_session.add_all([_create_connection(), run])
    await db_session.commit()

    result = await resume_cancelled_run(
        db_session,
        run_id="run_resume_exec",
        company_code="COMP1",
        connection_id=1,
    )
    assert result["target_state"] == WorkflowState.CREATED.value
    assert result["previous_state"] == WorkflowState.SEGMENT_A_EXECUTING.value

    row = db_session.session.query(KBPipelineRun).filter_by(run_id="run_resume_exec").one()
    assert row.workflow_state == WorkflowState.CREATED.value
    assert row.completed_at is None
    assert row.failure_json is None
    assert "cancellation_resume_history" in (row.plan_json or "")
    assert "segment_a_executing" in (row.plan_json or "")


@pytest.mark.asyncio
async def test_resume_cancelled_run_restores_hitl_state(db_session):
    run = _create_run("run_resume_hitl", WorkflowState.CANCELLED)
    run.failure_json = (
        '{"reason":"cancelled","previous_state":"join_clarification","detail":"User cancelled"}'
    )
    run.completed_at = utcnow()
    db_session.add_all([_create_connection(), run])
    await db_session.commit()

    result = await resume_cancelled_run(
        db_session,
        run_id="run_resume_hitl",
        company_code="COMP1",
        connection_id=1,
    )
    assert result["target_state"] == WorkflowState.JOIN_CLARIFICATION.value

    row = db_session.session.query(KBPipelineRun).filter_by(run_id="run_resume_hitl").one()
    assert row.workflow_state == WorkflowState.JOIN_CLARIFICATION.value
    assert row.current_gate == "join_clarification"
    assert row.failure_json is None


@pytest.mark.asyncio
async def test_resume_cancelled_run_rejects_missing_previous_state(db_session):
    run = _create_run("run_resume_missing", WorkflowState.CANCELLED)
    run.failure_json = '{"reason":"cancelled","previous_state":"cancel_requested"}'
    db_session.add_all([_create_connection(), run])
    await db_session.commit()

    with pytest.raises(ResumeCancelledRunError, match="missing a resumable previous_state"):
        await resume_cancelled_run(
            db_session,
            run_id="run_resume_missing",
            company_code="COMP1",
            connection_id=1,
        )


@pytest.mark.asyncio
async def test_resume_cancelled_run_rejects_active_run_conflict(db_session):
    active = _create_run("run_active", WorkflowState.SEGMENT_A_EXECUTING)
    cancelled = _create_run("run_cancelled_conflict", WorkflowState.CANCELLED)
    cancelled.failure_json = (
        '{"reason":"cancelled","previous_state":"segment_b1_executing","detail":"User cancelled"}'
    )
    db_session.add_all([_create_connection(), active, cancelled])
    await db_session.commit()

    with pytest.raises(ActiveRunConflictError):
        await resume_cancelled_run(
            db_session,
            run_id="run_cancelled_conflict",
            company_code="COMP1",
            connection_id=1,
        )


@pytest.mark.asyncio
async def test_resume_cancelled_run_requires_connection_lock_row(db_session):
    run = _create_run("run_resume_no_conn", WorkflowState.CANCELLED)
    run.failure_json = (
        '{"reason":"cancelled","previous_state":"created","detail":"User cancelled"}'
    )
    db_session.add(run)
    await db_session.commit()

    with pytest.raises(ResumeCancelledRunError, match="Connection .* not found"):
        await resume_cancelled_run(
            db_session,
            run_id="run_resume_no_conn",
            company_code="COMP1",
            connection_id=1,
        )


@pytest.mark.asyncio
async def test_requeue_run_outbox_after_cancel_resume_matches_canonical_json(db_session):
    cancelled_error = canonical_json({
        "reason": "cancelled",
        "detail": "Pipeline run cancelled",
        "failed_at": utcnow().isoformat(),
    })
    other_error = canonical_json({
        "reason": "embedding_failed",
        "detail": "boom",
        "failed_at": utcnow().isoformat(),
    })
    cancel_row = KBVectorOutbox(
        id=10,
        company_code="COMP1",
        connection_id=1,
        run_id="run_ob_resume",
        record_key="rule:1",
        record_version=1,
        operation="upsert",
        idempotency_key="idemp_resume_1",
        payload_json="{}",
        status=VectorOutboxStatus.FAILED.value,
        last_error_json=cancelled_error,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    other_row = KBVectorOutbox(
        id=11,
        company_code="COMP1",
        connection_id=1,
        run_id="run_ob_resume",
        record_key="rule:2",
        record_version=1,
        operation="upsert",
        idempotency_key="idemp_resume_2",
        payload_json="{}",
        status=VectorOutboxStatus.FAILED.value,
        last_error_json=other_error,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add_all([cancel_row, other_row])
    await db_session.commit()

    count = await requeue_run_outbox_after_cancel_resume(
        db_session,
        company_code="COMP1",
        connection_id=1,
        run_id="run_ob_resume",
    )
    assert count == 1

    rows = {
        row.idempotency_key: row
        for row in db_session.session.query(KBVectorOutbox).filter_by(run_id="run_ob_resume")
    }
    assert rows["idemp_resume_1"].status == VectorOutboxStatus.PENDING.value
    assert rows["idemp_resume_1"].last_error_json is None
    assert rows["idemp_resume_2"].status == VectorOutboxStatus.FAILED.value


@pytest.mark.asyncio
async def test_resume_cancelled_run_requeues_publish_outbox(db_session):
    run = _create_run("run_resume_pub", WorkflowState.CANCELLED)
    run.failure_json = (
        '{"reason":"cancelled","previous_state":"publishing","detail":"User cancelled"}'
    )
    run.completed_at = utcnow()
    outbox = KBVectorOutbox(
        id=20,
        company_code="COMP1",
        connection_id=1,
        run_id="run_resume_pub",
        record_key="rule:pub",
        record_version=1,
        operation="upsert",
        idempotency_key="idemp_pub_1",
        payload_json="{}",
        status=VectorOutboxStatus.FAILED.value,
        last_error_json=canonical_json({
            "reason": "cancelled",
            "detail": "Pipeline run cancelled",
            "failed_at": utcnow().isoformat(),
        }),
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db_session.add_all([_create_connection(), run, outbox])
    await db_session.commit()

    result = await resume_cancelled_run(
        db_session,
        run_id="run_resume_pub",
        company_code="COMP1",
        connection_id=1,
    )
    assert result["target_state"] == WorkflowState.PUBLISH_QUEUED.value
    assert result["requeued_outbox_count"] == 1

    row = db_session.session.query(KBVectorOutbox).filter_by(idempotency_key="idemp_pub_1").one()
    assert row.status == VectorOutboxStatus.PENDING.value
    assert row.last_error_json is None


@pytest.mark.asyncio
async def test_resume_cancelled_run_endpoint(db_session):
    from routers.kb_creator import resume_governed_kb_run

    run = _create_run("run_resume_api", WorkflowState.CANCELLED, created_by=10)
    run.failure_json = (
        '{"reason":"cancelled","previous_state":"segment_b1_queued","detail":"User cancelled"}'
    )
    run.completed_at = utcnow()
    db_session.add_all([_create_connection(), run])
    await db_session.commit()

    mock_user = MagicMock()
    mock_user.company_id = "COMP1"
    mock_user.id = 10

    with patch("routers.kb_creator._load_accessible_run_or_404", return_value=run), \
         patch("routers.kb_creator._require_run_creator"), \
         patch(
             "services.job_dispatcher.dispatch_kb_segment_b1",
             new_callable=AsyncMock,
             return_value={"status": "enqueued"},
         ) as mock_dispatch:
        response = await resume_governed_kb_run(
            run_id="run_resume_api",
            current_user=mock_user,
            db=db_session,
        )

    assert response["status"] == "ok"
    assert response["action"] == "resume"
    assert response["workflow_state"] == WorkflowState.SEGMENT_B1_QUEUED.value
    assert response["resumed_from_state"] == WorkflowState.SEGMENT_B1_QUEUED.value
    assert response["dispatch_status"] == "enqueued"
    assert response["last_safe_checkpoint"] == "gate1_answers_committed"
    mock_dispatch.assert_awaited_once_with("run_resume_api")


@pytest.mark.asyncio
async def test_retry_failed_run_restores_last_safe_checkpoint(db_session):
    run = _create_run("run_retry_failed", WorkflowState.FAILED)
    run.failure_json = canonical_json({
        "error_class": "OperationalError",
        "error_message": "connection reset",
        "failed_state": WorkflowState.SEGMENT_B1_EXECUTING.value,
        "retryable": True,
    })
    run.completed_at = utcnow()
    db_session.add_all([_create_connection(), run])
    await db_session.commit()

    result = await retry_failed_run(
        db_session,
        run_id=run.run_id,
        company_code="COMP1",
        connection_id=1,
    )

    assert result["target_state"] == WorkflowState.SEGMENT_B1_RUNNING.value
    assert result["retry_attempt"] == 1
    row = db_session.session.query(KBPipelineRun).filter_by(run_id=run.run_id).one()
    assert row.workflow_state == WorkflowState.SEGMENT_B1_RUNNING.value
    assert row.failure_json is None
    assert row.completed_at is None
    assert "failure_retry_history" in row.plan_json
    assert "connection reset" in row.plan_json


@pytest.mark.asyncio
async def test_retry_failed_run_rejects_unsafe_checkpoint(db_session):
    run = _create_run("run_retry_unsafe", WorkflowState.FAILED)
    run.failure_json = canonical_json({
        "error_class": "ValidationError",
        "failed_state": WorkflowState.FINAL_REVIEW.value,
        "retryable": False,
    })
    db_session.add_all([_create_connection(), run])
    await db_session.commit()

    with pytest.raises(RetryFailedRunError, match="not safely retryable"):
        await retry_failed_run(
            db_session,
            run_id=run.run_id,
            company_code="COMP1",
            connection_id=1,
        )


@pytest.mark.asyncio
async def test_retry_failed_run_enforces_attempt_limit(db_session):
    run = _create_run("run_retry_limit", WorkflowState.FAILED)
    run.failure_json = canonical_json({
        "error_class": "OperationalError",
        "failed_state": WorkflowState.SEGMENT_A_EXECUTING.value,
        "retryable": True,
    })
    run.plan_json = canonical_json({"failure_retry_attempts": 3})
    db_session.add_all([_create_connection(), run])
    await db_session.commit()

    with patch("config.settings.KB_RUN_MAX_RETRY_ATTEMPTS", 3), \
         pytest.raises(RetryFailedRunError, match="Retry limit reached"):
        await retry_failed_run(
            db_session,
            run_id=run.run_id,
            company_code="COMP1",
            connection_id=1,
        )


@pytest.mark.asyncio
async def test_retry_failed_run_endpoint_dispatches_checkpoint(db_session):
    from routers.kb_creator import retry_failed_governed_kb_run

    run = _create_run("run_retry_api", WorkflowState.FAILED, created_by=10)
    run.failure_json = canonical_json({
        "error_class": "OperationalError",
        "failed_state": WorkflowState.SEGMENT_A_EXECUTING.value,
        "retryable": True,
    })
    db_session.add_all([_create_connection(), run])
    await db_session.commit()

    mock_user = MagicMock()
    mock_user.company_id = "COMP1"
    mock_user.id = 10

    with patch("routers.kb_creator._load_accessible_run_or_404", return_value=run), \
         patch("routers.kb_creator._require_run_creator"), \
         patch(
             "services.job_dispatcher.dispatch_kb_segment_a",
             new_callable=AsyncMock,
             return_value={"status": "enqueued"},
         ) as mock_dispatch:
        response = await retry_failed_governed_kb_run(
            run_id=run.run_id,
            current_user=mock_user,
            db=db_session,
        )

    assert response["workflow_state"] == WorkflowState.CREATED.value
    assert response["action"] == "retry"
    assert response["last_safe_checkpoint"] == "run_created"
    assert response["retry_attempt"] == 1
    assert response["dispatch_status"] == "enqueued"
    mock_dispatch.assert_awaited_once_with(run.run_id)


@pytest.mark.asyncio
async def test_segment_c_cancelled_error_after_promote_returns_success():
    import asyncio
    from knowledge_base.orchestrator import governed_jobs

    mock_run = MagicMock()
    mock_run.run_id = "run_c_sacred"
    mock_run.company_code = "COMP1"
    mock_run.connection_id = 1
    mock_run.created_by = 10
    mock_run.workflow_state = WorkflowState.PUBLISH_QUEUED.value

    promote_result = MagicMock(
        graph_version="v1",
        promoted_count=3,
        stale_count=0,
        outbox_count=1,
    )

    class _SessionCtx:
        async def __aenter__(self):
            return AsyncMock()

        async def __aexit__(self, *args):
            return False

    async def _fake_promote(*args, **kwargs):
        return promote_result

    with patch.object(governed_jobs.db_manager, "SessionLocal", return_value=_SessionCtx()), \
         patch("knowledge_base.governance.run_service.load_run_for_worker", return_value=mock_run), \
         patch("knowledge_base.governance.run_service.lock_scoped_run", return_value=mock_run), \
         patch("knowledge_base.governance.run_service.check_cancellation_requested", return_value=False), \
         patch("knowledge_base.governance.run_service.transition_locked", return_value=True), \
         patch("knowledge_base.governance.publication_service.promote_run", side_effect=_fake_promote), \
         patch("knowledge_base.orchestrator.governed_jobs.get_existing_kb_run_log", return_value=None), \
         patch("knowledge_base.orchestrator.governed_jobs.close_kb_run_log"), \
         patch(
             "services.job_dispatcher.dispatch_drain_vector_outbox",
             side_effect=asyncio.CancelledError(),
         ), \
         patch("services.job_dispatcher.refresh_governed_kb_celery_task_ttl", new_callable=AsyncMock):
        # After promote commit, CancelledError in post-commit must not demote / fail.
        mock_run.workflow_state = WorkflowState.PUBLISH_QUEUED.value
        result = await governed_jobs.run_segment_c_job(run_id="run_c_sacred")
        assert result["status"] == "success"
        assert result["run_id"] == "run_c_sacred"


@pytest.mark.asyncio
async def test_shield_finalize_cancellation_reinits_session_when_none():
    from knowledge_base.orchestrator import governed_jobs

    mock_session = AsyncMock()
    mock_session_ctx = MagicMock()
    mock_session_ctx.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session_ctx.__aexit__ = AsyncMock(return_value=False)
    mock_sessionmaker = MagicMock(return_value=mock_session_ctx)

    async def _fake_init():
        governed_jobs.db_manager.SessionLocal = mock_sessionmaker

    with patch.object(governed_jobs.db_manager, "SessionLocal", None), \
         patch.object(
             governed_jobs.db_manager,
             "initialize_connection",
             side_effect=_fake_init,
         ) as mock_init, \
         patch(
             "knowledge_base.governance.run_service.finalize_cancellation_in_worker",
             new_callable=AsyncMock,
             return_value=True,
         ) as mock_finalize:
        ok = await governed_jobs._shield_finalize_cancellation_on_cancel(
            run_id="run_shield_reinit",
            company_code="COMP1",
            connection_id=1,
            previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
            reason="Worker received cancellation request",
        )

    assert ok is True
    mock_init.assert_awaited_once()
    mock_finalize.assert_awaited_once()
    mock_session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_shield_finalize_cancellation_skips_when_session_unavailable():
    from knowledge_base.orchestrator import governed_jobs

    with patch.object(governed_jobs.db_manager, "SessionLocal", None), \
         patch.object(
             governed_jobs.db_manager,
             "initialize_connection",
             new_callable=AsyncMock,
         ) as mock_init, \
         patch(
             "knowledge_base.governance.run_service.finalize_cancellation_in_worker",
             new_callable=AsyncMock,
         ) as mock_finalize:
        ok = await governed_jobs._shield_finalize_cancellation_on_cancel(
            run_id="run_shield_skip",
            company_code="COMP1",
            connection_id=1,
            previous_state=WorkflowState.SEGMENT_A_EXECUTING.value,
            reason="Worker received cancellation request",
        )

    assert ok is False
    mock_init.assert_awaited_once()
    mock_finalize.assert_not_awaited()
