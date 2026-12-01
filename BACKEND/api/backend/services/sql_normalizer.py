"""Deterministic SQL reference normalization for LLM-generated queries."""

from __future__ import annotations

from collections import defaultdict

import sqlglot
from sqlglot import exp

from services.sql_guardrails import _normalize_table_name, _sqlglot_dialect

ALIAS_OUT_OF_SCOPE = "ALIAS_OUT_OF_SCOPE"


def _table_physical_name(table: exp.Table) -> str:
    return _normalize_table_name(table.name or "")


def _table_scope_name(table: exp.Table) -> str:
    return _normalize_table_name(table.alias_or_name or table.name or "")


def _register_table_source(
    source: exp.Expression,
    *,
    alias_counts: dict[str, list[str]],
    valid_qualifiers: set[str],
) -> None:
    node = source
    wrapper_alias: str | None = None
    if isinstance(source, exp.Alias):
        wrapper_alias = _normalize_table_name(source.alias or "")
        node = source.this

    if isinstance(node, exp.Table):
        physical = _table_physical_name(node)
        scope_name = _table_scope_name(node)
        if wrapper_alias:
            valid_qualifiers.add(wrapper_alias)
            if physical:
                alias_counts[physical].append(wrapper_alias)
            return
        if not physical:
            return
        if scope_name != physical:
            valid_qualifiers.add(scope_name)
            alias_counts[physical].append(scope_name)
        else:
            valid_qualifiers.add(physical)
        return

    if isinstance(node, exp.Subquery):
        alias = wrapper_alias or _normalize_table_name(getattr(node, "alias", "") or "")
        if alias:
            valid_qualifiers.add(alias)


def _select_scope_maps(select: exp.Select) -> tuple[dict[str, str], set[str]]:
    """Map uniquely shadowed physical tables to aliases and collect valid qualifiers."""
    alias_counts: dict[str, list[str]] = defaultdict(list)
    valid_qualifiers: set[str] = set()

    from_clause = select.args.get("from_") or select.args.get("from")
    if from_clause is not None:
        if from_clause.this is not None:
            _register_table_source(
                from_clause.this,
                alias_counts=alias_counts,
                valid_qualifiers=valid_qualifiers,
            )
        for source in from_clause.expressions or []:
            _register_table_source(
                source,
                alias_counts=alias_counts,
                valid_qualifiers=valid_qualifiers,
            )

    for join in select.args.get("joins") or []:
        if join.this is not None:
            _register_table_source(
                join.this,
                alias_counts=alias_counts,
                valid_qualifiers=valid_qualifiers,
            )

    shadowed: dict[str, str] = {}
    for physical, aliases in alias_counts.items():
        unique_aliases = list(dict.fromkeys(aliases))
        if len(unique_aliases) == 1:
            shadowed[physical] = unique_aliases[0]

    return shadowed, valid_qualifiers


def _select_for_column(column: exp.Column) -> exp.Select | None:
    parent = column.parent
    while parent is not None:
        if isinstance(parent, exp.Select):
            return parent
        parent = parent.parent
    return None


def _parse_sql(sql: str, dialect: str) -> exp.Expression:
    return sqlglot.parse_one(sql, read=_sqlglot_dialect(dialect))


def normalize_sql_join_qualifiers(sql: str, dialect: str = "mysql") -> str:
    """Rewrite shadowed physical table qualifiers to their in-scope aliases."""
    cleaned = (sql or "").strip()
    if not cleaned:
        return cleaned

    try:
        parsed = _parse_sql(cleaned, dialect)
    except Exception:
        return cleaned

    changed = False
    for select in parsed.find_all(exp.Select):
        shadowed, _valid = _select_scope_maps(select)
        if not shadowed:
            continue
        for column in select.find_all(exp.Column):
            if _select_for_column(column) is not select:
                continue
            qualifier = _normalize_table_name(column.table or "")
            if not qualifier:
                continue
            replacement = shadowed.get(qualifier)
            if not replacement:
                continue
            column.set("table", exp.to_identifier(replacement))
            changed = True

    if not changed:
        return cleaned
    return parsed.sql(dialect=_sqlglot_dialect(dialect), pretty=False)


def validate_sql_alias_scope(sql: str, dialect: str = "mysql") -> list[str]:
    """Return machine-readable alias-scope errors (ALIAS_OUT_OF_SCOPE)."""
    cleaned = (sql or "").strip()
    if not cleaned:
        return []

    try:
        parsed = _parse_sql(cleaned, dialect)
    except Exception:
        return []

    errors: list[str] = []
    seen: set[str] = set()
    for select in parsed.find_all(exp.Select):
        shadowed, valid_qualifiers = _select_scope_maps(select)
        if not valid_qualifiers:
            continue
        for column in select.find_all(exp.Column):
            if _select_for_column(column) is not select:
                continue
            raw_qualifier = str(column.table or "").strip()
            if not raw_qualifier:
                continue
            qualifier = _normalize_table_name(raw_qualifier)
            if qualifier in valid_qualifiers:
                continue
            if qualifier in shadowed:
                message = (
                    f"{ALIAS_OUT_OF_SCOPE}: qualifier `{raw_qualifier}` is shadowed in this "
                    f"scope; use `{shadowed[qualifier]}` instead."
                )
            else:
                message = (
                    f"{ALIAS_OUT_OF_SCOPE}: qualifier `{raw_qualifier}` is not defined in this "
                    f"query scope."
                )
            if message in seen:
                continue
            seen.add(message)
            errors.append(message)
    return errors
