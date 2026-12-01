"""Read/write repository helpers for analyze phase."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from metakb.analyze.classifiers.state import ClassifierOutcome
from metakb.analyze.fingerprint import fingerprint_to_json, fingerprint_type_key
from metakb.analyze.persist_result import FieldAnalysisPersistResult
from metakb.constants import LATEST_FINGERPRINT_VERSION
from metakb.drivers.identifiers import normalize_schema_name
from models import MetaKBField, MetaKBTable


async def load_active_tables_for_analysis(
    db: AsyncSession,
    database_id: int,
    *,
    schema_filter: str | None = None,
) -> list[MetaKBTable]:
    conditions = [
        MetaKBTable.database_id == database_id,
        MetaKBTable.active == 1,
    ]
    bound_schema = normalize_schema_name(schema_filter) or None
    if bound_schema:
        conditions.append(MetaKBTable.schema_name == bound_schema)

    result = await db.execute(
        select(MetaKBTable)
        .where(*conditions)
        .order_by(MetaKBTable.schema_name, MetaKBTable.name)
    )
    return list(result.scalars().all())


async def load_active_fields_for_table(
    db: AsyncSession,
    table_id: int,
) -> list[MetaKBField]:
    result = await db.execute(
        select(MetaKBField)
        .where(
            MetaKBField.table_id == table_id,
            MetaKBField.active == 1,
        )
        .order_by(MetaKBField.database_position, MetaKBField.name)
    )
    return list(result.scalars().all())


async def _load_fields_by_ids(
    db: AsyncSession,
    field_ids: list[int],
) -> dict[int, MetaKBField]:
    if not field_ids:
        return {}
    result = await db.execute(
        select(MetaKBField).where(MetaKBField.id.in_(field_ids))
    )
    return {int(field.id): field for field in result.scalars().all()}


def _field_matches_generation(field: MetaKBField, generation: int | None) -> bool:
    if generation is None:
        return True
    return int(getattr(field, "observed_generation", 0) or 0) == int(generation)


def _apply_classifier_outcome(
    field: MetaKBField,
    outcome: ClassifierOutcome | None,
) -> tuple[bool, bool, bool]:
    """Apply classifier outcome. Returns (changed, semantic_type_set, preview_disabled)."""
    if outcome is None:
        return False, False, False
    changed = False
    semantic_type_set = False
    preview_disabled = False
    if outcome.semantic_type is not None:
        if str(field.semantic_type_source or "database") != "user":
            field.semantic_type = outcome.semantic_type
            field.semantic_type_source = "classifier"
            changed = True
            semantic_type_set = True
    if outcome.preview_display is not None:
        field.preview_display = int(outcome.preview_display)
        changed = True
        if int(outcome.preview_display) == 0:
            preview_disabled = True
    if outcome.has_field_values is not None:
        next_mode = str(outcome.has_field_values).strip().lower()
        current_mode = str(getattr(field, "has_field_values", "none") or "none").strip().lower()
        if next_mode and next_mode != current_mode:
            field.has_field_values = next_mode
            changed = True
    return changed, semantic_type_set, preview_disabled


async def persist_field_fingerprints(
    db: AsyncSession,
    *,
    fingerprints: dict[int, dict[str, Any] | None],
    classifications: dict[int, ClassifierOutcome] | None = None,
    synced_at: datetime,
    generation: int | None = None,
) -> FieldAnalysisPersistResult:
    """Batch-persist fingerprints and classifier outcomes for one field batch."""
    if not fingerprints:
        return FieldAnalysisPersistResult()

    classification_map = classifications or {}
    fields_by_id = await _load_fields_by_ids(db, list(fingerprints.keys()))
    result = FieldAnalysisPersistResult()

    for field_id, fingerprint in fingerprints.items():
        field = fields_by_id.get(int(field_id))
        if field is None:
            result.failed += 1
            continue

        if not _field_matches_generation(field, generation):
            result.generation_skipped += 1
            continue

        if fingerprint is None:
            if fingerprint_type_key(field) is None:
                continue
            field.fingerprint_status = "failed"
            field.last_analyzed_at = synced_at
            if not field.fingerprint_json:
                field.fingerprint_version = LATEST_FINGERPRINT_VERSION
            result.failed += 1
            continue

        field.fingerprint_json = fingerprint_to_json(fingerprint)
        field.fingerprint_version = LATEST_FINGERPRINT_VERSION
        field.fingerprint_status = "complete"
        field.last_analyzed_at = synced_at
        result.succeeded += 1

        changed, semantic_type_set, preview_disabled = _apply_classifier_outcome(
            field,
            classification_map.get(int(field_id)),
        )
        if changed:
            result.classified += 1
        if semantic_type_set:
            result.classifier_semantic_type += 1
        if preview_disabled:
            result.classifier_preview_disabled += 1
            from metakb.storage.field_values_repository import quarantine_ineligible_field_values

            await quarantine_ineligible_field_values(db, field)

    await db.flush()
    return result
