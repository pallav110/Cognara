"""Tests for intent-aware measure and dimension selection."""

from __future__ import annotations

from simple_nlsql.schema_explorer.candidate_grains import enumerate_candidate_grains
from simple_nlsql.schema_explorer.completeness import _is_summable_measure_column
from simple_nlsql.schema_explorer.contracts import ExplorerResult, ObservedColumn, ObservedTable, RelationshipCandidate
from simple_nlsql.schema_explorer.measure_intent import (
    column_intent_match_score,
    intent_dimension_tables,
    is_score_measure_column,
)
from nlsql.commitment.slots import infer_aggregation_operator


def _col(name: str, data_type: str) -> ObservedColumn:
    return ObservedColumn(name=name, data_type=data_type, nullable=True, comment=None)


def _olist_review_score_catalog() -> dict[str, ObservedTable]:
    return {
        "olist_test.order_items": ObservedTable(
            table="olist_test.order_items",
            create_ddl="",
            evidence_id="1",
            primary_key=["order_id", "order_item_id"],
            columns=[
                _col("order_id", "CHAR"),
                _col("seller_id", "CHAR"),
                _col("price", "DECIMAL"),
                _col("freight_value", "DECIMAL"),
            ],
            display_name="oi",
            relationships=[],
            safe_value_hints=[],
            lifecycle="production",
        ),
        "olist_test.order_reviews": ObservedTable(
            table="olist_test.order_reviews",
            create_ddl="",
            evidence_id="2",
            primary_key=["review_id"],
            columns=[
                _col("review_id", "CHAR"),
                _col("order_id", "CHAR"),
                _col("review_score", "INT"),
            ],
            display_name="or",
            relationships=[],
            safe_value_hints=[],
            lifecycle="production",
        ),
        "olist_test.orders": ObservedTable(
            table="olist_test.orders",
            create_ddl="",
            evidence_id="3",
            primary_key=["order_id"],
            columns=[_col("order_id", "CHAR"), _col("customer_id", "CHAR")],
            display_name="o",
            relationships=[],
            safe_value_hints=[],
            lifecycle="production",
        ),
        "olist_test.sellers": ObservedTable(
            table="olist_test.sellers",
            create_ddl="",
            evidence_id="4",
            primary_key=["seller_id"],
            columns=[_col("seller_id", "CHAR")],
            display_name="s",
            relationships=[],
            safe_value_hints=[],
            lifecycle="production",
        ),
        "olist_test.customers": ObservedTable(
            table="olist_test.customers",
            create_ddl="",
            evidence_id="5",
            primary_key=["customer_id"],
            columns=[_col("customer_id", "CHAR")],
            display_name="c",
            relationships=[],
            safe_value_hints=[],
            lifecycle="production",
        ),
    }


def _olist_review_score_relationships() -> list[RelationshipCandidate]:
    return [
        RelationshipCandidate(
            left_table="olist_test.order_items",
            left_column="order_id",
            right_table="olist_test.orders",
            right_column="order_id",
            authority="declared_fk",
            confidence="high",
            status="validated",
            reasons=[],
            evidence_ids=[],
            constraint="fk1",
            pairs=[["order_id", "order_id"]],
        ),
        RelationshipCandidate(
            left_table="olist_test.order_items",
            left_column="seller_id",
            right_table="olist_test.sellers",
            right_column="seller_id",
            authority="declared_fk",
            confidence="high",
            status="validated",
            reasons=[],
            evidence_ids=[],
            constraint="fk2",
            pairs=[["seller_id", "seller_id"]],
        ),
        RelationshipCandidate(
            left_table="olist_test.orders",
            left_column="customer_id",
            right_table="olist_test.customers",
            right_column="customer_id",
            authority="declared_fk",
            confidence="high",
            status="validated",
            reasons=[],
            evidence_ids=[],
            constraint="fk3",
            pairs=[["customer_id", "customer_id"]],
        ),
        RelationshipCandidate(
            left_table="olist_test.order_reviews",
            left_column="order_id",
            right_table="olist_test.orders",
            right_column="order_id",
            authority="declared_fk",
            confidence="high",
            status="validated",
            reasons=[],
            evidence_ids=[],
            constraint="fk4",
            pairs=[["order_id", "order_id"]],
        ),
    ]


def test_review_score_is_summable_measure_column():
    assert is_score_measure_column("review_score") is True
    assert _is_summable_measure_column("review_score", "INT") is True
    assert _is_summable_measure_column("freight_value", "DECIMAL") is True


def test_infer_aggregation_operator_for_average_review_score():
    structured_intent = {
        "metric": "average customer review score",
        "dimensions": ["seller"],
        "key_entities": ["sellers"],
    }
    assert infer_aggregation_operator(structured_intent) == "sum"


def test_intent_dimension_tables_prefers_seller():
    tables = [
        "olist_test.customers",
        "olist_test.sellers",
        "olist_test.order_reviews",
    ]
    preferred = intent_dimension_tables(tables, {"dimensions": ["seller"]})
    assert preferred == ["olist_test.sellers"]


def test_column_intent_match_prefers_review_score_over_freight():
    structured_intent = {
        "metric": "average customer review score",
        "dimensions": ["seller"],
    }
    review = column_intent_match_score(
        column_name="review_score",
        table_name="olist_test.order_reviews",
        structured_intent=structured_intent,
        question="Which sellers have the highest average customer review score?",
    )
    freight = column_intent_match_score(
        column_name="freight_value",
        table_name="olist_test.order_items",
        structured_intent=structured_intent,
        question="Which sellers have the highest average customer review score?",
    )
    assert review > freight


def test_enumerate_grains_prefers_review_score_for_seller_review_query():
    structured_intent = {
        "metric": "average customer review score",
        "dimensions": ["seller"],
        "key_entities": ["sellers", "customer reviews"],
    }
    question = "Which sellers have the highest average customer review score?"
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="x",
        observed_catalog=_olist_review_score_catalog(),
        relationships=_olist_review_score_relationships(),
    )
    grains = enumerate_candidate_grains(
        result,
        structured_intent=structured_intent,
        question=question,
    )

    assert grains
    assert grains[0].fact_table == "olist_test.order_reviews"
    assert grains[0].metric_column == "review_score"
    assert grains[0].dimension_table == "olist_test.sellers"
