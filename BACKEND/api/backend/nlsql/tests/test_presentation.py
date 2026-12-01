"""Deterministic presentation helpers for chat answers."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from nlsql.agent_core.conversational import infer_user_tone
from nlsql.presentation import (
    column_labels_for,
    fallback_caption,
    highlight_values,
    resolve_chart_axes,
    resolve_response_type,
    strip_markdown_tables,
)


def test_resolve_chart_axes_keeps_exact_keys():
    spec = resolve_chart_axes(
        ["month", "revenue"],
        [{"month": "Jan", "revenue": 10}],
        {"type": "line", "x_axis": "month", "y_axis": "revenue"},
    )
    assert spec["x_axis"] == "month"
    assert spec["y_axis"] == "revenue"


def test_resolve_chart_axes_infers_when_null():
    spec = resolve_chart_axes(
        ["month", "revenue"],
        [{"month": "Jan", "revenue": 10}],
        {"type": "line", "x_axis": None, "y_axis": None},
    )
    assert spec["x_axis"] == "month"
    assert spec["y_axis"] == "revenue"


def test_resolve_chart_axes_fuzzy_matches_labels():
    spec = resolve_chart_axes(
        ["job_name", "revenue"],
        [{"job_name": "Install", "revenue": 10}],
        {"type": "bar", "x_axis": "Job Name", "y_axis": "Revenue"},
    )
    assert spec["x_axis"] == "job_name"
    assert spec["y_axis"] == "revenue"

    time_spec = resolve_chart_axes(
        ["month", "revenue"],
        [{"month": "Jan", "revenue": 10}],
        {"type": "line", "x_axis": "Month", "y_axis": "Revenue"},
    )
    assert time_spec["x_axis"] == "month"
    assert time_spec["y_axis"] == "revenue"


def test_resolve_chart_axes_single_column_clears_axes():
    spec = resolve_chart_axes(
        ["name"],
        [{"name": "A"}, {"name": "B"}],
        {"type": "bar", "x_axis": "name", "y_axis": "name"},
    )
    assert spec["x_axis"] is None
    assert spec["y_axis"] is None


def test_resolve_scalar_is_answer():
    assert resolve_response_type(row_count=1, col_count=1, llm_type="table") == "answer"


def test_resolve_two_rows_defaults_to_table():
    assert resolve_response_type(row_count=5, col_count=3, llm_type="answer") == "table"


def test_resolve_keeps_chart_when_llm_asks():
    assert resolve_response_type(row_count=5, col_count=2, llm_type="chart") == "chart"


def test_resolve_empty_is_answer():
    assert resolve_response_type(row_count=0, col_count=0, llm_type="chart") == "answer"


def test_fallback_caption_mentions_row_count():
    text = fallback_caption(query="top customers", row_count=4, col_count=2, response_type="table")
    assert "**4** rows" in text


def test_strip_markdown_tables_keeps_prose():
    raw = "West is ahead.\n| region | total |\n| --- | --- |\n| West | 10 |\nNice work."
    cleaned = strip_markdown_tables(raw)
    assert "|" not in cleaned
    assert "West is ahead." in cleaned
    assert "Nice work." in cleaned


def test_highlight_values_bolds_numbers_and_cell_text():
    text = highlight_values(
        "West is ahead at 120400.",
        [{"region": "West", "revenue": 120400}],
    )
    assert "**West**" in text
    assert "**120400**" in text
    already = highlight_values("West is ahead at **$120,400**.")
    assert already.count("**") == 2
    fallback = highlight_values("Here's what I found — **4** rows.")
    assert fallback == "Here's what I found — **4** rows."


def test_highlight_values_does_not_corrupt_zero_placeholders():
    """Index-0 bold holds used to become \\x000\\x00 and leave NULs around 0."""
    text = highlight_values(
        "The total number of proposals with pending status is **0**. "
        "Filter is **pending**.",
        [{"total_proposals": 0}],
    )
    assert "\x00" not in text
    assert text.count("**0**") == 1
    assert "**pending**" in text
    assert "The total number of proposals with pending status is **0**." in text


def test_column_labels_are_humanized():
    labels = column_labels_for([{"total_revenue": 1, "order_date": "2024-01-01"}])
    assert labels["total_revenue"] == "Total Revenue"
    assert labels["order_date"] == "Order Date"


def test_filter_empty_metric_rows_drops_none_and_zero():
    from nlsql.presentation import filter_empty_metric_rows, is_empty_metric

    assert is_empty_metric(None)
    assert is_empty_metric(0)
    assert is_empty_metric("None")
    assert is_empty_metric("0.0")
    assert not is_empty_metric(12)
    assert not is_empty_metric("West")

    rows = filter_empty_metric_rows(
        [
            {"product": "A", "revenue": 120},
            {"product": "B", "revenue": 0},
            {"product": "C", "revenue": None},
            {"product": "D", "revenue": "None"},
            {"product": "E", "revenue": 3.5},
        ],
        measure_column="revenue",
    )
    assert [r["product"] for r in rows] == ["A", "E"]


def test_filter_empty_metric_rows_keeps_row_if_any_metric_nonzero():
    from nlsql.presentation import filter_empty_metric_rows

    rows = filter_empty_metric_rows(
        [
            {"region": "West", "orders": 0, "revenue": 10},
            {"region": "East", "orders": 0, "revenue": 0},
        ]
    )
    assert len(rows) == 1
    assert rows[0]["region"] == "West"


def test_filter_empty_metric_rows_keeps_sole_zero_aggregate():
    from nlsql.presentation import filter_empty_metric_rows

    rows = filter_empty_metric_rows([{"total_proposals": 0}])
    assert rows == [{"total_proposals": 0}]


def test_filter_empty_metric_rows_keeps_multi_row_all_zero_ranking():
    from nlsql.presentation import filter_empty_metric_rows

    source = [
        {"product_name": "A", "units_sold": 0},
        {"product_name": "B", "units_sold": 0},
        {"product_name": "C", "units_sold": 0},
    ]
    rows = filter_empty_metric_rows(source, measure_column="units_sold")
    assert rows == source


def test_chart_payload_for_persist_includes_data_for_sql_rows():
    from nlsql.presentation import chart_payload_for_persist

    rows = [{"product_name": "A", "units_sold": 0}]
    payload = chart_payload_for_persist(
        {},
        ran_sql=True,
        rows=rows,
        columns=["product_name", "units_sold"],
        column_labels={"units_sold": "Units Sold"},
        sql_query="SELECT 1",
    )
    assert payload["type"] == "table"
    assert payload["data"] == rows
    assert payload["sql_query"] == "SELECT 1"


def test_verify_claims_keeps_zero_count_sentence():
    from nlsql.evidence_verifier import verify_claims
    from nlsql.presentation import filter_empty_metric_rows

    text = (
        "The total number of proposals with pending status is **0**. "
        "The result uses the filter for proposals marked **pending**."
    )
    rows = filter_empty_metric_rows([{"total_proposals": 0}])
    cleaned, report = verify_claims(text, rows)
    assert "0" in cleaned
    assert "total number of proposals" in cleaned.lower()
    assert report.get("unsupported_removed", 0) == 0


def test_ever_sold_in_a_day_has_time_scope():
    from nlsql.nodes.mini_explainer import query_has_time_scope

    assert query_has_time_scope(
        "can u tell me the most amount of orders u have ever sold in a day"
    ) is True
    assert query_has_time_scope("how many orders") is False


def test_ranking_questions_default_to_overall():
    from nlsql.nodes.mini_explainer import query_defaults_to_overall

    assert query_defaults_to_overall("Which vendor type has the highest count?") is True
    assert query_defaults_to_overall("Show revenue by vendor type") is False


@pytest.mark.asyncio
async def test_ranking_time_clarification_is_suppressed_after_llm_response():
    from nlsql.nodes.mini_explainer import _check_data_ambiguity

    response = SimpleNamespace(content=json.dumps({
        "is_ambiguous": True,
        "clarification_questions": [
            "For what time period? (this month / this year / all time)"
        ],
    }))
    llm = SimpleNamespace(ainvoke=AsyncMock(return_value=response))
    with patch("nlsql.nodes.mini_explainer.get_llm_lite", return_value=llm):
        is_ambiguous, question = await _check_data_ambiguity(
            "Which vendor type has the highest vendor organization count?",
            "",
        )

    assert is_ambiguous is False
    assert question == ""


@pytest.mark.asyncio
async def test_ambiguity_check_skips_llm_when_ever_is_present():
    from nlsql.nodes.mini_explainer import _check_data_ambiguity

    with patch("nlsql.nodes.mini_explainer.get_llm_lite") as mock_llm:
        is_amb, question = await _check_data_ambiguity(
            "can u tell me the most amount of orders u have ever sold in a day",
            "",
        )
    mock_llm.assert_not_called()
    assert is_amb is False
    assert question == ""


def test_looks_like_data_query_skips_weather_and_how_to():
    from nlsql.nodes.mini_explainer import _looks_like_data_query

    assert _looks_like_data_query("What is the weather today in Boston?") is False
    assert _looks_like_data_query("How to create a dashboard with data of all opportunity types.") is False
    assert _looks_like_data_query("What data do you have access to?") is False
    assert _looks_like_data_query("show me revenue by region") is True
    assert _looks_like_data_query("Who are the top salespeople this month?") is True
    assert _looks_like_data_query("no you find and give me") is False


def test_phase1_chat_shape_does_not_start_sql_without_data_noun():
    from nlsql.nodes.mini_explainer import (
        _CHAT_SHAPES,
        _has_data_noun,
        _last_assistant_had_sql,
        _phase1_shape,
        apply_session_and_shape,
    )

    chat_state = {"structured_intent": {"query_shape": "conversational"}}
    assert _phase1_shape(chat_state) in _CHAT_SHAPES
    assert _has_data_noun("what's the weather in london") is False
    assert _has_data_noun("top salespeople this month") is True
    assert _has_data_noun(
        "give me total open opportunities",
        {"key_entities": ["opportunities"], "metric": "total count of open opportunities"},
    ) is True
    assert _has_data_noun("give me total gross profit", {"metric": "total gross profit"}) is True
    assert _last_assistant_had_sql([{"role": "assistant", "content": "hi"}]) is False
    assert _last_assistant_had_sql([{"role": "assistant", "_sql": "SELECT 1"}]) is True

    weather = apply_session_and_shape(
        query="what's the weather in london",
        intent="data_query",
        is_data=True,
        follow_up="new",
        state=chat_state,
        last_sql="",
        nearby=False,
        force_answer=False,
    )
    assert weather == ("conversational", False, "new")

    insist = apply_session_and_shape(
        query="no you find and give me",
        intent="data_query",
        is_data=True,
        follow_up="new",
        state=chat_state,
        last_sql="",
        nearby=False,
        force_answer=False,
    )
    assert insist == ("conversational", False, "new")

    after_sql = apply_session_and_shape(
        query="this month",
        intent="conversational",
        is_data=False,
        follow_up="new",
        state=chat_state,
        last_sql="SELECT 1",
        nearby=True,
        force_answer=False,
    )
    assert after_sql == ("data_query", True, "refine")

    real_data = apply_session_and_shape(
        query="Who are the top salespeople this month?",
        intent="data_query",
        is_data=True,
        follow_up="new",
        state=chat_state,
        last_sql="",
        nearby=False,
        force_answer=False,
    )
    assert real_data == ("data_query", True, "new")


def test_ok_thanks_is_social_reply():
    from nlsql.nodes.mini_explainer import is_social_reply

    assert is_social_reply("ok thanks") is True
    assert is_social_reply("thanks!") is True
    assert is_social_reply("got it") is True
    assert is_social_reply("all time") is False
    assert is_social_reply("yes") is False
    assert is_social_reply("hello") is False
    assert is_social_reply("show revenue by region") is False


def test_social_reply_skips_phase1():
    from nlsql.graph import _route_from_start

    assert _route_from_start({"query": "ok thanks"}) == "mini_explainer"
    assert _route_from_start({"query": "peak daily orders"}) == "phase1_breakdown"


def test_greeting_shape_does_not_skip_to_supervisor():
    from nlsql.graph import _route_after_phase1

    assert _route_after_phase1({
        "intent_refresh_complete": True,
        "structured_intent": {"query_shape": "greeting"},
    }) == "mini_explainer"


def test_default_tone_is_warm():
    assert infer_user_tone("show revenue by region") == "warm"


def test_direct_tone_for_raw_requests():
    assert infer_user_tone("just give me the raw data") == "direct"


@pytest.mark.asyncio
async def test_synthesiser_coerces_multi_row_answer_to_table():
    from nlsql.post_graph.synthesiser import synthesiser_node
    from nlsql.tests.conftest import make_base_state

    llm = AsyncMock()
    llm.ainvoke.return_value = SimpleNamespace(
        content=json.dumps({
            "response_type": "answer",
            "chart_type": None,
            "x_axis": None,
            "y_axis": None,
            "title": "",
            "summary": "Some regions sold more.",
        })
    )
    state = make_base_state(
        query="revenue by region",
        query_result=[
            {"region": "West", "revenue": 120},
            {"region": "East", "revenue": 90},
        ],
        rows_count=2,
    )
    with patch("nlsql.post_graph.synthesiser.get_llm_lite", return_value=llm), patch(
        "nlsql.post_graph.synthesiser.adispatch_custom_event", new=AsyncMock()
    ):
        result = await synthesiser_node(state)
    assert result["response_type"] == "table"


@pytest.mark.asyncio
async def test_synthesiser_keeps_chart_with_valid_axes():
    from nlsql.post_graph.synthesiser import synthesiser_node
    from nlsql.tests.conftest import make_base_state

    llm = AsyncMock()
    llm.ainvoke.return_value = SimpleNamespace(
        content=json.dumps({
            "response_type": "chart",
            "chart_type": "bar",
            "x_axis": "region",
            "y_axis": "revenue",
            "title": "Revenue by region",
            "summary": "West leads.",
        })
    )
    state = make_base_state(
        query="revenue by region",
        query_result=[
            {"region": "West", "revenue": 120},
            {"region": "East", "revenue": 90},
        ],
        rows_count=2,
    )
    with patch("nlsql.post_graph.synthesiser.get_llm_lite", return_value=llm), patch(
        "nlsql.post_graph.synthesiser.adispatch_custom_event", new=AsyncMock()
    ):
        result = await synthesiser_node(state)
    assert result["response_type"] == "chart"
    assert result["chart_spec"]["type"] == "bar"
    assert result["chart_spec"]["x_axis"] == "region"
    assert result["chart_spec"]["y_axis"] == "revenue"


@pytest.mark.asyncio
async def test_synthesiser_infers_axes_when_llm_sends_null():
    from nlsql.post_graph.synthesiser import synthesiser_node
    from nlsql.tests.conftest import make_base_state

    llm = AsyncMock()
    llm.ainvoke.return_value = SimpleNamespace(
        content=json.dumps({
            "response_type": "chart",
            "chart_type": "line",
            "x_axis": None,
            "y_axis": None,
            "title": "Monthly revenue",
            "summary": "Revenue rose.",
        })
    )
    state = make_base_state(
        query="monthly job revenue trend",
        query_result=[
            {"month": "Jan", "revenue": 120},
            {"month": "Feb", "revenue": 140},
        ],
        rows_count=2,
    )
    with patch("nlsql.post_graph.synthesiser.get_llm_lite", return_value=llm), patch(
        "nlsql.post_graph.synthesiser.adispatch_custom_event", new=AsyncMock()
    ):
        result = await synthesiser_node(state)
    assert result["response_type"] == "chart"
    assert result["chart_spec"]["type"] == "line"
    assert result["chart_spec"]["x_axis"] == "month"
    assert result["chart_spec"]["y_axis"] == "revenue"


@pytest.mark.asyncio
async def test_synthesiser_fuzzy_matches_axis_labels():
    from nlsql.post_graph.synthesiser import synthesiser_node
    from nlsql.tests.conftest import make_base_state

    llm = AsyncMock()
    llm.ainvoke.return_value = SimpleNamespace(
        content=json.dumps({
            "response_type": "chart",
            "chart_type": "bar",
            "x_axis": "Job Name",
            "y_axis": "Revenue",
            "title": "Top jobs",
            "summary": "Install leads.",
        })
    )
    state = make_base_state(
        query="top 10 jobs by revenue",
        query_result=[
            {"job_name": "Install", "revenue": 500},
            {"job_name": "Repair", "revenue": 300},
        ],
        rows_count=2,
    )
    with patch("nlsql.post_graph.synthesiser.get_llm_lite", return_value=llm), patch(
        "nlsql.post_graph.synthesiser.adispatch_custom_event", new=AsyncMock()
    ):
        result = await synthesiser_node(state)
    assert result["response_type"] == "chart"
    assert result["chart_spec"]["x_axis"] == "job_name"
    assert result["chart_spec"]["y_axis"] == "revenue"


@pytest.mark.asyncio
async def test_synthesiser_single_column_forces_table_without_fake_axes():
    from nlsql.post_graph.synthesiser import synthesiser_node
    from nlsql.tests.conftest import make_base_state

    llm = AsyncMock()
    llm.ainvoke.return_value = SimpleNamespace(
        content=json.dumps({
            "response_type": "chart",
            "chart_type": "bar",
            "x_axis": None,
            "y_axis": None,
            "title": "Names",
            "summary": "A list of names.",
        })
    )
    state = make_base_state(
        query="list job names",
        query_result=[{"job_name": "Install"}, {"job_name": "Repair"}],
        rows_count=2,
    )
    with patch("nlsql.post_graph.synthesiser.get_llm_lite", return_value=llm), patch(
        "nlsql.post_graph.synthesiser.adispatch_custom_event", new=AsyncMock()
    ):
        result = await synthesiser_node(state)
    assert result["response_type"] == "table"
    assert result["chart_spec"]["type"] == "table"
    assert result["chart_spec"]["x_axis"] is None
    assert result["chart_spec"]["y_axis"] is None
