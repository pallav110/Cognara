"""Shared measure-token families for slot building and coverage tagging.

These are concept classes (money / score / volume), not per-database column
names. A table named ``sales`` can still be an entity when the metric is an
explicit count.
"""
from __future__ import annotations

MONEY_MEASURES: frozenset[str] = frozenset({
    "revenue", "sales", "payment", "payments", "price", "amount",
    "spending", "gmv", "income", "profit", "billing", "arr", "mrr",
})
SCORE_MEASURES: frozenset[str] = frozenset({
    "score", "rating", "ratings", "stars", "star",
})
VOLUME_COLUMNS: frozenset[str] = frozenset({
    "units", "unit", "quantity", "qty", "volume",
})
VOLUME_PHRASES: frozenset[str] = VOLUME_COLUMNS | frozenset({"sold"})
MEASURE_TOKENS: frozenset[str] = MONEY_MEASURES | SCORE_MEASURES | VOLUME_COLUMNS
LABEL_COLUMN_TOKENS: frozenset[str] = frozenset({
    "name", "label", "title", "description", "english", "display",
})
