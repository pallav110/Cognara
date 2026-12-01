"""Bind hard metric slots to approved, schema-bound KB metric definitions."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from nlsql.commitment.types import RequirementSlot

_AGGREGATION_TOKENS = frozenset({
    "average", "avg", "count", "maximum", "max", "minimum", "min",
    "number", "sum", "total",
})


@dataclass
class MetricBindingDecision:
    bindings: dict[str, dict[str, Any]] = field(default_factory=dict)
    conflicts: list[dict[str, Any]] = field(default_factory=list)


def bind_metric_definitions(
    slots: list[RequirementSlot],
    metric_rows: Iterable[Mapping[str, Any]],
    available_tables: Iterable[str],
) -> MetricBindingDecision:
    """Apply only unique, bound, approved metric definitions to metric slots."""
    available = {str(table).strip().lower(): str(table).strip() for table in available_tables}
    rows = [dict(row) for row in metric_rows if isinstance(row, Mapping)]
    decision = MetricBindingDecision()

    for slot in slots:
        if slot.slot_type != "metric":
            continue
        if slot.binding_authority == "user_clarification":
            continue
        scored: list[tuple[int, int, dict[str, Any]]] = []
        for index, row in enumerate(rows):
            table = str(row.get("table") or "").strip()
            column = str(row.get("column") or "").strip()
            if not table or not column or table.lower() not in available:
                continue
            if not bool(row.get("bound")):
                continue
            score = _metric_match_score(slot, str(row.get("metric_name") or ""))
            if score:
                scored.append((score, -index, row))
        if not scored:
            continue

        best_score = max(item[0] for item in scored)
        best = [row for score, _, row in scored if score == best_score]
        distinct = {
            (str(row.get("table") or "").lower(), str(row.get("column") or "").lower())
            for row in best
        }
        if len(distinct) > 1:
            slot.binding_authority = "conflicting_approved_metrics"
            decision.conflicts.append({
                "slot_id": slot.slot_id,
                "metric": slot.value,
                "candidates": best,
            })
            continue

        binding = best[0]
        canonical_table = available[str(binding["table"]).lower()]
        slot.source = "metric_definition"
        slot.source_ref = str(binding.get("metric_name") or slot.value)
        slot.table_hint = canonical_table
        slot.column_hint = str(binding["column"])
        slot.aggregation_hint = str(binding.get("aggregation") or "").upper() or None
        slot.binding_authority = "approved_metric"
        decision.bindings[slot.slot_id] = {
            **binding,
            "table": canonical_table,
        }
    return decision


def _metric_match_score(slot: RequirementSlot, metric_name: str) -> int:
    slot_tokens = _semantic_tokens(slot.normalized or slot.value)
    metric_tokens = _semantic_tokens(metric_name)
    if not slot_tokens or not metric_tokens:
        return 0
    if slot_tokens == metric_tokens:
        return 4
    if slot_tokens <= metric_tokens or metric_tokens <= slot_tokens:
        return 3
    overlap = len(slot_tokens & metric_tokens) / max(len(slot_tokens), len(metric_tokens))
    return 2 if overlap >= 0.6 else 0


def _semantic_tokens(value: str) -> set[str]:
    tokens = {
        token
        for token in re.findall(r"[a-z0-9]+", (value or "").lower())
        if token not in _AGGREGATION_TOKENS
    }
    return tokens


__all__ = ["MetricBindingDecision", "bind_metric_definitions"]
