"""Tests for nlsql feedback regeneration flow and nodes."""
import pytest
from unittest.mock import patch, MagicMock, AsyncMock

from nlsql.state import NLSQLState



class TestFeedbackRegenRouting:
    """Verify routing logic for feedback regeneration paths."""

    def test_outer_graph_routes_after_supervisor(self):
        """If feedback_context is present, route to sql_n_best_generator, else validator."""
        from nlsql.graph import _route_after_supervisor

        state_with_fb = {"feedback_context": {"rule_text": "use budget table"}}
        state_without_fb = {"grounded_tables": ["orders"]}

        assert _route_after_supervisor(state_with_fb) == "sql_n_best_generator"
        with patch("nlsql.fallback.trigger.schema_explorer_mode", return_value="off"):
            assert _route_after_supervisor(state_without_fb) == "validator"

    def test_supervisor_routes_after_phase3(self):
        """If feedback_context is present, exit supervisor early (END), else validator."""
        from nlsql.supervisor.graph import _route_after_phase3

        state_with_fb = {"feedback_context": {"rule_text": "use budget table"}}
        state_without_fb = {}

        assert _route_after_phase3(state_with_fb) == "__end__"
        assert _route_after_phase3(state_without_fb) == "phase4_context_validator"


class TestFeedbackRegenNodes:
    """Verify that feedback regeneration nodes exist in compiled graphs."""

    def test_nodes_present_in_outer_graph(self):
        from nlsql.graph import get_graph

        graph = get_graph()
        nodes = graph.nodes
        assert "sql_n_best_generator" in nodes
        assert "batch_executor" in nodes
        assert "batch_reflector" in nodes
        assert "batch_validator" in nodes
        assert "sql_ranker" in nodes


class TestFeedbackNodeModification:
    """Verify that the feedback node processes feedback_context and rules correctly."""

    @patch("nlsql.supervisor.feedback_node.transform_query_for_retrieval", new_callable=AsyncMock)
    @patch("nlsql.supervisor.feedback_node.fetch_feedback_context_traced", new_callable=AsyncMock)
    @patch("nlsql.supervisor.feedback_node.get_llm_lite")
    @patch("nlsql.supervisor.feedback_node.adispatch_custom_event", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_feedback_node_merges_rules_and_disables_early_exit(
        self, mock_adispatch, mock_get_llm, mock_fetch, mock_transform
    ):

        from nlsql.supervisor.feedback_node import feedback_node

        # Mock dependencies
        mock_transform.return_value = {"business_rule": "query"}
        mock_fetch.return_value = {
            "approved_sql": [],
            "correction_rules": [{"text": "existing rule", "score": 0.9}],
            "instructions": [],
        }
        mock_response = MagicMock()
        mock_response.content = '{"decision":"no_match","hints":{}}'
        mock_llm = MagicMock()
        mock_llm.ainvoke = AsyncMock(return_value=mock_response)
        mock_get_llm.return_value = mock_llm

        state: NLSQLState = {
            "query": "test query",
            "company_code": "test_company",
            "connection_id": "1",
            "feedback_context": {
                "rule_text": "active correction rule",
                "user_comment": "please fix this",
            }
        }

        # Run node
        update = await feedback_node(state)

        # Check results
        assert update["early_sql"] is None
        assert update["generated_sql"] == ""
        
        # Verify the active rule is present in feedback_rules list
        rules = update["feedback_rules"]
        rule_texts = [r["text"] for r in rules]
        assert "active correction rule" in rule_texts


_CUSTOMER_SPEND_SQL = (
    "SELECT c.customer_id, SUM(op.payment_value) AS total_spend "
    "FROM customers c "
    "INNER JOIN orders o ON c.customer_id = o.customer_id "
    "INNER JOIN order_payments op ON o.order_id = op.order_id "
    "GROUP BY c.customer_id ORDER BY total_spend DESC LIMIT 10"
)


class TestEarlySqlGovernance:
    def test_single_table_reset_never_self_approves_joins(self):
        from nlsql.supervisor.feedback_node import _early_sql_state_reset

        reset = _early_sql_state_reset("SELECT customer_id FROM customers LIMIT 10")
        assert reset["join_proofs"] == {"status": "not_needed", "proofs": []}
        assert reset["join_conditions"] == []
        assert reset["grounded_tables"] == ["customers"]
        assert reset["assembled_context"] is None

    @patch("services.schema_cache.get_cached_columns_for_connection", new_callable=AsyncMock)
    @patch("nlsql.supervisor.feedback_node.transform_query_for_retrieval", new_callable=AsyncMock)
    @patch("nlsql.supervisor.feedback_node.fetch_feedback_context_traced", new_callable=AsyncMock)
    @patch("nlsql.supervisor.feedback_node.get_llm_lite")
    @patch("nlsql.supervisor.feedback_node.adispatch_custom_event", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_multitable_exact_match_reenters_governed_grounding(
        self, mock_adispatch, mock_get_llm, mock_fetch, mock_transform, mock_cols
    ):
        import json
        from nlsql.supervisor.feedback_node import feedback_node

        mock_transform.return_value = {"business_rule": "top 10 customers by spend"}
        mock_cols.return_value = []
        mock_fetch.return_value = {
            "approved_sql": [{
                "approved_sql": _CUSTOMER_SPEND_SQL,
                "source_question": "top customers by spend",
                "score": 0.95,
            }],
            "correction_rules": [],
            "instructions": [],
        }
        mock_resp = MagicMock()
        mock_resp.content = json.dumps({
            "decision": "exact_match",
            "matched_sql": _CUSTOMER_SPEND_SQL,
            "modified_sql": None,
            "hints": {},
            "reasoning": "approved customer spend SQL",
        })
        mock_llm = MagicMock()
        mock_llm.ainvoke = AsyncMock(return_value=mock_resp)
        mock_get_llm.return_value = mock_llm

        update = await feedback_node({
            "query": "top 10 customers by spend",
            "company_code": "test_company",
            "connection_id": "1",
        })

        assert update["early_sql"] is None
        assert update["feedback_decision"] == "hints_only"
        assert {"customers", "orders", "order_payments"} <= set(update["hints"]["table_hints"])
