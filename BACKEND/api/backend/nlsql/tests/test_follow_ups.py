"""Business-aware chips, force-answer, and empty-result recovery."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nlsql.follow_ups import (
    _normalize_for_compare,
    _sanitize_banked_question,
    _strings_to_chips,
    apply_recovery_step,
    build_follow_ups,
    is_nearby_follow_up,
    last_data_user_query,
    miss_message,
    next_recovery_query,
    should_recover,
    suggest_follow_ups,
    wants_force_answer,
)


def test_force_answer_phrases():
    assert wants_force_answer("try anything")
    assert wants_force_answer("do whatever")
    assert wants_force_answer("next nearest")
    assert not wants_force_answer("sales yesterday")


def test_nearby_follow_up_is_short_tweak():
    assert is_nearby_follow_up("yesterday")
    assert is_nearby_follow_up("this month")
    assert is_nearby_follow_up("by person")
    assert not is_nearby_follow_up("compare west vs east revenue for enterprise customers last year")
    assert not is_nearby_follow_up("Who are the top salespeople this month?")
    assert not is_nearby_follow_up("How many sales orders are there in Maven?")


def test_build_follow_ups_deprecated_returns_empty():
    assert build_follow_ups(query="sales yesterday", has_sql=True) == []
    assert build_follow_ups(query="hello", is_chat=True) == []


def test_sanitize_banked_strips_q_prefixes():
    assert _sanitize_banked_question("Q1. How many registered users are there?") == (
        "How many registered users are there?"
    )
    assert _sanitize_banked_question("Question 2: Top brands by revenue") == (
        "Top brands by revenue"
    )
    assert _sanitize_banked_question("  all users  ") == "all users"


def test_normalize_for_compare_ignores_punct():
    assert _normalize_for_compare("How many users?") == _normalize_for_compare(
        "how many users"
    )


def test_strings_to_chips_drops_weather_and_dupes():
    chips = _strings_to_chips(
        [
            "top products last month",
            "what's the weather in Boston",
            "top products last month",
            "revenue by region",
        ],
        kind="refine",
        exclude_query="top performing product",
    )
    assert len(chips) == 2
    assert all(c["kind"] == "refine" for c in chips)
    assert all("weather" not in c["query"].lower() for c in chips)
    assert chips[0]["query"] == "top products last month"
    assert chips[0]["label"]


@pytest.mark.asyncio
async def test_suggest_uses_rule_engine_then_paraphrases():
    db = MagicMock()
    fake_llm = MagicMock()
    fake_llm.ainvoke = AsyncMock(
        return_value=MagicMock(
            content=(
                '{"suggestions": ["What were the best-selling products last month?", '
                '"Which products lead by region?"]}'
            )
        )
    )
    with patch(
        "services.suggested_questions.suggest_followups",
        new_callable=AsyncMock,
        return_value=[
            "Q2. Top products last month",
            "Top products by region",
        ],
    ) as mock_rule, patch(
        "services.llm_provider.get_llm_lite",
        return_value=fake_llm,
    ):
        chips = await suggest_follow_ups(
            query="what's the top performing product?",
            has_sql=True,
            row_count=5,
            columns=["product", "revenue"],
            db=db,
            company_code="acme",
            connection_id=42,
            chart_title="Top products",
        )
    mock_rule.assert_awaited_once()
    assert len(chips) == 2
    assert chips[0]["kind"] == "refine"
    joined = " ".join(c["query"].lower() for c in chips)
    # Must not leak the banked Q-label or exact seed wording.
    assert "q2" not in joined
    assert "top products last month" not in joined
    assert "best-selling" in joined or "region" in joined


@pytest.mark.asyncio
async def test_suggest_falls_through_when_paraphrase_fails():
    """Raw banked questions must not be shown if paraphrase fails."""
    db = MagicMock()
    fake_llm = MagicMock()
    # paraphrase call fails; llm_fallback call succeeds
    fake_llm.ainvoke = AsyncMock(
        side_effect=[
            RuntimeError("paraphrase down"),
            MagicMock(
                content='{"suggestions": ["Show revenue this month", "Top customers by orders"]}'
            ),
        ]
    )
    with patch(
        "services.suggested_questions.suggest_followups",
        new_callable=AsyncMock,
        return_value=[
            "Q2. How many products are in each category?",
            "Q7. What is the average review rating by product category?",
        ],
    ), patch(
        "nlsql.follow_ups._business_context_block",
        new_callable=AsyncMock,
        return_value="",
    ), patch(
        "services.llm_provider.get_llm_lite",
        return_value=fake_llm,
    ):
        chips = await suggest_follow_ups(
            query="How many registered users are there?",
            has_sql=False,
            db=db,
            company_code="acme",
            connection_id=42,
        )
    joined = " ".join(c["query"].lower() for c in chips)
    assert "q2" not in joined
    assert "how many products are in each category" not in joined
    assert "revenue" in joined or "customers" in joined
    assert fake_llm.ainvoke.await_count == 2


@pytest.mark.asyncio
async def test_suggest_llm_fallback_for_chat_is_analytics_only():
    db = MagicMock()
    fake_llm = MagicMock()
    fake_llm.ainvoke = AsyncMock(
        return_value=MagicMock(
            content='{"suggestions": ["Show me revenue this month", "Top customers by orders"]}'
        )
    )
    with patch(
        "services.suggested_questions.suggest_followups",
        new_callable=AsyncMock,
        return_value=None,
    ), patch(
        "nlsql.follow_ups._business_context_block",
        new_callable=AsyncMock,
        return_value="MUST use order_date for sales.",
    ), patch(
        "services.llm_provider.get_llm_lite",
        return_value=fake_llm,
    ):
        chips = await suggest_follow_ups(
            query="hi good morning",
            is_chat=True,
            has_sql=False,
            db=db,
            company_code="acme",
            connection_id=7,
            answer_caption="Good morning — how can I help you today?",
        )
    assert len(chips) >= 2
    joined = " ".join(c["query"].lower() for c in chips)
    assert "weather" not in joined
    assert "revenue" in joined or "customers" in joined
    assert all(c["kind"] == "new" for c in chips)


@pytest.mark.asyncio
async def test_suggest_returns_empty_when_everything_fails():
    with patch(
        "services.suggested_questions.suggest_followups",
        new_callable=AsyncMock,
        side_effect=RuntimeError("db down"),
    ), patch(
        "nlsql.follow_ups._business_context_block",
        new_callable=AsyncMock,
        return_value="",
    ), patch(
        "services.llm_provider.get_llm_lite",
        side_effect=RuntimeError("llm down"),
    ):
        chips = await suggest_follow_ups(
            query="top products",
            has_sql=True,
            db=MagicMock(),
            company_code="acme",
            connection_id=1,
        )
    assert chips == []


@pytest.mark.asyncio
async def test_suggest_empty_query_returns_empty():
    assert await suggest_follow_ups(query="  ") == []


def test_format_follow_ups_into_response_appends_gpt_style_block():
    from nlsql.follow_ups import format_follow_ups_into_response

    text = format_follow_ups_into_response(
        "West leads at **$120k**.",
        [
            {"label": "Last month", "query": "Revenue by region last month", "kind": "refine"},
            {"label": "This year", "query": "Revenue by region this year", "kind": "refine"},
        ],
    )
    assert "West leads" in text
    assert "Should I help you with any of these?" in text
    assert "- Revenue by region last month" in text
    assert "- Revenue by region this year" in text


def test_format_follow_ups_into_response_skips_when_empty_or_already_present():
    from nlsql.follow_ups import format_follow_ups_into_response

    assert format_follow_ups_into_response("Hello", []) == "Hello"
    already = "Hi\n\nShould I help you with any of these?\n- Revenue this month"
    assert format_follow_ups_into_response(already, [{"query": "Top customers"}]) == already


def test_recovery_walks_three_nearby_windows():
    query = "sales yesterday"
    tried: list[str] = []
    keys = []
    for _ in range(3):
        nxt = next_recovery_query(query, tried)
        assert nxt is not None
        keys.append(nxt["key"])
        tried.append(nxt["key"])
    assert keys == ["last_7_days", "this_month", "this_year"]
    fourth = next_recovery_query(query, tried)
    assert fourth is not None and fourth["key"] == "all_time"
    tried.append(fourth["key"])
    assert next_recovery_query(query, tried) is None


def test_apply_recovery_rewrites_query_and_keeps_sql():
    step = apply_recovery_step({
        "force_answer": True,
        "rows_count": 0,
        "recovery_attempt": 0,
        "query": "try anything",
        "recovery_base_query": "sales yesterday",
        "generated_sql": "SELECT 1",
        "recovery_tried": [],
    })
    assert step is not None
    assert "sales" in step["query"].lower()
    assert step["follow_up_type"] == "refine"
    assert step["prior_sql"] == "SELECT 1"
    assert step["recovery_attempt"] == 1


def test_should_recover_caps_at_three():
    state = {
        "force_answer": True,
        "rows_count": 0,
        "recovery_attempt": 3,
        "query": "sales yesterday",
    }
    assert should_recover(state) is False


def test_miss_message_gives_why_and_next_step():
    msg = miss_message(query="sales yesterday")
    lower = msg.lower()
    assert "didn't find" in lower
    assert "try" in lower or "nearby" in lower or "pick" in lower


def test_last_data_query_skips_try_anything():
    history = [
        {"role": "user", "content": "sales yesterday"},
        {"role": "assistant", "content": "none"},
        {"role": "user", "content": "try anything"},
    ]
    assert last_data_user_query(history, "try anything") == "sales yesterday"
