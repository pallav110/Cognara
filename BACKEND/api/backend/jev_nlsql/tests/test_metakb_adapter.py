"""Tests for MetaKB → Jev catalog conversion."""

from __future__ import annotations

from jev_nlsql.join_compiler import compile_join_graph
from jev_nlsql.metakb_adapter import catalog_from_metakb
from simple_nlsql.tests.test_explorer_metakb_tools import _orders_customers_catalog


def test_catalog_from_metakb_uses_bare_table_names():
    published = _orders_customers_catalog(effective_tables=("orders", "customers"))
    catalog = catalog_from_metakb(published, effective_tables=["orders", "customers"])

    assert set(catalog.tables) == {"orders", "customers"}
    assert "customer_id" in catalog.tables["orders"].columns
    assert catalog.dialect == "postgres"


def test_catalog_from_metakb_declares_foreign_keys_for_join_compiler():
    published = _orders_customers_catalog(effective_tables=("orders", "customers"))
    catalog = catalog_from_metakb(published, effective_tables=["orders", "customers"])
    graph = compile_join_graph(catalog, enable_inclusion=False)

    assert any(
        edge.left_table == "orders"
        and edge.right_table == "customers"
        for edge in graph.edges
    )
