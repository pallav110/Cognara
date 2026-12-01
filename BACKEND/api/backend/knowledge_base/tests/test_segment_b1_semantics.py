"""
Unit and integration tests for Segment B1 Orchestration & Semantics (run_segment_b1).

Run with: pytest backend/knowledge_base/tests/test_segment_b1_semantics.py -v
"""

import operator
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from knowledge_base.governance.constants import WorkflowState, GovernanceState, Gate, ApprovalStatus
from knowledge_base.governance.utils import generate_rule_key
from knowledge_base.hitl.schemas import SegmentResult
from knowledge_base.orchestrator.segments import run_segment_b1
from models import KBPipelineRun, KBKnowledgeRule, KBKnowledgeRelationship, KBKnowledgeEntity


def _db():
    db = AsyncMock()
    db.add = MagicMock()
    nested = AsyncMock()
    nested.__aenter__ = AsyncMock(return_value=None)
    nested.__aexit__ = AsyncMock(return_value=None)
    db.begin_nested = MagicMock(return_value=nested)
    return db


@pytest.mark.asyncio
async def test_b1_context_loader_no_qdrant_calls():
    """Verify B1 context loader fetches relationships, claims, and safe column profiles with zero Qdrant calls."""
    mock_run = MagicMock(spec=KBPipelineRun)
    mock_run.run_id = "run_b1_test"
    mock_run.company_code = "TEST_COMP"
    mock_run.connection_id = 100
    mock_run.workflow_state = WorkflowState.SEGMENT_B1_RUNNING.value
    mock_run.schema_snapshot_json = '{"tables": {"orders": {"columns": [{"name": "id", "type": "INT"}]}}}'
    mock_run.current_round = 0

    mock_rel = MagicMock(spec=KBKnowledgeRelationship)
    mock_rel.left_table = "orders"
    mock_rel.left_column = "customer_id"
    mock_rel.right_table = "customers"
    mock_rel.right_column = "id"
    mock_rel.evidence_json = None
    mock_rel.join_sql = "orders.customer_id = customers.id"

    mock_profile = {
        "column": "orders.status",
        "categorical_values": ["PENDING", "COMPLETED", "CANCELLED"],
    }

    mock_pipeline_b1 = AsyncMock()
    mock_pipeline_b1.ainvoke.return_value = {
        "metrics": [],
        "kpis": [],
        "businessrules": [],
        "constraints": [],
        "derivedlogic": [],
        "rolemappings": [],
        "flows": [],
        "conflict_groups": [],
    }

    with patch("config.database.db_manager.SessionLocal") as mock_session_cls, \
         patch("knowledge_base.governance.run_service.load_scoped_run", new_callable=AsyncMock) as mock_load_run, \
         patch("knowledge_base.governance.staging_service.list_b1_relationships", new_callable=AsyncMock) as mock_list_rel, \
         patch("knowledge_base.governance.claim_service.list_run_claims", new_callable=AsyncMock) as mock_list_claims, \
         patch("knowledge_base.governance.staging_service.list_safe_profiles", new_callable=AsyncMock) as mock_list_profiles, \
         patch("knowledge_base.orchestrator.langgraph_pipeline.build_segment_b1_pipeline") as mock_build_pipeline, \
         patch("knowledge_base.governance.question_service.generate_and_persist_gate2_questions", new_callable=AsyncMock) as mock_gen_q, \
         patch("knowledge_base.governance.run_service.transition", new_callable=AsyncMock) as mock_transition, \
         patch("qdrant_client.QdrantClient") as mock_qdrant_client:

        mock_db = _db()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load_run.return_value = mock_run
        mock_list_rel.return_value = [mock_rel]
        mock_list_claims.return_value = []
        mock_list_profiles.return_value = [mock_profile]
        mock_build_pipeline.return_value = mock_pipeline_b1
        mock_gen_q.return_value = 0
        mock_transition.return_value = True

        # Mock DB execute for artifact query
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        res = await run_segment_b1(
            run_id="run_b1_test",
            company_code="TEST_COMP",
            connection_id=100,
            user_id=1,
            ddl="CREATE TABLE orders (id INT);",
        )

        assert res.status == "completed"
        assert res.gate_has_items is False

        # Verify context loaders were called with scoped parameters
        mock_list_rel.assert_awaited_once_with(mock_db, company_code="TEST_COMP", connection_id=100, run_id="run_b1_test")
        mock_list_claims.assert_awaited_once()
        mock_list_profiles.assert_awaited_once_with(mock_db, company_code="TEST_COMP", connection_id=100, run_id="run_b1_test")

        # Verify zero calls to Qdrant vector store
        assert mock_qdrant_client.call_count == 0


@pytest.mark.asyncio
async def test_rule_proposal_creation_and_record_key_generation():
    """Verify B1 stages rule proposals with correct record_key generation for metric and business rules."""
    mock_run = MagicMock(spec=KBPipelineRun)
    mock_run.run_id = "run_b1_key_test"
    mock_run.company_code = "TEST_COMP"
    mock_run.connection_id = 100
    mock_run.workflow_state = WorkflowState.SEGMENT_B1_RUNNING.value
    mock_run.schema_snapshot_json = '{"tables": {"orders": {"columns": [{"name": "amount", "type": "DECIMAL"}]}}}'
    mock_run.current_round = 0

    mock_pipeline_b1 = AsyncMock()
    mock_pipeline_b1.ainvoke.return_value = {
        "metrics": [{
            "metric_name": "Total Revenue",
            "target_table": "orders",
            "target_column": "amount",
            "formula": "SUM(orders.amount)",
        }],
        "kpis": [{
            "kpi_name": "Monthly Target",
            "target_table": "orders",
            "target_value": "100000",
        }],
        "businessrules": [{
            "rule_name": "Active Order Status",
            "target_table": "orders",
        }],
        "rolemappings": [{
            "role": "Customer Role",
            "table": "customers",
            "column": "id",
        }],
        "flows": [{
            "process_name": "Order Fulfillment Flow",
            "description": "Tracks an order from placement through delivery",
            "structureddata": {
                "flow_name": "Order Fulfillment Flow",
                "description": "Tracks an order from placement through delivery",
                "primary_table": "orders",
                "status_column": "orders.status",
            },
        }],
        "conflict_groups": [],
    }

    staged_record_keys = []
    staged_proposals = []

    async def mock_bulk_upsert_rules(db, *, proposals, **kwargs):
        staged_rules = []
        for proposal in proposals:
            staged_proposals.append(proposal)
            staged_record_keys.append(
                (
                    proposal["record_key"],
                    proposal["rule_type"],
                    proposal["rule_name"],
                )
            )
            rule = MagicMock(spec=KBKnowledgeRule)
            rule.record_key = proposal["record_key"]
            rule.rule_type = proposal["rule_type"]
            rule.rule_name = proposal["rule_name"]
            staged_rules.append(rule)
        return staged_rules

    with patch("config.database.db_manager.SessionLocal") as mock_session_cls, \
         patch("knowledge_base.governance.run_service.load_scoped_run", new_callable=AsyncMock) as mock_load_run, \
         patch("knowledge_base.governance.staging_service.list_b1_relationships", new_callable=AsyncMock) as mock_list_rel, \
         patch("knowledge_base.governance.claim_service.list_run_claims", new_callable=AsyncMock) as mock_list_claims, \
         patch("knowledge_base.governance.staging_service.list_safe_profiles", new_callable=AsyncMock) as mock_list_profiles, \
         patch("knowledge_base.orchestrator.langgraph_pipeline.build_segment_b1_pipeline") as mock_build_pipeline, \
         patch("knowledge_base.governance.staging_service.bulk_upsert_rule_proposals", side_effect=mock_bulk_upsert_rules), \
         patch("knowledge_base.governance.question_service.generate_and_persist_gate2_questions", new_callable=AsyncMock) as mock_gen_q, \
         patch("knowledge_base.governance.run_service.transition", new_callable=AsyncMock) as mock_transition:

        mock_db = _db()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load_run.return_value = mock_run
        mock_list_rel.return_value = []
        mock_list_claims.return_value = []
        mock_list_profiles.return_value = []
        mock_build_pipeline.return_value = mock_pipeline_b1
        mock_gen_q.return_value = 0
        mock_transition.return_value = True

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        res = await run_segment_b1(
            run_id="run_b1_key_test",
            company_code="TEST_COMP",
            connection_id=100,
            user_id=1,
        )

        assert res.status == "completed"

        # Verify key formats match generate_rule_key expectations
        expected_metric_key = generate_rule_key("metric", "Total Revenue", target_table="orders", target_column="amount")
        expected_kpi_key = generate_rule_key("kpi_target", "Monthly Target", target_table="orders")
        expected_br_key = generate_rule_key("business_rule", "Active Order Status", target_table="orders")
        expected_role_key = generate_rule_key(
            "role_semantics", "Customer Role", target_table="customers", target_column="id"
        )
        expected_flow_key = generate_rule_key(
            "flow_state", "Order Fulfillment Flow", target_table="orders", target_column="status"
        )

        keys_only = [k[0] for k in staged_record_keys]
        assert expected_metric_key in keys_only
        assert expected_kpi_key in keys_only
        assert expected_br_key in keys_only
        assert expected_role_key in keys_only
        assert expected_flow_key in keys_only

        flow_proposal = next(p for p in staged_proposals if p["rule_type"] == "flow_state")
        assert flow_proposal["description"] == "Tracks an order from placement through delivery"
        assert flow_proposal["target_table"] == "orders"
        assert flow_proposal["target_column"] == "orders.status"


@pytest.mark.asyncio
async def test_b1_transition_to_semantic_clarification_on_blocking_questions():
    """Verify B1 transitions to SEMANTIC_CLARIFICATION state when Gate 2 questions exist (q_count > 0)."""
    mock_run = MagicMock(spec=KBPipelineRun)
    mock_run.run_id = "run_b1_clarification"
    mock_run.company_code = "TEST_COMP"
    mock_run.connection_id = 100
    mock_run.workflow_state = WorkflowState.SEGMENT_B1_RUNNING.value
    mock_run.schema_snapshot_json = '{"tables": {"orders": {"columns": [{"name": "amount", "type": "DECIMAL"}]}}}'
    mock_run.current_round = 0

    mock_pipeline_b1 = AsyncMock()
    mock_pipeline_b1.ainvoke.return_value = {
        "metrics": [{
            "metric_name": "Invalid Metric",
            "formula": "SUM(orders.nonexistent_column)",
        }],
        "conflict_groups": [],
    }

    with patch("config.database.db_manager.SessionLocal") as mock_session_cls, \
         patch("knowledge_base.governance.run_service.load_scoped_run", new_callable=AsyncMock) as mock_load_run, \
         patch("knowledge_base.governance.staging_service.list_b1_relationships", new_callable=AsyncMock) as mock_list_rel, \
         patch("knowledge_base.governance.claim_service.list_run_claims", new_callable=AsyncMock) as mock_list_claims, \
         patch("knowledge_base.governance.staging_service.list_safe_profiles", new_callable=AsyncMock) as mock_list_profiles, \
         patch("knowledge_base.orchestrator.langgraph_pipeline.build_segment_b1_pipeline") as mock_build_pipeline, \
         patch("knowledge_base.governance.staging_service.bulk_upsert_rule_proposals", new_callable=AsyncMock) as mock_bulk_upsert, \
         patch("knowledge_base.governance.question_service.generate_and_persist_gate2_questions", new_callable=AsyncMock) as mock_gen_q, \
         patch("knowledge_base.governance.run_service.transition", new_callable=AsyncMock) as mock_transition:

        mock_db = _db()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load_run.return_value = mock_run
        mock_list_rel.return_value = []
        mock_list_claims.return_value = []
        mock_list_profiles.return_value = []
        mock_build_pipeline.return_value = mock_pipeline_b1
        mock_bulk_upsert.return_value = []
        mock_gen_q.return_value = 1  # 1 question generated
        mock_transition.return_value = True

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        res = await run_segment_b1(
            run_id="run_b1_clarification",
            company_code="TEST_COMP",
            connection_id=100,
            user_id=1,
        )

        assert res.status == "waiting_for_input"
        assert res.next_gate == Gate.SEMANTIC_CLARIFICATION.value
        assert res.gate_has_items is True

        mock_transition.assert_awaited_once_with(
            mock_db,
            run_id="run_b1_clarification",
            company_code="TEST_COMP",
            connection_id=100,
            expected=WorkflowState.SEGMENT_B1_RUNNING.value,
            target=WorkflowState.SEMANTIC_CLARIFICATION,
            current_gate=Gate.SEMANTIC_CLARIFICATION.value,
            current_round=1,
            clear_gate=False,
        )


@pytest.mark.asyncio
async def test_b1_transition_to_final_review_when_zero_questions():
    """Verify B1 transitions to FINAL_REVIEW state when zero Gate 2 questions exist (q_count == 0)."""
    mock_run = MagicMock(spec=KBPipelineRun)
    mock_run.run_id = "run_b1_final"
    mock_run.company_code = "TEST_COMP"
    mock_run.connection_id = 100
    mock_run.workflow_state = WorkflowState.SEGMENT_B1_RUNNING.value
    mock_run.schema_snapshot_json = '{"tables": {"orders": {"columns": [{"name": "amount", "type": "DECIMAL"}]}}}'
    mock_run.current_round = 0

    mock_pipeline_b1 = AsyncMock()
    mock_pipeline_b1.ainvoke.return_value = {
        "metrics": [{
            "metric_name": "Valid Sales",
            "target_table": "orders",
            "target_column": "amount",
            "formula": "SUM(orders.amount)",
        }],
        "conflict_groups": [],
    }

    with patch("config.database.db_manager.SessionLocal") as mock_session_cls, \
         patch("knowledge_base.governance.run_service.load_scoped_run", new_callable=AsyncMock) as mock_load_run, \
         patch("knowledge_base.governance.staging_service.list_b1_relationships", new_callable=AsyncMock) as mock_list_rel, \
         patch("knowledge_base.governance.claim_service.list_run_claims", new_callable=AsyncMock) as mock_list_claims, \
         patch("knowledge_base.governance.staging_service.list_safe_profiles", new_callable=AsyncMock) as mock_list_profiles, \
         patch("knowledge_base.orchestrator.langgraph_pipeline.build_segment_b1_pipeline") as mock_build_pipeline, \
         patch("knowledge_base.governance.staging_service.bulk_upsert_rule_proposals", new_callable=AsyncMock) as mock_bulk_upsert, \
         patch("knowledge_base.governance.question_service.generate_and_persist_gate2_questions", new_callable=AsyncMock) as mock_gen_q, \
         patch("knowledge_base.governance.run_service.transition", new_callable=AsyncMock) as mock_transition:

        mock_db = _db()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load_run.return_value = mock_run
        mock_list_rel.return_value = []
        mock_list_claims.return_value = []
        mock_list_profiles.return_value = []
        mock_build_pipeline.return_value = mock_pipeline_b1
        mock_bulk_upsert.return_value = []
        mock_gen_q.return_value = 0  # 0 questions generated
        mock_transition.return_value = True

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        res = await run_segment_b1(
            run_id="run_b1_final",
            company_code="TEST_COMP",
            connection_id=100,
            user_id=1,
        )

        assert res.status == "completed"
        assert res.next_gate is None
        assert res.gate_has_items is False

        mock_transition.assert_awaited_once_with(
            mock_db,
            run_id="run_b1_final",
            company_code="TEST_COMP",
            connection_id=100,
            expected=WorkflowState.SEGMENT_B1_RUNNING.value,
            target=WorkflowState.FINAL_REVIEW,
            current_gate=None,
            current_round=0,
            clear_gate=True,
        )


@pytest.mark.asyncio
async def test_b1_kpi_proposals_preserved_and_staged():
    """Task 8: Verify KPI proposals are preserved across pipeline execution and staged into rule proposals."""
    from knowledge_base.orchestrator.langgraph_pipeline import PipelineState
    import typing

    # 1. Verify PipelineState has Annotated[..., operator.add] for kpis
    type_hints = typing.get_type_hints(PipelineState, include_extras=True)
    assert "kpis" in type_hints
    kpis_hint = type_hints["kpis"]
    # Check that metadata contains operator.add
    assert hasattr(kpis_hint, "__metadata__") and any(m == operator.add for m in kpis_hint.__metadata__ if hasattr(operator, "add"))

    mock_run = MagicMock(spec=KBPipelineRun)
    mock_run.run_id = "run_b1_kpi"
    mock_run.company_code = "TEST_COMP"
    mock_run.connection_id = 100
    mock_run.workflow_state = WorkflowState.SEGMENT_B1_RUNNING.value
    mock_run.schema_snapshot_json = '{"tables": {"orders": {"columns": [{"name": "total_price", "type": "DECIMAL"}]}}}'
    mock_run.current_round = 0

    mock_pipeline_b1 = AsyncMock()
    mock_pipeline_b1.ainvoke.return_value = {
        "metrics": [],
        "kpis": [{
            "kpi_name": "Quarterly Revenue Target",
            "target_table": "orders",
            "target_column": "total_price",
            "target_value": "1000000",
            "formula_sql": "SUM(orders.total_price) >= 1000000",
        }],
        "businessrules": [],
        "constraints": [],
        "derivedlogic": [],
        "rolemappings": [],
        "flows": [],
        "conflict_groups": [],
    }

    with patch("config.database.db_manager.SessionLocal") as mock_session_cls, \
         patch("knowledge_base.governance.run_service.load_scoped_run", new_callable=AsyncMock) as mock_load_run, \
         patch("knowledge_base.governance.staging_service.list_b1_relationships", new_callable=AsyncMock) as mock_list_rel, \
         patch("knowledge_base.governance.claim_service.list_run_claims", new_callable=AsyncMock) as mock_list_claims, \
         patch("knowledge_base.governance.staging_service.list_safe_profiles", new_callable=AsyncMock) as mock_list_profiles, \
         patch("knowledge_base.orchestrator.langgraph_pipeline.build_segment_b1_pipeline") as mock_build_pipeline, \
         patch("knowledge_base.governance.staging_service.bulk_upsert_rule_proposals", new_callable=AsyncMock) as mock_bulk_upsert, \
         patch("knowledge_base.governance.question_service.generate_and_persist_gate2_questions", new_callable=AsyncMock) as mock_gen_q, \
         patch("knowledge_base.governance.run_service.transition", new_callable=AsyncMock) as mock_transition:

        mock_db = _db()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load_run.return_value = mock_run
        mock_list_rel.return_value = []
        mock_list_claims.return_value = []
        mock_list_profiles.return_value = []
        mock_build_pipeline.return_value = mock_pipeline_b1
        mock_bulk_upsert.return_value = []
        mock_gen_q.return_value = 0
        mock_transition.return_value = True

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        res = await run_segment_b1(
            run_id="run_b1_kpi",
            company_code="TEST_COMP",
            connection_id=100,
            user_id=1,
        )

        assert res.status == "completed"
        mock_bulk_upsert.assert_awaited_once()
        kpi_proposals = [
            proposal
            for proposal in mock_bulk_upsert.await_args.kwargs["proposals"]
            if proposal.get("rule_type") == "kpi_target"
        ]
        assert len(kpi_proposals) == 1
        assert kpi_proposals[0]["rule_name"] == "Quarterly Revenue Target"


@pytest.mark.asyncio
async def test_b1_same_named_flows_and_roles_do_not_collapse():
    """Same role/flow names on different tables must produce distinct record_keys."""
    mock_run = MagicMock(spec=KBPipelineRun)
    mock_run.run_id = "run_b1_key_collision"
    mock_run.company_code = "TEST_COMP"
    mock_run.connection_id = 100
    mock_run.workflow_state = WorkflowState.SEGMENT_B1_RUNNING.value
    mock_run.schema_snapshot_json = '{"tables": {"orders": {"columns": []}}}'
    mock_run.current_round = 0

    mock_pipeline_b1 = AsyncMock()
    mock_pipeline_b1.ainvoke.return_value = {
        "rolemappings": [
            {"role_name": "reviewer", "table": "customer_reviews", "column": "customer_id"},
            {"role_name": "reviewer", "table": "order_reviews", "column": "review_id"},
        ],
        "flows": [
            {
                "structureddata": {
                    "flow_name": "Order lifecycle",
                    "primary_table": "orders",
                    "status_column": "orders.order_status",
                }
            },
            {
                "structureddata": {
                    "flow_name": "Order lifecycle",
                    "primary_table": "order_payments",
                }
            },
        ],
        "conflict_groups": [],
    }

    captured = []

    async def mock_bulk_upsert_rules(db, *, proposals, **kwargs):
        captured.extend(proposals)
        rules = []
        for proposal in proposals:
            rule = MagicMock(spec=KBKnowledgeRule)
            rule.record_key = proposal["record_key"]
            rules.append(rule)
        return rules

    with patch("config.database.db_manager.SessionLocal") as mock_session_cls, \
         patch("knowledge_base.governance.run_service.load_scoped_run", new_callable=AsyncMock) as mock_load_run, \
         patch("knowledge_base.governance.staging_service.list_b1_relationships", new_callable=AsyncMock) as mock_list_rel, \
         patch("knowledge_base.governance.claim_service.list_run_claims", new_callable=AsyncMock) as mock_list_claims, \
         patch("knowledge_base.governance.staging_service.list_safe_profiles", new_callable=AsyncMock) as mock_list_profiles, \
         patch("knowledge_base.orchestrator.langgraph_pipeline.build_segment_b1_pipeline") as mock_build_pipeline, \
         patch("knowledge_base.governance.staging_service.bulk_upsert_rule_proposals", side_effect=mock_bulk_upsert_rules), \
         patch("knowledge_base.governance.question_service.generate_and_persist_gate2_questions", new_callable=AsyncMock) as mock_gen_q, \
         patch("knowledge_base.governance.run_service.transition", new_callable=AsyncMock) as mock_transition:

        mock_db = _db()
        mock_session_cls.return_value.__aenter__.return_value = mock_db
        mock_load_run.return_value = mock_run
        mock_list_rel.return_value = []
        mock_list_claims.return_value = []
        mock_list_profiles.return_value = []
        mock_build_pipeline.return_value = mock_pipeline_b1
        mock_gen_q.return_value = 0
        mock_transition.return_value = True

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        res = await run_segment_b1(
            run_id="run_b1_key_collision",
            company_code="TEST_COMP",
            connection_id=100,
            user_id=1,
        )

    assert res.status == "completed"
    role_keys = [p["record_key"] for p in captured if p["rule_type"] == "role_semantics"]
    flow_keys = [p["record_key"] for p in captured if p["rule_type"] == "flow_state"]
    assert len(role_keys) == 2
    assert len(set(role_keys)) == 2
    assert len(flow_keys) == 2
    assert len(set(flow_keys)) == 2
    assert generate_rule_key("role_semantics", "reviewer", target_table="customer_reviews", target_column="customer_id") in role_keys
    assert generate_rule_key("role_semantics", "reviewer", target_table="order_reviews", target_column="review_id") in role_keys
    assert generate_rule_key("flow_state", "Order lifecycle", target_table="orders", target_column="order_status") in flow_keys
    assert generate_rule_key("flow_state", "Order lifecycle", target_table="order_payments") in flow_keys
