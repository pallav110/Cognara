"""Sensitivity invalidation and FieldValues cleanup helpers."""

from __future__ import annotations

from typing import Any

from metakb.sensitivity.policy import (
    CURRENT_SENSITIVITY_POLICY_VERSION,
    catalog_needs_policy_reevaluation,
    requires_field_value_cleanup,
)

__all__ = [
    "CURRENT_SENSITIVITY_POLICY_VERSION",
    "catalog_needs_policy_reevaluation",
    "field_values_must_be_removed",
]


def field_values_must_be_removed(
    old_status: str | None,
    new_status: str | None,
) -> bool:
    """Return True when a status transition requires deleting cached FieldValues."""
    return requires_field_value_cleanup(old_status, new_status)
