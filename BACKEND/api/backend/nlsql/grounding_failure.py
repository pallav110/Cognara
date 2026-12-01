"""Typed, user-safe grounding failure classification."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from nlsql.commitment.types import RequirementSlot


def _sources_text(
    committed_tables: Sequence[str],
    candidate_tables: Sequence[str],
) -> str:
    names: list[str] = []
    for table in list(committed_tables or []) + list(candidate_tables or []):
        name = str(table).strip()
        if name and name not in names:
            names.append(name)
    names = names[:5]
    if not names:
        return ""
    if len(names) == 1:
        return f" ({names[0]})"
    return f" ({', '.join(names)})"


def classify_grounding_failure(
    *,
    status: str,
    slots: Sequence[RequirementSlot],
    uncovered_slot_ids: Sequence[str],
    candidate_tables: Sequence[str],
    committed_tables: Sequence[str],
    catalog_reason: str = "",
    missing_catalog_tables: Sequence[str] = (),
) -> dict[str, Any]:
    """Return a stable internal code and a precise user-facing explanation."""
    details = {
        "status": status,
        "uncovered_slot_ids": list(uncovered_slot_ids),
        "candidate_tables": list(candidate_tables),
        "committed_tables": list(committed_tables),
        "catalog_reason": catalog_reason,
        "missing_catalog_tables": list(missing_catalog_tables),
    }

    sources = _sources_text(committed_tables, candidate_tables)
    if catalog_reason == "schema_validation_failed":
        return _failure(
            "SCHEMA_VALIDATION_FAILED",
            f"I found the relevant table{sources}, but its validated columns do not safely satisfy every requested metric, filter, or time field.",
            retryable=False,
            details=details,
        )
    if catalog_reason or missing_catalog_tables:
        missing_text = ", ".join(missing_catalog_tables)
        return _failure(
            "SCHEMA_CATALOG_UNAVAILABLE",
            (
                f"I found the relevant table{'' if len(missing_catalog_tables) == 1 else 's'}"
                f"{f' ({missing_text})' if missing_text else ''}, but I could not load "
                "a current validated column catalog. Please retry the schema refresh or try again shortly."
            ),
            retryable=True,
            details=details,
        )
    if status == "unproved_join":
        return _failure(
            "JOIN_PATH_NOT_FOUND",
            "I found the required data, but I could not prove a safe relationship between the selected tables.",
            retryable=False,
            details=details,
        )
    if status == "clarify":
        return _failure(
            "MULTIPLE_VALID_INTERPRETATIONS",
            "I found more than one valid way to interpret this question. Please choose the intended business meaning.",
            retryable=False,
            details=details,
        )

    uncovered = {slot_id for slot_id in uncovered_slot_ids}
    unresolved = [slot for slot in slots if slot.slot_id in uncovered]
    if any(slot.slot_type == "time" for slot in unresolved):
        return _failure(
            "TEMPORAL_FIELD_NOT_RESOLVED",
            f"I found the relevant data{sources}, but I cannot determine which column represents the requested date or time.",
            retryable=False,
            details=details,
        )
    if any(slot.slot_type == "filter" for slot in unresolved):
        return _failure(
            "FILTER_VALUE_NOT_RESOLVED",
            f"I found the relevant table{sources}, but I could not safely map one of the requested filters to a real column or stored value.",
            retryable=False,
            details=details,
        )
    if any(slot.slot_type == "metric" for slot in unresolved):
        return _failure(
            "AMBIGUOUS_METRIC",
            f"I found the relevant data{sources}, but I cannot safely determine which measure or aggregation answers this question.",
            retryable=False,
            details=details,
        )
    if any(slot.slot_type == "dimension" for slot in unresolved):
        return _failure(
            "COLUMN_NOT_FOUND",
            f"I found the relevant table{sources}, but I cannot map the requested breakdown to a real column.",
            retryable=False,
            details=details,
        )
    if any(slot.slot_type == "display" for slot in unresolved):
        return _failure(
            "DISPLAY_LABEL_NOT_RESOLVED",
            "I found the underlying data, but I cannot prove an approved lookup for the requested display labels or language.",
            retryable=False,
            details=details,
        )
    if any(slot.slot_type == "entity" for slot in unresolved) and not candidate_tables:
        return _failure(
            "TABLE_NOT_FOUND",
            "I could not find data in the selected database that represents the requested business entity.",
            retryable=False,
            details=details,
        )
    return _failure(
        "INSUFFICIENT_SEMANTIC_EVIDENCE",
        f"I found possible data sources{sources}, but there is not enough approved schema evidence to generate safe SQL.",
        retryable=False,
        details=details,
    )


def _failure(
    code: str,
    message: str,
    *,
    retryable: bool,
    details: dict[str, Any],
) -> dict[str, Any]:
    return {
        "code": code,
        "message": message,
        "retryable": retryable,
        "details": details,
    }


__all__ = ["classify_grounding_failure"]
