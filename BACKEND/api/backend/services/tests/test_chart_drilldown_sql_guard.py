"""Regression tests for the LLM-generated drill-down SQL guardrail.

The chart drill-down paths used `"SELECT" in sql` as their only check before
executing the LLM's statement against the user's connection. That substring
test is trivially bypassed: "SELECT 1; DROP TABLE users" contains "SELECT"
and still stacks a write.

The drill-down SQL now goes through the same fail-closed `validate_read_only_sql`
guardrail as every other generated statement.
"""
from __future__ import annotations

import pytest

from routers.ai_engine import _validate_generated_drilldown_sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; DROP TABLE users",
        "SELECT * FROM orders; DELETE FROM orders",
        "DROP TABLE users",
        "UPDATE orders SET total = 0",
        "INSERT INTO orders (id) VALUES (1)",
        "TRUNCATE TABLE orders",
        "CREATE TABLE t (a int)",
        "",
        "   ",
    ],
)
def test_unsafe_generated_sql_is_rejected(sql):
    with pytest.raises(ValueError):
        _validate_generated_drilldown_sql(sql, dialect="postgresql")


def test_read_only_select_is_accepted():
    sql = "SELECT DATE_FORMAT(order_date, '%Y-%m') AS m, SUM(total) FROM orders GROUP BY m"
    assert _validate_generated_drilldown_sql(sql, dialect="mysql") == sql


def test_cte_select_is_accepted():
    sql = "WITH a AS (SELECT id FROM orders) SELECT COUNT(*) FROM a"
    assert _validate_generated_drilldown_sql(sql, dialect="postgresql") == sql


def test_stacked_write_after_a_select_is_rejected():
    """The exact bypass the substring check allowed."""
    with pytest.raises(ValueError):
        _validate_generated_drilldown_sql("SELECT 1; DROP TABLE users", dialect="mysql")
