"""Plan–SQL consistency gate tests."""

from __future__ import annotations

import pytest

from simple_nlsql.nodes.validator import validator_node_wrapper
from simple_nlsql.schema_explorer.candidate_grains import CandidateGrain
from simple_nlsql.schema_explorer.plan_sql_consistency import check_plan_sql_consistency
from simple_nlsql.schema_explorer.sql_from_evidence import build_sql_pack
from simple_nlsql.schema_explorer.contracts import ExplorerResult, ObservedTable
from simple_nlsql.tests.conftest import base_grain_state


def _hypothesis(fact_table: str, metric_column: str, grain_id: str = "g0") -> dict:
    return {
        "grain_id": grain_id,
        "fact_table": fact_table,
        "metric_column": metric_column,
        "dimension_entity": "salesperson",
        "join_strategy": "join sales reps to orders",
        "rejected_alternatives": ["invoices.total — no join path in evidence"],
    }


def test_split_brain_sales_order_hypothesis_invoices_sql_fails():
    hypothesis = _hypothesis("sales_order", "subtotal")
    sql = (
        "SELECT c.name, SUM(i.total) AS revenue "
        "FROM invoices i "
        "JOIN contacts c ON c.contact_id = i.contact_fk "
        "GROUP BY c.name"
    )

    errors = check_plan_sql_consistency(hypothesis, sql)

    assert errors
    assert any("sales_order" in err for err in errors)
    assert any("invoices" in err for err in errors)


def test_schema_qualified_hypothesis_matches_qualified_sql():
    hypothesis = _hypothesis("olist_test.order_items", "price")
    sql = (
        "SELECT COALESCE(t.product_category_name_english, p.product_category_name) AS product_category, "
        "COALESCE(SUM(oi.price), 0) AS revenue "
        "FROM olist_test.order_items AS oi "
        "LEFT JOIN olist_test.products AS p ON p.product_id = oi.product_id "
        "LEFT JOIN olist_test.product_category_name_translation AS t "
        "ON t.product_category_name = p.product_category_name "
        "GROUP BY product_category "
        "ORDER BY revenue DESC"
    )

    errors = check_plan_sql_consistency(hypothesis, sql)

    assert errors == []


def test_aligned_hypothesis_and_sql_passes():
    hypothesis = _hypothesis("sales_order", "subtotal")
    sql = (
        "SELECT sr.sales_rep_id, COALESCE(SUM(so.subtotal), 0) AS revenue "
        "FROM sales_order so "
        "JOIN oim_project_sales_reps sr ON sr.project_fk = so.project_fk "
        "GROUP BY sr.sales_rep_id"
    )

    errors = check_plan_sql_consistency(hypothesis, sql)

    assert errors == []


def test_excluded_measure_in_sql_fails():
    hypothesis = _hypothesis("sales_order", "subtotal", grain_id="g1")
    sql = (
        "SELECT COALESCE(SUM(i.total), 0) AS revenue "
        "FROM invoices i"
    )

    errors = check_plan_sql_consistency(
        hypothesis,
        sql,
        excluded_measures=[("invoices", "total")],
    )

    assert errors
    assert any("excluded measure" in err.lower() for err in errors)


def test_row_count_accepts_count_column_not_only_star():
    hypothesis = _hypothesis("olist_test.order_items", "")
    sql = (
        "SELECT oi.seller_id, COUNT(oi.order_item_id) AS products_shipped "
        "FROM olist_test.order_items AS oi "
        "GROUP BY oi.seller_id"
    )

    errors = check_plan_sql_consistency(hypothesis, sql)

    assert errors == []


def test_row_count_hypothesis_count_star_alias_passes():
    hypothesis = _hypothesis("olist_test.order_items", "COUNT(*)")
    sql = (
        "SELECT oi.seller_id, COUNT(*) AS products_shipped "
        "FROM olist_test.order_items AS oi "
        "GROUP BY oi.seller_id"
    )

    errors = check_plan_sql_consistency(hypothesis, sql)

    assert errors == []


def test_excluded_row_count_does_not_block_other_measures_on_same_table():
    hypothesis = _hypothesis("olist_test.order_items", "price", grain_id="g1")
    sql = (
        "SELECT oi.seller_id, COALESCE(SUM(oi.price), 0) AS total_product_price "
        "FROM olist_test.order_items AS oi "
        "GROUP BY oi.seller_id"
    )

    errors = check_plan_sql_consistency(
        hypothesis,
        sql,
        excluded_measures=[("olist_test.order_items", "")],
    )

    assert errors == []


def test_excluded_row_count_still_blocks_count_on_same_table():
    hypothesis = _hypothesis("olist_test.order_items", "")
    sql = (
        "SELECT oi.seller_id, COUNT(*) AS products_shipped "
        "FROM olist_test.order_items AS oi "
        "GROUP BY oi.seller_id"
    )

    errors = check_plan_sql_consistency(
        hypothesis,
        sql,
        excluded_measures=[("olist_test.order_items", "")],
    )

    assert errors
    assert any("excluded measure" in err.lower() for err in errors)


def test_retry_same_grain_locked_hypothesis_preserved_in_pack():
    locked = _hypothesis("sales_order", "subtotal")
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="trace-regression",
        observed_catalog={
            "sales_order": ObservedTable(
                table="sales_order",
                create_ddl=(
                    "CREATE TABLE sales_order (order_id int PRIMARY KEY, "
                    "subtotal decimal(15,2), project_fk int);"
                ),
                evidence_id="ev-so",
                primary_key=["order_id"],
            ),
            "invoices": ObservedTable(
                table="invoices",
                create_ddl=(
                    "CREATE TABLE invoices (invoice_id int PRIMARY KEY, total decimal(15,2));"
                ),
                evidence_id="ev-inv",
                primary_key=["invoice_id"],
            ),
        },
    )
    grains = [
        CandidateGrain(
            grain_id="g0",
            fact_table="sales_order",
            metric_column="subtotal",
            score=110,
        ),
        CandidateGrain(
            grain_id="g1",
            fact_table="invoices",
            metric_column="total",
            score=80,
        ),
    ]

    pack = build_sql_pack(
        "top salesperson by sales revenue",
        result,
        candidate_grains=grains,
        locked_hypothesis=locked,
        structured_intent={"metric": "sales revenue", "dimensions": ["salesperson"]},
    )

    assert "## Locked hypothesis" in pack
    assert "fact_table=sales_order" in pack
    assert "metric_column=subtotal" in pack
    assert "subtotal" in pack
    assert "## Active grain" not in pack


@pytest.mark.asyncio
async def test_validator_wrapper_blocks_split_brain_before_guardrails():
    state = base_grain_state(
        generated_sql=(
            "SELECT SUM(i.total) FROM invoices i JOIN contacts c ON c.contact_id = i.contact_fk"
        ),
        sql_hypothesis=_hypothesis("sales_order", "subtotal"),
        tried_grains=[
            {
                "grain_id": "g1",
                "fact_table": "invoices",
                "metric_column": "total",
                "rows_count": 0,
                "reason": "wrong grain",
            }
        ],
    )

    updates = await validator_node_wrapper(state)

    assert updates["validation_passed"] is False
    assert updates["validation_errors"]
    assert updates["sql_retry_count"] == 1
