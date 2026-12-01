"""Catalog snapshot → SQL chat context tests."""

from __future__ import annotations

from metakb.query.types import CatalogField, CatalogHead, CatalogReadiness, CatalogTable, PublishedCatalogSnapshot
from simple_nlsql.sql.catalog_context import (
    build_column_context,
    catalog_table_names,
    format_catalog_for_prompt,
    select_tables_for_prompt,
)
from simple_nlsql.sql.guardrails import SqlGuardrailError, validate_sql_plan


def _field(name: str, base: str = "type/Integer") -> CatalogField:
    return CatalogField(
        field_id=1,
        name=name,
        display_name=None,
        description=None,
        database_type=base,
        base_type=base,
        effective_type=None,
        semantic_type=None,
        database_is_pk=name == "id",
        database_is_nullable=True,
        has_field_values="none",
        sensitivity_status="skipped",
        data_sensitivity=None,
        preview_display=True,
    )


def _snapshot() -> PublishedCatalogSnapshot:
    orders = CatalogTable(
        table_id=1,
        schema_name="shop",
        name="orders",
        qualified_name="shop.orders",
        display_name=None,
        description=None,
        entity_type="table",
        fields=(_field("id"), _field("status"), _field("total")),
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
        connection_name="Pilot MySQL",
        warehouse_database="shop",
        engine="mysql",
        completed_generation=1,
        visibility_fingerprint="vis",
        database_timezone="UTC",
    )
    return PublishedCatalogSnapshot(
        readiness=readiness,
        head=head,
        effective_tables=("shop.orders",),
        tables=(orders,),
        relationships=(),
        snapshot_fingerprint="fp",
        scope_fingerprint="scope",
    )


def test_catalog_table_names_includes_qualified() -> None:
    names = catalog_table_names(_snapshot())
    assert "shop.orders" in names
    assert "orders" in names


def test_select_tables_for_prompt_prefers_name_match() -> None:
    snap = _snapshot()
    group_types = CatalogTable(
        table_id=3,
        schema_name="mavenerp",
        name="group_types",
        qualified_name="mavenerp.group_types",
        display_name=None,
        description=None,
        entity_type="table",
        fields=(_field("group_type_id"), _field("group_type_name")),
    )
    groups = CatalogTable(
        table_id=10,
        schema_name="mavenerp",
        name="groups",
        qualified_name="mavenerp.groups",
        display_name=None,
        description=None,
        entity_type="table",
        fields=(_field("group_id"), _field("group_type_fk")),
    )
    filler = [
        CatalogTable(
            table_id=100 + i,
            schema_name="mavenerp",
            name=f"z_fill_{i}",
            qualified_name=f"mavenerp.z_fill_{i}",
            display_name=None,
            description=None,
            entity_type="table",
            fields=(_field("id"),),
        )
        for i in range(50)
    ]
    full = PublishedCatalogSnapshot(
        readiness=snap.readiness,
        head=snap.head,
        effective_tables=tuple(),
        tables=(snap.tables[0], *filler, groups, group_types),
        relationships=(),
        snapshot_fingerprint=snap.snapshot_fingerprint,
        scope_fingerprint=snap.scope_fingerprint,
    )
    picked = select_tables_for_prompt(
        full,
        "How many employee-type organizations do we have?",
        max_tables=10,
    )
    picked_names = {t.name for t in picked}
    assert "groups" in picked_names
    assert "group_types" in picked_names


def test_format_catalog_for_prompt_sql_tables() -> None:
    text = format_catalog_for_prompt(_snapshot())
    assert "Table: shop.orders" in text
    assert "status" in text


def test_validate_sql_plan_accepts_select() -> None:
    snap = _snapshot()
    tables = ["shop.orders", "orders"]
    ctx = build_column_context(snap)
    sql = validate_sql_plan(
        "SELECT status, COUNT(*) AS c FROM shop.orders GROUP BY status",
        available_tables=tables,
        column_context=ctx,
        dialect="mysql",
    )
    assert "LIMIT" in sql.upper()


def test_validate_sql_plan_rejects_column_not_on_from_table() -> None:
    """Unqualified columns must exist on the FROM table, not any catalog table."""
    orders = CatalogTable(
        table_id=2,
        schema_name="mavenerp",
        name="proposals",
        qualified_name="mavenerp.proposals",
        display_name=None,
        description=None,
        entity_type="table",
        fields=(_field("id"), _field("type")),
    )
    snap = _snapshot()
    groups = snap.tables[0]
    full = PublishedCatalogSnapshot(
        readiness=snap.readiness,
        head=snap.head,
        effective_tables=snap.effective_tables,
        tables=(groups, orders),
        relationships=(),
        snapshot_fingerprint=snap.snapshot_fingerprint,
        scope_fingerprint=snap.scope_fingerprint,
    )
    ctx = build_column_context(full)
    try:
        validate_sql_plan(
            "SELECT COUNT(*) AS c FROM mavenerp.groups WHERE type = 'Employee'",
            available_tables=["mavenerp.groups", "groups", "mavenerp.proposals", "proposals"],
            column_context=ctx,
            dialect="mysql",
        )
        raise AssertionError("expected SqlGuardrailError")
    except SqlGuardrailError as exc:
        assert exc.code == "unknown_column"
        assert "type" in exc.user_message.lower()


def test_validate_sql_plan_accepts_table_aliases() -> None:
    group_types = CatalogTable(
        table_id=3,
        schema_name="mavenerp",
        name="group_types",
        qualified_name="mavenerp.group_types",
        display_name=None,
        description=None,
        entity_type="table",
        fields=(
            _field("group_type_id"),
            _field("group_type_name"),
        ),
    )
    snap = _snapshot()
    groups_with_fk = CatalogTable(
        table_id=10,
        schema_name="mavenerp",
        name="groups",
        qualified_name="mavenerp.groups",
        display_name=None,
        description=None,
        entity_type="table",
        fields=(_field("group_id"), _field("group_name"), _field("group_type_fk")),
    )
    full = PublishedCatalogSnapshot(
        readiness=snap.readiness,
        head=snap.head,
        effective_tables=("mavenerp.groups", "mavenerp.group_types"),
        tables=(groups_with_fk, group_types),
        relationships=(),
        snapshot_fingerprint=snap.snapshot_fingerprint,
        scope_fingerprint=snap.scope_fingerprint,
    )
    ctx = build_column_context(full)
    sql = validate_sql_plan(
        """
        SELECT COUNT(*) AS c
        FROM mavenerp.groups g
        JOIN mavenerp.group_types gt ON g.group_type_fk = gt.group_type_id
        WHERE gt.group_type_name = 'Employee'
        """,
        available_tables=["mavenerp.groups", "groups", "mavenerp.group_types", "group_types"],
        column_context=ctx,
        dialect="mysql",
    )
    assert "group_type_fk" in sql


def test_validate_sql_plan_allows_order_by_select_alias() -> None:
    contacts = CatalogTable(
        table_id=20,
        schema_name="mavenerp",
        name="contacts",
        qualified_name="mavenerp.contacts",
        display_name=None,
        description=None,
        entity_type="table",
        fields=(_field("contact_id"), _field("display_name")),
    )
    snap = _snapshot()
    full = PublishedCatalogSnapshot(
        readiness=snap.readiness,
        head=snap.head,
        effective_tables=("mavenerp.contacts",),
        tables=(contacts,),
        relationships=(),
        snapshot_fingerprint=snap.snapshot_fingerprint,
        scope_fingerprint=snap.scope_fingerprint,
    )
    ctx = build_column_context(full)
    sql = validate_sql_plan(
        """
        SELECT c.display_name, COUNT(*) AS contact_count
        FROM mavenerp.contacts c
        GROUP BY c.display_name
        ORDER BY contact_count DESC
        LIMIT 1
        """,
        available_tables=["mavenerp.contacts", "contacts"],
        column_context=ctx,
        dialect="mysql",
    )
    assert "ORDER BY" in sql.upper()


def test_validate_sql_plan_rejects_unknown_table() -> None:
    snap = _snapshot()
    ctx = build_column_context(snap)
    try:
        validate_sql_plan(
            "SELECT * FROM secret.users",
            available_tables=["shop.orders", "orders"],
            column_context=ctx,
            dialect="mysql",
        )
        raise AssertionError("expected SqlGuardrailError")
    except SqlGuardrailError as exc:
        assert "unknown" in exc.user_message.lower() or "references" in exc.user_message.lower()
