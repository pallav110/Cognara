import pytest
from unittest.mock import AsyncMock, MagicMock, patch

pytestmark = pytest.mark.asyncio


async def test_what_can_you_do_is_conversational():
    from nlsql.nodes.mini_explainer import mini_explainer_node
    from nlsql.agent_core.router import unified_router_classifier

    # test query
    query = "what can you do"
    
    # 1. Verify classifier classifies it as conversational
    decision = await unified_router_classifier(query)
    assert decision.intent == "conversational"
    assert decision.needs_db is False

    # 2. Verify mini_explainer_node runs conversational flow
    state = {
        "query": query,
        "chat_history": [],
        "response_style": "normal",
        "user_tone": "professional",
        "company_code": "co",
    }

    mock_llm_response = MagicMock()
    mock_llm_response.content = "I can help you discover your data, create charts, and give insights."

    mock_llm = AsyncMock()
    
    # We want astream() to return an async generator/iterator yielding chunks
    async def mock_astream(*args, **kwargs):
        yield mock_llm_response

    mock_llm.astream = mock_astream

    with patch("nlsql.nodes.mini_explainer.get_llm_lite", return_value=mock_llm), \
         patch("nlsql.nodes.mini_explainer.adispatch_custom_event", new=AsyncMock()):
        
        result = await mini_explainer_node(state)

    assert "final_response" in result
    assert result["final_response"] == "I can help you discover your data, create charts, and give insights."
    assert result["intent_classification"]["intent"] == "conversational"
    assert result["response_mode"] == "meta"
    assert result["response_type"] == "answer"


async def test_greeting_afternoon_local_time():
    from nlsql.nodes.mini_explainer import mini_explainer_node
    
    state = {
        "query": "hello",
        "chat_history": [],
        "user_name": "Alex",
        "user_localtime": "2026-06-30T14:30:00-04:00",
        "user_tz": "America/New_York",
        "response_style": "normal",
        "user_tone": "professional",
        "company_code": "co",
    }

    mock_llm_response = MagicMock()
    mock_llm_response.content = "Good afternoon, Alex! Ready to explore some data?"

    mock_llm = AsyncMock()
    astream_calls = []

    async def mock_astream(messages, **kwargs):
        astream_calls.append(messages)
        yield mock_llm_response

    mock_llm.astream = mock_astream

    with patch("nlsql.nodes.mini_explainer.get_llm_lite", return_value=mock_llm), \
         patch("nlsql.nodes.mini_explainer.adispatch_custom_event", new=AsyncMock()):
        
        result = await mini_explainer_node(state)

    assert "final_response" in result
    assert result["final_response"] == "Good afternoon, Alex! Ready to explore some data?"
    
    # Verify the LLM was called with the correct prompts
    assert len(astream_calls) == 1
    system_msg = astream_calls[0][0]["content"]
    user_msg = astream_calls[0][1]["content"]
    
    assert "FOR GREETINGS - CRITICAL INSTRUCTIONS:" in system_msg
    assert "Exactly two concrete example follow-up questions" in system_msg
    assert "markdown bullet list" in system_msg
    assert "Should I help you with" in system_msg
    assert "CURRENT TIME OF DAY: afternoon" in user_msg
    assert "Is first interaction: True" in user_msg
    assert "User name: Alex" in user_msg


async def test_meta_agent_greeting_timezone():
    from nlsql.nodes.meta_agent import meta_agent_node
    
    state = {
        "query": "good morning",
        "chat_history": [],
        "user_name": "Bob",
        "user_localtime": "2026-06-30T19:45:00+05:30", # Evening local time
        "user_tz": "Asia/Kolkata",
        "intent_classification": {"intent": "conversational"},
        "response_style": "normal",
        "user_tone": "professional",
        "company_code": "co",
    }

    mock_llm_response = MagicMock()
    mock_llm_response.content = "Good evening, Bob! Ready to explore some data?"

    mock_llm = AsyncMock()
    mock_llm.ainvoke = AsyncMock(return_value=mock_llm_response)

    with patch("nlsql.nodes.meta_agent.get_llm_lite", return_value=mock_llm), \
         patch("nlsql.nodes.meta_agent.adispatch_custom_event", new=AsyncMock()):
        
        result = await meta_agent_node(state)

    assert "final_response" in result
    assert result["final_response"] == "Good evening, Bob! Ready to explore some data?"
    
    mock_llm.ainvoke.assert_called_once()
    called_messages = mock_llm.ainvoke.call_args[0][0]
    system_msg = called_messages[0]["content"]
    user_msg = called_messages[1]["content"]
    
    assert "FOR GREETINGS - CRITICAL INSTRUCTIONS:" in system_msg
    assert "Exactly two concrete example follow-up questions" in system_msg
    assert "markdown bullet list" in system_msg
    assert "Should I help you with" in system_msg
    assert "CURRENT TIME OF DAY: evening" in user_msg
    assert "Tuesday 30 Jun 2026" in user_msg
    assert "Asia/Kolkata" in user_msg
    assert "Is first interaction: True" in user_msg
    assert "User name: Bob" in user_msg


async def test_timezone_aware_calculations():
    from nlsql.nodes.mini_explainer import mini_explainer_node
    from nlsql.state import TimezoneExtraction
    
    state = {
        "query": "what is the time in London?",
        "chat_history": [],
        "user_name": "Charlie",
        "user_localtime": "2026-07-09T20:52:42+05:30",
        "user_tz": "Asia/Kolkata",
        "response_style": "normal",
        "user_tone": "professional",
        "company_code": "co",
    }

    mock_conv_response = MagicMock()
    mock_conv_response.content = "In London, it is currently 4:22 in the afternoon."

    # Structured output LLM (for IANA extraction)
    mock_structured_llm = AsyncMock()
    mock_structured_llm.ainvoke = AsyncMock(
        return_value=TimezoneExtraction(is_timezone_query=True, iana_timezone="Europe/London", location_name="London")
    )

    # Base LLM — returns structured version + has astream for conversational
    mock_llm = AsyncMock()
    mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)
    astream_calls = []

    async def mock_astream(messages, **kwargs):
        astream_calls.append(messages)
        yield mock_conv_response

    mock_llm.astream = mock_astream

    with patch("nlsql.nodes.mini_explainer.get_llm_lite", return_value=mock_llm), \
         patch("nlsql.nodes.mini_explainer.adispatch_custom_event", new=AsyncMock()):
        
        result = await mini_explainer_node(state)

    assert "final_response" in result
    assert result["final_response"] == "In London, it is currently 4:22 in the afternoon."
    
    # IANA extraction was called
    mock_structured_llm.ainvoke.assert_called_once()
    
    # Conversational LLM was called
    assert len(astream_calls) == 1
    system_msg = astream_calls[0][0]["content"]
    user_msg = astream_calls[0][1]["content"]
    
    assert "Target location time" in system_msg or "target location" in system_msg
    assert "Target location time" in user_msg
    assert "London" in user_msg
    assert "8:52 PM, Thursday 09 Jul 2026 (Asia/Kolkata)" in user_msg
    assert "User name: Charlie" in user_msg


async def test_new_metric_versus_prior_count_is_not_extend():
    from nlsql.nodes.mini_explainer import (
        is_new_metric_versus_prior,
        prior_turn_metrics,
    )

    history = [{
        "role": "assistant",
        "content": "[Metrics]: count of open proposals\n\nThere are 12 open proposals.",
    }]
    prior = prior_turn_metrics(history)
    assert prior == ["count of open proposals"]
    assert is_new_metric_versus_prior("actual revenue", prior) is True
    assert is_new_metric_versus_prior("count of open proposals", prior) is False
    assert is_new_metric_versus_prior("actual revenue", []) is False


async def _run_explainer(query, *, phase1_shape, classifier_intent, meta_route=""):
    from nlsql.agent_core.kb_types import RouterDecision
    from nlsql.nodes.mini_explainer import mini_explainer_node

    mock_conv = MagicMock()
    mock_conv.content = "Conversational reply."
    mock_llm = AsyncMock()

    async def mock_astream(messages, **kwargs):
        yield mock_conv

    mock_llm.astream = mock_astream
    decision = RouterDecision(
        intent=classifier_intent,
        needs_db=classifier_intent == "data_query",
        follow_up_type="new",
        complexity="simple",
        needs_clarification=False,
        meta_route=meta_route,
    )
    with patch(
        "nlsql.nodes.mini_explainer.unified_router_classifier",
        new=AsyncMock(return_value=decision),
    ), patch("nlsql.nodes.mini_explainer.get_llm_lite", return_value=mock_llm), patch(
        "nlsql.nodes.mini_explainer.adispatch_custom_event",
        new=AsyncMock(),
    ), patch(
        "nlsql.nodes.mini_explainer._compute_target_location_time",
        new=AsyncMock(return_value=(None, None)),
    ), patch(
        "nlsql.nodes.mini_explainer._fetch_instruction_block",
        new=AsyncMock(return_value=""),
    ), patch(
        "nlsql.nodes.mini_explainer._check_data_ambiguity",
        new=AsyncMock(return_value=(False, "")),
    ):
        return await mini_explainer_node({
            "query": query,
            "chat_history": [],
            "company_code": "DEMO",
            "structured_intent": {
                "query_shape": phase1_shape,
                "intent_summary": "test",
            },
        })


async def test_phase1_conversational_wins_over_classifier_data_query():
    """Both live dumps: phase1 already knew it was not a BI query."""
    result = await _run_explainer(
        "Can you tell me todays weather in boston",
        phase1_shape="conversational",
        classifier_intent="data_query",
        meta_route="",
    )
    assert result["intent_classification"]["is_data_query"] is False
    assert result["intent_classification"]["intent"] == "conversational"
    assert result.get("final_response")
    assert result["response_mode"] == "meta"


async def test_classifier_outofscope_stays_off_sql_path():
    result = await _run_explainer(
        "What is the weather today in Boston?",
        phase1_shape="conversational",
        classifier_intent="conversational",
        meta_route="outofscope",
    )
    assert result["intent_classification"]["is_data_query"] is False
    assert result.get("final_response")


async def test_agreed_data_query_still_enters_data_path():
    result = await _run_explainer(
        "show me revenue by region",
        phase1_shape="new_data",
        classifier_intent="data_query",
    )
    assert result["intent_classification"]["is_data_query"] is True
    assert "final_response" not in result


async def test_phase1_new_data_wins_over_classifier_conversational():
    """Live dump: phase1 new_data but router said conversational/incontext."""
    result = await _run_explainer(
        "give me total open opportunities as of today",
        phase1_shape="new_data",
        classifier_intent="conversational",
        meta_route="incontext",
    )
    assert result["intent_classification"]["is_data_query"] is True
    assert result["intent_classification"]["intent"] == "data_query"
    assert result["intent_classification"]["is_conversational"] is False
    assert "final_response" not in result


async def test_phase1_new_data_wins_for_gross_profit_metric():
    result = await _run_explainer(
        "give me total gross profit",
        phase1_shape="new_data",
        classifier_intent="conversational",
        meta_route="",
    )
    assert result["intent_classification"]["is_data_query"] is True
    assert "final_response" not in result


async def test_ok_thanks_does_not_call_llm_or_keep_rows():
    from nlsql.nodes.mini_explainer import mini_explainer_node

    with patch("nlsql.nodes.mini_explainer.get_llm_lite") as mock_llm:
        result = await mini_explainer_node({
            "query": "ok thanks",
            "chat_history": [
                {"role": "user", "content": "most orders in a day"},
                {"role": "assistant", "content": "The peak is 1,176."},
            ],
            "query_result": [{"peak_daily_order_count": 1176}],
        })

    mock_llm.assert_not_called()
    assert "welcome" in result["final_response"].lower()
    assert result["query_result"] == []
    assert result["intent_classification"]["is_conversational"] is True
    assert result["intent_classification"]["is_data_query"] is False
