"""
test_structured_output_migration.py

Verifies the structured LLM output migration (with_structured_output + Pydantic)
for agents 4–11. Does NOT touch existing test files.

Layer 1 — Pydantic model unit tests (no LLM, pure Python)
Layer 2 — Agent logic with mocked structured LLM (AsyncMock, no network)
Layer 3 — Live LLM smoke tests (requires OPENAI_API_KEY, auto-skipped otherwise)

Mock contract:
    get_llm_lite() / get_llm()  → llm_mock
    llm_mock.with_structured_output(PydanticModel)  → runnable_mock
    runnable_mock.ainvoke(prompt)  → PydanticModel instance   ← the new API
"""
from __future__ import annotations

import asyncio
import os
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.models.universal_record import create_universal_record

# ---------------------------------------------------------------------------
# Pydantic output models (subject of migration)
# ---------------------------------------------------------------------------
from knowledge_base.models.agent_outputs import (
    BusinessRuleItem,
    BusinessRulesOutput,
    ColumnEmbedding,
    ColumnEmbeddingBatch,
    ConstraintItem,
    ConstraintOutput,
    DerivedLogicItem,
    DerivedLogicOutput,
    FlowItem,
    FlowStage,
    FlowsOutput,
    KPIItem,
    KPIsOutput,
    MetricItem,
    MetricOutput,
    PKInference,
    RelationExplanationItem,
    RelationExplanations,
    RelationItem,
    RelationsOutput,
    RoleMappingItem,
    RoleMappingsOutput,
    TableDescriptions,
)

# ---------------------------------------------------------------------------
# Agent under test
# ---------------------------------------------------------------------------
from knowledge_base.agents.agent4_constraints import agent4_constraints
from knowledge_base.agents.agent5_metrics import agent5_metrics
from knowledge_base.agents.agent6_derived_logic import agent6_derived_logic
from knowledge_base.agents.agent7_business_rules import agent7_business_rules
from knowledge_base.agents.agent8_role_mapping import agent8_role_mapping
from knowledge_base.agents.agent9_flows import agent9_flows
from knowledge_base.agents.agent10_kpis import agent10_kpis

# ---------------------------------------------------------------------------
# Shared constants
# ---------------------------------------------------------------------------

UNIVERSAL_RECORD_KEYS = {
    "id", "type", "sourceagent", "version",
    "structureddata", "embeddingtext", "metadata",
    "createdat", "error", "inputhash", "status",
    "confidence", "fallbackused",
}

SAMPLE_COLUMNS = [
    {
        "column_id": "orders.status",
        "table": "orders", "column": "status",
        "datatype": "varchar(20)",
        "nullable": True, "is_primary": False, "is_foreign": False,
        "is_identifier": False, "is_metric": False, "is_temporal": False,
    },
    {
        "column_id": "orders.total_amount",
        "table": "orders", "column": "total_amount",
        "datatype": "decimal(10,2)",
        "nullable": True, "is_primary": False, "is_foreign": False,
        "is_identifier": False, "is_metric": True, "is_temporal": False,
    },
    {
        "column_id": "orders.order_id",
        "table": "orders", "column": "order_id",
        "datatype": "int",
        "nullable": False, "is_primary": True, "is_foreign": False,
        "is_identifier": True, "is_metric": False, "is_temporal": False,
    },
    {
        "column_id": "customers.customer_id",
        "table": "customers", "column": "customer_id",
        "datatype": "int",
        "nullable": False, "is_primary": True, "is_foreign": False,
        "is_identifier": True, "is_metric": False, "is_temporal": False,
    },
]

SAMPLE_SOP = (
    "Orders must have a valid customer. Total amount cannot be negative. "
    "Order status must be one of pending, approved, completed, or cancelled. "
    "Revenue is calculated as SUM of total_amount for completed orders. "
    "Managers approve orders over $10,000. Refund rate = refunds / total orders."
)

# Minimal universal KB records for agents that require upstream state
_SAMPLE_METRIC_RECORD = create_universal_record(
    agent_name="agent5", record_index=0, record_type="metric",
    structureddata={
        "metric_name": "total_revenue", "aggregation": "SUM",
        "table": "orders", "column": "total_amount",
        "description": "Sum of order amounts", "bound": True,
    },
    embeddingtext="total_revenue: SUM(orders.total_amount)",
    metadata={"type": "metric", "source_agent": "agent5", "metric_name": "total_revenue"},
    confidence=0.9,
)

_SAMPLE_DERIVED_LOGIC_RECORD = create_universal_record(
    agent_name="agent6", record_index=0, record_type="derived_logic",
    structureddata={
        "logic_id": "order_status_flag", "description": "Active order flag",
        "sql_case_when": None, "affected_columns": [],
    },
    embeddingtext="derived logic: order_status_flag — Active order flag",
    metadata={"type": "derived_logic", "source_agent": "agent6"},
    confidence=0.8,
)


# ---------------------------------------------------------------------------
# Mock helpers
# ---------------------------------------------------------------------------

def _make_llm_mock(pydantic_return: Any) -> MagicMock:
    """
    Returns a mock satisfying:
        get_llm_lite() -> llm
        llm.with_structured_output(X) -> runnable
        runnable.ainvoke(prompt) -> pydantic_return
    """
    runnable = MagicMock()
    runnable.ainvoke = AsyncMock(return_value=pydantic_return)
    llm = MagicMock()
    llm.with_structured_output = MagicMock(return_value=runnable)
    return llm


def _make_llm_error_mock(exc: Exception) -> MagicMock:
    """runnable.ainvoke raises exc — tests graceful degradation."""
    runnable = MagicMock()
    runnable.ainvoke = AsyncMock(side_effect=exc)
    llm = MagicMock()
    llm.with_structured_output = MagicMock(return_value=runnable)
    return llm


def _run(coro):
    """Run an async agent coroutine in a sync test."""
    return asyncio.run(coro)


def _assert_universal_record(record: Dict[str, Any], expected_type: str, expected_agent: str) -> None:
    """Assert a dict is a well-formed universal KB record."""
    missing = UNIVERSAL_RECORD_KEYS - set(record.keys())
    assert not missing, f"Missing universal record keys: {missing}"
    assert record["type"] == expected_type, f"type mismatch: {record['type']!r}"
    assert record["sourceagent"] == expected_agent, f"sourceagent mismatch: {record['sourceagent']!r}"
    assert record["version"] == 1
    assert isinstance(record["structureddata"], dict)
    assert isinstance(record["embeddingtext"], str) and record["embeddingtext"]
    assert isinstance(record["metadata"], dict)
    assert 0.0 <= record["confidence"] <= 1.0, f"confidence out of range: {record['confidence']}"
    assert record["id"].startswith(f"a{expected_agent.replace('agent', '')}-")


# ===========================================================================
# LAYER 1 — Pydantic model unit tests
# ===========================================================================

class TestPydanticModels:
    """Verify all 14 agent_outputs models: defaults, dump shape, coercion."""

    # --- Category A array models ---

    def test_column_embedding_defaults(self):
        m = ColumnEmbedding(column_index=0)
        assert m.column_index == 0
        assert m.embedding_text == ""

    def test_column_embedding_batch_empty(self):
        b = ColumnEmbeddingBatch()
        assert b.results == []

    def test_column_embedding_batch_populated(self):
        b = ColumnEmbeddingBatch(results=[ColumnEmbedding(column_index=1, embedding_text="hello")])
        d = b.model_dump()
        assert d["results"][0]["column_index"] == 1
        assert d["results"][0]["embedding_text"] == "hello"

    def test_relation_item_defaults(self):
        r = RelationItem()
        assert r.left_table == ""
        assert r.confidence == 0.5
        assert r.reason == ""

    def test_relations_output_empty(self):
        o = RelationsOutput()
        assert o.items == []

    def test_relations_output_dump(self):
        o = RelationsOutput(items=[RelationItem(left_table="a", right_table="b", left_column="id", right_column="fk")])
        d = o.model_dump()
        assert len(d["items"]) == 1
        assert d["items"][0]["left_table"] == "a"

    def test_relation_explanations_empty(self):
        e = RelationExplanations()
        assert e.explanations == []

    def test_relation_explanations_populated(self):
        e = RelationExplanations(explanations=[RelationExplanationItem(index=1, explanation="foreign key link")])
        assert len(e.model_dump()["explanations"]) == 1

    def test_constraint_item_defaults(self):
        c = ConstraintItem()
        assert c.operator == "="
        assert c.values == []
        assert c.table is None
        assert c.column is None

    def test_constraint_output_list_field_not_none(self):
        c = ConstraintItem()
        assert isinstance(c.values, list)

    def test_metric_item_defaults(self):
        m = MetricItem()
        assert m.aggregation == "CUSTOM"
        assert m.null_handling == "COALESCE"
        assert m.conflict_flag is False
        assert m.confidence == 0.5

    def test_metric_output_dump_shape(self):
        o = MetricOutput(items=[MetricItem(metric_name="revenue", aggregation="SUM")])
        d = o.model_dump()
        assert d["items"][0]["metric_name"] == "revenue"
        assert d["items"][0]["aggregation"] == "SUM"

    def test_derived_logic_item_list_defaults(self):
        d = DerivedLogicItem()
        assert d.affected_columns == []
        assert d.unresolved_references == []
        assert d.output_column is None
        assert d.sql_case_when is None

    def test_derived_logic_output_empty(self):
        assert DerivedLogicOutput().items == []

    def test_business_rule_item_defaults(self):
        r = BusinessRuleItem()
        assert r.rule_type == "other"
        assert r.affected_tables == []
        assert r.affected_columns == []

    def test_business_rules_output_dump(self):
        o = BusinessRulesOutput(items=[BusinessRuleItem(rule_id="test_rule", rule_type="audit")])
        d = o.model_dump()
        assert d["items"][0]["rule_id"] == "test_rule"
        assert d["items"][0]["rule_type"] == "audit"

    def test_role_mapping_item_defaults(self):
        r = RoleMappingItem()
        assert r.match_type == "semantic"
        assert r.table is None

    def test_flow_stage_defaults(self):
        s = FlowStage()
        assert s.order == 0
        assert s.is_terminal is False
        assert s.column_hint is None

    def test_flow_item_stages_default_empty(self):
        f = FlowItem()
        assert f.stages == []
        assert f.terminal_states == []

    def test_flows_output_nested_dump(self):
        o = FlowsOutput(items=[
            FlowItem(
                flow_name="order_lifecycle",
                stages=[FlowStage(order=1, name="pending"), FlowStage(order=2, name="approved")],
            )
        ])
        d = o.model_dump()
        assert d["items"][0]["flow_name"] == "order_lifecycle"
        assert len(d["items"][0]["stages"]) == 2

    def test_kpi_item_defaults(self):
        k = KPIItem()
        assert k.table_context == "unknown"
        assert k.dependencies == []
        assert k.unresolved_columns == []

    def test_kpis_output_empty(self):
        assert KPIsOutput().items == []

    def test_table_descriptions_empty(self):
        t = TableDescriptions()
        assert t.descriptions == {}

    def test_pk_inference_empty(self):
        p = PKInference()
        assert p.inferred_pks == {}

    def test_pk_inference_populated(self):
        p = PKInference(inferred_pks={"orders": ["order_id"]})
        assert p.model_dump()["inferred_pks"]["orders"] == ["order_id"]

    def test_confidence_float_accepted(self):
        # Pydantic should accept int, float, string-float
        m = MetricItem(confidence=1)
        assert isinstance(m.confidence, float)

    def test_model_dump_no_extra_keys(self):
        """model_dump must not include keys the normalizers don't expect."""
        c = ConstraintItem(description="x", table="orders", column="status")
        d = c.model_dump()
        expected_keys = {
            "description", "table", "column", "operator", "values",
            "sql_fragment", "business_impact", "confidence",
            "primary_entity", "requires_join_table", "requires_join_condition",
            "is_mandatory", "source_claim_ids",
        }
        assert set(d.keys()) == expected_keys


# ===========================================================================
# LAYER 2 — Agent tests with mocked structured LLM
# ===========================================================================

# ---------------------------------------------------------------------------
# Agent 4 — Constraints (batch agent, get_llm_lite)
# ---------------------------------------------------------------------------

class TestAgent4MockStructuredOutput:

    TRIGGERED = {
        "sop": SAMPLE_SOP,
        "columns": SAMPLE_COLUMNS,
        "capabilitymap": {"trigger_decisions": {"run_agent4_constraints": True}},
    }
    NOT_TRIGGERED = {
        "sop": SAMPLE_SOP,
        "columns": SAMPLE_COLUMNS,
        "capabilitymap": {"trigger_decisions": {"run_agent4_constraints": False}},
    }

    def _run_with_mock(self, state, pydantic_return):
        llm = _make_llm_mock(pydantic_return)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            return _run(agent4_constraints(dict(state)))

    def _run_with_error(self, state, exc):
        llm = _make_llm_error_mock(exc)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            return _run(agent4_constraints(dict(state)))

    def test_not_triggered_returns_empty(self):
        state = _run(agent4_constraints(dict(self.NOT_TRIGGERED)))
        assert state["constraints"] == []

    def test_short_sop_returns_empty(self):
        s = {**self.TRIGGERED, "sop": "short"}
        state = _run(agent4_constraints(dict(s)))
        assert state["constraints"] == []

    def test_returns_list(self):
        result = ConstraintOutput(items=[
            ConstraintItem(description="status must be active", table="orders", column="status")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert isinstance(state["constraints"], list)
        assert len(state["constraints"]) == 1

    def test_universal_record_keys_present(self):
        result = ConstraintOutput(items=[
            ConstraintItem(description="total_amount >= 0", table="orders", column="total_amount", operator=">=")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        _assert_universal_record(state["constraints"][0], "constraint", "agent4")

    def test_structureddata_has_required_fields(self):
        result = ConstraintOutput(items=[
            ConstraintItem(description="x", table="orders", column="status", operator="=", values=["active"])
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        sd = state["constraints"][0]["structureddata"]
        for field in ("table", "column", "operator", "values", "description", "bound"):
            assert field in sd, f"Missing structureddata field: {field}"

    def test_known_column_is_bound(self):
        result = ConstraintOutput(items=[
            ConstraintItem(description="x", table="orders", column="status")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert state["constraints"][0]["structureddata"]["bound"] is True

    def test_unknown_column_is_unbound_and_review_required(self):
        result = ConstraintOutput(items=[
            ConstraintItem(description="x", table="orders", column="ghost_col")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        sd = state["constraints"][0]["structureddata"]
        assert sd["bound"] is False
        assert state["constraints"][0]["reviewrequired"] is True

    def test_confidence_clamped(self):
        result = ConstraintOutput(items=[
            ConstraintItem(description="x", table="orders", column="status", confidence=99.0)
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert state["constraints"][0]["confidence"] <= 1.0

    def test_llm_failure_returns_empty(self):
        state = self._run_with_error(self.TRIGGERED, Exception("timeout"))
        assert state["constraints"] == []

    def test_empty_items_returns_empty(self):
        state = self._run_with_mock(self.TRIGGERED, ConstraintOutput(items=[]))
        assert state["constraints"] == []

    def test_multiple_items_returned(self):
        result = ConstraintOutput(items=[
            ConstraintItem(description="a", table="orders", column="status"),
            ConstraintItem(description="b", table="orders", column="total_amount"),
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert len(state["constraints"]) == 2

    def test_no_capabilitymap_defaults_to_triggered(self):
        s = {"sop": SAMPLE_SOP, "columns": SAMPLE_COLUMNS}
        result = ConstraintOutput(items=[ConstraintItem(description="x")])
        llm = _make_llm_mock(result)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            state = _run(agent4_constraints(s))
        assert "constraints" in state

    def test_with_structured_output_called_with_correct_model(self):
        result = ConstraintOutput(items=[])
        llm = _make_llm_mock(result)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            _run(agent4_constraints(dict(self.TRIGGERED)))
        # Verify the correct Pydantic model was passed
        llm.with_structured_output.assert_called_once()
        args, _ = llm.with_structured_output.call_args
        assert args[0] is ConstraintOutput


# ---------------------------------------------------------------------------
# Agent 5 — Metrics (batch agent, get_llm_lite)
# ---------------------------------------------------------------------------

class TestAgent5MockStructuredOutput:

    TRIGGERED = {
        "sop": SAMPLE_SOP,
        "columns": SAMPLE_COLUMNS,
        "capabilitymap": {"trigger_decisions": {"run_agent5_metrics": True}},
    }
    NOT_TRIGGERED = {
        "sop": SAMPLE_SOP,
        "columns": SAMPLE_COLUMNS,
        "capabilitymap": {"trigger_decisions": {"run_agent5_metrics": False}},
    }

    def _run_with_mock(self, state, pydantic_return):
        llm = _make_llm_mock(pydantic_return)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            return _run(agent5_metrics(dict(state)))

    def _run_with_error(self, state, exc):
        llm = _make_llm_error_mock(exc)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            return _run(agent5_metrics(dict(state)))

    def test_not_triggered_returns_empty(self):
        state = _run(agent5_metrics(dict(self.NOT_TRIGGERED)))
        assert state["metrics"] == []

    def test_short_sop_returns_empty(self):
        s = {**self.TRIGGERED, "sop": "tiny"}
        state = _run(agent5_metrics(dict(s)))
        assert state["metrics"] == []

    def test_returns_list(self):
        result = MetricOutput(items=[
            MetricItem(metric_name="total_revenue", table="orders", column="total_amount", aggregation="SUM")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert len(state["metrics"]) == 1

    def test_universal_record_keys_present(self):
        result = MetricOutput(items=[MetricItem(metric_name="revenue")])
        state = self._run_with_mock(self.TRIGGERED, result)
        _assert_universal_record(state["metrics"][0], "metric", "agent5")

    def test_structureddata_has_required_fields(self):
        result = MetricOutput(items=[
            MetricItem(metric_name="revenue", table="orders", column="total_amount", aggregation="SUM")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        sd = state["metrics"][0]["structureddata"]
        for field in ("metric_name", "description", "table", "column", "aggregation", "null_handling", "bound", "conflict_flag"):
            assert field in sd, f"Missing structureddata field: {field}"

    def test_known_column_bound(self):
        result = MetricOutput(items=[
            MetricItem(metric_name="revenue", table="orders", column="total_amount")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert state["metrics"][0]["structureddata"]["bound"] is True
        assert state["metrics"][0]["structureddata"]["column_id"] == "orders.total_amount"

    def test_unknown_column_unbound_review_required(self):
        result = MetricOutput(items=[
            MetricItem(metric_name="ghost", table="orders", column="ghost_col")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert state["metrics"][0]["structureddata"]["bound"] is False
        assert state["metrics"][0].get("reviewrequired", False) is True

    def test_invalid_aggregation_normalized_to_custom(self):
        result = MetricOutput(items=[
            MetricItem(metric_name="x", aggregation="WEIRD")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert state["metrics"][0]["structureddata"]["aggregation"] == "CUSTOM"

    def test_confidence_clamped(self):
        result = MetricOutput(items=[MetricItem(metric_name="x", confidence=5.0)])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert state["metrics"][0]["confidence"] <= 1.0

    def test_duplicate_names_flagged_conflict(self):
        result = MetricOutput(items=[
            MetricItem(metric_name="revenue", table="orders", column="total_amount"),
            MetricItem(metric_name="revenue", table="orders", column="order_id"),
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert all(m["structureddata"]["conflict_flag"] for m in state["metrics"])
        assert all(m.get("reviewrequired", False) for m in state["metrics"])

    def test_llm_failure_returns_empty(self):
        state = self._run_with_error(self.TRIGGERED, RuntimeError("llm down"))
        assert state["metrics"] == []

    def test_with_structured_output_called_with_metric_output(self):
        result = MetricOutput(items=[])
        llm = _make_llm_mock(result)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            _run(agent5_metrics(dict(self.TRIGGERED)))
        args, _ = llm.with_structured_output.call_args
        assert args[0] is MetricOutput


# ---------------------------------------------------------------------------
# Agent 6 — Derived Logic (batch agent, get_llm_lite)
# ---------------------------------------------------------------------------

class TestAgent6MockStructuredOutput:

    TRIGGERED = {
        "sop": SAMPLE_SOP,
        "columns": SAMPLE_COLUMNS,
        "capabilitymap": {"trigger_decisions": {"run_agent6_derived_logic": True}},
    }

    def _run_with_mock(self, state, pydantic_return):
        llm = _make_llm_mock(pydantic_return)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            return _run(agent6_derived_logic(dict(state)))

    def test_not_triggered_returns_empty(self):
        s = {**self.TRIGGERED, "capabilitymap": {"trigger_decisions": {"run_agent6_derived_logic": False}}}
        state = _run(agent6_derived_logic(dict(s)))
        assert state["derivedlogic"] == []

    def test_returns_list(self):
        result = DerivedLogicOutput(items=[
            DerivedLogicItem(logic_id="order_status_derived", description="Classifies order status",
                             affected_columns=["orders.status"])
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert len(state["derivedlogic"]) == 1

    def test_universal_record_keys_present(self):
        result = DerivedLogicOutput(items=[DerivedLogicItem(logic_id="x", description="y")])
        state = self._run_with_mock(self.TRIGGERED, result)
        _assert_universal_record(state["derivedlogic"][0], "derived_logic", "agent6")

    def test_structureddata_has_required_fields(self):
        result = DerivedLogicOutput(items=[
            DerivedLogicItem(logic_id="test", description="desc",
                             affected_columns=["orders.status"],
                             sql_case_when="CASE WHEN status='active' THEN 1 ELSE 0 END")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        sd = state["derivedlogic"][0]["structureddata"]
        for field in ("logic_id", "description", "sql_case_when", "affected_columns", "output_column", "has_unresolved"):
            assert field in sd, f"Missing structureddata field: {field}"

    def test_resolved_column_not_flagged_unresolved(self):
        result = DerivedLogicOutput(items=[
            DerivedLogicItem(logic_id="x", description="y", affected_columns=["orders.status"])
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        sd = state["derivedlogic"][0]["structureddata"]
        assert sd["has_unresolved"] is False
        assert state["derivedlogic"][0].get("reviewrequired", False) is False

    def test_unknown_column_flagged_unresolved(self):
        result = DerivedLogicOutput(items=[
            DerivedLogicItem(logic_id="x", description="y", affected_columns=["orders.ghost_col"])
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        sd = state["derivedlogic"][0]["structureddata"]
        assert sd["has_unresolved"] is True
        assert state["derivedlogic"][0]["reviewrequired"] is True

    def test_llm_failure_returns_empty(self):
        llm = _make_llm_error_mock(Exception("fail"))
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            state = _run(agent6_derived_logic(dict(self.TRIGGERED)))
        assert state["derivedlogic"] == []

    def test_with_structured_output_called_with_derived_logic_output(self):
        result = DerivedLogicOutput(items=[])
        llm = _make_llm_mock(result)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            _run(agent6_derived_logic(dict(self.TRIGGERED)))
        args, _ = llm.with_structured_output.call_args
        assert args[0] is DerivedLogicOutput


# ---------------------------------------------------------------------------
# Agent 7 — Business Rules (single-call, get_llm_lite)
# ---------------------------------------------------------------------------

class TestAgent7MockStructuredOutput:

    TRIGGERED = {
        "sop": SAMPLE_SOP,
        "columns": SAMPLE_COLUMNS,
        "capabilitymap": {"trigger_decisions": {"run_agent7_business_rules": True}},
    }

    def _run_with_mock(self, state, pydantic_return):
        llm = _make_llm_mock(pydantic_return)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            return _run(agent7_business_rules(dict(state)))

    def test_not_triggered_returns_empty(self):
        s = {**self.TRIGGERED, "capabilitymap": {"trigger_decisions": {"run_agent7_business_rules": False}}}
        state = _run(agent7_business_rules(dict(s)))
        assert state["businessrules"] == []

    def test_short_sop_returns_empty(self):
        s = {**self.TRIGGERED, "sop": "short"}
        state = _run(agent7_business_rules(dict(s)))
        assert state["businessrules"] == []

    def test_returns_list(self):
        result = BusinessRulesOutput(items=[
            BusinessRuleItem(rule_id="customer_required", rule_type="data_quality",
                             description="Orders must have a customer")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert len(state["businessrules"]) == 1

    def test_universal_record_keys_present(self):
        result = BusinessRulesOutput(items=[
            BusinessRuleItem(rule_id="test", rule_type="audit", description="x")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        _assert_universal_record(state["businessrules"][0], "business_rule", "agent7")

    def test_structureddata_has_required_fields(self):
        result = BusinessRulesOutput(items=[
            BusinessRuleItem(rule_id="r1", rule_type="process_policy", description="desc",
                             affected_tables=["orders"])
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        sd = state["businessrules"][0]["structureddata"]
        for field in ("rule_id", "rule_type", "description", "sql_hint",
                      "affected_tables", "affected_columns", "has_schema_binding"):
            assert field in sd, f"Missing structureddata field: {field}"

    def test_unknown_rule_type_normalized_to_other(self):
        result = BusinessRulesOutput(items=[
            BusinessRuleItem(rule_id="x", rule_type="INVALID_TYPE", description="y")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert state["businessrules"][0]["structureddata"]["rule_type"] == "other"

    def test_known_table_sets_has_schema_binding(self):
        result = BusinessRulesOutput(items=[
            BusinessRuleItem(rule_id="x", rule_type="data_quality", description="y",
                             affected_tables=["orders"])
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert state["businessrules"][0]["structureddata"]["has_schema_binding"] is True

    def test_unknown_tables_flagged_for_review(self):
        result = BusinessRulesOutput(items=[
            BusinessRuleItem(rule_id="x", rule_type="data_quality", description="y",
                             affected_tables=["ghost_table"])
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert state["businessrules"][0]["reviewrequired"] is True

    def test_llm_failure_returns_empty(self):
        llm = _make_llm_error_mock(Exception("network error"))
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            state = _run(agent7_business_rules(dict(self.TRIGGERED)))
        assert state["businessrules"] == []

    def test_confidence_clamped(self):
        result = BusinessRulesOutput(items=[
            BusinessRuleItem(rule_id="x", rule_type="audit", description="y", confidence=2.5)
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert state["businessrules"][0]["confidence"] <= 1.0

    def test_with_structured_output_called_with_business_rules_output(self):
        result = BusinessRulesOutput(items=[])
        llm = _make_llm_mock(result)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            _run(agent7_business_rules(dict(self.TRIGGERED)))
        args, _ = llm.with_structured_output.call_args
        assert args[0] is BusinessRulesOutput

    def test_ainvoke_called_once_not_invoke(self):
        """Agents must use ainvoke() not invoke() — new async API."""
        result = BusinessRulesOutput(items=[])
        llm = _make_llm_mock(result)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            _run(agent7_business_rules(dict(self.TRIGGERED)))
        runnable = llm.with_structured_output.return_value
        runnable.ainvoke.assert_called_once()
        runnable.invoke.assert_not_called()


# ---------------------------------------------------------------------------
# Agent 8 — Role Mapping (single-call, get_llm_lite)
# ---------------------------------------------------------------------------

class TestAgent8MockStructuredOutput:

    TRIGGERED = {
        "sop": SAMPLE_SOP,
        "columns": SAMPLE_COLUMNS,
        "capabilitymap": {"trigger_decisions": {"run_agent8_role_mapping": True}},
    }

    def _run_with_mock(self, state, pydantic_return):
        llm = _make_llm_mock(pydantic_return)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            return _run(agent8_role_mapping(dict(state)))

    def test_not_triggered_returns_empty(self):
        # Trigger gating now lives in the orchestrator; the agent always runs.
        # With an empty LLM response the output must still be an empty list.
        s = {**self.TRIGGERED, "capabilitymap": {"trigger_decisions": {"run_agent8_role_mapping": False}}}
        state = self._run_with_mock(s, RoleMappingsOutput())
        assert state["rolemappings"] == []

    def test_short_sop_returns_empty(self):
        s = {**self.TRIGGERED, "sop": "tiny"}
        state = self._run_with_mock(s, RoleMappingsOutput())
        assert state["rolemappings"] == []

    def test_returns_list(self):
        result = RoleMappingsOutput(items=[
            RoleMappingItem(role_name="manager", description="Approves large orders",
                            table="orders", column="status")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert len(state["rolemappings"]) == 1

    def test_universal_record_keys_present(self):
        result = RoleMappingsOutput(items=[
            RoleMappingItem(role_name="analyst", description="Views reports")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        _assert_universal_record(state["rolemappings"][0], "role_mapping", "agent8")

    def test_llm_failure_returns_empty(self):
        llm = _make_llm_error_mock(Exception("timeout"))
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            state = _run(agent8_role_mapping(dict(self.TRIGGERED)))
        assert state["rolemappings"] == []

    def test_with_structured_output_called_with_role_mappings_output(self):
        result = RoleMappingsOutput(items=[])
        llm = _make_llm_mock(result)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            _run(agent8_role_mapping(dict(self.TRIGGERED)))
        args, kwargs = llm.with_structured_output.call_args
        assert args[0] is RoleMappingsOutput
        assert kwargs["method"] == "function_calling"

    def test_confidence_clamped(self):
        result = RoleMappingsOutput(items=[
            RoleMappingItem(role_name="x", description="y", confidence=9.9)
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert state["rolemappings"][0]["confidence"] <= 1.0


# ---------------------------------------------------------------------------
# Agent 9 — Process Flows (single-call, get_llm_lite)
# ---------------------------------------------------------------------------

class TestAgent9MockStructuredOutput:

    TRIGGERED = {
        "sop": SAMPLE_SOP,
        "columns": SAMPLE_COLUMNS,
        "capabilitymap": {"trigger_decisions": {"run_agent9_flows": True}},
    }

    def _run_with_mock(self, state, pydantic_return):
        llm = _make_llm_mock(pydantic_return)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            return _run(agent9_flows(dict(state)))

    def test_not_triggered_returns_empty(self):
        # Trigger gating now lives in the orchestrator; the agent always runs.
        s = {**self.TRIGGERED, "capabilitymap": {"trigger_decisions": {"run_agent9_flows": False}}}
        state = self._run_with_mock(s, FlowsOutput())
        assert state["flows"] == []

    def test_returns_list_with_stages(self):
        result = FlowsOutput(items=[
            FlowItem(
                flow_name="order_lifecycle",
                description="Order progresses through states",
                stages=[
                    FlowStage(order=1, name="pending", description="Awaiting approval"),
                    FlowStage(order=2, name="approved", description="Ready to ship", is_terminal=False),
                    FlowStage(order=3, name="completed", description="Done", is_terminal=True),
                ],
                primary_table="orders",
                status_column="status",
            )
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert len(state["flows"]) == 1

    def test_universal_record_keys_present(self):
        result = FlowsOutput(items=[
            FlowItem(flow_name="order_flow", description="Order processing")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        _assert_universal_record(state["flows"][0], "flow", "agent9")

    def test_llm_failure_returns_empty(self):
        llm = _make_llm_error_mock(Exception("fail"))
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            state = _run(agent9_flows(dict(self.TRIGGERED)))
        assert state["flows"] == []

    def test_with_structured_output_called_with_flows_output(self):
        result = FlowsOutput(items=[])
        llm = _make_llm_mock(result)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            _run(agent9_flows(dict(self.TRIGGERED)))
        args, kwargs = llm.with_structured_output.call_args
        assert args[0] is FlowsOutput
        assert kwargs["method"] == "function_calling"


# ---------------------------------------------------------------------------
# Agent 10 — KPIs (single-call, get_llm_lite)
# ---------------------------------------------------------------------------

class TestAgent10MockStructuredOutput:
    # Agent 10 guards on: if not metrics and not derivedlogic → skip
    # Must provide at least one upstream record.
    TRIGGERED = {
        "sop": SAMPLE_SOP,
        "columns": SAMPLE_COLUMNS,
        "metrics": [_SAMPLE_METRIC_RECORD],
        "derivedlogic": [_SAMPLE_DERIVED_LOGIC_RECORD],
        "capabilitymap": {"trigger_decisions": {"run_agent10_kpis": True}},
    }

    def _run_with_mock(self, state, pydantic_return):
        llm = _make_llm_mock(pydantic_return)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            return _run(agent10_kpis(dict(state)))

    def test_not_triggered_returns_empty(self):
        s = {**self.TRIGGERED, "capabilitymap": {"trigger_decisions": {"run_agent10_kpis": False}}}
        state = _run(agent10_kpis(dict(s)))
        assert state["kpis"] == []

    def test_returns_list(self):
        result = KPIsOutput(items=[
            KPIItem(kpi_name="revenue_growth", description="Month-over-month revenue increase",
                    formula="(current_month - prior_month) / prior_month")
        ])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert len(state["kpis"]) == 1

    def test_universal_record_keys_present(self):
        result = KPIsOutput(items=[KPIItem(kpi_name="conversion_rate", description="orders / leads")])
        state = self._run_with_mock(self.TRIGGERED, result)
        _assert_universal_record(state["kpis"][0], "kpi", "agent10")

    def test_confidence_clamped(self):
        result = KPIsOutput(items=[KPIItem(kpi_name="x", description="y", confidence=3.0)])
        state = self._run_with_mock(self.TRIGGERED, result)
        assert state["kpis"][0]["confidence"] <= 1.0

    def test_llm_failure_returns_empty(self):
        llm = _make_llm_error_mock(RuntimeError("llm error"))
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            state = _run(agent10_kpis(dict(self.TRIGGERED)))
        assert state["kpis"] == []

    def test_with_structured_output_called_with_kpis_output(self):
        result = KPIsOutput(items=[])
        llm = _make_llm_mock(result)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm):
            _run(agent10_kpis(dict(self.TRIGGERED)))
        args, _ = llm.with_structured_output.call_args
        assert args[0] is KPIsOutput




# ===========================================================================
# LAYER 3 — Live LLM smoke tests (requires OPENAI_API_KEY)
# ===========================================================================

def _llm_available() -> bool:
    """Check if LLM is usable in this environment (needs DB-configured API key)."""
    try:
        from services.llm_provider import get_llm_lite
        get_llm_lite()  # raises RuntimeError if not configured
        return True
    except Exception:
        return False


# Live tests make real API calls. A *configured* key is not enough: the
# endpoint may be unreachable from the test host, and the call then hangs
# until the client times out -- which is how these tests came to stall the
# whole suite. They now need an explicit opt-in.
_LIVE_OPT_IN = os.getenv("KB_RUN_LIVE_TESTS", "").strip().lower() in {
    "1", "true", "yes", "on",
}

_LIVE = pytest.mark.skipif(
    not (_LIVE_OPT_IN and _llm_available()),
    reason=(
        "Live LLM tests are opt-in: set KB_RUN_LIVE_TESTS=1 (they call a real "
        "API and hang when the endpoint is unreachable)"
    ),
)

LIVE_SOP = """
Orders table tracks all customer purchases.
Order status must be one of: pending, approved, completed, cancelled.
The total_amount field cannot be negative.
Revenue is calculated as SUM(total_amount) for completed orders.
Refund rate = COUNT(refunds) / COUNT(orders).
Managers can approve orders exceeding $10,000.
All orders require a valid customer_id foreign key.
"""

LIVE_STATE_BASE = {
    "sop": LIVE_SOP,
    "columns": SAMPLE_COLUMNS,
    "capabilitymap": {
        "trigger_decisions": {
            "run_agent4_constraints": True,
            "run_agent5_metrics": True,
            "run_agent6_derived_logic": True,
            "run_agent7_business_rules": True,
        }
    },
}


@_LIVE
class TestLiveSmokeTests:
    """Real LLM calls — verify no exceptions, valid record structure, Pydantic enforced."""

    def test_agent4_live_no_exception(self):
        state = _run(agent4_constraints(dict(LIVE_STATE_BASE)))
        assert isinstance(state["constraints"], list)

    def test_agent4_live_record_structure(self):
        state = _run(agent4_constraints(dict(LIVE_STATE_BASE)))
        if state["constraints"]:
            _assert_universal_record(state["constraints"][0], "constraint", "agent4")

    def test_agent5_live_no_exception(self):
        state = _run(agent5_metrics(dict(LIVE_STATE_BASE)))
        assert isinstance(state["metrics"], list)

    def test_agent5_live_record_structure(self):
        state = _run(agent5_metrics(dict(LIVE_STATE_BASE)))
        if state["metrics"]:
            _assert_universal_record(state["metrics"][0], "metric", "agent5")

    def test_agent6_live_no_exception(self):
        state = _run(agent6_derived_logic(dict(LIVE_STATE_BASE)))
        assert isinstance(state["derivedlogic"], list)

    def test_agent6_live_record_structure(self):
        state = _run(agent6_derived_logic(dict(LIVE_STATE_BASE)))
        if state["derivedlogic"]:
            _assert_universal_record(state["derivedlogic"][0], "derived_logic", "agent6")

    def test_agent7_live_no_exception(self):
        state = _run(agent7_business_rules(dict(LIVE_STATE_BASE)))
        assert isinstance(state["businessrules"], list)

    def test_agent7_live_record_structure(self):
        state = _run(agent7_business_rules(dict(LIVE_STATE_BASE)))
        if state["businessrules"]:
            _assert_universal_record(state["businessrules"][0], "business_rule", "agent7")

    def test_live_no_markdown_fence_in_any_agent(self):
        """Structured output must never produce raw JSON strings with fences."""
        state4 = _run(agent4_constraints(dict(LIVE_STATE_BASE)))
        state7 = _run(agent7_business_rules(dict(LIVE_STATE_BASE)))
        for record in state4["constraints"] + state7["businessrules"]:
            # embeddingtext must not contain markdown artefacts
            assert "```" not in record["embeddingtext"]
            # structureddata must be a real dict, not a string
            assert isinstance(record["structureddata"], dict)

    def test_live_confidence_all_in_range(self):
        state = _run(agent5_metrics(dict(LIVE_STATE_BASE)))
        for m in state["metrics"]:
            assert 0.0 <= m["confidence"] <= 1.0, f"confidence OOB: {m['confidence']}"
