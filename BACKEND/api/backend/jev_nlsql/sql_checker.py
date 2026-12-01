"""Deterministic SQL checker against a grounded schema slice."""

from __future__ import annotations

import re
from typing import Iterable

import sqlglot
from sqlglot import exp

from jev_nlsql.types import CatalogSnapshot, JoinEdge

_SQLGLOT_DIALECT_MAP = {
    "postgresql": "postgres",
    "postgres": "postgres",
    "mysql": "mysql",
    "mssql": "tsql",
    "tsql": "tsql",
    "sqlite": "sqlite",
}


def _normalize_name(value: str) -> str:
    return (value or "").strip().lower().replace("`", "").replace('"', "")


def _sqlglot_dialect(dialect: str) -> str:
    return _SQLGLOT_DIALECT_MAP.get((dialect or "").lower(), "mysql")


def _qualified_table_name(table: exp.Table) -> str:
    parts = [
        _normalize_name(table.catalog or ""),
        _normalize_name(table.db or ""),
        _normalize_name(table.name or ""),
    ]
    parts = [part for part in parts if part]
    return ".".join(parts) if parts else ""


def _build_alias_map(parsed: exp.Expression) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for table in parsed.find_all(exp.Table):
        canonical = _qualified_table_name(table) or _normalize_name(table.name or "")
        bare = _normalize_name(table.name or "")
        if bare:
            aliases[bare] = canonical or bare
        if canonical:
            aliases[canonical] = canonical
        alias = _normalize_name(getattr(table, "alias_or_name", "") or "")
        if alias and alias not in {bare, canonical}:
            aliases[alias] = canonical or bare
    return aliases


def _resolve_table_name(ref: str, aliases: dict[str, str], allowed_tables: set[str]) -> str | None:
    normalized = _normalize_name(ref)
    if not normalized:
        return None
    if normalized in allowed_tables:
        return normalized
    if normalized in aliases:
        resolved = aliases[normalized]
        if resolved in allowed_tables:
            return resolved
        bare = resolved.split(".")[-1]
        if bare in allowed_tables:
            return bare
    return None


def _resolve_column_ref(
    ref: str,
    aliases: dict[str, str],
    allowed_tables: set[str],
) -> tuple[str | None, str | None]:
    normalized = ref.replace("`", "").replace('"', "")
    if "." not in normalized:
        return None, _normalize_name(normalized)
    table_part, column_part = normalized.rsplit(".", 1)
    return _resolve_table_name(table_part, aliases, allowed_tables), _normalize_name(column_part)


def _predicate_key(
    left_table: str,
    left_column: str,
    right_table: str,
    right_column: str,
) -> frozenset[tuple[str, str]]:
    return frozenset(
        {
            (left_table, left_column),
            (right_table, right_column),
        }
    )


def _allowed_predicate_keys(edges: Iterable[JoinEdge]) -> set[frozenset[tuple[str, str]]]:
    keys: set[frozenset[tuple[str, str]]] = set()
    for edge in edges:
        for left_col, right_col in zip(edge.left_columns, edge.right_columns):
            keys.add(
                _predicate_key(
                    _normalize_name(edge.left_table),
                    _normalize_name(left_col),
                    _normalize_name(edge.right_table),
                    _normalize_name(right_col),
                )
            )
    return keys


def _extract_equality_predicates(
    parsed: exp.Expression,
    aliases: dict[str, str],
    allowed_tables: set[str],
) -> list[tuple[str, str, str, str]]:
    predicates: list[tuple[str, str, str, str]] = []
    for node in parsed.find_all(exp.EQ):
        left = node.left
        right = node.right
        if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
            continue
        left_table, left_column = _resolve_column_ref(left.sql(), aliases, allowed_tables)
        right_table, right_column = _resolve_column_ref(right.sql(), aliases, allowed_tables)
        if not left_column or not right_column:
            continue
        if not left_table or not right_table:
            continue
        if left_table == right_table:
            continue
        predicates.append((left_table, left_column, right_table, right_column))
    return predicates


def check_sql_against_slice(
    sql: str,
    *,
    catalog: CatalogSnapshot,
    allowed_tables: set[str],
    edges: Iterable[JoinEdge],
    dialect: str,
) -> list[str]:
    """Return validation errors. An empty list means the SQL is within the slice."""
    errors: list[str] = []
    cleaned = (sql or "").strip()
    if not cleaned:
        return ["SQL is empty."]

    sqlglot_dialect = _sqlglot_dialect(dialect)
    try:
        parsed = sqlglot.parse_one(cleaned, read=sqlglot_dialect)
    except Exception as exc:
        return [f"SQL parse error: {exc}"]

    normalized_allowed = {_normalize_name(name) for name in allowed_tables}
    aliases = _build_alias_map(parsed)

    referenced_tables: set[str] = set()
    for table in parsed.find_all(exp.Table):
        canonical = _qualified_table_name(table) or _normalize_name(table.name or "")
        bare = _normalize_name(table.name or "")
        resolved = canonical if canonical in normalized_allowed else bare
        if resolved in normalized_allowed:
            referenced_tables.add(resolved)
        elif bare in normalized_allowed:
            referenced_tables.add(bare)
        else:
            errors.append(f"Unknown table: {table.sql()}")

    for column in parsed.find_all(exp.Column):
        table_name, column_name = _resolve_column_ref(column.sql(), aliases, normalized_allowed)
        if not column_name:
            continue
        if table_name is None:
            if len(normalized_allowed) == 1:
                table_name = next(iter(normalized_allowed))
            else:
                errors.append(f"Unqualified column outside slice: {column.sql()}")
                continue
        table = catalog.tables.get(table_name)
        if table is None:
            errors.append(f"Unknown table for column: {column.sql()}")
            continue
        if column_name not in {_normalize_name(name) for name in table.columns}:
            actual_names = table.columns
            if not any(_normalize_name(name) == column_name for name in actual_names):
                errors.append(f"Unknown column: {column.sql()}")

    allowed_predicates = _allowed_predicate_keys(edges)
    if len(normalized_allowed) > 1 and allowed_predicates:
        found_predicates = _extract_equality_predicates(parsed, aliases, normalized_allowed)
        if not found_predicates:
            errors.append("Multi-table SQL is missing join predicates from the grounded slice.")
        for left_table, left_column, right_table, right_column in found_predicates:
            key = _predicate_key(left_table, left_column, right_table, right_column)
            if key not in allowed_predicates:
                errors.append(
                    "Unknown join predicate: "
                    f"{left_table}.{left_column} = {right_table}.{right_column}"
                )

    return errors


def strip_sql_fences(sql: str) -> str:
    """Remove markdown code fences from an LLM SQL response."""
    cleaned = (sql or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\n", "", cleaned)
        cleaned = re.sub(r"\n```$", "", cleaned)
    return cleaned.strip()
