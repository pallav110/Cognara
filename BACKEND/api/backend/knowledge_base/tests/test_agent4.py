"""
Tests for Agent 4 — Constraint Extractor.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.agents.agent4_constraints import agent4_constraints
from knowledge_base.models.agent_outputs import ConstraintItem, ConstraintOutput

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

COLUMNS = [
    {"column_id": "orders.status", "table": "orders", "column": "status", "datatype": "varchar(20)", "nullable": True, "is_primary": False, "is_foreign": False, "is_identifier": False, "is_metric": False, "is_temporal": False},
    {"column_id": "orders.total_amount", "table": "orders", "column": "total_amount", "datatype": "decimal(10,2)", "nullable": True, "is_primary": False, "is_foreign": False, "is_identifier": False, "is_metric": True, "is_temporal": False},
    {"column_id": "orders.customer_id", "table": "orders", "column": "customer_id", "datatype": "int", "nullable": False, "is_primary": False, "is_foreign": True, "is_identifier": True, "is_metric": False, "is_temporal": False},
    {"column_id": "customers.customer_id", "table": "customers", "column": "customer_id", "datatype": "int", "nullable": False, "is_primary": True, "is_foreign": False, "is_identifier": True, "is_metric": False, "is_temporal": False},
]

SOP = """
Orders must have a valid customer assigned (customer_id is required).
The total_amount cannot be negative.
Order status must be one of: pending, approved, completed, cancelled.
"""

TRIGGERED_STATE = {
    "sop": SOP,
    "columns": COLUMNS,
    "capabilitymap": {
        "trigger_decisions": {"run_agent4_constraints": True}
    },
}

NOT_TRIGGERED_STATE = {
    "sop": SOP,
    "columns": COLUMNS,
    "capabilitymap": {
        "trigger_decisions": {"run_agent4_constraints": False}
    },
}


def _mock_llm(content: str):
    """Build a mock satisfying the structured-output contract:
    get_llm_lite() -> llm; llm.with_structured_output(X) -> runnable;
    runnable.ainvoke(prompt) -> ConstraintOutput instance."""
    text = content.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    items = json.loads(text) if text else []
    output = ConstraintOutput(items=[ConstraintItem(**it) for it in items])
    runnable = MagicMock()
    runnable.ainvoke = AsyncMock(return_value=output)
    llm = MagicMock()
    llm.with_structured_output = MagicMock(return_value=runnable)
    return llm


def _run(state, llm_content=None):
    if llm_content is not None:
        with patch("knowledge_base.utils.llm_provider.get_llm_lite",
                   return_value=_mock_llm(llm_content)):
            return asyncio.run(agent4_constraints(dict(state)))
    return asyncio.run(agent4_constraints(dict(state)))


# ---------------------------------------------------------------------------
# Trigger gate
# ---------------------------------------------------------------------------

class TestTriggerGate:

    def test_not_triggered_returns_empty_constraints(self):
        state = _run(NOT_TRIGGERED_STATE)
        assert state["constraints"] == []

    def test_no_sop_returns_empty_constraints(self):
        s = {**TRIGGERED_STATE, "sop": ""}
        state = _run(s)
        assert state["constraints"] == []

    def test_no_capabilitymap_still_runs(self):
        # Default: trigger=True when capabilitymap absent
        llm_out = json.dumps([{
            "description": "status must be active",
            "table": "orders", "column": "status",
            "operator": "=", "values": ["active"],
            "sql_fragment": "status = 'active'", "confidence": 0.8
        }])
        s = {"sop": SOP, "columns": COLUMNS}
        state = _run(s, llm_content=llm_out)
        assert "constraints" in state


# ---------------------------------------------------------------------------
# Constraint extraction
# ---------------------------------------------------------------------------

class TestConstraintExtraction:

    def test_constraints_list_returned(self):
        llm_out = json.dumps([{
            "description": "total_amount cannot be negative",
            "table": "orders", "column": "total_amount",
            "operator": ">=", "values": ["0"],
            "sql_fragment": "total_amount >= 0", "confidence": 0.85
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert isinstance(state["constraints"], list)
        assert len(state["constraints"]) == 1

    def test_constraint_has_required_fields(self):
        llm_out = json.dumps([{
            "description": "status must be active",
            "table": "orders", "column": "status",
            "operator": "=", "values": ["active"],
            "sql_fragment": "status = 'active'", "confidence": 0.8
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        c = state["constraints"][0]
        # Universal KB record fields
        for field in ("id", "type", "sourceagent", "version", "structureddata", 
                      "embeddingtext", "metadata", "createdat", "error", "inputhash", 
                      "status", "confidence", "fallbackused"):
            assert field in c, f"Missing field: {field}"
        # Nested structureddata fields
        for field in ("table", "column", "operator", "values", "description", "bound"):
            assert field in c["structureddata"], f"Missing structureddata field: {field}"

    def test_type_is_constraint(self):
        llm_out = json.dumps([{
            "description": "x", "table": "orders", "column": "status",
            "operator": "=", "values": [], "sql_fragment": None, "confidence": 0.7
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["constraints"][0]["type"] == "constraint"

    def test_source_agent_is_agent4(self):
        llm_out = json.dumps([{
            "description": "x", "table": "orders", "column": "status",
            "operator": "=", "values": [], "sql_fragment": None, "confidence": 0.7
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["constraints"][0]["sourceagent"] == "agent4"

    def test_confidence_clamped(self):
        llm_out = json.dumps([{
            "description": "x", "table": "orders", "column": "status",
            "operator": "=", "values": [], "sql_fragment": None, "confidence": 99.0
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["constraints"][0]["confidence"] <= 1.0

    def test_invalid_operator_normalized(self):
        llm_out = json.dumps([{
            "description": "x", "table": "orders", "column": "status",
            "operator": "INVALID_OP", "values": [], "sql_fragment": None, "confidence": 0.7
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["constraints"][0]["structureddata"]["operator"] == "="

    def test_empty_llm_response_returns_empty(self):
        state = _run(TRIGGERED_STATE, llm_content="[]")
        assert state["constraints"] == []

    def test_llm_failure_returns_empty(self):
        runnable = MagicMock()
        runnable.ainvoke = AsyncMock(side_effect=Exception("timeout"))
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=runnable)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite",
                   return_value=mock_llm):
            state = asyncio.run(agent4_constraints(dict(TRIGGERED_STATE)))
        assert state["constraints"] == []

    def test_markdown_fence_stripped(self):
        llm_out = "```json\n" + json.dumps([{
            "description": "x", "table": "orders", "column": "status",
            "operator": "=", "values": [], "sql_fragment": None, "confidence": 0.7
        }]) + "\n```"
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert len(state["constraints"]) == 1


# ---------------------------------------------------------------------------
# Binding
# ---------------------------------------------------------------------------

class TestConstraintBinding:

    def test_known_table_column_is_bound(self):
        llm_out = json.dumps([{
            "description": "status must be active",
            "table": "orders", "column": "status",
            "operator": "=", "values": ["active"],
            "sql_fragment": None, "confidence": 0.8
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        c = state["constraints"][0]
        assert c["structureddata"]["bound"] is True
        assert c.get("reviewrequired", False) is False
        assert c["structureddata"]["column_id"] == "orders.status"

    def test_unknown_column_is_unbound(self):
        llm_out = json.dumps([{
            "description": "ghost_col must be set",
            "table": "orders", "column": "ghost_col",
            "operator": "IS NOT NULL", "values": [],
            "sql_fragment": None, "confidence": 0.6
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        c = state["constraints"][0]
        assert c["structureddata"]["bound"] is False
        assert c["reviewrequired"] is True
        assert c["structureddata"]["column_id"] is None

    def test_unbound_flagged_for_review(self):
        llm_out = json.dumps([{
            "description": "x", "table": "orders", "column": "ghost_col",
            "operator": "=", "values": [], "sql_fragment": None, "confidence": 0.6
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["constraints"][0]["reviewrequired"] is True

    def test_bound_not_flagged_for_review(self):
        llm_out = json.dumps([{
            "description": "status must be active",
            "table": "orders", "column": "status",
            "operator": "=", "values": ["active"],
            "sql_fragment": None, "confidence": 0.8
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["constraints"][0].get("reviewrequired", False) is False

    def test_null_table_is_unbound(self):
        llm_out = json.dumps([{
            "description": "some rule", "table": None, "column": None,
            "operator": "=", "values": [], "sql_fragment": None, "confidence": 0.5
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["constraints"][0]["structureddata"]["bound"] is False

    def test_multiple_constraints_mixed_binding(self):
        llm_out = json.dumps([
            {"description": "status bound", "table": "orders", "column": "status",
             "operator": "=", "values": ["active"], "sql_fragment": None, "confidence": 0.8},
            {"description": "ghost unbound", "table": "orders", "column": "ghost",
             "operator": "=", "values": [], "sql_fragment": None, "confidence": 0.5},
        ])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert len(state["constraints"]) == 2
        bound = [c for c in state["constraints"] if c["structureddata"]["bound"]]
        unbound = [c for c in state["constraints"] if not c["structureddata"]["bound"]]
        assert len(bound) == 1
        assert len(unbound) == 1
