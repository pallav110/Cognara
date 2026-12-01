"""Tests for MetaKB-backed explorer search_schema / read_schema (Phase 2B)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from metakb.query.snapshot import compute_scope_fingerprint, compute_snapshot_fingerprint
from metakb.query.types import (
    CatalogField,
    CatalogFieldFingerprint,
    CatalogHead,
    CatalogReadiness,
    CatalogRelationship,
    CatalogRelationshipPair,
    CatalogSafeFieldValues,
    CatalogTable,
    PublishedCatalogSnapshot,
)
from simple_nlsql.schema_explorer.contracts import (
    DanglingKeyFact,
    ExplorerBudgets,
    MAX_SEARCH_HITS,
    RelationshipCandidate,
)
from simple_nlsql.schema_explorer.middleware.fingerprint import (
    _fingerprint_intercept,
    _fingerprint_record,
)
from simple_nlsql.schema_explorer.state import ExplorerContext
from simple_nlsql.schema_explorer.merge import (
    merge_tool_result,
    new_merge_state,
    render_scratchpad_for_model,
)
from simple_nlsql.schema_explorer.contracts import ExplorerRequest
from simple_nlsql.schema_explorer.graph import _prepare_context, bootstrap_metakb_discovery
from simple_nlsql.schema_explorer.tools import ExplorerToolContext, read_schema, search_schema


def _orders_customers_catalog(
    *,
    effective_tables: tuple[str, ...] = ("public.orders", "public.customers"),
    include_composite_fk: bool = False,
) -> PublishedCatalogSnapshot:
    readiness = CatalogReadiness(
        company_code="ACME",
        connection_id=7,
        catalog_id=42,
        catalog_active=True,
        initial_sync_status="complete",
        current_generation=3,
        completed_generation=3,
        metadata_ready=True,
        analysis_ready=True,
        sensitivity_ready=True,
        field_values_ready=True,
    )
    head = CatalogHead(
        catalog_id=42,
        company_code="ACME",
        connection_id=7,
        connection_name="Production Postgres",
        warehouse_database="analytics_wh",
        engine="postgresql",
        completed_generation=3,
        visibility_fingerprint="vis-fp-abc",
        database_timezone="UTC",
    )
    order_fields: tuple[CatalogField, ...] = (
        CatalogField(
            field_id=1,
            name="id",
            display_name="ID",
            description=None,
            database_type="int4",
            base_type="type/Integer",
            effective_type="type/Integer",
            semantic_type="type/PK",
            database_is_pk=True,
            database_is_nullable=False,
            has_field_values="none",
            sensitivity_status="safe",
            data_sensitivity=None,
            preview_display=True,
        ),
        CatalogField(
            field_id=2,
            name="status",
            display_name="Status",
            description="Order lifecycle status",
            database_type="varchar(32)",
            base_type="type/Text",
            effective_type="type/Text",
            semantic_type="type/Category",
            database_is_pk=False,
            database_is_nullable=True,
            has_field_values="list",
            sensitivity_status="safe",
            data_sensitivity=None,
            preview_display=True,
            fingerprint=CatalogFieldFingerprint(distinct_count=4, nil_percent=0.0),
            safe_values=CatalogSafeFieldValues(
                values=("cancelled", "completed", "pending", "shipped"),
                has_more=False,
            ),
        ),
        CatalogField(
            field_id=3,
            name="customer_id",
            display_name="Customer ID",
            description=None,
            database_type="int4",
            base_type="type/Integer",
            effective_type="type/Integer",
            semantic_type="type/FK",
            database_is_pk=False,
            database_is_nullable=True,
            has_field_values="none",
            sensitivity_status="safe",
            data_sensitivity=None,
            preview_display=True,
        ),
    )
    if include_composite_fk:
        order_fields = (
            CatalogField(
                field_id=10,
                name="tenant_id",
                display_name="Tenant ID",
                description=None,
                database_type="int4",
                base_type="type/Integer",
                effective_type="type/Integer",
                semantic_type=None,
                database_is_pk=False,
                database_is_nullable=True,
                has_field_values="none",
                sensitivity_status="safe",
                data_sensitivity=None,
                preview_display=True,
            ),
            *order_fields,
        )

    customer_fields: tuple[CatalogField, ...] = (
        CatalogField(
            field_id=4,
            name="id",
            display_name="ID",
            description=None,
            database_type="int4",
            base_type="type/Integer",
            effective_type="type/Integer",
            semantic_type="type/PK",
            database_is_pk=True,
            database_is_nullable=False,
            has_field_values="none",
            sensitivity_status="safe",
            data_sensitivity=None,
            preview_display=True,
        ),
    )
    if include_composite_fk:
        customer_fields = (
            CatalogField(
                field_id=11,
                name="tenant_id",
                display_name="Tenant ID",
                description=None,
                database_type="int4",
                base_type="type/Integer",
                effective_type="type/Integer",
                semantic_type=None,
                database_is_pk=False,
                database_is_nullable=True,
                has_field_values="none",
                sensitivity_status="safe",
                data_sensitivity=None,
                preview_display=True,
            ),
            *customer_fields,
        )

    tables = (
        CatalogTable(
            table_id=100,
            schema_name="public",
            name="orders",
            qualified_name="public.orders",
            display_name="Orders",
            description="Customer purchase orders",
            entity_type="TABLE",
            fields=order_fields,
        ),
        CatalogTable(
            table_id=101,
            schema_name="public",
            name="customers",
            qualified_name="public.customers",
            display_name="Customers",
            description=None,
            entity_type="TABLE",
            fields=customer_fields,
        ),
    )

    relationship_pairs: tuple[CatalogRelationshipPair, ...]
    if include_composite_fk:
        relationship_pairs = (
            CatalogRelationshipPair(
                source_field="tenant_id",
                target_field="tenant_id",
                ordinal_position=0,
            ),
            CatalogRelationshipPair(
                source_field="customer_id",
                target_field="id",
                ordinal_position=1,
            ),
        )
    else:
        relationship_pairs = (
            CatalogRelationshipPair(
                source_field="customer_id",
                target_field="id",
                ordinal_position=0,
            ),
        )

    relationships = (
        CatalogRelationship(
            relationship_id=500,
            constraint_name="orders_customer_id_fkey",
            source_table="public.orders",
            target_table="public.customers",
            pairs=relationship_pairs,
        ),
    )

    return PublishedCatalogSnapshot(
        readiness=readiness,
        head=head,
        effective_tables=effective_tables,
        tables=tables,
        relationships=relationships,
        snapshot_fingerprint=compute_snapshot_fingerprint(
            catalog_id=head.catalog_id,
            completed_generation=head.completed_generation,
            visibility_fingerprint=head.visibility_fingerprint,
        ),
        scope_fingerprint=compute_scope_fingerprint(effective_tables),
    )


@pytest.fixture
def catalog_context() -> ExplorerToolContext:
    catalog = _orders_customers_catalog()
    return ExplorerToolContext.from_catalog(catalog, ["public.orders", "public.customers"])


def test_search_schema_finds_qualified_table_name(catalog_context: ExplorerToolContext):
    response = search_schema("public.orders", catalog_context)

    assert response.ok is True
    assert any(hit.table == "public.orders" for hit in response.hits)


def test_search_schema_finds_display_name(catalog_context: ExplorerToolContext):
    response = search_schema("Orders", catalog_context)

    assert response.ok is True
    assert any(hit.table == "public.orders" for hit in response.hits)


def test_search_schema_finds_column_and_description(catalog_context: ExplorerToolContext):
    response = search_schema("lifecycle", catalog_context)

    assert response.ok is True
    assert any(hit.table == "public.orders" and hit.column == "status" for hit in response.hits)


def test_search_schema_excludes_tables_outside_effective_scope():
    catalog = _orders_customers_catalog(effective_tables=("public.orders",))
    context = ExplorerToolContext.from_catalog(catalog, ["public.orders"])

    response = search_schema("customers", context)

    assert response.ok is True
    assert all(hit.table != "public.customers" for hit in response.hits)


def test_read_schema_returns_typed_resource(catalog_context: ExplorerToolContext):
    response = read_schema("public.orders", catalog_context)

    assert response.ok is True
    assert response.typed is True
    assert response.table == "public.orders"
    assert response.display_name == "Orders"
    assert response.primary_key == ["id"]
    assert {col.name for col in response.columns} == {"id", "status", "customer_id"}
    assert response.relationships
    assert response.relationships[0].constraint == "orders_customer_id_fkey"
    assert response.relationships[0].to_table == "public.customers"
    assert response.relationships[0].pairs == [["customer_id", "id"]]
    assert response.relationships[0].authority == "declared_fk"
    assert response.safe_value_hints
    assert response.safe_value_hints[0].column == "status"
    assert "pending" in response.safe_value_hints[0].values
    assert response.create_ddl
    assert "FOREIGN KEY" in response.create_ddl

    tool_payload = response.to_tool_content()
    assert '"create_ddl"' not in tool_payload
    assert '"columns"' in tool_payload


def test_read_schema_rejects_unauthorized_table(catalog_context: ExplorerToolContext):
    response = read_schema("public.secret_ledger", catalog_context)

    assert response.ok is False
    assert response.error_code == "not_found"


def test_read_schema_rejects_table_outside_effective_scope():
    catalog = _orders_customers_catalog()
    context = ExplorerToolContext.from_catalog(catalog, ["public.orders"])

    response = read_schema("public.customers", context)

    assert response.ok is False
    assert response.error_code == "unauthorized"


def test_merge_prefers_declared_fk_over_suffix_heuristic(catalog_context: ExplorerToolContext):
    response = read_schema("public.orders", catalog_context)
    state = new_merge_state(catalog_context.snapshot_id)
    state.relationships["public.orders.customer_id -> public.customers.id"] = RelationshipCandidate(
        left_table="public.orders",
        left_column="customer_id",
        right_table="public.customers",
        right_column="id",
        authority="suffix_pk_type",
        confidence="medium",
        status="untrusted",
        reasons=["dangling_key_stem:customer"],
        evidence_ids=["dangling-1"],
    )
    state.dangling_keys[("public.orders", "customer_id")] = DanglingKeyFact(
        table="public.orders",
        column="customer_id",
        stem="customer",
        data_type="int4",
        evidence_id="dangling-1",
    )

    merge_tool_result(
        state,
        "read_schema",
        response,
        table_index=catalog_context.table_index,
    )

    edge = state.relationships["public.orders.customer_id -> public.customers.id"]
    assert edge.authority == "declared_fk"
    assert edge.right_table == "public.customers"


def test_read_schema_preserves_composite_fk_pair_order():
    catalog = _orders_customers_catalog(include_composite_fk=True)
    context = ExplorerToolContext.from_catalog(catalog, ["public.orders", "public.customers"])
    response = read_schema("public.orders", context)

    assert response.ok is True
    assert response.relationships[0].pairs == [
        ["tenant_id", "tenant_id"],
        ["customer_id", "id"],
    ]

    state = new_merge_state(context.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        response,
        table_index=context.table_index,
    )
    declared_edges = [
        edge
        for edge in state.relationships.values()
        if edge.authority == "declared_fk"
    ]
    assert len(declared_edges) == 1
    composite = declared_edges[0]
    assert composite.is_composite is True
    assert composite.constraint == "orders_customer_id_fkey"
    assert composite.pairs == [
        ["tenant_id", "tenant_id"],
        ["customer_id", "id"],
    ]


def test_read_schema_omits_restricted_safe_values():
    catalog = _orders_customers_catalog()
    restricted_status_field = catalog.tables[0].fields[1]
    object.__setattr__(
        restricted_status_field,
        "sensitivity_status",
        "restricted",
    )
    context = ExplorerToolContext.from_catalog(catalog, ["public.orders", "public.customers"])
    response = read_schema("public.orders", context)

    assert response.ok is True
    assert response.safe_value_hints == []


def test_scratchpad_includes_safe_value_hints(catalog_context: ExplorerToolContext):
    response = read_schema("public.orders", catalog_context)
    state = new_merge_state(catalog_context.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        response,
        table_index=catalog_context.table_index,
    )

    scratchpad = render_scratchpad_for_model(state)
    assert "safe values:" in scratchpad
    assert "status=" in scratchpad


def test_search_schema_caps_apply_to_catalog_path(catalog_context: ExplorerToolContext):
    response = search_schema("o", catalog_context, limit=MAX_SEARCH_HITS)

    assert response.ok is True
    assert len(response.hits) <= MAX_SEARCH_HITS


def _product_category_catalog() -> PublishedCatalogSnapshot:
    readiness = CatalogReadiness(
        company_code="ACME",
        connection_id=7,
        catalog_id=42,
        catalog_active=True,
        initial_sync_status="complete",
        current_generation=1,
        completed_generation=1,
        metadata_ready=True,
        analysis_ready=False,
        sensitivity_ready=False,
        field_values_ready=False,
    )
    head = CatalogHead(
        catalog_id=42,
        company_code="ACME",
        connection_id=7,
        connection_name="Shop",
        warehouse_database="shop",
        engine="mysql",
        completed_generation=1,
        visibility_fingerprint="vis-fp",
        database_timezone="UTC",
    )
    amount_field = CatalogField(
        field_id=1,
        name="price",
        display_name="Price",
        description=None,
        database_type="decimal(10,2)",
        base_type="type/Decimal",
        effective_type="type/Decimal",
        semantic_type=None,
        database_is_pk=False,
        database_is_nullable=True,
        has_field_values="none",
        sensitivity_status="safe",
        data_sensitivity=None,
        preview_display=True,
    )
    tables = (
        CatalogTable(
            table_id=1,
            schema_name=None,
            name="products",
            qualified_name="products",
            display_name="Products",
            description=None,
            entity_type="TABLE",
            fields=(amount_field,),
        ),
        CatalogTable(
            table_id=2,
            schema_name=None,
            name="product_category_name_translation",
            qualified_name="product_category_name_translation",
            display_name="Product categories",
            description=None,
            entity_type="TABLE",
            fields=(
                CatalogField(
                    field_id=2,
                    name="category_name",
                    display_name="Category Name",
                    description=None,
                    database_type="varchar(100)",
                    base_type="type/Text",
                    effective_type="type/Text",
                    semantic_type=None,
                    database_is_pk=False,
                    database_is_nullable=True,
                    has_field_values="none",
                    sensitivity_status="safe",
                    data_sensitivity=None,
                    preview_display=True,
                ),
            ),
        ),
        CatalogTable(
            table_id=3,
            schema_name=None,
            name="orders",
            qualified_name="orders",
            display_name="Orders",
            description=None,
            entity_type="TABLE",
            fields=(amount_field,),
        ),
    )
    scope = ("products", "product_category_name_translation", "orders")
    return PublishedCatalogSnapshot(
        readiness=readiness,
        head=head,
        effective_tables=scope,
        tables=tables,
        relationships=(),
        snapshot_fingerprint=compute_snapshot_fingerprint(
            catalog_id=head.catalog_id,
            completed_generation=head.completed_generation,
            visibility_fingerprint=head.visibility_fingerprint,
        ),
        scope_fingerprint=compute_scope_fingerprint(scope),
        omissions=(),
    )


def test_bootstrap_metakb_reads_index_matched_tables_before_agent():
    catalog = _product_category_catalog()
    effective = list(catalog.effective_tables)
    request = ExplorerRequest(
        question="Which product categories are making us the most money?",
        snapshot_id=catalog.snapshot_fingerprint[:12],
        effective_tables=effective,
        company_code="ACME",
        connection_id=7,
        catalog_source="metakb",
        metakb_catalog_id=42,
        metakb_generation=1,
        search_terms=["product", "category", "revenue"],
    )
    context = _prepare_context(
        request,
        request.search_terms,
        catalog=catalog,
    )

    search_count, read_count = bootstrap_metakb_discovery(
        context,
        request,
        request.search_terms,
        max_searches=4,
        max_reads=3,
    )

    assert search_count >= 1
    assert read_count >= 1
    assert context.merge_state.observed_catalog
    assert "products" in context.merge_state.observed_catalog


def test_fingerprint_middleware_uses_catalog_snapshot_id(catalog_context: ExplorerToolContext):
    """MetaKB explorer has catalog but no DDL snapshot — fingerprint must not crash."""
    assert catalog_context.snapshot is None
    assert catalog_context.catalog is not None

    explorer_ctx = ExplorerContext(
        tool_context=catalog_context,
        merge_state=new_merge_state(catalog_context.snapshot_id),
        budgets=ExplorerBudgets(),
        question="revenue by state",
    )
    request = SimpleNamespace(
        runtime=SimpleNamespace(context=explorer_ctx),
        tool_call={"name": "search_schema", "id": "tc1", "args": {"pattern": "state"}},
        state={},
    )

    assert _fingerprint_intercept(request) is None
    _fingerprint_record(request)
    assert explorer_ctx.action_fingerprints
