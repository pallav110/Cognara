"""Tests for validator-driven targeted re-explore."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from jev_nlsql.subgraph import _route_after_validator
from simple_nlsql.nodes.reflector import reflector_node
from simple_nlsql.schema_explorer.contracts import ExplorerResult
from simple_nlsql.schema_explorer.sql_from_evidence import sql_from_evidence_system_prompt
from simple_nlsql.tests.conftest import base_grain_state, observed_table, col
from simple_nlsql.validation_reexplore import validation_reexplore_target


def _jobs_invoices_result(*, unread: list[str] | None = None) -> ExplorerResult:
    jobs_ddl = """
CREATE TABLE `jobs` (
  `job_id` int NOT NULL,
  `total` decimal(15,2) NOT NULL,
  PRIMARY KEY (`job_id`)
);
"""
    return ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={
            "jobs": observed_table("jobs", col("total"), col("job_id", "int")),
        },
        unread_candidates=unread or ["invoices"],
    )


def test_validation_reexplore_target_matches_unread_table():
    state = base_grain_state(
        validation_passed=False,
        validation_errors=[
            "The invoices table is not joined, so the total revenue metric is incorrect.",
        ],
        schema_explorer_result=_jobs_invoices_result().model_dump(),
    )

    assert validation_reexplore_target(state) == "invoices"


def test_validation_reexplore_target_matches_unread_effective_table_by_stem():
    result = _jobs_invoices_result().model_copy(
        update={
            "unread_candidates": [],
            "observed_catalog": {
                "sellers": observed_table("sellers", col("seller_state", "char")),
            },
        }
    )
    state = base_grain_state(
        validation_passed=False,
        validation_errors=[
            "The query does not join orders or order payment data needed to calculate revenue.",
        ],
        effective_tables=["order_items", "orders", "order_payments", "sellers"],
        schema_explorer_result=result.model_dump(),
    )

    assert validation_reexplore_target(state) == "order_items"


def test_validation_reexplore_target_ignores_already_read_tables():
    state = base_grain_state(
        validation_passed=False,
        validation_errors=["The jobs table total is wrong."],
        schema_explorer_result=_jobs_invoices_result(unread=["customers"]).model_dump(),
    )

    assert validation_reexplore_target(state) is None


def test_jev_route_after_validator_goes_to_explainer_on_failure():
    state = base_grain_state(
        validation_passed=False,
        sql_retry_count=3,
        validation_errors=["Does not use the invoices table or join invoices to jobs."],
        schema_explorer_result=_jobs_invoices_result().model_dump(),
    )

    assert _route_after_validator(state) == "explainer"


@pytest.mark.asyncio
async def test_reflector_validator_exhaustion_prefers_reexplore_over_alt_grain():
    state = base_grain_state(
        validation_passed=False,
        sql_retry_count=3,
        validation_errors=[
            "Uses jobs.total instead of aggregating invoice revenue from the invoices table.",
        ],
        rows_count=0,
        schema_explorer_result=_jobs_invoices_result().model_dump(),
    )

    with patch(
        "simple_nlsql.nodes.reflector.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await reflector_node(state)

    assert updates["reflection_decision"] == "retry"
    assert updates["reflection_strategy"] == "re_explore"
    assert updates["explorer_required_reads"] == ["invoices"]
    assert "active_grain_index" not in updates


def test_sql_prompt_is_schema_driven_for_competing_grains():
    prompt = sql_from_evidence_system_prompt().lower()

    assert "hypothesis menu" in prompt
    assert "grain selection" in prompt
    assert "child document" not in prompt
    assert "invoice" not in prompt
    assert "group by" in prompt
