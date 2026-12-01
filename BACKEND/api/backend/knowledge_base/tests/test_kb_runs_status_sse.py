from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from knowledge_base.governance.constants import WorkflowState
from knowledge_base.governance.run_service import RunNotFoundError
from knowledge_base.governance.status_service import (
    build_run_status_payload,
    is_vector_indexing_terminal,
)
from models import KBPipelineArtifact, KBVectorIndexRun
from routers.kb_creator import (
    get_governed_kb_run_status,
    stream_governed_kb_run_status,
)


def _run(state: WorkflowState, *, current_gate: str | None = None) -> MagicMock:
    run = MagicMock()
    run.run_id = "run_status_test"
    run.company_code = "COMP1"
    run.connection_id = 176
    run.created_by = 42
    run.priority = 5
    run.workflow_state = state.value
    run.current_gate = current_gate
    run.current_round = 1
    run.schema_fingerprint = "schema-fp"
    run.graph_version = 3
    run.failure_json = None
    run.plan_json = "{}"
    run.stage2_output_json = None
    run.blocking_reason = None
    run.created_at = datetime(2026, 7, 27, 12, 0, 0)
    run.updated_at = datetime(2026, 7, 27, 12, 1, 0)
    run.started_at = datetime(2026, 7, 27, 12, 0, 5)
    run.completed_at = None
    return run


@pytest.mark.asyncio
async def test_status_derives_connection_scope_from_run():
    run = _run(
        WorkflowState.JOIN_CLARIFICATION,
        current_gate=WorkflowState.JOIN_CLARIFICATION.value,
    )
    db = AsyncMock()
    with (
        patch(
            "knowledge_base.governance.status_service.load_company_run",
            new_callable=AsyncMock,
            return_value=run,
        ) as load_run,
        patch(
            "knowledge_base.governance.status_service.get_pending_questions",
            new_callable=AsyncMock,
            return_value=[MagicMock(), MagicMock()],
        ) as pending_questions,
    ):
        payload = await build_run_status_payload(
            db,
            company_code="COMP1",
            run_id=run.run_id,
        )

    load_run.assert_awaited_once_with(
        db,
        company_code="COMP1",
        run_id=run.run_id,
    )
    pending_questions.assert_awaited_once_with(
        db,
        company_code="COMP1",
        connection_id=176,
        run_id=run.run_id,
        gate=WorkflowState.JOIN_CLARIFICATION.value,
    )
    assert payload["pending_questions_count"] == 2
    assert payload["created_by"] == 42
    assert payload["priority"] == 5
    assert payload["next_action"] == "answer_questions"
    assert payload["action_required"] is True


@pytest.mark.asyncio
async def test_queued_status_exposes_resume_action():
    run = _run(WorkflowState.SEGMENT_B1_QUEUED)
    with patch(
        "knowledge_base.governance.status_service.load_company_run",
        new_callable=AsyncMock,
        return_value=run,
    ):
        payload = await build_run_status_payload(
            AsyncMock(),
            company_code="COMP1",
            run_id=run.run_id,
        )

    assert payload["next_action"] == "waiting_for_worker"
    assert payload["next_endpoint"] == f"/kb/runs/{run.run_id}/resume"
    assert payload["progress_percent"] == 30
    assert payload["progress_step"] == 2
    assert payload["progress_total_steps"] == 7
    assert payload["is_terminal"] is False


@pytest.mark.asyncio
async def test_cancelled_status_exposes_resume_action():
    run = _run(WorkflowState.CANCELLED)
    run.failure_json = (
        '{"reason":"cancelled","previous_state":"segment_b1_queued",'
        '"cancel_requested_at":"2026-07-27T12:04:00+00:00",'
        '"cancelled_at":"2026-07-27T12:05:00+00:00"}'
    )
    run.completed_at = datetime(2026, 7, 27, 12, 5, 0)
    with patch(
        "knowledge_base.governance.status_service.load_company_run",
        new_callable=AsyncMock,
        return_value=run,
    ):
        payload = await build_run_status_payload(
            AsyncMock(),
            company_code="COMP1",
            run_id=run.run_id,
        )

    assert payload["next_action"] == "resume"
    assert payload["next_endpoint"] == f"/kb/runs/{run.run_id}/resume"
    assert payload["is_terminal"] is True
    assert payload["resume_available"] is True
    assert payload["cancel_available"] is False
    assert payload["last_safe_checkpoint"] == "run_cancelled"
    assert payload["cancellation"] == {
        "status": "cancelled",
        "is_final": True,
        "previous_state": "segment_b1_queued",
        "requested_at": "2026-07-27T12:04:00+00:00",
        "cancelled_at": "2026-07-27T12:05:00+00:00",
        "duration_ms": 60000,
    }


@pytest.mark.asyncio
async def test_cancel_requested_status_is_explicitly_non_terminal():
    run = _run(WorkflowState.CANCEL_REQUESTED)
    run.failure_json = (
        '{"reason":"cancel_requested","previous_state":"segment_a_executing",'
        '"cancel_requested_at":"2026-07-27T12:04:00+00:00"}'
    )

    payload = await build_run_status_payload(
        AsyncMock(), company_code="COMP1", run_id=run.run_id, run=run
    )

    assert payload["next_action"] == "cancelling"
    assert payload["is_terminal"] is False
    assert payload["cancellation"]["status"] == "requested"
    assert payload["cancellation"]["is_final"] is False
    assert payload["cancellation"]["previous_state"] == "segment_a_executing"


@pytest.mark.asyncio
async def test_status_exposes_additive_recovery_contract_for_expired_execution():
    run = _run(WorkflowState.SEGMENT_A_EXECUTING)
    run.updated_at = datetime.now(timezone.utc) - timedelta(hours=2)
    run.stage2_output_json = '{"status":"profiling"}'

    payload = await build_run_status_payload(
        AsyncMock(),
        company_code="COMP1",
        run_id=run.run_id,
        run=run,
    )

    assert payload["last_safe_checkpoint"] == "stage2_profiling"
    assert payload["lease_status"] == "expired"
    assert payload["retryable"] is False
    assert payload["resume_available"] is False
    assert payload["cancel_available"] is True
    assert payload["recovery_attempt"] == 0


@pytest.mark.asyncio
async def test_failed_status_exposes_retryability_and_attempt():
    run = _run(WorkflowState.FAILED)
    run.failure_json = '{"retryable":true,"error_message":"secret source detail"}'
    run.plan_json = '{"failure_retry_attempts":2}'

    payload = await build_run_status_payload(
        AsyncMock(),
        company_code="COMP1",
        run_id=run.run_id,
        run=run,
    )

    assert payload["retryable"] is True
    assert payload["recovery_attempt"] == 2
    assert payload["last_safe_checkpoint"] == "failure_recorded"
    # Failed must be terminal even when vector indexing never started, or the
    # UI keeps SSE watch active and Retry never POSTs a new run.
    assert payload["vector_indexing"]["status"] == "not_started"
    assert payload["is_terminal"] is True


@pytest.mark.asyncio
async def test_expired_status_is_terminal_without_vector_indexing():
    run = _run(WorkflowState.EXPIRED)

    payload = await build_run_status_payload(
        AsyncMock(),
        company_code="COMP1",
        run_id=run.run_id,
        run=run,
    )

    assert payload["workflow_state"] == "expired"
    assert payload["vector_indexing"]["status"] == "not_started"
    assert payload["is_terminal"] is True


@pytest.mark.asyncio
async def test_final_review_status_points_to_canonical_review_endpoint():
    import json

    run = _run(WorkflowState.FINAL_REVIEW)
    run.plan_json = json.dumps(
        {
            "final_review_snapshot": {
                "status": "ready",
                "items": [{"item_id": "item_entity_1", "record_key": "entity:table:t"}],
                "count": 1,
                "summary": {"total": 1},
            }
        }
    )
    with patch(
        "knowledge_base.governance.status_service.load_company_run",
        new_callable=AsyncMock,
        return_value=run,
    ):
        payload = await build_run_status_payload(
            AsyncMock(),
            company_code="COMP1",
            run_id=run.run_id,
        )

    assert payload["next_action"] == "review_and_publish"
    assert payload["next_endpoint"] == f"/kb/runs/{run.run_id}/review"
    assert payload["final_review_ui_ready"] is True
    assert payload["action_required"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "expected_percent"),
    [
        (WorkflowState.SEGMENT_A_EXECUTING, 15),
        (WorkflowState.SEGMENT_B1_EXECUTING, 50),
        (WorkflowState.SEGMENT_B2_EXECUTING, 85),
    ],
)
async def test_executing_status_exposes_processing_progress(state, expected_percent):
    run = _run(state)
    with patch(
        "knowledge_base.governance.status_service.load_company_run",
        new_callable=AsyncMock,
        return_value=run,
    ):
        payload = await build_run_status_payload(
            AsyncMock(),
            company_code="COMP1",
            run_id=run.run_id,
        )

    assert payload["next_action"] == "processing"
    assert payload["progress_percent"] == expected_percent
    assert payload["is_terminal"] is False


@pytest.mark.asyncio
async def test_completed_status_exposes_failed_vector_projection():
    run = _run(WorkflowState.COMPLETED)
    db = AsyncMock()
    vector_result = MagicMock()
    vector_result.all.return_value = [("failed", 55)]
    db.execute.return_value = vector_result

    with patch(
        "knowledge_base.governance.status_service.load_company_run",
        new_callable=AsyncMock,
        return_value=run,
    ):
        payload = await build_run_status_payload(
            db,
            company_code="COMP1",
            run_id=run.run_id,
        )

    assert payload["workflow_state"] == "completed"
    assert payload["has_warnings"] is True
    v_idx = payload["vector_indexing"]
    assert v_idx["status"] == "failed"
    assert v_idx["total"] == 55
    assert v_idx["pending"] == 0
    assert v_idx["in_progress"] == 0
    assert v_idx["completed"] == 0
    assert v_idx["failed"] == 55
    assert "vector indexing failed" in payload["status_message"]


@pytest.mark.asyncio
async def test_completed_status_uses_single_vector_checkpoint_query_when_available():
    run = _run(WorkflowState.COMPLETED)
    checkpoint = KBVectorIndexRun(
        company_code="COMP1",
        connection_id=176,
        run_id=run.run_id,
        status="vector_completed",
        phase="vector_completed",
        total_items=5000,
        queued_items=0,
        in_progress_items=0,
        completed_items=5000,
        failed_items=0,
        batches_completed=50,
        batches_total=50,
    )
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = checkpoint
    db.execute.return_value = result

    payload = await build_run_status_payload(
        db,
        company_code="COMP1",
        run_id=run.run_id,
        run=run,
    )

    # Vector checkpoint, publication summary, and completed-run NL-SQL readiness.
    assert db.execute.await_count == 3
    assert payload["vector_indexing"]["total"] == 5000
    assert payload["vector_indexing"]["percent"] == 100
    assert payload["knowledge_published"] is True
    assert payload["search_ready"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("vector_status", "search_ready", "next_action", "terminal"),
    [
        ("vector_completed", True, "completed", True),
        ("not_required", True, "completed", True),
        ("completed", True, "completed", True),
        ("not_started", False, "investigate_search", False),
        ("vector_queued", False, "waiting_for_search", False),
        ("embedding", False, "waiting_for_search", False),
        ("qdrant_upsert", False, "waiting_for_search", False),
        ("vector_degraded", False, "retry_search", True),
        ("vector_failed", False, "retry_search", True),
        ("provider_blocked", False, "retry_search", True),
    ],
)
async def test_completed_readiness_truth_table(
    vector_status, search_ready, next_action, terminal
):
    run = _run(WorkflowState.COMPLETED)
    vector_payload = {
        "status": vector_status,
        "phase": vector_status,
        "total": 1,
        "queued": 0,
        "pending": 0,
        "in_progress": 0,
        "completed": 1 if search_ready else 0,
        "failed": 0,
        "percent": 100 if search_ready else 0,
        "batches_completed": 0,
        "batches_total": 0,
        "last_progress_at": None,
        "oldest_pending_age_seconds": 0,
        "retrying_count": 0,
        "next_retry_at": None,
        "last_error": None,
    }
    with patch(
        "knowledge_base.governance.status_service._build_vector_indexing_payload",
        new_callable=AsyncMock,
        return_value=vector_payload,
    ):
        payload = await build_run_status_payload(
            AsyncMock(), company_code="COMP1", run_id=run.run_id, run=run
        )

    assert payload["knowledge_published"] is True
    assert payload["search_ready"] is search_ready
    assert payload["next_action"] == next_action
    assert payload["is_terminal"] is terminal
    assert is_vector_indexing_terminal(vector_status) is terminal
    if next_action == "retry_search":
        assert payload["next_endpoint"] == f"/kb/runs/{run.run_id}/vector-index/retry"


@pytest.mark.asyncio
async def test_completed_without_checkpoint_or_outbox_is_not_search_ready():
    run = _run(WorkflowState.COMPLETED)
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    result.all.return_value = []
    result.scalar.return_value = 0
    db.execute.return_value = result

    payload = await build_run_status_payload(
        db, company_code="COMP1", run_id=run.run_id, run=run
    )

    assert payload["vector_indexing"]["status"] == "not_started"
    assert payload["knowledge_published"] is True
    assert payload["search_ready"] is False
    assert payload["next_action"] == "investigate_search"
    assert payload["is_terminal"] is False


@pytest.mark.asyncio
async def test_value_update_inherits_ready_search_from_prior_graph_run():
    run = _run(WorkflowState.COMPLETED)
    run.plan_json = '{"mode":"value_update"}'
    prior_graph_run = _run(WorkflowState.COMPLETED)
    prior_graph_run.run_id = "run_prior_graph"
    prior_graph_run.plan_json = '{"mode":"fresh"}'
    prior_graph_run.graph_version = "g_prior"
    source_vector = {
        "status": "vector_completed",
        "phase": "vector_completed",
        "total": 965,
        "completed": 965,
        "last_progress_at": "2026-09-04T14:00:00+00:00",
    }
    with patch(
        "knowledge_base.governance.status_service._build_vector_indexing_payload",
        new_callable=AsyncMock,
        side_effect=[
            {"status": "not_started", "phase": "not_started"},
            source_vector,
        ],
    ), patch(
        "knowledge_base.governance.status_service._find_published_graph_search_source",
        new_callable=AsyncMock,
        return_value=(prior_graph_run, source_vector),
    ):
        payload = await build_run_status_payload(
            AsyncMock(), company_code="COMP1", run_id=run.run_id, run=run
        )

    assert payload["search_ready"] is True
    assert payload["next_action"] == "completed"
    assert payload["vector_indexing"]["status"] == "not_required"
    assert payload["vector_indexing"]["total"] == 0
    assert payload["vector_indexing"]["source_graph_run_id"] == "run_prior_graph"
    assert payload["source_graph_run_id"] == "run_prior_graph"
    assert payload["source_graph_version"] == "g_prior"
    assert "existing search index" in payload["status_message"]


@pytest.mark.asyncio
async def test_completed_status_exposes_count_only_publication_summary():
    run = _run(WorkflowState.COMPLETED)
    checkpoint = KBVectorIndexRun(
        company_code="COMP1",
        connection_id=176,
        run_id=run.run_id,
        status="vector_completed",
        phase="vector_completed",
        total_items=12,
        completed_items=12,
    )
    artifact = KBPipelineArtifact(
        company_code="COMP1",
        connection_id=176,
        run_id=run.run_id,
        record_count=12,
        rejected_count=3,
    )
    checkpoint_result = MagicMock()
    checkpoint_result.scalar_one_or_none.return_value = checkpoint
    artifact_result = MagicMock()
    artifact_result.scalar_one_or_none.return_value = artifact
    db = AsyncMock()
    db.execute.side_effect = [checkpoint_result, artifact_result]

    payload = await build_run_status_payload(
        db, company_code="COMP1", run_id=run.run_id, run=run
    )

    assert payload["publication_summary"] == {
        "published_records": 12,
        "rejected_records": 3,
        "supported_now": {"knowledge_records": 12, "search_records": 12},
        "not_ready": {"rejected_records": 3, "search_records": 0},
    }


@pytest.mark.asyncio
async def test_search_cannot_be_ready_before_relational_publication():
    run = _run(WorkflowState.PUBLISHING)
    checkpoint = KBVectorIndexRun(
        company_code="COMP1",
        connection_id=176,
        run_id=run.run_id,
        status="vector_completed",
        phase="vector_completed",
        total_items=1,
        completed_items=1,
        failed_items=0,
    )
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = checkpoint
    db.execute.return_value = result

    payload = await build_run_status_payload(
        db, company_code="COMP1", run_id=run.run_id, run=run
    )

    assert payload["knowledge_published"] is False
    assert payload["search_ready"] is False


@pytest.mark.asyncio
async def test_status_route_returns_tenant_scoped_payload():
    current_user = MagicMock(company_id="COMP1")
    db = AsyncMock()
    expected = {"run_id": "run_status_test", "workflow_state": "completed"}
    accessible_run = _run(WorkflowState.COMPLETED)
    with (
        patch(
            "routers.kb_creator._load_accessible_run_or_404",
            new_callable=AsyncMock,
            return_value=accessible_run,
        ),
        patch(
            "knowledge_base.governance.status_service.build_run_status_payload",
            new_callable=AsyncMock,
            return_value=expected,
        ) as build_status,
    ):
        response = await get_governed_kb_run_status(
            run_id="run_status_test",
            current_user=current_user,
            db=db,
        )

    assert response == expected
    build_status.assert_awaited_once_with(
        db,
        company_code="COMP1",
        run_id="run_status_test",
        run=accessible_run,
    )


@pytest.mark.asyncio
async def test_status_emits_utc_timestamps_and_nonnegative_elapsed_seconds():
    run = _run(WorkflowState.SEGMENT_A_EXECUTING)
    payload = await build_run_status_payload(
        AsyncMock(),
        company_code="COMP1",
        run_id=run.run_id,
        run=run,
    )

    assert payload["created_at"].endswith("+00:00")
    assert payload["started_at"].endswith("+00:00")
    assert payload["server_time"].endswith("+00:00")
    assert payload["elapsed_seconds"] >= 0


@pytest.mark.asyncio
async def test_sse_returns_404_without_client_connection_scope():
    current_user = MagicMock(company_id="COMP1")
    request = MagicMock()
    request.is_disconnected = AsyncMock(return_value=False)
    with patch(
        "routers.kb_creator._load_accessible_run_or_404",
        new_callable=AsyncMock,
        side_effect=HTTPException(status_code=404, detail="KB pipeline run not found"),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await stream_governed_kb_run_status(
                run_id="missing",
                request=request,
                current_user=current_user,
                db=AsyncMock(),
            )
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_sse_first_chunk_is_immediate_status_without_poll_query():
    current_user = MagicMock(company_id="COMP1")
    request = MagicMock()
    request.is_disconnected = AsyncMock(return_value=False)
    accessible_run = _run(WorkflowState.SEGMENT_A_EXECUTING)
    db = AsyncMock()

    with patch(
        "routers.kb_creator._load_accessible_run_or_404",
        new_callable=AsyncMock,
        return_value=accessible_run,
    ):
        response = await stream_governed_kb_run_status(
            run_id=accessible_run.run_id,
            request=request,
            current_user=current_user,
            db=db,
        )
        first_chunk = await response.body_iterator.__anext__()

    assert first_chunk.startswith("event: status\n")
    assert '"elapsed_seconds"' in first_chunk
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_sse_cancelled_emits_complete_and_stops_without_vector_terminal():
    current_user = MagicMock(company_id="COMP1")
    request = MagicMock()
    request.is_disconnected = AsyncMock(return_value=False)
    accessible_run = _run(WorkflowState.CANCELLED)
    payload = {
        "run_id": accessible_run.run_id,
        "workflow_state": WorkflowState.CANCELLED.value,
        "is_terminal": True,
        "pending_questions_count": 0,
        "progress_percent": 100,
        "progress_detail": None,
        "vector_indexing": {"status": "not_started", "phase": "not_started"},
        "updated_at": "2026-07-27T12:05:00+00:00",
        "elapsed_seconds": 300,
        "cancellation": {"status": "cancelled", "is_final": True},
    }

    class SessionContext:
        async def __aenter__(self):
            return AsyncMock()

        async def __aexit__(self, *_args):
            return False

    with (
        patch(
            "routers.kb_creator._load_accessible_run_or_404",
            new=AsyncMock(return_value=accessible_run),
        ),
        patch(
            "knowledge_base.governance.status_service.build_run_status_payload",
            new=AsyncMock(return_value=payload),
        ),
        patch("routers.kb_creator.db_manager.SessionLocal", return_value=SessionContext()),
    ):
        response = await stream_governed_kb_run_status(
            run_id=accessible_run.run_id,
            request=request,
            current_user=current_user,
            db=AsyncMock(),
        )
        initial = await response.body_iterator.__anext__()
        terminal_status = await response.body_iterator.__anext__()
        complete = await response.body_iterator.__anext__()
        with pytest.raises(StopAsyncIteration):
            await response.body_iterator.__anext__()

    assert initial.startswith("event: status")
    assert terminal_status.startswith("event: status")
    assert complete.startswith("event: complete")
    assert '"status": "not_started"' in complete
