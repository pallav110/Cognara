"""Tests for supervisor/phase2_parallel.py — fixes #7, #8, #9."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

pytestmark = pytest.mark.asyncio


# ── Fix #7: feedback rule-to-schema validation ────────────────────────────────

class TestFeedbackValidation:
    from nlsql.supervisor.phase2_parallel import (
        _schema_identifier_set,
        _validate_feedback_against_schema,
    )

    def test_schema_identifier_set_extracts_table_and_columns(self):
        from nlsql.supervisor.phase2_parallel import _schema_identifier_set
        schema = {
            "orders": {
                "columns": [
                    {"column": "order_id"},
                    {"column": "order_amount"},
                ],
                "ddl": "", "derived_logic": [],
            }
        }
        idents = _schema_identifier_set(schema)
        assert "orders" in idents
        assert "order_id" in idents
        assert "order_amount" in idents

    def test_valid_rule_passes(self):
        from nlsql.supervisor.phase2_parallel import _validate_feedback_against_schema
        schema = {"orders": {"columns": [{"column": "order_amount"}], "ddl": "", "derived_logic": []}}
        feedback = [{"rule_text": "use order_amount for revenue", "is_valid": True}]
        annotated, conflicts = _validate_feedback_against_schema(feedback, schema)
        assert len(conflicts) == 0
        assert annotated[0]["is_valid"] is True

    def test_invalid_rule_flagged(self):
        from nlsql.supervisor.phase2_parallel import _validate_feedback_against_schema
        schema = {"orders": {"columns": [{"column": "order_amount"}], "ddl": "", "derived_logic": []}}
        feedback = [{"rule_text": "use nonexistent_column for revenue", "is_valid": True}]
        annotated, conflicts = _validate_feedback_against_schema(feedback, schema)
        assert len(conflicts) == 1
        assert annotated[0]["is_valid"] is False
        assert "nonexistent_column" in conflicts[0]

    def test_empty_schema_passes_all_rules(self):
        from nlsql.supervisor.phase2_parallel import _validate_feedback_against_schema
        feedback = [{"rule_text": "use ghost_col for revenue", "is_valid": True}]
        annotated, conflicts = _validate_feedback_against_schema(feedback, {})
        assert len(conflicts) == 0  # can't validate without schema → pass
        assert annotated[0]["is_valid"] is True

    def test_generic_words_not_flagged(self):
        # "use", "for", "the" etc. are not snake_case identifiers — must not trigger
        from nlsql.supervisor.phase2_parallel import _validate_feedback_against_schema
        schema = {"orders": {"columns": [{"column": "order_amount"}], "ddl": "", "derived_logic": []}}
        feedback = [{"rule_text": "always use SUM for revenue", "is_valid": True}]
        annotated, conflicts = _validate_feedback_against_schema(feedback, schema)
        assert len(conflicts) == 0

    def test_multiple_rules_mixed(self):
        from nlsql.supervisor.phase2_parallel import _validate_feedback_against_schema
        schema = {"orders": {"columns": [{"column": "order_amount"}], "ddl": "", "derived_logic": []}}
        feedback = [
            {"rule_text": "sum order_amount for revenue", "is_valid": True},  # valid
            {"rule_text": "use ghost_col not order_amount", "is_valid": True},  # invalid
        ]
        annotated, conflicts = _validate_feedback_against_schema(feedback, schema)
        assert len(conflicts) == 1
        assert annotated[0]["is_valid"] is True
        assert annotated[1]["is_valid"] is False


# ── Fix #9: gap_fill propagates into retrieval queries ───────────────────────

class TestGapFillPropagation:
    """Verify phase2_parallel passes investigation_plan + gap_fill to sub-agents."""

    async def test_gap_fill_in_schema_input(self):
        """Schema agent input must include gap_fill_instructions and investigation_plan."""
        captured_schema_input = {}
        captured_kb_input = {}

        async def fake_schema(inp):
            captured_schema_input.update(inp)
            return {"schema_agent_result": {}}

        async def fake_kb(inp):
            captured_kb_input.update(inp)
            return {"kb_agent_result": {"joins": [], "metrics": [], "constraints": [], "business_rules": [], "mandatory_filters": [], "kpis": []}}

        async def fake_feedback(inp):
            return {"feedback_agent_result": []}

        mock_schema_agent = MagicMock()
        mock_schema_agent.ainvoke = AsyncMock(side_effect=fake_schema)
        mock_kb_agent = MagicMock()
        mock_kb_agent.ainvoke = AsyncMock(side_effect=fake_kb)
        mock_feedback_agent = MagicMock()
        mock_feedback_agent.ainvoke = AsyncMock(side_effect=fake_feedback)

        with patch("nlsql.supervisor.phase2_parallel._get_schema_agent", return_value=mock_schema_agent), \
             patch("nlsql.supervisor.phase2_parallel._get_kb_agent", return_value=mock_kb_agent), \
             patch("nlsql.supervisor.phase2_parallel._get_feedback_agent", return_value=mock_feedback_agent), \
             patch("nlsql.supervisor.phase2_parallel.adispatch_custom_event", new=AsyncMock()):

            from nlsql.supervisor.phase2_parallel import phase2_parallel_node

            state = {
                "grounded_tables": ["orders"],
                "company_code": "co",
                "connection_id": "1",
                "structured_intent": {"metric": "revenue", "key_entities": ["orders"], "dimensions": []},
                "gap_fill_instructions": "need join path for customers",
                "investigation_plan": {"retrieval_targets": ["revenue metric"], "subcomponents": [], "join_strategy": "", "aggregation": "sum", "is_multi_step": False},
                "query": "total revenue",
                "merge_conflicts": [],
                "feedback_agent_result": [],
                "schema_agent_result": {},
            }

            await phase2_parallel_node(state)

        assert captured_schema_input["gap_fill_instructions"] == "need join path for customers"
        assert captured_schema_input["investigation_plan"]["retrieval_targets"] == ["revenue metric"]
        assert captured_kb_input["gap_fill_instructions"] == "need join path for customers"

    async def test_merge_conflicts_included_in_output(self):
        """Tables with no join path produce merge_conflicts that phase4 consumes."""
        async def fake_schema(inp):
            return {"schema_agent_result": {
                "orders": {"ddl": "", "columns": [], "derived_logic": []},
                "customers": {"ddl": "", "columns": [], "derived_logic": []},
            }}

        async def fake_kb(inp):
            return {"kb_agent_result": {"joins": [], "metrics": [], "constraints": [], "business_rules": [], "mandatory_filters": [], "kpis": []}}

        async def fake_feedback(inp):
            return {"feedback_agent_result": []}

        mock_s = MagicMock(); mock_s.ainvoke = AsyncMock(side_effect=fake_schema)
        mock_k = MagicMock(); mock_k.ainvoke = AsyncMock(side_effect=fake_kb)
        mock_f = MagicMock(); mock_f.ainvoke = AsyncMock(side_effect=fake_feedback)

        with patch("nlsql.supervisor.phase2_parallel._get_schema_agent", return_value=mock_s), \
             patch("nlsql.supervisor.phase2_parallel._get_kb_agent", return_value=mock_k), \
             patch("nlsql.supervisor.phase2_parallel._get_feedback_agent", return_value=mock_f), \
             patch("nlsql.supervisor.phase2_parallel.adispatch_custom_event", new=AsyncMock()):

            from nlsql.supervisor.phase2_parallel import phase2_parallel_node

            state = {
                "grounded_tables": ["orders", "customers"],
                "company_code": "co", "connection_id": "1",
                "structured_intent": {"metric": "x", "key_entities": [], "dimensions": []},
                "gap_fill_instructions": "", "investigation_plan": {},
                "query": "x", "merge_conflicts": [], "feedback_agent_result": [],
                "schema_agent_result": {},
            }

            result = await phase2_parallel_node(state)

        # 2 tables, 0 joins → conflict detected
        assert len(result["merge_conflicts"]) > 0
        assert any("join" in c.lower() for c in result["merge_conflicts"])
