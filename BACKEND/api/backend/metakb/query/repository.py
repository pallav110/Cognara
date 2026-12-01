"""Generation-pinned, tenant-scoped MetaKB catalog reads."""

from __future__ import annotations

import json
from typing import Any, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from metakb.constants import MetaKBInitialSyncStatus
from metakb.field_values.eligibility import field_values_eligible
from metakb.query.types import (
    CatalogField,
    CatalogHead,
    CatalogRelationship,
    CatalogRelationshipPair,
    CatalogSafeFieldValues,
    CatalogTable,
    distill_fingerprint,
    qualify_table_name,
    table_matches_effective_scope,
)
from metakb.sensitivity.policy import allows_field_values
from metakb.storage.catalog_repository import get_catalog_by_connection
from models import (
    Connection,
    MetaKBField,
    MetaKBFieldValue,
    MetaKBRelationship,
    MetaKBRelationshipColumn,
    MetaKBTable,
)


def _bool_flag(value: Any) -> bool:
    return int(value or 0) == 1


def _nullable_bool(value: Any) -> bool | None:
    if value is None:
        return None
    return _bool_flag(value)


def _parse_values_json(raw: str | None) -> tuple[Any, ...]:
    if not raw:
        return ()
    try:
        payload = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return ()
    if not isinstance(payload, list):
        return ()
    return tuple(payload)


async def _load_catalog_head(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
) -> tuple[Any | None, Connection | None]:
    catalog = await get_catalog_by_connection(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    if catalog is None:
        return None, None

    connection_result = await db.execute(
        select(Connection).where(
            Connection.id == connection_id,
            Connection.company_code == company_code,
        )
    )
    connection = connection_result.scalar_one_or_none()
    return catalog, connection


def _catalog_is_published(catalog: Any) -> bool:
    return (
        int(getattr(catalog, "is_active", 0) or 0) == 1
        and str(getattr(catalog, "initial_sync_status", "") or "")
        == MetaKBInitialSyncStatus.COMPLETE.value
        and int(getattr(catalog, "completed_generation", 0) or 0) >= 1
    )


def _build_head(catalog: Any, connection: Connection | None) -> CatalogHead:
    return CatalogHead(
        catalog_id=int(catalog.id),
        company_code=str(catalog.company_code),
        connection_id=int(catalog.connection_id),
        connection_name=getattr(connection, "connection_name", None) if connection else None,
        warehouse_database=getattr(connection, "database", None) if connection else None,
        engine=str(catalog.engine),
        completed_generation=int(catalog.completed_generation or 0),
        visibility_fingerprint=str(catalog.visibility_fingerprint),
        database_timezone=getattr(catalog, "database_timezone", None),
    )


async def fetch_published_tables(
    db: AsyncSession,
    *,
    catalog_id: int,
    completed_generation: int,
    effective_tables: Sequence[str],
) -> list[MetaKBTable]:
    result = await db.execute(
        select(MetaKBTable)
        .where(
            MetaKBTable.database_id == catalog_id,
            MetaKBTable.active == 1,
            MetaKBTable.observed_generation == completed_generation,
        )
        .order_by(MetaKBTable.schema_name, MetaKBTable.name)
    )
    tables = list(result.scalars().all())
    return [
        table
        for table in tables
        if table_matches_effective_scope(
            table.schema_name,
            table.name,
            effective_tables,
        )
    ]


async def fetch_published_fields(
    db: AsyncSession,
    *,
    table_ids: Sequence[int],
    completed_generation: int,
) -> list[MetaKBField]:
    if not table_ids:
        return []
    result = await db.execute(
        select(MetaKBField)
        .where(
            MetaKBField.table_id.in_(list(table_ids)),
            MetaKBField.active == 1,
            MetaKBField.observed_generation == completed_generation,
        )
        .order_by(MetaKBField.database_position, MetaKBField.name)
    )
    return list(result.scalars().all())


async def fetch_field_values_map(
    db: AsyncSession,
    field_ids: Sequence[int],
) -> dict[int, MetaKBFieldValue]:
    if not field_ids:
        return {}
    result = await db.execute(
        select(MetaKBFieldValue).where(
            MetaKBFieldValue.field_id.in_(list(field_ids)),
            MetaKBFieldValue.value_type == "full",
        )
    )
    return {int(row.field_id): row for row in result.scalars().all()}


async def fetch_published_relationships(
    db: AsyncSession,
    *,
    catalog_id: int,
    completed_generation: int,
    table_ids: set[int],
    table_by_id: dict[int, MetaKBTable],
    field_by_id: dict[int, MetaKBField],
) -> list[CatalogRelationship]:
    if not table_ids:
        return []

    result = await db.execute(
        select(MetaKBRelationship)
        .where(
            MetaKBRelationship.database_id == catalog_id,
            MetaKBRelationship.active == 1,
            MetaKBRelationship.observed_generation == completed_generation,
            MetaKBRelationship.source_table_id.in_(list(table_ids)),
            MetaKBRelationship.target_table_id.in_(list(table_ids)),
        )
        .order_by(MetaKBRelationship.constraint_name)
    )
    relationships = list(result.scalars().all())
    if not relationships:
        return []

    relationship_ids = [int(relationship.id) for relationship in relationships]
    columns_result = await db.execute(
        select(MetaKBRelationshipColumn)
        .where(MetaKBRelationshipColumn.relationship_id.in_(relationship_ids))
        .order_by(
            MetaKBRelationshipColumn.relationship_id,
            MetaKBRelationshipColumn.ordinal_position,
        )
    )
    columns_by_relationship: dict[int, list[MetaKBRelationshipColumn]] = {}
    for column in columns_result.scalars().all():
        columns_by_relationship.setdefault(int(column.relationship_id), []).append(column)

    assembled: list[CatalogRelationship] = []
    for relationship in relationships:
        source_table = table_by_id.get(int(relationship.source_table_id))
        target_table = table_by_id.get(int(relationship.target_table_id))
        if source_table is None or target_table is None:
            continue

        pairs: list[CatalogRelationshipPair] = []
        for column in columns_by_relationship.get(int(relationship.id), []):
            source_field = field_by_id.get(int(column.source_field_id))
            target_field = field_by_id.get(int(column.target_field_id))
            if source_field is None or target_field is None:
                continue
            pairs.append(
                CatalogRelationshipPair(
                    source_field=str(source_field.name),
                    target_field=str(target_field.name),
                    ordinal_position=int(column.ordinal_position),
                )
            )
        if not pairs:
            continue

        assembled.append(
            CatalogRelationship(
                relationship_id=int(relationship.id),
                constraint_name=str(relationship.constraint_name),
                source_table=qualify_table_name(source_table.schema_name, source_table.name),
                target_table=qualify_table_name(target_table.schema_name, target_table.name),
                pairs=tuple(pairs),
            )
        )
    return assembled


def _build_fk_targets_by_field_id(
    relationships: list[CatalogRelationship],
    table_by_id: dict[int, MetaKBTable],
    field_by_id: dict[int, MetaKBField],
) -> dict[int, tuple[str, str]]:
    """Map source field IDs to FK target table/field using ordinal-0 pairs."""
    table_qualified = {
        table_id: qualify_table_name(table.schema_name, table.name)
        for table_id, table in table_by_id.items()
    }
    field_name_by_id = {field_id: str(field.name) for field_id, field in field_by_id.items()}

    targets: dict[int, tuple[str, str]] = {}
    for relationship in relationships:
        if not relationship.pairs:
            continue
        first_pair = relationship.pairs[0]
        for field_id, field_name in field_name_by_id.items():
            if field_name != first_pair.source_field:
                continue
            field = field_by_id[field_id]
            source_table = table_by_id.get(int(field.table_id))
            if source_table is None:
                continue
            source_qualified = table_qualified.get(int(source_table.id))
            if source_qualified != relationship.source_table:
                continue
            targets[field_id] = (relationship.target_table, first_pair.target_field)
    return targets


def _resolve_safe_values(
    field: MetaKBField,
    table: MetaKBTable,
    field_value: MetaKBFieldValue | None,
    *,
    include_field_values: bool,
    connection_active: bool,
    counters: dict[str, int],
) -> CatalogSafeFieldValues | None:
    if not include_field_values:
        return None

    sensitivity_status = str(getattr(field, "sensitivity_status", "unknown") or "unknown")
    if sensitivity_status == "restricted":
        counters["omitted_restricted_values"] += 1
        return None
    if sensitivity_status in {"unknown", "failed"}:
        counters["omitted_unknown_values"] += 1
        return None
    if not allows_field_values(sensitivity_status):
        counters["omitted_unknown_values"] += 1
        return None
    if not field_values_eligible(field, table=table, connection_active=connection_active):
        counters["omitted_ineligible_values"] += 1
        return None
    if field_value is None:
        return None

    values = _parse_values_json(getattr(field_value, "values_json", None))
    if not values:
        return None
    return CatalogSafeFieldValues(
        values=values,
        has_more=_bool_flag(getattr(field_value, "has_more_values", 0)),
    )


def _build_catalog_field(
    field: MetaKBField,
    table: MetaKBTable,
    field_value: MetaKBFieldValue | None,
    *,
    include_field_values: bool,
    include_fingerprints: bool,
    connection_active: bool,
    fk_targets: dict[int, tuple[str, str]],
    counters: dict[str, int],
) -> CatalogField:
    fingerprint = distill_fingerprint(getattr(field, "fingerprint_json", None)) if include_fingerprints else None
    fk_target = fk_targets.get(int(field.id))
    return CatalogField(
        field_id=int(field.id),
        name=str(field.name),
        display_name=getattr(field, "display_name", None),
        description=getattr(field, "description", None) or getattr(field, "database_description", None),
        database_type=getattr(field, "database_type", None),
        base_type=str(field.base_type),
        effective_type=getattr(field, "effective_type", None),
        semantic_type=getattr(field, "semantic_type", None),
        database_is_pk=_bool_flag(getattr(field, "database_is_pk", 0)),
        database_is_nullable=_nullable_bool(getattr(field, "database_is_nullable", None)),
        has_field_values=str(getattr(field, "has_field_values", "none") or "none"),
        sensitivity_status=str(getattr(field, "sensitivity_status", "unknown") or "unknown"),
        data_sensitivity=getattr(field, "data_sensitivity", None),
        preview_display=_bool_flag(getattr(field, "preview_display", 1)),
        fingerprint=fingerprint,
        safe_values=_resolve_safe_values(
            field,
            table,
            field_value,
            include_field_values=include_field_values,
            connection_active=connection_active,
            counters=counters,
        ),
        fk_target_table=fk_target[0] if fk_target else None,
        fk_target_field=fk_target[1] if fk_target else None,
    )


async def load_published_catalog(
    db: AsyncSession,
    *,
    company_code: str,
    connection_id: int,
    effective_tables: Sequence[str],
    include_field_values: bool,
    include_fingerprints: bool,
) -> tuple[CatalogHead, tuple[CatalogTable, ...], tuple[CatalogRelationship, ...], dict[str, int]] | None:
    """Load generation-pinned catalog tables, fields, relationships, and safe values."""
    catalog, connection = await _load_catalog_head(
        db,
        company_code=company_code,
        connection_id=connection_id,
    )
    if catalog is None or not _catalog_is_published(catalog):
        return None

    completed_generation = int(catalog.completed_generation or 0)
    head = _build_head(catalog, connection)
    tables = await fetch_published_tables(
        db,
        catalog_id=int(catalog.id),
        completed_generation=completed_generation,
        effective_tables=effective_tables,
    )
    table_by_id = {int(table.id): table for table in tables}
    table_ids = [int(table.id) for table in tables]

    fields = await fetch_published_fields(
        db,
        table_ids=table_ids,
        completed_generation=completed_generation,
    )
    field_by_id = {int(field.id): field for field in fields}
    field_values_map = await fetch_field_values_map(db, [int(field.id) for field in fields])

    relationships = await fetch_published_relationships(
        db,
        catalog_id=int(catalog.id),
        completed_generation=completed_generation,
        table_ids=set(table_ids),
        table_by_id=table_by_id,
        field_by_id=field_by_id,
    )
    fk_targets = _build_fk_targets_by_field_id(
        relationships,
        table_by_id,
        field_by_id,
    )

    counters = {
        "omitted_restricted_values": 0,
        "omitted_unknown_values": 0,
        "omitted_ineligible_values": 0,
    }
    connection_active = connection is not None and int(getattr(connection, "is_deleted", 0) or 0) == 0

    fields_by_table_id: dict[int, list[MetaKBField]] = {}
    for field in fields:
        fields_by_table_id.setdefault(int(field.table_id), []).append(field)

    assembled_tables: list[CatalogTable] = []
    for table in tables:
        catalog_fields = [
            _build_catalog_field(
                field_row,
                table,
                field_values_map.get(int(field_row.id)),
                include_field_values=include_field_values,
                include_fingerprints=include_fingerprints,
                connection_active=connection_active,
                fk_targets=fk_targets,
                counters=counters,
            )
            for field_row in fields_by_table_id.get(int(table.id), [])
        ]
        assembled_tables.append(
            CatalogTable(
                table_id=int(table.id),
                schema_name=str(table.schema_name or ""),
                name=str(table.name),
                qualified_name=qualify_table_name(table.schema_name, table.name),
                display_name=getattr(table, "display_name", None),
                description=getattr(table, "description", None)
                or getattr(table, "database_description", None),
                entity_type=getattr(table, "entity_type", None),
                fields=tuple(catalog_fields),
            )
        )

    return head, tuple(assembled_tables), tuple(relationships), counters
