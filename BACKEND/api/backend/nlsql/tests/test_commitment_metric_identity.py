"""Regression tests: a metric keeps the words that distinguish it.

`_normalize_metric` reduced a compound metric to the bare measure word, so
two different requirements collapsed onto one slot id:

- "units sold"  -> "units"
- "average review score" -> "score"

Both are wrong. A slot is satisfied by a column that matches it, so
"units" and "units sold" must be different requirements -- otherwise the
wrong column can satisfy the slot, and the answer cites the wrong passage.

The subject noun is still dropped when it is known: "total order spending"
with entity "orders" is "spending", because "order" is the subject.
"""
from __future__ import annotations

from nlsql.commitment.slots import build_requirement_slots


def _metric_slots(metric: str, entities: list[str]) -> list[str]:
    slots = build_requirement_slots(
        {"metric": metric, "key_entities": entities}
    ).slots
    return [s.slot_id for s in slots if s.slot_id.startswith("metric:")]


def test_units_sold_keeps_its_qualifier():
    assert _metric_slots("units sold", ["products", "order_items"]) == [
        "metric:units_sold"
    ]


def test_average_review_score_keeps_its_qualifiers():
    assert _metric_slots("average review score", ["order_reviews"]) == [
        "metric:average_review_score"
    ]


def test_a_plain_measure_is_unchanged():
    assert _metric_slots("revenue", ["order_items", "order_payments"]) == [
        "metric:revenue"
    ]


def test_the_subject_noun_is_still_dropped():
    """"total order spending" with entity "orders" is "spending"."""
    assert _metric_slots("total order spending", ["orders"]) == ["metric:spending"]


def test_two_different_metrics_get_two_different_slots():
    units = _metric_slots("units sold", ["order_items"])
    plain = _metric_slots("units", ["order_items"])
    assert units != plain, (
        "'units sold' and 'units' are different requirements and must not "
        "share a slot"
    )


def test_a_count_metric_is_recognised():
    assert _metric_slots("total number of customers", ["customers"]) == [
        "metric:count"
    ]
