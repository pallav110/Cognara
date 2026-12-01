"""
Tests for Agent 5 — Metric Extractor.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.agents.agent5_metrics import agent5_metrics
from knowledge_base.models.agent_outputs import MetricItem, MetricOutput

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

COLUMNS = [
    {"column_id": "orders.total_amount", "table": "orders", "column": "total_amount", "datatype": "decimal(10,2)", "nullable": True, "is_primary": False, "is_foreign": False, "is_identifier": False, "is_metric": True, "is_temporal": False},
    {"column_id": "orders.order_id", "table": "orders", "column": "order_id", "datatype": "int", "nullable": False, "is_primary": True, "is_foreign": False, "is_identifier": True, "is_metric": False, "is_temporal": False},
    {"column_id": "orders.customer_id", "table": "orders", "column": "customer_id", "datatype": "int", "nullable": False, "is_primary": False, "is_foreign": True, "is_identifier": True, "is_metric": False, "is_temporal": False},
]

SOP = """
Total revenue is calculated as the SUM of total_amount across all completed orders.
Average order value = total_amount / COUNT(order_id).
Conversion rate = completed orders / total orders.
"""

TRIGGERED_STATE = {
    "sop": SOP,
    "columns": COLUMNS,
    "capabilitymap": {"trigger_decisions": {"run_agent5_metrics": True}},
}

NOT_TRIGGERED_STATE = {
    "sop": SOP,
    "columns": COLUMNS,
    "capabilitymap": {"trigger_decisions": {"run_agent5_metrics": False}},
}


def _mock_llm(content: str):
    """Build a mock satisfying the structured-output contract:
    get_llm_lite() -> llm; llm.with_structured_output(X) -> runnable;
    runnable.ainvoke(prompt) -> MetricOutput instance."""
    text = content.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    items = json.loads(text) if text else []
    output = MetricOutput(items=[MetricItem(**it) for it in items])
    runnable = MagicMock()
    runnable.ainvoke = AsyncMock(return_value=output)
    llm = MagicMock()
    llm.with_structured_output = MagicMock(return_value=runnable)
    return llm


def _run(state, llm_content=None):
    if llm_content is not None:
        with patch("knowledge_base.utils.llm_provider.get_llm_lite",
                   return_value=_mock_llm(llm_content)):
            return asyncio.run(agent5_metrics(dict(state)))
    return asyncio.run(agent5_metrics(dict(state)))


# ---------------------------------------------------------------------------
# Trigger gate
# ---------------------------------------------------------------------------

class TestTriggerGate:

    def test_not_triggered_returns_empty(self):
        state = _run(NOT_TRIGGERED_STATE)
        assert state["metrics"] == []

    def test_no_sop_returns_empty(self):
        s = {**TRIGGERED_STATE, "sop": ""}
        state = _run(s)
        assert state["metrics"] == []

    def test_no_capabilitymap_still_runs(self):
        llm_out = json.dumps([{
            "metric_name": "total_revenue", "description": "sum of amounts",
            "table": "orders", "column": "total_amount",
            "aggregation": "SUM", "formula": "SUM(total_amount)",
            "null_handling": "COALESCE", "conflict_flag": False, "confidence": 0.9
        }])
        s = {"sop": SOP, "columns": COLUMNS}
        state = _run(s, llm_content=llm_out)
        assert "metrics" in state


# ---------------------------------------------------------------------------
# Extraction and normalization
# ---------------------------------------------------------------------------

class TestMetricExtraction:

    def test_metrics_list_returned(self):
        llm_out = json.dumps([{
            "metric_name": "total_revenue", "description": "sum of amounts",
            "table": "orders", "column": "total_amount",
            "aggregation": "SUM", "formula": "SUM(total_amount)",
            "null_handling": "COALESCE", "conflict_flag": False, "confidence": 0.9
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert len(state["metrics"]) == 1

    def test_metric_has_required_fields(self):
        llm_out = json.dumps([{
            "metric_name": "total_revenue", "description": "sum of amounts",
            "table": "orders", "column": "total_amount",
            "aggregation": "SUM", "formula": None,
            "null_handling": "COALESCE", "conflict_flag": False, "confidence": 0.9
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        m = state["metrics"][0]
        # Universal KB record fields
        for field in ("id", "type", "sourceagent", "version", "structureddata", 
                      "embeddingtext", "metadata", "createdat", "error", "inputhash", 
                      "status", "confidence", "fallbackused"):
            assert field in m, f"Missing field: {field}"
        # Nested structureddata fields
        for field in ("metric_name", "description", "table", "column", "aggregation", 
                      "null_handling", "bound", "conflict_flag"):
            assert field in m["structureddata"], f"Missing structureddata field: {field}"

    def test_type_is_metric(self):
        llm_out = json.dumps([{
            "metric_name": "x", "description": "x", "table": "orders",
            "column": "total_amount", "aggregation": "SUM", "formula": None,
            "null_handling": "COALESCE", "conflict_flag": False, "confidence": 0.8
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["metrics"][0]["type"] == "metric"

    def test_source_agent_is_agent5(self):
        llm_out = json.dumps([{
            "metric_name": "x", "description": "x", "table": "orders",
            "column": "total_amount", "aggregation": "SUM", "formula": None,
            "null_handling": "COALESCE", "conflict_flag": False, "confidence": 0.8
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["metrics"][0]["sourceagent"] == "agent5"

    def test_invalid_aggregation_normalized_to_custom(self):
        llm_out = json.dumps([{
            "metric_name": "x", "description": "x", "table": "orders",
            "column": "total_amount", "aggregation": "WEIRD_AGG", "formula": None,
            "null_handling": "COALESCE", "conflict_flag": False, "confidence": 0.7
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["metrics"][0]["structureddata"]["aggregation"] == "CUSTOM"

    def test_invalid_null_handling_normalized(self):
        llm_out = json.dumps([{
            "metric_name": "x", "description": "x", "table": "orders",
            "column": "total_amount", "aggregation": "SUM", "formula": None,
            "null_handling": "INVALID", "conflict_flag": False, "confidence": 0.7
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["metrics"][0]["structureddata"]["null_handling"] == "COALESCE"

    def test_confidence_clamped(self):
        llm_out = json.dumps([{
            "metric_name": "x", "description": "x", "table": "orders",
            "column": "total_amount", "aggregation": "SUM", "formula": None,
            "null_handling": "COALESCE", "conflict_flag": False, "confidence": 99.0
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["metrics"][0]["confidence"] <= 1.0

    def test_empty_response_returns_empty(self):
        state = _run(TRIGGERED_STATE, llm_content="[]")
        assert state["metrics"] == []

    def test_llm_failure_returns_empty(self):
        runnable = MagicMock()
        runnable.ainvoke = AsyncMock(side_effect=Exception("timeout"))
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=runnable)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
            state = asyncio.run(agent5_metrics(dict(TRIGGERED_STATE)))
        assert state["metrics"] == []

    def test_markdown_fence_stripped(self):
        llm_out = "```json\n" + json.dumps([{
            "metric_name": "x", "description": "x", "table": "orders",
            "column": "total_amount", "aggregation": "SUM", "formula": None,
            "null_handling": "COALESCE", "conflict_flag": False, "confidence": 0.8
        }]) + "\n```"
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert len(state["metrics"]) == 1


# ---------------------------------------------------------------------------
# Binding
# ---------------------------------------------------------------------------

class TestMetricBinding:

    def test_known_column_is_bound(self):
        llm_out = json.dumps([{
            "metric_name": "total_revenue", "description": "sum",
            "table": "orders", "column": "total_amount",
            "aggregation": "SUM", "formula": None,
            "null_handling": "COALESCE", "conflict_flag": False, "confidence": 0.9
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        m = state["metrics"][0]
        assert m["structureddata"]["bound"] is True
        assert m["structureddata"]["column_id"] == "orders.total_amount"
        assert m.get("reviewrequired", False) is False

    def test_unknown_column_is_unbound(self):
        llm_out = json.dumps([{
            "metric_name": "ghost_metric", "description": "x",
            "table": "orders", "column": "ghost_col",
            "aggregation": "SUM", "formula": None,
            "null_handling": "COALESCE", "conflict_flag": False, "confidence": 0.6
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        m = state["metrics"][0]
        assert m["structureddata"]["bound"] is False
        assert m["structureddata"]["column_id"] is None
        assert m.get("reviewrequired", False) is True

    def test_unbound_flagged_for_review(self):
        llm_out = json.dumps([{
            "metric_name": "x", "description": "x",
            "table": "orders", "column": "ghost",
            "aggregation": "SUM", "formula": None,
            "null_handling": "COALESCE", "conflict_flag": False, "confidence": 0.6
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["metrics"][0].get("reviewrequired", False) is True

    def test_null_table_is_unbound(self):
        llm_out = json.dumps([{
            "metric_name": "x", "description": "x",
            "table": None, "column": None,
            "aggregation": "CUSTOM", "formula": "some formula",
            "null_handling": "IGNORE", "conflict_flag": False, "confidence": 0.5
        }])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["metrics"][0]["structureddata"]["bound"] is False


# ---------------------------------------------------------------------------
# Conflict detection
# ---------------------------------------------------------------------------

class TestConflictDetection:

    def test_duplicate_metric_name_flagged(self):
        llm_out = json.dumps([
            {"metric_name": "total_revenue", "description": "version 1",
             "table": "orders", "column": "total_amount",
             "aggregation": "SUM", "formula": None,
             "null_handling": "COALESCE", "conflict_flag": False, "confidence": 0.9},
            {"metric_name": "total_revenue", "description": "version 2",
             "table": "orders", "column": "order_id",
             "aggregation": "COUNT", "formula": None,
             "null_handling": "IGNORE", "conflict_flag": False, "confidence": 0.7},
        ])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert all(m["structureddata"]["conflict_flag"] for m in state["metrics"])

    def test_unique_metric_names_not_flagged(self):
        llm_out = json.dumps([
            {"metric_name": "revenue", "description": "x",
             "table": "orders", "column": "total_amount",
             "aggregation": "SUM", "formula": None,
             "null_handling": "COALESCE", "conflict_flag": False, "confidence": 0.9},
            {"metric_name": "order_count", "description": "y",
             "table": "orders", "column": "order_id",
             "aggregation": "COUNT", "formula": None,
             "null_handling": "IGNORE", "conflict_flag": False, "confidence": 0.8},
        ])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert not any(m["structureddata"]["conflict_flag"] for m in state["metrics"])

    def test_conflict_sets_flagged_for_review(self):
        llm_out = json.dumps([
            {"metric_name": "dup", "description": "a",
             "table": "orders", "column": "total_amount",
             "aggregation": "SUM", "formula": None,
             "null_handling": "COALESCE", "conflict_flag": False, "confidence": 0.9},
            {"metric_name": "dup", "description": "b",
             "table": "orders", "column": "total_amount",
             "aggregation": "AVG", "formula": None,
             "null_handling": "COALESCE", "conflict_flag": False, "confidence": 0.8},
        ])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert all(m.get("reviewrequired", False) for m in state["metrics"])
