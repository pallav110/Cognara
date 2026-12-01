"""Tests for connection metadata -> CatalogSnapshot adapter."""

from __future__ import annotations

from jev_nlsql.catalog_adapter import build_catalog_snapshot, connection_dialect
from jev_nlsql.tests.catalog_fixtures import declared_fk_catalog


def test_connection_dialect_mapping():
    assert connection_dialect("mysql") == "mysql"
    assert connection_dialect("postgresql") == "postgres"
    assert connection_dialect("excel") == "duckdb"


def test_build_catalog_snapshot_from_metadata_rows():
    tables = [
        {
            "table_name": "customers",
            "table_comment": "Customer master",
            "schema_info": {
                "table_comment": "Customer master",
                "primary_key": ["id"],
                "columns": [
                    {
                        "name": "id",
                        "type": "int(11)",
                        "nullable": False,
                        "comment": "",
                        "is_primary": True,
                    },
                    {
                        "name": "name",
                        "type": "varchar(100)",
                        "nullable": True,
                        "comment": "Display name",
                    },
                ],
            },
        },
        {
            "table_name": "orders",
            "schema_info": {
                "columns": [
                    {"name": "id", "type": "int", "nullable": False, "is_primary": True},
                    {"name": "customer_id", "type": "int", "nullable": False},
                ],
                "primary_key": ["id"],
                "foreign_keys": [
                    {
                        "left_table": "orders",
                        "left_columns": ["customer_id"],
                        "right_table": "customers",
                        "right_columns": ["id"],
                        "constraint_name": "fk_orders_customer",
                    }
                ],
            },
        },
    ]

    catalog = build_catalog_snapshot(tables, dialect="mysql")

    assert catalog.dialect == "mysql"
    assert set(catalog.tables) == {"customers", "orders"}
    assert catalog.tables["customers"].columns["name"].comment == "Display name"
    assert catalog.tables["customers"].columns["id"].ordinal == 1
    assert catalog.tables["orders"].primary_key == ("id",)
    assert len(catalog.declared_foreign_keys) == 1
    assert catalog.declared_foreign_keys[0].constraint_name == "fk_orders_customer"


def test_build_catalog_snapshot_matches_declared_fk_catalog():
    metadata_catalog = build_catalog_snapshot(
        [
            {
                "table_name": "departments",
                "schema_info": {
                    "primary_key": ["id"],
                    "columns": [
                        {"name": "id", "type": "int", "nullable": False, "is_primary": True},
                        {"name": "name", "type": "varchar(100)", "nullable": False},
                    ],
                },
            },
            {
                "table_name": "employees",
                "schema_info": {
                    "primary_key": ["id"],
                    "columns": [
                        {"name": "id", "type": "int", "nullable": False, "is_primary": True},
                        {"name": "department_id", "type": "int", "nullable": False},
                    ],
                    "foreign_keys": [
                        {
                            "left_table": "employees",
                            "left_columns": ["department_id"],
                            "right_table": "departments",
                            "right_columns": ["id"],
                        }
                    ],
                },
            },
        ],
        dialect="mysql",
    )
    expected = declared_fk_catalog()

    assert set(metadata_catalog.tables) == set(expected.tables)
    assert metadata_catalog.declared_foreign_keys[0].left_columns == ("department_id",)
    assert metadata_catalog.declared_foreign_keys[0].right_table == "departments"


def test_build_catalog_snapshot_from_mongo_sampled_fields():
    """Mongo metadata refresh uses schema_info.fields (not columns)."""
    tables = [
        {
            "table_name": "task_chat_messages",
            "schema_info": {
                "source_type": "mongodb",
                "fields": [
                    {"name": "_id", "types": ["objectid"]},
                    {"name": "is_deleted", "types": ["bool"]},
                    {"name": "sender.user_id", "types": ["int"]},
                    {"name": "sender.name", "types": ["string"]},
                ],
            },
        },
    ]

    catalog = build_catalog_snapshot(tables, dialect="mongodb")

    assert catalog.dialect == "mongodb"
    cols = catalog.tables["task_chat_messages"].columns
    assert set(cols) == {"_id", "is_deleted", "sender.user_id", "sender.name"}
    assert cols["sender.user_id"].type_family == "int"
    assert cols["sender.name"].type_family == "string"
    assert cols["_id"].is_pk is True
