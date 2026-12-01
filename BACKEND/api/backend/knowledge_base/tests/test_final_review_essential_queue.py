"""Essential human queue + snapshot UI readiness on status."""

import json

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from knowledge_base.governance.constants import WorkflowState
from knowledge_base.governance.final_review_surface import (
    entity_requires_human_final_review,
    human_queue_mode,
    rule_requires_human_final_review,
    should_include_entity_in_final_review_snapshot,
)
from knowledge_base.governance.status_service import build_run_status_payload


def test_entity_essential_skips_measure_only_column(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "KB_FINAL_REVIEW_HUMAN_QUEUE_MODE", "essential")
    ent = MagicMock(entity_type="column")
    assert not should_include_entity_in_final_review_snapshot(
        ent,
        review_reasons=["schema_measure_candidate", "new_record"],
        provenance="ddl",
        requires_business_confirmation=False,
    )


def test_entity_essential_keeps_business_confirmation(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "KB_FINAL_REVIEW_HUMAN_QUEUE_MODE", "essential")
    ent = MagicMock(entity_type="table")
    assert entity_requires_human_final_review(
        review_reasons=["entity_identity_or_grain", "new_record"],
        provenance="ddl",
        requires_business_confirmation=True,
    )


def test_rule_essential_skips_baseline_count_metric():
    assert not rule_requires_human_final_review(
        review_reasons=["metric_definition", "new_record"],
        provenance="ddl",
        requires_business_confirmation=False,
        approve_blocked=False,
    )


@pytest.mark.asyncio
async def test_final_review_action_required_only_when_snapshot_ready():
    run = MagicMock()
    run.run_id = "run-1"
    run.company_code = "COMP1"
    run.connection_id = 1
    run.workflow_state = WorkflowState.FINAL_REVIEW.value
    run.created_by = 1
    run.plan_json = json.dumps(
        {
            "final_review_snapshot": {
                "status": "building",
                "items": [],
                "build_progress": {"percent": 42, "total_units": 100, "completed_units": 42},
                "summary": {"total": 0},
            }
        }
    )
    run.current_gate = None
    run.current_round = 0
    run.schema_fingerprint = None
    run.discovery_summary_json = None
    run.stage2_output_json = None
    run.plan_json = run.plan_json
    for attr in (
        "priority", "queue_name", "dispatch_status", "queued_at", "last_progress_at",
        "blocking_reason", "failure_json", "started_at", "created_at", "updated_at",
        "completed_at", "graph_version",
    ):
        setattr(run, attr, None)

    with patch(
        "knowledge_base.governance.status_service.load_company_run",
        new_callable=AsyncMock,
        return_value=run,
    ):
        building = await build_run_status_payload(
            AsyncMock(),
            company_code="COMP1",
            run_id=run.run_id,
            run=run,
            include_vector_details=False,
        )

    assert building["action_required"] is False
    assert building["final_review_ui_ready"] is False
    assert building["final_review_snapshot"]["build_progress"]["percent"] == 42

    run.plan_json = json.dumps(
        {
            "final_review_snapshot": {
                "status": "ready",
                "items": [{"item_id": "item_entity_1", "record_key": "k"}],
                "count": 1,
                "summary": {"total": 1, "human_review_total": 1},
            }
        }
    )
    with patch(
        "knowledge_base.governance.status_service.load_company_run",
        new_callable=AsyncMock,
        return_value=run,
    ):
        ready = await build_run_status_payload(
            AsyncMock(),
            company_code="COMP1",
            run_id=run.run_id,
            run=run,
            include_vector_details=False,
        )

    assert ready["final_review_ui_ready"] is True
    assert ready["action_required"] is True
