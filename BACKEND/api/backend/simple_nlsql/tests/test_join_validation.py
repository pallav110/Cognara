"""Tests for Phase 2D join validation wiring."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from simple_nlsql.nodes.validator import validator_node_wrapper
from simple_nlsql.schema_explorer.adapters.join_validation import (
    approved_join_paths_from_explorer,
)
from simple_nlsql.schema_explorer.adapters.standalone import map_explorer_result_to_state
from simple_nlsql.schema_explorer.contracts import (
    ExplorerResult,
    ExplorerStats,
    ObservedColumn,
    ObservedTable,
    RelationshipCandidate,
)
from simple_nlsql.state import SimpleNLSQLState


def _table(name: str, *columns: str) -> ObservedTable:
    return ObservedTable(
        table=name,
        create_ddl=f"CREATE TABLE `{name}` ()",
        evidence_id=f"ev_{name}",
        primary_key=["id"],
        columns=[ObservedColumn(name=col, data_type="int") for col in columns],
    )


def _fk_edge(
    *,
    left_table: str,
    left_column: str,
    right_table: str,
    right_column: str,
    pairs: list[list[str]] | None = None,
    constraint: str | None = None,
) -> RelationshipCandidate:
    return RelationshipCandidate(
        left_table=left_table,
        left_column=left_column,
        right_table=right_table,
        right_column=right_column,
        authority="declared_fk",
        confidence="high",
        status="validated",
        reasons=["declared_fk_type_match"],
        pairs=pairs or [[left_column, right_column]],
        constraint=constraint,
    )


def _result_with_relationships(
    *relationships: RelationshipCandidate,
) -> ExplorerResult:
    tables = {
        "orders": _table("orders", "id", "customer_id"),
        "customers": _table("customers", "id", "name"),
        "invoices": _table("invoices", "id", "order_id"),
    }
    return ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog=tables,
        relationships=list(relationships),
        stats=ExplorerStats(),
    )


def test_strict_policy_approves_only_declared_fk():
    result = _result_with_relationships(
        _fk_edge(
            left_table="orders",
            left_column="customer_id",
            right_table="customers",
            right_column="id",
        ),
        RelationshipCandidate(
            left_table="orders",
            left_column="customer_id",
            right_table="customers",
            right_column="id",
            authority="suffix_pk_type",
            confidence="medium",
            status="validated",
            reasons=["suffix_pk_type_match"],
        ),
    )
    conditions, proofs = approved_join_paths_from_explorer(
        result,
        effective_tables=["orders", "customers", "invoices"],
        join_execution_policy="strict",
    )
    assert len(conditions) == 1
    assert conditions[0]["from_table"] == "orders"
    assert conditions[0]["to_table"] == "customers"
    assert proofs["status"] == "success"
    assert proofs["proofs"][0]["left_table"] == "orders"
    assert proofs["proofs"][0]["right_table"] == "customers"
    assert proofs["proofs"][0]["pairs"] == [["customer_id", "id"]]


def test_notebook_policy_includes_shared_business_key():
    result = _result_with_relationships(
        RelationshipCandidate(
            left_table="orders",
            left_column="external_ref",
            right_table="customers",
            right_column="external_ref",
            authority="shared_business_key",
            confidence="medium",
            status="validated",
            reasons=["shared_business_key_match"],
        ),
    )
    conditions, proofs = approved_join_paths_from_explorer(
        result,
        effective_tables=["orders", "customers"],
        join_execution_policy="notebook",
    )
    assert len(conditions) == 1
    assert proofs["status"] == "success"


def test_composite_fk_emits_single_table_pair():
    result = _result_with_relationships(
        _fk_edge(
            left_table="line_items",
            left_column="tenant_id",
            right_table="accounts",
            right_column="tenant_id",
            pairs=[["tenant_id", "tenant_id"], ["account_id", "account_id"]],
            constraint="line_items_account_fkey",
        ),
    )
    result = result.model_copy(
        update={
            "observed_catalog": {
                "line_items": _table("line_items", "tenant_id", "account_id"),
                "accounts": _table("accounts", "tenant_id", "account_id"),
            }
        }
    )
    conditions, proofs = approved_join_paths_from_explorer(
        result,
        effective_tables=["line_items", "accounts"],
        join_execution_policy="strict",
    )
    assert len(conditions) == 1
    assert proofs["proofs"][0]["pairs"] == [
        ["tenant_id", "tenant_id"],
        ["account_id", "account_id"],
    ]


def test_schema_qualified_explorer_tables_match_bare_effective_tables():
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={
            "olist_test.order_items": _table("olist_test.order_items", "product_id", "price"),
            "olist_test.products": _table("olist_test.products", "product_id", "product_category_name"),
        },
        relationships=[
            _fk_edge(
                left_table="olist_test.order_items",
                left_column="product_id",
                right_table="olist_test.products",
                right_column="product_id",
                constraint="fk_order_items_product",
            ),
        ],
        stats=ExplorerStats(),
    )
    conditions, proofs = approved_join_paths_from_explorer(
        result,
        effective_tables=["order_items", "products"],
        join_execution_policy="strict",
    )
    assert len(conditions) == 1
    assert conditions[0]["from_table"] == "order_items"
    assert conditions[0]["to_table"] == "products"
    assert proofs["status"] == "success"


def test_out_of_effective_tables_excluded():
    result = _result_with_relationships(
        _fk_edge(
            left_table="orders",
            left_column="customer_id",
            right_table="customers",
            right_column="id",
        ),
    )
    conditions, proofs = approved_join_paths_from_explorer(
        result,
        effective_tables=["orders"],
        join_execution_policy="strict",
    )
    assert conditions == []
    assert proofs == {"status": "not_needed", "proofs": []}


def test_map_explorer_result_to_state_enables_join_guardrail():
    result = _result_with_relationships(
        _fk_edge(
            left_table="orders",
            left_column="customer_id",
            right_table="customers",
            right_column="id",
        ),
    )
    mapped = map_explorer_result_to_state(
        result,
        effective_tables=["orders", "customers"],
        join_execution_policy="strict",
    )
    assert mapped["skip_join_guardrail"] is False
    assert mapped["join_conditions"]
    assert mapped["join_proofs"]["status"] == "success"


@pytest.mark.asyncio
async def test_validator_accepts_explorer_proven_join():
    sql = (
        "SELECT o.id, c.name FROM orders o "
        "INNER JOIN customers c ON o.customer_id = c.id"
    )
    result = _result_with_relationships(
        _fk_edge(
            left_table="orders",
            left_column="customer_id",
            right_table="customers",
            right_column="id",
        ),
    )
    mapped = map_explorer_result_to_state(
        result,
        effective_tables=["orders", "customers"],
        join_execution_policy="strict",
    )
    state: SimpleNLSQLState = {
        "query": "orders by customer",
        "connection_id": "1",
        "generated_sql": sql,
        "structured_intent": {"complexity": "simple"},
        "sql_retry_count": 0,
        **mapped,
    }

    mock_db = MagicMock()
    mock_db.dialect = "mysql"

    with patch("nlsql.post_graph.validator.get_langchain_db", return_value=mock_db):
        with patch(
            "nlsql.post_graph.validator.adispatch_custom_event",
            new_callable=AsyncMock,
        ):
            validation = await validator_node_wrapper(state)

    assert validation.get("validation_passed") is True
    assert not validation.get("join_guardrail_blocked")


@pytest.mark.asyncio
async def test_validator_rejects_wrong_join_columns_with_explorer_proof():
    sql = (
        "SELECT o.id, c.name FROM orders o "
        "INNER JOIN customers c ON o.id = c.id"
    )
    result = _result_with_relationships(
        _fk_edge(
            left_table="orders",
            left_column="customer_id",
            right_table="customers",
            right_column="id",
        ),
    )
    mapped = map_explorer_result_to_state(
        result,
        effective_tables=["orders", "customers"],
        join_execution_policy="strict",
    )
    state: SimpleNLSQLState = {
        "query": "orders by customer",
        "connection_id": "1",
        "generated_sql": sql,
        "structured_intent": {"complexity": "simple"},
        "sql_retry_count": 0,
        **mapped,
    }

    mock_db = MagicMock()
    mock_db.dialect = "mysql"

    with patch("nlsql.post_graph.validator.get_langchain_db", return_value=mock_db):
        with patch(
            "nlsql.post_graph.validator.adispatch_custom_event",
            new_callable=AsyncMock,
        ):
            validation = await validator_node_wrapper(state)

    assert validation.get("validation_passed") is False
    assert any("predicate mismatch" in str(err).lower() for err in validation.get("validation_errors") or [])


@pytest.mark.asyncio
async def test_validator_accepts_schema_qualified_sql_with_bare_effective_tables():
    sql = (
        "SELECT COALESCE(p.product_category_name, 'Uncategorized') AS product_category, "
        "COALESCE(SUM(oi.price), 0) AS revenue "
        "FROM olist_test.order_items AS oi "
        "INNER JOIN olist_test.products AS p ON oi.product_id = p.product_id "
        "GROUP BY COALESCE(p.product_category_name, 'Uncategorized') "
        "ORDER BY revenue DESC"
    )
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap",
        observed_catalog={
            "olist_test.order_items": _table("olist_test.order_items", "product_id", "price"),
            "olist_test.products": _table("olist_test.products", "product_id", "product_category_name"),
        },
        relationships=[
            _fk_edge(
                left_table="olist_test.order_items",
                left_column="product_id",
                right_table="olist_test.products",
                right_column="product_id",
                constraint="fk_order_items_product",
            ),
        ],
        stats=ExplorerStats(),
    )
    mapped = map_explorer_result_to_state(
        result,
        effective_tables=["order_items", "products"],
        join_execution_policy="strict",
    )
    state: SimpleNLSQLState = {
        "query": "revenue by product category",
        "connection_id": "1",
        "generated_sql": sql,
        "structured_intent": {"complexity": "simple"},
        "sql_retry_count": 0,
        **mapped,
    }

    mock_db = MagicMock()
    mock_db.dialect = "mysql"

    with patch("nlsql.post_graph.validator.get_langchain_db", return_value=mock_db):
        with patch(
            "nlsql.post_graph.validator.adispatch_custom_event",
            new_callable=AsyncMock,
        ):
            validation = await validator_node_wrapper(state)

    assert validation.get("validation_passed") is True
    assert not validation.get("join_guardrail_blocked")


@pytest.mark.asyncio
async def test_validator_rejects_unapproved_join_without_explorer_proof():
    sql = (
        "SELECT o.id, i.total FROM orders o "
        "INNER JOIN invoices i ON o.id = i.order_id"
    )
    result = _result_with_relationships()
    mapped = map_explorer_result_to_state(
        result,
        effective_tables=["orders", "invoices", "customers"],
        join_execution_policy="strict",
    )
    state: SimpleNLSQLState = {
        "query": "order totals",
        "connection_id": "1",
        "generated_sql": sql,
        "structured_intent": {"complexity": "simple"},
        "sql_retry_count": 0,
        **mapped,
    }

    mock_db = MagicMock()
    mock_db.dialect = "mysql"

    with patch("nlsql.post_graph.validator.get_langchain_db", return_value=mock_db):
        with patch(
            "nlsql.post_graph.validator.adispatch_custom_event",
            new_callable=AsyncMock,
        ):
            validation = await validator_node_wrapper(state)

    assert validation.get("validation_passed") is False
    assert validation.get("join_guardrail_blocked") is not True
    assert validation.get("sql_retry_count") == 1
