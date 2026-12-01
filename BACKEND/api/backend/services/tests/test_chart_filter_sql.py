"""Regression tests for the chart-filter SQL construction.

`POST /charts/filter` used to execute a client-supplied `sql_query` verbatim
(inside a subquery wrapper) and interpolated `filter_key` as a raw
identifier. These tests pin the guards that close both holes.
"""
from __future__ import annotations

import pytest

from services.chart_filter_sql import (
    ChartFilterSqlError,
    build_chart_filter_statement,
    build_filter_sql,
    quote_column,
    validate_base_query,
    validate_filter_column,
)


# --- base query validation ------------------------------------------------

@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; DROP TABLE users",
        "DROP TABLE users",
        "DELETE FROM orders",
        "UPDATE orders SET total = 0",
        "INSERT INTO orders (id) VALUES (1)",
        "SELECT * FROM orders; SELECT * FROM secrets",
        "CREATE TABLE t (a int)",
        "TRUNCATE TABLE orders",
        "SELECT pg_sleep(10)",
    ],
)
def test_write_and_stacked_statements_are_rejected(sql):
    with pytest.raises(ChartFilterSqlError):
        validate_base_query(sql, dialect="postgresql")


@pytest.mark.parametrize("sql", ["", "   ", None])
def test_empty_query_is_rejected(sql):
    with pytest.raises(ChartFilterSqlError):
        validate_base_query(sql, dialect="postgresql")


def test_plain_select_is_accepted():
    assert validate_base_query("SELECT * FROM orders", dialect="postgresql")


def test_with_cte_select_is_accepted():
    sql = "WITH recent AS (SELECT id FROM orders) SELECT * FROM recent"
    assert validate_base_query(sql, dialect="postgresql")


# --- identifier validation ------------------------------------------------

@pytest.mark.parametrize(
    "column",
    [
        "x` = 1 OR 1=1 --",
        'x" = 1 OR 1=1 --',
        "a) OR (1=1",
        "a; DROP TABLE users",
        "a,b",
        "a(b)",
        "a--b",
        "",
        "   ",
    ],
)
def test_unsafe_identifiers_are_rejected(column):
    with pytest.raises(ChartFilterSqlError):
        validate_filter_column(column)


@pytest.mark.parametrize("column", ["total", "order_date", "net revenue", "a.b"])
def test_plain_identifiers_are_accepted(column):
    assert validate_filter_column(column) == column.strip()


def test_quote_column_escapes_quotes():
    assert quote_column('a"b', "postgresql") == '"a""b"'
    assert quote_column("a`b", "mysql") == "`a``b`"


# --- statement construction ------------------------------------------------

def test_filter_statement_is_read_only_and_quotes_the_value():
    sql, column, value = build_chart_filter_statement(
        sql_query="SELECT total FROM orders",
        filter_key="region",
        filter_value="EMEA",
        dialect="postgresql",
    )
    assert sql == "SELECT * FROM (SELECT total FROM orders) AS _filtered_q WHERE \"region\" = 'EMEA'"
    assert column == "region"
    assert value == "EMEA"


def test_value_with_quote_does_not_break_the_statement():
    sql, _c, value = build_chart_filter_statement(
        sql_query="SELECT name FROM customers",
        filter_key="name",
        filter_value="O'Brien",
        dialect="mysql",
    )
    # The quote is doubled, so the literal cannot be closed early.
    assert "'O''Brien'" in sql
    assert value == "O'Brien"


def test_value_cannot_inject_sql():
    """A value that tries to close the literal must stay inside it."""
    sql, _c, _v = build_chart_filter_statement(
        sql_query="SELECT name FROM customers",
        filter_key="name",
        filter_value="x' OR '1'='1",
        dialect="postgresql",
    )
    assert "'x'' OR ''1''=''1'" in sql
    # The statement must still be a single read-only query.
    from services.sql_guardrails import validate_read_only_sql

    assert validate_read_only_sql(sql, dialect="postgresql")["valid"]


def test_mysql_backslash_in_value_is_escaped():
    sql, _c, _v = build_chart_filter_statement(
        sql_query="SELECT name FROM customers",
        filter_key="name",
        filter_value="back\\slash",
        dialect="mysql",
    )
    assert "back\\\\slash" in sql


def test_month_value_cannot_inject_sql():
    """The month path used to interpolate the value unescaped."""
    sql, _c, _v = build_chart_filter_statement(
        sql_query="SELECT order_date FROM orders",
        filter_key="order_date",
        filter_value="Apr' OR '1'='1",
        filter_type="month",
        dialect="mysql",
    )
    assert "'Apr'' OR ''1''=''1'" in sql
    from services.sql_guardrails import validate_read_only_sql

    assert validate_read_only_sql(sql, dialect="mysql")["valid"]


def test_destructive_base_query_never_reaches_the_statement():
    with pytest.raises(ChartFilterSqlError):
        build_chart_filter_statement(
            sql_query="SELECT 1; DROP TABLE users",
            filter_key="region",
            filter_value="EMEA",
            dialect="postgresql",
        )


def test_unsupported_filter_type_is_rejected():
    with pytest.raises(ChartFilterSqlError):
        build_filter_sql(
            base_sql="SELECT 1 FROM t",
            column="a",
            value="b",
            filter_type="drop_table",
            dialect="postgresql",
        )


def test_month_filter_uses_dialect_formatting():
    sql, _c, _v = build_chart_filter_statement(
        sql_query="SELECT order_date FROM orders",
        filter_key="order_date",
        filter_value="2025-04",
        filter_type="month",
        dialect="postgresql",
    )
    assert "TO_CHAR" in sql
    assert "'04'" in sql


def test_preformatted_month_filter_uses_plain_equality():
    sql, _c, _v = build_chart_filter_statement(
        sql_query="SELECT month FROM orders",
        filter_key="month",
        filter_value="04",
        filter_type="month",
        dialect="mysql",
        preformatted_month=True,
    )
    assert "strftime" not in sql
    assert "SUBSTRING" in sql
    assert sql.endswith("'04'")
