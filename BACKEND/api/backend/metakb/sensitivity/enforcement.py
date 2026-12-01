"""Classify fields and resolve sensitivity enforcement status."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from metakb.analyze.classifiers.data_sensitivity import (
    DATA_SENSITIVITY_CLASSIFIER_VERSION,
    TableContext,
    infer_data_sensitivity,
)
from metakb.observability.safe_logging import safe_exception_summary
from metakb.sensitivity.policy import (
    SensitivityStatus,
    requires_field_value_cleanup,
    resolve_data_sensitivity_category,
    resolve_enforcement_status,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class FieldSensitivityClassification:
    """Outcome of one field sensitivity classification pass."""

    data_sensitivity: str | None
    sensitivity_status: str
    classifier_version: int
    classifier_failed: bool
    requires_field_value_cleanup: bool
    status_changed: bool
    category_changed: bool


def _normalize_category(category: str | None) -> str | None:
    if category is None:
        return None
    normalized = str(category).strip().upper()
    return normalized or None


def _normalize_status(status: str | None) -> str:
    return str(status or "unknown").strip().lower() or "unknown"


def classify_field_sensitivity(
    field: Any,
    *,
    table_context: TableContext | dict[str, Any] | None = None,
    previous_status: str | None = None,
    previous_category: str | None = None,
) -> FieldSensitivityClassification:
    """Run the data-sensitivity classifier and resolve enforcement status."""
    if previous_status is None:
        previous_status = getattr(field, "sensitivity_status", None)
    if previous_category is None:
        previous_category = getattr(field, "data_sensitivity", None)

    prior_status = _normalize_status(previous_status)
    prior_category = _normalize_category(previous_category)

    classifier_failed = False
    category: str | None = None
    try:
        category = infer_data_sensitivity(field, table_context=table_context)
    except Exception as exc:
        classifier_failed = True
        logger.warning(
            "MetaKB data-sensitivity classifier failed field_id=%s error_type=%s",
            getattr(field, "id", None),
            safe_exception_summary(exc),
        )

    if classifier_failed:
        normalized_category = _normalize_category(category)
        status = resolve_enforcement_status(
            normalized_category,
            classifier_failed=True,
        )
    else:
        normalized_category = _normalize_category(
            resolve_data_sensitivity_category(category)
        )
        status = resolve_enforcement_status(
            normalized_category,
            classifier_failed=False,
        )

    return FieldSensitivityClassification(
        data_sensitivity=normalized_category,
        sensitivity_status=status,
        classifier_version=DATA_SENSITIVITY_CLASSIFIER_VERSION,
        classifier_failed=classifier_failed,
        requires_field_value_cleanup=requires_field_value_cleanup(
            prior_status,
            status,
        ),
        status_changed=status != prior_status,
        category_changed=normalized_category != prior_category,
    )


def apply_sensitivity_classification(
    field: Any,
    result: FieldSensitivityClassification,
) -> None:
    """Write a classification result onto a catalog field model."""
    field.data_sensitivity = result.data_sensitivity
    field.sensitivity_status = result.sensitivity_status
    field.sensitivity_classifier_version = result.classifier_version


def classify_fields_sensitivity(
    fields: list[Any],
    *,
    table_context: TableContext | dict[str, Any] | None = None,
) -> list[FieldSensitivityClassification]:
    """Classify a batch of fields against the same table context."""
    return [
        classify_field_sensitivity(field, table_context=table_context)
        for field in fields
    ]


def reevaluate_field_enforcement_from_policy(field: Any) -> FieldSensitivityClassification:
    """Re-apply the approved category-to-status mapping without re-running the classifier.

    Used when ``sensitivity_policy_version`` on the catalog is behind
    ``CURRENT_SENSITIVITY_POLICY_VERSION``. Classifier failures remain ``failed``
    until a full classification pass succeeds.
    """
    prior_status = _normalize_status(getattr(field, "sensitivity_status", None))
    prior_category = _normalize_category(getattr(field, "data_sensitivity", None))
    classifier_version = int(
        getattr(field, "sensitivity_classifier_version", None)
        or DATA_SENSITIVITY_CLASSIFIER_VERSION
    )

    if prior_status == SensitivityStatus.FAILED.value:
        return FieldSensitivityClassification(
            data_sensitivity=prior_category,
            sensitivity_status=SensitivityStatus.FAILED.value,
            classifier_version=classifier_version,
            classifier_failed=True,
            requires_field_value_cleanup=False,
            status_changed=False,
            category_changed=False,
        )

    normalized_category = _normalize_category(
        resolve_data_sensitivity_category(prior_category)
        if prior_status != SensitivityStatus.FAILED.value
        else prior_category
    )
    status = resolve_enforcement_status(normalized_category, classifier_failed=False)
    return FieldSensitivityClassification(
        data_sensitivity=normalized_category,
        sensitivity_status=status,
        classifier_version=classifier_version,
        classifier_failed=False,
        requires_field_value_cleanup=requires_field_value_cleanup(
            prior_status,
            status,
        ),
        status_changed=status != prior_status,
        category_changed=False,
    )
