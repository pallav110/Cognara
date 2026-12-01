"""
Tests for Agent 8 — Role Mapping.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.agents.agent8_role_mapping import agent8_role_mapping
from knowledge_base.models.agent_outputs import RoleMappingItem, RoleMappingsOutput

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

COLUMNS = [
    {"column_id": "orders.manager_id", "table": "orders", "column": "manager_id", "datatype": "int", "nullable": True, "is_primary": False, "is_foreign": True, "is_identifier": True, "is_metric": False, "is_temporal": False},
    {"column_id": "orders.created_by", "table": "orders", "column": "created_by", "datatype": "int", "nullable": True, "is_primary": False, "is_foreign": True, "is_identifier": True, "is_metric": False, "is_temporal": False},
    {"column_id": "orders.owner_emp_no", "table": "orders", "column": "owner_emp_no", "datatype": "varchar(50)", "nullable": True, "is_primary": False, "is_foreign": False, "is_identifier": True, "is_metric": False, "is_temporal": False},
    {"column_id": "orders.status", "table": "orders", "column": "status", "datatype": "varchar(20)", "nullable": True, "is_primary": False, "is_foreign": False, "is_identifier": False, "is_metric": False, "is_temporal": False},
]

SOP = """
Each order must be assigned to a manager who approves it.
The owner of the order is tracked via the employee number.
Orders are created by staff members.
"""

TRIGGERED_STATE = {
    "sop": SOP,
    "columns": COLUMNS,
    "capabilitymap": {"trigger_decisions": {"run_agent8_role_mapping": True}},
}

NOT_TRIGGERED_STATE = {
    "sop": SOP,
    "columns": COLUMNS,
    "capabilitymap": {"trigger_decisions": {"run_agent8_role_mapping": False}},
}


def _mock_llm(content: str):
    """Build a mock satisfying the structured-output contract:
    get_llm_lite() -> llm; llm.with_structured_output(X) -> runnable;
    runnable.ainvoke(prompt) -> RoleMappingsOutput instance."""
    text = content.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    items = json.loads(text) if text else []
    output = RoleMappingsOutput(items=[RoleMappingItem(**it) for it in items])
    runnable = MagicMock()
    runnable.ainvoke = AsyncMock(return_value=output)
    llm = MagicMock()
    llm.with_structured_output = MagicMock(return_value=runnable)
    return llm


def _run(state, llm_content=None):
    if llm_content is not None:
        with patch("knowledge_base.utils.llm_provider.get_llm_lite",
                   return_value=_mock_llm(llm_content)):
            return asyncio.run(agent8_role_mapping(dict(state)))
    return asyncio.run(agent8_role_mapping(dict(state)))


def _sample_mapping(**overrides):
    base = {
        "role_name": "manager",
        "description": "approves orders",
        "table": "orders",
        "column": "manager_id",
        "match_type": "exact",
        "confidence": 0.9,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Trigger gate
# ---------------------------------------------------------------------------

class TestTriggerGate:

    def test_not_triggered_returns_empty(self):
        # Agent 8 no longer uses a trigger gate — it runs unconditionally.
        # With an empty LLM response it returns no role mappings.
        state = _run(NOT_TRIGGERED_STATE, llm_content="[]")
        assert state["rolemappings"] == []

    def test_no_sop_returns_empty(self):
        # No SOP -> DDL-only inference mode (LLM infers roles from column names).
        # With an empty LLM response it returns no role mappings.
        s = {**TRIGGERED_STATE, "sop": ""}
        state = _run(s, llm_content="[]")
        assert state["rolemappings"] == []

    def test_no_capabilitymap_still_runs(self):
        llm_out = json.dumps([_sample_mapping()])
        s = {"sop": SOP, "columns": COLUMNS}
        state = _run(s, llm_content=llm_out)
        assert "rolemappings" in state


# ---------------------------------------------------------------------------
# Extraction and normalization
# ---------------------------------------------------------------------------

class TestRoleMappingExtraction:

    def test_mappings_returned(self):
        llm_out = json.dumps([_sample_mapping()])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert len(state["rolemappings"]) == 1

    def test_mapping_has_required_fields(self):
        llm_out = json.dumps([_sample_mapping()])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        r = state["rolemappings"][0]
        # Check top-level universal KB record fields
        for field in ("type", "sourceagent", "version", "structureddata", "embeddingtext", "metadata", "createdat", "error", "inputhash", "status", "confidence", "fallbackused"):
            assert field in r, f"Missing top-level field: {field}"
        # Check structureddata nested fields
        for field in ("role_name", "description", "table", "column", "column_id", "match_type", "bound"):
            assert field in r["structureddata"], f"Missing structureddata field: {field}"

    def test_type_is_role_mapping(self):
        llm_out = json.dumps([_sample_mapping()])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["rolemappings"][0]["type"] == "role_mapping"

    def test_source_agent_is_agent8(self):
        llm_out = json.dumps([_sample_mapping()])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["rolemappings"][0]["sourceagent"] == "agent8"

    def test_confidence_clamped(self):
        llm_out = json.dumps([_sample_mapping(confidence=99.0)])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["rolemappings"][0]["confidence"] <= 1.0

    def test_empty_response_returns_empty(self):
        state = _run(TRIGGERED_STATE, llm_content="[]")
        assert state["rolemappings"] == []

    def test_llm_failure_returns_empty(self):
        runnable = MagicMock()
        runnable.ainvoke = AsyncMock(side_effect=Exception("timeout"))
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=runnable)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite",
                   return_value=mock_llm):
            state = asyncio.run(agent8_role_mapping(dict(TRIGGERED_STATE)))
        assert state["rolemappings"] == []

    def test_markdown_fence_stripped(self):
        llm_out = "```json\n" + json.dumps([_sample_mapping()]) + "\n```"
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert len(state["rolemappings"]) == 1


# ---------------------------------------------------------------------------
# Match type and binding
# ---------------------------------------------------------------------------

class TestMatchTypeAndBinding:

    def test_exact_match_column_name_contains_role(self):
        # "manager" in "manager_id" → exact
        llm_out = json.dumps([_sample_mapping(
            role_name="manager", table="orders", column="manager_id", match_type="exact"
        )])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        r = state["rolemappings"][0]
        assert r["structureddata"]["match_type"] == "exact"
        assert r["structureddata"]["bound"] is True
        assert r["structureddata"]["column_id"] == "orders.manager_id"

    def test_exact_match_not_flagged_for_review(self):
        llm_out = json.dumps([_sample_mapping(
            role_name="manager", table="orders", column="manager_id", match_type="exact"
        )])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["rolemappings"][0].get("reviewrequired", False) is False

    def test_partial_match_flagged_for_review(self):
        llm_out = json.dumps([_sample_mapping(
            role_name="owner", table="orders", column="owner_emp_no", match_type="partial"
        )])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["rolemappings"][0].get("reviewrequired", False) is True

    def test_semantic_match_flagged_for_review(self):
        llm_out = json.dumps([_sample_mapping(
            role_name="approver", table="orders", column="status", match_type="semantic"
        )])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert state["rolemappings"][0].get("reviewrequired", False) is True

    def test_unknown_column_is_unbound(self):
        llm_out = json.dumps([_sample_mapping(
            table="orders", column="ghost_col", match_type="exact"
        )])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        r = state["rolemappings"][0]
        assert r["structureddata"]["bound"] is False
        assert r["structureddata"]["column_id"] is None
        assert r.get("reviewrequired", False) is True

    def test_null_table_column_is_semantic(self):
        llm_out = json.dumps([_sample_mapping(
            table=None, column=None, match_type="semantic"
        )])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        r = state["rolemappings"][0]
        assert r["structureddata"]["bound"] is False
        assert r["structureddata"]["match_type"] == "semantic"

    def test_deterministic_score_overrides_llm_match_type(self):
        # LLM says "semantic" but column name clearly contains role → should be exact
        llm_out = json.dumps([_sample_mapping(
            role_name="manager", table="orders", column="manager_id", match_type="semantic"
        )])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        # Deterministic scoring should upgrade to exact
        assert state["rolemappings"][0]["structureddata"]["match_type"] == "exact"

    def test_multiple_mappings_independent(self):
        llm_out = json.dumps([
            _sample_mapping(role_name="manager", table="orders", column="manager_id"),
            _sample_mapping(role_name="creator", table="orders", column="created_by"),
        ])
        state = _run(TRIGGERED_STATE, llm_content=llm_out)
        assert len(state["rolemappings"]) == 2
        assert all(r["structureddata"]["bound"] for r in state["rolemappings"])
