"""Tests for nodes/meta_agent.py — fixes #12 + #16 (intent branches)."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

pytestmark = pytest.mark.asyncio


def _ic(**kw):
    base = {
        "intent": "conversational", "is_data_query": False, "is_meta": False,
        "is_conversational": True, "is_learning": False,
        "is_company_query": False, "is_platform_query": False,
        "meta_route": "", "follow_up_type": "new",
    }
    base.update(kw)
    return base


async def _run_meta(ic: dict, **state_kw):
    from nlsql.nodes.meta_agent import meta_agent_node

    state = {
        "query": "hello",
        "session_digest": None,
        "chat_history": [],
        "meta_route": ic.get("meta_route", ""),
        "response_style": "normal",
        "user_tone": "professional",
        "company_code": "co",
        "intent_classification": ic,
        "extracted_rule": "",
        "learning_type": "none",
    }
    state.update(state_kw)

    mock_llm = AsyncMock()
    msg = MagicMock(); msg.content = "test response"
    mock_llm.ainvoke.return_value = msg

    with patch("nlsql.nodes.meta_agent.get_llm_lite", return_value=mock_llm), \
         patch("nlsql.nodes.meta_agent.adispatch_custom_event", new=AsyncMock()):
        return await meta_agent_node(state)


class TestMetaAgentBranches:
    async def test_conversational_returns_response(self):
        result = await _run_meta(_ic(is_conversational=True))
        assert result["final_response"]
        assert result["response_mode"] == "meta"

    async def test_learning_branch_called(self):
        mock_llm = AsyncMock()
        msg = MagicMock(); msg.content = "Got it, I'll use order_amount for revenue."
        mock_llm.ainvoke.return_value = msg

        from nlsql.nodes.meta_agent import meta_agent_node
        state = {
            "query": "use order_amount when I say revenue",
            "session_digest": None, "chat_history": [],
            "meta_route": "", "response_style": "normal", "user_tone": "professional",
            "company_code": "co",
            "connection_id": "1",
            "user_id": "1",
            "db_session_id": 1,
            "intent_classification": _ic(is_learning=True, intent="learning"),
            "extracted_rule": "order_amount = revenue",
            "learning_type": "mapping",
        }
        capture = AsyncMock()

        with patch("nlsql.nodes.meta_agent.get_llm_lite", return_value=mock_llm), \
             patch("nlsql.nodes.meta_agent.adispatch_custom_event", new=AsyncMock()), \
             patch(
                 "nlsql.learning_intent_capture.capture_pending_learning_intent",
                 new=capture,
             ):
            result = await meta_agent_node(
                state,
                config={"configurable": {"db": MagicMock()}},
            )

        assert result["final_response"]
        assert result["extracted_rule"] == "order_amount = revenue"
        assert result["learning_type"] == "mapping"
        capture.assert_awaited_once()
        # LLM must have been called with the learning system prompt
        call_args = mock_llm.ainvoke.call_args[0][0]
        assert any("rule" in str(m).lower() or "taught" in str(m).lower() for m in call_args)

    async def test_platform_branch_uses_platform_prompt(self):
        mock_llm = AsyncMock()
        msg = MagicMock(); msg.content = "You can ask natural language questions..."
        mock_llm.ainvoke.return_value = msg

        from nlsql.nodes.meta_agent import meta_agent_node
        state = {
            "query": "what can this platform do?",
            "session_digest": None, "chat_history": [],
            "meta_route": "", "response_style": "normal", "user_tone": "professional",
            "company_code": "co",
            "intent_classification": _ic(is_platform_query=True, intent="platform_query"),
            "extracted_rule": "", "learning_type": "none",
        }

        with patch("nlsql.nodes.meta_agent.get_llm_lite", return_value=mock_llm), \
             patch("nlsql.nodes.meta_agent.adispatch_custom_event", new=AsyncMock()):
            result = await meta_agent_node(state)

        assert result["final_response"]
        call_args = mock_llm.ainvoke.call_args[0][0]
        assert any("platform" in str(m).lower() or "natural" in str(m).lower() for m in call_args)

    async def test_company_branch_with_no_db_falls_back(self):
        mock_llm = AsyncMock()
        msg = MagicMock(); msg.content = "Hello!"
        mock_llm.ainvoke.return_value = msg

        from nlsql.nodes.meta_agent import meta_agent_node
        state = {
            "query": "what does our company do?",
            "session_digest": None, "chat_history": [],
            "meta_route": "", "response_style": "normal", "user_tone": "professional",
            "company_code": "co",
            "intent_classification": _ic(is_company_query=True, intent="company_query"),
            "extracted_rule": "", "learning_type": "none",
        }

        # No db in config → should fall back to conversational (no crash)
        with patch("nlsql.nodes.meta_agent.get_llm_lite", return_value=mock_llm), \
             patch("nlsql.nodes.meta_agent.adispatch_custom_event", new=AsyncMock()):
            result = await meta_agent_node(state, config={"configurable": {}})

        assert result["final_response"]

    async def test_llm_error_returns_fallback(self):
        mock_llm = AsyncMock()
        mock_llm.ainvoke.side_effect = Exception("LLM dead")

        from nlsql.nodes.meta_agent import meta_agent_node
        state = {
            "query": "hi", "session_digest": None, "chat_history": [],
            "meta_route": "", "response_style": "normal", "user_tone": "professional",
            "company_code": "co",
            "intent_classification": _ic(),
            "extracted_rule": "", "learning_type": "none",
        }

        with patch("nlsql.nodes.meta_agent.get_llm_lite", return_value=mock_llm), \
             patch("nlsql.nodes.meta_agent.adispatch_custom_event", new=AsyncMock()):
            result = await meta_agent_node(state)

        assert "couldn't process" in result["final_response"].lower() or result["final_response"]

    async def test_meta_route_uses_generate_conversational_answer(self):
        from nlsql.nodes.meta_agent import meta_agent_node

        with patch("nlsql.nodes.meta_agent._meta_explain_from_full_history", new=AsyncMock(return_value="meta answer")) as mock_gen, \
             patch("nlsql.nodes.meta_agent.adispatch_custom_event", new=AsyncMock()):
            state = {
                "query": "explain the last result",
                "session_digest": None, "chat_history": [],
                "meta_route": "meta_explain",
                "response_style": "normal", "user_tone": "professional",
                "company_code": "co",
                "intent_classification": _ic(is_meta=True, intent="meta", meta_route="meta_explain"),
                "extracted_rule": "", "learning_type": "none",
            }
            result = await meta_agent_node(state)

        mock_gen.assert_called_once()
        assert result["final_response"] == "meta answer"
