"""Category-to-enforcement policy for MetaKB data sensitivity.

Guide §13.4: enforcement status is separate from the Metabase-compatible
``data_sensitivity`` label. Only ``safe`` fields may acquire FieldValues;
``unknown``, ``failed``, and ``restricted`` are fail-closed.

When the substring classifier finds no match, Metabase writes ``PUBLIC`` for the
``data_sensitivity`` label (see Metabase PR #81752). That label maps to ``safe``.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from metakb.settings import METAKB_DATA_SENSITIVITY_ENABLED


class SensitivityStatus(str, Enum):
    UNKNOWN = "unknown"
    SAFE = "safe"
    RESTRICTED = "restricted"
    FAILED = "failed"


# Metabase ``column-data-sensitivity-types`` order (most severe first).
DATA_SENSITIVITY_CATEGORIES: tuple[str, ...] = (
    "SEC_KEY",
    "SYS_TELEMETRY",
    "PHI",
    "BIO_GEN",
    "PCI_FIN",
    "SENS_PERS",
    "PII",
    "CORP_IP",
    "BIZ_CONF",
    "PUBLIC",
)

_SENSITIVE_CATEGORIES = frozenset(DATA_SENSITIVITY_CATEGORIES[:-1])
_SAFE_CATEGORIES = frozenset({"PUBLIC"})

# Bump when the category→status mapping or cleanup rules change materially.
CURRENT_SENSITIVITY_POLICY_VERSION = 1

DEFAULT_UNCLASSIFIED_DATA_SENSITIVITY = "PUBLIC"


def resolve_data_sensitivity_category(inferred_category: str | None) -> str:
    """Return the persisted ``data_sensitivity`` label for one classifier pass.

    Metabase never emits ``PUBLIC`` from rule matching; the scan step writes it
    when no other category matched.
    """
    if inferred_category is None:
        return DEFAULT_UNCLASSIFIED_DATA_SENSITIVITY
    normalized = str(inferred_category).strip().upper()
    return normalized or DEFAULT_UNCLASSIFIED_DATA_SENSITIVITY


def category_to_enforcement_status(category: str | None) -> str:
    """Map a ``data_sensitivity`` label to an enforcement status.

    Unclassified fields (``None`` or blank) remain ``unknown``. Only ``PUBLIC``
    is treated as ``safe``; every other recognized category is ``restricted``.
    Unrecognized labels fail closed to ``unknown``.
    """
    if category is None:
        return SensitivityStatus.UNKNOWN.value
    normalized = str(category).strip().upper()
    if not normalized:
        return SensitivityStatus.UNKNOWN.value
    if normalized in _SAFE_CATEGORIES:
        return SensitivityStatus.SAFE.value
    if normalized in _SENSITIVE_CATEGORIES:
        return SensitivityStatus.RESTRICTED.value
    return SensitivityStatus.UNKNOWN.value


def resolve_enforcement_status(
    category: str | None,
    *,
    classifier_failed: bool = False,
) -> str:
    """Resolve the final enforcement status for a field classification pass."""
    if classifier_failed:
        return SensitivityStatus.FAILED.value
    return category_to_enforcement_status(category)


def sensitivity_enforcement_enabled() -> bool:
    """Return True when data-sensitivity enforcement is active."""
    return bool(METAKB_DATA_SENSITIVITY_ENABLED)


def allows_field_values(status: str | None) -> bool:
    """Return True only when FieldValues persistence is permitted by policy."""
    if not sensitivity_enforcement_enabled():
        return False
    return str(status or "").strip().lower() == SensitivityStatus.SAFE.value


def requires_field_value_cleanup(old_status: str | None, new_status: str | None) -> bool:
    """Return True when cached literals must be removed after a status change."""
    return allows_field_values(old_status) and not allows_field_values(new_status)


def catalog_needs_policy_reevaluation(catalog: Any) -> bool:
    """Return True when the catalog must re-apply the current enforcement policy."""
    stored = int(getattr(catalog, "sensitivity_policy_version", 0) or 0)
    return stored < CURRENT_SENSITIVITY_POLICY_VERSION
