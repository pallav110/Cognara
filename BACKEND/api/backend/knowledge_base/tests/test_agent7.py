"""
Tests for Agent 7 — Business Rule Codifier.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.agents.agent7_business_rules import agent7_business_rules

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

COLUMNS = [
    {"column_id": "orders.status", "table": "orders", "column": "status", "datatype": "varchar(20)", "nullable": True, "is_primary": False, "is_foreign": False, "is_identifier": False, "is_metric": False, "is_temporal": False},
    {"column_id": "orders.total_amount", "table": "orders", "column": "total_amount", "datatype": "decimal(10,2)", "nullable": True, "is_primary": False, "is_foreign": False, "is_identifier": False, "is_metric": True, "is_temporal": False},
    {"column_id": "customers.customer_id", "table": "customers", "column": "customer_id", "datatype": "int", "nullable": False, "is_primary": True, "is_foreign": False, "is_identifier": True, "is_metric": False, "is_temporal": False},
]

SOP = """
Only managers can approve orders above $10,000.
All orders must have a valid customer before submission.
Orders in 'cancelled' status cannot be reactivated.
Default order status is 'pending' when created.
"""

TRIGGERED_STATE = {
    "sop": SOP,
    "columns": COLUMNS,
    "capabilitymap": {"trigger_decisions": {"run_agent7_business_rules": True}},
}

NOT_TRIGGERED_STATE = {
    "sop": SOP,
    "columns": COLUMNS,
    "capabilitymap": {"trigger_decisions": {"run_agent7_business_rules": False}},
}

_EMBEDDING_PATH = "knowledge_base.utils.embedding_text.enrich_records_with_llm_embedding_text"


def _make_llm_mock(content: str):
    """Build a mock for get_llm_lite() that handles .with_structured_output().ainvoke()."""
    from knowledge_base.models.agent_outputs import BusinessRulesOutput, BusinessRuleItem
    items = [BusinessRuleItem(**r) for r in json.loads(content)]
    output = BusinessRulesOutput(items=items)

    structured_mock = MagicMock()
    structured_mock.ainvoke = AsyncMock(return_value=output)

    llm_mock = MagicMock()
    llm_mock.with_structured_output.return_value = structured_mock
    return llm_mock


def _run(state, llm_content=None):
    if llm_content is not None:
        with patch("knowledge_base.utils.llm_provider.get_llm_lite",
                   return_value=_make_llm_mock(llm_content)), \
             patch(_EMBEDDING_PATH, new=AsyncMock()):
            return asyncio.run(agent7_business_rules(dict(state)))
    with patch(_EMBEDDING_PATH, new=AsyncMock()):
        return asyncio.run(agent7_business_rules(dict(state)))


def _sample_rule(**overrides):
    base = {
        "rule_id": "manager_approval",
        "rule_type": "access_control",
        "description": "Only managers can approve orders above $10,000",
        "sql_hint": "total_amount > 10000",
        "affected_tables": ["orders"],
        "affected_columns": ["orders.total_amount"],
        "enforcement_mechanism": "role check on submit",
        "business_impact": "unauthorized approvals cause audit failures",
        "confidence": 0.85,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Trigger gate
# ---------------------------------------------------------------------------

class TestTriggerGate:

    def test_not_triggered_returns_empty(self):
        state = _run(NOT_TRIGGERED_STATE)
        assert state["businessrules"] == []

    def test_no_sop_returns_empty(self):
        s = {**TRIGGERED_STATE, "sop": ""}
        state = _run(s)
        assert state["businessrules"] == []

    def test_no_capabilitymap_still_runs(self):
        llm_out = json.dumps([_sample_rule()])
        s = {"sop": SOP, "columns": COLUMNS}
        state = _run(s, llm_content=llm_out)
        assert "businessrules" in state


# ---------------------------------------------------------------------------
# Extraction and normalization
# ---------------------------------------------------------------------------

class TestBusinessRuleExtraction:

    def test_rules_returned(self):
        llm_out = json.dumps([_sample_rule()])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert len(state["businessrules"]) == 1

    def test_rule_has_required_fields(self):
        llm_out = json.dumps([_sample_rule()])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        r = state["businessrules"][0]
        for field in ("type", "sourceagent", "version", "structureddata", "embeddingtext", "metadata", "createdat", "error", "inputhash", "status", "confidence", "fallbackused"):
            assert field in r, f"Missing top-level field: {field}"
        for field in ("rule_id", "rule_type", "description", "sql_hint", "enforcement_mechanism", "business_impact", "affected_tables", "affected_columns", "unknown_tables", "unknown_columns", "has_schema_binding"):
            assert field in r["structureddata"], f"Missing structureddata field: {field}"

    def test_type_is_business_rule(self):
        llm_out = json.dumps([_sample_rule()])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["businessrules"][0]["type"] == "business_rule"

    def test_source_agent_is_agent7(self):
        llm_out = json.dumps([_sample_rule()])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["businessrules"][0]["sourceagent"] == "agent7"

    def test_invalid_rule_type_normalized_to_other(self):
        llm_out = json.dumps([_sample_rule(rule_type="INVALID_TYPE")])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["businessrules"][0]["structureddata"]["rule_type"] == "other"

    def test_all_valid_rule_types_accepted(self):
        all_types = [
            "access_control", "audit", "data_quality", "data_retention",
            "process_policy", "calculation", "classification", "restriction",
            "default_behavior", "compliance", "regulatory", "privacy_masking",
            "sla", "escalation", "etl_transformation", "other",
        ]
        for rt in all_types:
            llm_out = json.dumps([_sample_rule(rule_type=rt)])
            state = _run(TRIGGERED_STATE, llm_content=llm_out)
            assert state["businessrules"][0]["structureddata"]["rule_type"] == rt, \
                f"rule_type '{rt}' was not accepted"

    def test_confidence_clamped(self):
        llm_out = json.dumps([_sample_rule(confidence=99.0)])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["businessrules"][0]["confidence"] <= 1.0

    def test_empty_response_returns_empty(self):
        state = _run(TRIGGERED_STATE, llm_content="[]")
        assert state["businessrules"] == []

    def test_llm_failure_returns_empty(self):
        structured_mock = MagicMock()
        structured_mock.ainvoke = AsyncMock(side_effect=Exception("timeout"))
        llm_mock = MagicMock()
        llm_mock.with_structured_output.return_value = structured_mock

        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=llm_mock), \
             patch(_EMBEDDING_PATH, new=AsyncMock()):
            state = asyncio.run(agent7_business_rules(dict(TRIGGERED_STATE)))
        assert state["businessrules"] == []

    def test_sql_hint_preserved(self):
        llm_out = json.dumps([_sample_rule(sql_hint="total_amount > 10000")])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["businessrules"][0]["structureddata"]["sql_hint"] == "total_amount > 10000"

    def test_null_sql_hint_allowed(self):
        llm_out = json.dumps([_sample_rule(sql_hint=None)])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["businessrules"][0]["structureddata"]["sql_hint"] is None

    def test_enforcement_mechanism_stored(self):
        llm_out = json.dumps([_sample_rule(enforcement_mechanism="role check on submit")])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["businessrules"][0]["structureddata"]["enforcement_mechanism"] == "role check on submit"

    def test_business_impact_stored(self):
        llm_out = json.dumps([_sample_rule(business_impact="unauthorized approvals cause audit failures")])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["businessrules"][0]["structureddata"]["business_impact"] == "unauthorized approvals cause audit failures"


# ---------------------------------------------------------------------------
# Schema binding validation
# ---------------------------------------------------------------------------

class TestSchemaBinding:

    def test_known_table_in_affected_tables(self):
        llm_out = json.dumps([_sample_rule(affected_tables=["orders"], affected_columns=[])])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        r = state["businessrules"][0]
        assert "orders" in r["structureddata"]["affected_tables"]
        assert r["structureddata"]["has_schema_binding"] is True

    def test_unknown_table_moved_to_unknown_tables(self):
        llm_out = json.dumps([_sample_rule(affected_tables=["ghost_table"], affected_columns=[])])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        r = state["businessrules"][0]
        assert "ghost_table" in r["structureddata"]["unknown_tables"]
        assert "ghost_table" not in r["structureddata"]["affected_tables"]

    def test_known_column_in_affected_columns(self):
        llm_out = json.dumps([_sample_rule(
            affected_tables=[], affected_columns=["orders.total_amount"]
        )])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        r = state["businessrules"][0]
        assert "orders.total_amount" in r["structureddata"]["affected_columns"]

    def test_unknown_column_moved_to_unknown_columns(self):
        llm_out = json.dumps([_sample_rule(
            affected_tables=[], affected_columns=["orders.ghost_col"]
        )])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        r = state["businessrules"][0]
        assert "orders.ghost_col" in r["structureddata"]["unknown_columns"]
        assert "orders.ghost_col" not in r["structureddata"]["affected_columns"]

    def test_unknown_refs_set_flagged_for_review(self):
        llm_out = json.dumps([_sample_rule(
            affected_tables=["ghost_table"], affected_columns=[]
        )])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["businessrules"][0].get("reviewrequired", False) is True

    def test_fully_known_refs_not_flagged(self):
        llm_out = json.dumps([_sample_rule(
            affected_tables=["orders"], affected_columns=["orders.status"]
        )])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["businessrules"][0].get("reviewrequired", False) is False

    def test_no_schema_refs_has_no_binding(self):
        llm_out = json.dumps([_sample_rule(affected_tables=[], affected_columns=[])])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["businessrules"][0]["structureddata"]["has_schema_binding"] is False

    def test_multiple_rules_independent_binding(self):
        llm_out = json.dumps([
            _sample_rule(rule_id="r1", description="Managers approve high-value orders", affected_tables=["orders"], affected_columns=[]),
            _sample_rule(rule_id="r2", description="Cancelled orders cannot be reactivated", affected_tables=["ghost"], affected_columns=[]),
        ])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert len(state["businessrules"]) == 2
        bound = [r for r in state["businessrules"] if r["structureddata"]["has_schema_binding"]]
        unbound = [r for r in state["businessrules"] if not r["structureddata"]["has_schema_binding"]]
        assert len(bound) == 1
        assert len(unbound) == 1
