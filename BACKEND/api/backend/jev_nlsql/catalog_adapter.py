"""Build a Jev catalog snapshot from connection metadata table entries."""

from __future__ import annotations

from typing import Any, Iterable

from jev_nlsql.ddl_adapter import infer_type_family
from jev_nlsql.types import CatalogSnapshot, Column, ForeignKey, Table

_DIALECT_BY_CONNECTION_TYPE = {
    "mysql": "mysql",
    "postgresql": "postgres",
    "postgres": "postgres",
    "duckdb": "duckdb",
    "excel": "duckdb",
    "gsheet": "duckdb",
}


def connection_dialect(connection_type: str | None) -> str:
    normalized = str(connection_type or "").strip().lower()
    return _DIALECT_BY_CONNECTION_TYPE.get(normalized, normalized or "mysql")


def build_catalog_snapshot(
    tables: Iterable[dict[str, Any]],
    *,
    dialect: str,
) -> CatalogSnapshot:
    """Convert ``connection_metadata_service`` table rows into a ``CatalogSnapshot``."""
    catalog_tables: dict[str, Table] = {}
    declared_foreign_keys: list[ForeignKey] = []
    seen_fk_keys: set[tuple[str, tuple[str, ...], str, tuple[str, ...]]] = set()

    for entry in tables:
        table_name = str(entry.get("table_name") or "").strip()
        if not table_name:
            continue

        schema_info = entry.get("schema_info")
        if not isinstance(schema_info, dict):
            schema_info = {}

        table_comment = str(
            entry.get("table_comment")
            or schema_info.get("table_comment")
            or ""
        ).strip()

        columns = _parse_columns(schema_info)
        primary_key = _parse_primary_key(schema_info, columns)

        catalog_tables[table_name] = Table(
            name=table_name,
            comment=table_comment,
            columns=columns,
            primary_key=primary_key,
        )

        for fk in _parse_table_foreign_keys(schema_info, table_name):
            key = (fk.left_table, fk.left_columns, fk.right_table, fk.right_columns)
            if key in seen_fk_keys:
                continue
            seen_fk_keys.add(key)
            declared_foreign_keys.append(fk)

    return CatalogSnapshot(
        tables=catalog_tables,
        declared_foreign_keys=declared_foreign_keys,
        dialect=dialect,
    )


def _mongo_sampled_type_to_sql_type(raw_field: dict[str, Any]) -> str:
    """Map MetaKB-style mongo field samples ``{name, types: [...]}`` to a type string."""
    types = raw_field.get("types")
    if isinstance(types, list) and types:
        return str(types[0] or "unknown")
    return str(raw_field.get("type") or "unknown")


def _parse_mongo_fields(schema_info: dict[str, Any]) -> dict[str, Column]:
    """Mongo connection metadata stores sampled paths under ``fields``, not ``columns``."""
    raw_fields = schema_info.get("fields")
    if not isinstance(raw_fields, list):
        return {}

    columns: dict[str, Column] = {}
    for ordinal, raw_field in enumerate(raw_fields, start=1):
        if not isinstance(raw_field, dict):
            continue
        name = str(raw_field.get("name") or "").strip()
        if not name:
            continue
        type_label = _mongo_sampled_type_to_sql_type(raw_field)
        columns[name] = Column(
            name=name,
            type_family=infer_type_family(type_label),
            nullable=True,
            comment="",
            enum_values=(),
            is_pk=name == "_id",
            is_indexed=False,
            ordinal=ordinal,
        )
    return columns


def _parse_columns(schema_info: dict[str, Any]) -> dict[str, Column]:
    raw_columns = schema_info.get("columns")
    if not isinstance(raw_columns, list):
        raw_columns = []

    columns: dict[str, Column] = {}
    for ordinal, raw_column in enumerate(raw_columns, start=1):
        if not isinstance(raw_column, dict):
            continue
        name = str(raw_column.get("name") or "").strip()
        if not name:
            continue

        enum_values = raw_column.get("enum_values")
        if isinstance(enum_values, list):
            enum_tuple = tuple(str(value) for value in enum_values if value is not None)
        else:
            enum_tuple = ()

        columns[name] = Column(
            name=name,
            type_family=infer_type_family(str(raw_column.get("type") or "")),
            nullable=bool(raw_column.get("nullable", True)),
            comment=str(raw_column.get("comment") or "").strip(),
            enum_values=enum_tuple,
            is_pk=bool(raw_column.get("is_primary") or raw_column.get("is_pk")),
            is_indexed=bool(raw_column.get("is_indexed")),
            ordinal=int(raw_column.get("ordinal") or ordinal),
        )
    if columns:
        return columns
    return _parse_mongo_fields(schema_info)


def _parse_primary_key(
    schema_info: dict[str, Any],
    columns: dict[str, Column],
) -> tuple[str, ...]:
    raw_pk = schema_info.get("primary_key")
    if isinstance(raw_pk, list):
        pk_columns = tuple(str(name).strip() for name in raw_pk if str(name).strip())
        if pk_columns:
            return pk_columns

    inferred = tuple(name for name, column in columns.items() if column.is_pk)
    if inferred:
        return inferred
    return ()


def _parse_table_foreign_keys(
    schema_info: dict[str, Any],
    default_left_table: str,
) -> list[ForeignKey]:
    raw_fks = schema_info.get("foreign_keys")
    if not isinstance(raw_fks, list):
        return []

    parsed: list[ForeignKey] = []
    for raw_fk in raw_fks:
        if not isinstance(raw_fk, dict):
            continue

        left_table = str(raw_fk.get("left_table") or default_left_table).strip()
        right_table = str(raw_fk.get("right_table") or raw_fk.get("ref_table") or "").strip()
        left_columns = _column_tuple(
            raw_fk.get("left_columns"),
            fallback=raw_fk.get("column"),
        )
        right_columns = _column_tuple(
            raw_fk.get("right_columns"),
            fallback=raw_fk.get("ref_column"),
        )
        if not (left_table and right_table and left_columns and right_columns):
            continue

        parsed.append(
            ForeignKey(
                left_table=left_table,
                left_columns=left_columns,
                right_table=right_table,
                right_columns=right_columns,
                constraint_name=str(raw_fk.get("constraint_name") or "").strip(),
            )
        )
    return parsed


def _column_tuple(raw_value: Any, *, fallback: Any = None) -> tuple[str, ...]:
    if isinstance(raw_value, list):
        values = tuple(str(item).strip() for item in raw_value if str(item).strip())
        if values:
            return values
    if isinstance(raw_value, str) and raw_value.strip():
        return (raw_value.strip(),)
    if isinstance(fallback, str) and fallback.strip():
        return (fallback.strip(),)
    return ()
