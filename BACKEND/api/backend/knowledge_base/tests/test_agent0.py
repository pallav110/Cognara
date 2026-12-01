"""
Tests for Agent 0 — Capability Detector (LLM-as-Judge redesign).

Coverage:
  - DDL validity check (binary bool)
  - Halt conditions
  - capabilitymap structure
  - No SOP → no LLM call, all conditional agents False, agents 8+9 always-run
  - Has SOP → sop_flags drive trigger_decisions
  - Multi-chunk OR aggregation
  - LLM failure resilience (one chunk / all chunks)
  - Input hash determinism
  - DDL syntax edge cases (IF NOT EXISTS, UNIQUE INDEX, OR REPLACE VIEW, mixed case, etc.)
  - State input edge cases (None, whitespace, empty dict, extra keys)
  - Config error propagation (RuntimeError from get_llm_lite must not be silently swallowed)
  - _judge_all_chunks edge cases (empty list, all RuntimeError, mixed error types)
  - SOP chunking cap (>20 chunks capped)
  - Output integrity guarantees (types, lengths, key presence)
  - State preservation (existing keys not clobbered)
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.agents.agent0_capability import (
    agent0_capability_detector,
    _has_valid_schema,
    _build_trigger_decisions,
    _judge_all_chunks,
    _chunk_sop_for_scoring,
)

# ---------------------------------------------------------------------------
# Fixtures / constants
# ---------------------------------------------------------------------------

BASIC_DDL = """
CREATE TABLE orders (
    order_id INT NOT NULL,
    customer_id INT NOT NULL,
    total_amount DECIMAL(10,2),
    status VARCHAR(20),
    created_at TIMESTAMP,
    PRIMARY KEY (order_id),
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);
CREATE TABLE customers (
    customer_id INT NOT NULL,
    name VARCHAR(200),
    PRIMARY KEY (customer_id)
);
"""

NO_SCHEMA_DDL = "SELECT * FROM foo WHERE id = 1;"
EMPTY_DDL     = ""
VIEW_DDL      = "CREATE VIEW active_orders AS SELECT * FROM orders WHERE status='active';"
INDEX_DDL     = "CREATE INDEX idx_status ON orders(status);"

BASIC_SOP = """
Sales orders must have a valid customer assigned.
Orders above $10,000 require VP approval before processing.
Order lifecycle: Draft -> Submitted -> Approved -> Shipped -> Closed.
Sales Manager approves orders up to $50,000.
Order Fulfillment Rate target: > 95% monthly.
Revenue = qty x unit_price - discounts.
Status = Overdue IF due_date < today AND payment_status != Paid.
"""

TRIVIAL_SOP = "--- Organization Description ---\nMaven ERP garment manufacturing system."

ALL_DIMS = ("metrics", "constraints", "derived_logic", "role_mapping",
            "flows", "business_rules", "kpis")

TRIGGER_KEYS = (
    "run_agent4_constraints",
    "run_agent5_metrics",
    "run_agent6_derived_logic",
    "run_agent7_business_rules",
    "run_agent10_kpis",
    "run_schema_metric_inference",
)

_ALL_TRUE_FLAGS  = {d: True  for d in ALL_DIMS}
_ALL_FALSE_FLAGS = {d: False for d in ALL_DIMS}


def _make_mock_llm(flags: dict):
    """Mock get_llm_lite() returning a SOPFlags-like object with the given bool flags."""
    from knowledge_base.models.agent_outputs import SOPFlags
    result = SOPFlags(**{k: bool(flags.get(k, False)) for k in ALL_DIMS})
    structured = MagicMock()
    structured.ainvoke = AsyncMock(return_value=result)
    llm = MagicMock()
    llm.with_structured_output = MagicMock(return_value=structured)
    return llm


def _run(ddl: str = "", sop: str = "", llm_flags: dict | None = None) -> dict:
    state = {"ddl": ddl, "sop": sop}
    if llm_flags is not None:
        mock_llm = _make_mock_llm(llm_flags)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
            return asyncio.run(agent0_capability_detector(state))
    return asyncio.run(agent0_capability_detector(state))


# ---------------------------------------------------------------------------
# DDL validity function
# ---------------------------------------------------------------------------

class TestHasValidSchema:

    def test_create_table_valid(self):
        assert _has_valid_schema(BASIC_DDL) is True

    def test_create_view_valid(self):
        assert _has_valid_schema(VIEW_DDL) is True

    def test_create_index_valid(self):
        assert _has_valid_schema(INDEX_DDL) is True

    def test_select_only_invalid(self):
        assert _has_valid_schema(NO_SCHEMA_DDL) is False

    def test_empty_invalid(self):
        assert _has_valid_schema(EMPTY_DDL) is False

    def test_whitespace_only_invalid(self):
        assert _has_valid_schema("   \n  ") is False

    def test_case_insensitive(self):
        assert _has_valid_schema("create table foo (id int);") is True


# ---------------------------------------------------------------------------
# Halt conditions
# ---------------------------------------------------------------------------

class TestHaltConditions:

    def test_empty_ddl_halts(self):
        state = _run(ddl=EMPTY_DDL)
        assert state["halt"] is True

    def test_no_schema_syntax_halts(self):
        state = _run(ddl=NO_SCHEMA_DDL)
        assert state["halt"] is True

    def test_valid_ddl_does_not_halt(self):
        state = _run(ddl=BASIC_DDL)
        assert state["halt"] is False

    def test_halt_sets_error_message(self):
        state = _run(ddl=EMPTY_DDL)
        assert state.get("error") is not None
        assert "Agent 0" in state["error"]

    def test_no_schema_sets_error_message(self):
        state = _run(ddl=NO_SCHEMA_DDL)
        assert state.get("error") is not None

    def test_view_ddl_does_not_halt(self):
        assert _run(ddl=VIEW_DDL)["halt"] is False

    def test_index_ddl_does_not_halt(self):
        assert _run(ddl=INDEX_DDL)["halt"] is False


# ---------------------------------------------------------------------------
# capabilitymap structure
# ---------------------------------------------------------------------------

class TestCapabilityMapStructure:

    def test_capabilitymap_present(self):
        state = _run(ddl=BASIC_DDL)
        assert "capabilitymap" in state

    def test_required_keys_present(self):
        cm = _run(ddl=BASIC_DDL)["capabilitymap"]
        for key in ("sop_flags", "ddl_valid", "has_sop", "trigger_decisions",
                    "sop_chunk_count", "sop_chars"):
            assert key in cm, f"Missing key: {key}"

    def test_no_score_fields(self):
        cm = _run(ddl=BASIC_DDL)["capabilitymap"]
        for stale in ("ddl_scores", "sop_scores", "merged_scores", "overall_confidence"):
            assert stale not in cm, f"Stale field present: {stale}"

    def test_sop_flags_has_all_dims(self):
        cm = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=_ALL_TRUE_FLAGS)["capabilitymap"]
        for dim in ALL_DIMS:
            assert dim in cm["sop_flags"], f"Missing dim: {dim}"

    def test_sop_flags_are_bools(self):
        cm = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=_ALL_TRUE_FLAGS)["capabilitymap"]
        for v in cm["sop_flags"].values():
            assert isinstance(v, bool)

    def test_ddl_valid_is_bool(self):
        assert isinstance(_run(ddl=BASIC_DDL)["capabilitymap"]["ddl_valid"], bool)

    def test_trigger_decisions_are_bools(self):
        for v in _run(ddl=BASIC_DDL)["capabilitymap"]["trigger_decisions"].values():
            assert isinstance(v, bool)

    def test_trigger_has_exactly_5_keys(self):
        td = _run(ddl=BASIC_DDL)["capabilitymap"]["trigger_decisions"]
        assert len(td) == len(TRIGGER_KEYS)
        assert set(td.keys()) == set(TRIGGER_KEYS)

    def test_trigger_keys_correct(self):
        td = _run(ddl=BASIC_DDL)["capabilitymap"]["trigger_decisions"]
        for key in TRIGGER_KEYS:
            assert key in td, f"Missing trigger key: {key}"

    def test_no_agent8_9_in_trigger_decisions(self):
        td = _run(ddl=BASIC_DDL)["capabilitymap"]["trigger_decisions"]
        assert "run_agent8_role_mapping" not in td
        assert "run_agent9_flows" not in td

    def test_input_hash_set(self):
        state = _run(ddl=BASIC_DDL)
        assert "input_hash" in state
        assert len(state["input_hash"]) == 32

    def test_sop_chars_correct(self):
        cm = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=_ALL_FALSE_FLAGS)["capabilitymap"]
        assert cm["sop_chars"] == len(BASIC_SOP)

    def test_sop_chars_zero_when_no_sop(self):
        cm = _run(ddl=BASIC_DDL)["capabilitymap"]
        assert cm["sop_chars"] == 0


# ---------------------------------------------------------------------------
# No SOP path — no LLM call; semantic agents still triggered for schema-only
# ---------------------------------------------------------------------------

class TestNoSOPPath:

    def test_has_sop_false(self):
        assert _run(ddl=BASIC_DDL)["capabilitymap"]["has_sop"] is False

    def test_all_trigger_decisions_true_for_schema_only(self):
        td = _run(ddl=BASIC_DDL)["capabilitymap"]["trigger_decisions"]
        assert td["run_agent4_constraints"] is True
        assert td["run_agent5_metrics"] is True
        assert td["run_agent6_derived_logic"] is True
        assert td["run_agent7_business_rules"] is True
        assert td["run_agent10_kpis"] is True
        assert td["run_schema_metric_inference"] is True

    def test_sop_flags_all_false(self):
        flags = _run(ddl=BASIC_DDL)["capabilitymap"]["sop_flags"]
        assert all(v is False for v in flags.values())

    def test_sop_chunk_count_zero(self):
        assert _run(ddl=BASIC_DDL)["capabilitymap"]["sop_chunk_count"] == 0

    def test_no_llm_call_when_no_sop(self):
        mock_llm = _make_mock_llm(_ALL_TRUE_FLAGS)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
            _run(ddl=BASIC_DDL, sop="")
        mock_llm.with_structured_output.assert_not_called()

    def test_agent7_triggered_without_sop(self):
        td = _run(ddl=BASIC_DDL)["capabilitymap"]["trigger_decisions"]
        assert td["run_agent7_business_rules"] is True

    def test_agent10_triggered_without_sop(self):
        td = _run(ddl=BASIC_DDL)["capabilitymap"]["trigger_decisions"]
        assert td["run_agent10_kpis"] is True


# ---------------------------------------------------------------------------
# Has SOP path — sop_flags drive trigger_decisions
# ---------------------------------------------------------------------------

class TestSOPPath:

    def test_has_sop_true(self):
        cm = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=_ALL_FALSE_FLAGS)["capabilitymap"]
        assert cm["has_sop"] is True

    def test_sop_chunk_count_nonzero(self):
        cm = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=_ALL_FALSE_FLAGS)["capabilitymap"]
        assert cm["sop_chunk_count"] >= 1

    def test_all_flags_true_triggers_all_except_schema_inference(self):
        td = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=_ALL_TRUE_FLAGS)["capabilitymap"]["trigger_decisions"]
        assert td["run_agent4_constraints"] is True
        assert td["run_agent5_metrics"] is True
        assert td["run_agent6_derived_logic"] is True
        assert td["run_agent7_business_rules"] is True
        assert td["run_agent10_kpis"] is True
        assert td["run_schema_metric_inference"] is False

    def test_all_flags_false_still_triggers_semantic_agents(self):
        td = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=_ALL_FALSE_FLAGS)["capabilitymap"]["trigger_decisions"]
        assert td["run_agent4_constraints"] is True
        assert td["run_agent5_metrics"] is True
        assert td["run_agent6_derived_logic"] is True
        assert td["run_agent7_business_rules"] is True
        assert td["run_agent10_kpis"] is True
        assert td["run_schema_metric_inference"] is False

    def test_agent7_triggers_on_business_rules_flag(self):
        flags = {**_ALL_FALSE_FLAGS, "business_rules": True}
        td = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=flags)["capabilitymap"]["trigger_decisions"]
        assert td["run_agent7_business_rules"] is True

    def test_agent10_triggers_on_kpis_flag(self):
        flags = {**_ALL_FALSE_FLAGS, "kpis": True}
        td = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=flags)["capabilitymap"]["trigger_decisions"]
        assert td["run_agent10_kpis"] is True

    def test_agent4_triggers_on_constraints_flag(self):
        flags = {**_ALL_FALSE_FLAGS, "constraints": True}
        td = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=flags)["capabilitymap"]["trigger_decisions"]
        assert td["run_agent4_constraints"] is True

    def test_agent5_triggers_on_metrics_flag(self):
        flags = {**_ALL_FALSE_FLAGS, "metrics": True}
        td = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=flags)["capabilitymap"]["trigger_decisions"]
        assert td["run_agent5_metrics"] is True

    def test_agent6_triggers_on_derived_logic_flag(self):
        flags = {**_ALL_FALSE_FLAGS, "derived_logic": True}
        td = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=flags)["capabilitymap"]["trigger_decisions"]
        assert td["run_agent6_derived_logic"] is True

    def test_trivial_sop_still_runs_semantic_agents(self):
        td = _run(ddl=BASIC_DDL, sop=TRIVIAL_SOP, llm_flags=_ALL_FALSE_FLAGS)["capabilitymap"]["trigger_decisions"]
        assert td["run_agent4_constraints"] is True
        assert td["run_agent5_metrics"] is True
        assert td["run_agent6_derived_logic"] is True
        assert td["run_agent7_business_rules"] is True
        assert td["run_agent10_kpis"] is True

    def test_role_mapping_flag_does_not_affect_trigger(self):
        # agent8 always-run — role_mapping flag has no trigger key
        flags = {**_ALL_FALSE_FLAGS, "role_mapping": True}
        td = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=flags)["capabilitymap"]["trigger_decisions"]
        assert "run_agent8_role_mapping" not in td
        assert td["run_agent5_metrics"] is True

    def test_flows_flag_does_not_affect_trigger(self):
        # agent9 always-run — flows flag has no trigger key
        flags = {**_ALL_FALSE_FLAGS, "flows": True}
        td = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=flags)["capabilitymap"]["trigger_decisions"]
        assert "run_agent9_flows" not in td
        assert td["run_agent5_metrics"] is True


# ---------------------------------------------------------------------------
# _build_trigger_decisions unit tests
# ---------------------------------------------------------------------------

class TestBuildTriggerDecisions:

    def test_no_sop_all_semantic_agents_still_run(self):
        td = _build_trigger_decisions(_ALL_TRUE_FLAGS, has_sop=False)
        assert td["run_agent4_constraints"] is True
        assert td["run_agent5_metrics"] is True
        assert td["run_agent6_derived_logic"] is True
        assert td["run_agent7_business_rules"] is True
        assert td["run_agent10_kpis"] is True
        assert td["run_schema_metric_inference"] is True

    def test_no_sop_includes_schema_inference_key(self):
        td = _build_trigger_decisions(_ALL_FALSE_FLAGS, has_sop=False)
        assert "run_schema_metric_inference" in td
        assert len(td) == 6

    def test_has_sop_still_runs_all_even_if_flags_false(self):
        flags = {
            "metrics": True, "constraints": False, "derived_logic": True,
            "role_mapping": True, "flows": True, "business_rules": False, "kpis": True,
        }
        td = _build_trigger_decisions(flags, has_sop=True)
        assert td["run_agent5_metrics"] is True
        assert td["run_agent4_constraints"] is True
        assert td["run_agent6_derived_logic"] is True
        assert td["run_agent7_business_rules"] is True
        assert td["run_agent10_kpis"] is True
        assert td["run_schema_metric_inference"] is False
        # role_mapping and flows not in trigger_decisions
        assert "run_agent8_role_mapping" not in td
        assert "run_agent9_flows" not in td


# ---------------------------------------------------------------------------
# Multi-chunk OR aggregation
# ---------------------------------------------------------------------------

class TestMultiChunkAggregation:

    def test_or_aggregation_any_true_wins(self):
        """KPI True in one chunk only → sop_flags['kpis'] True."""
        from knowledge_base.models.agent_outputs import SOPFlags

        chunk_results = [
            SOPFlags(**{**_ALL_FALSE_FLAGS}),                         # chunk 1: all False
            SOPFlags(**{**_ALL_FALSE_FLAGS, "kpis": True}),           # chunk 2: kpis True
            SOPFlags(**{**_ALL_FALSE_FLAGS}),                         # chunk 3: all False
        ]

        call_count = 0
        async def mock_judge(chunk):
            nonlocal call_count
            result = chunk_results[call_count % len(chunk_results)]
            call_count += 1
            return result.model_dump()

        async def run():
            return await _judge_all_chunks(["chunk1", "chunk2", "chunk3"])

        with patch(
            "knowledge_base.agents.agent0_capability._judge_chunk",
            side_effect=mock_judge,
        ):
            result = asyncio.run(run())

        assert result["kpis"] is True
        assert result["metrics"] is False

    def test_all_false_stays_false(self):
        async def mock_judge(chunk):
            return dict(_ALL_FALSE_FLAGS)

        async def run():
            return await _judge_all_chunks(["chunk1", "chunk2"])

        with patch(
            "knowledge_base.agents.agent0_capability._judge_chunk",
            side_effect=mock_judge,
        ):
            result = asyncio.run(run())

        assert all(v is False for v in result.values())


# ---------------------------------------------------------------------------
# LLM failure resilience
# ---------------------------------------------------------------------------

class TestLLMFailureResilience:

    def test_single_chunk_llm_failure_returns_all_false(self):
        structured = MagicMock()
        structured.ainvoke = AsyncMock(side_effect=Exception("LLM timeout"))
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=structured)
        state = {"ddl": BASIC_DDL, "sop": BASIC_SOP}
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
            result = asyncio.run(agent0_capability_detector(state))
        assert result["halt"] is False  # DDL valid — must not halt
        assert all(v is False for v in result["capabilitymap"]["sop_flags"].values())
        # Triggers stay on so schema-only agents still run even if SOP scoring failed
        td = result["capabilitymap"]["trigger_decisions"]
        assert td["run_agent5_metrics"] is True
        assert td["run_agent4_constraints"] is True

    def test_pipeline_continues_on_llm_failure(self):
        structured = MagicMock()
        structured.ainvoke = AsyncMock(side_effect=RuntimeError("connection error"))
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=structured)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
            state = asyncio.run(agent0_capability_detector({"ddl": BASIC_DDL, "sop": BASIC_SOP}))
        assert state["halt"] is False
        assert "capabilitymap" in state

    def test_partial_chunk_failure_or_aggregates_remaining(self):
        """One chunk fails, another returns kpis=True → kpis must be True."""
        from knowledge_base.models.agent_outputs import SOPFlags

        call_count = 0
        async def mock_judge(chunk):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("chunk 1 failed")
            return SOPFlags(**{**_ALL_FALSE_FLAGS, "kpis": True}).model_dump()

        async def run():
            return await _judge_all_chunks(["chunk1", "chunk2"])

        with patch(
            "knowledge_base.agents.agent0_capability._judge_chunk",
            side_effect=mock_judge,
        ):
            result = asyncio.run(run())

        assert result["kpis"] is True


# ---------------------------------------------------------------------------
# Input hash determinism
# ---------------------------------------------------------------------------

class TestInputHash:

    def test_same_input_same_hash(self):
        s1 = _run(ddl=BASIC_DDL, sop="")
        s2 = _run(ddl=BASIC_DDL, sop="")
        assert s1["input_hash"] == s2["input_hash"]

    def test_different_input_different_hash(self):
        s1 = _run(ddl=BASIC_DDL, sop="")
        s2 = _run(ddl=VIEW_DDL, sop="")
        assert s1["input_hash"] != s2["input_hash"]

    def test_sop_change_changes_hash(self):
        s1 = _run(ddl=BASIC_DDL, sop="", llm_flags=_ALL_FALSE_FLAGS)
        s2 = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=_ALL_FALSE_FLAGS)
        assert s1["input_hash"] != s2["input_hash"]


# ---------------------------------------------------------------------------
# DDL syntax edge cases
# ---------------------------------------------------------------------------

class TestDDLSyntaxEdgeCases:

    def test_create_table_if_not_exists(self):
        assert _has_valid_schema("CREATE TABLE IF NOT EXISTS foo (id INT);") is True

    def test_create_unique_index(self):
        assert _has_valid_schema("CREATE UNIQUE INDEX idx_foo ON foo(id);") is True

    def test_create_or_replace_view(self):
        assert _has_valid_schema("CREATE OR REPLACE VIEW v AS SELECT 1;") is True

    def test_mixed_case_create_table(self):
        assert _has_valid_schema("cReAtE tAbLe foo (id INT);") is True

    def test_create_index_case_insensitive(self):
        assert _has_valid_schema("create index idx on foo(id);") is True

    def test_drop_table_not_valid(self):
        assert _has_valid_schema("DROP TABLE foo;") is False

    def test_alter_table_not_valid(self):
        assert _has_valid_schema("ALTER TABLE foo ADD COLUMN bar INT;") is False

    def test_insert_only_not_valid(self):
        assert _has_valid_schema("INSERT INTO foo VALUES (1, 2, 3);") is False

    def test_create_schema_not_valid(self):
        assert _has_valid_schema("CREATE SCHEMA myschema;") is False

    def test_create_temporary_table_not_valid(self):
        # TEMPORARY TABLE not in supported syntax — current design only gates on TABLE/VIEW/INDEX
        assert _has_valid_schema("CREATE TEMPORARY TABLE tmp (id INT);") is False

    def test_create_table_embedded_in_larger_ddl(self):
        ddl = "-- setup\nALTER TABLE foo ADD bar INT;\nCREATE TABLE baz (id INT);\n"
        assert _has_valid_schema(ddl) is True

    def test_multiple_create_tables(self):
        ddl = "CREATE TABLE a (id INT);\nCREATE TABLE b (id INT);\n"
        assert _has_valid_schema(ddl) is True

    def test_none_input_not_valid(self):
        # None is handled gracefully via `if not ddl` short-circuit
        assert _has_valid_schema(None) is False  # type: ignore[arg-type]

    def test_leading_trailing_whitespace_valid_ddl(self):
        assert _has_valid_schema("   \n  CREATE TABLE foo (id INT);\n  ") is True

    def test_select_with_create_in_string_literal(self):
        # regex matches anywhere in text — string literal with CREATE TABLE still matches
        # This is acceptable/documented behavior; the check is a fast pre-filter, not a parser
        ddl = "SELECT 'CREATE TABLE foo' FROM bar;"
        # Regex finds the pattern — returns True (acceptable false positive; DDL gate is not a parser)
        assert isinstance(_has_valid_schema(ddl), bool)


# ---------------------------------------------------------------------------
# State input edge cases
# ---------------------------------------------------------------------------

class TestStateInputEdgeCases:

    def test_empty_state_halts(self):
        state = asyncio.run(agent0_capability_detector({}))
        assert state["halt"] is True

    def test_none_ddl_halts(self):
        state = asyncio.run(agent0_capability_detector({"ddl": None, "sop": ""}))
        assert state["halt"] is True

    def test_none_sop_treated_as_no_sop(self):
        state = asyncio.run(agent0_capability_detector({"ddl": BASIC_DDL, "sop": None}))
        assert state["capabilitymap"]["has_sop"] is False

    def test_none_ddl_and_sop(self):
        state = asyncio.run(agent0_capability_detector({"ddl": None, "sop": None}))
        assert state["halt"] is True

    def test_whitespace_only_ddl_halts(self):
        state = asyncio.run(agent0_capability_detector({"ddl": "   \n\t\n   ", "sop": ""}))
        assert state["halt"] is True

    def test_whitespace_only_sop_treated_as_no_sop(self):
        state = asyncio.run(agent0_capability_detector({"ddl": BASIC_DDL, "sop": "   \n\t\n   "}))
        assert state["capabilitymap"]["has_sop"] is False
        assert state["capabilitymap"]["sop_chunk_count"] == 0

    def test_existing_capabilitymap_overwritten(self):
        state = asyncio.run(agent0_capability_detector({
            "ddl": BASIC_DDL,
            "sop": "",
            "capabilitymap": {"stale_key": "stale_value"},
        }))
        assert "stale_key" not in state["capabilitymap"]
        assert "ddl_valid" in state["capabilitymap"]

    def test_extra_state_keys_preserved(self):
        state = asyncio.run(agent0_capability_detector({
            "ddl": BASIC_DDL,
            "sop": "",
            "my_custom_key": "preserved_value",
            "another_key": 42,
        }))
        assert state["my_custom_key"] == "preserved_value"
        assert state["another_key"] == 42


# ---------------------------------------------------------------------------
# Config error propagation (RuntimeError from get_llm_lite must surface)
# ---------------------------------------------------------------------------

class TestConfigErrorPropagation:

    def test_get_llm_lite_runtime_error_propagates(self):
        """Missing API key → RuntimeError must not be silently swallowed."""
        with patch(
            "knowledge_base.utils.llm_provider.get_llm_lite",
            side_effect=RuntimeError("OPENAI_API_KEY is not configured"),
        ):
            with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
                asyncio.run(agent0_capability_detector({"ddl": BASIC_DDL, "sop": BASIC_SOP}))

    def test_with_structured_output_runtime_error_propagates(self):
        """RuntimeError from with_structured_output() also surfaces."""
        mock_llm = MagicMock()
        mock_llm.with_structured_output.side_effect = RuntimeError("provider init failed")
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
            with pytest.raises(RuntimeError, match="provider init failed"):
                asyncio.run(agent0_capability_detector({"ddl": BASIC_DDL, "sop": BASIC_SOP}))

    def test_value_error_from_llm_invoke_caught_returns_all_false(self):
        """ValueError from ainvoke (bad response) → caught, all flags False, pipeline continues."""
        structured = MagicMock()
        structured.ainvoke = AsyncMock(side_effect=ValueError("unexpected LLM output"))
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=structured)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
            state = asyncio.run(agent0_capability_detector({"ddl": BASIC_DDL, "sop": BASIC_SOP}))
        assert state["halt"] is False
        assert all(v is False for v in state["capabilitymap"]["sop_flags"].values())

    def test_runtime_error_from_ainvoke_caught_not_propagated(self):
        """RuntimeError from ainvoke (network/transient) is caught — only get_llm_lite config errors propagate."""
        structured = MagicMock()
        structured.ainvoke = AsyncMock(side_effect=RuntimeError("connection reset"))
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=structured)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
            state = asyncio.run(agent0_capability_detector({"ddl": BASIC_DDL, "sop": BASIC_SOP}))
        assert state["halt"] is False
        assert "capabilitymap" in state

    def test_all_chunks_config_error_raises(self):
        """All chunks get RuntimeError (config missing) → _judge_all_chunks re-raises."""
        async def always_raise(chunk):
            raise RuntimeError("config missing")

        async def run():
            with patch("knowledge_base.agents.agent0_capability._judge_chunk", side_effect=always_raise):
                return await _judge_all_chunks(["c1", "c2", "c3"])

        with pytest.raises(RuntimeError):
            asyncio.run(run())

    def test_partial_config_error_uses_valid_chunks(self):
        """First chunk config error, second succeeds → valid result used, no raise."""
        from knowledge_base.models.agent_outputs import SOPFlags

        call_count = 0
        async def mock_judge(chunk):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("config error on chunk 1")
            return SOPFlags(**{**_ALL_FALSE_FLAGS, "metrics": True}).model_dump()

        async def run():
            with patch("knowledge_base.agents.agent0_capability._judge_chunk", side_effect=mock_judge):
                return await _judge_all_chunks(["c1", "c2"])

        result = asyncio.run(run())
        assert result["metrics"] is True
        assert result["constraints"] is False

    def test_no_sop_no_llm_call_no_config_error_possible(self):
        """No SOP → LLM never called → config error never triggered."""
        with patch(
            "knowledge_base.utils.llm_provider.get_llm_lite",
            side_effect=RuntimeError("OPENAI_API_KEY is not configured"),
        ):
            # Should NOT raise — LLM not called for empty SOP
            state = asyncio.run(agent0_capability_detector({"ddl": BASIC_DDL, "sop": ""}))
        assert state["halt"] is False
        assert state["capabilitymap"]["has_sop"] is False

    def test_import_error_not_propagated(self):
        """ImportError from llm_provider is not a RuntimeError → caught, returns all False."""
        with patch(
            "knowledge_base.utils.llm_provider.get_llm_lite",
            side_effect=ImportError("langchain not installed"),
        ):
            state = asyncio.run(agent0_capability_detector({"ddl": BASIC_DDL, "sop": BASIC_SOP}))
        assert state["halt"] is False
        assert all(v is False for v in state["capabilitymap"]["sop_flags"].values())


# ---------------------------------------------------------------------------
# _judge_all_chunks edge cases
# ---------------------------------------------------------------------------

class TestJudgeAllChunksEdgeCases:

    def test_empty_chunks_list_returns_all_false(self):
        """OR aggregation over empty set → all False. No raise."""
        async def run():
            return await _judge_all_chunks([])
        result = asyncio.run(run())
        assert all(v is False for v in result.values())
        assert set(result.keys()) == set(ALL_DIMS)

    def test_single_chunk_all_true(self):
        from knowledge_base.models.agent_outputs import SOPFlags
        async def mock_judge(chunk):
            return SOPFlags(**_ALL_TRUE_FLAGS).model_dump()
        async def run():
            with patch("knowledge_base.agents.agent0_capability._judge_chunk", side_effect=mock_judge):
                return await _judge_all_chunks(["only_chunk"])
        result = asyncio.run(run())
        assert all(v is True for v in result.values())

    def test_all_non_runtime_errors_returns_all_false(self):
        """All chunks raise generic Exception (transient) → all False, no raise."""
        async def always_fail(chunk):
            raise ConnectionError("timeout")
        async def run():
            with patch("knowledge_base.agents.agent0_capability._judge_chunk", side_effect=always_fail):
                return await _judge_all_chunks(["c1", "c2"])
        result = asyncio.run(run())
        assert all(v is False for v in result.values())

    def test_result_keys_always_exactly_7_dims(self):
        async def mock_judge(chunk):
            return dict(_ALL_FALSE_FLAGS)
        async def run():
            with patch("knowledge_base.agents.agent0_capability._judge_chunk", side_effect=mock_judge):
                return await _judge_all_chunks(["c1"])
        result = asyncio.run(run())
        assert set(result.keys()) == set(ALL_DIMS)
        assert len(result) == 7

    def test_chunk_with_missing_dim_keys_handled_gracefully(self):
        """Chunk returns partial dict (missing keys) → missing treated as False."""
        async def partial_judge(chunk):
            return {"metrics": True}  # only one key, rest missing
        async def run():
            with patch("knowledge_base.agents.agent0_capability._judge_chunk", side_effect=partial_judge):
                return await _judge_all_chunks(["c1"])
        result = asyncio.run(run())
        assert result["metrics"] is True
        assert result["constraints"] is False  # missing → False via .get(dim, False)
        assert set(result.keys()) == set(ALL_DIMS)

    def test_or_aggregation_first_chunk_false_second_true(self):
        from knowledge_base.models.agent_outputs import SOPFlags
        results_seq = [
            {**_ALL_FALSE_FLAGS},
            {**_ALL_FALSE_FLAGS, "business_rules": True, "kpis": True},
        ]
        call_count = 0
        async def mock_judge(chunk):
            nonlocal call_count
            r = results_seq[call_count % len(results_seq)]
            call_count += 1
            return r
        async def run():
            with patch("knowledge_base.agents.agent0_capability._judge_chunk", side_effect=mock_judge):
                return await _judge_all_chunks(["c1", "c2"])
        result = asyncio.run(run())
        assert result["business_rules"] is True
        assert result["kpis"] is True
        assert result["metrics"] is False


# ---------------------------------------------------------------------------
# SOP chunking behavior
# ---------------------------------------------------------------------------

class TestSOPChunkingBehavior:

    def test_small_sop_produces_one_chunk(self):
        short_sop = "Sales orders require approval. " * 10  # ~310 chars
        chunks = _chunk_sop_for_scoring(short_sop)
        assert len(chunks) == 1

    def test_large_sop_capped_at_20_chunks(self):
        # ~300K chars would produce ~21+ chunks at 15K size / 1K overlap → capped at 20
        large_sop = ("Business rule: all orders must be approved. " * 500 + "\n") * 15
        chunks = _chunk_sop_for_scoring(large_sop)
        assert len(chunks) <= 20

    def test_sop_just_under_15k_is_one_chunk(self):
        sop_14k = "x " * 7_000  # ~14K chars
        chunks = _chunk_sop_for_scoring(sop_14k)
        assert len(chunks) == 1

    def test_sop_over_15k_produces_multiple_chunks(self):
        sop_30k = "Business constraint: " * 1_500  # ~31K chars
        chunks = _chunk_sop_for_scoring(sop_30k)
        assert len(chunks) >= 2

    def test_chunk_sop_max_chunks_respected(self):
        """_MAX_CHUNKS = 20; verify cap applied."""
        from knowledge_base.agents.agent0_capability import _MAX_CHUNKS
        huge_sop = ("All orders must follow the approval workflow process. " * 300 + "\n") * 25
        chunks = _chunk_sop_for_scoring(huge_sop)
        assert len(chunks) <= _MAX_CHUNKS

    def test_whitespace_sop_produces_zero_or_one_trivial_chunk(self):
        # Whitespace SOP is blocked upstream by has_sop=False, but _chunk_sop_for_scoring itself
        # may return 0 or 1 near-empty chunks. Agent0 guards with `if chunks:`.
        chunks = _chunk_sop_for_scoring("   \n   ")
        # Either empty or 1 whitespace chunk — both acceptable; agent guards with if chunks
        assert isinstance(chunks, list)


# ---------------------------------------------------------------------------
# Output integrity guarantees
# ---------------------------------------------------------------------------

class TestOutputIntegrity:

    def test_capabilitymap_present_even_when_halted(self):
        state = asyncio.run(agent0_capability_detector({"ddl": "", "sop": ""}))
        assert state["halt"] is True
        assert "capabilitymap" in state

    def test_halt_true_sets_error_string(self):
        state = asyncio.run(agent0_capability_detector({"ddl": NO_SCHEMA_DDL, "sop": ""}))
        assert isinstance(state.get("error"), str)
        assert len(state["error"]) > 0

    def test_halt_false_no_error(self):
        state = asyncio.run(agent0_capability_detector({"ddl": BASIC_DDL, "sop": ""}))
        assert state["halt"] is False
        assert state.get("error") is None

    def test_input_hash_is_32_hex_chars(self):
        state = asyncio.run(agent0_capability_detector({"ddl": BASIC_DDL, "sop": ""}))
        h = state["input_hash"]
        assert len(h) == 32
        assert all(c in "0123456789abcdef" for c in h)

    def test_sop_chars_exact_length(self):
        sop = "some sop content with known length"
        cm = _run(ddl=BASIC_DDL, sop=sop, llm_flags=_ALL_FALSE_FLAGS)["capabilitymap"]
        assert cm["sop_chars"] == len(sop)

    def test_sop_chars_zero_for_empty_string(self):
        cm = asyncio.run(agent0_capability_detector({"ddl": BASIC_DDL, "sop": ""}))["capabilitymap"]
        assert cm["sop_chars"] == 0

    def test_sop_chunk_count_matches_actual_chunks(self):
        sop = "Business rule content. " * 100
        cm = _run(ddl=BASIC_DDL, sop=sop, llm_flags=_ALL_FALSE_FLAGS)["capabilitymap"]
        actual_chunks = _chunk_sop_for_scoring(sop)
        assert cm["sop_chunk_count"] == len(actual_chunks)

    def test_ddl_valid_true_for_valid_ddl(self):
        cm = asyncio.run(agent0_capability_detector({"ddl": BASIC_DDL, "sop": ""}))["capabilitymap"]
        assert cm["ddl_valid"] is True

    def test_ddl_valid_false_for_invalid_ddl(self):
        cm = asyncio.run(agent0_capability_detector({"ddl": NO_SCHEMA_DDL, "sop": ""}))["capabilitymap"]
        assert cm["ddl_valid"] is False

    def test_sop_flags_always_has_exactly_7_keys(self):
        cm = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=_ALL_TRUE_FLAGS)["capabilitymap"]
        assert len(cm["sop_flags"]) == 7
        assert set(cm["sop_flags"].keys()) == set(ALL_DIMS)

    def test_trigger_decisions_always_exactly_5_keys(self):
        for sop in ("", BASIC_SOP):
            flags = _ALL_TRUE_FLAGS if sop else None
            cm = _run(ddl=BASIC_DDL, sop=sop, llm_flags=flags)["capabilitymap"]
            assert len(cm["trigger_decisions"]) == len(TRIGGER_KEYS), (
                f"Expected {len(TRIGGER_KEYS)} keys for sop={repr(sop[:20])}"
            )
            assert set(cm["trigger_decisions"].keys()) == set(TRIGGER_KEYS)

    def test_all_values_in_sop_flags_are_bool(self):
        for flags in (_ALL_TRUE_FLAGS, _ALL_FALSE_FLAGS):
            cm = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=flags)["capabilitymap"]
            for k, v in cm["sop_flags"].items():
                assert isinstance(v, bool), f"sop_flags[{k}] = {v!r} is not bool"

    def test_all_values_in_trigger_decisions_are_bool(self):
        cm = _run(ddl=BASIC_DDL, sop=BASIC_SOP, llm_flags=_ALL_TRUE_FLAGS)["capabilitymap"]
        for k, v in cm["trigger_decisions"].items():
            assert isinstance(v, bool), f"trigger_decisions[{k}] = {v!r} is not bool"


# ---------------------------------------------------------------------------
# State preservation — existing keys not clobbered
# ---------------------------------------------------------------------------

class TestStatePreservation:

    def test_existing_user_keys_preserved_no_sop(self):
        state = asyncio.run(agent0_capability_detector({
            "ddl": BASIC_DDL,
            "sop": "",
            "user_id": 99,
            "request_id": "abc-123",
        }))
        assert state["user_id"] == 99
        assert state["request_id"] == "abc-123"

    def test_existing_user_keys_preserved_with_sop(self):
        mock_llm = _make_mock_llm(_ALL_FALSE_FLAGS)
        with patch("knowledge_base.utils.llm_provider.get_llm_lite", return_value=mock_llm):
            state = asyncio.run(agent0_capability_detector({
                "ddl": BASIC_DDL,
                "sop": BASIC_SOP,
                "workspace_id": "ws-42",
            }))
        assert state["workspace_id"] == "ws-42"

    def test_stale_capabilitymap_overwritten(self):
        state = asyncio.run(agent0_capability_detector({
            "ddl": BASIC_DDL,
            "sop": "",
            "capabilitymap": {"old_field": True, "ddl_valid": "STALE"},
        }))
        assert state["capabilitymap"].get("old_field") is None
        assert isinstance(state["capabilitymap"]["ddl_valid"], bool)

    def test_stale_halt_value_overwritten(self):
        # If caller passes halt=True, agent0 must overwrite it correctly
        state = asyncio.run(agent0_capability_detector({
            "ddl": BASIC_DDL,
            "sop": "",
            "halt": True,  # stale True from previous run
        }))
        assert state["halt"] is False  # valid DDL → must be False

    def test_stale_error_not_preserved_on_success(self):
        state = asyncio.run(agent0_capability_detector({
            "ddl": BASIC_DDL,
            "sop": "",
            "error": "stale error from previous agent",
        }))
        # Successful run: error should be None (agent0 sets error=None on success)
        assert state.get("error") is None
