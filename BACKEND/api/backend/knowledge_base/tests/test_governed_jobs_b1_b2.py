"""
Unit and integration tests for Segment B1 & B2 Governed Jobs (run_segment_b1_job, run_segment_b2_job).

Run with: pytest backend/knowledge_base/tests/test_governed_jobs_b1_b2.py -v
"""

from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from knowledge_base.governance.constants import WorkflowState, GovernanceState, Gate
from knowledge_base.hitl.schemas import SegmentResult
from knowledge_base.orchestrator.governed_jobs import run_segment_b1_job, run_segment_b2_job
from models import KBPipelineRun, KBKnowledgeRule, KBKnowledgeRelationship


@pytest.mark.asyncio
async def test_run_segment_b1_job_stale_claim():
    """Verify that run_segment_b1_job returns status='stale' if CAS claim fails."""
    mock_run = MagicMock()
    mock_run.run_id = "run_123"
    mock_run.company_code = "COMP"
    mock_run.connection_id = 1
    mock_run.workflow_state = WorkflowState.COMPLETED.value

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new_callable=AsyncMock) as mock_load, \
         patch("knowledge_base.governance.run_service.claim_for_execution", new_callable=AsyncMock) as mock_claim, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls:

        mock_db = AsyncMock()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load.return_value = mock_run
        mock_claim.return_value = False

        res = await run_segment_b1_job(run_id="run_123", expected_state=WorkflowState.SEGMENT_B1_QUEUED)
        assert res == {"status": "stale", "run_id": "run_123"}
        mock_claim.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_segment_b1_job_not_found():
    """Verify that run_segment_b1_job returns status='not_found' if run does not exist."""
    with patch("knowledge_base.governance.run_service.load_run_for_worker", new_callable=AsyncMock) as mock_load, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls:

        mock_db = AsyncMock()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load.return_value = None

        res = await run_segment_b1_job(run_id="nonexistent_run")
        assert res == {"status": "not_found", "run_id": "nonexistent_run"}


@pytest.mark.asyncio
async def test_run_segment_b1_job_success():
    """Verify that run_segment_b1_job claims execution and delegates to run_segment_b1."""
    mock_run = MagicMock()
    mock_run.run_id = "run_123"
    mock_run.company_code = "COMP"
    mock_run.connection_id = 1
    mock_run.created_by = 42
    mock_run.workflow_state = WorkflowState.SEGMENT_B1_QUEUED.value
    mock_run.schema_snapshot_json = '{"users": {"columns": {"id": "INT"}}}'
    mock_run.plan_json = '{"sop_text": "sample sop"}'

    expected_segment_result = SegmentResult(
        status="waiting_for_input",
        run_id="run_123",
        next_gate="semantic_clarification",
        gate_has_items=True,
    )

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new_callable=AsyncMock) as mock_load, \
         patch("knowledge_base.governance.run_service.claim_for_execution", new_callable=AsyncMock) as mock_claim, \
         patch("knowledge_base.orchestrator.segments.run_segment_b1", new_callable=AsyncMock) as mock_b1, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls:

        mock_db = AsyncMock()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load.return_value = mock_run
        mock_claim.return_value = True
        mock_b1.return_value = expected_segment_result

        res = await run_segment_b1_job(run_id="run_123")
        assert res["status"] == "waiting_for_input"
        assert res["run_id"] == "run_123"
        assert res["next_gate"] == "semantic_clarification"
        assert res["gate_has_items"] is True
        mock_b1.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_segment_b1_job_exception_marks_failed():
    """Verify that an unhandled exception in run_segment_b1 marks the run failed and re-raises."""
    mock_run = MagicMock()
    mock_run.run_id = "run_123"
    mock_run.company_code = "COMP"
    mock_run.connection_id = 1
    mock_run.created_by = 42
    mock_run.workflow_state = WorkflowState.SEGMENT_B1_QUEUED.value
    mock_run.schema_snapshot_json = "{}"
    mock_run.plan_json = "{}"

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new_callable=AsyncMock) as mock_load, \
         patch("knowledge_base.governance.run_service.claim_for_execution", new_callable=AsyncMock) as mock_claim, \
         patch("knowledge_base.governance.run_service.mark_failed", new_callable=AsyncMock) as mock_mark_failed, \
         patch("knowledge_base.orchestrator.segments.run_segment_b1", new_callable=AsyncMock) as mock_b1, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls:

        mock_db = AsyncMock()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load.return_value = mock_run
        mock_claim.return_value = True
        mock_b1.side_effect = RuntimeError("B1 Pipeline Crash")

        with pytest.raises(RuntimeError, match="B1 Pipeline Crash"):
            await run_segment_b1_job(run_id="run_123")

        mock_mark_failed.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_segment_b2_job_stale_claim():
    """Verify that run_segment_b2_job returns status='stale' when CAS claim fails."""
    mock_run = MagicMock()
    mock_run.run_id = "run_456"
    mock_run.company_code = "COMP"
    mock_run.connection_id = 1
    mock_run.workflow_state = WorkflowState.COMPLETED.value

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new_callable=AsyncMock) as mock_load, \
         patch("knowledge_base.governance.run_service.claim_for_execution", new_callable=AsyncMock) as mock_claim, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls:

        mock_db = AsyncMock()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load.return_value = mock_run
        mock_claim.return_value = False

        res = await run_segment_b2_job(run_id="run_456")
        assert res == {"status": "stale", "run_id": "run_456"}


@pytest.mark.asyncio
async def test_run_segment_b2_job_post_answer_recompute_pass():
    """Verify B2 post-answer recompute transitions to final_review when all affected rules validate cleanly."""
    mock_run = MagicMock()
    mock_run.run_id = "run_456"
    mock_run.company_code = "COMP"
    mock_run.connection_id = 1
    mock_run.current_round = 1
    mock_run.workflow_state = WorkflowState.SEGMENT_B2_QUEUED.value
    mock_run.schema_snapshot_json = '{"tables": {"orders": {"columns": [{"name": "amount", "type": "DECIMAL"}]}}}'

    rule_1 = KBKnowledgeRule(
        record_key="rule:metric:total_sales",
        rule_type="metric",
        rule_name="Total Sales",
        formula_sql="SUM(orders.amount)",
        governance_state=GovernanceState.PENDING_CLARIFICATION.value,
        dependency_keys_json='["entity:column:orders:amount"]',
        synonyms_json='["sales"]',
        aggregation="SUM",
        base_entity="Order",
        entity_grain="One order",
        valid_dimensions_json='["Customer"]',
        default_filters_json='{"mode":"none","reason":"No default filters apply"}',
        exclusions_json='{"mode":"none","reason":"No exclusions apply"}',
        time_field="Order date",
        time_basis="order event time",
        currency="USD",
        unit="currency",
        null_handling="skip_nulls",
        duplicate_handling="one row per order",
        definition_owner="Finance",
        source_claim_ids_json='["clm_sales"]',
        validation_cases_json='[{"case":"one order","expected":"amount"}]',
    )

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new_callable=AsyncMock) as mock_load, \
         patch("knowledge_base.governance.run_service.claim_for_execution", new_callable=AsyncMock) as mock_claim, \
         patch("knowledge_base.governance.run_service.transition", new_callable=AsyncMock) as mock_transition, \
         patch("knowledge_base.governance.staging_service.list_staged_relationships", new_callable=AsyncMock) as mock_list_rel, \
         patch("knowledge_base.governance.staging_service.list_staged_entities", new_callable=AsyncMock) as mock_list_ent, \
         patch("knowledge_base.governance.staging_service.list_rule_proposals", new_callable=AsyncMock) as mock_list_rules, \
         patch("knowledge_base.governance.dependency_graph.affected_records", new_callable=AsyncMock) as mock_affected, \
         patch("knowledge_base.hitl.queue_service.get_pending_questions", new_callable=AsyncMock) as mock_pending_q, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls:

        mock_db = AsyncMock()
        mock_exec_res = MagicMock()
        mock_exec_res.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_exec_res
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load.return_value = mock_run
        mock_claim.return_value = True
        mock_list_ent.return_value = []
        mock_list_rel.return_value = []
        mock_affected.return_value = {"rule:metric:total_sales"}
        mock_list_rules.return_value = [rule_1]
        mock_pending_q.return_value = []
        mock_transition.return_value = True

        res = await run_segment_b2_job(
            run_id="run_456",
            changed_record_keys=["rule:metric:total_sales"]
        )

        assert res["status"] == "success"
        assert res["next_state"] == WorkflowState.FINAL_REVIEW.value
        assert res["affected_records_count"] == 1
        assert res["new_questions_count"] == 0
        assert rule_1.governance_state == GovernanceState.PENDING_APPROVAL.value
        mock_transition.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_segment_b2_job_post_answer_recompute_fail():
    """Verify B2 post-answer recompute transitions back to semantic_clarification when rule validation fails."""
    mock_run = MagicMock()
    mock_run.run_id = "run_789"
    mock_run.company_code = "COMP"
    mock_run.connection_id = 1
    mock_run.current_round = 1
    mock_run.workflow_state = WorkflowState.SEGMENT_B2_QUEUED.value
    mock_run.schema_snapshot_json = '{"tables": {"orders": {"columns": [{"name": "amount", "type": "DECIMAL"}]}}}'

    # Invalid formula referring to unknown column
    rule_invalid = KBKnowledgeRule(
        record_key="rule:metric:bad_sales",
        rule_type="metric",
        rule_name="Bad Sales",
        formula_sql="SUM(orders.nonexistent_col)",
        governance_state=GovernanceState.PENDING_CLARIFICATION.value,
        dependency_keys_json='["entity:column:orders:nonexistent_col"]',
    )

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new_callable=AsyncMock) as mock_load, \
         patch("knowledge_base.governance.run_service.claim_for_execution", new_callable=AsyncMock) as mock_claim, \
         patch("knowledge_base.governance.run_service.transition", new_callable=AsyncMock) as mock_transition, \
         patch("knowledge_base.governance.staging_service.list_staged_relationships", new_callable=AsyncMock) as mock_list_rel, \
         patch("knowledge_base.governance.staging_service.list_staged_entities", new_callable=AsyncMock) as mock_list_ent, \
         patch("knowledge_base.governance.staging_service.list_rule_proposals", new_callable=AsyncMock) as mock_list_rules, \
         patch("knowledge_base.governance.dependency_graph.affected_records", new_callable=AsyncMock) as mock_affected, \
         patch("knowledge_base.governance.question_service.generate_and_persist_gate2_questions", new_callable=AsyncMock) as mock_gen_q, \
         patch("knowledge_base.hitl.queue_service.get_pending_questions", new_callable=AsyncMock) as mock_pending_q, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls:

        mock_db = AsyncMock()
        mock_exec_res = MagicMock()
        mock_exec_res.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_exec_res
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load.return_value = mock_run
        mock_claim.return_value = True
        mock_list_ent.return_value = []
        mock_list_rel.return_value = []
        mock_affected.return_value = {"rule:metric:bad_sales"}
        mock_list_rules.return_value = [rule_invalid]
        mock_gen_q.return_value = 1
        mock_pending_q.return_value = []
        mock_transition.return_value = True

        res = await run_segment_b2_job(
            run_id="run_789",
            changed_record_keys=["rule:metric:bad_sales"]
        )

        assert res["status"] == "success"
        assert res["next_state"] == WorkflowState.SEMANTIC_CLARIFICATION.value
        assert res["new_questions_count"] == 1
        assert rule_invalid.governance_state == GovernanceState.PENDING_CLARIFICATION.value
        mock_gen_q.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_segment_b2_autofills_and_parks_incomplete_not_quiz():
    """Valid formula + empty metadata → autofill or park; never reopen Gate 2 checklist."""
    mock_run = MagicMock(
        run_id="run_runwide",
        company_code="COMP",
        connection_id=1,
        current_round=1,
        workflow_state=WorkflowState.SEGMENT_B2_RUNNING.value,
        schema_snapshot_json='{"tables": {"orders": {"columns": [{"name": "amount", "type": "DECIMAL"}]}}}',
    )
    stale_metric = KBKnowledgeRule(
        record_key="rule:metric:stale_incomplete",
        rule_type="metric",
        rule_name="Stale incomplete metric",
        formula_sql="SUM(orders.amount)",
        target_table="orders",
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new=AsyncMock(return_value=mock_run)), \
         patch("knowledge_base.governance.run_service.claim_for_execution", new=AsyncMock(return_value=True)), \
         patch("knowledge_base.governance.run_service.transition", new_callable=AsyncMock) as mock_transition, \
         patch("knowledge_base.governance.staging_service.list_staged_relationships", new=AsyncMock(return_value=[])), \
         patch("knowledge_base.governance.staging_service.list_staged_entities", new=AsyncMock(return_value=[])), \
         patch("knowledge_base.governance.staging_service.list_rule_proposals", new=AsyncMock(return_value=[stale_metric])), \
         patch("knowledge_base.governance.dependency_graph.affected_records", new=AsyncMock(return_value=set())), \
         patch("knowledge_base.governance.question_service.generate_and_persist_gate2_questions", new=AsyncMock(return_value=0)) as mock_gen_q, \
         patch("knowledge_base.hitl.queue_service.get_pending_questions", new=AsyncMock(return_value=[])), \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls:
        mock_db = AsyncMock()
        mock_exec_res = MagicMock()
        mock_exec_res.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_exec_res
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_transition.return_value = True

        result = await run_segment_b2_job(run_id="run_runwide", changed_record_keys=[])

    assert result["next_state"] == WorkflowState.FINAL_REVIEW.value
    assert stale_metric.governance_state in {
        GovernanceState.PENDING_APPROVAL.value,
        GovernanceState.PENDING_REVIEW_MANUAL.value,
    }
    mock_gen_q.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_segment_b2_never_reasks_parked_needs_review():
    """needs_business_review → PENDING_REVIEW_MANUAL must not regenerate questions."""
    mock_run = MagicMock()
    mock_run.run_id = "run_parked"
    mock_run.company_code = "COMP"
    mock_run.connection_id = 1
    mock_run.current_round = 3
    mock_run.workflow_state = WorkflowState.SEGMENT_B2_QUEUED.value
    mock_run.schema_snapshot_json = '{"tables": {"orders": {"columns": [{"name": "amount", "type": "DECIMAL"}]}}}'

    parked = KBKnowledgeRule(
        record_key="rule:metric:parked",
        rule_type="metric",
        rule_name="Parked Sales",
        formula_sql="SUM(orders.amount)",
        target_table="orders",
        governance_state=GovernanceState.PENDING_REVIEW_MANUAL.value,
    )

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new=AsyncMock(return_value=mock_run)), \
         patch("knowledge_base.governance.run_service.claim_for_execution", new=AsyncMock(return_value=True)), \
         patch("knowledge_base.governance.run_service.transition", new_callable=AsyncMock) as mock_transition, \
         patch("knowledge_base.governance.staging_service.list_staged_relationships", new=AsyncMock(return_value=[])), \
         patch("knowledge_base.governance.staging_service.list_staged_entities", new=AsyncMock(return_value=[])), \
         patch("knowledge_base.governance.staging_service.list_rule_proposals", new=AsyncMock(return_value=[parked])), \
         patch("knowledge_base.governance.dependency_graph.affected_records", new=AsyncMock(return_value={"rule:metric:parked"})), \
         patch("knowledge_base.governance.question_service.generate_and_persist_gate2_questions", new=AsyncMock(return_value=0)) as mock_gen_q, \
         patch("knowledge_base.hitl.queue_service.get_pending_questions", new=AsyncMock(return_value=[])), \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls:
        mock_db = AsyncMock()
        mock_exec_res = MagicMock()
        mock_exec_res.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_exec_res
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_transition.return_value = True

        res = await run_segment_b2_job(run_id="run_parked", changed_record_keys=["rule:metric:parked"])

    assert res["next_state"] == WorkflowState.FINAL_REVIEW.value
    assert parked.governance_state == GovernanceState.PENDING_REVIEW_MANUAL.value
    mock_gen_q.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_segment_b2_job_non_formula_invalid_generates_questions_and_blocks_final_review():
    """Verify that an invalid non-formula rule (missing required description key) generates a Gate 2 question and blocks final_review."""
    mock_run = MagicMock()
    mock_run.run_id = "run_non_formula"
    mock_run.company_code = "COMP"
    mock_run.connection_id = 1
    mock_run.current_round = 1
    mock_run.workflow_state = WorkflowState.SEGMENT_B2_RUNNING.value
    mock_run.schema_snapshot_json = "{}"

    kpi_invalid = KBKnowledgeRule(
        record_key="rule:kpi:revenue_kpi",
        rule_type="kpi",
        rule_name="Revenue KPI",
        formula_sql=None,
        description="{}",  # missing linked_metric_record_key
        governance_state=GovernanceState.PENDING_CLARIFICATION.value,
    )

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new_callable=AsyncMock) as mock_load, \
         patch("knowledge_base.governance.run_service.claim_for_execution", new_callable=AsyncMock) as mock_claim, \
         patch("knowledge_base.governance.run_service.transition", new_callable=AsyncMock) as mock_transition, \
         patch("knowledge_base.governance.staging_service.list_staged_relationships", new_callable=AsyncMock) as mock_list_rel, \
         patch("knowledge_base.governance.staging_service.list_staged_entities", new_callable=AsyncMock) as mock_list_ent, \
         patch("knowledge_base.governance.staging_service.list_rule_proposals", new_callable=AsyncMock) as mock_list_rules, \
         patch("knowledge_base.governance.dependency_graph.affected_records", new_callable=AsyncMock) as mock_affected, \
         patch("knowledge_base.governance.question_service.generate_and_persist_gate2_questions", new_callable=AsyncMock) as mock_gen_q, \
         patch("knowledge_base.hitl.queue_service.get_pending_questions", new_callable=AsyncMock) as mock_pending_q, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls:

        mock_db = AsyncMock()
        mock_exec_res = MagicMock()
        mock_exec_res.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_exec_res
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load.return_value = mock_run
        mock_claim.return_value = True
        mock_list_ent.return_value = []
        mock_list_rel.return_value = []
        mock_affected.return_value = {"rule:kpi:revenue_kpi"}
        mock_list_rules.return_value = [kpi_invalid]
        mock_gen_q.return_value = 1
        mock_pending_q.return_value = []
        mock_transition.return_value = True

        res = await run_segment_b2_job(
            run_id="run_non_formula",
            changed_record_keys=["rule:kpi:revenue_kpi"]
        )

        assert res["status"] == "success"
        assert res["next_state"] == WorkflowState.SEMANTIC_CLARIFICATION.value
        assert res["new_questions_count"] == 1
        assert kpi_invalid.governance_state == GovernanceState.PENDING_CLARIFICATION.value
        mock_gen_q.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_segment_b2_job_unresolved_staged_entity_or_rel_blocks_final_review():
    """Verify that if any staged entity or relationship remains in pending_clarification, transition to final_review is blocked."""
    mock_run = MagicMock()
    mock_run.run_id = "run_unresolved"
    mock_run.company_code = "COMP"
    mock_run.connection_id = 1
    mock_run.current_round = 1
    mock_run.workflow_state = WorkflowState.SEGMENT_B2_RUNNING.value
    mock_run.schema_snapshot_json = "{}"

    unresolved_rel = MagicMock()
    unresolved_rel.record_key = "rel:unresolved"
    unresolved_rel.governance_state = GovernanceState.PENDING_CLARIFICATION.value
    unresolved_rel.is_current = 0

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new_callable=AsyncMock) as mock_load, \
         patch("knowledge_base.governance.run_service.claim_for_execution", new_callable=AsyncMock) as mock_claim, \
         patch("knowledge_base.governance.run_service.transition", new_callable=AsyncMock) as mock_transition, \
         patch("knowledge_base.governance.staging_service.list_staged_relationships", new_callable=AsyncMock) as mock_list_rel, \
         patch("knowledge_base.governance.staging_service.list_staged_entities", new_callable=AsyncMock) as mock_list_ent, \
         patch("knowledge_base.governance.staging_service.list_rule_proposals", new_callable=AsyncMock) as mock_list_rules, \
         patch("knowledge_base.governance.dependency_graph.affected_records", new_callable=AsyncMock) as mock_affected, \
         patch("knowledge_base.governance.question_service.generate_and_persist_gate2_questions", new_callable=AsyncMock) as mock_gen_q, \
         patch("knowledge_base.hitl.queue_service.get_pending_questions", new_callable=AsyncMock) as mock_pending_q, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls:

        mock_db = AsyncMock()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load.return_value = mock_run
        mock_claim.return_value = True
        mock_list_ent.return_value = []
        mock_list_rel.return_value = [unresolved_rel]
        mock_affected.return_value = set()
        mock_list_rules.return_value = []
        mock_pending_q.return_value = []
        mock_transition.return_value = True

        res = await run_segment_b2_job(run_id="run_unresolved")

        assert res["status"] == "success"
        assert res["next_state"] == WorkflowState.SEMANTIC_CLARIFICATION.value
        mock_transition.assert_awaited_once_with(
            mock_db,
            run_id="run_unresolved",
            company_code="COMP",
            connection_id=1,
            expected=WorkflowState.SEGMENT_B2_EXECUTING,
            target=WorkflowState.SEMANTIC_CLARIFICATION,
            current_gate=Gate.SEMANTIC_CLARIFICATION.value,
            current_round=1,
        )


@pytest.mark.asyncio
async def test_run_segment_b1_job_claims_distinct_executing_state():
    """Verify that run_segment_b1_job specifies target_running_state=SEGMENT_B1_EXECUTING."""
    mock_run = MagicMock()
    mock_run.run_id = "run_b1_cas"
    mock_run.company_code = "COMP"
    mock_run.connection_id = 1
    mock_run.created_by = 42
    mock_run.workflow_state = WorkflowState.SEGMENT_B1_RUNNING.value
    mock_run.schema_snapshot_json = "{}"
    mock_run.plan_json = "{}"

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new_callable=AsyncMock) as mock_load, \
         patch("knowledge_base.governance.run_service.claim_for_execution", new_callable=AsyncMock) as mock_claim, \
         patch("knowledge_base.orchestrator.segments.run_segment_b1", new_callable=AsyncMock) as mock_b1, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls:

        mock_db = AsyncMock()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load.return_value = mock_run
        mock_claim.return_value = True
        mock_b1.return_value = SegmentResult(status="success", run_id="run_b1_cas")

        await run_segment_b1_job(run_id="run_b1_cas")

        mock_claim.assert_awaited_once_with(
            mock_db,
            run_id="run_b1_cas",
            company_code="COMP",
            connection_id=1,
            expected_waiting_state=WorkflowState.SEGMENT_B1_RUNNING,
            target_running_state=WorkflowState.SEGMENT_B1_EXECUTING,
        )


@pytest.mark.asyncio
async def test_run_segment_b2_job_claims_distinct_executing_state():
    """Verify that run_segment_b2_job specifies target_running_state=SEGMENT_B2_EXECUTING."""
    mock_run = MagicMock()
    mock_run.run_id = "run_b2_cas"
    mock_run.company_code = "COMP"
    mock_run.connection_id = 1
    mock_run.current_round = 1
    mock_run.workflow_state = WorkflowState.SEGMENT_B2_RUNNING.value
    mock_run.schema_snapshot_json = "{}"

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new_callable=AsyncMock) as mock_load, \
         patch("knowledge_base.governance.run_service.claim_for_execution", new_callable=AsyncMock) as mock_claim, \
         patch("knowledge_base.governance.run_service.transition", new_callable=AsyncMock) as mock_transition, \
         patch("knowledge_base.governance.staging_service.list_staged_relationships", new_callable=AsyncMock) as mock_list_rel, \
         patch("knowledge_base.governance.staging_service.list_staged_entities", new_callable=AsyncMock) as mock_list_ent, \
         patch("knowledge_base.governance.staging_service.list_rule_proposals", new_callable=AsyncMock) as mock_list_rules, \
         patch("knowledge_base.governance.dependency_graph.affected_records", new_callable=AsyncMock) as mock_affected, \
         patch("knowledge_base.governance.question_service.generate_and_persist_gate2_questions", new_callable=AsyncMock) as mock_gen_q, \
         patch("knowledge_base.hitl.queue_service.get_pending_questions", new_callable=AsyncMock) as mock_pending_q, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls:

        mock_db = AsyncMock()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load.return_value = mock_run
        mock_claim.return_value = True
        mock_list_ent.return_value = []
        mock_list_rel.return_value = []
        mock_affected.return_value = set()
        mock_list_rules.return_value = []
        mock_pending_q.return_value = []
        mock_transition.return_value = True

        await run_segment_b2_job(run_id="run_b2_cas")

        mock_claim.assert_awaited_once_with(
            mock_db,
            run_id="run_b2_cas",
            company_code="COMP",
            connection_id=1,
            expected_waiting_state=WorkflowState.SEGMENT_B2_RUNNING,
            target_running_state=WorkflowState.SEGMENT_B2_EXECUTING,
        )
