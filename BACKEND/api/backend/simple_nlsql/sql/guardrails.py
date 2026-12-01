"""Safety checks for LLM-generated SQL against a published MetaKB catalog."""

from __future__ import annotations

import re
from typing import Iterable

import sqlglot
from sqlglot import exp

from services.sql_guardrails import (
    _normalize_table_name,
    _sqlglot_dialect,
    validate_sql_columns,
    validate_sql_query,
    validate_sql_table_scope,
)

_DEFAULT_ROW_LIMIT = 1000


class SqlGuardrailError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "sql_rejected",
        unknown_columns: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.user_message = message
        self.unknown_columns = list(unknown_columns or [])


def _normalize_dialect(db_type: str) -> str:
    lowered = str(db_type or "mysql").strip().lower()
    if lowered == "postgresql":
        return "postgresql"
    return "mysql"


def _schema_column_sets(column_context: dict[str, list[str]]) -> dict[str, set[str]]:
    schema: dict[str, set[str]] = {}
    for table, cols in (column_context or {}).items():
        if not table or not cols:
            continue
        col_set = {_normalize_table_name(c) for c in cols if str(c or "").strip()}
        for key in (
            str(table).strip(),
            _normalize_table_name(table),
            str(table).rsplit(".", 1)[-1].strip().lower(),
        ):
            if key:
                schema.setdefault(key, set()).update(col_set)
    return schema


def _physical_keys_for_table(table: exp.Table) -> set[str]:
    physical: set[str] = set()
    name = _normalize_table_name(table.name or "")
    if name:
        physical.add(name)
    db = str(table.db or "").strip()
    if db and name:
        physical.add(_normalize_table_name(f"{db}.{name}"))
    return physical


def _register_table_source(
    source: exp.Expression,
    alias_map: dict[str, set[str]],
    physical_tables: set[str],
) -> None:
    node = source
    alias: str | None = None
    if isinstance(source, exp.Alias):
        alias = str(source.alias or "").strip() or None
        node = source.this
    if not isinstance(node, exp.Table):
        return
    if not alias:
        alias = str(getattr(node, "alias", None) or "").strip() or None
    keys = _physical_keys_for_table(node)
    if not keys:
        return
    physical_tables.update(keys)
    table_name = _normalize_table_name(node.name or "")
    if alias:
        alias_map[_normalize_table_name(alias)] = keys
    if table_name:
        alias_map[table_name] = keys
    for key in keys:
        alias_map[_normalize_table_name(key)] = keys


def _column_in_order_or_group(node: exp.Column) -> bool:
    parent = node.parent
    while parent is not None:
        if isinstance(parent, (exp.Order, exp.Group)):
            return True
        if isinstance(parent, exp.Select):
            return False
        parent = parent.parent
    return False


def _select_output_aliases(select: exp.Select) -> set[str]:
    """Column names produced by this SELECT (AS aliases and bare identifiers)."""
    aliases: set[str] = set()
    for expr in select.expressions or []:
        if isinstance(expr, exp.Alias):
            name = str(expr.alias or "").strip()
            if name:
                aliases.add(_normalize_table_name(name))
        elif isinstance(expr, exp.Column) and expr.name:
            aliases.add(_normalize_table_name(str(expr.name)))
    return aliases


def _select_scope(select: exp.Select) -> tuple[dict[str, set[str]], set[str]]:
    """Map SQL aliases (g, gt, …) and table names to physical catalog keys."""
    alias_map: dict[str, set[str]] = {}
    physical_tables: set[str] = set()
    from_clause = select.args.get("from_") or select.args.get("from")
    if from_clause is not None:
        if from_clause.this is not None:
            _register_table_source(from_clause.this, alias_map, physical_tables)
        for source in from_clause.expressions or []:
            _register_table_source(source, alias_map, physical_tables)
    for join in select.args.get("joins") or []:
        if join.this is not None:
            _register_table_source(join.this, alias_map, physical_tables)
    return alias_map, physical_tables


def _cols_for_physical_keys(table_keys: Iterable[str], schema: dict[str, set[str]]) -> set[str]:
    cols: set[str] = set()
    for table_key in table_keys:
        direct = schema.get(_normalize_table_name(table_key), set())
        if direct:
            cols.update(direct)
            continue
        bare = str(table_key).rsplit(".", 1)[-1]
        cols.update(schema.get(_normalize_table_name(bare), set()))
    return cols


def _column_allowed(
    *,
    col_name: str,
    table_ref: str | None,
    alias_map: dict[str, set[str]],
    physical_tables: set[str],
    schema: dict[str, set[str]],
) -> bool:
    normalized_col = _normalize_table_name(col_name)
    if not normalized_col:
        return True

    if table_ref:
        keys = alias_map.get(_normalize_table_name(table_ref), set())
        if not keys:
            keys = {_normalize_table_name(table_ref)}
        return normalized_col in _cols_for_physical_keys(keys, schema)

    if physical_tables:
        return normalized_col in _cols_for_physical_keys(physical_tables, schema)

    return any(normalized_col in cols for cols in schema.values())


def _validate_columns_against_from_scope(
    sql: str,
    column_context: dict[str, list[str]],
    dialect: str,
) -> list[str]:
    """Reject unqualified columns that exist on other tables but not the FROM scope."""
    schema = _schema_column_sets(column_context)
    if not schema:
        return []
    try:
        parsed = sqlglot.parse_one(sql, read=_sqlglot_dialect(dialect))
    except Exception:
        return []

    unknown: list[str] = []
    for select in parsed.find_all(exp.Select):
        alias_map, physical_tables = _select_scope(select)
        output_aliases = _select_output_aliases(select)
        for node in select.walk():
            if not isinstance(node, exp.Column):
                continue
            if isinstance(node.parent, exp.Func) and node.parent.name and node is node.parent.this:
                continue
            col_name = str(node.name or "")
            table_ref = str(node.table or "") if node.table else None
            normalized_col = _normalize_table_name(col_name)
            if (
                not table_ref
                and normalized_col in output_aliases
                and _column_in_order_or_group(node)
            ):
                continue
            if _column_allowed(
                col_name=col_name,
                table_ref=table_ref,
                alias_map=alias_map,
                physical_tables=physical_tables,
                schema=schema,
            ):
                continue
            label = f"{table_ref}.{col_name}" if table_ref else col_name
            unknown.append(label)
    return sorted(set(unknown))


def _ensure_row_limit(sql: str, *, max_rows: int = _DEFAULT_ROW_LIMIT) -> str:
    text = str(sql or "").strip().rstrip(";")
    if not text:
        return text
    if re.search(r"\blimit\s+\d+", text, re.IGNORECASE):
        return text
    return f"{text}\nLIMIT {max_rows}"


def validate_sql_plan(
    sql: str,
    *,
    available_tables: list[str],
    column_context: dict[str, list[str]],
    dialect: str,
    authorized_tables: list[str] | None = None,
) -> str:
    cleaned = str(sql or "").strip()
    if not cleaned:
        raise SqlGuardrailError("A SQL query is required.")

    cleaned = _ensure_row_limit(cleaned)

    check = validate_sql_query(cleaned, available_tables, dialect=dialect)
    if not check.get("valid"):
        suggestion = str(check.get("suggestion") or "").strip()
        error = str(check.get("error") or "Query failed validation")
        message = error if not suggestion else f"{error} {suggestion}"
        raise SqlGuardrailError(message)

    scope_tables = authorized_tables if authorized_tables else available_tables
    scope_errors = validate_sql_table_scope(cleaned, scope_tables, dialect=dialect)
    if scope_errors:
        raise SqlGuardrailError(scope_errors[0])

    column_errors = validate_sql_columns(cleaned, column_context, dialect=dialect)
    scoped_errors = _validate_columns_against_from_scope(cleaned, column_context, dialect)
    merged = sorted(set(column_errors) | set(scoped_errors))
    if merged:
        raise SqlGuardrailError(
            _unknown_column_message(merged, cleaned, column_context, dialect),
            code="unknown_column",
            unknown_columns=merged,
        )

    return cleaned


def _unknown_column_message(
    unknown: list[str],
    sql: str,
    column_context: dict[str, list[str]],
    dialect: str,
) -> str:
    cols = ", ".join(unknown[:5])
    hint = build_unknown_column_repair_hint(sql, unknown, column_context, dialect)
    if hint:
        return (
            f"I couldn't use column(s) {cols} on the table in your query. {hint}"
        )
    return (
        f"I couldn't use column(s) {cols}. Use only column names from the schema catalog."
    )


def build_unknown_column_repair_hint(
    sql: str,
    unknown_columns: list[str],
    column_context: dict[str, list[str]],
    dialect: str,
) -> str:
    """Short hint for planner retry: valid columns on the queried table(s)."""
    try:
        parsed = sqlglot.parse_one(sql, read=_sqlglot_dialect(dialect))
    except Exception:
        return ""

    schema = _schema_column_sets(column_context)
    hints: list[str] = []
    for select in parsed.find_all(exp.Select):
        _alias_map, physical_tables = _select_scope(select)
        for table_key in sorted(physical_tables):
            cols = sorted(schema.get(_normalize_table_name(table_key), set()))
            if not cols:
                bare = table_key.rsplit(".", 1)[-1]
                cols = sorted(schema.get(_normalize_table_name(bare), set()))
            if not cols:
                continue
            type_like = [c for c in cols if "type" in c or "category" in c or "name" in c]
            sample = type_like[:8] if type_like else cols[:12]
            hints.append(f"`{table_key}` columns you can use: {', '.join(sample)}")
    if not hints:
        return ""
    return (
        "Use only catalog columns; join related tables via catalog foreign keys when needed. "
        + " ".join(hints[:2])
    )
