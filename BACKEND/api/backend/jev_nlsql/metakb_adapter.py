"""Convert a published MetaKB catalog into Jev pipeline types."""

from __future__ import annotations

from metakb.query.types import (
    CatalogRelationship,
    CatalogTable,
    PublishedCatalogSnapshot,
    table_matches_effective_scope,
)
from simple_nlsql.schema_explorer.snapshot.table_index import canonical_table_name

from jev_nlsql.catalog_adapter import connection_dialect
from jev_nlsql.ddl_adapter import infer_type_family
from jev_nlsql.types import CatalogSnapshot, Column, ForeignKey, Table


def _table_key(table: CatalogTable) -> str:
    return canonical_table_name(table.name) or canonical_table_name(table.qualified_name)


def _resolve_table_key(table_ref: str, published: PublishedCatalogSnapshot) -> str:
    raw = str(table_ref or "").strip()
    if not raw:
        return raw
    resolved = published.table_by_qualified_name(raw)
    if resolved is not None:
        return _table_key(resolved)
    return canonical_table_name(raw)


def _columns_for_table(table: CatalogTable) -> dict[str, Column]:
    columns: dict[str, Column] = {}
    for ordinal, field in enumerate(table.fields, start=1):
        name = str(field.name or "").strip()
        if not name:
            continue
        dtype = str(field.database_type or field.effective_type or field.base_type or "")
        columns[name] = Column(
            name=name,
            type_family=infer_type_family(dtype),
            nullable=field.database_is_nullable is not False,
            comment=str(field.description or "").strip(),
            is_pk=bool(field.database_is_pk),
            ordinal=ordinal,
        )
    return columns


def _primary_key(table: CatalogTable, columns: dict[str, Column]) -> tuple[str, ...]:
    pk = tuple(name for name, column in columns.items() if column.is_pk)
    if pk:
        return pk
    return ()


def _foreign_keys_from_relationships(
    published: PublishedCatalogSnapshot,
) -> list[ForeignKey]:
    declared: list[ForeignKey] = []
    seen: set[tuple[str, tuple[str, ...], str, tuple[str, ...]]] = set()
    for relationship in published.relationships:
        left_table = _resolve_table_key(relationship.source_table, published)
        right_table = _resolve_table_key(relationship.target_table, published)
        if not (left_table and right_table):
            continue
        pairs = sorted(relationship.pairs, key=lambda pair: pair.ordinal_position)
        left_columns = tuple(str(pair.source_field).strip() for pair in pairs if str(pair.source_field).strip())
        right_columns = tuple(str(pair.target_field).strip() for pair in pairs if str(pair.target_field).strip())
        if not (left_columns and right_columns):
            continue
        key = (left_table, left_columns, right_table, right_columns)
        if key in seen:
            continue
        seen.add(key)
        declared.append(
            ForeignKey(
                left_table=left_table,
                left_columns=left_columns,
                right_table=right_table,
                right_columns=right_columns,
                constraint_name=str(relationship.constraint_name or "").strip(),
            )
        )
    return declared


def _merged_scope(
    published: PublishedCatalogSnapshot,
    effective_tables: list[str] | None,
) -> list[str]:
    """Union router/RBAC scope with the scope baked into the pinned snapshot."""
    merged: list[str] = []
    for name in list(effective_tables or []) + list(published.effective_tables or []):
        text = str(name or "").strip()
        if text and text not in merged:
            merged.append(text)
    for table in published.tables:
        key = _table_key(table)
        if key and key not in merged:
            merged.append(key)
    return merged


def catalog_from_metakb(
    published: PublishedCatalogSnapshot,
    *,
    effective_tables: list[str] | None = None,
) -> CatalogSnapshot:
    """Build a ``CatalogSnapshot`` from a generation-pinned MetaKB snapshot."""
    scope = _merged_scope(published, effective_tables)
    tables: dict[str, Table] = {}
    for table in published.tables:
        if scope and not table_matches_effective_scope(table.schema_name, table.name, scope):
            continue
        key = _table_key(table)
        if not key or key in tables:
            continue
        columns = _columns_for_table(table)
        tables[key] = Table(
            name=key,
            comment=str(table.description or table.display_name or "").strip(),
            columns=columns,
            primary_key=_primary_key(table, columns),
        )

    return CatalogSnapshot(
        tables=tables,
        declared_foreign_keys=_foreign_keys_from_relationships(published),
        dialect=connection_dialect(published.head.engine),
    )
