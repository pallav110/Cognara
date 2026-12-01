"""Phase4 classified failure behavior (no generic-only dead-end)."""
from __future__ import annotations

import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

pytestmark = pytest.mark.asyncio


async def _run_phase4(state_kw: dict, llm_content=None, classified=None):
    from nlsql.supervisor.phase4_context_validator import phase4_context_validator_node

    state = {
        "replan_count": 0,
        "structured_intent": {"metric": "revenue", "complexity": "simple"},
        "schema_agent_result": {"orders": {"ddl": "CREATE TABLE orders...", "columns": [], "derived_logic": []}},
        "kb_agent_result": {"joins": [], "metrics": [], "constraints": [], "business_rules": [], "mandatory_filters": [], "kpis": []},
        "assembled_context": "context text",
        "merge_conflicts": [],
        "grounded_tables": ["orders"],
        "feedback_agent_result": [],
        "available_tables": ["orders", "order_payments", "customers"],
    }
    state.update(state_kw)

    mock_llm = AsyncMock()
    if llm_content:
        msg = MagicMock()
        msg.content = llm_content
        mock_llm.ainvoke.return_value = msg

    classified = classified or {
        "gap_class": "UNRESOLVED_GOVERNED_CONTEXT",
        "code": "UNRESOLVED_GOVERNED_CONTEXT",
        "blocking_reasons": [],
        "force_reground": False,
        "force_tables": [],
        "metric_options": [],
        "user_message": "Named missing evidence: no approved measure for spend.",
        "phase4_block_reason": "UNRESOLVED_GOVERNED_CONTEXT",
    }

    with patch("nlsql.supervisor.phase4_context_validator.get_llm_lite", return_value=mock_llm), \
         patch("nlsql.supervisor.phase4_context_validator.adispatch_custom_event", new=AsyncMock()), \
         patch("nlsql.supervisor.phase4_context_validator.request_clarification", new=AsyncMock(return_value="user answer")), \
         patch("nlsql.supervisor.phase4_context_validator.refresh_intent_after_clarification", new=AsyncMock(return_value={})), \
         patch("nlsql.intent_refresh.adispatch_custom_event", new=AsyncMock()), \
         patch(
             "nlsql.supervisor.phase4_failure.classify_phase4_failure_lite",
             new=AsyncMock(return_value=classified),
         ):
        return await phase4_context_validator_node(state)


class TestPhase4ClassifiedFailures:
    async def test_max_replan_block_uses_classified_message(self):
        result = await _run_phase4({
            "replan_count": 2,
            "join_planning_failed": True,
            "grounded_tables": ["orders", "customers"],
        })
        assert result["context_decision"] == "blocked"
        assert result.get("phase4_block_reason")
        assert result.get("validation_errors")

    async def test_force_reground_when_user_named_tables(self):
        classified = {
            "gap_class": "REGROUND_TABLES",
            "code": "REGROUND_TABLES",
            "blocking_reasons": [],
            "force_reground": True,
            "force_tables": ["order_payments"],
            "metric_options": [],
            "user_message": "Expanding to order_payments",
            "phase4_block_reason": "REGROUND_TABLES",
        }
        result = await _run_phase4({
            "replan_count": 2,
            "context_gaps": ["order_payments absent from p2_grounded"],
            "planner_clarification_notes": [
                "Questions asked: which tables?\nUser answered: use order_payments"
            ],
            "grounded_tables": ["customers"],
        }, classified=classified)
        assert result["context_decision"] == "replan"
        assert result["force_grounding_tables"] == ["order_payments"]
        assert result.get("force_reground_attempted") is True

    async def test_olist_style_ask_not_generic_only(self):
        classified = {
            "gap_class": "MISSING_METRIC",
            "code": "MISSING_METRIC",
            "blocking_reasons": [],
            "force_reground": False,
            "force_tables": [],
            "metric_options": ["total_payment_value", "avg_payment_value"],
            "user_message": "Which measure? Options: total_payment_value",
            "phase4_block_reason": "MISSING_METRIC",
        }
        result = await _run_phase4({
            "replan_count": 1,
            "join_planning_failed": True,
            "context_gaps": ["no metric for spend"],
            "query": "which customers spent more than 1000",
            "grounded_tables": ["customers"],
        }, classified=classified)
        # Metric gap asks a clear clarification instead of dead-end block
        assert result["context_decision"] == "replan_planner"
        assert result.get("session_metric_binding")
        assert result.get("phase4_block_reason") == "MISSING_METRIC"
