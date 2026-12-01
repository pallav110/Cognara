import pytest
from unittest.mock import AsyncMock, MagicMock

from nlsql.graph import _route_after_supervisor
from nlsql.router import drop_thread_checkpoint
from nlsql.supervisor.graph import _route_after_conflict


@pytest.mark.asyncio
async def test_drop_thread_checkpoint_calls_adelete_thread():
    saver = MagicMock()
    saver.adelete_thread = AsyncMock()
    graph = MagicMock()
    graph.checkpointer = saver
    await drop_thread_checkpoint(graph, {"configurable": {"thread_id": "sess_9"}})
    saver.adelete_thread.assert_awaited_once_with("sess_9")


def test_conflict_terminal_miss_ends_supervisor():
    assert _route_after_conflict({
        "final_response": "I found vendors, but I could not map that filter.",
        "generated_sql": "",
    }) == "end"
    assert _route_after_conflict({"final_response": "", "generated_sql": ""}) == "grounding"


def test_supervisor_terminal_miss_ends_outer_graph_when_mode_off(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MODE", "off")
    assert _route_after_supervisor({
        "final_response": "I found possible data sources.",
        "generated_sql": "",
    }) == "end"
    assert _route_after_supervisor({
        "final_response": "",
        "generated_sql": "SELECT 1",
    }) == "validator"
