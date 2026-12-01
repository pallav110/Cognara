"""Tests for JoinCatalog adjacency and JoinProofs.

Fake catalog + governed edge payloads only — no live DB, no Steiner planner.
"""
import inspect

from nlsql.commitment.catalog import build_query_schema_catalog
from nlsql.commitment.join_catalog import (
    JoinCatalog,
    build_join_catalog,
    edges_from_governed_graph,
    keep_connected_subject,
    load_governed_graph,
    plan_join_bridge_tables,
)
from nlsql.commitment.types import SchemaCommitment


def _live(
    tables: dict,
    fks: list | None = None,
    *,
    extra_columns: dict | None = None,
):
    columns = dict(tables)
    if extra_columns:
        columns.update(extra_columns)
    return {
        "columns": {
            name: [
                {
                    "name": col["name"],
                    "type": col.get("type", "INT"),
                    "nullable": col.get("nullable", True),
                    "is_primary_key": col.get("is_primary_key", False),
                    "is_unique": col.get("is_unique", False),
                }
                for col in cols
            ]
            for name, cols in columns.items()
        },
        "pks": {
            name: [c["name"] for c in cols if c.get("is_primary_key")]
            for name, cols in columns.items()
        },
        "unique": {},
        "fks": fks or [],
    }


def _orders_items_live(*, composite=False, with_customers=False):
    orders_cols = [
        {"name": "order_id", "type": "INT", "nullable": False, "is_primary_key": True},
        {"name": "order_date", "type": "DATETIME"},
    ]
    items_cols = [
        {"name": "order_item_id", "type": "INT", "nullable": False, "is_primary_key": True},
        {"name": "order_id", "type": "INT", "nullable": False},
        {"name": "quantity", "type": "INT"},
    ]
    fks = [{
        "constraint_name": "fk_order_items_order",
        "left_table": "order_items",
        "left_columns": ["order_id"],
        "right_table": "orders",
        "right_columns": ["order_id"],
    }]
    tables = {"orders": orders_cols, "order_items": items_cols}
    names = ["order_items", "orders"]
    if composite:
        orders_cols.append({"name": "org_id", "type": "INT", "nullable": False})
        items_cols.append({"name": "org_id", "type": "INT", "nullable": False})
        fks[0]["left_columns"] = ["order_id", "org_id"]
        fks[0]["right_columns"] = ["order_id", "org_id"]
    if with_customers:
        tables["customers"] = [
            {"name": "customer_id", "type": "INT", "nullable": False, "is_primary_key": True},
        ]
        orders_cols.append({"name": "customer_id", "type": "INT", "nullable": False})
        fks.append({
            "constraint_name": "fk_orders_customer",
            "left_table": "orders",
            "left_columns": ["customer_id"],
            "right_table": "customers",
            "right_columns": ["customer_id"],
        })
        names.append("customers")
    return build_query_schema_catalog(
        names,
        live=_live(tables, fks),
        schema_fp="fp-1",
        graph_version="g-1",
        company_code="co",
        connection_id=1,
    )


class TestProve:
    def test_not_needed_for_one_table(self):
        catalog = _orders_items_live()
        joins = build_join_catalog(catalog)
        result = joins.prove(["order_items"])
        assert result.status == "not_needed"
        assert result.proofs == []
        assert joins.prove([]).status == "not_needed"

    def test_exact_join_sql_order_items_to_orders(self):
        catalog = _orders_items_live()
        joins = build_join_catalog(catalog)
        result = joins.prove(["order_items", "orders"])
        assert result.status == "success"
        assert len(result.proofs) == 1
        proof = result.proofs[0]
        assert proof.join_sql == "order_items.order_id = orders.order_id"
        assert proof.authority == "live_fk"
        assert proof.authorized is True
        assert proof.left_table == "order_items"
        assert proof.right_table == "orders"
        assert proof.predicates[0].left_column == "order_id"
        assert proof.predicates[0].right_column == "order_id"

    def test_schema_qualified_table_names_prove_against_bare_catalog(self):
        catalog = _orders_items_live()
        joins = build_join_catalog(catalog)
        result = joins.prove(["public.order_items", "dbo.orders"])
        assert result.status == "success"
        assert result.proofs[0].join_sql == "order_items.order_id = orders.order_id"

    def test_unproved_join_when_no_catalogued_edge(self):
        catalog = build_query_schema_catalog(
            ["orders", "products"],
            live=_live({
                "orders": [{"name": "order_id", "type": "INT", "is_primary_key": True}],
                "products": [{"name": "product_id", "type": "INT", "is_primary_key": True}],
            }),
            company_code="co",
            connection_id=1,
        )
        joins = build_join_catalog(catalog)
        result = joins.prove(["orders", "products"])
        assert result.status == "unproved_join"
        assert result.proofs == []
        assert keep_connected_subject(["orders", "products"], joins) == ["orders"]

    def test_name_only_edge_rejected(self):
        catalog = build_query_schema_catalog(
            ["order_items", "orders"],
            live=_live({
                "orders": [{"name": "order_id", "type": "INT", "is_primary_key": True}],
                "order_items": [
                    {"name": "order_item_id", "type": "INT", "is_primary_key": True},
                    {"name": "order_id", "type": "INT"},
                ],
            }),
            company_code="co",
            connection_id=1,
        )
        joins = build_join_catalog(
            catalog,
            governed_edges=[{
                "left_table": "order_items",
                "right_table": "orders",
                "edge_type": "SEMANTIC",
                "record_key": "name-only",
            }],
        )
        assert joins.edges == []
        assert joins.prove(["order_items", "orders"]).status == "unproved_join"

    def test_composite_fk_kept_as_column_lists(self):
        catalog = _orders_items_live(composite=True)
        joins = build_join_catalog(catalog)
        result = joins.prove(["order_items", "orders"])
        assert result.status == "success"
        edge = joins.edges_between("order_items", "orders")[0]
        assert edge.left_columns == ["order_id", "org_id"]
        assert edge.right_columns == ["order_id", "org_id"]
        proof = result.proofs[0]
        assert proof.join_sql == (
            "order_items.order_id = orders.order_id"
            " AND order_items.org_id = orders.org_id"
        )
        assert [p.left_column for p in proof.predicates] == ["order_id", "org_id"]
        assert [p.right_column for p in proof.predicates] == ["order_id", "org_id"]


class TestAdjacencyAndValidation:
    def test_neighbors_and_connected(self):
        joins = build_join_catalog(_orders_items_live())
        assert set(joins.neighbors("order_items")) == {"orders"}
        assert set(joins.neighbors("ORDERS")) == {"order_items"}
        assert joins.connected(["order_items", "orders"]) is True
        assert joins.connected(["order_items"]) is True

    def test_does_not_inject_intermediate_tables(self):
        catalog = _orders_items_live(with_customers=True)
        joins = build_join_catalog(catalog)
        assert joins.connected(["order_items", "customers"]) is False
        result = joins.prove(["order_items", "customers"])
        assert result.status == "unproved_join"
        connected = joins.prove(["order_items", "orders", "customers"])
        assert connected.status == "success"
        assert {p.left_table for p in connected.proofs} | {p.right_table for p in connected.proofs} <= {
            "order_items", "orders", "customers",
        }

    def test_plan_join_bridge_tables_connects_before_prove(self):
        catalog = _orders_items_live(with_customers=True)
        joins = build_join_catalog(catalog)

        class _Adjacency:
            def neighbors(self, table: str) -> list[str]:
                return joins.neighbors(table)

        expanded = plan_join_bridge_tables(
            ["order_items", "customers"],
            _Adjacency(),
            allowed_tables=["order_items", "orders", "customers"],
        )
        assert "orders" in expanded
        result = joins.prove(expanded)
        assert result.status == "success"

    def test_unvalidated_semantic_columns_rejected(self):
        catalog = _orders_items_live()
        joins = build_join_catalog(
            catalog,
            governed_edges=[{
                "left_table": "order_items",
                "right_table": "orders",
                "left_column": "ghost_id",
                "right_column": "ghost_id",
                "edge_type": "SEMANTIC",
                "join_sql": "order_items.ghost_id = orders.ghost_id",
            }],
        )
        live_only = [e for e in joins.edges if e.authority == "governed"]
        assert live_only == []

    def test_validated_governed_semantic_is_kept(self):
        catalog = _orders_items_live()
        joins = build_join_catalog(
            catalog,
            governed_edges=[{
                "left_table": "order_items",
                "right_table": "orders",
                "left_column": "order_id",
                "right_column": "order_id",
                "edge_type": "SEMANTIC",
                "join_sql": "order_items.order_id = orders.order_id",
                "record_key": "rel:items:orders",
            }],
        )
        governed = [e for e in joins.edges if e.authority == "governed"]
        assert len(governed) == 1
        assert governed[0].edge_type == "SEMANTIC"
        assert governed[0].validated_against_catalog is True

    def test_governed_text_to_id_join_is_rejected(self):
        catalog = build_query_schema_catalog(
            ["customer_reviews", "order_reviews"],
            live=_live({
                "customer_reviews": [
                    {"name": "review_id", "type": "INT", "is_primary_key": True},
                    {"name": "review_text", "type": "TEXT"},
                ],
                "order_reviews": [
                    {"name": "review_id", "type": "CHAR(32)", "is_primary_key": True},
                    {"name": "review_score", "type": "INT"},
                ],
            }),
            company_code="co",
            connection_id=1,
        )
        joins = build_join_catalog(
            catalog,
            governed_edges=[{
                "left_table": "customer_reviews",
                "right_table": "order_reviews",
                "left_column": "review_text",
                "right_column": "review_id",
                "join_sql": (
                    "customer_reviews.review_text = order_reviews.review_id"
                ),
                "record_key": "rel_bogus_review_text",
            }],
        )
        assert joins.edges == []
        assert joins.prove(
            ["customer_reviews", "order_reviews"]
        ).status == "unproved_join"

    def test_approved_sql_catalogued_when_columns_exist(self):
        no_fk = build_query_schema_catalog(
            ["order_items", "orders"],
            live=_live({
                "orders": [{"name": "order_id", "type": "INT", "is_primary_key": True}],
                "order_items": [
                    {"name": "order_item_id", "type": "INT", "is_primary_key": True},
                    {"name": "order_id", "type": "INT"},
                ],
            }),
            company_code="co",
            connection_id=1,
        )
        joins = build_join_catalog(
            no_fk,
            approved_sql=[
                "SELECT 1 FROM order_items JOIN orders "
                "ON order_items.order_id = orders.order_id"
            ],
        )
        assert len(joins.edges) == 1
        assert joins.edges[0].authority == "approved_sql"
        result = joins.prove(["order_items", "orders"])
        assert result.status == "success"
        assert result.proofs[0].join_sql == "order_items.order_id = orders.order_id"

    def test_grow_commitment_marks_bridge(self):
        catalog = _orders_items_live(with_customers=True)
        commitments = [
            SchemaCommitment(table="order_items", commit_reason="coverage"),
            SchemaCommitment(
                table="orders",
                commit_reason="grow",
                covers_slots=["dimension:month"],
            ),
            SchemaCommitment(table="customers", commit_reason="coverage"),
        ]
        joins = build_join_catalog(catalog, commitments=commitments)
        result = joins.prove(
            ["order_items", "orders", "customers"],
            commitments=commitments,
        )
        assert result.status == "success"
        bridged = [p for p in result.proofs if p.bridge]
        assert bridged
        assert all(p.bridge_reason == "dimension:month" for p in bridged)

    def test_prove_includes_direct_edge_even_when_bfs_starts_at_bridge(self):
        catalog = build_query_schema_catalog(
            ["proposals", "proposal_stats", "proposals_other_view"],
            live=_live(
                {
                    "proposals": [
                        {"name": "proposal_id", "type": "INT", "is_primary_key": True},
                    ],
                    "proposal_stats": [
                        {"name": "id", "type": "INT", "is_primary_key": True},
                        {"name": "proposal_fk", "type": "INT"},
                        {"name": "view_fk", "type": "INT"},
                    ],
                    "proposals_other_view": [
                        {"name": "id", "type": "INT", "is_primary_key": True},
                        {"name": "proposal_fk", "type": "INT"},
                    ],
                },
                fks=[
                    {
                        "constraint_name": "fk_stats_proposal",
                        "left_table": "proposal_stats",
                        "left_columns": ["proposal_fk"],
                        "right_table": "proposals",
                        "right_columns": ["proposal_id"],
                    },
                    {
                        "constraint_name": "fk_stats_view",
                        "left_table": "proposal_stats",
                        "left_columns": ["view_fk"],
                        "right_table": "proposals_other_view",
                        "right_columns": ["id"],
                    },
                    {
                        "constraint_name": "fk_view_proposal",
                        "left_table": "proposals_other_view",
                        "left_columns": ["proposal_fk"],
                        "right_table": "proposals",
                        "right_columns": ["proposal_id"],
                    },
                ],
            ),
            company_code="co",
            connection_id=1,
        )
        joins = build_join_catalog(catalog)
        result = joins.prove(
            ["proposals_other_view", "proposals", "proposal_stats"]
        )
        assert result.status == "success"
        pairs = {
            frozenset({p.left_table, p.right_table}) for p in result.proofs
        }
        assert frozenset({"proposals", "proposal_stats"}) in pairs

    def test_name_aligned_fk_without_declared_constraint(self):
        catalog = build_query_schema_catalog(
            ["proposals", "proposal_stats"],
            live=_live({
                "proposals": [
                    {"name": "proposal_id", "type": "INT", "is_primary_key": True},
                ],
                "proposal_stats": [
                    {"name": "id", "type": "INT", "is_primary_key": True},
                    {"name": "proposal_fk", "type": "INT"},
                    {"name": "expected_revenue", "type": "DECIMAL"},
                ],
            }),
            company_code="co",
            connection_id=1,
        )
        joins = build_join_catalog(catalog)
        result = joins.prove(["proposals", "proposal_stats"])
        assert result.status == "success"
        assert len(result.proofs) == 1
        proof = result.proofs[0]
        assert {proof.left_table, proof.right_table} == {"proposals", "proposal_stats"}
        assert "proposal_fk" in proof.join_sql
        assert "proposal_id" in proof.join_sql

    def test_edges_from_governed_graph_shape(self):
        class FakeGraph:
            def edges(self, keys=True, data=True):
                return [(
                    "order_items",
                    "orders",
                    "rel:1",
                    {
                        "left_table": "order_items",
                        "right_table": "orders",
                        "left_column": "order_id",
                        "right_column": "order_id",
                        "join_sql": "order_items.order_id = orders.order_id",
                    },
                )]

        raw = edges_from_governed_graph(
            type("Gov", (), {"graph": FakeGraph(), "graph_version": "g-9"})()
        )
        assert raw[0]["left_table"] == "order_items"
        catalog = _orders_items_live()
        joins = build_join_catalog(
            catalog,
            governed_graph=type("Gov", (), {"graph": FakeGraph(), "graph_version": "g-9"})(),
        )
        governed = [e for e in joins.edges if e.authority == "governed"]
        assert governed[0].join_sql == "order_items.order_id = orders.order_id"
        assert governed[0].graph_version == "g-9"

    def test_governed_named_columns_without_live_catalog(self):
        joins = build_join_catalog(
            None,
            governed_edges=[{
                "left_table": "products",
                "right_table": "order_items",
                "left_column": "sku",
                "right_column": "item_code",
                "join_sql": "products.sku = order_items.item_code",
                "record_key": "rel:sku:item_code",
            }],
            column_types={
                ("products", "sku"): "VARCHAR(64)",
                ("order_items", "item_code"): "VARCHAR(64)",
            },
        )
        result = joins.prove(["products", "order_items"])
        assert result.status == "success"
        assert result.proofs[0].authority == "governed"
        assert result.proofs[0].join_sql == "products.sku = order_items.item_code"

    def test_name_only_governed_edge_without_catalog_cannot_prove(self):
        joins = build_join_catalog(
            None,
            governed_edges=[{
                "left_table": "products",
                "right_table": "order_items",
                "edge_type": "SEMANTIC",
                "record_key": "name-only",
            }],
        )
        assert joins.edges == []
        assert joins.prove(["products", "order_items"]).status == "unproved_join"

    def test_module_does_not_call_steiner_planner(self):
        import nlsql.commitment.join_catalog as mod
        source = inspect.getsource(mod)
        assert "plan_join_paths(" not in source
        assert "plan_governed_join_paths(" not in source
        assert inspect.iscoroutinefunction(load_governed_graph)
        assert JoinCatalog is not None
