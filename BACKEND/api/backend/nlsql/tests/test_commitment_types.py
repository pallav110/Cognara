"""Round-trip and in-memory catalog tests for nlsql.commitment.types.

Contracts only — nothing in the supervisor graph is imported here.
"""
import pytest
from pydantic import ValidationError

from knowledge_base.governance.schema_catalog import ColumnSpec, ForeignKeySpec
from nlsql.commitment.types import (
    CatalogColumn,
    CatalogIdentity,
    CatalogTable,
    ColumnHit,
    JoinEdge,
    JoinPredicate,
    JoinProof,
    JoinProofSet,
    PromotionEvent,
    QuerySchemaCatalog,
    RequirementSlot,
    SchemaCandidate,
    SchemaCommitment,
    stable_short_hash,
)
from nlsql.state import NLSQLState


def _round_trip(model):
    dumped = model.model_dump()
    restored = type(model).model_validate(dumped)
    assert restored.model_dump() == dumped
    return restored


def _identity(**overrides) -> CatalogIdentity:
    base = dict(
        company_code="co",
        connection_id=1,
        user_id=7,
        dialect="mysql",
        schema_version="fp-abc",
        rbac_scope_hash="rbac-1",
        graph_version="g-1",
    )
    base.update(overrides)
    return CatalogIdentity(**base)


def _orders_items_catalog() -> QuerySchemaCatalog:
    orders = CatalogTable(
        name="orders",
        columns={
            "order_id": CatalogColumn(
                table="orders",
                name="order_id",
                data_type="INT",
                type_family="integer",
                nullable=False,
                is_primary_key=True,
                role="identifier",
            ),
            "order_date": CatalogColumn(
                table="orders",
                name="order_date",
                data_type="DATETIME",
                type_family="datetime",
                nullable=True,
                role="temporal",
            ),
        },
        primary_key=["order_id"],
    )
    order_items = CatalogTable(
        name="order_items",
        columns={
            "order_item_id": CatalogColumn(
                table="order_items",
                name="order_item_id",
                data_type="INT",
                type_family="integer",
                nullable=False,
                is_primary_key=True,
                role="identifier",
            ),
            "order_id": CatalogColumn(
                table="order_items",
                name="order_id",
                data_type="INT",
                type_family="integer",
                nullable=False,
                role="identifier",
            ),
            "quantity": CatalogColumn(
                table="order_items",
                name="quantity",
                data_type="INT",
                type_family="integer",
                role="metric",
                aggregation="SUM",
            ),
        },
        primary_key=["order_item_id"],
    )
    fk = ForeignKeySpec(
        constraint_name="fk_order_items_order",
        left_table="order_items",
        left_columns=["order_id"],
        right_table="orders",
        right_columns=["order_id"],
    )
    return QuerySchemaCatalog(
        identity=_identity(),
        committed_tables=["order_items", "orders"],
        tables={"orders": orders, "order_items": order_items},
        foreign_keys=[fk],
    )


class TestSlotIdHelpers:
    def test_entity_metric_format(self):
        assert RequirementSlot.make_slot_id("entity", "jobs") == "entity:jobs"
        assert RequirementSlot.make_slot_id("metric", "count") == "metric:count"

    def test_filter_with_sql_uses_table_and_hash(self):
        sql = "parent_id IS NULL"
        slot_id = RequirementSlot.make_slot_id(
            "filter",
            "parent_id",
            table_hint="proposals",
            sql_fragment=sql,
        )
        assert slot_id == f"filter:proposals:{stable_short_hash(sql)}"

    def test_filter_sql_falls_back_to_join_table(self):
        sql = "groups.status = 'active'"
        slot_id = RequirementSlot.make_slot_id(
            "filter",
            "status",
            join_table="groups",
            sql_fragment=sql,
        )
        assert slot_id == f"filter:groups:{stable_short_hash(sql)}"

    def test_empty_slot_id_is_filled_on_validate(self):
        slot = RequirementSlot(
            slot_type="entity",
            value="total jobs",
            normalized="jobs",
        )
        assert slot.slot_id == "entity:jobs"


class TestRoundTrip:
    def test_requirement_slot(self):
        slot = RequirementSlot(
            slot_type="filter",
            value="parent_id IS NULL",
            normalized="parent_id",
            source="mandatory_filter",
            table_hint="proposals",
            sql_fragment="parent_id IS NULL",
            requires_join=True,
            join_table="groups",
        )
        restored = _round_trip(slot)
        assert restored.slot_id.startswith("filter:proposals:")
        assert restored.requires_join is True

    def test_schema_candidate_with_column_hit(self):
        cand = SchemaCandidate(
            table="oim_jobs",
            rrf_score=0.42,
            likelihood=0.9,
            arm_hits=["table_phrase"],
            origins=["retrieval"],
            business_purpose="Stores jobs",
            has_time_columns=True,
            column_hits=[
                ColumnHit(column="job_id", role="identifier", is_primary=True),
            ],
            slots_coverable=["entity:jobs", "metric:count"],
            cover_evidence={"entity:jobs": ["business_purpose"]},
        )
        restored = _round_trip(cand)
        assert restored.column_hits[0].column == "job_id"
        assert restored.origins == ["retrieval"]

    def test_schema_commitment(self):
        _round_trip(
            SchemaCommitment(
                table="oim_jobs",
                covers_slots=["entity:jobs", "metric:count"],
                evidence=["business_purpose"],
                hard=False,
                commit_reason="coverage",
            )
        )

    def test_promotion_event(self):
        _round_trip(
            PromotionEvent(
                table="groups",
                action="mandatory",
                reason="mandatory_join",
                slots_closed=["filter:groups:abc"],
            )
        )

    def test_catalog_identity(self):
        _round_trip(_identity())

    def test_catalog_column_is_column_spec(self):
        col = CatalogColumn(
            table="orders",
            name="order_id",
            data_type="INT",
            type_family="integer",
            is_primary_key=True,
            role="identifier",
        )
        restored = _round_trip(col)
        assert isinstance(restored, ColumnSpec)
        assert restored.norm_name == "order_id"

    def test_catalog_table(self):
        tbl = CatalogTable(
            name="orders",
            columns={
                "ORDER_ID": CatalogColumn(
                    table="orders", name="order_id", data_type="INT"
                )
            },
            primary_key=["order_id"],
        )
        restored = _round_trip(tbl)
        assert "order_id" in restored.columns
        assert restored.get_column("ORDER_ID") is not None

    def test_query_schema_catalog(self):
        restored = _round_trip(_orders_items_catalog())
        assert restored.has_table("orders")
        assert isinstance(restored.foreign_keys[0], ForeignKeySpec)

    def test_join_edge(self):
        _round_trip(
            JoinEdge(
                edge_id="e1",
                left_table="order_items",
                right_table="orders",
                left_columns=["order_id"],
                right_columns=["order_id"],
                join_sql="order_items.order_id = orders.order_id",
                authority="live_fk",
                validated_against_catalog=True,
            )
        )

    def test_join_proof_and_set(self):
        proof = JoinProof(
            proof_id="p1",
            left_table="order_items",
            right_table="orders",
            predicates=[
                JoinPredicate(
                    left_table="order_items",
                    left_column="order_id",
                    right_table="orders",
                    right_column="order_id",
                )
            ],
            join_sql="order_items.order_id = orders.order_id",
            authority="live_fk",
            edge_id="e1",
            authorized=True,
        )
        restored_proof = _round_trip(proof)
        assert restored_proof.predicates[0].left_column == "order_id"
        _round_trip(JoinProofSet(status="not_needed"))
        _round_trip(JoinProofSet(status="success", proofs=[proof]))

    def test_invalid_slot_type_rejected(self):
        with pytest.raises(ValidationError):
            RequirementSlot(slot_type="ranking", value="x", normalized="x")

    def test_prior_entity_origin_is_valid_not_hard(self):
        cand = SchemaCandidate(table="products", origins=["prior_entity"])
        assert cand.origins == ["prior_entity"]
        assert cand.status == "candidate"


class TestQuerySchemaCatalogMethods:
    def test_has_table_is_case_insensitive(self):
        catalog = _orders_items_catalog()
        assert catalog.has_table("orders") is True
        assert catalog.has_table("ORDERS") is True
        assert catalog.has_table("public.orders") is True
        assert catalog.has_table("dbo.[orders]") is True
        assert catalog.has_table("products") is False

    def test_get_and_require_column(self):
        catalog = _orders_items_catalog()
        assert catalog.get_column("orders", "order_date") is not None
        assert catalog.get_column("public.orders", "ORDER_DATE") is not None
        assert catalog.get_column("orders", "missing") is None
        assert catalog.require_column("order_items", "quantity").aggregation == "SUM"
        with pytest.raises(KeyError, match="does not exist in schema catalog"):
            catalog.require_column("products", "id")
        with pytest.raises(KeyError, match="does not exist in catalog table"):
            catalog.require_column("orders", "missing")

    def test_fks_involving_orders_and_items(self):
        catalog = _orders_items_catalog()
        from_orders = catalog.fks_involving("orders")
        from_items = catalog.fks_involving("ORDER_ITEMS")
        assert len(from_orders) == 1
        assert from_orders == from_items
        fk = from_orders[0]
        assert fk.left_table == "order_items"
        assert fk.left_columns == ["order_id"]
        assert fk.right_table == "orders"
        assert fk.right_columns == ["order_id"]
        assert catalog.fks_involving("products") == []

    def test_render_ddl_slice(self):
        catalog = _orders_items_catalog()
        ddl = catalog.render_ddl(["order_items", "orders"])
        assert "`order_items`" in ddl
        assert "`orders`" in ddl
        assert "`order_id`" in ddl
        assert "PRIMARY KEY" in ddl
        assert catalog.render_ddl([]) == ""
        assert "`orders`" not in catalog.render_ddl(["order_items"])


class TestStateFields:
    def test_commitment_fields_declared(self):
        annotations = NLSQLState.__annotations__
        for name in (
            "requirement_slots",
            "plan_constraints",
            "grounding_candidates",
            "schema_commitments",
            "promotion_trace",
            "schema_catalog",
            "join_proofs",
            "commitment_status",
            "commitment_choice",
            "grounding_steps",
            "grounded_tables",
        ):
            assert name in annotations, name
