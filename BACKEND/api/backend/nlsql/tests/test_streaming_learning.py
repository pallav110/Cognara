"""Tests for learning metadata in nlsql SSE final_answer events."""
import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

pytestmark = pytest.mark.asyncio


async def _collect_sse(events):
    out = []
    async for chunk in events:
        if chunk.startswith("data: "):
            out.append(json.loads(chunk[6:].strip()))
    return out


class TestStreamingLearningMetadata:
    async def test_final_answer_includes_learning_fields(self):
        from nlsql.streaming import stream_graph_events

        final_state = {
            "query": "when I say opportunities, use proposals",
            "final_response": "Noted — pending admin review.",
            "response_type": "answer",
            "generated_sql": "",
            "query_result": [],
            "intent_classification": {
                "intent": "learning",
                "is_learning": True,
            },
            "extracted_rule": "opportunities → proposals",
            "learning_type": "table_mapping",
        }

        graph = MagicMock()

        async def _empty_stream(*_a, **_kw):
            if False:
                yield None

        graph.astream_events = _empty_stream
        graph.get_state.return_value = MagicMock(values=final_state)

        config = {"configurable": {"thread_id": "sess_1"}}
        db = AsyncMock()

        persist_mock = AsyncMock(return_value=123)
        follow_up_mock = AsyncMock(return_value=[{
            "label": "Review pending rules",
            "query": "Show pending rules",
            "kind": "suggested",
        }])
        with patch("nlsql.streaming.persist_assistant_turn", new=persist_mock), \
             patch("nlsql.streaming.suggest_follow_ups", new=follow_up_mock):
            events = await _collect_sse(
                stream_graph_events(
                    graph=graph,
                    graph_input={},
                    config=config,
                    user_id=1,
                    connection_id=1,
                    db_session_id=1,
                    db=db,
                )
            )

        final = next(
            e for e in events
            if e.get("type") == "final_answer" or e.get("step_type") == "final_answer"
        )
        assert final["is_final"] is True
        assert final["message_id"] == 123
        assert final["session_id"] == 1
        assert final["payload"]["session_id"] == 1
        assert final["is_learning"] is True
        assert final["payload"]["is_learning"] is True
        assert final["payload"]["learning_type"] == "table_mapping"
        assert final["payload"]["extracted_rule"] == "opportunities → proposals"
        assert final["payload"]["content"].startswith("Noted — pending admin review.")
        assert "Should I help you with any of these?" in final["payload"]["content"]
        assert final["payload"]["data"] == final["payload"]["query_result"]

        complete = next(e for e in events if e.get("type") == "complete")
        assert complete["session_id"] == 1
        assert "pipeline_summary" in complete
