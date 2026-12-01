"""Immutable DTOs for published MetaKB catalog reads."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence


def qualify_table_name(schema_name: str | None, table_name: str) -> str:
    """Return schema-qualified table name, or bare name when schema is empty."""
    schema = str(schema_name or "").strip()
    name = str(table_name or "").strip()
    if schema:
        return f"{schema}.{name}"
    return name


def bare_table_name(qualified_or_bare: str) -> str:
    """Return the table segment from a qualified or bare identifier."""
    text = str(qualified_or_bare or "").strip()
    if not text:
        return text
    if "." in text:
        return text.rsplit(".", 1)[-1].strip()
    return text


def table_matches_effective_scope(
    schema_name: str | None,
    table_name: str,
    effective_tables: Sequence[str],
) -> bool:
    """Return True when a catalog table is within the caller's effective scope."""
    if not effective_tables:
        return True

    qualified = qualify_table_name(schema_name, table_name).lower()
    bare = str(table_name or "").strip().lower()
    scope_keys = {str(name).strip().lower() for name in effective_tables if str(name).strip()}
    if qualified in scope_keys or bare in scope_keys:
        return True
    for scope in scope_keys:
        if "." in scope:
            continue
        if qualified.endswith(f".{scope}") or bare == scope:
            return True
    return False


@dataclass(frozen=True, slots=True)
class CatalogFieldFingerprint:
    distinct_count: int | None = None
    nil_percent: float | None = None
    average_length: float | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.distinct_count is not None:
            payload["distinct_count"] = self.distinct_count
        if self.nil_percent is not None:
            payload["nil_percent"] = self.nil_percent
        if self.average_length is not None:
            payload["average_length"] = self.average_length
        return payload


@dataclass(frozen=True, slots=True)
class CatalogSafeFieldValues:
    values: tuple[Any, ...]
    has_more: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "values": list(self.values),
            "has_more": self.has_more,
        }


@dataclass(frozen=True, slots=True)
class CatalogField:
    field_id: int
    name: str
    display_name: str | None
    description: str | None
    database_type: str | None
    base_type: str
    effective_type: str | None
    semantic_type: str | None
    database_is_pk: bool
    database_is_nullable: bool | None
    has_field_values: str
    sensitivity_status: str
    data_sensitivity: str | None
    preview_display: bool
    fingerprint: CatalogFieldFingerprint | None = None
    safe_values: CatalogSafeFieldValues | None = None
    fk_target_table: str | None = None
    fk_target_field: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "field_id": self.field_id,
            "name": self.name,
            "display_name": self.display_name,
            "description": self.description,
            "database_type": self.database_type,
            "base_type": self.base_type,
            "effective_type": self.effective_type,
            "semantic_type": self.semantic_type,
            "database_is_pk": self.database_is_pk,
            "database_is_nullable": self.database_is_nullable,
            "has_field_values": self.has_field_values,
            "sensitivity_status": self.sensitivity_status,
            "data_sensitivity": self.data_sensitivity,
            "preview_display": self.preview_display,
        }
        if self.fingerprint is not None:
            payload["fingerprint"] = self.fingerprint.to_dict()
        if self.safe_values is not None:
            payload["safe_values"] = self.safe_values.to_dict()
        if self.fk_target_table is not None:
            payload["fk_target_table"] = self.fk_target_table
        if self.fk_target_field is not None:
            payload["fk_target_field"] = self.fk_target_field
        return payload


@dataclass(frozen=True, slots=True)
class CatalogRelationshipPair:
    source_field: str
    target_field: str
    ordinal_position: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_field": self.source_field,
            "target_field": self.target_field,
            "ordinal_position": self.ordinal_position,
        }


@dataclass(frozen=True, slots=True)
class CatalogRelationship:
    relationship_id: int
    constraint_name: str
    source_table: str
    target_table: str
    pairs: tuple[CatalogRelationshipPair, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "relationship_id": self.relationship_id,
            "constraint_name": self.constraint_name,
            "source_table": self.source_table,
            "target_table": self.target_table,
            "pairs": [pair.to_dict() for pair in self.pairs],
        }


@dataclass(frozen=True, slots=True)
class CatalogTable:
    table_id: int
    schema_name: str
    name: str
    qualified_name: str
    display_name: str | None
    description: str | None
    entity_type: str | None
    fields: tuple[CatalogField, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "table_id": self.table_id,
            "schema_name": self.schema_name,
            "name": self.name,
            "qualified_name": self.qualified_name,
            "display_name": self.display_name,
            "description": self.description,
            "entity_type": self.entity_type,
            "fields": [field_row.to_dict() for field_row in self.fields],
        }


@dataclass(frozen=True, slots=True)
class CatalogHead:
    catalog_id: int
    company_code: str
    connection_id: int
    connection_name: str | None
    warehouse_database: str | None
    engine: str
    completed_generation: int
    visibility_fingerprint: str
    database_timezone: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "catalog_id": self.catalog_id,
            "company_code": self.company_code,
            "connection_id": self.connection_id,
            "connection_name": self.connection_name,
            "warehouse_database": self.warehouse_database,
            "engine": self.engine,
            "completed_generation": self.completed_generation,
            "visibility_fingerprint": self.visibility_fingerprint,
            "database_timezone": self.database_timezone,
        }


@dataclass(frozen=True, slots=True)
class CatalogReadiness:
    company_code: str
    connection_id: int
    catalog_id: int | None
    catalog_active: bool
    initial_sync_status: str | None
    current_generation: int
    completed_generation: int
    metadata_ready: bool
    analysis_ready: bool
    sensitivity_ready: bool
    field_values_ready: bool
    blocking_reasons: tuple[str, ...] = field(default_factory=tuple)

    @property
    def consumable(self) -> bool:
        return self.metadata_ready

    def to_dict(self) -> dict[str, Any]:
        return {
            "company_code": self.company_code,
            "connection_id": self.connection_id,
            "catalog_id": self.catalog_id,
            "catalog_active": self.catalog_active,
            "initial_sync_status": self.initial_sync_status,
            "current_generation": self.current_generation,
            "completed_generation": self.completed_generation,
            "metadata_ready": self.metadata_ready,
            "analysis_ready": self.analysis_ready,
            "sensitivity_ready": self.sensitivity_ready,
            "field_values_ready": self.field_values_ready,
            "blocking_reasons": list(self.blocking_reasons),
        }


@dataclass(frozen=True, slots=True)
class CatalogOmission:
    reason: str
    count: int

    def to_dict(self) -> dict[str, Any]:
        return {"reason": self.reason, "count": self.count}


@dataclass(frozen=True, slots=True)
class PublishedCatalogSnapshot:
    readiness: CatalogReadiness
    head: CatalogHead
    effective_tables: tuple[str, ...]
    tables: tuple[CatalogTable, ...]
    relationships: tuple[CatalogRelationship, ...]
    snapshot_fingerprint: str
    scope_fingerprint: str
    omissions: tuple[CatalogOmission, ...] = field(default_factory=tuple)

    def table_by_qualified_name(self, name: str) -> CatalogTable | None:
        key = str(name or "").strip().lower()
        for table in self.tables:
            if table.qualified_name.lower() == key or table.name.lower() == key:
                return table
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "readiness": self.readiness.to_dict(),
            "head": self.head.to_dict(),
            "effective_tables": list(self.effective_tables),
            "tables": [table.to_dict() for table in self.tables],
            "relationships": [relationship.to_dict() for relationship in self.relationships],
            "snapshot_fingerprint": self.snapshot_fingerprint,
            "scope_fingerprint": self.scope_fingerprint,
            "omissions": [item.to_dict() for item in self.omissions],
        }


def distill_fingerprint(fingerprint_json: str | None) -> CatalogFieldFingerprint | None:
    """Convert stored fingerprint JSON into a compact consumer view."""
    if not fingerprint_json:
        return None
    try:
        payload = json.loads(fingerprint_json)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, Mapping):
        return None

    global_block = payload.get("global") if isinstance(payload.get("global"), Mapping) else {}
    distinct_raw = global_block.get("distinct-count")
    nil_raw = global_block.get("nil%")
    distinct_count = int(distinct_raw) if distinct_raw is not None else None
    nil_percent = float(nil_raw) if nil_raw is not None else None

    average_length = None
    type_block = payload.get("type")
    if isinstance(type_block, Mapping):
        text_block = type_block.get("type/Text")
        if isinstance(text_block, Mapping) and text_block.get("average-length") is not None:
            average_length = float(text_block["average-length"])

    if distinct_count is None and nil_percent is None and average_length is None:
        return None
    return CatalogFieldFingerprint(
        distinct_count=distinct_count,
        nil_percent=nil_percent,
        average_length=average_length,
    )
