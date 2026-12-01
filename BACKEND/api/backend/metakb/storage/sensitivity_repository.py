"""Read/write helpers for sensitivity phase persistence."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from metakb.analyze.classifiers.data_sensitivity import (
    DATA_SENSITIVITY_CLASSIFIER_VERSION,
    TableContext,
)
from metakb.sensitivity.enforcement import (
    FieldSensitivityClassification,
    apply_sensitivity_classification,
    classify_field_sensitivity,
    reevaluate_field_enforcement_from_policy,
)
from metakb.sensitivity.policy import (
    CURRENT_SENSITIVITY_POLICY_VERSION,
    SensitivityStatus,
    requires_field_value_cleanup,
)
from metakb.storage.analyze_repository import (
    load_active_fields_for_table,
    load_active_tables_for_analysis,
)
from metakb.storage.field_values_repository import delete_field_values_for_field


@dataclass(slots=True)
class SensitivityPersistResult:
    classified: int = 0
    failed: int = 0
    generation_skipped: int = 0
    field_values_deleted: int = 0
    status_changed: int = 0
    unchanged: int = 0
    policy_reevaluated: int = 0


def _field_matches_generation(field: Any, generation: int | None) -> bool:
    if generation is None:
        return True
    return int(getattr(field, "observed_generation", 0) or 0) == int(generation)


async def persist_field_sensitivity_classification(
    db: AsyncSession,
    field: Any,
    result: FieldSensitivityClassification,
) -> SensitivityPersistResult:
    """Apply one classification result and delete cached values when required."""
    persist_result = SensitivityPersistResult()
    if result.requires_field_value_cleanup:
        persist_result.field_values_deleted = await delete_field_values_for_field(
            db,
            int(field.id),
        )
    apply_sensitivity_classification(field, result)
    persist_result.classified = 1
    if result.status_changed:
        persist_result.status_changed = 1
    else:
        persist_result.unchanged = 1
    return persist_result


async def classify_and_persist_field_sensitivity(
    db: AsyncSession,
    field: Any,
    *,
    table_context: TableContext | dict[str, Any] | None = None,
    generation: int | None = None,
) -> SensitivityPersistResult:
    """Classify one field and persist when it belongs to the active generation."""
    if not _field_matches_generation(field, generation):
        return SensitivityPersistResult(generation_skipped=1)

    classification = classify_field_sensitivity(
        field,
        table_context=table_context,
    )
    return await persist_field_sensitivity_classification(db, field, classification)


async def reevaluate_and_persist_field_enforcement(
    db: AsyncSession,
    field: Any,
) -> SensitivityPersistResult:
    """Re-apply the current enforcement policy for one field."""
    classification = reevaluate_field_enforcement_from_policy(field)
    result = await persist_field_sensitivity_classification(db, field, classification)
    result.policy_reevaluated = 1
    result.classified = 0
    return result


async def mark_sensitivity_policy_applied(
    db: AsyncSession,
    catalog: Any,
    *,
    policy_version: int = CURRENT_SENSITIVITY_POLICY_VERSION,
) -> None:
    catalog.sensitivity_policy_version = int(policy_version)
    await db.flush()


def _normalize_status(status: str | None) -> str:
    return str(status or SensitivityStatus.UNKNOWN.value).strip().lower() or SensitivityStatus.UNKNOWN.value


async def persist_field_sensitivity_failure(
    db: AsyncSession,
    field: Any,
    *,
    classifier_failed: bool = False,
) -> SensitivityPersistResult:
    """Persist a fail-closed ``failed`` status and clean up cached values when needed."""
    prior_status = _normalize_status(getattr(field, "sensitivity_status", None))
    prior_category = getattr(field, "data_sensitivity", None)
    classifier_version = int(
        getattr(field, "sensitivity_classifier_version", None)
        or DATA_SENSITIVITY_CLASSIFIER_VERSION
    )
    status = SensitivityStatus.FAILED.value
    result = FieldSensitivityClassification(
        data_sensitivity=prior_category,
        sensitivity_status=status,
        classifier_version=classifier_version,
        classifier_failed=classifier_failed,
        requires_field_value_cleanup=requires_field_value_cleanup(
            prior_status,
            status,
        ),
        status_changed=status != prior_status,
        category_changed=False,
    )
    persist_result = await persist_field_sensitivity_classification(db, field, result)
    persist_result.failed = 1
    persist_result.classified = 0
    return persist_result


async def quarantine_field_values_when_sensitivity_disabled(
    db: AsyncSession,
    *,
    database_id: int,
    schema_filter: str | None = None,
) -> int:
    """Fail closed when enforcement is disabled: demote stale ``safe`` rows and delete values."""
    deleted = 0
    tables = await load_active_tables_for_analysis(
        db,
        int(database_id),
        schema_filter=schema_filter,
    )
    for table in tables:
        fields = await load_active_fields_for_table(db, int(table.id))
        for field in fields:
            if _normalize_status(getattr(field, "sensitivity_status", None)) == SensitivityStatus.SAFE.value:
                field.sensitivity_status = SensitivityStatus.UNKNOWN.value
            deleted += await delete_field_values_for_field(db, int(field.id))
    if deleted:
        await db.flush()
    return deleted
