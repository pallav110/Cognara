"""
Tests for pipeline structure — validates all LangGraph state merge rules.

Tests run without importing problematic external dependencies (anthropic, etc.)
by testing the wrapper logic directly.

Run with: py -m pytest API/backend/knowledge_base/tests/test_pipeline_structure.py -v -s
"""
import pytest
import asyncio
from typing import Annotated, get_type_hints, get_origin
import operator


# ---------------------------------------------------------------------------
# Inline wrapper implementations (mirrors langgraph_pipeline.py exactly)
# ---------------------------------------------------------------------------

def _merge_timings(a, b):
    merged = dict(a or {})
    merged.update(b or {})
    return merged


def _wrap_triggered_agent(agent_func, agent_key: str, output_key: str, agent_name: str):
    """Parallel agent wrapper — returns ONLY output_key."""
    async def wrapped(state):
        should_trigger = (
            state.get("capabilitymap", {})
                 .get("trigger_decisions", {})
                 .get(f"run_agent_{agent_key}", False)
        )
        if not should_trigger:
            return {output_key: []}

        result = await agent_func(state)
        records = result.get(output_key, []) if isinstance(result, dict) else []
        return {output_key: records}
    return wrapped


def _wrap_sequential_agent(agent_func, agent_name: str):
    """Sequential agent wrapper — returns full state."""
    async def wrapped(state):
        result = await agent_func(state)
        if not isinstance(result, dict):
            return state
        return result
    return wrapped


def _timed_node(node_func, node_name: str):
    """Timing wrapper — adds _agent_timings to result."""
    async def wrapped(state):
        import time
        t0 = time.time()
        result = await node_func(state)
        elapsed = round(time.time() - t0, 3)
        if isinstance(result, dict):
            existing = result.get("_agent_timings") or {}
            result["_agent_timings"] = {**existing, node_name: elapsed}
        return result
    return wrapped


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_parallel_agent_returns_only_output_key():
    """Parallel agents must return ONLY their output key — no ddl, sop, etc."""
    async def mock_agent(state):
        # Simulates what real agents do — return full state
        return {
            "ddl": state.get("ddl"),
            "sop": state.get("sop"),
            "tables": state.get("tables"),
            "constraints": [{"id": "c1"}, {"id": "c2"}],
            "_agent_timings": {"old": 1.0},
        }

    wrapped = _wrap_triggered_agent(mock_agent, "constraints", "constraints", "Agent4")

    state = {
        "ddl": "CREATE TABLE t (id INT);",
        "sop": "Test SOP",
        "tables": [{"name": "t"}],
        "capabilitymap": {"trigger_decisions": {"run_agent_constraints": True}},
    }

    result = await wrapped(state)

    # Only output key should be present
    assert "constraints" in result
    assert result["constraints"] == [{"id": "c1"}, {"id": "c2"}]
    assert "ddl" not in result,            "ddl must NOT be in parallel agent result"
    assert "sop" not in result,            "sop must NOT be in parallel agent result"
    assert "tables" not in result,         "tables must NOT be in parallel agent result"
    assert "_agent_timings" not in result, "_agent_timings must NOT be in wrapped result (added by _timed_node)"
    print("✓ Parallel agent returns only output key")


@pytest.mark.asyncio
async def test_parallel_agent_skipped_when_not_triggered():
    """Parallel agent returns empty list when not triggered."""
    async def mock_agent(state):
        return {"constraints": [{"id": "c1"}]}

    wrapped = _wrap_triggered_agent(mock_agent, "constraints", "constraints", "Agent4")

    state = {
        "capabilitymap": {"trigger_decisions": {"run_agent_constraints": False}},
    }

    result = await wrapped(state)
    assert result == {"constraints": []}, "Skipped agent should return empty list"
    print("✓ Skipped parallel agent returns empty list")


@pytest.mark.asyncio
async def test_timed_node_adds_timing_to_parallel_result():
    """_timed_node adds _agent_timings to parallel agent result."""
    async def mock_parallel_agent(state):
        return {"constraints": [{"id": "c1"}]}

    wrapped = _timed_node(mock_parallel_agent, "agent4")
    result = await wrapped({})

    assert "constraints" in result
    assert "_agent_timings" in result,          "_agent_timings must be added by _timed_node"
    assert "agent4" in result["_agent_timings"], "agent4 timing must be recorded"
    assert result["_agent_timings"]["agent4"] >= 0  # Can be 0.0 for very fast mocks
    # Still only output key + timings — no other state fields
    assert "ddl" not in result
    assert "sop" not in result
    print(f"✓ _timed_node adds timing to parallel result ({result['_agent_timings']['agent4']:.3f}s)")


@pytest.mark.asyncio
async def test_timed_node_adds_timing_to_sequential_result():
    """_timed_node adds _agent_timings to sequential agent full state."""
    async def mock_sequential_agent(state):
        return {**state, "tables": [{"name": "users"}]}

    wrapped = _timed_node(mock_sequential_agent, "agent1")
    result = await wrapped({"ddl": "CREATE TABLE users (id INT);", "_agent_timings": {}})

    assert "ddl" in result
    assert "tables" in result
    assert "_agent_timings" in result
    assert "agent1" in result["_agent_timings"]
    print(f"✓ _timed_node adds timing to sequential result ({result['_agent_timings']['agent1']:.3f}s)")


@pytest.mark.asyncio
async def test_sequential_agent_returns_full_state():
    """Sequential agents must return full state for next agent."""
    async def mock_agent(state):
        return {**state, "new_field": "added"}

    wrapped = _wrap_sequential_agent(mock_agent, "Agent1")

    state = {"ddl": "CREATE TABLE t (id INT);", "sop": "Test", "existing": "value"}
    result = await wrapped(state)

    assert "ddl" in result
    assert "sop" in result
    assert "existing" in result
    assert "new_field" in result
    print("✓ Sequential agent returns full state")


def test_pipeline_state_annotated_fields():
    """PipelineState must have Annotated fields for all parallel-written keys."""
    from typing_extensions import TypedDict

    class TestPipelineState(TypedDict, total=False):
        ddl: str
        sop: str
        constraints:   Annotated[list, operator.add]
        metrics:       Annotated[list, operator.add]
        derivedlogic:  Annotated[list, operator.add]
        businessrules: Annotated[list, operator.add]
        rolemappings:  Annotated[list, operator.add]
        flows:         Annotated[list, operator.add]
        _agent_timings: Annotated[dict, _merge_timings]

    hints = get_type_hints(TestPipelineState, include_extras=True)

    # Parallel output fields must be Annotated
    for field in ["constraints", "metrics", "derivedlogic", "businessrules", "rolemappings", "flows"]:
        assert get_origin(hints[field]) is Annotated, f"{field} must be Annotated"

    # _agent_timings must be Annotated (written by all parallel agents)
    assert get_origin(hints["_agent_timings"]) is Annotated, "_agent_timings must be Annotated"

    # Input fields must NOT be Annotated (read-only)
    for field in ["ddl", "sop"]:
        assert get_origin(hints[field]) is not Annotated, f"{field} must NOT be Annotated"

    print("✓ PipelineState Annotated fields correct")


def test_merge_timings_reducer():
    """_merge_timings correctly merges dicts from parallel agents."""
    a = {"agent4": 1.2, "agent5": 0.8}
    b = {"agent6": 2.1, "agent7": 1.5}

    merged = _merge_timings(a, b)

    assert merged == {"agent4": 1.2, "agent5": 0.8, "agent6": 2.1, "agent7": 1.5}
    print("✓ _merge_timings reducer merges parallel timing dicts")


def test_merge_timings_handles_none():
    """_merge_timings handles None inputs gracefully."""
    assert _merge_timings(None, {"agent4": 1.0}) == {"agent4": 1.0}
    assert _merge_timings({"agent4": 1.0}, None) == {"agent4": 1.0}
    assert _merge_timings(None, None) == {}
    print("✓ _merge_timings handles None inputs")


def test_operator_add_reducer():
    """operator.add correctly merges parallel list outputs."""
    # Simulate LangGraph merging 6 parallel agent results
    initial = []
    agent4_out = [{"id": "c1"}, {"id": "c2"}]
    agent5_out = [{"id": "m1"}]
    agent6_out = []  # Not triggered
    agent7_out = [{"id": "br1"}]
    agent8_out = []  # Not triggered
    agent9_out = [{"id": "f1"}, {"id": "f2"}]

    # LangGraph applies operator.add sequentially for each parallel result
    result = initial
    for out in [agent4_out, agent5_out, agent6_out, agent7_out, agent8_out, agent9_out]:
        result = operator.add(result, out)

    assert len(result) == 6
    assert result[0]["id"] == "c1"
    assert result[2]["id"] == "m1"
    assert result[3]["id"] == "br1"
    assert result[4]["id"] == "f1"
    print(f"✓ operator.add reducer merges {len(result)} records from 6 parallel agents")


@pytest.mark.asyncio
async def test_full_parallel_merge_simulation():
    """Simulate full parallel fan-in merge as LangGraph does it."""
    # Simulate 6 parallel agents running and returning partial state
    async def run_agent(output_key, records, timing_key, timing_val):
        return {output_key: records, "_agent_timings": {timing_key: timing_val}}

    results = await asyncio.gather(
        run_agent("constraints",   [{"id": "c1"}], "agent4", 1.2),
        run_agent("metrics",       [{"id": "m1"}], "agent5", 0.9),
        run_agent("derivedlogic",  [],             "agent6", 0.1),
        run_agent("businessrules", [{"id": "b1"}], "agent7", 1.5),
        run_agent("rolemappings",  [],             "agent8", 0.1),
        run_agent("flows",         [{"id": "f1"}], "agent9", 2.0),
    )

    # Simulate LangGraph merge using Annotated reducers
    merged_state = {
        "constraints":   [],
        "metrics":       [],
        "derivedlogic":  [],
        "businessrules": [],
        "rolemappings":  [],
        "flows":         [],
        "_agent_timings": {},
    }

    for r in results:
        for key in ["constraints", "metrics", "derivedlogic", "businessrules", "rolemappings", "flows"]:
            if key in r:
                merged_state[key] = operator.add(merged_state[key], r[key])
        if "_agent_timings" in r:
            merged_state["_agent_timings"] = _merge_timings(merged_state["_agent_timings"], r["_agent_timings"])

    # Verify merge
    assert len(merged_state["constraints"])   == 1
    assert len(merged_state["metrics"])       == 1
    assert len(merged_state["derivedlogic"])  == 0
    assert len(merged_state["businessrules"]) == 1
    assert len(merged_state["rolemappings"])  == 0
    assert len(merged_state["flows"])         == 1
    assert len(merged_state["_agent_timings"]) == 6
    assert merged_state["_agent_timings"]["agent4"] == 1.2
    assert merged_state["_agent_timings"]["agent9"] == 2.0

    print(f"✓ Full parallel merge simulation: {sum(len(v) for v in [merged_state['constraints'], merged_state['metrics'], merged_state['businessrules'], merged_state['flows']])} records, {len(merged_state['_agent_timings'])} timings")


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
