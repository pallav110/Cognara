"""
Tests for Agent 6 — Derived Logic Extractor.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.agents.agent6_derived_logic import agent6_derived_logic
from knowledge_base.models.agent_outputs import DerivedLogicItem, DerivedLogicOutput

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

COLUMNS = [
    {"column_id": "orders.total_amount", "table": "orders", "column": "total_amount", "datatype": "decimal(10,2)", "nullable": True, "is_primary": False, "is_foreign": False, "is_identifier": False, "is_metric": True, "is_temporal": False},
    {"column_id": "orders.status", "table": "orders", "column": "status", "datatype": "varchar(20)", "nullable": True, "is_primary": False, "is_foreign": False, "is_identifier": False, "is_metric": False, "is_temporal": False},
    {"column_id": "orders.order_date", "table": "orders", "column": "order_date", "datatype": "date", "nullable": False, "is_primary": False, "is_foreign": False, "is_identifier": False, "is_metric": False, "is_temporal": True},
]

SOP = """
An order is classified as high value if total_amount exceeds 10000.
Orders are overdue if order_date is more than 30 days ago and status is not completed.
"""

TRIGGERED_STATE = {
    "sop": SOP,
    "columns": COLUMNS,
    "capabilitymap": {"trigger_decisions": {"run_agent6_derived_logic": True}},
}

NOT_TRIGGERED_STATE = {
    "sop": SOP,
    "columns": COLUMNS,
    "capabilitymap": {"trigger_decisions": {"run_agent6_derived_logic": False}},
}


def _mock_llm(content: str):
    """Build a mock satisfying the structured-output contract:
    get_llm_lite() -> llm; llm.with_structured_output(X) -> runnable;
    runnable.ainvoke(prompt) -> DerivedLogicOutput instance."""
    text = content.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    items = json.loads(text) if text else []
    output = DerivedLogicOutput(items=[DerivedLogicItem(**it) for it in items])
    runnable = MagicMock()
    runnable.ainvoke = AsyncMock(return_value=output)
    llm = MagicMock()
    llm.with_structured_output = MagicMock(return_value=runnable)
    return llm


def _run(state, llm_content=None):
    if llm_content is not None:
        with patch("knowledge_base.utils.llm_provider.get_llm_lite",
                   return_value=_mock_llm(llm_content)):
            return asyncio.run(agent6_derived_logic(dict(state)))
    return asyncio.run(agent6_derived_logic(dict(state)))


# ---------------------------------------------------------------------------
# Trigger gate
# ---------------------------------------------------------------------------

class TestTriggerGate:

    def test_not_triggered_returns_empty(self):
        state = _run(NOT_TRIGGERED_STATE)
        assert state["derivedlogic"] == []

    def test_no_sop_returns_empty(self):
        s = {**TRIGGERED_STATE, "sop": ""}
        state = _run(s)
        assert state["derivedlogic"] == []

    def test_no_capabilitymap_still_runs(self):
        llm_out = json.dumps([{
            "logic_id": "high_value", "description": "high value order",
            "sql_case_when": "CASE WHEN total_amount > 10000 THEN 'high' ELSE 'standard' END",
            "affected_columns": ["orders.total_amount"],
            "output_column": None, "unresolved_references": [], "confidence": 0.85
        }])
        s = {"sop": SOP, "columns": COLUMNS}
        state = _run(s, llm_content=llm_out)
        assert "derivedlogic" in state


# ---------------------------------------------------------------------------
# Extraction and normalization
# ---------------------------------------------------------------------------

class TestDerivedLogicExtraction:

    def test_records_returned(self):
        llm_out = json.dumps([{
            "logic_id": "high_value", "description": "high value classification",
            "sql_case_when": "CASE WHEN total_amount > 10000 THEN 'high' ELSE 'standard' END",
            "affected_columns": ["orders.total_amount"],
            "output_column": None, "unresolved_references": [], "confidence": 0.85
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert len(state["derivedlogic"]) == 1

    def test_record_has_required_fields(self):
        llm_out = json.dumps([{
            "logic_id": "x", "description": "x",
            "sql_case_when": None,
            "affected_columns": [], "output_column": None,
            "unresolved_references": [], "confidence": 0.7
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        d = state["derivedlogic"][0]
        # Universal KB record fields
        for field in ("id", "type", "sourceagent", "version", "structureddata", 
                      "embeddingtext", "metadata", "createdat", "error", "inputhash", 
                      "status", "confidence", "fallbackused"):
            assert field in d, f"Missing field: {field}"
        # Nested structureddata fields
        for field in ("logic_id", "description", "sql_case_when", "affected_columns", 
                      "output_column", "unresolved_references", "has_unresolved"):
            assert field in d["structureddata"], f"Missing structureddata field: {field}"

    def test_type_is_derived_logic(self):
        llm_out = json.dumps([{
            "logic_id": "x", "description": "x", "sql_case_when": None,
            "affected_columns": [], "output_column": None,
            "unresolved_references": [], "confidence": 0.7
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["derivedlogic"][0]["type"] == "derived_logic"

    def test_source_agent_is_agent6(self):
        llm_out = json.dumps([{
            "logic_id": "x", "description": "x", "sql_case_when": None,
            "affected_columns": [], "output_column": None,
            "unresolved_references": [], "confidence": 0.7
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["derivedlogic"][0]["sourceagent"] == "agent6"

    def test_confidence_clamped(self):
        llm_out = json.dumps([{
            "logic_id": "x", "description": "x", "sql_case_when": None,
            "affected_columns": [], "output_column": None,
            "unresolved_references": [], "confidence": 99.0
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["derivedlogic"][0]["confidence"] <= 1.0

    def test_empty_response_returns_empty(self):
        state = _run(TRIGGERED_STATE, llm_content="[]")
        assert state["derivedlogic"] == []

    def test_llm_failure_returns_empty(self):
        runnable = MagicMock()
        runnable.ainvoke = AsyncMock(side_effect=Exception("timeout"))
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=runnable)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite",
                   return_value=mock_llm):
            state = asyncio.run(agent6_derived_logic(dict(TRIGGERED_STATE)))
        assert state["derivedlogic"] == []

    def test_markdown_fence_stripped(self):
        llm_out = "```json\n" + json.dumps([{
            "logic_id": "x", "description": "x", "sql_case_when": None,
            "affected_columns": [], "output_column": None,
            "unresolved_references": [], "confidence": 0.7
        }]) + "\n```"
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert len(state["derivedlogic"]) == 1

    def test_sql_case_when_preserved(self):
        sql = "CASE WHEN total_amount > 10000 THEN 'high' ELSE 'standard' END"
        llm_out = json.dumps([{
            "logic_id": "high_value", "description": "x",
            "sql_case_when": sql,
            "affected_columns": ["orders.total_amount"],
            "output_column": None, "unresolved_references": [], "confidence": 0.85
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["derivedlogic"][0]["structureddata"]["sql_case_when"] == sql


# ---------------------------------------------------------------------------
# Column reference validation
# ---------------------------------------------------------------------------

class TestColumnRefValidation:

    def test_known_column_ref_resolved(self):
        llm_out = json.dumps([{
            "logic_id": "x", "description": "x", "sql_case_when": None,
            "affected_columns": ["orders.total_amount"],
            "output_column": None, "unresolved_references": [], "confidence": 0.8
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        d = state["derivedlogic"][0]
        assert "orders.total_amount" in d["structureddata"]["affected_columns"]
        assert d["structureddata"]["has_unresolved"] is False

    def test_unknown_column_ref_unresolved(self):
        llm_out = json.dumps([{
            "logic_id": "x", "description": "x", "sql_case_when": None,
            "affected_columns": ["orders.ghost_col"],
            "output_column": None, "unresolved_references": [], "confidence": 0.7
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        d = state["derivedlogic"][0]
        assert d["structureddata"]["has_unresolved"] is True
        assert "orders.ghost_col" in d["structureddata"]["unresolved_references"]

    def test_unresolved_sets_flagged_for_review(self):
        llm_out = json.dumps([{
            "logic_id": "x", "description": "x", "sql_case_when": None,
            "affected_columns": ["orders.ghost_col"],
            "output_column": None, "unresolved_references": [], "confidence": 0.7
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["derivedlogic"][0].get("reviewrequired", False) is True

    def test_fully_resolved_not_flagged(self):
        llm_out = json.dumps([{
            "logic_id": "x", "description": "x", "sql_case_when": None,
            "affected_columns": ["orders.total_amount", "orders.status"],
            "output_column": None, "unresolved_references": [], "confidence": 0.8
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["derivedlogic"][0].get("reviewrequired", False) is False

    def test_llm_unresolved_refs_merged(self):
        llm_out = json.dumps([{
            "logic_id": "x", "description": "x", "sql_case_when": None,
            "affected_columns": [],
            "output_column": None,
            "unresolved_references": ["some_unknown_field"],
            "confidence": 0.6
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        d = state["derivedlogic"][0]
        assert "some_unknown_field" in d["structureddata"]["unresolved_references"]
        assert d["structureddata"]["has_unresolved"] is True

    def test_mixed_resolved_and_unresolved(self):
        llm_out = json.dumps([{
            "logic_id": "x", "description": "x", "sql_case_when": None,
            "affected_columns": ["orders.total_amount", "orders.ghost_col"],
            "output_column": None, "unresolved_references": [], "confidence": 0.7
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        d = state["derivedlogic"][0]
        assert "orders.total_amount" in d["structureddata"]["affected_columns"]
        assert "orders.ghost_col" in d["structureddata"]["unresolved_references"]
