"""Tests for deterministic SQL slice validation."""

from __future__ import annotations

from jev_nlsql.sql_checker import check_sql_against_slice, strip_sql_fences
from jev_nlsql.tests.catalog_fixtures import declared_fk_catalog
from jev_nlsql.types import JoinEdge


def _slice_edges():
    return [
        JoinEdge(
            left_table="employees",
            left_columns=("department_id",),
            right_table="departments",
            right_columns=("id",),
            evidence="declared",
        )
    ]


def test_checker_rejects_unknown_table():
    catalog = declared_fk_catalog()
    errors = check_sql_against_slice(
        "SELECT * FROM secret_table",
        catalog=catalog,
        allowed_tables={"employees", "departments"},
        edges=_slice_edges(),
        dialect="mysql",
    )

    assert any("Unknown table" in error for error in errors)


def test_checker_rejects_unknown_column():
    catalog = declared_fk_catalog()
    errors = check_sql_against_slice(
        "SELECT mystery_column FROM employees",
        catalog=catalog,
        allowed_tables={"employees"},
        edges=[],
        dialect="mysql",
    )

    assert any("Unknown column" in error for error in errors)


def test_checker_accepts_valid_join_predicate():
    catalog = declared_fk_catalog()
    sql = """
        SELECT e.id, d.name
        FROM employees e
        JOIN departments d ON e.department_id = d.id
    """
    errors = check_sql_against_slice(
        sql,
        catalog=catalog,
        allowed_tables={"employees", "departments"},
        edges=_slice_edges(),
        dialect="mysql",
    )

    assert errors == []


def test_checker_rejects_unknown_join_predicate():
    catalog = declared_fk_catalog()
    sql = """
        SELECT e.id, d.name
        FROM employees e
        JOIN departments d ON e.id = d.id
    """
    errors = check_sql_against_slice(
        sql,
        catalog=catalog,
        allowed_tables={"employees", "departments"},
        edges=_slice_edges(),
        dialect="mysql",
    )

    assert any("Unknown join predicate" in error for error in errors)


def test_strip_sql_fences_removes_markdown():
    assert strip_sql_fences("```sql\nSELECT 1\n```") == "SELECT 1"
