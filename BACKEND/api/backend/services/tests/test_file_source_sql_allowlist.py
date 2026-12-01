"""Regression tests: the file-source SQL allowlist must not be bypassable.

`normalize_safe_select_sql` guards the DuckDB file-source execution path.
It checked the referenced tables with a regex over `FROM <identifier>`, which
only matches a bare identifier.

DuckDB resolves `FROM '/tmp/x.csv'` as a table -- a quoted path. The regex
found no relation at all, the allowlist check was skipped, and the query
ran: the file was read from disk even though it was not a registered table.
A file path is an identifier to the database, so the check has to parse the
statement rather than pattern-match it.
"""
from __future__ import annotations

import pytest

from services.file_ingestion.query import normalize_safe_select_sql

ALLOWED = ["orders"]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM '/tmp/secret.csv'",
        'SELECT * FROM "/tmp/secret.csv"',
        "SELECT * FROM '/etc/passwd'",
        "SELECT * FROM './local.csv'",
        "SELECT * FROM read_csv('/tmp/secret.csv')",
        "SELECT * FROM read_parquet('/tmp/secret.parquet')",
        "SELECT * FROM (SELECT 1)",
        "SELECT * FROM '/tmp/secret.csv' JOIN orders ON 1=1",
    ],
)
def test_paths_and_expressions_are_rejected(sql):
    with pytest.raises(ValueError):
        normalize_safe_select_sql(
            sql, allowed_table_names=ALLOWED, row_limit=100
        )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM orders",
        "SELECT id, total FROM orders LIMIT 5",
        "SELECT * FROM orders JOIN customers ON orders.customer_id = customers.id",
        "WITH t AS (SELECT * FROM orders) SELECT * FROM t",
    ],
)
def test_registered_tables_still_work(sql):
    out = normalize_safe_select_sql(
        sql, allowed_table_names=["orders", "customers"], row_limit=100
    )
    assert out


def test_an_unregistered_bare_table_is_rejected():
    with pytest.raises(ValueError):
        normalize_safe_select_sql(
            "SELECT * FROM secrets", allowed_table_names=ALLOWED, row_limit=100
        )


def test_a_quoted_path_does_not_slip_through_the_allowlist():
    """The exact bypass: a quoted path produced no regex match at all."""
    with pytest.raises(ValueError) as exc:
        normalize_safe_select_sql(
            "SELECT * FROM '/tmp/audit_probe.csv'",
            allowed_table_names=ALLOWED,
            row_limit=100,
        )
    assert "path" in str(exc.value).lower() or "table" in str(exc.value).lower()


def test_multiple_statements_are_rejected():
    with pytest.raises(ValueError):
        normalize_safe_select_sql(
            "SELECT * FROM orders; DROP TABLE orders",
            allowed_table_names=ALLOWED,
            row_limit=100,
        )


def test_the_row_limit_is_applied():
    out = normalize_safe_select_sql(
        "SELECT * FROM orders", allowed_table_names=ALLOWED, row_limit=42
    )
    assert out.rstrip().endswith("LIMIT 42")


def test_an_existing_limit_is_kept():
    out = normalize_safe_select_sql(
        "SELECT * FROM orders LIMIT 5", allowed_table_names=ALLOWED, row_limit=42
    )
    assert "LIMIT 5" in out
    assert "LIMIT 42" not in out
