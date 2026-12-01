"""Generation-based catalog reconciliation for metadata sync."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import logging

from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from metakb.constants import FIELD_METADATA_BATCH_SIZE, FIELD_NAME_MAX_LENGTH
from metakb.drivers.base import ObservedField, ObservedForeignKey, ObservedTable
from metakb.drivers.identifiers import normalize_table_identity
from metakb.drivers.type_mapping import base_types_compatible, resolve_effective_type
from metakb.humanization import name_to_human_readable_name
from metakb.storage.catalog_mutations import flush_catalog_mutation
from metakb.storage.field_values_repository import delete_field_values_for_field
from metakb.sync.counters import MetadataSyncCounters
from models import (
    MetaKBField,
    MetaKBFieldValue,
    MetaKBRelationship,
    MetaKBRelationshipColumn,
    MetaKBTable,
)

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _apply_display_name(entity: MetaKBField | MetaKBTable, raw_name: str) -> None:
    if entity.display_name is None:
        entity.display_name = name_to_human_readable_name(raw_name)


async def allocate_sync_generation(
    db: AsyncSession,
    catalog: Any,
) -> int:
    def _apply() -> int:
        generation = int(getattr(catalog, "current_generation", 0) or 0) + 1
        catalog.current_generation = generation
        if int(getattr(catalog, "completed_generation", 0) or 0) < 1:
            catalog.initial_sync_status = "running"
        return generation

    return await flush_catalog_mutation(db, catalog, apply=_apply)


async def mark_metadata_sync_complete(
    db: AsyncSession,
    catalog: Any,
    *,
    generation: int,
    synced_at: datetime,
    publish_generation: bool = True,
) -> None:
    def _apply() -> None:
        catalog.last_metadata_sync_at = synced_at
        if publish_generation:
            catalog.completed_generation = generation
            catalog.initial_sync_status = "complete"

    await flush_catalog_mutation(db, catalog, apply=_apply)


async def mark_catalog_generation_published(
    db: AsyncSession,
    catalog: Any,
    *,
    generation: int,
) -> None:
    """Publish a generation after all required phases for the requested mode finish."""

    def _apply() -> None:
        catalog.completed_generation = generation
        catalog.initial_sync_status = "complete"

    await flush_catalog_mutation(db, catalog, apply=_apply)


async def mark_metadata_sync_aborted(db: AsyncSession, catalog: Any) -> None:
    def _apply() -> None:
        catalog.initial_sync_status = "aborted"

    await flush_catalog_mutation(db, catalog, apply=_apply)


async def mark_analyze_sync_complete(
    db: AsyncSession,
    catalog: Any,
    *,
    generation: int,
    synced_at: datetime,
) -> bool:
    """Stamp analyze completion only when metadata for this generation is published."""
    if int(getattr(catalog, "completed_generation", 0) or 0) != int(generation):
        return False
    catalog.last_analyze_at = synced_at
    return True


async def mark_field_values_sync_complete(
    db: AsyncSession,
    catalog: Any,
    *,
    generation: int,
    synced_at: datetime,
) -> bool:
    """Stamp FieldValues completion only when the generation is published."""
    if int(getattr(catalog, "completed_generation", 0) or 0) != int(generation):
        return False

    def _apply() -> bool:
        catalog.last_field_values_sync_at = synced_at
        return True

    await flush_catalog_mutation(db, catalog, apply=_apply)
    return True


async def update_database_metadata(
    db: AsyncSession,
    catalog: Any,
    *,
    version_info: Any,
    timezone: str | None,
    mark_running: bool = False,
) -> None:
    def _apply() -> None:
        if mark_running:
            catalog.initial_sync_status = "running"
        catalog.database_version_json = json.dumps(
            {
                "version": version_info.version,
                "raw": version_info.raw,
            },
            sort_keys=True,
            default=str,
        )
        catalog.database_timezone = timezone

    await flush_catalog_mutation(db, catalog, apply=_apply)


async def load_table_map(
    db: AsyncSession,
    database_id: int,
) -> dict[tuple[str, str], MetaKBTable]:
    result = await db.execute(
        select(MetaKBTable).where(MetaKBTable.database_id == database_id)
    )
    rows = list(result.scalars().all())
    table_map: dict[tuple[str, str], MetaKBTable] = {}
    for row in rows:
        key = normalize_table_identity(row.schema_name, row.name)
        table_map[key] = row
    return table_map


async def reconcile_observed_tables(
    db: AsyncSession,
    *,
    database_id: int,
    generation: int,
    observed_tables: list[ObservedTable],
    table_map: dict[tuple[str, str], MetaKBTable],
    counters: MetadataSyncCounters,
) -> dict[tuple[str, str], MetaKBTable]:
    for position, observed in enumerate(observed_tables):
        counters.tables_observed += 1
        key = normalize_table_identity(observed.schema_name, observed.name)
        existing = table_map.get(key)
        if existing is None:
            row = MetaKBTable(
                database_id=database_id,
                schema_name=key[0],
                name=key[1],
                display_name=name_to_human_readable_name(key[1]),
                entity_type=observed.entity_type,
                database_description=observed.database_description,
                database_position=observed.database_position or position,
                active=1,
                observed_generation=generation,
                deactivated_at=None,
            )
            db.add(row)
            await db.flush()
            table_map[key] = row
            counters.tables_created += 1
            continue

        was_inactive = int(existing.active or 0) != 1
        existing.entity_type = observed.entity_type
        existing.database_description = observed.database_description
        existing.database_position = observed.database_position or position
        existing.active = 1
        existing.observed_generation = generation
        existing.deactivated_at = None
        _apply_display_name(existing, key[1])
        if was_inactive:
            counters.tables_reactivated += 1
    return table_map


async def deactivate_unobserved_tables(
    db: AsyncSession,
    *,
    database_id: int,
    generation: int,
    counters: MetadataSyncCounters,
) -> None:
    now = _utcnow()
    result = await db.execute(
        select(MetaKBTable).where(
            MetaKBTable.database_id == database_id,
            MetaKBTable.active == 1,
            MetaKBTable.observed_generation < generation,
        )
    )
    tables = list(result.scalars().all())
    for table in tables:
        table.active = 0
        table.deactivated_at = now
        counters.tables_deactivated += 1
        await deactivate_fields_for_table(
            db,
            table_id=int(table.id),
            generation=generation,
            counters=counters,
            only_unobserved=True,
        )


async def load_field_map(db: AsyncSession, table_id: int) -> dict[str, MetaKBField]:
    result = await db.execute(select(MetaKBField).where(MetaKBField.table_id == table_id))
    rows = list(result.scalars().all())
    return {str(row.name): row for row in rows}


def _observed_field_insert_row(
    table_id: int,
    generation: int,
    observed: ObservedField,
) -> dict[str, Any]:
    field_name = str(observed.name)
    database_position = int(observed.database_position or 0)
    return {
        "table_id": int(table_id),
        "name": field_name,
        "display_name": name_to_human_readable_name(field_name),
        "database_type": observed.database_type,
        "base_type": observed.base_type,
        "effective_type": resolve_effective_type(observed.base_type),
        "database_description": observed.database_description,
        "position": database_position,
        "database_position": database_position,
        "database_default": observed.database_default,
        "database_is_pk": 1 if observed.database_is_pk else 0,
        "database_is_nullable": (
            1 if observed.database_is_nullable else 0
            if observed.database_is_nullable is not None
            else None
        ),
        "database_is_generated": (
            1 if observed.database_is_generated else 0
            if observed.database_is_generated is not None
            else None
        ),
        "database_required": 1 if observed.database_required else 0,
        "active": 1,
        "observed_generation": generation,
        "deactivated_at": None,
    }


async def _bulk_insert_observed_fields(
    db: AsyncSession,
    *,
    table_id: int,
    generation: int,
    observed_fields: list[ObservedField],
    field_map: dict[str, MetaKBField],
    counters: MetadataSyncCounters,
) -> None:
    if not observed_fields:
        return

    for start in range(0, len(observed_fields), FIELD_METADATA_BATCH_SIZE):
        chunk = observed_fields[start : start + FIELD_METADATA_BATCH_SIZE]
        rows = [
            _observed_field_insert_row(table_id, generation, observed)
            for observed in chunk
        ]
        inserted_names = [str(observed.name) for observed in chunk]
        await db.execute(insert(MetaKBField).values(rows))
        reload = await db.execute(
            select(MetaKBField).where(
                MetaKBField.table_id == int(table_id),
                MetaKBField.name.in_(inserted_names),
            )
        )
        for field in reload.scalars():
            field_map[str(field.name)] = field
            counters.fields_created += 1


async def _update_observed_field(
    db: AsyncSession,
    *,
    existing: MetaKBField,
    observed: ObservedField,
    generation: int,
    counters: MetadataSyncCounters,
) -> None:
    field_name = str(observed.name)
    was_inactive = int(existing.active or 0) != 1
    type_changed = not base_types_compatible(existing.base_type, observed.base_type)
    if type_changed:
        existing.coercion_strategy = None
    existing.database_type = observed.database_type
    existing.base_type = observed.base_type
    existing.database_description = observed.database_description
    existing.database_position = observed.database_position
    existing.database_default = observed.database_default
    existing.database_is_pk = 1 if observed.database_is_pk else 0
    existing.database_is_nullable = (
        1 if observed.database_is_nullable else 0
        if observed.database_is_nullable is not None
        else None
    )
    existing.database_is_generated = (
        1 if observed.database_is_generated else 0
        if observed.database_is_generated is not None
        else None
    )
    existing.database_required = 1 if observed.database_required else 0
    existing.active = 1
    existing.observed_generation = generation
    existing.deactivated_at = None
    _apply_display_name(existing, field_name)
    if was_inactive:
        counters.fields_reactivated += 1
    if type_changed:
        counters.fields_type_changed += 1
        await invalidate_field_derived_metadata(db, existing)
    existing.effective_type = resolve_effective_type(
        observed.base_type,
        coercion_strategy=existing.coercion_strategy,
        existing_effective_type=existing.effective_type,
        type_changed=type_changed,
    )


async def reconcile_observed_fields(
    db: AsyncSession,
    *,
    table_id: int,
    generation: int,
    observed_fields: list[ObservedField],
    field_map: dict[str, MetaKBField],
    counters: MetadataSyncCounters,
) -> None:
    to_create: list[ObservedField] = []
    for observed in observed_fields:
        counters.fields_observed += 1
        field_name = str(observed.name)
        if len(field_name) > FIELD_NAME_MAX_LENGTH:
            logger.warning(
                "Skipping MetaKB field with overlong name table_id=%s name_len=%s",
                table_id,
                len(field_name),
            )
            continue

        existing = field_map.get(field_name)
        if existing is None:
            to_create.append(observed)
            continue

        await _update_observed_field(
            db,
            existing=existing,
            observed=observed,
            generation=generation,
            counters=counters,
        )

    await _bulk_insert_observed_fields(
        db,
        table_id=int(table_id),
        generation=generation,
        observed_fields=to_create,
        field_map=field_map,
        counters=counters,
    )


async def invalidate_field_derived_metadata(
    db: AsyncSession,
    field: MetaKBField,
) -> None:
    field.fingerprint_json = None
    field.fingerprint_version = 0
    field.fingerprint_status = None
    field.last_analyzed_at = None
    if str(field.semantic_type_source or "database") == "classifier":
        field.semantic_type = None
        field.semantic_type_source = "database"
    field.data_sensitivity = None
    field.sensitivity_status = "unknown"
    field.sensitivity_classifier_version = None
    await delete_field_values_for_field(db, int(field.id))


async def deactivate_fields_for_table(
    db: AsyncSession,
    *,
    table_id: int,
    generation: int,
    counters: MetadataSyncCounters,
    only_unobserved: bool,
) -> None:
    now = _utcnow()
    query = select(MetaKBField).where(
        MetaKBField.table_id == table_id,
        MetaKBField.active == 1,
    )
    if only_unobserved:
        query = query.where(MetaKBField.observed_generation < generation)
    result = await db.execute(query)
    for field in result.scalars().all():
        field.active = 0
        field.deactivated_at = now
        counters.fields_deactivated += 1
        await db.execute(
            delete(MetaKBFieldValue).where(MetaKBFieldValue.field_id == int(field.id))
        )


async def deactivate_unobserved_fields_for_table(
    db: AsyncSession,
    *,
    table_id: int,
    generation: int,
    counters: MetadataSyncCounters,
) -> None:
    await deactivate_fields_for_table(
        db,
        table_id=table_id,
        generation=generation,
        counters=counters,
        only_unobserved=True,
    )


async def load_relationship_map(
    db: AsyncSession,
    database_id: int,
) -> dict[tuple[str, int, int], MetaKBRelationship]:
    result = await db.execute(
        select(MetaKBRelationship).where(MetaKBRelationship.database_id == database_id)
    )
    rows = list(result.scalars().all())
    rel_map: dict[tuple[str, int, int], MetaKBRelationship] = {}
    for row in rows:
        key = (
            str(row.constraint_name),
            int(row.source_table_id),
            int(row.target_table_id),
        )
        rel_map[key] = row
    return rel_map


async def reconcile_observed_foreign_keys(
    db: AsyncSession,
    *,
    database_id: int,
    generation: int,
    observed_fks: list[ObservedForeignKey],
    table_map: dict[tuple[str, str], MetaKBTable],
    relationship_map: dict[tuple[str, int, int], MetaKBRelationship],
    counters: MetadataSyncCounters,
) -> dict[tuple[str, int, int], MetaKBRelationship]:
    for observed in observed_fks:
        counters.relationships_observed += 1
        source_key = normalize_table_identity(observed.source_schema, observed.source_table)
        target_key = normalize_table_identity(observed.target_schema, observed.target_table)
        source_table = table_map.get(source_key)
        target_table = table_map.get(target_key)
        if source_table is None or target_table is None:
            continue

        rel_key = (
            observed.constraint_name,
            int(source_table.id),
            int(target_table.id),
        )
        existing = relationship_map.get(rel_key)
        if existing is None:
            relationship = MetaKBRelationship(
                database_id=database_id,
                constraint_name=observed.constraint_name,
                source_table_id=int(source_table.id),
                target_table_id=int(target_table.id),
                active=1,
                observed_generation=generation,
            )
            db.add(relationship)
            await db.flush()
            relationship_map[rel_key] = relationship
            counters.relationships_created += 1
            await _replace_relationship_columns(
                db,
                relationship=relationship,
                observed=observed,
                table_map=table_map,
            )
            continue

        was_inactive = int(existing.active or 0) != 1
        existing.active = 1
        existing.observed_generation = generation
        if was_inactive:
            counters.relationships_reactivated += 1
        await _replace_relationship_columns(
            db,
            relationship=existing,
            observed=observed,
            table_map=table_map,
        )

    return relationship_map


async def _replace_relationship_columns(
    db: AsyncSession,
    *,
    relationship: MetaKBRelationship,
    observed: ObservedForeignKey,
    table_map: dict[tuple[str, str], MetaKBTable],
) -> None:
    await db.execute(
        delete(MetaKBRelationshipColumn).where(
            MetaKBRelationshipColumn.relationship_id == int(relationship.id)
        )
    )
    source_table = table_map[
        normalize_table_identity(observed.source_schema, observed.source_table)
    ]
    target_table = table_map[
        normalize_table_identity(observed.target_schema, observed.target_table)
    ]
    source_fields = await load_field_map(db, int(source_table.id))
    target_fields = await load_field_map(db, int(target_table.id))

    for index, column in enumerate(observed.columns):
        source_field = source_fields.get(column.source_column)
        target_field = target_fields.get(column.target_column)
        if source_field is None or target_field is None:
            continue
        db.add(
            MetaKBRelationshipColumn(
                relationship_id=int(relationship.id),
                source_field_id=int(source_field.id),
                target_field_id=int(target_field.id),
                ordinal_position=index,
            )
        )


async def deactivate_unobserved_relationships(
    db: AsyncSession,
    *,
    database_id: int,
    generation: int,
    counters: MetadataSyncCounters,
) -> None:
    result = await db.execute(
        select(MetaKBRelationship).where(
            MetaKBRelationship.database_id == database_id,
            MetaKBRelationship.active == 1,
            MetaKBRelationship.observed_generation < generation,
        )
    )
    for relationship in result.scalars().all():
        relationship.active = 0
        counters.relationships_deactivated += 1
        await db.execute(
            delete(MetaKBRelationshipColumn).where(
                MetaKBRelationshipColumn.relationship_id == int(relationship.id)
            )
        )


async def resolve_table_identities(
    table_map: dict[tuple[str, str], MetaKBTable],
) -> list[tuple[str, str]]:
    identities = [
        normalize_table_identity(table.schema_name, table.name)
        for table in table_map.values()
        if int(table.active or 0) == 1
    ]
    return sorted(set(identities))
