"""Tests for hard vs advisory candidate validation classification."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from nlsql.validation.batch_validator_helpers import (
    apply_validation_result,
    classify_candidate_from_state,
)
from nlsql.validation.candidate_findings import classify_candidate_findings


def _base_kwargs(**overrides):
    base = {
        "dialect": "mysql",
        "available_tables": ["orders", "customers"],
        "column_context": {"orders": ["id", "amount", "status"], "customers": ["id", "name"]},
        "mandatory_filters": [
            {
                "sql_fragment": "orders.status = 'active'",
                "primary_table": "orders",
            }
        ],
        "grounded_tables": ["orders"],
        "intent_classification": {},
    }
    base.update(overrides)
    return base


class TestClassifyCandidateFindings:
    def test_empty_sql_is_hard_rejection(self):
        result = classify_candidate_findings("", **_base_kwargs())
        assert result.validator_ok is False
        assert "empty SQL" in result.hard_findings

    def test_clarification_stub_is_hard_rejection(self):
        sql = "SELECT 'please clarify' AS message FROM orders"
        result = classify_candidate_findings(sql, **_base_kwargs())
        assert result.validator_ok is False
        assert any("clarification stub" in f for f in result.hard_findings)

    def test_guardrail_failure_is_hard_rejection(self):
        sql = "DELETE FROM orders WHERE id = 1"
        result = classify_candidate_findings(sql, **_base_kwargs())
        assert result.validator_ok is False
        assert any("destructive" in f.lower() for f in result.hard_findings)

    def test_unknown_table_is_hard_rejection(self):
        sql = "SELECT id FROM phantom_table"
        result = classify_candidate_findings(sql, **_base_kwargs())
        assert result.validator_ok is False
        assert any("unknown table" in f.lower() for f in result.hard_findings)

    def test_unknown_column_is_hard_rejection(self):
        sql = "SELECT orders.ghost_col FROM orders"
        result = classify_candidate_findings(sql, **_base_kwargs())
        assert result.validator_ok is False
        assert any("unknown column" in f.lower() for f in result.hard_findings)

    def test_missing_mandatory_filter_is_hard_rejection(self):
        sql = "SELECT orders.id FROM orders"
        result = classify_candidate_findings(sql, **_base_kwargs())
        assert result.validator_ok is False
        assert any("missing mandatory filter" in f.lower() for f in result.hard_findings)

    def test_missing_grounded_table_is_hard_rejection(self):
        sql = "SELECT customers.name FROM customers"
        result = classify_candidate_findings(
            sql,
            **_base_kwargs(grounded_tables=["orders"]),
        )
        assert result.validator_ok is False
        assert any("none of the grounded tables" in f.lower() for f in result.hard_findings)

    def test_intent_aggregation_mismatch_is_advisory(self):
        sql = "SELECT orders.id FROM orders WHERE orders.status = 'active'"
        result = classify_candidate_findings(
            sql,
            **_base_kwargs(intent_classification={"is_aggregation": True}),
        )
        assert result.validator_ok is True
        assert any("aggregation" in f.lower() for f in result.advisory_findings)
        assert not result.hard_findings

    def test_intent_join_heavy_mismatch_is_advisory(self):
        sql = "SELECT orders.id FROM orders WHERE orders.status = 'active'"
        result = classify_candidate_findings(
            sql,
            **_base_kwargs(intent_classification={"is_join_heavy": True}),
        )
        assert result.validator_ok is True
        assert any("join-heavy" in f.lower() for f in result.advisory_findings)
        assert not result.hard_findings

    def test_valid_sql_passes(self):
        sql = "SELECT orders.id FROM orders WHERE orders.status = 'active'"
        result = classify_candidate_findings(sql, **_base_kwargs())
        assert result.validator_ok is True
        assert result.all_findings == []

    def test_or_true_cannot_bypass_mandatory_filter(self):
        sql = (
            "SELECT orders.id FROM orders "
            "WHERE orders.status = 'active' OR 1 = 1"
        )
        result = classify_candidate_findings(sql, **_base_kwargs())
        assert result.validator_ok is False
        assert any("mandatory filter" in finding.lower() for finding in result.hard_findings)

    def test_filter_in_one_cte_does_not_cover_an_unfiltered_second_scan(self):
        sql = (
            "WITH safe_orders AS ("
            "SELECT orders.id FROM orders WHERE orders.status = 'active'"
            ") "
            "SELECT orders.id FROM orders"
        )
        result = classify_candidate_findings(sql, **_base_kwargs())
        assert result.validator_ok is False
        assert any("mandatory filter" in finding.lower() for finding in result.hard_findings)

    def test_unapproved_join_is_hard_rejection(self):
        sql = (
            "SELECT orders.id FROM orders "
            "JOIN invoices ON orders.id = invoices.order_id "
            "WHERE orders.status = 'active'"
        )
        result = classify_candidate_findings(
            sql,
            **_base_kwargs(
                available_tables=["orders", "customers", "invoices"],
                column_context={},
                approved_join_paths=[{"from_table": "orders", "to_table": "customers"}],
            ),
        )
        assert result.validator_ok is False
        assert any("unapproved join" in finding.lower() for finding in result.hard_findings)


class TestApplyValidationResult:
    def test_hard_rejection_sets_exec_flags(self):
        cand = {"sql": "DELETE FROM orders", "exec_ok": True}
        result = classify_candidate_findings("DELETE FROM orders", **_base_kwargs())
        apply_validation_result(cand, result)
        assert cand["validator_ok"] is False
        assert cand["exec_ok"] is False
        assert cand["exec_error"].startswith("rejected:")


class TestBatchValidatorFromState:
    @pytest.mark.asyncio
    async def test_feedback_batch_validator_hard_rejects_bad_candidate(self):
        from nlsql.feedback_sql.batch_validator import batch_validator_node

        state = {
            "candidates": [
                {
                    "sql": "SELECT orders.ghost_col FROM orders WHERE orders.status = 'active'",
                    "strategy": "fix",
                }
            ],
            "available_tables": ["orders"],
            "grounded_tables": ["orders"],
            "column_context": {"orders": ["id", "amount", "status"]},
            "mandatory_filters": [{"sql_fragment": "orders.status = 'active'", "primary_table": "orders"}],
            "connection_id": "1",
        }
        with patch(
            "nlsql.feedback_sql.batch_validator.stream_reasoning",
            new_callable=AsyncMock,
        ):
            update = await batch_validator_node(state)

        cand = update["candidates"][0]
        assert cand["validator_ok"] is False
        assert cand["exec_ok"] is False

    @pytest.mark.asyncio
    async def test_agent_core_batch_validator_hard_rejects_bad_candidate(self):
        from nlsql.agent_core.nodes.batch_validator import batch_validator_node

        state = {
            "candidates": [
                {
                    "sql": "SELECT orders.ghost_col FROM orders WHERE orders.status = 'active'",
                    "strategy": "fix",
                }
            ],
            "available_tables": ["orders"],
            "grounded_tables": ["orders"],
            "column_map": {"orders": ["id", "amount", "status"]},
            "mandatory_filters": [{"sql_fragment": "orders.status = 'active'", "primary_table": "orders"}],
        }
        with patch(
            "nlsql.agent_core.nodes.batch_validator.stream_reasoning",
            new_callable=AsyncMock,
        ):
            update = await batch_validator_node(state)

        cand = update["candidates"][0]
        assert cand["validator_ok"] is False


class TestSqlRankerGate:
    @pytest.mark.asyncio
    async def test_ranker_zeros_confidence_for_hard_rejected_candidate(self):
        from nlsql.feedback_sql.sql_ranker import sql_ranker_node

        state = {
            "candidates": [
                {
                    "sql": "SELECT orders.id FROM orders WHERE orders.status = 'active'",
                    "validator_ok": True,
                    "exec_ok": True,
                },
                {
                    "sql": "SELECT orders.ghost_col FROM orders",
                    "validator_ok": False,
                    "exec_ok": False,
                },
            ],
            "grounded_tables": ["orders"],
            "mandatory_filters": [{"sql_fragment": "orders.status = 'active'"}],
            "sql_dialect": "mysql",
            "company_code": "testco",
            "connection_id": "1",
            "query": "show orders",
        }

        with patch(
            "nlsql.feedback_sql.sql_ranker.stream_reasoning",
            new_callable=AsyncMock,
        ), patch(
            "nlsql.feedback_sql.sql_ranker._run_llm_judge",
            new_callable=AsyncMock,
            return_value={0: 0.9},
        ), patch(
            "nlsql.feedback_sql.sql_ranker._run_pattern_similarity",
            new_callable=AsyncMock,
            return_value={0: 0.0},
        ):
            update = await sql_ranker_node(state)

        ranked = update["candidates"]
        assert ranked[0]["validator_ok"] is True
        assert ranked[0]["confidence"] > 0
        rejected = next(c for c in ranked if c.get("validator_ok") is False)
        assert rejected["confidence"] == 0.0


class TestClassifyCandidateFromState:
    def test_validator_exception_becomes_hard_rejection(self):
        state = {"available_tables": ["orders"]}
        with patch(
            "nlsql.validation.batch_validator_helpers.classify_candidate_findings",
            side_effect=RuntimeError("boom"),
        ):
            result = classify_candidate_from_state("SELECT 1 FROM orders", state)
        assert result.validator_ok is False
        assert any("validator error" in f for f in result.hard_findings)
