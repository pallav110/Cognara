"""Intent-aware measure and dimension matching for grain selection."""

from __future__ import annotations

import re
from typing import Any, Optional

from nlsql.commitment.lexicon import MEASURE_TOKENS, MONEY_MEASURES, SCORE_MEASURES, VOLUME_COLUMNS

_AGGREGATE_CUES = frozenset(
    {
        "average",
        "avg",
        "mean",
        "total",
        "sum",
        "highest",
        "lowest",
        "top",
        "most",
        "least",
        "maximum",
        "minimum",
        "max",
        "min",
    }
)
_STOP_TOKENS = _AGGREGATE_CUES | frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "have",
        "has",
        "been",
        "their",
        "customer",
        "customers",
        "seller",
        "sellers",
        "order",
        "orders",
        "number",
        "count",
        "many",
        "much",
    }
)


def is_score_measure_column(name: str) -> bool:
    """True for review_score, satisfaction_score, star_rating, etc."""
    lowered = (name or "").lower()
    if not lowered:
        return False
    if lowered.endswith(("_id", "_key", "_fk")) or lowered in {"id", "pk"}:
        return False
    parts = [part for part in lowered.split("_") if part]
    return any(part in SCORE_MEASURES for part in parts) or any(
        token in lowered for token in SCORE_MEASURES
    )


def is_volume_measure_column(name: str) -> bool:
    lowered = (name or "").lower()
    parts = [part for part in lowered.split("_") if part]
    return any(part in VOLUME_COLUMNS for part in parts)


def is_money_measure_column(name: str) -> bool:
    lowered = (name or "").lower()
    parts = [part for part in lowered.split("_") if part]
    return any(part in MONEY_MEASURES for part in parts)


def intent_measure_tokens(
    *,
    structured_intent: Optional[dict[str, Any]] = None,
    question: str = "",
) -> frozenset[str]:
    """Content tokens from metric + question that may name a measure column."""
    tokens: set[str] = set()
    if structured_intent:
        metric = str(structured_intent.get("metric") or "").strip().lower()
        for word in re.findall(r"[a-zA-Z_]{2,}", metric):
            if word not in _STOP_TOKENS:
                tokens.add(word)
        for entity in structured_intent.get("key_entities") or []:
            for word in re.findall(r"[a-zA-Z_]{2,}", str(entity).lower()):
                if word in MEASURE_TOKENS:
                    tokens.add(word)
    for word in re.findall(r"[a-zA-Z_]{2,}", (question or "").lower()):
        if word in MEASURE_TOKENS and word not in _STOP_TOKENS:
            tokens.add(word)
    return frozenset(tokens)


def intent_measure_families(
    *,
    structured_intent: Optional[dict[str, Any]] = None,
    question: str = "",
) -> frozenset[str]:
    """Return measure families implied by intent: score, money, volume."""
    tokens = intent_measure_tokens(
        structured_intent=structured_intent,
        question=question,
    )
    families: set[str] = set()
    if tokens & SCORE_MEASURES:
        families.add("score")
    if tokens & MONEY_MEASURES:
        families.add("money")
    if tokens & VOLUME_COLUMNS:
        families.add("volume")
    return frozenset(families)


def column_intent_match_score(
    *,
    column_name: str,
    table_name: str,
    structured_intent: Optional[dict[str, Any]] = None,
    question: str = "",
) -> int:
    """Higher when a column/table pair matches the asked measure semantics."""
    if not structured_intent and not question:
        return 0

    column = (column_name or "").lower()
    table = (table_name or "").lower()
    metric_text = str(structured_intent.get("metric") or "").lower() if structured_intent else ""
    families = intent_measure_families(
        structured_intent=structured_intent,
        question=question,
    )
    tokens = intent_measure_tokens(
        structured_intent=structured_intent,
        question=question,
    )
    score = 0

    if families == frozenset({"score"}):
        if is_score_measure_column(column_name):
            score += 45
        elif is_money_measure_column(column_name) or column in {"price", "freight_value", "amount"}:
            score -= 35
    elif families == frozenset({"money"}):
        if is_money_measure_column(column_name):
            score += 35
        elif is_score_measure_column(column_name):
            score -= 20
    elif families == frozenset({"volume"}):
        if is_volume_measure_column(column_name):
            score += 35

    for token in tokens:
        if token in column or token in table:
            score += 12

    if metric_text and column and column in metric_text.replace(" ", "_"):
        score += 25
    if metric_text and table and any(part in metric_text for part in table.split("_") if len(part) >= 4):
        score += 10

    return score


def intent_dimension_tables(
    dimension_tables: list[str],
    structured_intent: Optional[dict[str, Any]] = None,
) -> list[str]:
    """Dimension tables that match structured_intent.dimensions, best first."""
    if not structured_intent or not dimension_tables:
        return []

    from simple_nlsql.schema_explorer.completeness import _table_matches_entity_token

    preferred: list[str] = []
    seen: set[str] = set()
    for raw in structured_intent.get("dimensions") or []:
        dim = str(raw or "").strip().lower()
        if not dim:
            continue
        matches = [
            table_name
            for table_name in dimension_tables
            if _table_matches_entity_token(table_name, dim)
        ]
        for table_name in sorted(matches, key=len):
            if table_name not in seen:
                preferred.append(table_name)
                seen.add(table_name)
    return preferred
