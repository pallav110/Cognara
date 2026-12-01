"""Tests for Agent 9 — Flow Extractor."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from knowledge_base.agents.agent9_flows import agent9_flows
from knowledge_base.models.agent_outputs import FlowsOutput, FlowItem, FlowStage


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_columns():
    return [
        {"column_id": "claims.claim_status", "table": "claims", "column": "claim_status",
         "datatype": "varchar(20)", "nullable": True, "is_primary": False, "is_foreign": False,
         "is_identifier": False, "is_metric": False, "is_temporal": False,
         "aggregation": "NONE", "null_handling": "COALESCE"},
        {"column_id": "claims.submitted_at", "table": "claims", "column": "submitted_at",
         "datatype": "datetime", "nullable": True, "is_primary": False, "is_foreign": False,
         "is_identifier": False, "is_metric": False, "is_temporal": True,
         "aggregation": "NONE", "null_handling": "COALESCE"},
    ]


def _make_state(sop="", columns=None):
    return {
        "sop": sop,
        "columns": columns or _make_columns(),
        "capabilitymap": {"trigger_decisions": {"run_agent9_flows": True}},
    }


def _make_llm_mock(pydantic_return):
    runnable = MagicMock()
    runnable.ainvoke = AsyncMock(return_value=pydantic_return)
    llm = MagicMock()
    llm.with_structured_output = MagicMock(return_value=runnable)
    return llm


def _make_llm_error_mock(exc):
    runnable = MagicMock()
    runnable.ainvoke = AsyncMock(side_effect=exc)
    llm = MagicMock()
    llm.with_structured_output = MagicMock(return_value=runnable)
    return llm


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_llm_failure_returns_empty():
    state = _make_state(sop="Claims go through SUBMITTED -> REVIEW -> APPROVED or REJECTED")
    llm = _make_llm_error_mock(RuntimeError("no llm"))
    with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
        result = asyncio.run(agent9_flows(state))
    assert result["flows"] == []


def test_valid_flow_normalized():
    """LLM returns a valid flow — should be normalized correctly."""
    result_model = FlowsOutput(items=[FlowItem(
        flow_name="claim_lifecycle",
        description="Claim processing from submission to resolution",
        stages=[
            FlowStage(order=1, name="SUBMITTED", description="Claim received",
                      is_terminal=False, column_hint="claims.claim_status"),
            FlowStage(order=2, name="REVIEW", description="Under review",
                      is_terminal=False, column_hint=None),
            FlowStage(order=3, name="APPROVED", description="Claim approved",
                      is_terminal=True, column_hint="claims.claim_status"),
        ],
        terminal_states=["APPROVED", "REJECTED"],
        primary_table="claims",
        status_column="claims.claim_status",
        confidence=0.85,
    )])
    llm = _make_llm_mock(result_model)
    state = _make_state(sop="Claims go through SUBMITTED -> REVIEW -> APPROVED or REJECTED")
    with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
        result = asyncio.run(agent9_flows(state))

    flows = result["flows"]
    assert len(flows) == 1
    f = flows[0]
    assert f["type"] == "flow"
    assert f["sourceagent"] == "agent9"
    assert f["structureddata"]["flow_name"] == "claim_lifecycle"
    assert f["structureddata"]["stage_count"] == 3
    assert f["structureddata"]["stages"][0]["order"] == 1  # sorted by order
    assert f["structureddata"]["stages"][2]["is_terminal"] is True
    assert f["structureddata"]["terminal_states"] == ["APPROVED", "REJECTED"]
    assert f["structureddata"]["primary_table_bound"] is True
    assert f["structureddata"]["status_column"] == "claims.claim_status"
    assert f["structureddata"]["has_schema_binding"] is True
    assert f.get("reviewrequired", False) is False
    assert f["confidence"] == 0.85


def test_unbound_column_hint_cleared():
    """Column hints not in schema should be set to None."""
    result_model = FlowsOutput(items=[FlowItem(
        flow_name="approval_flow",
        description="Approval process",
        stages=[
            FlowStage(order=1, name="PENDING", description="Waiting", is_terminal=False,
                      column_hint="nonexistent.column")
        ],
        terminal_states=["DONE"],
        primary_table=None,
        status_column=None,
        confidence=0.6,
    )])
    llm = _make_llm_mock(result_model)
    state = _make_state(sop="Approval flow")
    with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
        result = asyncio.run(agent9_flows(state))

    flows = result["flows"]
    assert len(flows) == 1
    assert flows[0]["structureddata"]["stages"][0]["column_hint"] is None
    assert flows[0]["structureddata"]["stages"][0]["column_hint_bound"] is False
    assert flows[0].get("reviewrequired", False) is True  # no schema binding


def test_stages_sorted_by_order():
    """Stages should be sorted by order field regardless of LLM output order."""
    result_model = FlowsOutput(items=[FlowItem(
        flow_name="test_flow",
        description="test",
        stages=[
            FlowStage(order=3, name="DONE", description="", is_terminal=True, column_hint=None),
            FlowStage(order=1, name="START", description="", is_terminal=False, column_hint=None),
            FlowStage(order=2, name="MIDDLE", description="", is_terminal=False, column_hint=None),
        ],
        terminal_states=["DONE"],
        primary_table=None,
        status_column=None,
        confidence=0.7,
    )])
    llm = _make_llm_mock(result_model)
    state = _make_state(sop="test flow")
    with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
        result = asyncio.run(agent9_flows(state))

    stages = result["flows"][0]["structureddata"]["stages"]
    assert [s["name"] for s in stages] == ["START", "MIDDLE", "DONE"]


def test_uses_structured_output_and_ainvoke():
    """Agent 9 must use the structured-output API (with_structured_output + ainvoke)."""
    result_model = FlowsOutput(items=[])
    llm = _make_llm_mock(result_model)
    state = _make_state(sop="Claims go through SUBMITTED -> REVIEW -> APPROVED or REJECTED")
    with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
        asyncio.run(agent9_flows(state))
    llm.with_structured_output.assert_called_once()
    runnable = llm.with_structured_output.return_value
    runnable.ainvoke.assert_called()
