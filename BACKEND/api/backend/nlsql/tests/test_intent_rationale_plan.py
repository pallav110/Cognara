"""Tests for the phase1 prose rationale stream and its plan fallback."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from nlsql import intent_refresh
from nlsql.intent_refresh import (
    _rationale_output_is_structured_json,
    build_user_visible_intent_plan,
)

_INTENT_JSON = (
    '{"query_shape": "new_data", "metric": "total revenue", "dimensions": ["region"], '
    '"filters": ["status = paid"], "time_range": "last month", "user_goal": "track sales", '
    '"intent_summary": "Revenue by region for last month"}'
)


@pytest.fixture(autouse=True)
def _no_memory_log():
    with patch.object(intent_refresh, "build_conversation_context", return_value="No prior context"):
        yield


class _FakeLLM:
    def __init__(self, chunks=(), reply=""):
        self._chunks = chunks
        self._reply = reply

    async def astream(self, _messages):
        for text in self._chunks:
            yield SimpleNamespace(content=text)

    async def ainvoke(self, _messages):
        return SimpleNamespace(content=self._reply)


def test_plan_formats_data_intent_as_prose():
    si = {
        "query_shape": "new_data",
        "metric": "total revenue",
        "dimensions": ["region", "channel"],
        "filters": ["status = paid"],
        "time_range": "last month",
        "user_goal": "track sales",
        "intent_summary": "Revenue by region for last month",
    }
    plan = build_user_visible_intent_plan(si, "")
    assert plan == (
        "Revenue by region for last month. "
        "I'll look up total revenue broken down by region and channel, "
        "filtered to status = paid, for last month. Goal: track sales."
    )
    assert "{" not in plan


def test_plan_skips_metric_for_non_data_shapes():
    plan = build_user_visible_intent_plan(
        {"query_shape": "greeting", "metric": "hi", "intent_summary": "User says hello"}, ""
    )
    assert plan == "User says hello."


@pytest.mark.parametrize(
    "text,expected",
    [
        ('{"metric": "x"}', True),
        ("```json\n{}", True),
        ('Sure: "metric": "revenue"', True),
        ("You want total revenue by region for last month.", False),
        ("", False),
    ],
)
def test_structured_json_detector(text, expected):
    assert _rationale_output_is_structured_json(text) is expected


@pytest.mark.asyncio
async def test_json_leak_is_suppressed_and_plan_streamed():
    stream = AsyncMock()
    fallback = AsyncMock()
    with patch.object(intent_refresh, "get_llm_lite", return_value=_FakeLLM(["  ", '{"metric"', ': "x"}'])), \
         patch.object(intent_refresh, "get_llm", return_value=_FakeLLM(reply=_INTENT_JSON)), \
         patch.object(intent_refresh, "stream_reasoning", stream):
        si, _, _ = await intent_refresh.extract_structured_intent(
            {"query": "revenue"}, stream_rationale=True,
        )

    assert si["metric"] == "total revenue"
    stream.assert_awaited_once()
    node, step, plan = stream.await_args.args
    assert (node, step) == ("phase1", "analysis")
    assert "x" in plan and "{" not in plan
    fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_prose_rationale_streams_without_fallback():
    stream = AsyncMock()
    with patch.object(intent_refresh, "get_llm_lite", return_value=_FakeLLM(["You want ", "revenue."])), \
         patch.object(intent_refresh, "get_llm", return_value=_FakeLLM(reply=_INTENT_JSON)), \
         patch.object(intent_refresh, "stream_reasoning", stream):
        await intent_refresh.extract_structured_intent({"query": "revenue"}, stream_rationale=True)

    stream.assert_awaited_once()
    node, step, prose = stream.await_args.args
    assert (node, step) == ("phase1", "analysis")
    assert prose == "You want revenue."
