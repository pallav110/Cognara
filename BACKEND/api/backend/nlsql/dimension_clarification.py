"""Deterministic clarification choices for unresolved analytical dimensions."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from nlsql.clarification_answers import unwrap_clarification_answer


def dimension_column_hints(slots: Sequence[Any]) -> list[str]:
    """Return physical-name candidates for exact KB lookup before vector fallback."""
    hints: list[str] = []
    for slot in slots:
        slot_type = _field(slot, "slot_type")
        normalized = _normalize(_field(slot, "normalized") or _field(slot, "value"))
        if slot_type != "dimension" or len(normalized) < 4:
            continue
        if normalized not in hints:
            hints.append(normalized)
    return hints


def build_dimension_clarification(state: Mapping[str, Any]) -> dict[str, Any]:
    slots = [row for row in (state.get("requirement_slots") or []) if isinstance(row, Mapping)]
    failure = state.get("grounding_failure") or {}
    details = failure.get("details") if isinstance(failure, Mapping) else {}
    uncovered_ids = {
        str(value)
        for value in ((details or {}).get("uncovered_slot_ids") or [])
        if value
    }
    dimension = next(
        (
            dict(slot)
            for slot in slots
            if slot.get("slot_type") == "dimension"
            and (not uncovered_ids or str(slot.get("slot_id") or "") in uncovered_ids)
        ),
        None,
    )
    if dimension is None:
        return {}

    dimension_name = str(
        dimension.get("value") or dimension.get("normalized") or "breakdown"
    ).strip()
    normalized = _normalize(dimension.get("normalized") or dimension_name)
    preferred_table = str(
        (state.get("runtime_metric_binding") or {}).get("table") or ""
    ).lower()
    candidates = [
        dict(row)
        for row in (state.get("grounding_candidates") or [])
        if isinstance(row, Mapping) and row.get("table")
    ]
    candidates.sort(key=lambda row: (
        0 if str(row.get("table") or "").lower() == preferred_table else 1,
        0 if row.get("status") == "committed" else 1,
        -float(row.get("rrf_score") or 0.0),
        -float(row.get("likelihood") or 0.0),
        str(row.get("table") or ""),
    ))

    options: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for candidate in candidates:
        table = str(candidate.get("table") or "").strip()
        for hit in candidate.get("column_hits") or []:
            if not isinstance(hit, Mapping):
                continue
            column = str(hit.get("column") or "").strip()
            semantic_label = str(hit.get("semantic_label") or "").strip()
            if not column or normalized not in {
                _normalize(column),
                _normalize(semantic_label),
            }:
                continue
            key = (table.lower(), column.lower())
            if key in seen:
                continue
            seen.add(key)
            options.append({
                "id": f"{table}.{column}",
                "label": f"{_humanize(column)} from {_humanize(table)}",
                "description": f"Group the result using {table}.{column}.",
                "binding": {
                    "dimension_name": dimension_name,
                    "table": table,
                    "column": column,
                    "bound": True,
                    "binding_authority": "user_clarification",
                },
            })
            if len(options) >= 5:
                break
        if len(options) >= 5:
            break
    if not options:
        return {}
    return {
        "dimension_name": dimension_name,
        "question": f"Which data field should be used for the '{_humanize(dimension_name)}' breakdown?",
        "options": options,
    }


def select_dimension_clarification_option(
    answer: Any,
    clarification: Mapping[str, Any],
) -> dict[str, Any] | None:
    options = [
        dict(row)
        for row in (clarification.get("options") or [])
        if isinstance(row, Mapping)
    ]
    text = unwrap_clarification_answer(answer)
    if not text:
        return None
    if text.isdigit():
        index = int(text) - 1
        if 0 <= index < len(options):
            return options[index]
    normalized = _normalize(text)
    for option in options:
        if normalized in {
            _normalize(option.get("id")),
            _normalize(option.get("label")),
        }:
            return option
    column_matches = [
        option
        for option in options
        if normalized == _normalize((option.get("binding") or {}).get("column"))
    ]
    return column_matches[0] if len(column_matches) == 1 else None


def _field(value: Any, name: str) -> str:
    if isinstance(value, Mapping):
        return str(value.get(name) or "")
    return str(getattr(value, name, "") or "")


def _normalize(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")


def _humanize(value: Any) -> str:
    return _normalize(value).replace("_", " ")


__all__ = [
    "build_dimension_clarification",
    "dimension_column_hints",
    "select_dimension_clarification_option",
]
