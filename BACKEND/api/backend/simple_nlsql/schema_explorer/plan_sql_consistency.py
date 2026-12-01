"""Deterministic plan–SQL consistency checks before validator/execution."""

from __future__ import annotations

import re
from typing import Any

import sqlglot
from sqlglot import exp

from simple_nlsql.schema_explorer.table_names import (
    bare_name,
    normalize_table_name,
    table_in_collection,
    table_names_equivalent,
)

_ROW_COUNT_METRIC_ALIASES = frozenset({"", "*", "count(*)", "count_star"})


def _normalize_metric_column(metric_column: str) -> str:
    """Map row-count aliases to empty string (schema-agnostic)."""
    lowered = (metric_column or "").strip().lower()
    if lowered in _ROW_COUNT_METRIC_ALIASES:
        return ""
    return (metric_column or "").strip()


def _is_row_count_metric(metric_column: str) -> bool:
    return _normalize_metric_column(metric_column) == ""


def _sqlglot_qualified_table_name(table: exp.Table) -> str:
    catalog = normalize_table_name(table.catalog or "")
    db = normalize_table_name(table.db or "")
    name = normalize_table_name(table.name or "")
    if catalog and db and name:
        return f"{catalog}.{db}.{name}"
    if db and name:
        return f"{db}.{name}"
    return name


def _table_aliases(sql: str, dialect: str = "mysql") -> dict[str, str]:
    aliases: dict[str, str] = {}
    if not (sql or "").strip():
        return aliases
    try:
        parsed = sqlglot.parse_one(sql, read=dialect)
    except Exception:
        return _table_aliases_regex(sql)
    for table in parsed.find_all(exp.Table):
        bare = normalize_table_name(table.name or "")
        qualified = _sqlglot_qualified_table_name(table)
        canonical = qualified or bare
        if not bare:
            continue
        aliases[bare] = canonical
        if qualified and qualified != bare:
            aliases[qualified] = canonical
        alias = normalize_table_name(table.alias_or_name or "")
        if alias and alias not in {bare, qualified}:
            aliases[alias] = canonical
    return aliases


def _table_aliases_regex(sql: str) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for match in re.finditer(
        r"(?is)\b(?:from|join)\s+"
        r"(?:`?([a-zA-Z_][a-zA-Z0-9_]*)`?\.)?"
        r"`?([a-zA-Z_][a-zA-Z0-9_]*)`?"
        r"(?:\s+(?:as\s+)?`?([a-zA-Z_][a-zA-Z0-9_]*)`?)?",
        sql or "",
    ):
        schema = normalize_table_name(match.group(1) or "")
        table = normalize_table_name(match.group(2) or "")
        alias = normalize_table_name(match.group(3) or "")
        canonical = f"{schema}.{table}" if schema else table
        if not table:
            continue
        aliases[table] = canonical
        if canonical != table:
            aliases[canonical] = canonical
        if alias and alias not in {table, canonical}:
            aliases[alias] = canonical
    return aliases


def _resolve_table(name: str, aliases: dict[str, str]) -> str:
    lowered = (name or "").strip("`\"").lower()
    if not lowered:
        return ""
    return aliases.get(lowered, lowered)


def _extract_tables(sql: str, dialect: str = "mysql") -> set[str]:
    aliases = _table_aliases(sql, dialect=dialect)
    return set(aliases.values())


def _extract_tables_regex(sql: str) -> set[str]:
    tables: set[str] = set()
    for match in re.finditer(
        r"(?is)\b(?:from|join)\s+"
        r"(?:`?([a-zA-Z_][a-zA-Z0-9_]*)`?\.)?"
        r"`?([a-zA-Z_][a-zA-Z0-9_]*)`?",
        sql or "",
    ):
        schema = normalize_table_name(match.group(1) or "")
        table = normalize_table_name(match.group(2) or "")
        if not table:
            continue
        tables.add(table)
        if schema:
            tables.add(f"{schema}.{table}")
    return tables


def _aggregate_sources(sql: str, dialect: str = "mysql") -> list[tuple[str, str]]:
    """Return (table_name, column_name) pairs referenced inside aggregate functions."""
    if not (sql or "").strip():
        return []
    try:
        parsed = sqlglot.parse_one(sql, read=dialect)
    except Exception:
        return _aggregate_sources_regex(sql)

    pairs: list[tuple[str, str]] = []
    for agg in parsed.find_all(exp.AggFunc):
        for column in agg.find_all(exp.Column):
            table = (column.table or "").strip("`\"").lower()
            name = (column.name or "").strip("`\"").lower()
            if table and name:
                pairs.append((table, name))
        if not list(agg.find_all(exp.Column)) and isinstance(agg, exp.Count):
            if not list(agg.find_all(exp.Distinct)):
                pairs.append(("", "*"))
    return pairs


def _aggregate_sources_regex(sql: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for match in re.finditer(
        r"(?is)\b(sum|avg|max|min|count)\s*\(\s*(?:distinct\s+)?"
        r"(?:`?([a-zA-Z_][a-zA-Z0-9_]*)`?\.)?"
        r"`?([a-zA-Z_*][a-zA-Z0-9_]*)`?",
        sql or "",
    ):
        table = (match.group(2) or "").lower()
        column = (match.group(3) or "").lower()
        pairs.append((table, column))
    return pairs


def _count_on_fact_table(
    sql: str,
    *,
    fact_table: str,
    dialect: str = "mysql",
) -> bool:
    """True when SQL contains a COUNT aggregate on the hypothesized fact table."""
    tables = _extract_tables(sql, dialect=dialect)
    if not table_in_collection(fact_table, tables):
        return False

    aliases = _table_aliases(sql, dialect=dialect)
    fact_bare = bare_name(fact_table)
    alias_targets = {bare_name(value) for value in aliases.values()}

    if not (sql or "").strip():
        return False
    try:
        parsed = sqlglot.parse_one(sql, read=dialect)
    except Exception:
        return bool(re.search(r"(?is)\bcount\s*\(", sql or ""))

    for agg in parsed.find_all(exp.Count):
        columns = list(agg.find_all(exp.Column))
        if not columns:
            return True
        for column in columns:
            table = (column.table or "").strip("`\"").lower()
            if table:
                resolved = _resolve_table(table, aliases)
                if table_names_equivalent(resolved, fact_table):
                    return True
            elif fact_bare in alias_targets:
                return True
    return False


def _metric_used_in_sql(
    sql: str,
    *,
    fact_table: str,
    metric_column: str,
    dialect: str = "mysql",
) -> bool:
    metric_column = _normalize_metric_column(metric_column)
    if _is_row_count_metric(metric_column):
        return _count_on_fact_table(sql, fact_table=fact_table, dialect=dialect)

    fact = fact_table.lower()
    metric = metric_column.lower()
    aliases = _table_aliases(sql, dialect=dialect)
    fact_bare = bare_name(fact)
    for table, column in _aggregate_sources(sql, dialect=dialect):
        resolved = _resolve_table(table, aliases) if table else fact
        if column == metric and table_names_equivalent(resolved, fact):
            return True
        if column == metric and not table and fact_bare in {bare_name(v) for v in aliases.values()}:
            return True
    return bool(
        re.search(
            rf"(?is)\b(?:sum|avg|max|min|count)\s*\([^)]*\b{re.escape(metric)}\b",
            sql,
        )
    )


def _primary_measure_table(sql: str, dialect: str = "mysql") -> str:
    aliases = _table_aliases(sql, dialect=dialect)
    pairs = _aggregate_sources(sql, dialect=dialect)
    for table, column in pairs:
        if column == "*":
            continue
        if table:
            return _resolve_table(table, aliases)
    tables = _extract_tables(sql, dialect=dialect)
    return next(iter(sorted(tables)), "")


def _excluded_pair_used(
    sql: str,
    excluded_measures: list[tuple[str, str]] | None,
    *,
    dialect: str = "mysql",
) -> tuple[str, str] | None:
    if not excluded_measures:
        return None
    aliases = _table_aliases(sql, dialect=dialect)
    pairs = _aggregate_sources(sql, dialect=dialect)
    for fact_table, metric_column in excluded_measures:
        metric_column = _normalize_metric_column(metric_column)
        if _is_row_count_metric(metric_column):
            if _count_on_fact_table(sql, fact_table=fact_table, dialect=dialect):
                return fact_table, metric_column
            continue
        metric = metric_column.lower()
        for table, column in pairs:
            resolved = _resolve_table(table, aliases) if table else fact_table.lower()
            if column == metric and table_names_equivalent(resolved, fact_table):
                return fact_table, metric_column
    return None


def check_plan_sql_consistency(
    hypothesis: dict[str, Any] | None,
    sql: str,
    *,
    dialect: str = "mysql",
    excluded_measures: list[tuple[str, str]] | None = None,
) -> list[str]:
    """Return validation error messages when SQL does not match the stated hypothesis."""
    if not hypothesis or not (sql or "").strip():
        return []

    fact_table = str(hypothesis.get("fact_table") or "").strip()
    metric_column = _normalize_metric_column(str(hypothesis.get("metric_column") or ""))
    if not fact_table:
        return []

    errors: list[str] = []
    tables = _extract_tables(sql, dialect=dialect)

    if not table_in_collection(fact_table, tables):
        errors.append(
            f"Hypothesis chose fact_table={fact_table} but it does not appear in SQL "
            f"FROM/JOIN clauses (found: {', '.join(sorted(tables)) or 'none'})."
        )

    if not _metric_used_in_sql(
        sql,
        fact_table=fact_table,
        metric_column=metric_column,
        dialect=dialect,
    ):
        metric_label = metric_column or "COUNT(*)"
        errors.append(
            f"Hypothesis metric {fact_table}.{metric_label} is not used in SQL aggregates."
        )

    primary_table = _primary_measure_table(sql, dialect=dialect)
    if primary_table and not table_names_equivalent(primary_table, fact_table):
        metric_label = metric_column or "COUNT(*)"
        errors.append(
            f"SQL uses {primary_table} but hypothesis chose "
            f"{fact_table}.{metric_label}. Rewrite SQL to match your hypothesis or "
            f"revise the hypothesis first."
        )

    excluded = _excluded_pair_used(sql, excluded_measures, dialect=dialect)
    if excluded:
        fact, metric = excluded
        label = f"{fact}.{metric}" if metric else fact
        errors.append(f"SQL aggregates from excluded measure {label}.")

    return errors
