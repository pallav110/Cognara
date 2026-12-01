from datetime import timedelta
from itertools import count
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from knowledge_base.governance.constants import WorkflowState
from knowledge_base.governance.run_service import (
    claim_for_execution,
    heartbeat_execution,
    is_mysql_lock_wait_error,
    recover_stalled_runs,
)
from knowledge_base.governance.utils import utcnow
from models import Base, KBPipelineRun


_RUN_IDS = count(1)


class AsyncSessionAdapter:
    def __init__(self, session):
        self.session = session

    async def execute(self, statement, *args, **kwargs):
        return self.session.execute(statement, *args, **kwargs)

    async def flush(self):
        self.session.flush()

    async def commit(self):
        self.session.commit()

    def add_all(self, rows):
        self.session.add_all(rows)


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield AsyncSessionAdapter(session)
    session.close()


def _run(run_id: str, state: WorkflowState, updated_at):
    return KBPipelineRun(
        id=next(_RUN_IDS),
        run_id=run_id,
        company_code="COMP",
        connection_id=1,
        created_by=10,
        workflow_state=state.value,
        schema_fingerprint="fp",
        schema_snapshot_json='{"dialect":"mysql","tables":{}}',
        document_manifest_json="[]",
        created_at=updated_at,
        updated_at=updated_at,
    )


@pytest.mark.asyncio
async def test_execution_heartbeat_refreshes_only_matching_active_state(db_session):
    old_time = utcnow() - timedelta(minutes=10)
    row = _run("heartbeat", WorkflowState.SEGMENT_A_EXECUTING, old_time)
    db_session.add_all([row])
    await db_session.commit()

    refreshed = await heartbeat_execution(
        db_session,
        run_id=row.run_id,
        company_code=row.company_code,
        connection_id=row.connection_id,
        expected_state=WorkflowState.SEGMENT_A_EXECUTING,
    )
    await db_session.commit()

    assert refreshed is True
    assert row.updated_at.replace(tzinfo=old_time.tzinfo) > old_time


def test_mysql_lock_wait_error_detects_1205():
    from sqlalchemy.exc import OperationalError

    exc = OperationalError("UPDATE", {}, Exception(1205, "Lock wait timeout exceeded"))
    assert is_mysql_lock_wait_error(exc) is True
    assert is_mysql_lock_wait_error(RuntimeError("nope")) is False


@pytest.mark.asyncio
async def test_recovery_requeues_stale_waiting_and_expired_execution(db_session, caplog):
    caplog.set_level(logging.INFO)
    now = utcnow()
    executing = _run("executing", WorkflowState.SEGMENT_A_EXECUTING, now - timedelta(hours=2))
    executing.stage2_output_json = '{"status":"profiling","profiles":{"customers":{"status":"complete"}}}'
    db_session.add_all([
        _run("queued", WorkflowState.CREATED, now - timedelta(minutes=10)),
        _run("claimed_not_executing", WorkflowState.SEGMENT_A_RUNNING, now - timedelta(hours=2)),
        executing,
        _run("abandoned", WorkflowState.SEGMENT_A_EXECUTING, now - timedelta(days=2)),
        _run("recent", WorkflowState.SEGMENT_A_EXECUTING, now - timedelta(minutes=5)),
        _run("review", WorkflowState.FINAL_REVIEW, now - timedelta(days=1)),
    ])
    await db_session.commit()

    recovered = await recover_stalled_runs(
        db_session,
        now=now,
        queued_after_seconds=180,
        max_recovery_age_seconds=86400,
        segment_a_lease_seconds=3900,
        segment_b1_lease_seconds=3900,
        segment_b2_lease_seconds=900,
        publish_lease_seconds=1500,
    )
    await db_session.commit()

    by_id = {item["run_id"]: item for item in recovered}
    assert set(by_id) == {"queued", "claimed_not_executing", "executing", "abandoned"}
    assert by_id["claimed_not_executing"]["dispatch_state"] == WorkflowState.CREATED.value
    assert by_id["executing"]["dispatch_state"] == WorkflowState.CREATED.value
    assert by_id["executing"]["last_safe_checkpoint"] == "stage2_profiling"
    assert by_id["abandoned"]["action"] == "expired"

    rows = {row.run_id: row for row in db_session.session.query(KBPipelineRun).all()}
    assert rows["executing"].workflow_state == WorkflowState.CREATED.value
    assert '"customers"' in rows["executing"].stage2_output_json
    assert rows["claimed_not_executing"].workflow_state == WorkflowState.CREATED.value
    assert rows["abandoned"].workflow_state == WorkflowState.EXPIRED.value
    assert rows["recent"].workflow_state == WorkflowState.SEGMENT_A_EXECUTING.value
    assert rows["review"].workflow_state == WorkflowState.FINAL_REVIEW.value
    assert "KB_RUN_RECOVERY_DECISION run_id=executing" in caplog.text
    assert "checkpoint=stage2_profiling" in caplog.text


@pytest.mark.asyncio
async def test_scheduler_dispatches_recovered_state():
    recovered = [{
        "run_id": "run_stale",
        "previous_state": WorkflowState.SEGMENT_A_EXECUTING.value,
        "dispatch_state": WorkflowState.CREATED.value,
    }]
    mock_db = AsyncMock()

    class SessionContext:
        async def __aenter__(self):
            return mock_db

        async def __aexit__(self, *_args):
            return False

    with patch("services.scheduled_tasks.db_manager.SessionLocal", return_value=SessionContext()), \
         patch("knowledge_base.governance.run_service.recover_stalled_runs", new=AsyncMock(return_value=recovered)), \
         patch("services.job_dispatcher.dispatch_kb_segment_a", new=AsyncMock(return_value={"status": "enqueued"})) as dispatch:
        from services.scheduled_tasks import run_kb_run_recovery_scheduler

        result = await run_kb_run_recovery_scheduler()

    assert result["recovered"] == 1
    dispatch.assert_awaited_once_with("run_stale")


@pytest.mark.asyncio
async def test_recovered_created_run_allows_exactly_one_worker_claim(db_session):
    now = utcnow()
    row = _run("run_client_gone", WorkflowState.CREATED, now - timedelta(minutes=10))
    db_session.add_all([row])
    await db_session.commit()

    recovered = await recover_stalled_runs(
        db_session,
        now=now,
        queued_after_seconds=180,
        max_recovery_age_seconds=86400,
        segment_a_lease_seconds=3900,
        segment_b1_lease_seconds=3900,
        segment_b2_lease_seconds=900,
        publish_lease_seconds=1500,
    )
    await db_session.commit()

    assert recovered[0]["run_id"] == row.run_id
    assert recovered[0]["dispatch_state"] == WorkflowState.CREATED.value

    first_claim = await claim_for_execution(
        db_session,
        run_id=row.run_id,
        company_code=row.company_code,
        connection_id=row.connection_id,
        expected_waiting_state=WorkflowState.CREATED,
        target_running_state=WorkflowState.SEGMENT_A_EXECUTING,
    )
    second_claim = await claim_for_execution(
        db_session,
        run_id=row.run_id,
        company_code=row.company_code,
        connection_id=row.connection_id,
        expected_waiting_state=WorkflowState.CREATED,
        target_running_state=WorkflowState.SEGMENT_A_EXECUTING,
    )
    await db_session.commit()

    assert first_claim is True
    assert second_claim is False
    assert row.workflow_state == WorkflowState.SEGMENT_A_EXECUTING.value
    assert db_session.session.query(KBPipelineRun).filter_by(run_id=row.run_id).count() == 1


@pytest.mark.asyncio
async def test_duplicate_segment_a_delivery_is_a_cas_no_op():
    from knowledge_base.orchestrator.governed_jobs import run_segment_a_job

    run = MagicMock(
        run_id="run_duplicate",
        company_code="COMP",
        connection_id=1,
        workflow_state=WorkflowState.SEGMENT_A_EXECUTING.value,
    )
    db = AsyncMock()

    class SessionContext:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *_args):
            return False

    with (
        patch("config.database.db_manager.SessionLocal", return_value=SessionContext()),
        patch(
            "knowledge_base.governance.run_service.load_run_for_worker",
            new=AsyncMock(return_value=run),
        ),
        patch(
            "knowledge_base.orchestrator.governed_jobs._load_persisted_stage1_plan",
            return_value=(MagicMock(), {}),
        ),
        patch(
            "knowledge_base.governance.run_service.claim_for_execution",
            new=AsyncMock(return_value=False),
        ),
    ):
        result = await run_segment_a_job(run_id=run.run_id)

    assert result == {"status": "stale", "run_id": run.run_id}


@pytest.mark.asyncio
async def test_recovery_sweeps_stuck_cancel_requested_runs(db_session):
    now = utcnow()
    stuck = _run("stuck_cancel", WorkflowState.CANCEL_REQUESTED, now - timedelta(minutes=10))
    stuck.failure_json = (
        '{"reason":"cancel_requested","previous_state":"segment_a_executing",'
        '"cancel_requested_at":"2026-08-31T12:00:00+00:00"}'
    )
    recent = _run("recent_cancel", WorkflowState.CANCEL_REQUESTED, now - timedelta(seconds=10))
    recent.failure_json = (
        '{"reason":"cancel_requested","previous_state":"segment_a_executing"}'
    )
    db_session.add_all([stuck, recent])
    await db_session.commit()

    with patch("knowledge_base.kb_logger.close_kb_run_log"):
        recovered = await recover_stalled_runs(
            db_session,
            now=now,
            queued_after_seconds=180,
            max_recovery_age_seconds=86400,
            segment_a_lease_seconds=3900,
            segment_b1_lease_seconds=3900,
            segment_b2_lease_seconds=900,
            publish_lease_seconds=1500,
        )
        await db_session.commit()

    by_id = {item["run_id"]: item for item in recovered}
    assert set(by_id) == {"stuck_cancel"}
    assert by_id["stuck_cancel"]["action"] == "cancelled"
    assert by_id["stuck_cancel"]["dispatch_state"] == WorkflowState.CANCELLED.value

    rows = {row.run_id: row for row in db_session.session.query(KBPipelineRun).all()}
    assert rows["stuck_cancel"].workflow_state == WorkflowState.CANCELLED.value
    assert "segment_a_executing" in rows["stuck_cancel"].failure_json
    assert "2026-08-31T12:00:00+00:00" in rows["stuck_cancel"].failure_json
    assert rows["recent_cancel"].workflow_state == WorkflowState.CANCEL_REQUESTED.value
