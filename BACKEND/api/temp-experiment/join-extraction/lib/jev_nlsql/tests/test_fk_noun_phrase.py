"""Tests for deterministic noun-phrase FK resolution."""

from __future__ import annotations

from jev_nlsql.ddl_adapter import load_catalog_from_ddl
from jev_nlsql.fk_noun_phrase import (
    classify_column,
    column_head,
    discover_person_hub,
    is_hub_role_column,
    match_generic_suffix,
    match_pk_stem,
)
from jev_nlsql.identifiers import discover_namespace_tokens
from jev_nlsql.join_compiler import compile_join_graph
from jev_nlsql.types import CatalogSnapshot, Column, JoinEdge, Table


def _tiny_catalog() -> CatalogSnapshot:
    return CatalogSnapshot(
        tables={
            "vendor_master": Table(
                name="vendor_master",
                columns={"vendor_id": Column(name="vendor_id", type_family="int", is_pk=True)},
                primary_key=("vendor_id",),
            ),
            "product_categories": Table(
                name="product_categories",
                columns={
                    "category_id": Column(name="category_id", type_family="int", is_pk=True)
                },
                primary_key=("category_id",),
            ),
            "contacts": Table(
                name="contacts",
                columns={
                    "contact_id": Column(name="contact_id", type_family="int", is_pk=True),
                    "email": Column(name="email", type_family="string"),
                    "mobile": Column(name="mobile", type_family="string"),
                    "first_name": Column(name="first_name", type_family="string"),
                    "last_name": Column(name="last_name", type_family="string"),
                    "contact_fk": Column(name="contact_fk", type_family="int"),
                    "sales_rep_fk": Column(name="sales_rep_fk", type_family="int"),
                    "csr_fk": Column(name="csr_fk", type_family="int"),
                },
                primary_key=("contact_id",),
            ),
            "orders": Table(
                name="orders",
                columns={
                    "order_id": Column(name="order_id", type_family="int", is_pk=True),
                    "contact_fk": Column(name="contact_fk", type_family="int"),
                    "sales_rep_fk": Column(name="sales_rep_fk", type_family="int"),
                    "vendor_fk": Column(name="vendor_fk", type_family="int"),
                    "category_fk": Column(name="category_fk", type_family="int"),
                    "color_fk": Column(name="color_fk", type_family="int"),
                },
                primary_key=("order_id",),
            ),
            "product_colors": Table(
                name="product_colors",
                columns={"color_id": Column(name="color_id", type_family="int", is_pk=True)},
                primary_key=("color_id",),
            ),
        }
    )


def test_column_head_and_class():
    assert column_head("sales_rep_fk") == "rep"
    assert column_head("bill_to_contact_fk") == "contact"
    assert classify_column("sales_rep_fk") == "role"
    assert classify_column("vendor_fk") == "entity"
    assert classify_column("color_fk") == "attribute"
    assert is_hub_role_column("sales_rep_fk") is True
    assert is_hub_role_column("csr_fk") is False


def test_matchers_vendor_and_category():
    catalog = _tiny_catalog()
    pk_index = [(name, table.primary_key) for name, table in catalog.tables.items()]
    namespaces = discover_namespace_tokens(
        catalog.tables,
        (column_name for table in catalog.tables.values() for column_name in table.columns),
    )

    vendor = match_generic_suffix("vendor", "int", pk_index, catalog, namespaces)
    assert vendor is not None
    assert vendor.table == "vendor_master"

    category = match_pk_stem("category", "int", pk_index, catalog)
    assert category is not None
    assert category.table == "product_categories"


def test_compile_resolves_role_vendor_category_not_csr():
    graph = compile_join_graph(_tiny_catalog())
    rels = {(e.left_table, e.left_columns[0], e.right_table) for e in graph.edges}

    assert ("orders", "vendor_fk", "vendor_master") in rels
    assert ("orders", "category_fk", "product_categories") in rels
    assert ("orders", "sales_rep_fk", "contacts") in rels
    assert ("contacts", "sales_rep_fk", "contacts") in rels
    assert ("contacts", "csr_fk", "contacts") not in rels


def test_discover_person_hub_prefers_stronger_signals():
    catalog = _tiny_catalog()
    edges = [
        JoinEdge(
            left_table="orders",
            left_columns=("contact_fk",),
            right_table="contacts",
            right_columns=("contact_id",),
            evidence="name",
        )
    ]
    assert discover_person_hub(catalog, edges) == "contacts"
