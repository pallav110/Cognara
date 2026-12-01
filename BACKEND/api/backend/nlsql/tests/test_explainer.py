"""Tests for post_graph/explainer.py join hard-fail fallback."""
import pytest
from unittest.mock import AsyncMock, patch

pytestmark = pytest.mark.asyncio


async def _run_explainer(state_kw: dict):
    from nlsql.post_graph.explainer import explainer_node
    from nlsql.tests.conftest import make_base_state

    state = make_base_state(**state_kw)
    with patch("nlsql.post_graph.explainer.adispatch_custom_event", new=AsyncMock()):
        return await explainer_node(state)


class TestExplainerJoinFallback:
    async def test_join_guardrail_blocked_skips_llm(self):
        with patch("nlsql.post_graph.explainer.get_llm") as mock_llm:
            res = await _run_explainer({
                "grounded_tables": ["orders", "customers"],
                "join_guardrail_blocked": True,
                "validation_errors": ["Unapproved join: orders ↔ invoices (not in approved join paths)"],
            })
        mock_llm.assert_not_called()
        assert "can't safely join" in res["final_response"].lower() or "can't safely combine" in res["final_response"].lower() or "cannot securely" in res["final_response"].lower()
        assert "orders" in res["final_response"]
        assert "customers" in res["final_response"]

    async def test_unapproved_join_errors_skips_llm(self):
        with patch("nlsql.post_graph.explainer.get_llm") as mock_llm:
            res = await _run_explainer({
                "grounded_tables": ["orders", "invoices"],
                "validation_errors": ["Unapproved join: orders ↔ invoices (not in approved join paths)"],
            })
        mock_llm.assert_not_called()
        assert "can't safely join" in res["final_response"].lower() or "can't safely combine" in res["final_response"].lower() or "cannot securely" in res["final_response"].lower()


class TestExplainerCaptions:
    async def test_table_layout_still_calls_llm_for_caption(self):
        from types import SimpleNamespace

        async def chunks(_messages):
            yield SimpleNamespace(
                content="Here's revenue by region. West leads at 120.<<PENDING_QUESTION: no>>"
            )

        llm = SimpleNamespace(astream=chunks)
        with patch("nlsql.post_graph.explainer.get_llm", return_value=llm):
            res = await _run_explainer({
                "query": "revenue by region",
                "query_result": [
                    {"region": "West", "revenue": 120},
                    {"region": "East", "revenue": 90},
                ],
                "rows_count": 2,
                "response_type": "table",
            })
        assert "west" in res["final_response"].lower()
        assert res["final_response"].strip()

    async def test_empty_llm_uses_fallback_caption(self):
        from types import SimpleNamespace

        async def chunks(_messages):
            if False:
                yield SimpleNamespace(content="")

        llm = SimpleNamespace(astream=chunks)
        with patch("nlsql.post_graph.explainer.get_llm", return_value=llm):
            res = await _run_explainer({
                "query": "top customers",
                "query_result": [
                    {"customer": "Acme", "sales": 10},
                    {"customer": "Beta", "sales": 8},
                ],
                "rows_count": 2,
                "response_type": "table",
            })
        assert "**2** rows" in res["final_response"]

    async def test_strips_markdown_table_from_caption(self):
        from types import SimpleNamespace

        async def chunks(_messages):
            yield SimpleNamespace(content=(
                "Here is the breakdown.\n"
                "| region | revenue |\n"
                "| --- | --- |\n"
                "| West | 120 |\n"
                "<<PENDING_QUESTION: no>>"
            ))

        llm = SimpleNamespace(astream=chunks)
        with patch("nlsql.post_graph.explainer.get_llm", return_value=llm):
            res = await _run_explainer({
                "query": "revenue by region",
                "query_result": [
                    {"region": "West", "revenue": 120},
                    {"region": "East", "revenue": 90},
                ],
                "rows_count": 2,
                "response_type": "table",
            })
        assert "|" not in res["final_response"]
        assert "Here is the breakdown." in res["final_response"]

    async def test_empty_rows_explains_why_without_llm(self):
        with patch("nlsql.post_graph.explainer.get_llm") as mock_llm:
            res = await _run_explainer({
                "query": "sales yesterday",
                "query_result": [],
                "rows_count": 0,
            })
        mock_llm.assert_not_called()
        text = res["final_response"].lower()
        assert "didn't find" in text or "couldn" in text
        assert "try" in text or "pick" in text or "nearby" in text
