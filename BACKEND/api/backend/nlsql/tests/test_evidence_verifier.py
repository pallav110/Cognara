import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nlsql.evidence_verifier import verify_claims


def test_verifies_cells_dates_percent_change_and_rank():
    rows = [
        {"region": "West", "revenue": 100, "period": "2026-08-01"},
        {"region": "East", "revenue": 150, "period": "2026-08-11"},
    ]
    text, report = verify_claims(
        "Revenue increased 50% from 100 to 150 by 2026-08-11. "
        "East had the highest revenue at 150.",
        rows,
    )

    assert text.startswith("Revenue increased 50%")
    assert report["status"] == "verified"
    assert {claim["type"] for claim in report["claims"]} == {
        "numeric",
        "date",
        "rank",
    }
    assert all(claim["label"] == "fact" for claim in report["claims"])


def test_repairs_single_value_and_removes_unsupported_multi_value_claim():
    repaired, report = verify_claims("The total is 41.", [{"total": 42}])
    assert repaired == "The total is 42."
    assert report["claims"][0]["status"] == "repaired"

    cleaned, report = verify_claims(
        "The total is 99. East contributed 42.",
        [{"region": "East", "total": 42}, {"region": "West", "total": 30}],
    )
    assert "99" not in cleaned
    assert "42" in cleaned
    assert report["unsupported_removed"] == 1


def test_scalar_repair_preserves_currency_and_percent_format():
    assert verify_claims("Revenue was $1,100.", [{"revenue": 1200}])[0] == (
        "Revenue was $1,200."
    )
    assert verify_claims("Conversion was 40%.", [{"conversion_rate": 0.42}])[0] == (
        "Conversion was 42%."
    )


def test_removes_false_rank_and_labels_estimate():
    cleaned, report = verify_claims(
        "West had the highest revenue at 100. East had approximately 150.",
        [{"region": "West", "revenue": 100}, {"region": "East", "revenue": 150}],
    )
    assert "West" not in cleaned
    assert "East" in cleaned
    assert next(claim for claim in report["claims"] if claim["text"] == "150")[
        "label"
    ] == "estimate"


def test_numeric_value_must_match_mentioned_row():
    cleaned, report = verify_claims(
        "East revenue was 100. West revenue was 100.",
        [{"region": "West", "revenue": 100}, {"region": "East", "revenue": 150}],
    )
    assert "East" not in cleaned
    assert cleaned == "West revenue was 100."
    assert report["unsupported_removed"] == 1


def test_date_must_match_mentioned_row_and_tied_ranks_are_valid():
    rows = [
        {"region": "West", "revenue": 150, "period": "2026-08-01"},
        {"region": "East", "revenue": 150, "period": "2026-08-11"},
    ]
    cleaned, report = verify_claims(
        "East closed on 2026-08-01. East tied for the highest revenue at 150.",
        rows,
    )
    assert "closed" not in cleaned
    assert "highest" in cleaned
    assert report["unsupported_removed"] == 1


def test_verifies_contribution_from_cells():
    cleaned, report = verify_claims(
        "East contributed 75% of the total.",
        [{"region": "West", "revenue": 25}, {"region": "East", "revenue": 75}],
    )
    assert cleaned == "East contributed 75% of the total."
    claim = report["claims"][0]
    assert claim["status"] == "verified"
    assert claim["evidence_id"].startswith("derived:contribution")


def test_empty_results_remove_claims_but_allow_zero_row_count():
    cleaned, report = verify_claims(
        "Revenue was 500. The query returned 0 rows.",
        [],
    )
    assert "500" not in cleaned
    assert "0 rows" in cleaned
    assert report["unsupported_removed"] == 1


def test_prose_without_checkable_claims_is_not_applicable():
    cleaned, report = verify_claims(
        "Here's what I found for your request.",
        [{"region": "West", "revenue": 100}],
    )
    assert cleaned == "Here's what I found for your request."
    assert report["status"] == "not_applicable"
    assert report["claims"] == []


def test_preserves_markdown_line_breaks():
    cleaned, _ = verify_claims(
        "- East: 42\n- West: 99\nSummary: East leads.",
        [{"region": "East", "total": 42}, {"region": "West", "total": 30}],
    )
    assert cleaned == "- East: 42\nSummary: East leads."


@pytest.mark.asyncio
async def test_explainer_emits_only_verified_text():
    from nlsql.post_graph.explainer import explainer_node
    from nlsql.tests.conftest import make_base_state

    async def chunks(_messages):
        yield SimpleNamespace(content="The total is ")
        yield SimpleNamespace(content="41.<<PENDING_QUESTION: no>>")

    llm = SimpleNamespace(astream=chunks)
    dispatch = AsyncMock()
    state = make_base_state(
        query="What is the total?",
        query_result=[{"total": 42}],
        rows_count=1,
        response_type="answer",
    )
    with patch("nlsql.post_graph.explainer.get_llm", return_value=llm), patch(
        "nlsql.post_graph.explainer.adispatch_custom_event", dispatch
    ):
        result = await explainer_node(state)

    token_events = [
        call.args[1]["content"]
        for call in dispatch.await_args_list
        if call.args[0] == "token"
    ]
    assert "".join(token_events).replace("**", "") == "The total is 42."
    assert result["final_response"].replace("**", "") == "The total is 42."
    assert result["claim_verification"]["claims_repaired"] == 1
    assert result["claim_verification"]["status"] == "repaired"


@pytest.mark.asyncio
async def test_synthesiser_verifies_chart_summary():
    from nlsql.post_graph.synthesiser import synthesiser_node
    from nlsql.tests.conftest import make_base_state

    llm = AsyncMock()
    llm.ainvoke.return_value = SimpleNamespace(
        content=json.dumps(
            {
                "chart_type": "bar",
                "x_axis": "region",
                "y_axis": "total",
                "title": "Totals by region",
                "summary": "East has 42. West has 99.",
                "response_type": "chart",
            }
        )
    )
    state = make_base_state(
        query="Show totals by region",
        query_result=[
            {"region": "East", "total": 42},
            {"region": "West", "total": 30},
        ],
        rows_count=2,
    )
    with patch("nlsql.post_graph.synthesiser.get_llm_lite", return_value=llm), patch(
        "nlsql.post_graph.synthesiser.adispatch_custom_event", new=AsyncMock()
    ):
        result = await synthesiser_node(state)

    assert result["chart_spec"]["summary"] == "East has 42."
    assert result["claim_verification"]["unsupported_removed"] == 1


@pytest.mark.asyncio
async def test_sse_rechecks_before_delivery_and_persistence():
    from nlsql.streaming import stream_graph_events

    final_state = {
        "query": "What is the total?",
        "final_response": "The total is 41.",
        "response_type": "answer",
        "generated_sql": "SELECT SUM(amount) AS total FROM orders",
        "query_result": [{"total": 42}],
        "rows_count": 1,
    }
    graph = MagicMock()

    async def no_events(*_args, **_kwargs):
        if False:
            yield None

    graph.astream_events = no_events
    graph.get_state.return_value = MagicMock(values=final_state)
    persist = AsyncMock(return_value=101)
    with patch("nlsql.streaming.persist_assistant_turn", persist), patch(
        "nlsql.streaming.suggest_follow_ups",
        new_callable=AsyncMock,
        return_value=[],
    ):
        chunks = [
            chunk
            async for chunk in stream_graph_events(
                graph=graph,
                graph_input={},
                config={"configurable": {"thread_id": "verification-test"}},
                user_id=1,
                connection_id=1,
                db_session_id=1,
                db=AsyncMock(),
            )
        ]

    events = [json.loads(chunk[6:].strip()) for chunk in chunks]
    final = next(event for event in events if event["type"] == "final_answer")
    assert final["payload"]["response"] == "The total is **42**."
    assert final["payload"]["claim_verification"]["claims_repaired"] == 1
    assert final["payload"]["claim_verification"]["status"] == "repaired"
    assert persist.await_args.kwargs["content"] == "The total is **42**."


@pytest.mark.asyncio
async def test_sse_rechecks_chart_summary_before_delivery():
    from nlsql.streaming import stream_graph_events

    final_state = {
        "query": "Show totals by region",
        "final_response": "",
        "response_type": "chart",
        "generated_sql": "SELECT region, SUM(amount) AS total FROM orders GROUP BY region",
        "query_result": [
            {"region": "East", "total": 42},
            {"region": "West", "total": 30},
        ],
        "rows_count": 2,
        "chart_spec": {
            "type": "bar",
            "x_axis": "region",
            "y_axis": "total",
            "title": "Totals by region",
            "summary": "East has 42. West has 99.",
        },
    }
    graph = MagicMock()

    async def no_events(*_args, **_kwargs):
        if False:
            yield None

    graph.astream_events = no_events
    graph.get_state.return_value = MagicMock(values=final_state)
    persist = AsyncMock(return_value=102)
    with patch("nlsql.streaming.persist_assistant_turn", persist), patch(
        "nlsql.streaming.suggest_follow_ups",
        new_callable=AsyncMock,
        return_value=[],
    ):
        chunks = [
            chunk
            async for chunk in stream_graph_events(
                graph=graph,
                graph_input={},
                config={"configurable": {"thread_id": "chart-verification-test"}},
                user_id=1,
                connection_id=1,
                db_session_id=1,
                db=AsyncMock(),
            )
        ]

    events = [json.loads(chunk[6:].strip()) for chunk in chunks]
    final = next(event for event in events if event["type"] == "final_answer")
    assert final["payload"]["chart_summary"] == "East has 42."
    assert final["payload"]["claim_verification"]["unsupported_removed"] == 1
    assert final["payload"]["claim_verification"]["status"] == "repaired"
    assert persist.await_args.kwargs["turn_artifact"]["chart_spec"]["summary"] == (
        "East has 42."
    )
