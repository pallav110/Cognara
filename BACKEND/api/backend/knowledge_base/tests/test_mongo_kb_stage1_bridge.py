"""Unit tests for Mongo Stage-1 fields → columns bridge."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from knowledge_base.governance.mongo_schema_bridge import (
    bridge_schema_info_fields_to_columns,
    bridge_table_entry_for_snapshot,
    ensure_snapshot_columns,
    field_to_column,
)
from knowledge_base.governance.schema_catalog import SchemaCatalog
from knowledge_base.hitl.schemas import Stage1CapabilityProfile


def test_stage1_capability_profile_accepts_mongo_without_keys() -> None:
    """Stage 0 marks keys=False for Mongo; Stage 1 snapshot must accept that."""
    now = datetime.now(timezone.utc)
    profile = Stage1CapabilityProfile.model_validate(
        {
            "profile_id": "cap_mongo",
            "verified_at": now,
            "expires_at": now + timedelta(minutes=15),
            "dialect": "mongodb",
            "read_only_verified": True,
            "supports_source_comments": False,
            "supports_statement_timeout": False,
            "metadata_access": {
                "tables": True,
                "columns": True,
                "keys": False,
                "comments": False,
            },
            "connection_health": "ready",
        }
    )
    assert profile.metadata_access.keys is False
    assert profile.dialect == "mongodb"


def test_field_to_column_marks_id_as_pk() -> None:
    col = field_to_column({"name": "_id", "types": ["ObjectId"]})
    assert col is not None
    assert col["is_primary_key"] is True
    assert col["name"] == "_id"
    assert "VARCHAR" in col["type"].upper() or col["type"]


def test_bridge_schema_info_fields_to_columns() -> None:
    info = {
        "table_name": "orders",
        "fields": [
            {"name": "_id", "types": ["ObjectId"]},
            {"name": "total", "types": ["double"]},
            {"name": "status", "types": ["string"]},
        ],
    }
    bridged = bridge_schema_info_fields_to_columns(info)
    assert len(bridged["columns"]) == 3
    assert bridged["primary_key"] == ["_id"]
    assert bridged["foreign_keys"] == []
    assert bridged["keys"] == []


def test_bridge_preserves_existing_columns() -> None:
    info = {
        "columns": [{"name": "id", "type": "INT", "is_primary_key": True}],
        "fields": [{"name": "ignored", "types": ["string"]}],
    }
    bridged = bridge_schema_info_fields_to_columns(info)
    assert len(bridged["columns"]) == 1
    assert bridged["columns"][0]["name"] == "id"


def test_bridge_table_entry_for_snapshot() -> None:
    entry = bridge_table_entry_for_snapshot(
        "users",
        {
            "fields": [
                {"name": "_id", "types": ["ObjectId"]},
                {"name": "email", "types": ["string"]},
            ]
        },
        description="pilot users",
    )
    assert entry["entity_type"] == "collection"
    assert entry["source_type"] == "mongodb"
    assert len(entry["columns"]) == 2
    assert entry["primary_key"] == ["_id"]


def test_ensure_snapshot_columns_and_schema_catalog_ddl() -> None:
    snapshot = {
        "schema_snapshot_version": 2,
        "dialect": "mongodb",
        "tables": {
            "orders": {
                "fields": [
                    {"name": "_id", "types": ["ObjectId"]},
                    {"name": "user_id", "types": ["ObjectId"]},
                    {"name": "total", "types": ["double"]},
                ],
                "comment": "",
            }
        },
        "foreign_keys": [],
    }
    fixed = ensure_snapshot_columns(snapshot)
    assert len(fixed["tables"]["orders"]["columns"]) == 3
    catalog = SchemaCatalog.from_snapshot(fixed, dialect="mongodb")
    assert "orders" in {t.name for t in catalog.tables.values()} or catalog.get_table("orders")
    ddl = catalog.render_ddl_for_agents()
    assert "CREATE TABLE" in ddl.upper()
    assert "`orders`" in ddl or "orders" in ddl
    assert "`total`" in ddl or "total" in ddl
