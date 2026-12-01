"""
Quick test to verify pipeline builds without LangGraph state merge errors.
Mocks all external dependencies to avoid import issues.
"""
import pytest
import asyncio
import sys
from unittest.mock import patch, AsyncMock, MagicMock, Mock


# Mock anthropic before any imports
sys.modules['anthropic'] = MagicMock()
sys.modules['langchain_anthropic'] = MagicMock()


@pytest.mark.asyncio
async def test_pipeline_builds_without_state_merge_error():
    """Verify pipeline compiles without 'Can receive only one value per step' error."""
    with patch("services.llm_provider.get_llm_lite") as mock_llm, \
         patch("services.llm_provider.get_llm") as mock_llm2:
        
        mock_llm.return_value = MagicMock()
        mock_llm2.return_value = MagicMock()
        
        from knowledge_base.orchestrator.langgraph_pipeline import build_pipeline
        
        try:
            pipeline = build_pipeline()
            assert pipeline is not None
            print("✓ Pipeline built successfully")
        except Exception as e:
            pytest.fail(f"Pipeline build failed: {e}")


@pytest.mark.asyncio
async def test_pipeline_has_ainvoke():
    """Verify pipeline has ainvoke method for async execution."""
    with patch("services.llm_provider.get_llm_lite") as mock_llm, \
         patch("services.llm_provider.get_llm") as mock_llm2:
        
        mock_llm.return_value = MagicMock()
        mock_llm2.return_value = MagicMock()
        
        from knowledge_base.orchestrator.langgraph_pipeline import build_pipeline
        
        pipeline = build_pipeline()
        assert hasattr(pipeline, 'ainvoke'), "Pipeline missing ainvoke method"
        print("✓ Pipeline has ainvoke method")


@pytest.mark.asyncio
async def test_pipeline_state_structure():
    """Verify pipeline state has correct Annotated fields for parallel merge."""
    with patch("services.llm_provider.get_llm_lite") as mock_llm, \
         patch("services.llm_provider.get_llm") as mock_llm2:
        
        mock_llm.return_value = MagicMock()
        mock_llm2.return_value = MagicMock()
        
        from knowledge_base.orchestrator.langgraph_pipeline import PipelineState
        from typing import get_type_hints, get_args, get_origin
        from typing import Annotated
        
        hints = get_type_hints(PipelineState, include_extras=True)
        
        # Check that parallel agent outputs are Annotated
        parallel_fields = ["constraints", "metrics", "derivedlogic", "businessrules", "rolemappings", "flows"]
        for field in parallel_fields:
            assert field in hints, f"Missing field: {field}"
            field_type = hints[field]
            # Check if it's Annotated
            assert get_origin(field_type) is Annotated, f"Field {field} should be Annotated for parallel merge"
        
        print("✓ Pipeline state structure correct (Annotated fields for parallel merge)")


@pytest.mark.asyncio
async def test_pipeline_nodes_registered():
    """Verify all pipeline nodes are registered."""
    with patch("services.llm_provider.get_llm_lite") as mock_llm, \
         patch("services.llm_provider.get_llm") as mock_llm2:
        
        mock_llm.return_value = MagicMock()
        mock_llm2.return_value = MagicMock()
        
        from knowledge_base.orchestrator.langgraph_pipeline import build_pipeline
        
        pipeline = build_pipeline()
        
        # Get the graph structure
        expected_nodes = [
            "agent0", "agent1", "agent2_structural", "categorical_profiler", "agent2_enricher", "agent3", "graph_builder_temp",
            "table_recommendations", "agent4", "agent5", "agent6", "agent7", "agent8", "agent9",
            "agent10", "agent12",
            "graph_persist_final", "kb_persist_final"
        ]
        
        # Verify pipeline has the structure
        assert pipeline is not None
        graph_nodes = set(pipeline.get_graph().nodes.keys())
        for node in expected_nodes:
            assert node in graph_nodes, f"Missing node in compiled graph: {node}"
        print(f"✓ Pipeline has {len(expected_nodes)} nodes registered including categorical_profiler")


@pytest.mark.asyncio
async def test_parallel_agents_return_partial_state():
    """Verify wrapped parallel agents return only their output key."""
    with patch("services.llm_provider.get_llm_lite") as mock_llm, \
         patch("services.llm_provider.get_llm") as mock_llm2:
        
        mock_llm.return_value = MagicMock()
        mock_llm2.return_value = MagicMock()
        
        from knowledge_base.orchestrator.langgraph_pipeline import _wrap_triggered_agent
        
        # Create a mock agent that returns full state
        async def mock_agent(state):
            return {
                "ddl": state.get("ddl"),
                "sop": state.get("sop"),
                "constraints": [{"id": "c1"}],
                "other_field": "should_not_appear"
            }
        
        # Wrap it
        wrapped = _wrap_triggered_agent(mock_agent, "constraints", "constraints", "Test Agent")
        
        # Create test state
        test_state = {
            "ddl": "CREATE TABLE test (id INT);",
            "sop": "Test",
            "capabilitymap": {"trigger_decisions": {"run_agent4_constraints": True}}
        }
        
        # Call wrapped agent
        result = await wrapped(test_state)
        
        # Verify it returns only the output key
        assert "constraints" in result, "Output key should be present"
        assert "ddl" not in result, "ddl should not be in partial state"
        assert "sop" not in result, "sop should not be in partial state"
        assert "other_field" not in result, "other_field should not be in partial state"
        assert result["constraints"] == [{"id": "c1"}], "constraints should be extracted"
        
        print("✓ Parallel agents return only their output key (correct for LangGraph merge)")


@pytest.mark.asyncio
async def test_sequential_agents_return_full_state():
    """Verify wrapped sequential agents return full state."""
    with patch("services.llm_provider.get_llm_lite") as mock_llm, \
         patch("services.llm_provider.get_llm") as mock_llm2:
        
        mock_llm.return_value = MagicMock()
        mock_llm2.return_value = MagicMock()
        
        from knowledge_base.orchestrator.langgraph_pipeline import _wrap_sequential_agent
        
        # Create a mock agent that returns full state
        async def mock_agent(state):
            state["new_field"] = "added_by_agent"
            return state
        
        # Wrap it
        wrapped = _wrap_sequential_agent(mock_agent, "Test Agent")
        
        # Create test state
        test_state = {
            "ddl": "CREATE TABLE test (id INT);",
            "sop": "Test",
            "existing_field": "value"
        }
        
        # Call wrapped agent
        result = await wrapped(test_state)
        
        # Verify it returns full state
        assert "ddl" in result, "ddl should be in full state"
        assert "sop" in result, "sop should be in full state"
        assert "existing_field" in result, "existing_field should be in full state"
        assert "new_field" in result, "new_field should be in full state"
        
        print("✓ Sequential agents return full state (correct for sequential flow)")


@pytest.mark.asyncio
async def test_sequential_wrapper_accepts_synchronous_agent():
    from knowledge_base.orchestrator.langgraph_pipeline import _wrap_sequential_agent

    def mock_agent(state):
        return {**state, "sync_agent_completed": True}

    wrapped = _wrap_sequential_agent(mock_agent, "Sync Agent")
    result = await wrapped({"ddl": "SELECT 1"})

    assert result["sync_agent_completed"] is True


@pytest.mark.asyncio
async def test_sequential_wrapper_awaits_sync_callable_returning_coroutine():
    from knowledge_base.orchestrator.langgraph_pipeline import _wrap_sequential_agent

    async def async_result(state):
        return {**state, "awaitable_completed": True}

    def mock_agent(state):
        return async_result(state)

    wrapped = _wrap_sequential_agent(mock_agent, "Awaitable Agent")
    result = await wrapped({"ddl": "SELECT 1"})

    assert result["awaitable_completed"] is True


@pytest.mark.asyncio
async def test_sequential_wrapper_strips_foreign_accumulators():
    from knowledge_base.orchestrator.langgraph_pipeline import _wrap_sequential_agent

    async def mock_agent10(state):
        return {
            **state,
            "kpis": [{"id": "k1"}],
            "rolemappings": list(state.get("rolemappings") or []),
            "flows": list(state.get("flows") or []),
        }

    wrapped = _wrap_sequential_agent(mock_agent10, "Agent10", own_accumulator_keys=("kpis",))
    result = await wrapped({
        "ddl": "SELECT 1",
        "rolemappings": [{"id": "r1"}],
        "flows": [{"id": "f1"}],
        "kpis": [],
    })

    assert result["kpis"] == [{"id": "k1"}]
    assert "rolemappings" not in result
    assert "flows" not in result
    assert result["ddl"] == "SELECT 1"


@pytest.mark.asyncio
async def test_timed_node_accepts_synchronous_progress_callback():
    from knowledge_base.orchestrator.langgraph_pipeline import _timed_node

    events = []

    def callback(event):
        events.append(event)

    async def mock_node(state):
        return {"ok": True}

    wrapped = _timed_node(mock_node, "test_node")
    result = await wrapped({"_progress_callback": callback})

    assert result["ok"] is True
    assert [event["event"] for event in events] == ["agent_start", "agent_complete"]


@pytest.mark.asyncio
async def test_timed_node_wrapper():
    """Verify timed node wrapper records timing."""
    with patch("services.llm_provider.get_llm_lite") as mock_llm, \
         patch("services.llm_provider.get_llm") as mock_llm2:
        
        mock_llm.return_value = MagicMock()
        mock_llm2.return_value = MagicMock()
        
        from knowledge_base.orchestrator.langgraph_pipeline import _timed_node
        import asyncio
        
        # Create a mock async function
        async def mock_node(state):
            await asyncio.sleep(0.01)  # Small delay
            return {"test": "result", "_agent_timings": {}}
        
        # Wrap it
        wrapped = _timed_node(mock_node, "test_node")
        
        # Call wrapped node
        result = await wrapped({})
        
        # Verify timing was recorded
        assert "_agent_timings" in result, "Timing should be recorded"
        assert "test_node" in result["_agent_timings"], "Node name should be in timings"
        assert result["_agent_timings"]["test_node"] > 0, "Timing should be positive"
        
        print(f"✓ Timed node wrapper records timing ({result['_agent_timings']['test_node']:.3f}s)")


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
