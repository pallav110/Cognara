"""Deterministic clarification choices for unresolved analytical metrics."""
from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from nlsql.clarification_answers import unwrap_clarification_answer


_COUNT_WORDS = frozenset({"count", "number", "total", "many"})
_IDENTIFIER_SUFFIXES = ("_id", "_fk", "id", "fk")


def build_metric_clarification(state: Mapping[str, Any]) -> dict[str, Any]:
    slots = [row for row in (state.get("requirement_slots") or []) if isinstance(row, Mapping)]
    failure = state.get("grounding_failure") or {}
    details = failure.get("details") if isinstance(failure, Mapping) else {}
    uncovered_ids = {
        str(value)
        for value in ((details or {}).get("uncovered_slot_ids") or [])
        if value
    }
    metric_slot = next(
        (
            dict(slot)
            for slot in slots
            if slot.get("slot_type") == "metric"
            and (not uncovered_ids or str(slot.get("slot_id") or "") in uncovered_ids)
        ),
        None,
    )
    if metric_slot is None:
        return {}

    metric_name = str(metric_slot.get("value") or metric_slot.get("normalized") or "metric").strip()
    metric_tokens = set(_tokens(metric_name))
    if not metric_tokens & {"count", "number", "many"}:
        return {}
    entity_terms = _entity_terms(state, metric_name)
    subject_label = _subject_label(metric_name, entity_terms)
    candidates = [
        dict(row)
        for row in (state.get("grounding_candidates") or [])
        if isinstance(row, Mapping) and row.get("table")
    ]
    support_slot_ids = {
        str(slot.get("slot_id") or "")
        for slot in slots
        if slot.get("slot_type") in {"entity", "dimension"}
    }
    candidates.sort(
        key=lambda row: (
            -len(set(row.get("slots_coverable") or []) & support_slot_ids),
            -float(row.get("rrf_score") or 0.0),
            -float(row.get("likelihood") or 0.0),
            str(row.get("table") or ""),
        )
    )

    options: list[dict[str, Any]] = []
    for candidate in candidates:
        table = str(candidate.get("table") or "").strip()
        column_hits = [
            dict(hit)
            for hit in (candidate.get("column_hits") or [])
            if isinstance(hit, Mapping) and hit.get("column")
        ]
        identifiers = sorted(
            column_hits,
            key=lambda hit: _identifier_priority(hit, entity_terms),
        )
        identifiers = [
            hit for hit in identifiers
            if _identifier_priority(hit, entity_terms)[0] < 4
        ]
        if identifiers:
            distinct_column = str(identifiers[0]["column"])
            _append_option(options, {
                "id": f"distinct:{table}:{distinct_column}",
                "label": f"Count distinct {subject_label}",
                "description": f"Treat repeated records for the same {subject_label.rstrip('s')} as one.",
                "binding": _binding(
                    metric_name=metric_name,
                    table=table,
                    column=distinct_column,
                    aggregation="COUNT_DISTINCT",
                ),
            })

        row_column = _row_count_column(candidate, column_hits)
        if row_column:
            table_label = _humanize(table)
            _append_option(options, {
                "id": f"rows:{table}:{row_column}",
                "label": f"Count records in {table_label}",
                "description": f"Count every matching row in {table_label}, including repeated {subject_label}.",
                "binding": _binding(
                    metric_name=metric_name,
                    table=table,
                    column=row_column,
                    aggregation="COUNT",
                ),
            })
        if len(options) >= 3:
            break

    if not options:
        return {}

    _disambiguate_duplicate_labels(options)
    return {
        "metric_name": metric_name,
        "question": f"What should '{_humanize(metric_name)}' count?",
        "options": options[:3],
    }


def select_metric_clarification_option(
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
            _normalize(str(option.get("id") or "")),
            _normalize(str(option.get("label") or "")),
        }:
            return option
    if "distinct" in normalized or "unique" in normalized:
        return next(
            (
                option for option in options
                if str((option.get("binding") or {}).get("aggregation") or "").upper()
                == "COUNT_DISTINCT"
            ),
            None,
        )
    if ("number of" in normalized or normalized.startswith("number ")) and not any(
        token in normalized for token in ("record", "row", "every")
    ):
        return next(
            (
                option for option in options
                if str((option.get("binding") or {}).get("aggregation") or "").upper()
                == "COUNT_DISTINCT"
            ),
            None,
        )
    if any(token in normalized for token in ("record", "row", "every")):
        return next(
            (
                option for option in options
                if str((option.get("binding") or {}).get("aggregation") or "").upper()
                == "COUNT"
            ),
            None,
        )
    answer_tokens = set(_tokens(normalized))
    ranked = sorted(
        (
            (
                len(answer_tokens & set(_tokens(str(option.get("label") or "")))),
                option,
            )
            for option in options
        ),
        key=lambda item: item[0],
        reverse=True,
    )
    if ranked and ranked[0][0] >= 2 and (
        len(ranked) == 1 or ranked[0][0] > ranked[1][0]
    ):
        return ranked[0][1]
    return None


def _binding(*, metric_name: str, table: str, column: str, aggregation: str) -> dict[str, Any]:
    return {
        "metric_name": metric_name,
        "table": table,
        "column": column,
        "aggregation": aggregation,
        "formula": (
            f"COUNT(DISTINCT {column})"
            if aggregation == "COUNT_DISTINCT"
            else f"COUNT({column})"
        ),
        "null_handling": "IGNORE",
        "bound": True,
        "binding_authority": "user_clarification",
    }


def _entity_terms(state: Mapping[str, Any], metric_name: str) -> list[str]:
    intent = state.get("structured_intent") or {}
    entities = intent.get("key_entities") if isinstance(intent, Mapping) else []
    terms: list[str] = []
    for entity in entities or []:
        terms.extend(_tokens(str(entity)))
    if terms:
        return list(dict.fromkeys(terms))
    return [token for token in _tokens(metric_name) if token not in _COUNT_WORDS]


def _subject_label(metric_name: str, entity_terms: Sequence[str]) -> str:
    tokens = [token for token in _tokens(metric_name) if token not in _COUNT_WORDS]
    if not tokens:
        tokens = list(entity_terms) or ["records"]
    label = " ".join(tokens)
    if label and not label.endswith("s"):
        label += "s"
    return label or "records"


def _identifier_priority(hit: Mapping[str, Any], entity_terms: Sequence[str]) -> tuple[int, int, str]:
    column = str(hit.get("column") or "").lower()
    folded = set(_tokens(column))
    entity_match = bool(folded & set(entity_terms))
    is_identifier = bool(
        hit.get("is_primary")
        or hit.get("is_foreign")
        or str(hit.get("role") or "").lower() == "identifier"
        or column.endswith(_IDENTIFIER_SUFFIXES)
    )
    if entity_match and is_identifier:
        rank = 0
    elif entity_match:
        rank = 1
    elif hit.get("is_primary"):
        rank = 2
    elif is_identifier:
        rank = 3
    else:
        rank = 4
    return rank, len(column), column


def _row_count_column(candidate: Mapping[str, Any], hits: Sequence[Mapping[str, Any]]) -> str:
    primary_key = candidate.get("primary_key") or []
    if primary_key:
        return str(primary_key[0])
    for hit in hits:
        if hit.get("is_primary"):
            return str(hit.get("column") or "")
    for hit in hits:
        if str(hit.get("column") or "").lower() == "id":
            return str(hit.get("column") or "")
    return ""


def _append_option(options: list[dict[str, Any]], option: dict[str, Any]) -> None:
    key = (
        str((option.get("binding") or {}).get("table") or "").lower(),
        str((option.get("binding") or {}).get("column") or "").lower(),
        str((option.get("binding") or {}).get("aggregation") or "").upper(),
    )
    existing = {
        (
            str((row.get("binding") or {}).get("table") or "").lower(),
            str((row.get("binding") or {}).get("column") or "").lower(),
            str((row.get("binding") or {}).get("aggregation") or "").upper(),
        )
        for row in options
    }
    if key not in existing:
        options.append(option)


def _disambiguate_duplicate_labels(options: list[dict[str, Any]]) -> None:
    counts: dict[str, int] = {}
    for option in options:
        label = str(option.get("label") or "")
        counts[label] = counts.get(label, 0) + 1
    for option in options:
        label = str(option.get("label") or "")
        if counts.get(label, 0) <= 1:
            continue
        table = str((option.get("binding") or {}).get("table") or "")
        option["label"] = f"{label} using {_humanize(table)}"


def _tokens(value: str) -> list[str]:
    return [token for token in re.findall(r"[a-z0-9]+", (value or "").lower()) if token]


def _humanize(value: str) -> str:
    return " ".join(_tokens(value))


def _normalize(value: str) -> str:
    return " ".join(_tokens(value))


__all__ = ["build_metric_clarification", "select_metric_clarification_option"]
