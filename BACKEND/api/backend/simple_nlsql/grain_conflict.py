"""Grain conflict detection and clarification helpers (Phase D)."""

from __future__ import annotations

from typing import Any

from simple_nlsql.schema_explorer.candidate_grains import CandidateGrain
from simple_nlsql.state import SimpleNLSQLState


def _row_measure_value(row: Any, metric_column: str) -> float | None:
    if not isinstance(row, dict) or not metric_column:
        return None
    target = metric_column.lower()
    for key, value in row.items():
        if str(key).lower() != target:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    return None


def _has_nonzero_measure(sample: list[Any], metric_column: str) -> bool:
    if not sample:
        return False
    if not metric_column:
        return True
    for row in sample:
        value = _row_measure_value(row, metric_column)
        if value is not None and value != 0:
            return True
    return False


def _friendly_table_label(fact_table: str) -> str:
    return fact_table.replace("_", " ").strip()


def _result_signature(entry: dict[str, Any]) -> dict[str, Any] | None:
    sample = list(entry.get("query_result") or [])[:5]
    metric_column = str(entry.get("metric_column") or "")
    if not _has_nonzero_measure(sample, metric_column):
        return None

    top_label = ""
    top_value = -1.0
    for row in sample:
        if not isinstance(row, dict):
            continue
        measure = _row_measure_value(row, metric_column)
        if measure is None:
            continue
        label = ""
        for key, value in row.items():
            if str(key).lower() == metric_column.lower():
                continue
            if value not in (None, ""):
                label = str(value)
                break
        if measure > top_value:
            top_value = measure
            top_label = label

    return {
        "grain_id": str(entry.get("grain_id") or ""),
        "fact_table": str(entry.get("fact_table") or ""),
        "metric_column": metric_column,
        "top_label": top_label,
        "top_value": top_value,
        "score": int(entry.get("score") or 0),
    }


def _collect_nonzero_signatures(state: SimpleNLSQLState) -> list[dict[str, Any]]:
    grains_by_id = {
        str(payload.get("grain_id")): CandidateGrain.model_validate(payload)
        for payload in state.get("candidate_grains") or []
        if isinstance(payload, dict) and payload.get("grain_id")
    }
    signatures: list[dict[str, Any]] = []
    seen_grain_ids: set[str] = set()

    for entry in state.get("tried_grains") or []:
        if not isinstance(entry, dict):
            continue
        grain_id = str(entry.get("grain_id") or "")
        grain = grains_by_id.get(grain_id)
        payload = dict(entry)
        if grain is not None:
            payload.setdefault("metric_column", grain.metric_column)
            payload.setdefault("score", grain.score)
        signature = _result_signature(payload)
        if signature is None or grain_id in seen_grain_ids:
            continue
        seen_grain_ids.add(grain_id)
        signatures.append(signature)

    best = dict(state.get("best_result_snapshot") or {})
    if best:
        grain_id = str(best.get("grain_id") or "")
        grain = grains_by_id.get(grain_id)
        payload = {
            "grain_id": grain_id,
            "fact_table": grain.fact_table if grain else "",
            "metric_column": str(best.get("metric_column") or (grain.metric_column if grain else "")),
            "query_result": list(best.get("query_result") or []),
            "score": grain.score if grain else 0,
        }
        signature = _result_signature(payload)
        if signature is not None and grain_id not in seen_grain_ids:
            signatures.append(signature)

    return signatures


def _signatures_conflict(left: dict[str, Any], right: dict[str, Any]) -> bool:
    if left["fact_table"] == right["fact_table"] and left["metric_column"] == right["metric_column"]:
        return False

    left_label = str(left.get("top_label") or "").strip().lower()
    right_label = str(right.get("top_label") or "").strip().lower()
    if left_label and right_label and left_label != right_label:
        return True

    left_value = float(left.get("top_value") or 0)
    right_value = float(right.get("top_value") or 0)
    if left_value <= 0 or right_value <= 0:
        return False
    ratio = max(left_value, right_value) / min(left_value, right_value)
    return ratio >= 3.0


def detect_grain_conflict(state: SimpleNLSQLState) -> str | None:
    """Return a clarification question when two non-zero grains clearly disagree."""
    signatures = _collect_nonzero_signatures(state)
    if len(signatures) < 2:
        return None

    for index in range(len(signatures)):
        for other in range(index + 1, len(signatures)):
            if _signatures_conflict(signatures[index], signatures[other]):
                left = _friendly_table_label(signatures[index]["fact_table"])
                right = _friendly_table_label(signatures[other]["fact_table"])
                return (
                    f"I found two quantity sources: {left} vs {right}. "
                    "Which should I use?"
                )
    return None


def apply_grain_conflict_bypass(state: SimpleNLSQLState) -> dict[str, str]:
    """Keep the higher-scored non-zero grain and record the assumption."""
    signatures = _collect_nonzero_signatures(state)
    if not signatures:
        return {}
    winner = max(signatures, key=lambda item: (item.get("score") or 0, item.get("top_value") or 0))
    label = _friendly_table_label(winner["fact_table"])
    assumption = f"Used {label} as the quantity source when multiple grains conflicted."
    existing = str(state.get("sql_explanation") or "").strip()
    if existing:
        assumption = f"{existing}; {assumption}"
    return {"sql_explanation": assumption}
