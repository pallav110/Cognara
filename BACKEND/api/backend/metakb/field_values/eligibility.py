"""FieldValues eligibility checks (guide §14.2)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from metakb.analyze.type_hierarchy import expand_types_with_descendants, is_type_descendant
from metakb.sensitivity.policy import allows_field_values

_FIELD_VALUES_MODES = frozenset({"list", "auto-list"})
_BLOCKED_VISIBILITY_TYPES = frozenset({"hidden", "sensitive", "retired"})
_FIELD_VALUES_SUPPORTED_TYPES = expand_types_with_descendants(
    (
        "type/Text",
        "type/Integer",
        "type/BigInteger",
        "type/Float",
        "type/Decimal",
        "type/Boolean",
        "type/Date",
        "type/DateTime",
        "type/Time",
    )
)


@dataclass(frozen=True, slots=True)
class FieldValuesEligibility:
    eligible: bool
    reasons: tuple[str, ...] = ()


def _is_active(entity: Any) -> bool:
    return int(getattr(entity, "active", 0) or 0) == 1


def _resolved_base_type(field: Any) -> str:
    return str(getattr(field, "base_type", None) or "").strip()


def _is_supported_base_type(base_type: str) -> bool:
    normalized = str(base_type or "").strip()
    if not normalized:
        return False
    for supported in _FIELD_VALUES_SUPPORTED_TYPES:
        if normalized == supported or is_type_descendant(normalized, supported):
            return True
    return False


def evaluate_field_values_eligibility(
    field: Any,
    *,
    table: Any | None = None,
    connection_active: bool = True,
) -> FieldValuesEligibility:
    """Return whether a field may acquire or retain cached FieldValues."""
    reasons: list[str] = []

    if table is not None and not _is_active(table):
        reasons.append("table_inactive")
    if not _is_active(field):
        reasons.append("field_inactive")

    has_field_values = str(getattr(field, "has_field_values", "none") or "none").strip().lower()
    if has_field_values not in _FIELD_VALUES_MODES:
        reasons.append("has_field_values_disabled")

    base_type = _resolved_base_type(field)
    if not _is_supported_base_type(base_type):
        reasons.append("unsupported_base_type")

    visibility = str(getattr(field, "visibility_type", "normal") or "normal").strip().lower()
    if visibility in _BLOCKED_VISIBILITY_TYPES:
        reasons.append("visibility_blocked")

    if int(getattr(field, "preview_display", 1) or 0) != 1:
        reasons.append("preview_disabled")

    if not allows_field_values(getattr(field, "sensitivity_status", None)):
        reasons.append("sensitivity_not_safe")

    if not connection_active:
        reasons.append("connection_inactive")

    return FieldValuesEligibility(
        eligible=not reasons,
        reasons=tuple(reasons),
    )


def field_values_eligible(
    field: Any,
    *,
    table: Any | None = None,
    connection_active: bool = True,
) -> bool:
    """Return True when all FieldValues eligibility conditions pass."""
    return evaluate_field_values_eligibility(
        field,
        table=table,
        connection_active=connection_active,
    ).eligible
