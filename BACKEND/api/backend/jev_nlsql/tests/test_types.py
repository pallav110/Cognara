"""Tests for core jev_nlsql data types."""

from __future__ import annotations

from jev_nlsql.types import JoinEdge


def test_composite_predicate_emits_full_conjunction():
    edge = JoinEdge(
        left_table="line_items",
        left_columns=("order_id", "line_no"),
        right_table="orders",
        right_columns=("order_id", "line_no"),
        evidence="declared",
    )
    assert edge.predicate() == (
        "line_items.order_id = orders.order_id AND line_items.line_no = orders.line_no"
    )


def test_single_column_predicate_unchanged():
    edge = JoinEdge(
        left_table="orders",
        left_columns=("customer_id",),
        right_table="customers",
        right_columns=("id",),
        evidence="name",
    )
    assert edge.predicate() == "orders.customer_id = customers.id"
