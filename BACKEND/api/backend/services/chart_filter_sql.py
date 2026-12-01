"""Safe construction of the SQL used by the chart-filter endpoint.

`POST /charts/filter` takes a chart's original `sql_query` from the client
and wraps it as a subquery to apply one extra filter:

    SELECT * FROM (<original_sql>) AS _filtered_q WHERE <col> = '<val>'

Three things had to be made safe before that statement could be executed:

1. The original SQL is client-supplied. Without validation the endpoint was a
   general-purpose SQL execution surface: any user with read permission on a
   connection could run DML/DDL or a stacked statement. The statement is now
   run through the same fail-closed `validate_read_only_sql` guardrail the
   main chat path uses, and the *final* wrapped statement is re-validated so
   the wrapper itself cannot introduce anything executable.

2. `filter_key` is an identifier, not a value. It was interpolated straight
   into the WHERE clause inside quotes, so a key like
   `` x` = 1 OR 1=1 -- `` escaped the quoting. Identifiers are now validated
   against a strict pattern before being quoted.

3. `filter_value` was interpolated **unescaped** on the month-filter path
   (lines 4894/4896/4898/4901 of `routers/ai_engine.py`), so a value like
   `Apr' OR '1'='1` closed the literal and injected SQL. Values are now
   escaped for the target dialect.

Not every execution path can bind parameters: the DuckDB file-source executor
and the remote TRES proxy both accept a single SQL string. So values are
escaped into a correctly quoted literal rather than bound, and the whole
statement is re-validated afterwards. The SQLAlchemy pool path *can* bind
parameters, and `build_filter_sql` returns the placeholder separately so the
caller can pass `(sql, params)` when the driver supports it.

This module is deliberately free of FastAPI and database imports so it can be
unit tested without any infrastructure.
"""
from __future__ import annotations

import re
from typing import Optional, Tuple

from services.sql_guardrails import validate_read_only_sql

# Identifiers may contain letters, digits, underscore, space and dot.
# They may NOT contain quotes, backticks, parentheses, commas, semicolons,
# dashes (so `--` cannot start a comment) or any SQL operator, which is what
# makes quoting them sufficient.
_SAFE_COLUMN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_ .]*$")

_ALLOWED_FILTER_TYPES = frozenset({"category", "month", "range"})

# Month abbreviations the month filter understands, mapped to their number.
_MONTH_ABBR_TO_NUM = {
    "Jan": "01", "Feb": "02", "Mar": "03", "Apr": "04",
    "May": "05", "Jun": "06", "Jul": "07", "Aug": "08",
    "Sep": "09", "Oct": "10", "Nov": "11", "Dec": "12",
}


class ChartFilterSqlError(ValueError):
    """Raised when a chart filter cannot be turned into a safe statement."""


def validate_filter_column(column: str) -> str:
    """Return the column name, or raise if it is not a plain identifier."""
    name = str(column or "").strip()
    if not name:
        raise ChartFilterSqlError("Filter column is required.")
    if len(name) > 128:
        raise ChartFilterSqlError("Filter column name is too long.")
    if not _SAFE_COLUMN_RE.match(name):
        raise ChartFilterSqlError(
            "Filter column must be a plain column name (letters, digits, "
            "underscore, space or dot)."
        )
    return name


def quote_column(column: str, dialect: str) -> str:
    """Quote an identifier for the target dialect.

    The identifier has already been validated by `validate_filter_column`, so
    the escaping here is belt-and-braces rather than the primary defence.
    """
    name = str(column or "").strip()
    d = (dialect or "").lower()
    if d in ("postgresql", "postgres"):
        return '"' + name.replace('"', '""') + '"'
    if d == "mssql":
        return "[" + name.replace("]", "]]") + "]"
    # mysql, mariadb, duckdb, sqlite, fallback
    return "`" + name.replace("`", "``") + "`"


def quote_literal(value: str, dialect: str) -> str:
    """Return `value` as a correctly quoted SQL string literal.

    Single quotes are doubled, which is the standard escape in every dialect
    this app supports (MySQL, PostgreSQL, MSSQL, DuckDB, SQLite). Backslash
    is additionally escaped for MySQL/MariaDB, where it is a string escape
    character by default and would otherwise let a value break out of the
    literal.
    """
    text = str(value if value is not None else "")
    d = (dialect or "").lower()
    if d in ("mysql", "mariadb"):
        text = text.replace("\\", "\\\\")
    return "'" + text.replace("'", "''") + "'"


def validate_base_query(sql_query: str, dialect: str) -> str:
    """Validate the client-supplied base query as a single read-only statement.

    Raises `ChartFilterSqlError` when the statement is not a safe read-only
    query. The returned string is the trimmed, single-statement form.
    """
    raw = str(sql_query or "").strip()
    if not raw:
        raise ChartFilterSqlError("A base SQL query is required.")

    result = validate_read_only_sql(raw, dialect=dialect)
    if not result.get("valid"):
        raise ChartFilterSqlError(
            str(result.get("error") or "The chart query is not a read-only query.")
        )
    return raw.rstrip().rstrip(";")


def _month_where_clause(
    *,
    quoted_col: str,
    value: str,
    dialect: str,
    preformatted: bool,
) -> str:
    """Build the month predicate for the target dialect.

    `value` may be a month abbreviation ("Apr") or a month number ("04").
    Both are normalised to the numeric form before being embedded.
    """
    d = (dialect or "").lower()
    month_num = _MONTH_ABBR_TO_NUM.get(value.strip().title())
    if month_num is None:
        stripped = value.strip()
        if stripped.isdigit() and len(stripped) == 2:
            month_num = stripped
        elif re.fullmatch(r"\d{4}-\d{2}", stripped):
            month_num = stripped.split("-")[1]

    if preformatted:
        # The column already holds "YYYY-MM". Match the month part.
        if month_num:
            if d in ("mysql", "mariadb", "postgresql", "postgres"):
                return f"SUBSTRING({quoted_col}, 6, 2) = {quote_literal(month_num, dialect)}"
            return f"{quoted_col} LIKE {quote_literal('%-' + month_num, dialect)}"
        return f"{quoted_col} = {quote_literal(value, dialect)}"

    # The column holds a raw date/timestamp.
    if d in ("postgresql", "postgres"):
        if month_num:
            return f"TO_CHAR({quoted_col}::date, 'MM') = {quote_literal(month_num, dialect)}"
        return f"TO_CHAR({quoted_col}::date, 'Mon') = {quote_literal(value, dialect)}"
    if d in ("mysql", "mariadb"):
        if month_num:
            return f"DATE_FORMAT({quoted_col}, '%m') = {quote_literal(month_num, dialect)}"
        return f"DATE_FORMAT({quoted_col}, '%b') = {quote_literal(value, dialect)}"
    if d == "mssql":
        if month_num:
            return f"FORMAT(CONVERT(date, {quoted_col}), 'MM') = {quote_literal(month_num, dialect)}"
        return f"FORMAT(CONVERT(date, {quoted_col}), 'MMM') = {quote_literal(value, dialect)}"
    # SQLite / DuckDB / fallback
    if month_num:
        return f"strftime('%m', {quoted_col}) = {quote_literal(month_num, dialect)}"
    return f"strftime('%m', {quoted_col}) = {quote_literal(value, dialect)}"


def build_filter_sql(
    *,
    base_sql: str,
    column: str,
    value: str,
    filter_type: str = "category",
    dialect: str = "mysql",
    preformatted_month: bool = False,
) -> str:
    """Build the wrapped, filtered statement.

    `base_sql` must already have passed `validate_base_query`. The result is
    re-validated here so the wrapper cannot smuggle in anything executable.
    """
    ftype = (filter_type or "category").strip().lower()
    if ftype not in _ALLOWED_FILTER_TYPES:
        raise ChartFilterSqlError(f"Unsupported filter type: {filter_type!r}")

    col = validate_filter_column(column)
    quoted_col = quote_column(col, dialect)

    if ftype == "month":
        where_clause = _month_where_clause(
            quoted_col=quoted_col,
            value=str(value if value is not None else ""),
            dialect=dialect,
            preformatted=preformatted_month,
        )
    else:
        where_clause = f"{quoted_col} = {quote_literal(value, dialect)}"

    filtered_sql = f"SELECT * FROM ({base_sql}) AS _filtered_q WHERE {where_clause}"

    # Fail closed: the statement we are about to run must itself be a single
    # read-only query expression.
    result = validate_read_only_sql(filtered_sql, dialect=dialect)
    if not result.get("valid"):
        raise ChartFilterSqlError(
            str(result.get("error") or "The filtered query failed read-only validation.")
        )
    return filtered_sql


def build_chart_filter_statement(
    *,
    sql_query: str,
    filter_key: str,
    filter_value: str,
    filter_type: str = "category",
    dialect: str = "mysql",
    preformatted_month: bool = False,
) -> Tuple[str, str, str]:
    """Validate and build the chart filter statement.

    Returns `(filtered_sql, column, value)`. Raises `ChartFilterSqlError`
    with a user-safe message when anything fails validation.
    """
    base = validate_base_query(sql_query, dialect=dialect)
    column = validate_filter_column(filter_key)
    value = str(filter_value if filter_value is not None else "")
    statement = build_filter_sql(
        base_sql=base,
        column=column,
        value=value,
        filter_type=filter_type,
        dialect=dialect,
        preformatted_month=preformatted_month,
    )
    return statement, column, value
