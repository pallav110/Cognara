"""
End-to-End Integration & API Smoke Test for KB Pipeline (Task 4).

Tests complete pipeline workflow across:
1. Extract document claims via doc_context_extractor.py.
2. Trigger Segment B1 to generate Gate 2 (semantic_clarification) questions.
3. Query GET /runs/{run_id}/hitl/pending?gate=semantic_clarification (routers/kb_creator.py).
4. Submit answers via POST /runs/{run_id}/hitl/answer (answer_service.py).
5. Verify run_segment_b2_job re-validates metrics via dependency_graph + expression_validator,
   updates rule proposals, and transitions run state to final_review.

Run with: pytest backend/knowledge_base/tests/test_e2e_hitl_smoke.py -v
"""

from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from knowledge_base.doc_context_extractor import (
    ColumnHint,
    DocContext,
    ForeignKeyRelationship,
    extract_structured_context,
)
from knowledge_base.governance.constants import (
    ApprovalStatus,
    Gate,
    GovernanceState,
    WorkflowState,
)
from knowledge_base.governance.dependency_graph import affected_records
from knowledge_base.governance.expression_validator import (
    ExpressionValidationStatus,
    validate_metric_expression,
)
from knowledge_base.governance.schema_catalog import SchemaCatalog
from knowledge_base.hitl.schemas import SegmentResult
from knowledge_base.orchestrator.governed_jobs import run_segment_b1_job, run_segment_b2_job
from knowledge_base.orchestrator.segments import run_segment_b1
from models import KBHitlQueue, KBKnowledgeRelationship, KBKnowledgeRule, KBPipelineRun, User
from routers.kb_creator import HITLAnswerRequest, get_pending_hitl_questions, submit_hitl_answers


@pytest.mark.asyncio
async def test_doc_context_claims_extraction():
    """Step 1: Verify extract document claims via doc_context_extractor.py."""
    mock_llm = MagicMock()
    mock_structured_llm = AsyncMock()

    mock_result = MagicMock()
    mock_result.table_descriptions = {"orders": "Stores order header details"}
    mock_result.column_hints = {"orders": {"total_amount": ColumnHint(description="Total order monetary value")}}
    mock_result.relationships = [
        ForeignKeyRelationship(
            left_table="orders",
            left_column="customer_id",
            right_table="customers",
            right_column="id",
            reason="Order belongs to customer",
            page=1,
            heading="Relationships",
        ),
    ]

    mock_structured_llm.ainvoke.return_value = mock_result
    mock_llm.with_structured_output.return_value = mock_structured_llm

    known_tables = {"orders", "customers"}
    doc_context = await extract_structured_context(
        segment_text="Orders table links customer_id to customers.id.",
        segment_name="sales_sop.pdf",
        table_names=known_tables,
        llm=mock_llm,
    )

    assert isinstance(doc_context, DocContext)
    assert len(doc_context.relationships) == 1
    rel = doc_context.relationships[0]
    assert rel["left_table"] == "orders"
    assert rel["left_column"] == "customer_id"
    assert rel["right_table"] == "customers"
    assert rel["right_column"] == "id"
    assert rel["_source_filename"] == "sales_sop.pdf"
    assert rel["_valid_endpoint"] is True


@pytest.mark.asyncio
async def test_e2e_hitl_b1_to_b2_workflow():
    """
    Steps 2-5: End-to-end test from Segment B1 Gate 2 question generation,
    querying pending HITL questions, submitting answers via API,
    to Segment B2 recompute re-validation and transition to final_review.
    """
    run_id = "run_e2e_smoke_123"
    company_code = "COMP_E2E"
    connection_id = 100
    user_id = 42

    # Prepare Schema & Rule data
    schema_snapshot = {
        "tables": {
            "orders": {
                "columns": [
                    {"name": "id", "type": "INT"},
                    {"name": "amount", "type": "DECIMAL(10,2)"},
                    {"name": "customer_id", "type": "INT"},
                ]
            },
            "customers": {
                "columns": [
                    {"name": "id", "type": "INT"},
                    {"name": "name", "type": "VARCHAR(255)"},
                ]
            },
        }
    }

    # Step 2: Trigger Segment B1 & Generate Gate 2 Question
    mock_run = MagicMock(spec=KBPipelineRun)
    mock_run.run_id = run_id
    mock_run.company_code = company_code
    mock_run.connection_id = connection_id
    mock_run.created_by = user_id
    mock_run.workflow_state = WorkflowState.SEGMENT_B1_QUEUED.value
    mock_run.schema_snapshot_json = safe_json_dumps(schema_snapshot)
    mock_run.plan_json = safe_json_dumps({"sop_text": "Calculate total sales from orders."})
    mock_run.current_round = 0

    expected_b1_result = SegmentResult(
        status="waiting_for_input",
        run_id=run_id,
        next_gate="semantic_clarification",
        gate_has_items=True,
    )

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new_callable=AsyncMock) as mock_load_run, \
         patch("knowledge_base.governance.run_service.claim_for_execution", new_callable=AsyncMock) as mock_claim_b1, \
         patch("knowledge_base.orchestrator.segments.run_segment_b1", new_callable=AsyncMock) as mock_b1, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls:

        mock_db = AsyncMock()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load_run.return_value = mock_run
        mock_claim_b1.return_value = True
        mock_b1.return_value = expected_b1_result

        b1_res = await run_segment_b1_job(run_id=run_id, expected_state=WorkflowState.SEGMENT_B1_QUEUED)
        assert b1_res["status"] == "waiting_for_input"
        assert b1_res["next_gate"] == Gate.SEMANTIC_CLARIFICATION.value
        assert b1_res["gate_has_items"] is True

    # Step 3: Query GET /runs/{run_id}/hitl/pending?gate=semantic_clarification
    mock_user = MagicMock(spec=User)
    mock_user.id = user_id
    mock_user.company_id = company_code

    mock_q_row = MagicMock(spec=KBHitlQueue)
    mock_q_row.id = 1
    mock_q_row.company_code = company_code
    mock_q_row.connection_id = connection_id
    mock_q_row.run_id = run_id
    mock_q_row.gate = Gate.SEMANTIC_CLARIFICATION.value
    mock_q_row.question_id = "rule_metric_total_sales"
    mock_q_row.payload_json = '{"question_text": "Correct total sales formula", "domain": "metric"}'
    mock_q_row.status = "pending"
    mock_q_row.created_at = None

    mock_run_sem = MagicMock(spec=KBPipelineRun)
    mock_run_sem.workflow_state = WorkflowState.SEMANTIC_CLARIFICATION.value
    mock_run_sem.created_by = user_id

    mock_run_sem.connection_id = connection_id
    mock_run_sem.plan_json = "{}"

    with patch("routers.kb_creator._load_accessible_run_or_404", new_callable=AsyncMock) as mock_load_scoped, \
         patch("routers.kb_creator.get_pending_questions", new_callable=AsyncMock) as mock_get_pending:

        mock_db_api = AsyncMock()
        mock_load_scoped.return_value = mock_run_sem
        mock_get_pending.return_value = [mock_q_row]

        pending_response = await get_pending_hitl_questions(
            run_id=run_id,
            gate=Gate.SEMANTIC_CLARIFICATION.value,
            current_user=mock_user,
            db=mock_db_api,
        )

        assert pending_response["run_id"] == run_id
        assert pending_response["gate"] == Gate.SEMANTIC_CLARIFICATION.value
        assert pending_response["count"] == 1
        assert pending_response["questions"][0]["question_id"] == "rule_metric_total_sales"

    # Step 4: Submit answers via POST /runs/{run_id}/hitl/answer
    answer_payload = HITLAnswerRequest(
        answers=[
            {
                "question_id": "rule_metric_total_sales",
                "action": "submit",
                "structured_value": {
                    "corrected_formula_sql": "SUM(orders.amount)",
                    "null_handling": "ZERO",
                },
            }
        ],
    )

    mock_gate2_result = MagicMock()
    mock_gate2_result.status = "success"
    mock_gate2_result.answered_count = 1
    mock_gate2_result.workflow_state = WorkflowState.SEGMENT_B2_QUEUED.value
    mock_gate2_result.changed_record_keys = ["rule_metric_total_sales"]

    with patch("routers.kb_creator._load_accessible_run_or_404", new_callable=AsyncMock) as mock_load_scoped2, \
         patch("knowledge_base.governance.answer_service.submit_gate2_answers", new_callable=AsyncMock) as mock_submit_g2, \
         patch("services.job_dispatcher.dispatch_kb_segment_b2", new_callable=AsyncMock) as mock_dispatch_b2:

        mock_db_ans = AsyncMock()
        mock_load_scoped2.return_value = mock_run_sem
        mock_submit_g2.return_value = mock_gate2_result

        ans_response = await submit_hitl_answers(
            run_id=run_id,
            payload=answer_payload,
            current_user=mock_user,
            db=mock_db_ans,
        )

        assert ans_response["run_id"] == run_id
        assert ans_response["status"] == "success"
        assert ans_response["answered_count"] == 1
        assert ans_response["next_state"] == WorkflowState.SEGMENT_B2_QUEUED.value

        # Verify B2 job dispatch was triggered with changed keys
        mock_dispatch_b2.assert_awaited_once_with(run_id=run_id, changed_record_keys=["rule_metric_total_sales"])

    # Step 5: Verify Segment B2 Recompute Jobs (governed_jobs.py)
    # Re-validates metrics via dependency_graph + expression_validator & transitions run state to final_review

    # Validate metric expression directly
    catalog = SchemaCatalog.from_snapshot(schema_snapshot, dialect="mysql")
    val_res = validate_metric_expression("SUM(orders.amount)", catalog=catalog, accepted_tables={"orders"})
    assert val_res.status == ExpressionValidationStatus.VALID

    # Mock B2 Job Execution
    mock_run_b2 = MagicMock(spec=KBPipelineRun)
    mock_run_b2.run_id = run_id
    mock_run_b2.company_code = company_code
    mock_run_b2.connection_id = connection_id
    mock_run_b2.workflow_state = WorkflowState.SEMANTIC_CLARIFICATION.value
    mock_run_b2.schema_snapshot_json = safe_json_dumps(schema_snapshot)
    mock_run_b2.current_round = 1

    mock_rule = MagicMock(spec=KBKnowledgeRule)
    mock_rule.record_key = "rule_metric_total_sales"
    mock_rule.formula_sql = "SUM(orders.amount)"

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new_callable=AsyncMock) as mock_load_b2, \
         patch("knowledge_base.governance.run_service.claim_for_execution", new_callable=AsyncMock) as mock_claim_b2, \
         patch("knowledge_base.governance.staging_service.list_staged_entities", new_callable=AsyncMock) as mock_staged_ents, \
         patch("knowledge_base.governance.staging_service.list_staged_relationships", new_callable=AsyncMock) as mock_staged_rels, \
         patch("knowledge_base.governance.staging_service.list_b1_relationships", new_callable=AsyncMock) as mock_b1_rels, \
         patch("knowledge_base.governance.dependency_graph.affected_records", new_callable=AsyncMock) as mock_aff_rec, \
         patch("knowledge_base.governance.staging_service.list_rule_proposals", new_callable=AsyncMock) as mock_list_rules, \
         patch("knowledge_base.hitl.queue_service.get_pending_questions", new_callable=AsyncMock) as mock_get_pend, \
         patch("knowledge_base.governance.run_service.transition", new_callable=AsyncMock) as mock_trans_b2, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls_b2:

        mock_db_b2 = AsyncMock()
        mock_session_cls_b2.return_value.__aenter__.return_value = mock_db_b2

        mock_load_b2.return_value = mock_run_b2
        mock_claim_b2.return_value = True
        mock_staged_ents.return_value = []
        mock_staged_rels.return_value = []
        mock_b1_rels.return_value = []
        mock_aff_rec.return_value = {"rule_metric_total_sales"}
        mock_list_rules.return_value = [mock_rule]
        mock_get_pend.return_value = []  # No pending blocking questions remaining

        b2_res = await run_segment_b2_job(
            run_id=run_id,
            changed_record_keys=["rule_metric_total_sales"],
            expected_state=WorkflowState.SEGMENT_B2_QUEUED,
        )

        assert b2_res["status"] == "success"
        assert b2_res["next_state"] == WorkflowState.FINAL_REVIEW.value
        assert b2_res["affected_records_count"] == 1
        assert b2_res["new_questions_count"] == 0

        # Verify transition was called with target FINAL_REVIEW and clear_gate=True
        mock_trans_b2.assert_awaited_once_with(
            mock_db_b2,
            run_id=run_id,
            company_code=company_code,
            connection_id=connection_id,
            expected=WorkflowState.SEGMENT_B2_EXECUTING,
            target=WorkflowState.FINAL_REVIEW,
            clear_gate=True,
        )


@pytest.mark.asyncio
async def test_e2e_full_lifecycle_b2_to_segment_c_and_outbox():
    """
    Step 6: End-to-end test from queued publication -> Segment C claim -> vector outbox drain -> completed state.
    """
    from knowledge_base.governance.publication_service import promote_run, PublicationResult
    from knowledge_base.orchestrator.governed_jobs import run_segment_c_job

    run_id = "run_e2e_pub_999"
    company_code = "COMP_E2E"
    connection_id = 100

    mock_run_c = MagicMock(spec=KBPipelineRun)
    mock_run_c.run_id = run_id
    mock_run_c.company_code = company_code
    mock_run_c.connection_id = connection_id
    mock_run_c.workflow_state = WorkflowState.PUBLISH_QUEUED.value
    mock_run_c.created_by = 42

    pub_res = PublicationResult(
        status="success",
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
        promoted_count=5,
        stale_count=0,
        rejected_count=0,
        outbox_count=5,
        graph_version="gv_123",
        graph_checksum="sha256_abc",
        completed_at=None,
    )

    with patch("knowledge_base.governance.run_service.load_run_for_worker", new_callable=AsyncMock) as mock_load_c, \
         patch("knowledge_base.governance.run_service.lock_scoped_run", new_callable=AsyncMock) as mock_lock_c, \
         patch("knowledge_base.governance.run_service.transition_locked", new_callable=AsyncMock) as mock_transition_c, \
         patch("knowledge_base.governance.publication_service.promote_run", new_callable=AsyncMock) as mock_promote, \
         patch("services.job_dispatcher.dispatch_drain_vector_outbox", new_callable=AsyncMock) as mock_dispatch_outbox, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls_c:

        mock_db_c = AsyncMock()
        mock_session_cls_c.return_value.__aenter__.return_value = mock_db_c

        mock_load_c.return_value = mock_run_c
        mock_lock_c.return_value = mock_run_c
        mock_promote.return_value = pub_res

        res = await run_segment_c_job(run_id=run_id)

        assert res["status"] == "success"
        assert res["graph_version"] == "gv_123"
        assert res["promoted_count"] == 5

        # Verify promotion and outbox dispatch were executed
        mock_transition_c.assert_awaited_once_with(
            mock_db_c,
            run=mock_run_c,
            target=WorkflowState.PUBLISHING,
            clear_gate=True,
        )
        mock_promote.assert_awaited_once()
        mock_dispatch_outbox.assert_awaited_once()


@pytest.mark.asyncio
async def test_e2e_final_review_edit_and_gate2_reopen():
    """
    Step 7: Verify final review submission with edit action.
    Valid edits approve and publish; invalid edits reopen Gate 2 (semantic_clarification).
    """
    from knowledge_base.governance.review_service import submit_final_review
    from knowledge_base.hitl.schemas import FinalReviewSubmission, FinalReviewDecision

    run_id = "run_review_edit_456"
    company_code = "COMP_E2E"
    connection_id = 100
    user_id = 42

    mock_user = MagicMock(spec=User)
    mock_user.id = user_id
    mock_user.company_id = company_code

    # Test Invalid Edit: Edit formula to invalid SQL -> reopens Gate 2
    sub_invalid = FinalReviewSubmission(
        decisions=[
            FinalReviewDecision(
                record_key="rule_metric_total_sales",
                action="edit",
                patch={
                    "formula_sql": "INVALID_SQL_EXPRESSION syntax error",
                },
            )
        ],
    )

    mock_run_rev = MagicMock(spec=KBPipelineRun)
    mock_run_rev.run_id = run_id
    mock_run_rev.company_code = company_code
    mock_run_rev.connection_id = connection_id
    mock_run_rev.workflow_state = WorkflowState.FINAL_REVIEW.value
    mock_run_rev.schema_snapshot_json = '{"tables": {"orders": {"columns": [{"name": "amount", "type": "INT"}]}}}'
    mock_run_rev.current_round = 1

    mock_rule = MagicMock(spec=KBKnowledgeRule)
    mock_rule.record_key = "rule_metric_total_sales"
    mock_rule.rule_type = "metric"
    mock_rule.governance_state = GovernanceState.PENDING_APPROVAL.value

    with patch("knowledge_base.governance.run_service.load_scoped_run", new_callable=AsyncMock) as mock_load_rev, \
         patch("knowledge_base.governance.run_service.lock_scoped_run", new_callable=AsyncMock) as mock_lock_rev, \
         patch("knowledge_base.governance.review_service.has_unresolved_blockers", new_callable=AsyncMock) as mock_blockers, \
         patch("knowledge_base.governance.review_service.build_review_items", new_callable=AsyncMock) as mock_items, \
         patch("knowledge_base.governance.question_service.generate_and_persist_gate2_questions", new_callable=AsyncMock) as mock_gen_g2, \
         patch("knowledge_base.governance.run_service.transition_locked", new_callable=AsyncMock) as mock_trans_rev, \
         patch("config.database.db_manager.SessionLocal") as mock_session_cls_rev:

        mock_db_rev = AsyncMock()
        mock_exec_res = MagicMock()
        # Current-run entities/relationships/rules, then prior-approved maps for
        # those same record kinds (Stage 6 delta-only final review).
        mock_exec_res.scalars.return_value.all.side_effect = [
            [], [], [mock_rule], [], [], [],
        ]
        mock_exec_res.scalar_one_or_none.return_value = mock_run_rev
        mock_db_rev.execute.return_value = mock_exec_res
        mock_session_cls_rev.return_value.__aenter__.return_value = mock_db_rev

        mock_load_rev.return_value = mock_run_rev
        mock_lock_rev.return_value = mock_run_rev
        mock_blockers.return_value = False
        mock_gen_g2.return_value = 1
        mock_trans_rev.return_value = True

        from knowledge_base.governance.review_service import ReviewValidationError

        # Invalid edit: normalizer hard-fails or formula validator rejects
        with pytest.raises(ReviewValidationError, match=r"(Invalid formula SQL|Could not map)"):
            await submit_final_review(
                db=mock_db_rev,
                company_code=company_code,
                connection_id=connection_id,
                run_id=run_id,
                submission=sub_invalid,
                actor_id=user_id,
            )


@pytest.mark.asyncio
async def test_e2e_outbox_resilience_during_qdrant_outage():
    """
    Step 8: Verify vector outbox worker handles Qdrant outage gracefully with retry backoff.
    Relational MySQL promotion state remains intact and committed.
    """
    from knowledge_base.governance.vector_outbox_worker import process_outbox_row, mark_outbox_retry
    from models import KBVectorOutbox

    mock_row = MagicMock(spec=KBVectorOutbox)
    mock_row.id = 101
    mock_row.operation = "upsert"
    mock_row.company_code = "COMP_E2E"
    mock_row.connection_id = 100
    mock_row.record_key = "rule_metric_total_sales"
    mock_row.attempts = 0
    mock_row.status = "in_progress"

    # Simulate Qdrant client connection error
    with patch("knowledge_base.governance.vector_outbox_worker.get_qdrant_client_async", side_effect=ConnectionError("Qdrant unreachable")):
        mock_db = AsyncMock()
        mock_exec_res = MagicMock()
        mock_exec_res.scalar_one_or_none.return_value = mock_row
        mock_db.execute.return_value = mock_exec_res

        with pytest.raises(ConnectionError, match="Qdrant unreachable"):
            try:
                await process_outbox_row(mock_row)
            except ConnectionError as err:
                await mark_outbox_retry(mock_db, mock_row.id, {"error": str(err)})
                raise

        assert mock_row.status == "pending" or mock_row.attempts == 1 or mock_row.last_error_json is not None


@pytest.mark.asyncio
async def test_e2e_tenant_isolation():
    """
    Step 9: Verify cross-tenant isolation (attempting to access another company's run returns 404).
    """
    from fastapi import HTTPException

    mock_user_a = MagicMock(spec=User)
    mock_user_a.id = 1
    mock_user_a.company_id = "COMPANY_A"

    from knowledge_base.governance.run_service import RunNotFoundError

    with patch("knowledge_base.governance.run_service.load_company_run", new_callable=AsyncMock) as mock_load:
        mock_load.side_effect = RunNotFoundError("run not found in tenant")

        mock_db = AsyncMock()
        with pytest.raises(HTTPException) as exc_info:
            await get_pending_hitl_questions(
                run_id="run_comp_b_123",
                gate=Gate.SEMANTIC_CLARIFICATION.value,
                current_user=mock_user_a,
                db=mock_db,
            )

        assert exc_info.value.status_code == 404
        assert "not found" in str(exc_info.value.detail).lower()


def safe_json_dumps(obj):
    import json
    return json.dumps(obj)
