"""Tests for post_graph/reflector.py — fix #4 (result reflection)."""
import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

pytestmark = pytest.mark.asyncio


async def _run_reflector(state_kw: dict, llm_content=None):
    from nlsql.post_graph.reflector import reflector_node

    state = {
        "reflection_count": 0,
        "execution_error": None,
        "query_result": [],
        "rows_count": 0,
        "generated_sql": "SELECT order_amount FROM orders LIMIT 100",
        "structured_intent": {"metric": "revenue", "dimensions": []},
        "query": "total revenue",
    }
    state.update(state_kw)

    mock_llm = AsyncMock()
    if llm_content:
        msg = MagicMock(); msg.content = llm_content
        mock_llm.ainvoke.return_value = msg

    with patch("nlsql.post_graph.reflector.get_llm_lite", return_value=mock_llm), \
         patch("nlsql.post_graph.reflector.adispatch_custom_event", new=AsyncMock()):
        return await reflector_node(state)


class TestReflector:
    async def test_execution_error_triggers_retry(self):
        result = await _run_reflector({"execution_error": "Table 'orders' doesn't exist"})
        assert result["reflection_decision"] == "retry"
        assert result["reflection_count"] == 1
        assert any("execution" in e.lower() for e in result["validation_errors"])

    async def test_execution_error_cleared_after_retry(self):
        result = await _run_reflector({"execution_error": "DB error"})
        assert result.get("execution_error") is None  # cleared for clean re-run

    async def test_single_row_proceeds_without_llm(self):
        result = await _run_reflector({"rows_count": 1, "query_result": [{"total": 42}]})
        assert result["reflection_decision"] == "proceed"

    async def test_budget_exhausted_proceeds(self):
        result = await _run_reflector({"reflection_count": 2, "rows_count": 5})
        assert result["reflection_decision"] == "proceed"

    async def test_llm_retry_on_bad_result(self):
        llm_resp = json.dumps({"action": "retry", "reason": "wrong granularity", "fix_hint": "group by region not order"})
        result = await _run_reflector(
            {"rows_count": 10, "query_result": [{"x": 1}] * 10},
            llm_content=llm_resp,
        )
        assert result["reflection_decision"] == "retry"
        assert result["reflection_count"] == 1
        assert any("fix_hint" in str(e) or "wrong granularity" in str(e) or "group by region" in str(e) for e in result["validation_errors"])

    async def test_llm_proceed_on_good_result(self):
        llm_resp = json.dumps({"action": "proceed", "reason": "looks correct", "fix_hint": ""})
        result = await _run_reflector(
            {"rows_count": 5, "query_result": [{"region": "EMEA", "total": 100}] * 5},
            llm_content=llm_resp,
        )
        assert result["reflection_decision"] == "proceed"

    async def test_llm_failure_defaults_to_proceed(self):
        from nlsql.post_graph.reflector import reflector_node

        mock_llm = AsyncMock()
        mock_llm.ainvoke.side_effect = Exception("LLM offline")

        state = {"reflection_count": 0, "execution_error": None, "rows_count": 5,
                 "query_result": [{}] * 5, "generated_sql": "SELECT 1", "structured_intent": {}, "query": "test"}

        with patch("nlsql.post_graph.reflector.get_llm_lite", return_value=mock_llm), \
             patch("nlsql.post_graph.reflector.adispatch_custom_event", new=AsyncMock()):
            result = await reflector_node(state)

        assert result["reflection_decision"] == "proceed"

    async def test_zero_rows_empty_sql_proceeds(self):
        # Zero rows + no execution error → LLM decides (mocked as proceed)
        llm_resp = json.dumps({"action": "proceed", "reason": "no data is a valid answer", "fix_hint": ""})
        result = await _run_reflector({"rows_count": 0, "query_result": []}, llm_content=llm_resp)
        assert result["reflection_decision"] == "proceed"
