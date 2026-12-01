"""Tests for async HITL / final review submit jobs (Issue 2)."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.governance.async_submit_jobs import (
    FINAL_REVIEW_JOB_KEY,
    compute_final_review_submit_progress_percent,
    enqueue_final_review_submit,
    get_async_submit_jobs_for_response,
    job_is_in_flight,
    persist_final_review_submission,
    persist_hitl_answer_submission,
)
from knowledge_base.governance.constants import Gate


def test_persist_hitl_submission_writes_plan_json():
    run = MagicMock()
    run.plan_json = None
    sub_id = persist_hitl_answer_submission(
        run,
        gate=Gate.JOIN_CLARIFICATION.value,
        submission_json='{"answers":[]}',
        answered_by=7,
        total=3,
    )
    assert sub_id.startswith("asub_")
    payload = json.loads(run.plan_json)
    entry = payload["async_submit_jobs"][Gate.JOIN_CLARIFICATION.value]
    assert entry["status"] == "pending"
    assert entry["total"] == 3
    assert entry["answered_by"] == 7


def test_persist_final_review_submission_redis_key_omits_inline_json():
    run = MagicMock()
    run.plan_json = None
    sub_id = persist_final_review_submission(
        run,
        submission_json='{"decisions":[]}',
        answered_by=1,
        decision_count=10,
        submission_redis_key="kb:fr_submit:frsub_x",
        submission_id="frsub_x",
    )
    assert sub_id == "frsub_x"
    payload = json.loads(run.plan_json)
    entry = payload["async_submit_jobs"]["final_review"]
    assert entry.get("submission_redis_key") == "kb:fr_submit:frsub_x"
    assert "submission_json" not in entry


def test_get_async_submit_jobs_for_response_strips_submission_json():
    run = MagicMock()
    run.plan_json = json.dumps(
        {
            "async_submit_jobs": {
                Gate.JOIN_CLARIFICATION.value: {
                    "status": "building",
                    "submission_id": "asub_x",
                    "submission_json": "secret",
                    "total": 10,
                }
            }
        }
    )
    public = get_async_submit_jobs_for_response(run)
    assert "submission_json" not in public[Gate.JOIN_CLARIFICATION.value]
    assert public[Gate.JOIN_CLARIFICATION.value]["status"] == "building"


def test_job_is_in_flight():
    assert job_is_in_flight({"status": "pending"}) is True
    assert job_is_in_flight({"status": "building"}) is True
    assert job_is_in_flight({"status": "ready"}) is False


def test_compute_final_review_submit_progress_percent():
    assert compute_final_review_submit_progress_percent("prepare", 0, 100) == 5
    assert compute_final_review_submit_progress_percent("staging", 50, 100) == 27
    assert compute_final_review_submit_progress_percent("validating", 50, 100) == 62
    assert compute_final_review_submit_progress_percent("applying", 100, 100) == 97
    assert compute_final_review_submit_progress_percent("finalizing", 1, 1) == 98


@pytest.mark.asyncio
async def test_persist_progress_on_worker_session_writes_redis_only():
    from knowledge_base.governance.async_submit_jobs import persist_async_submit_progress

    db = AsyncMock()
    with patch(
        "knowledge_base.governance.async_submit_jobs.write_submit_progress_redis",
        new=AsyncMock(),
    ) as redis_write:
        await persist_async_submit_progress(
            "run-1",
            FINAL_REVIEW_JOB_KEY,
            phase="applying",
            completed_units=25,
            total_units=100,
            db=db,
        )

    redis_write.assert_awaited_once()
    assert redis_write.await_args.args[2]["phase"] == "applying"
    db.execute.assert_not_called()
    db.flush.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_hitl_gate_answers_returns_202_when_async_enabled():
    from knowledge_base.governance.constants import WorkflowState
    from routers.kb_creator import submit_hitl_gate_answers

    run = MagicMock()
    run.workflow_state = WorkflowState.JOIN_CLARIFICATION.value
    run.connection_id = 1
    run.current_round = 1
    run.plan_json = None
    run.created_by = 1

    user = MagicMock(id=9, company_id="COMP1")
    submission = MagicMock()
    submission.answers = [MagicMock(), MagicMock()]
    submission.model_dump_json.return_value = '{"answers":[]}'

    with (
        patch("config.settings.KB_HITL_ANSWER_ASYNC_ENABLED", True),
        patch(
            "routers.kb_creator._load_accessible_run_or_404",
            new_callable=AsyncMock,
            return_value=run,
        ),
        patch("routers.kb_creator._require_run_creator"),
        patch("routers.kb_creator._reject_if_run_cancelled"),
        patch(
            "knowledge_base.governance.async_submit_jobs.count_pending_hitl_questions",
            new_callable=AsyncMock,
            return_value=2,
        ),
        patch(
            "knowledge_base.governance.async_submit_jobs.enqueue_hitl_answer_batch",
            new_callable=AsyncMock,
            return_value={"status": "enqueued"},
        ),
        patch(
            "knowledge_base.governance.answer_service.submit_gate1_answers",
            new_callable=AsyncMock,
        ) as sync_mock,
    ):
        response = await submit_hitl_gate_answers(
            "run-1",
            Gate.JOIN_CLARIFICATION.value,
            submission,
            current_user=user,
            db=AsyncMock(),
        )

    sync_mock.assert_not_called()
    assert response.status_code == 202
    body = json.loads(response.body)
    assert body["state"] == "hitl_answers_processing"
    assert body["total"] == 2


@pytest.mark.asyncio
async def test_enqueue_final_review_submit_returns_dispatcher_status():
    with patch(
        "services.job_dispatcher.dispatch_kb_final_review_submit",
        new_callable=AsyncMock,
        return_value={"status": "enqueued", "run_id": "run-1"},
    ):
        result = await enqueue_final_review_submit("run-1")
    assert result == {"status": "enqueued", "run_id": "run-1"}


def test_persist_final_review_submission():
    run = MagicMock()
    run.plan_json = None
    sub_id = persist_final_review_submission(
        run,
        submission_json='{"decisions":[]}',
        answered_by=1,
        decision_count=5,
    )
    assert sub_id.startswith("frsub_")
    data = json.loads(run.plan_json)["async_submit_jobs"][FINAL_REVIEW_JOB_KEY]
    assert data["total"] == 5
