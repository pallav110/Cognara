"""Unit tests for reasoning SSE helpers and simple-nlsql streaming."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessageChunk

from nlsql.agent_core.reasoning import (
    ainvoke_with_reasoning_stream,
    close_reasoning_stream,
    emit_reasoning_from_chunk,
    iter_reasoning_text,
    reasoning_sse_events,
)
from simple_nlsql.streaming import stream_graph_events


def _parse_sse(frame: str) -> dict:
    return json.loads(frame.removeprefix("data: ").strip())


def test_iter_reasoning_text_from_content_blocks():
    chunk = AIMessageChunk(content=[{"type": "reasoning", "reasoning": "Checking invoice tables."}])
    assert iter_reasoning_text(chunk) == ["Checking invoice tables."]


def test_reasoning_sse_events_emits_start_once():
    tracker: set[str] = set()
    chunk = AIMessageChunk(content=[{"type": "reasoning", "reasoning": "First "}])
    first = reasoning_sse_events(chunk, node="explorer", step="trace", tracker=tracker)
    second = reasoning_sse_events(
        AIMessageChunk(content=[{"type": "reasoning", "reasoning": "second"}]),
        node="explorer",
        step="trace",
        tracker=tracker,
    )

    assert first[0]["type"] == "reasoning_start"
    assert first[1]["type"] == "reasoning_token"
    assert second == [{
        "type": "reasoning_token",
        "node": "explorer",
        "step": "trace",
        "content": "second",
    }]


@pytest.mark.asyncio
async def test_emit_reasoning_from_chunk_dispatches_custom_events():
    chunk = AIMessageChunk(content=[{"type": "reasoning", "reasoning": "Trace thought"}])
    with patch(
        "nlsql.agent_core.reasoning.adispatch_custom_event",
        new_callable=AsyncMock,
    ) as mock_dispatch:
        await emit_reasoning_from_chunk(chunk, node="explorer", step="trace")
        await close_reasoning_stream(node="explorer", step="trace")

    names = [call.args[0] for call in mock_dispatch.await_args_list]
    assert names[0] == "reasoning_start"
    assert names[1] == "reasoning_token"


@pytest.mark.asyncio
async def test_ainvoke_with_reasoning_stream_uses_ainvoke_when_disabled():
    class OutputModel:
        def __init__(self, value: str):
            self.value = value

    mock_llm = MagicMock()
    mock_structured = MagicMock()
    mock_structured.ainvoke = AsyncMock(return_value=OutputModel("ok"))
    mock_llm.with_structured_output.return_value = mock_structured

    result = await ainvoke_with_reasoning_stream(
        mock_llm,
        [{"role": "user", "content": "hello"}],
        OutputModel,
        node="sql_from_evidence",
        step="sql_generation",
        stream_reasoning=False,
    )

    assert result.value == "ok"
    mock_structured.ainvoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_stream_graph_events_forwards_reasoning_start_and_token():
    class EventGraph:
        async def astream_events(self, *_args, **_kwargs):
            yield {
                "event": "on_custom_event",
                "name": "reasoning_start",
                "data": {"node": "explorer", "step": "trace"},
            }
            yield {
                "event": "on_custom_event",
                "name": "reasoning_token",
                "data": {"node": "explorer", "step": "trace", "content": "Reading invoices"},
            }

        def get_state(self):
            return MagicMock(values={}, tasks=[])

    graph = EventGraph()
    db = AsyncMock()
    with patch("simple_nlsql.streaming.persist_assistant_turn", new=AsyncMock(return_value=1)):
        frames = [
            frame
            async for frame in stream_graph_events(
                graph=graph,
                graph_input={},
                config={"configurable": {"thread_id": "simple-nlsql:1"}},
                user_id=1,
                connection_id=1,
                db_session_id=1,
                db=db,
            )
        ]

    events = [_parse_sse(frame) for frame in frames if frame.startswith("data: ")]
    start = next(e for e in events if e.get("type") == "reasoning_start")
    token = next(e for e in events if e.get("type") == "reasoning_token")

    assert start["node"] == "explorer"
    assert start["step"] == "trace"
    assert token["content"] == "Reading invoices"


@pytest.mark.asyncio
async def test_stream_graph_events_surfaces_outer_chat_model_reasoning():
    chunk = AIMessageChunk(content=[{"type": "reasoning", "reasoning": "Outer graph thought"}])

    class EventGraph:
        async def astream_events(self, *_args, **_kwargs):
            yield {
                "event": "on_chat_model_stream",
                "name": "ChatOpenAI",
                "metadata": {"langgraph_node": "reflection"},
                "data": {"chunk": chunk},
            }

        def get_state(self):
            return MagicMock(values={}, tasks=[])

    graph = EventGraph()
    db = AsyncMock()
    with patch("simple_nlsql.streaming.persist_assistant_turn", new=AsyncMock(return_value=1)), patch(
        "simple_nlsql.settings.SIMPLE_NLSQL_STREAM_REASONING",
        True,
    ):
        frames = [
            frame
            async for frame in stream_graph_events(
                graph=graph,
                graph_input={},
                config={"configurable": {"thread_id": "simple-nlsql:1"}},
                user_id=1,
                connection_id=1,
                db_session_id=1,
                db=db,
            )
        ]

    events = [_parse_sse(frame) for frame in frames if frame.startswith("data: ")]
    assert any(e.get("type") == "reasoning_start" for e in events)
    assert any(
        e.get("type") == "reasoning_token" and e.get("content") == "Outer graph thought"
        for e in events
    )
