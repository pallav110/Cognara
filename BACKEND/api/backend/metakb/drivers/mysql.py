"""MySQL MetaKB metadata driver (Metabase parity SQL)."""

from __future__ import annotations

from typing import Any, Iterator

from sqlalchemy import text

from metakb.constants import SYNC_MAX_FIELDS_PER_TABLE
from metakb.drivers.base import (
    DatabaseVersionInfo,
    ObservedField,
    ObservedForeignKey,
    ObservedForeignKeyColumn,
    ObservedTable,
    TableIdentity,
)
from metakb.drivers.identifiers import normalize_schema_name, normalize_table_identity
from metakb.drivers.type_mapping import map_database_type_to_base_type

_TABLES_SQL = """
SELECT
    t.table_schema AS schema_name,
    t.table_name AS table_name,
    t.table_type AS entity_type,
    t.table_comment AS table_description,
    t.table_name AS database_position
FROM information_schema.tables t
WHERE t.table_schema NOT IN ('information_schema', 'performance_schema', 'sys', 'mysql')
  AND t.table_name NOT IN ('innodb_table_stats', 'innodb_index_stats')
  AND (:schema_filter IS NULL OR t.table_schema = :schema_filter)
ORDER BY t.table_schema, t.table_name
"""

_FIELDS_SQL = """
SELECT
    c.column_name AS column_name,
    (c.ordinal_position - 1) AS database_position,
    c.table_schema AS schema_name,
    c.table_name AS table_name,
    IF(c.column_type = 'tinyint(1)', 'BIT', UPPER(c.data_type)) AS database_type,
    (c.extra = 'auto_increment') AS database_is_auto_increment,
    (
        (c.column_default IS NULL OR lower(c.column_default) = 'null')
        AND c.is_nullable = 'NO'
        AND c.extra <> 'auto_increment'
    ) AS database_required,
    (c.column_key = 'PRI') AS database_is_pk,
    (c.is_nullable = 'YES') AS database_is_nullable,
    IF(lower(c.column_default) = 'null', NULL, c.column_default) AS database_default,
    (
        c.generation_expression IS NOT NULL
        AND c.generation_expression <> ''
    ) AS database_is_generated,
    NULLIF(c.column_comment, '') AS field_comment
FROM information_schema.columns c
WHERE c.table_schema NOT IN ('information_schema', 'performance_schema', 'sys', 'mysql')
  AND c.table_name NOT IN ('innodb_table_stats', 'innodb_index_stats')
  AND (:schema_filter IS NULL OR c.table_schema = :schema_filter)
  AND (:table_schema IS NULL OR c.table_schema = :table_schema)
  AND (:table_name IS NULL OR c.table_name = :table_name)
ORDER BY c.table_schema, c.table_name, c.ordinal_position
"""

_FKS_SQL = """
SELECT
    a.constraint_name AS constraint_name,
    a.table_schema AS fk_schema,
    a.table_name AS fk_table,
    a.column_name AS fk_column,
    a.referenced_table_schema AS pk_schema,
    a.referenced_table_name AS pk_table,
    a.referenced_column_name AS pk_column,
    a.ordinal_position AS ordinal_position
FROM information_schema.key_column_usage a
JOIN information_schema.table_constraints b
  USING (constraint_schema, constraint_name, table_name)
WHERE b.constraint_type = 'FOREIGN KEY'
  AND a.referenced_table_schema IS NOT NULL
  AND (:schema_filter IS NULL OR a.table_schema = :schema_filter)
  AND (:table_schema IS NULL OR a.table_schema = :table_schema)
  AND (:table_name IS NULL OR a.table_name = :table_name)
ORDER BY a.table_schema, a.table_name, a.constraint_name, a.ordinal_position
"""


def _row_value(row: Any, key: str, default: Any = None) -> Any:
    if hasattr(row, "_mapping"):
        return row._mapping.get(key, default)
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


def _as_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text_value = str(value).strip().lower()
    if text_value in {"true", "t", "yes", "1"}:
        return True
    if text_value in {"false", "f", "no", "0"}:
        return False
    return None


class MySQLDriver:
    engine = "mysql"

    def fetch_database_version(self, conn: Any) -> DatabaseVersionInfo:
        row = conn.execute(text("SELECT VERSION() AS version")).mappings().first()
        version = str(_row_value(row, "version", "") or "")
        return DatabaseVersionInfo(version=version, raw={"version": version})

    def fetch_database_timezone(self, conn: Any) -> str | None:
        row = conn.execute(text("SELECT @@session.time_zone AS timezone")).mappings().first()
        timezone = _row_value(row, "timezone")
        if timezone is None:
            return None
        return str(timezone).strip() or None

    def iter_tables(
        self,
        conn: Any,
        *,
        schema_filter: str | None,
    ) -> Iterator[ObservedTable]:
        bound_schema = normalize_schema_name(schema_filter) or None
        if bound_schema is None:
            current = conn.execute(text("SELECT DATABASE() AS db_name")).mappings().first()
            bound_schema = normalize_schema_name(_row_value(current, "db_name")) or None

        params = {"schema_filter": bound_schema}
        result = conn.execution_options(stream_results=True).execute(
            text(_TABLES_SQL),
            params,
        )
        position = 0
        for row in result:
            schema_name, table_name = normalize_table_identity(
                _row_value(row, "schema_name"),
                _row_value(row, "table_name"),
            )
            position += 1
            yield ObservedTable(
                schema_name=schema_name,
                name=table_name,
                entity_type=_row_value(row, "entity_type"),
                database_description=_row_value(row, "table_description"),
                database_position=position,
            )

    def iter_fields(
        self,
        conn: Any,
        *,
        schema_filter: str | None,
        table_identities: list[TableIdentity] | None = None,
        max_fields_per_table: int = SYNC_MAX_FIELDS_PER_TABLE,
    ) -> Iterator[ObservedField]:
        bound_schema = self._resolve_schema_filter(conn, schema_filter)
        if table_identities:
            for schema_name, table_name in sorted(set(table_identities)):
                yield from self._iter_fields_for_table(
                    conn,
                    schema_filter=bound_schema,
                    table_schema=schema_name,
                    table_name=table_name,
                    max_fields_per_table=max_fields_per_table,
                )
            return

        params = {
            "schema_filter": bound_schema,
            "table_schema": None,
            "table_name": None,
        }
        result = conn.execution_options(stream_results=True).execute(
            text(_FIELDS_SQL),
            params,
        )
        counts: dict[tuple[str, str], int] = {}
        for row in result:
            schema_name, table_name = normalize_table_identity(
                _row_value(row, "schema_name"),
                _row_value(row, "table_name"),
            )
            key = (schema_name, table_name)
            seen = counts.get(key, 0)
            if seen >= max_fields_per_table:
                continue
            counts[key] = seen + 1
            yield self._field_from_row(row, seen)

    def _iter_fields_for_table(
        self,
        conn: Any,
        *,
        schema_filter: str | None,
        table_schema: str | None,
        table_name: str,
        max_fields_per_table: int,
    ) -> Iterator[ObservedField]:
        params = {
            "schema_filter": schema_filter,
            "table_schema": normalize_schema_name(table_schema) or None,
            "table_name": table_name,
        }
        result = conn.execution_options(stream_results=True).execute(
            text(_FIELDS_SQL),
            params,
        )
        seen = 0
        for row in result:
            if seen >= max_fields_per_table:
                break
            yield self._field_from_row(row, seen)
            seen += 1

    def _field_from_row(self, row: Any, position: int) -> ObservedField:
        schema_name, table_name = normalize_table_identity(
            _row_value(row, "schema_name"),
            _row_value(row, "table_name"),
        )
        database_type = str(_row_value(row, "database_type", "") or "")
        return ObservedField(
            schema_name=schema_name,
            table_name=table_name,
            name=str(_row_value(row, "column_name", "") or ""),
            database_type=database_type,
            base_type=map_database_type_to_base_type(self.engine, database_type),
            database_position=int(_row_value(row, "database_position", position) or position),
            database_is_pk=bool(_as_bool(_row_value(row, "database_is_pk"))),
            database_is_nullable=_as_bool(_row_value(row, "database_is_nullable")),
            database_is_generated=_as_bool(_row_value(row, "database_is_generated")),
            database_required=bool(_as_bool(_row_value(row, "database_required"))),
            database_default=_row_value(row, "database_default"),
            database_description=_row_value(row, "field_comment"),
        )

    def iter_foreign_keys(
        self,
        conn: Any,
        *,
        schema_filter: str | None,
        table_identities: list[TableIdentity] | None = None,
    ) -> Iterator[ObservedForeignKey]:
        bound_schema = self._resolve_schema_filter(conn, schema_filter)
        if table_identities:
            for schema_name, table_name in sorted(set(table_identities)):
                yield from self._iter_foreign_keys_for_table(
                    conn,
                    schema_filter=bound_schema,
                    table_schema=schema_name,
                    table_name=table_name,
                )
            return
        yield from self._iter_foreign_keys_for_table(
            conn,
            schema_filter=bound_schema,
            table_schema=None,
            table_name=None,
        )

    def _iter_foreign_keys_for_table(
        self,
        conn: Any,
        *,
        schema_filter: str | None,
        table_schema: str | None,
        table_name: str | None,
    ) -> Iterator[ObservedForeignKey]:
        params = {
            "schema_filter": schema_filter,
            "table_schema": normalize_schema_name(table_schema) or None,
            "table_name": table_name,
        }
        result = conn.execution_options(stream_results=True).execute(
            text(_FKS_SQL),
            params,
        )
        grouped: dict[tuple[str, str, str, str, str], list[ObservedForeignKeyColumn]] = {}
        for row in result:
            source_schema, source_table = normalize_table_identity(
                _row_value(row, "fk_schema"),
                _row_value(row, "fk_table"),
            )
            target_schema, target_table = normalize_table_identity(
                _row_value(row, "pk_schema"),
                _row_value(row, "pk_table"),
            )
            constraint_name = str(_row_value(row, "constraint_name", "") or "")
            key = (constraint_name, source_schema, source_table, target_schema, target_table)
            grouped.setdefault(key, []).append(
                ObservedForeignKeyColumn(
                    source_schema=source_schema,
                    source_table=source_table,
                    source_column=str(_row_value(row, "fk_column", "") or ""),
                    target_schema=target_schema,
                    target_table=target_table,
                    target_column=str(_row_value(row, "pk_column", "") or ""),
                    ordinal_position=int(_row_value(row, "ordinal_position", 0) or 0),
                )
            )

        for key, columns in grouped.items():
            constraint_name, source_schema, source_table, target_schema, target_table = key
            ordered = tuple(sorted(columns, key=lambda col: col.ordinal_position))
            yield ObservedForeignKey(
                constraint_name=constraint_name,
                source_schema=source_schema,
                source_table=source_table,
                target_schema=target_schema,
                target_table=target_table,
                columns=ordered,
            )

    def _resolve_schema_filter(
        self,
        conn: Any,
        schema_filter: str | None,
    ) -> str | None:
        bound_schema = normalize_schema_name(schema_filter) or None
        if bound_schema is not None:
            return bound_schema
        current = conn.execute(text("SELECT DATABASE() AS db_name")).mappings().first()
        return normalize_schema_name(_row_value(current, "db_name")) or None
