"""
Tests for SOP chunking utilities and the agents that use them.

Covers:
  1. prepare_sop_chunks() — splitting, overlap, file separator handling
  2. dedup_records()       — MD5 deduplication
  3. Agent integration     — agents 4–10 call per-chunk LLM, not truncated SOP

Run:
    cd backend && python -m pytest knowledge_base/tests/test_sop_chunking.py -v
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

from knowledge_base.utils.sop_chunker import (
    SOP_CHUNK_OVERLAP,
    SOP_CHUNK_SIZE,
    dedup_records,
    prepare_sop_chunks,
)
from knowledge_base.models.agent_outputs import (
    BusinessRuleItem,
    BusinessRulesOutput,
    ConstraintOutput,
    FlowItem,
    FlowStage,
    FlowsOutput,
    KPIItem,
    KPIsOutput,
    RoleMappingItem,
    RoleMappingsOutput,
)
from knowledge_base.agents.agent4_constraints import agent4_constraints
from knowledge_base.agents.agent7_business_rules import agent7_business_rules
from knowledge_base.agents.agent8_role_mapping import agent8_role_mapping
from knowledge_base.agents.agent9_flows import agent9_flows
from knowledge_base.agents.agent10_kpis import agent10_kpis

# ---------------------------------------------------------------------------
# Shared constants
# ---------------------------------------------------------------------------

_PATCH_LLM = "knowledge_base.utils.llm_provider.get_llm_lite"

# ~260 chars — well under SOP_CHUNK_SIZE (140k)
_SMALL_SOP = "Business rules apply here. Only managers can approve orders above the limit.\n" * 4

# ~154 000 chars — triggers 2 chunks with SOP_CHUNK_SIZE=140k, overlap=14k
_LARGE_SOP = "Business rule: all orders must be approved by a manager before dispatch.\n" * 2200

# Minimal column fixtures (includes all fields agents 8/9 inspect)
_COLUMNS = [
    {
        "column_id": f"tbl.col{i}",
        "table": "tbl",
        "column": f"col{i}",
        "datatype": "varchar",
        "nullable": True,
        "is_primary": False,
        "is_foreign": False,
        "is_identifier": False,
        "is_metric": False,
        "is_temporal": False,
    }
    for i in range(5)
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_llm(output=None):
    """Return (llm, runnable) where llm.with_structured_output() -> runnable and
    runnable.ainvoke(prompt) resolves to `output` (a Pydantic output model)."""
    runnable = MagicMock()
    runnable.ainvoke = AsyncMock(return_value=output)
    llm = MagicMock()
    llm.with_structured_output = MagicMock(return_value=runnable)
    return llm, runnable


def _run(coro):
    """Execute an async coroutine synchronously (each call gets a fresh loop)."""
    return asyncio.run(coro)


# ===========================================================================
# 1. prepare_sop_chunks
# ===========================================================================

class TestPrepareSopChunks:

    def test_empty_string_returns_empty_list(self):
        assert prepare_sop_chunks("") == []

    def test_whitespace_only_returns_empty_list(self):
        assert prepare_sop_chunks("   \n\t  ") == []

    def test_short_sop_produces_exactly_one_chunk(self):
        chunks = prepare_sop_chunks(_SMALL_SOP)
        assert len(chunks) == 1

    def test_short_sop_chunk_contains_content(self):
        chunks = prepare_sop_chunks(_SMALL_SOP)
        assert "Business rules" in chunks[0]

    def test_short_sop_chunk_has_default_label(self):
        chunks = prepare_sop_chunks(_SMALL_SOP)
        assert chunks[0].startswith("--- SOP Document ---")

    def test_large_sop_produces_multiple_chunks(self):
        chunks = prepare_sop_chunks(_LARGE_SOP)
        assert len(chunks) > 1

    def test_large_sop_chunk_content_fits_within_size_limit(self):
        chunks = prepare_sop_chunks(_LARGE_SOP, chunk_size=SOP_CHUNK_SIZE)
        for chunk in chunks:
            header_end = chunk.index("\n") + 1
            content_len = len(chunk) - header_end
            assert content_len <= SOP_CHUNK_SIZE

    def test_overlap_zone_appears_at_start_of_next_chunk(self):
        # Use small chunk and overlap values for deterministic verification
        sop = "A" * 1000
        chunks = prepare_sop_chunks(sop, chunk_size=400, overlap=100)
        assert len(chunks) >= 2
        c0_content = chunks[0][chunks[0].index("\n") + 1:]
        c1_content = chunks[1][chunks[1].index("\n") + 1:]
        overlap_zone = c0_content[-100:]
        assert c1_content.startswith(overlap_zone)

    def test_file_separator_splits_into_separate_chunks(self):
        sop = "--- file1.pdf ---\nContent of file 1.\n--- file2.pdf ---\nContent of file 2."
        chunks = prepare_sop_chunks(sop)
        assert len(chunks) == 2

    def test_file_separator_label_appears_in_chunk_header(self):
        sop = "--- my_report.pdf ---\nSome content here."
        chunks = prepare_sop_chunks(sop)
        assert "my_report.pdf" in chunks[0]

    def test_file_content_isolated_between_chunks(self):
        sop = "--- file1.pdf ---\nContent A.\n--- file2.pdf ---\nContent B."
        chunks = prepare_sop_chunks(sop)
        c0, c1 = chunks[0], chunks[1]
        assert "Content A" in c0 and "Content A" not in c1
        assert "Content B" in c1 and "Content B" not in c0

    def test_large_file_block_chunked_independently(self):
        big_content = "Rule applies.\n" * 11_000   # ~154 000 chars
        sop = f"--- big.pdf ---\n{big_content}\n--- small.pdf ---\nShort content."
        chunks = prepare_sop_chunks(sop)
        big_chunks = [c for c in chunks if "big.pdf" in c]
        small_chunks = [c for c in chunks if "small.pdf" in c]
        assert len(big_chunks) > 1
        assert len(small_chunks) == 1

    def test_custom_chunk_size_produces_correct_count(self):
        sop = "x" * 600
        # step = 200 - 20 = 180; ceil(600 / 180) = 4 chunks
        chunks = prepare_sop_chunks(sop, chunk_size=200, overlap=20)
        assert len(chunks) >= 4

    def test_all_chunks_are_strings(self):
        chunks = prepare_sop_chunks(_SMALL_SOP)
        assert all(isinstance(c, str) for c in chunks)

    def test_chunk_num_label_added_for_split_files(self):
        big_content = "x" * (SOP_CHUNK_SIZE + 1000)
        sop = f"--- report.pdf ---\n{big_content}"
        chunks = prepare_sop_chunks(sop)
        assert any("Chunk 1" in c for c in chunks)
        assert any("Chunk 2" in c for c in chunks)


# ===========================================================================
# 2. dedup_records
# ===========================================================================

class TestDedupRecords:

    @staticmethod
    def _rec(text: str, **extra) -> dict:
        return {"embeddingtext": text, **extra}

    def test_empty_list_returns_empty(self):
        assert dedup_records([]) == []

    def test_all_unique_records_kept(self):
        records = [self._rec("alpha"), self._rec("beta"), self._rec("gamma")]
        assert len(dedup_records(records)) == 3

    def test_duplicate_embeddingtext_drops_second(self):
        records = [self._rec("same text"), self._rec("same text")]
        assert len(dedup_records(records)) == 1

    def test_first_occurrence_wins(self):
        r1 = {"embeddingtext": "dup", "marker": "first"}
        r2 = {"embeddingtext": "dup", "marker": "second"}
        result = dedup_records([r1, r2])
        assert result[0]["marker"] == "first"

    def test_mix_of_unique_and_duplicate(self):
        records = [
            self._rec("a"),
            self._rec("b"),
            self._rec("a"),   # duplicate of first
            self._rec("c"),
        ]
        assert len(dedup_records(records)) == 3

    def test_none_embeddingtext_collapses_duplicates(self):
        # Both hash to md5("") — only first kept
        r1 = {"embeddingtext": None}
        r2 = {"embeddingtext": None}
        assert len(dedup_records([r1, r2])) == 1

    def test_missing_embeddingtext_treated_as_empty(self):
        r1 = {}
        r2 = {}
        assert len(dedup_records([r1, r2])) == 1

    def test_record_fields_preserved(self):
        record = {"embeddingtext": "some text", "type": "constraint", "confidence": 0.9}
        result = dedup_records([record])
        assert result[0]["type"] == "constraint"
        assert result[0]["confidence"] == 0.9

    def test_three_dups_one_kept(self):
        records = [self._rec("x"), self._rec("x"), self._rec("x")]
        assert len(dedup_records(records)) == 1


# ===========================================================================
# 3. Agent integration — SOP chunking behaviour
# ===========================================================================

def _agent7_state(sop: str, trigger: bool = True) -> dict:
    return {
        "sop": sop,
        "columns": _COLUMNS,
        "capabilitymap": {"trigger_decisions": {"run_agent7_business_rules": trigger}},
    }


def _agent8_state(sop: str, trigger: bool = True) -> dict:
    return {
        "sop": sop,
        "columns": _COLUMNS,
        "capabilitymap": {"trigger_decisions": {"run_agent8_role_mapping": trigger}},
    }


def _agent9_state(sop: str, trigger: bool = True) -> dict:
    return {
        "sop": sop,
        "columns": _COLUMNS,
        "capabilitymap": {"trigger_decisions": {"run_agent9_flows": trigger}},
    }


_SAMPLE_METRIC = {
    "structureddata": {
        "metric_name": "total_revenue",
        "aggregation": "SUM",
        "column_id": "tbl.col0",
        "table": "tbl",
        "description": "Total revenue metric",
    }
}


def _agent10_state(sop: str = _SMALL_SOP, trigger: bool = True) -> dict:
    return {
        "sop": sop,
        "metrics": [_SAMPLE_METRIC],
        "derivedlogic": [],
        "columns": _COLUMNS,
        "capabilitymap": {"trigger_decisions": {"run_agent10_kpis": trigger}},
    }


def _agent4_state(sop: str, columns=None, trigger: bool = True) -> dict:
    return {
        "sop": sop,
        "columns": columns if columns is not None else _COLUMNS,
        "capabilitymap": {"trigger_decisions": {"run_agent4_constraints": trigger}},
    }


# ---------------------------------------------------------------------------
# Agent 7 — Business Rules
# ---------------------------------------------------------------------------

class TestAgent7SopChunking:

    def test_small_sop_single_llm_call(self):
        llm, runnable = _make_llm(BusinessRulesOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent7_business_rules(_agent7_state(_SMALL_SOP)))
        assert runnable.ainvoke.call_count == 1

    def test_large_sop_multiple_llm_calls(self):
        llm, runnable = _make_llm(BusinessRulesOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent7_business_rules(_agent7_state(_LARGE_SOP)))
        assert runnable.ainvoke.call_count > 1

    def test_trigger_false_no_llm_calls(self):
        llm, runnable = _make_llm(BusinessRulesOutput())
        with patch(_PATCH_LLM, return_value=llm):
            result = _run(agent7_business_rules(_agent7_state(_SMALL_SOP, trigger=False)))
        assert runnable.ainvoke.call_count == 0
        assert result["businessrules"] == []

    def test_full_column_list_in_prompt(self):
        llm, runnable = _make_llm(BusinessRulesOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent7_business_rules(_agent7_state(_SMALL_SOP)))
        prompt = runnable.ainvoke.call_args[0][0]
        for col in _COLUMNS:
            assert f"tbl.{col['column']}" in prompt

    def test_duplicate_records_from_overlap_collapsed(self):
        rule = BusinessRuleItem(
            rule_id="dup_rule",
            rule_type="access_control",
            description="Only admins may delete records",
            affected_tables=[],
            affected_columns=[],
            confidence=0.8,
        )
        llm, runnable = _make_llm(BusinessRulesOutput(items=[rule]))
        # SOP large enough to produce 2 chunks, both return the same rule
        sop = "x" * (SOP_CHUNK_SIZE + SOP_CHUNK_OVERLAP + 500)
        with patch(_PATCH_LLM, return_value=llm):
            result = _run(agent7_business_rules(_agent7_state(sop)))
        rule_ids = [r["structureddata"]["rule_id"] for r in result["businessrules"]]
        assert rule_ids.count("dup_rule") == 1

    def test_empty_sop_no_llm_calls(self):
        llm, runnable = _make_llm(BusinessRulesOutput())
        with patch(_PATCH_LLM, return_value=llm):
            result = _run(agent7_business_rules({**_agent7_state(_SMALL_SOP), "sop": ""}))
        assert runnable.ainvoke.call_count == 0
        assert result["businessrules"] == []


# ---------------------------------------------------------------------------
# Agent 8 — Role Mapping
# ---------------------------------------------------------------------------

class TestAgent8SopChunking:

    def test_small_sop_single_llm_call(self):
        llm, runnable = _make_llm(RoleMappingsOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent8_role_mapping(_agent8_state(_SMALL_SOP)))
        assert runnable.ainvoke.call_count == 1

    def test_large_sop_multiple_llm_calls(self):
        llm, runnable = _make_llm(RoleMappingsOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent8_role_mapping(_agent8_state(_LARGE_SOP)))
        assert runnable.ainvoke.call_count > 1

    def test_trigger_false_no_llm_calls(self):
        # Agent 8 no longer gates on the trigger flag — it always runs and
        # returns an empty list when the LLM produces no role mappings.
        llm, runnable = _make_llm(RoleMappingsOutput())
        with patch(_PATCH_LLM, return_value=llm):
            result = _run(agent8_role_mapping(_agent8_state(_SMALL_SOP, trigger=False)))
        assert runnable.ainvoke.call_count == 1
        assert result["rolemappings"] == []

    def test_full_column_list_in_prompt(self):
        llm, runnable = _make_llm(RoleMappingsOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent8_role_mapping(_agent8_state(_SMALL_SOP)))
        prompt = runnable.ainvoke.call_args[0][0]
        for col in _COLUMNS:
            assert f"tbl.{col['column']}" in prompt


# ---------------------------------------------------------------------------
# Agent 9 — Flows
# ---------------------------------------------------------------------------

class TestAgent9SopChunking:

    def test_small_sop_single_llm_call(self):
        llm, runnable = _make_llm(FlowsOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent9_flows(_agent9_state(_SMALL_SOP)))
        assert runnable.ainvoke.call_count == 1

    def test_large_sop_multiple_llm_calls(self):
        llm, runnable = _make_llm(FlowsOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent9_flows(_agent9_state(_LARGE_SOP)))
        assert runnable.ainvoke.call_count > 1

    def test_trigger_false_no_llm_calls(self):
        # Agent 9 no longer gates on the trigger flag — it always runs and
        # returns an empty list when the LLM produces no flows.
        llm, runnable = _make_llm(FlowsOutput())
        with patch(_PATCH_LLM, return_value=llm):
            result = _run(agent9_flows(_agent9_state(_SMALL_SOP, trigger=False)))
        assert runnable.ainvoke.call_count == 1
        assert result["flows"] == []

    def test_full_column_list_in_prompt(self):
        llm, runnable = _make_llm(FlowsOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent9_flows(_agent9_state(_SMALL_SOP)))
        prompt = runnable.ainvoke.call_args[0][0]
        for col in _COLUMNS:
            assert f"tbl.{col['column']}" in prompt


# ---------------------------------------------------------------------------
# Agent 10 — KPIs (now receives SOP)
# ---------------------------------------------------------------------------

class TestAgent10SopInput:

    def test_sop_text_appears_in_prompt(self):
        llm, runnable = _make_llm(KPIsOutput())
        unique_marker = "UNIQUE_SOP_CONTENT_XYZ_42"
        sop = f"{unique_marker} — business rule about approvals."
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent10_kpis(_agent10_state(sop=sop)))
        prompt = runnable.ainvoke.call_args[0][0]
        assert unique_marker in prompt

    def test_small_sop_single_llm_call(self):
        llm, runnable = _make_llm(KPIsOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent10_kpis(_agent10_state(sop=_SMALL_SOP)))
        assert runnable.ainvoke.call_count == 1

    def test_large_sop_multiple_llm_calls(self):
        llm, runnable = _make_llm(KPIsOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent10_kpis(_agent10_state(sop=_LARGE_SOP)))
        assert runnable.ainvoke.call_count > 1

    def test_empty_sop_uses_placeholder_single_call(self):
        llm, runnable = _make_llm(KPIsOutput())
        state = _agent10_state(sop="")
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent10_kpis(state))
        assert runnable.ainvoke.call_count == 1

    def test_metrics_summary_in_prompt(self):
        llm, runnable = _make_llm(KPIsOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent10_kpis(_agent10_state()))
        prompt = runnable.ainvoke.call_args[0][0]
        assert "total_revenue" in prompt

    def test_trigger_false_no_llm_calls(self):
        llm, runnable = _make_llm(KPIsOutput())
        with patch(_PATCH_LLM, return_value=llm):
            result = _run(agent10_kpis(_agent10_state(trigger=False)))
        assert runnable.ainvoke.call_count == 0
        assert result["kpis"] == []


# ---------------------------------------------------------------------------
# Agent 4 — Constraints (replaced table batching with SOP chunking)
# ---------------------------------------------------------------------------

class TestAgent4SopChunking:

    def test_small_sop_single_llm_call(self):
        llm, runnable = _make_llm(ConstraintOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent4_constraints(_agent4_state(_SMALL_SOP)))
        assert runnable.ainvoke.call_count == 1

    def test_large_sop_multiple_llm_calls(self):
        llm, runnable = _make_llm(ConstraintOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent4_constraints(_agent4_state(_LARGE_SOP)))
        assert runnable.ainvoke.call_count > 1

    def test_trigger_false_no_llm_calls(self):
        llm, runnable = _make_llm(ConstraintOutput())
        with patch(_PATCH_LLM, return_value=llm):
            result = _run(agent4_constraints(_agent4_state(_SMALL_SOP, trigger=False)))
        assert runnable.ainvoke.call_count == 0
        assert result["constraints"] == []

    def test_all_columns_in_prompt_exceeding_old_batch_size(self):
        """All 25 columns appear in the prompt — old batch cap of 20 tables is gone."""
        many_cols = [
            {
                "column_id": f"t{i}.col",
                "table": f"t{i}",
                "column": "col",
                "datatype": "varchar",
                "nullable": True,
                "is_primary": False,
                "is_foreign": False,
                "is_identifier": False,
                "is_metric": False,
                "is_temporal": False,
            }
            for i in range(25)
        ]
        llm, runnable = _make_llm(ConstraintOutput())
        with patch(_PATCH_LLM, return_value=llm):
            _run(agent4_constraints(_agent4_state(_SMALL_SOP, columns=many_cols)))
        prompt = runnable.ainvoke.call_args[0][0]
        for i in range(25):
            assert f"t{i}.col" in prompt
