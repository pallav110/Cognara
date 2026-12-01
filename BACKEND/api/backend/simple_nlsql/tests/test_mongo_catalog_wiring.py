"""Catalog snapshot → Mongo chat context wiring tests."""

from __future__ import annotations

from metakb.query.types import CatalogField, CatalogHead, CatalogReadiness, CatalogTable, PublishedCatalogSnapshot
from jev_nlsql.catalog_adapter import build_catalog_snapshot
from jev_nlsql.types import CatalogSnapshot, Table
from simple_nlsql.mongo.catalog_context import (
    catalog_collection_names,
    effective_tables_from_snapshot,
    format_catalog_for_prompt,
    format_jev_schema_for_mongo_prompt,
    jev_catalog_field_count,
    jev_catalog_lacks_field_detail,
)


def _field(name: str, base: str = "type/Text") -> CatalogField:
    return CatalogField(
        field_id=1,
        name=name,
        display_name=None,
        description=None,
        database_type=base,
        base_type=base,
        effective_type=None,
        semantic_type=None,
        database_is_pk=name == "_id",
        database_is_nullable=True,
        has_field_values="none",
        sensitivity_status="skipped",
        data_sensitivity=None,
        preview_display=True,
    )


def _snapshot() -> PublishedCatalogSnapshot:
    orders = CatalogTable(
        table_id=1,
        schema_name="",
        name="orders",
        qualified_name="orders",
        display_name=None,
        description=None,
        entity_type="collection",
        fields=(_field("_id"), _field("status"), _field("total")),
    )
    readiness = CatalogReadiness(
        company_code="ACME",
        connection_id=1,
        catalog_id=1,
        catalog_active=True,
        initial_sync_status="complete",
        current_generation=1,
        completed_generation=1,
        metadata_ready=True,
        analysis_ready=False,
        sensitivity_ready=False,
        field_values_ready=False,
        blocking_reasons=(),
    )
    head = CatalogHead(
        catalog_id=1,
        company_code="ACME",
        connection_id=1,
        connection_name="Pilot Mongo",
        warehouse_database="proactive_pilot",
        engine="mongodb",
        completed_generation=1,
        visibility_fingerprint="vis",
        database_timezone="UTC",
    )
    return PublishedCatalogSnapshot(
        readiness=readiness,
        head=head,
        effective_tables=("orders",),
        tables=(orders,),
        relationships=(),
        snapshot_fingerprint="fp",
        scope_fingerprint="scope",
    )


def test_catalog_collection_names_from_snapshot() -> None:
    names = catalog_collection_names(_snapshot())
    assert names == {"orders"}


def test_format_catalog_for_prompt_includes_fields() -> None:
    text = format_catalog_for_prompt(_snapshot())
    assert "Collection: orders" in text
    assert "status" in text


def test_effective_tables_fallback_to_snapshot() -> None:
    tables = effective_tables_from_snapshot(_snapshot(), [])
    assert tables == ["orders"]


def test_jev_catalog_lacks_field_detail_empty_columns() -> None:
    empty = CatalogSnapshot(
        tables={
            "task_chat_messages": Table(name="task_chat_messages", comment="", columns={}, primary_key=()),
        },
        declared_foreign_keys=[],
        dialect="mongodb",
    )
    assert jev_catalog_lacks_field_detail(empty) is True
    assert jev_catalog_field_count(empty) == 0


def test_jev_prompt_includes_mongo_sampled_fields_after_adapter_fix() -> None:
    catalog = build_catalog_snapshot(
        [
            {
                "table_name": "task_chat_messages",
                "schema_info": {
                    "fields": [
                        {"name": "sender.user_id", "types": ["int"]},
                        {"name": "sender.name", "types": ["string"]},
                    ],
                },
            },
        ],
        dialect="mongodb",
    )
    assert jev_catalog_lacks_field_detail(catalog) is False
    text = format_jev_schema_for_mongo_prompt(catalog)
    assert "sender.user_id" in text
    assert "sender.name" in text
