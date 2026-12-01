"""Tests for Jev catalog → validator column_context."""

from __future__ import annotations

from jev_nlsql.catalog_context import build_column_context_from_catalog
from jev_nlsql.tests.catalog_fixtures import declared_fk_catalog


def test_build_column_context_from_catalog_maps_tables_and_columns() -> None:
    catalog = declared_fk_catalog()
    ctx = build_column_context_from_catalog(catalog)

    assert "employees" in ctx
    assert "department_id" in ctx["employees"]
    assert "departments" in ctx


def test_build_column_context_from_catalog_empty_for_none() -> None:
    assert build_column_context_from_catalog(None) == {}
