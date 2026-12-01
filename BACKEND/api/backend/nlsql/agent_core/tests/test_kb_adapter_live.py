"""
Live tests for KBAdapter against a synthetic in-memory Qdrant.

These tests exercise the REAL KBAdapter code — no mock adapter — using:
  - mock_qdrant: patches get_qdrant_client → in-memory Qdrant with 15 test records
  - mock_gemini: patches get_gemini_embeddings → unit vectors, no API call

Each test verifies that a specific KBAdapter method:
  a) returns the correct record type from the synthetic KB
  b) filters correctly by company_code / table / type
  c) returns [] gracefully on bad inputs or failures

Run:
    cd backend && python -m pytest nlsql/agent_core/tests/test_kb_adapter_live.py -v
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from nlsql.agent_core.kb_adapter import KBAdapter
from nlsql.agent_core.tests.synthetic_kb import COMPANY_CODE, CONNECTION_ID

WRONG_COMPANY = "WRONG_CO"


# ===========================================================================
# get_tables
# ===========================================================================

@pytest.mark.asyncio
async def test_get_tables_returns_table_records(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_tables("show me customer orders", COMPANY_CODE, CONNECTION_ID)

    assert len(results) > 0, "Expected at least one table record"
    for r in results:
        assert r["table"], "table field must be non-empty"
        assert r["table_type"] in {"fact", "dimension", "unknown"}
        assert isinstance(r["confidence"], float)
        assert isinstance(r["business_purpose"], str)


@pytest.mark.asyncio
async def test_get_tables_returns_all_four_tables(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_tables("orders customers products", COMPANY_CODE, CONNECTION_ID, top_k=10)

    table_names = {r["table"] for r in results}
    assert "orders" in table_names
    assert "customers" in table_names
    assert "products" in table_names
    assert "order_items" in table_names


@pytest.mark.asyncio
async def test_get_tables_filters_by_company(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_tables("orders", WRONG_COMPANY, CONNECTION_ID)

    assert results == [], "Wrong company code must return empty list"


# ===========================================================================
# get_joins
# ===========================================================================

@pytest.mark.asyncio
async def test_get_joins_finds_orders_customers(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_joins(["orders", "customers"], COMPANY_CODE, CONNECTION_ID)

    assert len(results) > 0, "Expected join records for orders+customers"
    for r in results:
        assert r["left_table"]
        assert r["right_table"]
        assert r["join_sql"]
        assert r["cardinality_ratio"]


@pytest.mark.asyncio
async def test_get_joins_finds_order_items_products(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_joins(["order_items", "products"], COMPANY_CODE, CONNECTION_ID)

    assert len(results) > 0
    join_pairs = {(r["left_table"], r["right_table"]) for r in results}
    assert ("order_items", "products") in join_pairs


@pytest.mark.asyncio
async def test_get_joins_empty_on_unknown_table(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_joins(["nonexistent_xyz"], COMPANY_CODE, CONNECTION_ID)

    assert results == []


@pytest.mark.asyncio
async def test_get_joins_empty_on_no_tables(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_joins([], COMPANY_CODE, CONNECTION_ID)

    assert results == []


@pytest.mark.asyncio
async def test_get_joins_filters_by_company(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_joins(["orders", "customers"], WRONG_COMPANY, CONNECTION_ID)

    assert results == []


# ===========================================================================
# get_metrics
# ===========================================================================

@pytest.mark.asyncio
async def test_get_metrics_returns_for_orders(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_metrics("total revenue", COMPANY_CODE, CONNECTION_ID, ["orders"])

    assert len(results) > 0, "Expected metric records for orders table"
    for r in results:
        assert r["metric_name"]
        assert r["aggregation"]
        assert r["column"]
        assert r["table"] == "orders"


@pytest.mark.asyncio
async def test_get_metrics_includes_expected_names(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_metrics("revenue count", COMPANY_CODE, CONNECTION_ID, ["orders"])

    metric_names = {r["metric_name"] for r in results}
    assert "total_revenue" in metric_names
    assert "order_count" in metric_names


@pytest.mark.asyncio
async def test_get_metrics_empty_on_unknown_table(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_metrics("revenue", COMPANY_CODE, CONNECTION_ID, ["nonexistent_xyz"])

    assert results == []


@pytest.mark.asyncio
async def test_get_metrics_empty_on_no_tables(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_metrics("revenue", COMPANY_CODE, CONNECTION_ID, [])

    assert results == []


# ===========================================================================
# get_constraints
# ===========================================================================

@pytest.mark.asyncio
async def test_get_constraints_returns_records_for_orders(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_constraints("show customer orders", ["orders"], COMPANY_CODE, CONNECTION_ID)

    assert len(results) > 0, "Expected constraint records for orders"
    for r in results:
        assert r["bound"], "bound field must be non-empty"
        assert r["record_type"] in {"constraint", "business_rule"}


@pytest.mark.asyncio
async def test_get_constraints_includes_constraint_type(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_constraints("show customer orders", ["orders"], COMPANY_CODE, CONNECTION_ID)

    record_types = {r["record_type"] for r in results}
    assert "constraint" in record_types, "Should include type=constraint records"


@pytest.mark.asyncio
async def test_get_constraints_empty_on_no_tables(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_constraints("show customer orders", [], COMPANY_CODE, CONNECTION_ID)

    assert results == []


@pytest.mark.asyncio
async def test_get_constraints_filters_by_company(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_constraints("show customer orders", ["orders"], WRONG_COMPANY, CONNECTION_ID)

    assert results == []


# ===========================================================================
# get_derived_logic
# ===========================================================================

@pytest.mark.asyncio
async def test_get_derived_logic_returns_logic(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_derived_logic("calculate net amount", ["orders"], COMPANY_CODE, CONNECTION_ID)

    assert len(results) > 0, "Expected derived_logic records for orders"
    for r in results:
        # output_column is optional in agent6 (None for rule-style derived logic)
        assert r["bound"], "bound (CASE WHEN expression) must be non-empty"
        assert isinstance(r["affected_columns"], list)


@pytest.mark.asyncio
async def test_get_derived_logic_net_amount_formula(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_derived_logic("calculate net amount", ["orders"], COMPANY_CODE, CONNECTION_ID)

    output_cols = {r["output_column"] for r in results}
    assert "net_amount" in output_cols


@pytest.mark.asyncio
async def test_get_derived_logic_empty_on_unknown_table(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_derived_logic("calculate net amount", ["nonexistent_xyz"], COMPANY_CODE, CONNECTION_ID)

    assert results == []


# ===========================================================================
# get_business_rules
# ===========================================================================

@pytest.mark.asyncio
async def test_get_business_rules_returns_rules(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_business_rules("show customer orders", COMPANY_CODE, CONNECTION_ID)

    assert len(results) > 0, "Expected business_rule records"
    for r in results:
        assert r["rule_id"]
        assert r["description"].strip()
        assert r["rule_type"]


@pytest.mark.asyncio
async def test_get_business_rules_returns_both_rules(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_business_rules("exclude cancelled revenue tax", COMPANY_CODE, CONNECTION_ID)

    # Synthetic KB has 2 business_rule records
    assert len(results) >= 2
    rule_ids = {r["rule_id"] for r in results}
    assert "exclude_cancelled_orders" in rule_ids or "exclude_tax_from_revenue" in rule_ids


@pytest.mark.asyncio
async def test_get_business_rules_empty_for_wrong_company(mock_qdrant, mock_gemini):
    results = await KBAdapter().get_business_rules("show customer orders", WRONG_COMPANY, CONNECTION_ID)

    assert results == []


# ===========================================================================
# Graceful failure on Qdrant errors
# ===========================================================================

@pytest.mark.asyncio
async def test_all_methods_return_empty_on_qdrant_failure():
    """KBAdapter must return [] on any Qdrant error — never raise."""
    failing_client = MagicMock()
    failing_client.query_points.side_effect = RuntimeError("Qdrant connection refused")
    failing_client.scroll.side_effect = RuntimeError("Qdrant connection refused")

    with patch("nlsql.agent_core.kb_adapter.get_qdrant_client", return_value=failing_client), \
         patch("nlsql.agent_core.kb_adapter.get_gemini_embeddings", return_value=[[0.0] * 768]):
        adapter = KBAdapter()
        assert await adapter.get_tables("query", COMPANY_CODE, CONNECTION_ID) == []
        assert await adapter.get_joins(["orders"], COMPANY_CODE, CONNECTION_ID) == []
        assert await adapter.get_metrics("q", COMPANY_CODE, CONNECTION_ID, ["orders"]) == []
        assert await adapter.get_constraints("query", ["orders"], COMPANY_CODE, CONNECTION_ID) == []
        assert await adapter.get_derived_logic("query", ["orders"], COMPANY_CODE, CONNECTION_ID) == []
        assert await adapter.get_business_rules("test query", COMPANY_CODE, CONNECTION_ID) == []
        assert await adapter.get_mandatory_filters(["orders"], COMPANY_CODE, CONNECTION_ID) == []


@pytest.mark.asyncio
async def test_get_tables_returns_empty_on_gemini_failure():
    """If Gemini embedding fails, get_tables should return [] not raise."""
    with patch(
        "nlsql.agent_core.kb_adapter.get_gemini_embeddings",
        side_effect=RuntimeError("Gemini API unavailable"),
    ):
        results = await KBAdapter().get_tables("orders", COMPANY_CODE, CONNECTION_ID)
        assert results == []
