"""
Agent 0 — Integration tests using REAL input files from knowledge_base/inputs/.

Four scenarios:
  S1 — Real DDL + real SOP (sales-production-lifecycle.txt)
       → agent7 (business_rules) and agent10 (kpis) MUST trigger
       → agents 4/5/6 expected to trigger on rich SOP content

  S2 — Real DDL + empty CSV (simulates the reported empty-CSV upload bug)
       → LLM judges trivial content → all sop_flags False
       → NO conditional agents trigger (agents 8+9 always-run, not in trigger_decisions)

  S3 — Real DDL + unrelated doc (artwork-logo-documentation.txt)
       → no policy/KPI content → agent7 and agent10 must NOT trigger

  S4 — Real DDL, no SOP at all
       → no LLM call
       → all trigger_decisions False (agents 8+9 always-run outside trigger_decisions)

Run:
    cd api/backend
    py -m pytest knowledge_base/tests/test_agent0_real_inputs.py -v
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.agents.agent0_capability import agent0_capability_detector
from knowledge_base.models.agent_outputs import SOPFlags

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_BASE             = Path(__file__).parent.parent / "inputs"
_DDL_PATH         = _BASE / "ddl" / "mavenerp.txt"
_SOP_REAL_PATH    = _BASE / "sop" / "sales-production-lifecycle.txt"
_SOP_UNRELATED_PATH = _BASE / "sop" / "artwork-logo-documentation.txt"

for _p in (_DDL_PATH, _SOP_REAL_PATH, _SOP_UNRELATED_PATH):
    if not _p.exists():
        raise FileNotFoundError(f"Required input file missing: {_p}")

DDL_TEXT          = _DDL_PATH.read_text(encoding="utf-8")
SOP_REAL_TEXT     = _SOP_REAL_PATH.read_text(encoding="utf-8")
SOP_UNRELATED_TEXT = _SOP_UNRELATED_PATH.read_text(encoding="utf-8")

EMPTY_CSV_PLACEHOLDER = "--- may20thtestingCSV.csv ---\n### CSV: may20thtestingCSV.csv\n\n(empty file)"
ORG_DESCRIPTION_ONLY  = "--- Organization Description ---\nMaven ERP — a garment manufacturing ERP system."
EMPTY_CSV_SOP         = ORG_DESCRIPTION_ONLY + "\n\n" + EMPTY_CSV_PLACEHOLDER

_ALL_DIMS = ("metrics", "constraints", "derived_logic", "role_mapping",
             "flows", "business_rules", "kpis")

TRIGGER_KEYS = (
    "run_agent4_constraints",
    "run_agent5_metrics",
    "run_agent6_derived_logic",
    "run_agent7_business_rules",
    "run_agent10_kpis",
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_mock_llm(flags: dict):
    result = SOPFlags(**{k: bool(flags.get(k, False)) for k in _ALL_DIMS})
    structured = MagicMock()
    structured.ainvoke = AsyncMock(return_value=result)
    llm = MagicMock()
    llm.with_structured_output = MagicMock(return_value=structured)
    return llm


def _run(ddl: str, sop: str, llm_flags: dict | None = None) -> dict:
    if llm_flags is not None:
        mock_llm = _make_mock_llm(llm_flags)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
            return asyncio.run(agent0_capability_detector({"ddl": ddl, "sop": sop}))
    return asyncio.run(agent0_capability_detector({"ddl": ddl, "sop": sop}))


def _td(state: dict) -> dict:
    return state["capabilitymap"]["trigger_decisions"]


def _flags(state: dict) -> dict:
    return state["capabilitymap"]["sop_flags"]


# ---------------------------------------------------------------------------
# S1 — Real DDL + Real SOP
# LLM returns realistic flags for a rich business SOP.
# Expected: agent7 + agent10 trigger, plus others from SOP content.
# ---------------------------------------------------------------------------

class TestRealDDLRealSOP:

    _LLM = {
        "metrics": True, "constraints": True, "derived_logic": False,
        "role_mapping": True, "flows": True,
        "business_rules": True, "kpis": True,
    }

    def _state(self):
        return _run(DDL_TEXT, SOP_REAL_TEXT, self._LLM)

    def test_pipeline_does_not_halt(self):
        assert self._state()["halt"] is False

    def test_ddl_valid(self):
        assert self._state()["capabilitymap"]["ddl_valid"] is True

    def test_has_sop_true(self):
        assert self._state()["capabilitymap"]["has_sop"] is True

    def test_agent7_business_rules_triggers(self):
        assert _td(self._state())["run_agent7_business_rules"] is True

    def test_agent10_kpis_triggers(self):
        assert _td(self._state())["run_agent10_kpis"] is True

    def test_agent5_metrics_triggers(self):
        assert _td(self._state())["run_agent5_metrics"] is True

    def test_agent4_constraints_triggers(self):
        assert _td(self._state())["run_agent4_constraints"] is True

    def test_sop_chunk_count_nonzero(self):
        assert self._state()["capabilitymap"]["sop_chunk_count"] >= 1

    def test_trigger_decisions_has_5_keys(self):
        assert len(_td(self._state())) == 5

    def test_no_agent8_9_in_trigger_decisions(self):
        td = _td(self._state())
        assert "run_agent8_role_mapping" not in td
        assert "run_agent9_flows" not in td

    def test_sop_flags_business_rules_true(self):
        assert _flags(self._state())["business_rules"] is True

    def test_sop_flags_kpis_true(self):
        assert _flags(self._state())["kpis"] is True


# ---------------------------------------------------------------------------
# S2 — Real DDL + Empty CSV SOP (the reported bug case)
# LLM sees trivial content → all flags False → no conditional agents trigger.
# ---------------------------------------------------------------------------

class TestRealDDLEmptyCSV:

    _LLM = {k: False for k in _ALL_DIMS}

    def _state(self):
        return _run(DDL_TEXT, EMPTY_CSV_SOP, self._LLM)

    def test_pipeline_does_not_halt(self):
        assert self._state()["halt"] is False

    def test_has_sop_true_but_trivial(self):
        assert self._state()["capabilitymap"]["has_sop"] is True

    def test_agent7_does_NOT_trigger(self):
        assert _td(self._state())["run_agent7_business_rules"] is False, (
            "BUG: Agent 7 triggered on empty CSV SOP"
        )

    def test_agent10_does_NOT_trigger(self):
        assert _td(self._state())["run_agent10_kpis"] is False, (
            "BUG: Agent 10 triggered on empty CSV SOP"
        )

    def test_all_conditional_agents_false(self):
        td = _td(self._state())
        assert all(v is False for v in td.values()), (
            f"BUG: conditional agents triggered on trivial SOP: {td}"
        )

    def test_sop_flags_all_false(self):
        assert all(v is False for v in _flags(self._state()).values())

    def test_empty_string_sop_also_blocks(self):
        state = _run(DDL_TEXT, "")
        td = _td(state)
        assert td["run_agent7_business_rules"] is False
        assert td["run_agent10_kpis"] is False
        assert state["capabilitymap"]["has_sop"] is False
        assert state["capabilitymap"]["sop_chunk_count"] == 0


# ---------------------------------------------------------------------------
# S3 — Real DDL + Unrelated Doc (artwork logo documentation)
# LLM sees no policy/KPI content → agent7 and agent10 must NOT trigger.
# ---------------------------------------------------------------------------

class TestRealDDLUnrelatedDoc:

    _LLM = {
        "metrics": False, "constraints": False, "derived_logic": False,
        "role_mapping": False, "flows": False,
        "business_rules": False, "kpis": False,
    }

    def _state(self):
        return _run(DDL_TEXT, SOP_UNRELATED_TEXT, self._LLM)

    def test_pipeline_does_not_halt(self):
        assert self._state()["halt"] is False

    def test_has_sop_true(self):
        assert self._state()["capabilitymap"]["has_sop"] is True

    def test_agent7_does_NOT_trigger(self):
        assert _td(self._state())["run_agent7_business_rules"] is False

    def test_agent10_does_NOT_trigger(self):
        assert _td(self._state())["run_agent10_kpis"] is False

    def test_all_conditional_agents_false(self):
        assert all(v is False for v in _td(self._state()).values())

    def test_sop_flags_all_false(self):
        assert all(v is False for v in _flags(self._state()).values())


# ---------------------------------------------------------------------------
# S4 — Real DDL, no SOP at all
# No LLM call. All trigger_decisions False. Agents 8+9 always-run (not in dict).
# ---------------------------------------------------------------------------

class TestRealDDLNoSOP:

    def _state(self):
        return asyncio.run(agent0_capability_detector({"ddl": DDL_TEXT, "sop": ""}))

    def test_pipeline_does_not_halt(self):
        assert self._state()["halt"] is False

    def test_ddl_valid(self):
        assert self._state()["capabilitymap"]["ddl_valid"] is True

    def test_has_sop_false(self):
        assert self._state()["capabilitymap"]["has_sop"] is False

    def test_sop_chunk_count_zero(self):
        assert self._state()["capabilitymap"]["sop_chunk_count"] == 0

    def test_all_trigger_decisions_false(self):
        td = _td(self._state())
        assert all(v is False for v in td.values())

    def test_agent7_does_NOT_trigger(self):
        assert _td(self._state())["run_agent7_business_rules"] is False

    def test_agent10_does_NOT_trigger(self):
        assert _td(self._state())["run_agent10_kpis"] is False

    def test_no_agent8_9_in_trigger_decisions(self):
        td = _td(self._state())
        assert "run_agent8_role_mapping" not in td
        assert "run_agent9_flows" not in td

    def test_trigger_decisions_has_5_keys(self):
        assert len(_td(self._state())) == 5
