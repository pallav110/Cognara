"""Tests for learning-intent capture in mini_explainer."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from nlsql.tests.conftest import make_base_state, make_llm_mock

pytestmark = pytest.mark.asyncio


def _learning_decision():
    decision = MagicMock()
    decision.intent = "learning"
    decision.follow_up_type = "new"
    decision.meta_route = ""
    decision.complexity = "simple"
    decision.needs_clarification = False
    decision.is_learning = True
    decision.extracted_rule = "When user asks about opportunities, query the proposals table"
    decision.learning_type = "table_mapping"
    return decision


async def _run_mini_explainer_learning(*, mock_db=None, is_admin: bool = False):
    from nlsql.nodes.mini_explainer import mini_explainer_node

    state = make_base_state(
        query="when I ask about opportunities, use the proposals table",
        company_code="acme",
        connection_id="42",
        user_id="7",
        db_session_id=99,
    )
    config = {"configurable": {"db": mock_db or MagicMock(), "is_admin": is_admin}}
    llm_text = (
        "Rule is now active for future queries."
        if is_admin
        else "Noted — opportunities map to proposals; pending admin review."
    )
    mock_llm = make_llm_mock(llm_text)
    capture = AsyncMock()

    with patch(
        "nlsql.nodes.mini_explainer.unified_router_classifier",
        new=AsyncMock(return_value=_learning_decision()),
    ), patch("nlsql.nodes.mini_explainer.get_llm_lite", return_value=mock_llm), patch(
        "nlsql.nodes.mini_explainer.adispatch_custom_event",
        new=AsyncMock(),
    ), patch(
        "nlsql.learning_intent_capture.capture_pending_learning_intent",
        new=capture,
    ):
        result = await mini_explainer_node(state, config=config)

    return result, capture


class TestMiniExplainerLearning:
    async def test_learning_branch_ends_with_final_response(self):
        result, capture = await _run_mini_explainer_learning()
        assert "opportunities map to proposals" in result["final_response"]
        assert result["response_mode"] == "meta"
        assert result["intent_classification"]["is_learning"] is True
        assert result["extracted_rule"]
        assert result["learning_type"] == "table_mapping"
        assert result["generated_sql"] == ""
        assert result["query_result"] == []
        capture.assert_awaited_once()

    async def test_learning_capture_receives_scope(self):
        mock_db = MagicMock()
        _, capture = await _run_mini_explainer_learning(mock_db=mock_db)
        kwargs = capture.await_args.kwargs
        assert kwargs["company_code"] == "acme"
        assert kwargs["connection_id"] == "42"
        assert kwargs["user_id"] == "7"
        assert kwargs["session_id"] == 99
        assert "opportunities" in kwargs["original_query"]
        assert kwargs["learning_type"] == "table_mapping"
        assert kwargs["is_admin"] is False

    async def test_admin_learning_passes_is_admin_and_live_fallback(self):
        result, capture = await _run_mini_explainer_learning(is_admin=True)

        assert capture.await_args.kwargs["is_admin"] is True
        assert "now active" in result["final_response"].lower()

    async def test_intent_learning_without_is_learning_flag(self):
        """intent=learning alone should still route to the learning branch."""
        from nlsql.nodes.mini_explainer import mini_explainer_node

        decision = _learning_decision()
        decision.is_learning = False

        state = make_base_state(query="remember that pipeline means proposals")
        capture = AsyncMock()

        mock_llm = make_llm_mock("Understood.")

        with patch(
            "nlsql.nodes.mini_explainer.unified_router_classifier",
            new=AsyncMock(return_value=decision),
        ), patch("nlsql.nodes.mini_explainer.get_llm_lite", return_value=mock_llm), patch(
            "nlsql.nodes.mini_explainer.adispatch_custom_event",
            new=AsyncMock(),
        ), patch(
            "nlsql.learning_intent_capture.capture_pending_learning_intent",
            new=capture,
        ):
            result = await mini_explainer_node(
                state,
                config={"configurable": {"db": MagicMock()}},
            )

        assert result["final_response"]
        capture.assert_awaited_once()
