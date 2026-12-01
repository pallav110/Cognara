"""PostgreSQL MetaKB metadata driver (Metabase parity SQL)."""

from __future__ import annotations

from typing import Any, Iterator

from sqlalchemy import text

from metakb.constants import SYNC_MAX_FIELDS_PER_TABLE
from metakb.drivers.base import (
    DatabaseVersionInfo,
    MetaKBDriver,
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
    n.nspname AS schema_name,
    c.relname AS table_name,
    CASE c.relkind
        WHEN 'r' THEN 'TABLE'
        WHEN 'p' THEN 'PARTITIONED TABLE'
        WHEN 'v' THEN 'VIEW'
        WHEN 'f' THEN 'FOREIGN TABLE'
        WHEN 'm' THEN 'MATERIALIZED VIEW'
        ELSE c.relkind
    END AS entity_type,
    d.description AS table_description,
    c.oid::bigint AS database_position
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON c.relnamespace = n.oid
LEFT JOIN pg_catalog.pg_description d
    ON c.oid = d.objoid
   AND d.objsubid = 0
   AND d.classoid = 'pg_class'::regclass
WHERE c.relkind IN ('r', 'p', 'v', 'f', 'm')
  AND n.nspname !~ '^pg_'
  AND n.nspname <> 'information_schema'
  AND (:schema_filter IS NULL OR n.nspname = :schema_filter)
ORDER BY entity_type, schema_name, table_name
"""

_FIELDS_SQL = """
SELECT
    c.table_schema AS schema_name,
    c.table_name AS table_name,
    c.column_name AS column_name,
    CASE
        WHEN c.udt_schema IN ('public', 'pg_catalog') THEN c.udt_name
        ELSE quote_ident(c.udt_schema) || '.' || quote_ident(c.udt_name)
    END AS database_type,
    (c.ordinal_position - 1) AS database_position,
    (pk.column_name IS NOT NULL) AS database_is_pk,
    c.column_default AS database_default,
    (c.is_nullable = 'YES') AS database_is_nullable,
    (c.is_generated = 'ALWAYS') AS database_is_generated,
    (
        (c.column_default IS NULL OR lower(c.column_default) = 'null')
        AND c.is_nullable = 'NO'
        AND NOT (
            (c.column_default IS NOT NULL AND c.column_default LIKE '%nextval(%')
            OR c.is_identity <> 'NO'
        )
    ) AS database_required,
    col_description(
        (quote_ident(c.table_schema) || '.' || quote_ident(c.table_name))::regclass,
        c.ordinal_position
    ) AS field_comment
FROM information_schema.columns c
LEFT JOIN (
    SELECT tc.table_schema, tc.table_name, kc.column_name
    FROM information_schema.table_constraints tc
    JOIN information_schema.key_column_usage kc
      ON tc.constraint_name = kc.constraint_name
     AND tc.table_schema = kc.table_schema
     AND tc.table_name = kc.table_name
    WHERE tc.constraint_type = 'PRIMARY KEY'
) pk
  ON c.table_schema = pk.table_schema
 AND c.table_name = pk.table_name
 AND c.column_name = pk.column_name
WHERE c.table_schema !~ '^(information_schema|catalog_history|pg_)'
  AND (:schema_filter IS NULL OR c.table_schema = :schema_filter)
  AND (:table_schema IS NULL OR c.table_schema = :table_schema)
  AND (:table_name IS NULL OR c.table_name = :table_name)
ORDER BY c.table_schema, c.table_name, c.ordinal_position
"""

_FKS_SQL = """
SELECT
    tc.constraint_name AS constraint_name,
    kcu.table_schema AS fk_schema,
    kcu.table_name AS fk_table,
    kcu.column_name AS fk_column,
    ccu.table_schema AS pk_schema,
    ccu.table_name AS pk_table,
    ccu.column_name AS pk_column,
    kcu.ordinal_position AS ordinal_position
FROM information_schema.table_constraints tc
JOIN information_schema.key_column_usage kcu
  ON tc.constraint_catalog = kcu.constraint_catalog
 AND tc.constraint_schema = kcu.constraint_schema
 AND tc.constraint_name = kcu.constraint_name
JOIN information_schema.referential_constraints rc
  ON rc.constraint_catalog = tc.constraint_catalog
 AND rc.constraint_schema = tc.constraint_schema
 AND rc.constraint_name = tc.constraint_name
JOIN information_schema.key_column_usage ccu
  ON ccu.constraint_catalog = rc.unique_constraint_catalog
 AND ccu.constraint_schema = rc.unique_constraint_schema
 AND ccu.constraint_name = rc.unique_constraint_name
 AND ccu.ordinal_position = kcu.position_in_unique_constraint
WHERE tc.constraint_type = 'FOREIGN KEY'
  AND kcu.table_schema !~ '^(information_schema|catalog_history|pg_)'
  AND (:schema_filter IS NULL OR kcu.table_schema = :schema_filter)
  AND (:table_schema IS NULL OR kcu.table_schema = :table_schema)
  AND (:table_name IS NULL OR kcu.table_name = :table_name)
ORDER BY kcu.table_schema, kcu.table_name, tc.constraint_name, kcu.ordinal_position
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
    text = str(value).strip().lower()
    if text in {"true", "t", "yes", "1"}:
        return True
    if text in {"false", "f", "no", "0"}:
        return False
    return None


class PostgresDriver:
    engine = "postgresql"

    def fetch_database_version(self, conn: Any) -> DatabaseVersionInfo:
        row = conn.execute(text("SELECT version() AS version")).mappings().first()
        version = str(_row_value(row, "version", "") or "")
        return DatabaseVersionInfo(version=version, raw={"version": version})

    def fetch_database_timezone(self, conn: Any) -> str | None:
        row = conn.execute(text("SHOW TIME ZONE")).first()
        if not row:
            return None
        return str(row[0]).strip() or None

    def iter_tables(
        self,
        conn: Any,
        *,
        schema_filter: str | None,
    ) -> Iterator[ObservedTable]:
        params = {"schema_filter": normalize_schema_name(schema_filter) or None}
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
                database_position=int(_row_value(row, "database_position", position) or position),
            )

    def iter_fields(
        self,
        conn: Any,
        *,
        schema_filter: str | None,
        table_identities: list[TableIdentity] | None = None,
        max_fields_per_table: int = SYNC_MAX_FIELDS_PER_TABLE,
    ) -> Iterator[ObservedField]:
        if table_identities:
            for schema_name, table_name in sorted(set(table_identities)):
                yield from self._iter_fields_for_table(
                    conn,
                    schema_filter=schema_filter,
                    table_schema=schema_name,
                    table_name=table_name,
                    max_fields_per_table=max_fields_per_table,
                )
            return

        params = {
            "schema_filter": normalize_schema_name(schema_filter) or None,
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
            database_type = str(_row_value(row, "database_type", "") or "")
            yield ObservedField(
                schema_name=schema_name,
                table_name=table_name,
                name=str(_row_value(row, "column_name", "") or ""),
                database_type=database_type,
                base_type=map_database_type_to_base_type(self.engine, database_type),
                database_position=int(_row_value(row, "database_position", seen) or seen),
                database_is_pk=bool(_as_bool(_row_value(row, "database_is_pk"))),
                database_is_nullable=_as_bool(_row_value(row, "database_is_nullable")),
                database_is_generated=_as_bool(_row_value(row, "database_is_generated")),
                database_required=bool(_as_bool(_row_value(row, "database_required"))),
                database_default=_row_value(row, "database_default"),
                database_description=_row_value(row, "field_comment"),
            )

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
            "schema_filter": normalize_schema_name(schema_filter) or None,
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
            schema_name, resolved_table = normalize_table_identity(
                _row_value(row, "schema_name"),
                _row_value(row, "table_name"),
            )
            database_type = str(_row_value(row, "database_type", "") or "")
            yield ObservedField(
                schema_name=schema_name,
                table_name=resolved_table,
                name=str(_row_value(row, "column_name", "") or ""),
                database_type=database_type,
                base_type=map_database_type_to_base_type(self.engine, database_type),
                database_position=int(_row_value(row, "database_position", seen) or seen),
                database_is_pk=bool(_as_bool(_row_value(row, "database_is_pk"))),
                database_is_nullable=_as_bool(_row_value(row, "database_is_nullable")),
                database_is_generated=_as_bool(_row_value(row, "database_is_generated")),
                database_required=bool(_as_bool(_row_value(row, "database_required"))),
                database_default=_row_value(row, "database_default"),
                database_description=_row_value(row, "field_comment"),
            )
            seen += 1

    def iter_foreign_keys(
        self,
        conn: Any,
        *,
        schema_filter: str | None,
        table_identities: list[TableIdentity] | None = None,
    ) -> Iterator[ObservedForeignKey]:
        if table_identities:
            for schema_name, table_name in sorted(set(table_identities)):
                yield from self._iter_foreign_keys_for_table(
                    conn,
                    schema_filter=schema_filter,
                    table_schema=schema_name,
                    table_name=table_name,
                )
            return

        yield from self._iter_foreign_keys_for_table(
            conn,
            schema_filter=schema_filter,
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
            "schema_filter": normalize_schema_name(schema_filter) or None,
            "table_schema": normalize_schema_name(table_schema) or None,
            "table_name": table_name,
        }
        result = conn.execution_options(stream_results=True).execute(
            text(_FKS_SQL),
            params,
        )
        grouped: dict[tuple[str, str, str, str, str], list[ObservedForeignKeyColumn]] = {}
        constraint_names: dict[tuple[str, str, str, str, str], str] = {}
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
            constraint_names[key] = constraint_name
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
