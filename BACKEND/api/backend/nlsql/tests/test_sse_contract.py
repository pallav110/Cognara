"""Unit tests for nlsql SSE → AgentStep alignment and streaming progress events."""
import json

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from nlsql.sse_contract import (
    build_complete_event,
    build_terminal_agent_step,
    node_complete_event,
    thinking_event,
)
from nlsql.streaming import stream_graph_events


def _parse_sse(frame: str) -> dict:
    return json.loads(frame.removeprefix("data: ").strip())


class TestBuildTerminalAgentStep:
    def test_chart_payload_aliases_and_session_fields(self):
        rows = [{"region": "West", "revenue": 120400.5}]
        event = build_terminal_agent_step(
            content="Revenue by region",
            response_type="chart",
            payload={
                "content": "Revenue by region",
                "response": "Revenue by region",
                "response_type": "chart",
                "sql_query": "SELECT region, revenue FROM sales",
                "query_result": rows,
                "chart_title": "Revenue by region",
                "plot_type": "bar",
                "x_axis": "region",
                "y_axis": "revenue",
                "columns": ["region", "revenue"],
            },
            session_id=5278,
            message_id=123,
            pipeline_summary={"tables_used": ["sales"], "syntax_valid": True},
        )

        assert event["type"] == "final_answer"
        assert event["step_type"] == "final_answer"
        assert event["is_final"] is True
        assert event["response_type"] == "chart"
        assert event["content"] == "Revenue by region"
        assert event["session_id"] == 5278
        assert event["message_id"] == 123

        payload = event["payload"]
        assert payload["data"] == rows
        assert payload["query_result"] == rows
        assert payload["title"] == "Revenue by region"
        assert payload["chart_title"] == "Revenue by region"
        assert payload["x_axis_label"] == "Region"
        assert payload["y_axis_label"] == "Revenue"
        assert payload["available_filters"] == []
        assert payload["session_id"] == 5278
        assert event["pipeline_summary"] == {
            "tables_used": ["sales"],
            "syntax_valid": True,
        }

    def test_answer_payload_has_empty_rows(self):
        event = build_terminal_agent_step(
            content="Here is the answer.",
            response_type="answer",
            payload={
                "content": "Here is the answer.",
                "response": "Here is the answer.",
                "response_type": "answer",
                "sql_query": "",
                "query_result": [],
            },
            session_id=99,
        )

        assert event["response_type"] == "answer"
        assert event["payload"]["data"] == []
        assert event["payload"]["query_result"] == []
        assert event["session_id"] == 99
        assert event["payload"]["session_id"] == 99

    def test_preserves_nlsql_extras(self):
        event = build_terminal_agent_step(
            content="Noted.",
            response_type="answer",
            payload={
                "content": "Noted.",
                "response": "Noted.",
                "response_type": "answer",
                "is_learning": True,
                "learning_type": "table_mapping",
                "extracted_rule": "opportunities → proposals",
                "follow_ups": [],
                "claim_verification": {},
            },
            session_id=1,
            is_learning=True,
            langsmith_run_id="run-abc",
        )

        assert event["is_learning"] is True
        assert event["langsmith_run_id"] == "run-abc"
        assert event["payload"]["learning_type"] == "table_mapping"
        assert event["payload"]["extracted_rule"] == "opportunities → proposals"


    def test_skip_compatible_terminal_shape(self):
        """Skip intercept uses answer terminal with empty rows and session bind."""
        event = build_terminal_agent_step(
            content="Sure, go ahead! What would you like to ask?",
            response_type="answer",
            payload={
                "content": "Sure, go ahead! What would you like to ask?",
                "response": "Sure, go ahead! What would you like to ask?",
                "response_type": "answer",
                "sql_query": "",
                "query_result": [],
                "claim_verification": {},
            },
            session_id=5278,
            message_id=99,
        )

        assert event["is_final"] is True
        assert event["response_type"] == "answer"
        assert event["session_id"] == 5278
        assert event["message_id"] == 99
        assert event["payload"]["session_id"] == 5278
        assert event["payload"]["data"] == []
        assert event["payload"]["query_result"] == []

    def test_complete_event_shape(self):
        event = build_complete_event(
            session_id=5278,
            message_id=123,
            pipeline_summary={"tables_used": ["orders"], "syntax_valid": False},
            langsmith_run_id="run-xyz",
        )

        assert event["type"] == "complete"
        assert event["session_id"] == 5278
        assert event["message_id"] == 123
        assert event["pipeline_summary"] == {
            "tables_used": ["orders"],
            "syntax_valid": False,
        }
        assert event["langsmith_run_id"] == "run-xyz"


class TestProgressWrappers:
    def test_thinking_event_includes_production_fields(self):
        frame = thinking_event("grounding", "Searching tables...")
        event = _parse_sse(frame)

        assert event["type"] == "thinking"
        assert event["node"] == "grounding"
        assert event["title"] == "Identifying tables"
        assert event["phase"] == "investigation"
        assert event["icon"] == "search"
        assert event["status"] == "running"
        assert event["message"] == "Identifying tables"

    def test_thinking_event_unknown_node_falls_back(self):
        frame = thinking_event("custom_node", "Working on it")
        event = _parse_sse(frame)

        assert event["title"] == "Working on it"
        assert event["phase"] == "investigation"
        assert event["icon"] == "loader"

    def test_node_complete_event_includes_production_fields(self):
        frame = node_complete_event(
            "validator",
            {"message": "SQL looks good", "syntax_valid": True},
        )
        event = _parse_sse(frame)

        assert event["type"] == "node_complete"
        assert event["node"] == "validator"
        assert event["title"] == "Checking SQL"
        assert event["phase"] == "sql_generation"
        assert event["icon"] == "check"
        assert event["status"] == "done"
        assert event["summary"] == "Checking SQL"
        assert event["detail"] == "SQL looks good"
        assert event["message"] == "SQL looks good"
        assert event["syntax_valid"] is True


async def _collect_streaming_custom_events(custom_events: list[dict]) -> list[dict]:
    class EventGraph:
        async def astream_events(self, *_args, **_kwargs):
            for item in custom_events:
                yield item

        def get_state(self):
            return MagicMock(values={}, tasks=[])

    graph = EventGraph()
    db = AsyncMock()
    with patch("nlsql.streaming.persist_assistant_turn", new=AsyncMock(return_value=1)):
        frames = [
            frame
            async for frame in stream_graph_events(
                graph=graph,
                graph_input={},
                config={"configurable": {"thread_id": "sess_1"}},
                user_id=1,
                connection_id=1,
                db_session_id=1,
                db=db,
            )
        ]
    return [_parse_sse(frame) for frame in frames if frame.startswith("data: ")]


@pytest.mark.asyncio
async def test_streaming_start_event_emits_production_thinking_shape():
    events = await _collect_streaming_custom_events([
        {
            "event": "on_custom_event",
            "name": "grounding_start",
            "data": {"message": "Searching tables..."},
        },
    ])

    thinking = next(e for e in events if e["type"] == "thinking")
    assert thinking["node"] == "grounding"
    assert thinking["title"] == "Identifying tables"
    assert thinking["phase"] == "investigation"
    assert thinking["icon"] == "search"
    assert thinking["status"] == "running"
    assert thinking["message"] == "Identifying tables"


@pytest.mark.asyncio
async def test_streaming_complete_event_emits_production_node_complete_shape():
    events = await _collect_streaming_custom_events([
        {
            "event": "on_custom_event",
            "name": "validator_complete",
            "data": {"message": "SQL looks good", "syntax_valid": True},
        },
    ])

    complete = next(e for e in events if e["type"] == "node_complete")
    assert complete["node"] == "validator"
    assert complete["title"] == "Checking SQL"
    assert complete["phase"] == "sql_generation"
    assert complete["icon"] == "check"
    assert complete["status"] == "done"
    assert complete["summary"] == "Checking SQL"
    assert complete["detail"] == "SQL looks good"
    assert complete["syntax_valid"] is True


@pytest.mark.asyncio
async def test_streaming_reflection_decision_maps_to_reflection_node():
    events = await _collect_streaming_custom_events([
        {
            "event": "on_custom_event",
            "name": "reflection_decision",
            "data": {"message": "Proceeding", "decision": "proceed"},
        },
    ])

    complete = next(e for e in events if e["type"] == "node_complete")
    assert complete["node"] == "reflection"
    assert complete["title"] == "Reviewing the result"
    assert complete["decision"] == "proceed"


@pytest.mark.asyncio
async def test_streaming_fallback_started_emits_thinking_with_fallback_node():
    events = await _collect_streaming_custom_events([
        {
            "event": "on_custom_event",
            "name": "fallback_started",
            "data": {"trigger": {"code": "JOIN_PATH_NOT_FOUND"}, "clarification_count": 1},
        },
    ])

    thinking = next(e for e in events if e["type"] == "thinking")
    assert thinking["node"] == "fallback"
    assert thinking["title"] == "Trying alternate approach"
    assert thinking["phase"] == "investigation"


@pytest.mark.asyncio
async def test_streaming_sql_from_evidence_start_and_complete():
    events = await _collect_streaming_custom_events([
        {
            "event": "on_custom_event",
            "name": "sql_from_evidence_start",
            "data": {"retry": 0, "outcome": "ready_for_sql"},
        },
        {
            "event": "on_custom_event",
            "name": "sql_from_evidence_complete",
            "data": {"has_sql": True, "retry": 0},
        },
    ])

    thinking = next(e for e in events if e["type"] == "thinking")
    assert thinking["node"] == "sql_from_evidence"
    assert thinking["title"] == "Writing SQL"

    complete = next(e for e in events if e["type"] == "node_complete")
    assert complete["node"] == "sql_from_evidence"
    assert complete["has_sql"] is True


@pytest.mark.asyncio
async def test_streaming_resolves_null_chart_axes_before_emit():
    rows = [
        {"month": "Jan", "revenue": 120},
        {"month": "Feb", "revenue": 140},
    ]

    class EventGraph:
        async def astream_events(self, *_args, **_kwargs):
            return
            yield  # pragma: no cover

        def get_state(self, *_args, **_kwargs):
            return MagicMock(values={
                "query": "monthly job revenue trend",
                "query_result": rows,
                "generated_sql": "SELECT month, revenue FROM jobs",
                "response_type": "chart",
                "chart_spec": {
                    "type": "line",
                    "x_axis": None,
                    "y_axis": None,
                    "title": "Monthly revenue",
                },
                "final_response": "Revenue by month.",
            }, tasks=[])

    db = AsyncMock()
    with patch("nlsql.streaming.persist_assistant_turn", new=AsyncMock(return_value=1)), patch(
        "nlsql.streaming.suggest_follow_ups", new=AsyncMock(return_value=[])
    ):
        frames = [
            frame
            async for frame in stream_graph_events(
                graph=EventGraph(),
                graph_input={"query": "monthly job revenue trend"},
                config={"configurable": {"thread_id": "sess_1"}},
                user_id=1,
                connection_id=1,
                db_session_id=1,
                db=db,
            )
        ]
    events = [_parse_sse(frame) for frame in frames if frame.startswith("data: ")]
    final = next(e for e in events if e.get("type") == "final_answer")
    payload = final["payload"]
    assert payload["x_axis"] == "month"
    assert payload["y_axis"] == "revenue"
    assert payload["x_axis_label"] == "Month"
    assert payload["y_axis_label"] == "Revenue"
    assert payload["plot_type"] == "line"


@pytest.mark.asyncio
async def test_streaming_schema_snapshot_events_passthrough():
    events = await _collect_streaming_custom_events([
        {
            "event": "on_custom_event",
            "name": "schema_snapshot_loading",
            "data": {"snapshot_id": "snap-1"},
        },
        {
            "event": "on_custom_event",
            "name": "schema_snapshot_exporting",
            "data": {"table_count": 42},
        },
        {
            "event": "on_custom_event",
            "name": "schema_snapshot_progress",
            "data": {"exported": 10, "total": 42},
        },
    ])

    passthrough = [e for e in events if e["type"].startswith("schema_snapshot_")]
    assert len(passthrough) == 3
    assert passthrough[0]["type"] == "schema_snapshot_loading"
    assert passthrough[0]["snapshot_id"] == "snap-1"
    assert passthrough[1]["type"] == "schema_snapshot_exporting"
    assert passthrough[2]["type"] == "schema_snapshot_progress"
    assert passthrough[2]["exported"] == 10
