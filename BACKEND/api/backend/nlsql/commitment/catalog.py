"""Query-time SchemaCatalog slice from live information_schema plus KB overlay.

Used by grounding after commitment. It does not parse CREATE TABLE strings or
use ``schema_cache`` as structural truth.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Optional

from sqlalchemy import bindparam, text

from knowledge_base.governance.schema_catalog import infer_type_family
from knowledge_base.governance.utils import canon_ident
from nlsql.commitment.identity import (
    alnum_ident,
    bare_ident,
    catalog_ident,
    match_ident,
    qualified_ident,
)
from nlsql.commitment.types import (
    CatalogColumn,
    CatalogIdentity,
    CatalogObjectType,
    CatalogTable,
    ForeignKeySpec,
    QuerySchemaCatalog,
)

_PK_TYPES = frozenset({"PRIMARY KEY", "PRIMARY"})
_UNIQUE_TYPES = frozenset({"UNIQUE"})


def introspect_slice(langchain_db: Any, tables: Sequence[str]) -> dict[str, Any]:
    """Read live metadata for a bounded list of named tables.

    Returns ``{columns, pks, unique, fks}``. Both FK endpoints must be in
    ``tables``; out-of-slice references are dropped. Empty ``tables`` does
    not hit the database. MySQL/PostgreSQL use ``information_schema``;
    schema-only adapters and other SQLAlchemy dialects use their native
    structured metadata instead of silently returning an empty catalog.
    """
    names = _dedupe_tables(tables)
    if not names:
        return _empty_slice()
    if langchain_db is None:
        raise ValueError("introspect_slice requires langchain_db")

    engine, dialect, schema_name = _engine_dialect_schema(langchain_db)
    if engine is not None and schema_name and dialect in {"mysql", "postgresql"}:
        query_names = _dedupe_bare_tables(names)
        params = {"schema": schema_name, "tables": query_names}
        column_rows = _fetch(engine, _columns_sql(dialect), params)
        key_rows = _fetch(engine, _keys_sql(dialect), params)
        fk_rows = _fetch(engine, _fks_sql(dialect), params)
        return _assemble_slice(names, column_rows, key_rows, fk_rows)

    adapter_slice = _slice_from_adapter(langchain_db, names)
    if adapter_slice is not None:
        return adapter_slice

    if engine is not None:
        inspector_slice = _slice_from_inspector(engine, schema_name, names)
        if inspector_slice is not None:
            return inspector_slice

    return _empty_slice()


def discover_fk_neighbors(langchain_db: Any, tables: Sequence[str]) -> list[str]:
    """Return tables one live-FK hop away from ``tables``.

    Unlike ``introspect_slice``, the other endpoint does not have to be in the
    requested window. Empty ``tables`` does not hit the database.
    """
    names = _dedupe_tables(tables)
    if not names or langchain_db is None:
        return []
    engine, dialect, schema_name = _engine_dialect_schema(langchain_db)
    if engine is None or not schema_name or dialect not in {"mysql", "postgresql"}:
        return []
    params = {"schema": schema_name, "tables": _dedupe_bare_tables(names)}
    fk_rows = _fetch(engine, _fk_touching_sql(dialect), params)
    requested = {catalog_ident(name) for name in names}
    neighbors: list[str] = []
    for row in fk_rows:
        left = _row_str(row, "table_name", "TABLE_NAME")
        right = _row_str(row, "referenced_table_name", "REFERENCED_TABLE_NAME")
        for endpoint in (left, right):
            if not endpoint or catalog_ident(endpoint) in requested:
                continue
            neighbors.append(endpoint)
    return _dedupe_tables(neighbors)


def build_query_schema_catalog(
    tables: Sequence[str],
    *,
    live: Mapping[str, Any] | None = None,
    langchain_db: Any = None,
    kb_columns: Sequence[Any] | None = None,
    identity: CatalogIdentity | None = None,
    schema_fp: str = "",
    graph_version: str = "",
    company_code: str = "",
    connection_id: int = 0,
    user_id: Optional[int] = None,
    dialect: str = "mysql",
    rbac_scope_hash: str = "",
) -> QuerySchemaCatalog:
    """Build a ``QuerySchemaCatalog`` for the committed slice.

    Live structured metadata is authority for names, types, nullability,
    PK/unique/FK. KB ``get_columns`` rows overlay ``role``, ``aggregation``,
    ``semantic_label``, and ``currency_like`` onto existing live columns only.
    """
    committed = _dedupe_tables(tables)
    if live is None:
        live = introspect_slice(langchain_db, committed)

    resolved_identity = _resolve_identity(
        identity,
        schema_fp=schema_fp,
        graph_version=graph_version,
        company_code=company_code,
        connection_id=connection_id,
        user_id=user_id,
        dialect=dialect,
        rbac_scope_hash=rbac_scope_hash,
    )

    columns_by_table: Mapping[str, Any] = live.get("columns") or {}
    pks_by_table: Mapping[str, Any] = live.get("pks") or {}
    unique_by_table: Mapping[str, Any] = live.get("unique") or {}
    overlay = _kb_overlay_index(kb_columns)

    catalog_tables: dict[str, CatalogTable] = {}
    live_name_by_canon: dict[str, str] = {}
    for table_name, col_rows in columns_by_table.items():
        if not isinstance(col_rows, list):
            continue
        live_name = str(table_name)
        live_name_by_canon[catalog_ident(live_name)] = live_name
        pk_cols = [str(c) for c in (pks_by_table.get(live_name) or [])]
        unique_keys = [
            [str(c) for c in key]
            for key in (unique_by_table.get(live_name) or [])
            if key
        ]
        unique_cols = {c for key in unique_keys for c in key}
        unique_cols.update(pk_cols)

        object_type: CatalogObjectType = "BASE TABLE"
        table_comment: Optional[str] = None
        built_cols: dict[str, CatalogColumn] = {}
        for row in col_rows:
            if not isinstance(row, Mapping):
                continue
            col_name = str(row.get("name") or "")
            if not col_name:
                continue
            data_type = str(row.get("type") or row.get("data_type") or "VARCHAR(255)")
            raw_object = str(row.get("object_type") or "BASE TABLE")
            if "VIEW" in raw_object.upper():
                object_type = "VIEW"
            comment = row.get("comment")
            if table_comment is None:
                raw_tc = row.get("table_comment")
                table_comment = str(raw_tc) if raw_tc else None
            kb = _overlay_for(overlay, live_name, col_name)
            built_cols[canon_ident(col_name)] = CatalogColumn(
                table=live_name,
                name=col_name,
                data_type=data_type,
                type_family=infer_type_family(data_type),
                nullable=bool(row.get("nullable", True)),
                is_primary_key=bool(row.get("is_primary_key")) or col_name in pk_cols,
                is_unique=bool(row.get("is_unique")) or col_name in unique_cols,
                comment=str(comment) if comment else None,
                role=_optional_str(kb.get("role")),
                aggregation=_optional_str(kb.get("aggregation")),
                semantic_label=_optional_str(kb.get("semantic_label")),
                currency_like=kb.get("currency_like"),
                description=_optional_str(kb.get("description")),
                fingerprint=kb.get("fingerprint") if isinstance(kb.get("fingerprint"), dict) else None,
                distinct_count=kb.get("distinct_count"),
                numeric_range=kb.get("numeric_range"),
                numeric_avg=kb.get("numeric_avg"),
                sample_values=kb.get("sample_values"),
            )

        catalog_tables[catalog_ident(live_name)] = CatalogTable(
            name=live_name,
            object_type=object_type,
            comment=table_comment,
            columns=built_cols,
            primary_key=pk_cols,
            unique_keys=unique_keys,
        )

    committed_live: list[str] = []
    seen: set[str] = set()
    for name in committed:
        key = catalog_ident(name)
        if key in seen:
            continue
        seen.add(key)
        committed_live.append(live_name_by_canon.get(key, bare_ident(name) or name))

    fks = _foreign_keys_in_slice(live.get("fks") or [], catalog_tables)

    return QuerySchemaCatalog(
        identity=resolved_identity,
        committed_tables=committed_live,
        tables=catalog_tables,
        foreign_keys=fks,
    )


# ── live introspection ────────────────────────────────────────────────────────


def _engine_dialect_schema(langchain_db: Any) -> tuple[Any, str, Optional[str]]:
    engine = getattr(langchain_db, "_engine", None) or getattr(langchain_db, "engine", None)
    dialect = str(getattr(getattr(engine, "dialect", None), "name", "") or "").lower()
    if dialect in {"postgres", "postgresql"}:
        dialect = "postgresql"
    schema_name = getattr(langchain_db, "_schema", None) or getattr(langchain_db, "schema", None)
    if dialect == "mysql":
        schema_name = schema_name or getattr(getattr(engine, "url", None), "database", None)
    elif dialect == "postgresql":
        schema_name = schema_name or "public"
    return engine, dialect, schema_name


def _empty_slice() -> dict[str, Any]:
    return {"columns": {}, "pks": {}, "unique": {}, "fks": []}


def _slice_from_adapter(
    langchain_db: Any,
    names: Sequence[str],
) -> dict[str, Any] | None:
    """Build a structural slice from schema-only/file/proxy adapters."""
    tables_by_name = getattr(langchain_db, "_tables_by_name", None)
    if not isinstance(tables_by_name, Mapping) or not tables_by_name:
        return None

    known_names = [str(table_name) for table_name in tables_by_name if table_name]
    columns: dict[str, list[dict[str, Any]]] = {}
    pks: dict[str, list[str]] = {}
    unique: dict[str, list[list[str]]] = {}
    fks: list[dict[str, Any]] = []

    for requested_name in names:
        live_name = match_ident(requested_name, known_names)
        if live_name is None:
            continue
        entry = tables_by_name[live_name]
        if not isinstance(entry, Mapping):
            continue
        schema_info = entry.get("schema_info")
        if not isinstance(schema_info, Mapping):
            schema_info = entry
        raw_columns = schema_info.get("columns") or schema_info.get("fields") or []
        if isinstance(raw_columns, Mapping):
            raw_columns = [
                {"name": column_name, **(value if isinstance(value, Mapping) else {"type": value})}
                for column_name, value in raw_columns.items()
            ]
        built_columns: list[dict[str, Any]] = []
        pk_columns: list[str] = []
        for row in raw_columns:
            if not isinstance(row, Mapping):
                continue
            column_name = str(row.get("name") or row.get("column") or row.get("column_name") or "")
            if not column_name:
                continue
            is_primary = bool(
                row.get("primary_key")
                or row.get("is_primary_key")
                or row.get("is_primary")
                or row.get("pk")
            )
            built_columns.append({
                "name": column_name,
                "type": str(row.get("type") or row.get("data_type") or row.get("datatype") or "VARCHAR(255)"),
                "nullable": bool(row.get("nullable", True)),
                "is_primary_key": is_primary,
                "is_unique": bool(row.get("is_unique") or is_primary),
                "comment": row.get("comment") or row.get("column_comment"),
                "object_type": str(entry.get("object_type") or "BASE TABLE"),
                "table_comment": entry.get("table_comment") or schema_info.get("table_comment"),
            })
            if is_primary:
                pk_columns.append(column_name)

        if not built_columns:
            continue
        columns[live_name] = built_columns
        if pk_columns:
            pks[live_name] = pk_columns

        for raw_fk in schema_info.get("foreign_keys") or entry.get("foreign_keys") or []:
            if not isinstance(raw_fk, Mapping):
                continue
            right_table = str(
                raw_fk.get("right_table")
                or raw_fk.get("ref_table")
                or raw_fk.get("referenced_table")
                or ""
            )
            if not right_table or catalog_ident(right_table) not in {
                catalog_ident(name) for name in names
            }:
                continue
            left_columns = raw_fk.get("left_columns") or [
                raw_fk.get("left_column") or raw_fk.get("column")
            ]
            right_columns = raw_fk.get("right_columns") or [
                raw_fk.get("right_column") or raw_fk.get("ref_column")
            ]
            left_columns = [str(value) for value in left_columns if value]
            right_columns = [str(value) for value in right_columns if value]
            if left_columns and right_columns:
                fks.append({
                    "constraint_name": raw_fk.get("constraint_name"),
                    "left_table": live_name,
                    "left_columns": left_columns,
                    "right_table": bare_ident(right_table),
                    "right_columns": right_columns,
                })

    return {"columns": columns, "pks": pks, "unique": unique, "fks": fks}


def _slice_from_inspector(
    engine: Any,
    schema_name: Optional[str],
    names: Sequence[str],
) -> dict[str, Any] | None:
    """Use SQLAlchemy Inspector for dialects without information_schema support."""
    try:
        from sqlalchemy import inspect as sa_inspect

        inspector = sa_inspect(engine)
    except Exception:
        return None

    requested = {catalog_ident(name) for name in names}
    columns: dict[str, list[dict[str, Any]]] = {}
    pks: dict[str, list[str]] = {}
    unique: dict[str, list[list[str]]] = {}
    fks: list[dict[str, Any]] = []
    schema = schema_name or None

    for requested_name in names:
        table_name = bare_ident(requested_name)
        try:
            raw_columns = inspector.get_columns(table_name, schema=schema)
        except Exception:
            continue
        if not raw_columns:
            continue
        columns[table_name] = [
            {
                "name": str(column.get("name") or ""),
                "type": str(column.get("type") or "VARCHAR(255)"),
                "nullable": bool(column.get("nullable", True)),
                "is_primary_key": False,
                "is_unique": False,
                "comment": column.get("comment"),
                "object_type": "BASE TABLE",
                "table_comment": None,
            }
            for column in raw_columns
            if column.get("name")
        ]
        try:
            pk_spec = inspector.get_pk_constraint(table_name, schema=schema) or {}
            pk_columns = [str(value) for value in pk_spec.get("constrained_columns") or [] if value]
            if pk_columns:
                pks[table_name] = pk_columns
                pk_set = set(pk_columns)
                for row in columns[table_name]:
                    if row["name"] in pk_set:
                        row["is_primary_key"] = True
                        row["is_unique"] = True
        except Exception:
            pass
        try:
            unique_keys = []
            for unique_spec in inspector.get_unique_constraints(table_name, schema=schema) or []:
                key = [str(value) for value in unique_spec.get("column_names") or [] if value]
                if key:
                    unique_keys.append(key)
            if unique_keys:
                unique[table_name] = unique_keys
        except Exception:
            pass
        try:
            for raw_fk in inspector.get_foreign_keys(table_name, schema=schema) or []:
                right_table = str(raw_fk.get("referred_table") or "")
                if not right_table or catalog_ident(right_table) not in requested:
                    continue
                left_columns = [str(value) for value in raw_fk.get("constrained_columns") or [] if value]
                right_columns = [str(value) for value in raw_fk.get("referred_columns") or [] if value]
                if left_columns and right_columns:
                    fks.append({
                        "constraint_name": raw_fk.get("name"),
                        "left_table": table_name,
                        "left_columns": left_columns,
                        "right_table": right_table,
                        "right_columns": right_columns,
                    })
        except Exception:
            pass

    return {"columns": columns, "pks": pks, "unique": unique, "fks": fks}


def _in_tables(sql: str):
    return text(sql).bindparams(bindparam("tables", expanding=True))


def _columns_sql(dialect: str):
    if dialect == "mysql":
        return _in_tables(
            """
            SELECT
                cols.TABLE_NAME AS table_name,
                cols.COLUMN_NAME AS column_name,
                cols.COLUMN_TYPE AS data_type,
                cols.IS_NULLABLE AS is_nullable,
                cols.COLUMN_KEY AS column_key,
                NULLIF(cols.COLUMN_COMMENT, '') AS column_comment,
                COALESCE(NULLIF(tbl.TABLE_TYPE, ''), 'BASE TABLE') AS object_type,
                NULLIF(tbl.TABLE_COMMENT, '') AS table_comment,
                cols.ORDINAL_POSITION AS ordinal_position
            FROM information_schema.COLUMNS cols
            LEFT JOIN information_schema.TABLES tbl
                ON tbl.TABLE_SCHEMA = cols.TABLE_SCHEMA
                AND tbl.TABLE_NAME = cols.TABLE_NAME
            WHERE cols.TABLE_SCHEMA = :schema
              AND cols.TABLE_NAME IN :tables
            ORDER BY cols.TABLE_NAME, cols.ORDINAL_POSITION
            """
        )
    return _in_tables(
        """
        SELECT
            cols.table_name AS table_name,
            cols.column_name AS column_name,
            cols.data_type AS data_type,
            cols.is_nullable AS is_nullable,
            NULL::text AS column_key,
            NULLIF(pg_catalog.col_description(cls.oid, attr.attnum), '') AS column_comment,
            COALESCE(tbl.table_type, 'BASE TABLE') AS object_type,
            NULLIF(pg_catalog.obj_description(cls.oid, 'pg_class'), '') AS table_comment,
            cols.ordinal_position AS ordinal_position
        FROM information_schema.columns cols
        LEFT JOIN information_schema.tables tbl
            ON tbl.table_schema = cols.table_schema
            AND tbl.table_name = cols.table_name
        LEFT JOIN pg_catalog.pg_namespace ns
            ON ns.nspname = cols.table_schema
        LEFT JOIN pg_catalog.pg_class cls
            ON cls.relnamespace = ns.oid
            AND cls.relname = cols.table_name
        LEFT JOIN pg_catalog.pg_attribute attr
            ON attr.attrelid = cls.oid
            AND attr.attname = cols.column_name
        WHERE cols.table_schema = :schema
          AND cols.table_name IN :tables
        ORDER BY cols.table_name, cols.ordinal_position
        """
    )


def _keys_sql(dialect: str):
    if dialect == "mysql":
        return _in_tables(
            """
            SELECT
                tc.TABLE_NAME AS table_name,
                kcu.COLUMN_NAME AS column_name,
                tc.CONSTRAINT_NAME AS constraint_name,
                tc.CONSTRAINT_TYPE AS constraint_type,
                kcu.ORDINAL_POSITION AS ordinal_position
            FROM information_schema.TABLE_CONSTRAINTS tc
            JOIN information_schema.KEY_COLUMN_USAGE kcu
                ON kcu.CONSTRAINT_SCHEMA = tc.CONSTRAINT_SCHEMA
                AND kcu.CONSTRAINT_NAME = tc.CONSTRAINT_NAME
                AND kcu.TABLE_NAME = tc.TABLE_NAME
            WHERE tc.TABLE_SCHEMA = :schema
              AND tc.TABLE_NAME IN :tables
              AND tc.CONSTRAINT_TYPE IN ('PRIMARY KEY', 'UNIQUE')
            ORDER BY tc.TABLE_NAME, tc.CONSTRAINT_NAME, kcu.ORDINAL_POSITION
            """
        )
    return _in_tables(
        """
        SELECT
            tc.table_name AS table_name,
            kcu.column_name AS column_name,
            tc.constraint_name AS constraint_name,
            tc.constraint_type AS constraint_type,
            kcu.ordinal_position AS ordinal_position
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
            ON kcu.constraint_schema = tc.constraint_schema
            AND kcu.constraint_name = tc.constraint_name
            AND kcu.table_name = tc.table_name
        WHERE tc.table_schema = :schema
          AND tc.table_name IN :tables
          AND tc.constraint_type IN ('PRIMARY KEY', 'UNIQUE')
        ORDER BY tc.table_name, tc.constraint_name, kcu.ordinal_position
        """
    )


def _fks_sql(dialect: str):
    if dialect == "mysql":
        return _in_tables(
            """
            SELECT
                TABLE_NAME AS table_name,
                COLUMN_NAME AS column_name,
                REFERENCED_TABLE_NAME AS referenced_table_name,
                REFERENCED_COLUMN_NAME AS referenced_column_name,
                CONSTRAINT_NAME AS constraint_name,
                ORDINAL_POSITION AS ordinal_position
            FROM information_schema.KEY_COLUMN_USAGE
            WHERE TABLE_SCHEMA = :schema
              AND TABLE_NAME IN :tables
              AND REFERENCED_TABLE_NAME IS NOT NULL
            ORDER BY CONSTRAINT_NAME, ORDINAL_POSITION
            """
        )
    return _in_tables(
        """
        SELECT
            kcu.table_name AS table_name,
            kcu.column_name AS column_name,
            ccu.table_name AS referenced_table_name,
            ccu.column_name AS referenced_column_name,
            kcu.constraint_name AS constraint_name,
            kcu.ordinal_position AS ordinal_position
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
            ON kcu.constraint_schema = tc.constraint_schema
            AND kcu.constraint_name = tc.constraint_name
            AND kcu.table_name = tc.table_name
        JOIN information_schema.constraint_column_usage ccu
            ON ccu.constraint_schema = tc.constraint_schema
            AND ccu.constraint_name = tc.constraint_name
        WHERE tc.table_schema = :schema
          AND tc.table_name IN :tables
          AND tc.constraint_type = 'FOREIGN KEY'
        ORDER BY kcu.constraint_name, kcu.ordinal_position
        """
    )


def _fk_touching_sql(dialect: str):
    if dialect == "mysql":
        return _in_tables(
            """
            SELECT
                TABLE_NAME AS table_name,
                COLUMN_NAME AS column_name,
                REFERENCED_TABLE_NAME AS referenced_table_name,
                REFERENCED_COLUMN_NAME AS referenced_column_name,
                CONSTRAINT_NAME AS constraint_name,
                ORDINAL_POSITION AS ordinal_position
            FROM information_schema.KEY_COLUMN_USAGE
            WHERE TABLE_SCHEMA = :schema
              AND REFERENCED_TABLE_NAME IS NOT NULL
              AND (
                    TABLE_NAME IN :tables
                    OR REFERENCED_TABLE_NAME IN :tables
              )
            ORDER BY CONSTRAINT_NAME, ORDINAL_POSITION
            """
        )
    return _in_tables(
        """
        SELECT
            kcu.table_name AS table_name,
            kcu.column_name AS column_name,
            ccu.table_name AS referenced_table_name,
            ccu.column_name AS referenced_column_name,
            kcu.constraint_name AS constraint_name,
            kcu.ordinal_position AS ordinal_position
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
            ON kcu.constraint_schema = tc.constraint_schema
            AND kcu.constraint_name = tc.constraint_name
            AND kcu.table_name = tc.table_name
        JOIN information_schema.constraint_column_usage ccu
            ON ccu.constraint_schema = tc.constraint_schema
            AND ccu.constraint_name = tc.constraint_name
        WHERE tc.table_schema = :schema
          AND tc.constraint_type = 'FOREIGN KEY'
          AND (
                tc.table_name IN :tables
                OR ccu.table_name IN :tables
          )
        ORDER BY kcu.constraint_name, kcu.ordinal_position
        """
    )


def _fetch(engine: Any, query: Any, params: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    with engine.connect() as pool_conn:
        result = pool_conn.execute(query, dict(params))
        rows = result.mappings().all()
    return [dict(row) for row in rows]


def _assemble_slice(
    requested: list[str],
    column_rows: Sequence[Mapping[str, Any]],
    key_rows: Sequence[Mapping[str, Any]],
    fk_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    live_by_canon: dict[str, str] = {
        catalog_ident(table): bare_ident(table) or table for table in requested
    }
    columns: dict[str, list[dict[str, Any]]] = {}

    for row in column_rows:
        table = _row_str(row, "table_name", "TABLE_NAME")
        col = _row_str(row, "column_name", "COLUMN_NAME")
        if not table or not col:
            continue
        key = catalog_ident(table)
        if key not in live_by_canon:
            continue
        live_by_canon[key] = table
        column_key = _row_str(row, "column_key", "COLUMN_KEY").upper()
        columns.setdefault(table, []).append({
            "name": col,
            "type": _row_str(row, "data_type", "COLUMN_TYPE", "DATA_TYPE") or "VARCHAR(255)",
            "nullable": _row_str(row, "is_nullable", "IS_NULLABLE").upper() == "YES",
            "is_primary_key": column_key == "PRI",
            "is_unique": column_key in {"PRI", "UNI"},
            "comment": _row_str(row, "column_comment", "COLUMN_COMMENT") or None,
            "object_type": _row_str(row, "object_type", "TABLE_TYPE") or "BASE TABLE",
            "table_comment": _row_str(row, "table_comment", "TABLE_COMMENT") or None,
        })

    pks, unique = _group_keys(key_rows, live_by_canon)
    for table, col_rows in columns.items():
        if table not in pks:
            inferred = [c["name"] for c in col_rows if c.get("is_primary_key")]
            if inferred:
                pks[table] = inferred
        if table not in unique:
            singles = [
                [c["name"]]
                for c in col_rows
                if c.get("is_unique") and not c.get("is_primary_key")
            ]
            if singles:
                unique[table] = singles

    fks = _group_fks(fk_rows, live_by_canon)
    return {"columns": columns, "pks": pks, "unique": unique, "fks": fks}


def _group_keys(
    rows: Sequence[Mapping[str, Any]],
    live_by_canon: Mapping[str, str],
) -> tuple[dict[str, list[str]], dict[str, list[list[str]]]]:
    pk_groups: dict[tuple[str, str], list[str]] = {}
    uq_groups: dict[tuple[str, str], list[str]] = {}
    for row in rows:
        raw_table = _row_str(row, "table_name", "TABLE_NAME")
        col = _row_str(row, "column_name", "COLUMN_NAME")
        constraint = _row_str(row, "constraint_name", "CONSTRAINT_NAME")
        ctype = _row_str(row, "constraint_type", "CONSTRAINT_TYPE").upper()
        table = live_by_canon.get(catalog_ident(raw_table))
        if not table or not col:
            continue
        key = (table, constraint or col)
        if ctype in _PK_TYPES:
            group = pk_groups.setdefault(key, [])
            if col not in group:
                group.append(col)
        elif ctype in _UNIQUE_TYPES:
            group = uq_groups.setdefault(key, [])
            if col not in group:
                group.append(col)

    pks: dict[str, list[str]] = {}
    for (table, _), cols in pk_groups.items():
        pks[table] = cols
    unique: dict[str, list[list[str]]] = defaultdict(list)
    for (table, _), cols in uq_groups.items():
        unique[table].append(cols)
    return pks, dict(unique)


def _group_fks(
    rows: Sequence[Mapping[str, Any]],
    live_by_canon: Mapping[str, str],
) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        left_raw = _row_str(row, "table_name", "TABLE_NAME")
        right_raw = _row_str(row, "referenced_table_name", "REFERENCED_TABLE_NAME")
        left = live_by_canon.get(catalog_ident(left_raw))
        right = live_by_canon.get(catalog_ident(right_raw))
        if not left or not right:
            continue
        left_col = _row_str(row, "column_name", "COLUMN_NAME")
        right_col = _row_str(row, "referenced_column_name", "REFERENCED_COLUMN_NAME")
        constraint = _row_str(row, "constraint_name", "CONSTRAINT_NAME")
        key = (left, constraint)
        group = groups.setdefault(
            key,
            {
                "constraint_name": constraint or None,
                "left_table": left,
                "left_columns": [],
                "right_table": right,
                "right_columns": [],
            },
        )
        if left_col and left_col not in group["left_columns"]:
            group["left_columns"].append(left_col)
        if right_col and right_col not in group["right_columns"]:
            group["right_columns"].append(right_col)
    return list(groups.values())


# ── catalog assembly ──────────────────────────────────────────────────────────


def _resolve_identity(
    identity: CatalogIdentity | None,
    *,
    schema_fp: str,
    graph_version: str,
    company_code: str,
    connection_id: int,
    user_id: Optional[int],
    dialect: str,
    rbac_scope_hash: str,
) -> CatalogIdentity:
    if identity is None:
        return CatalogIdentity(
            company_code=company_code,
            connection_id=connection_id,
            user_id=user_id,
            dialect=dialect,
            schema_version=schema_fp,
            rbac_scope_hash=rbac_scope_hash,
            graph_version=graph_version,
        )
    updates: dict[str, Any] = {}
    if schema_fp:
        updates["schema_version"] = schema_fp
    if graph_version:
        updates["graph_version"] = graph_version
    return identity.model_copy(update=updates) if updates else identity


def _kb_overlay_index(kb_columns: Sequence[Any] | None) -> dict[tuple[str, str], dict[str, Any]]:
    overlay: dict[tuple[str, str], dict[str, Any]] = {}
    for row in kb_columns or ():
        table = catalog_ident(_field(row, "table"))
        column = catalog_ident(_field(row, "column"))
        if not table or not column:
            continue
        currency = _field(row, "currency_like")
        fp = _field(row, "fingerprint")
        if not isinstance(fp, dict):
            fp = {}
        nr = fp.get("numeric_range")
        payload = {
            "role": _field(row, "role"),
            "aggregation": _field(row, "aggregation"),
            "semantic_label": _field(row, "semantic_label"),
            "currency_like": None if currency is None else bool(currency),
            "description": _field(row, "description"),
            "fingerprint": fp or None,
            "distinct_count": fp.get("distinct_count"),
            "numeric_range": [nr[0], nr[1]] if isinstance(nr, (list, tuple)) and len(nr) == 2 else None,
            "numeric_avg": fp.get("numeric_avg"),
            "sample_values": fp.get("sample_values"),
        }
        overlay[(table, column)] = payload
        overlay[(table, alnum_ident(_field(row, "column")))] = payload
    return overlay


def _overlay_for(
    overlay: Mapping[tuple[str, str], dict[str, Any]],
    table: str,
    column: str,
) -> dict[str, Any]:
    table_key = catalog_ident(table)
    return (
        overlay.get((table_key, catalog_ident(column)))
        or overlay.get((table_key, alnum_ident(column)))
        or {}
    )


def _foreign_keys_in_slice(
    raw_fks: Sequence[Any],
    tables: Mapping[str, CatalogTable],
) -> list[ForeignKeySpec]:
    out: list[ForeignKeySpec] = []
    for fk in raw_fks:
        if isinstance(fk, ForeignKeySpec):
            left, right = fk.left_table, fk.right_table
            left_cols, right_cols = list(fk.left_columns), list(fk.right_columns)
            constraint = fk.constraint_name
        elif isinstance(fk, Mapping):
            left = str(fk.get("left_table") or "")
            right = str(fk.get("right_table") or "")
            left_cols = [str(c) for c in (fk.get("left_columns") or []) if c]
            right_cols = [str(c) for c in (fk.get("right_columns") or []) if c]
            constraint = fk.get("constraint_name")
        else:
            continue
        if catalog_ident(left) not in tables or catalog_ident(right) not in tables:
            continue
        if not left_cols or not right_cols:
            continue
        out.append(
            ForeignKeySpec(
                constraint_name=str(constraint) if constraint else None,
                left_table=left,
                left_columns=left_cols,
                right_table=right,
                right_columns=right_cols,
            )
        )
    return out


def _dedupe_tables(tables: Sequence[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for name in tables:
        trimmed = str(name or "").strip()
        if not trimmed:
            continue
        normalized = qualified_ident(trimmed) or bare_ident(trimmed) or trimmed
        key = normalized
        if key in seen:
            continue
        seen.add(key)
        out.append(normalized)
    return out


def _dedupe_bare_tables(tables: Sequence[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for table in tables:
        bare = bare_ident(table)
        key = canon_ident(bare)
        if bare and key not in seen:
            seen.add(key)
            out.append(bare)
    return out


def _row_str(row: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        if key in row and row[key] is not None:
            return str(row[key])
        lower = key.lower()
        for actual, value in row.items():
            if str(actual).lower() == lower and value is not None:
                return str(value)
    return ""


def _field(obj: Any, name: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _optional_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    text_value = str(value).strip()
    return text_value or None
