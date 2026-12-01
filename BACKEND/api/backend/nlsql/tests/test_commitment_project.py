"""Tests for Phase 6a commitment compatibility projections."""

from nlsql.commitment.catalog import build_query_schema_catalog
from nlsql.commitment.join_catalog import build_join_catalog
from nlsql.commitment.project import (
    build_compatibility_projections,
    build_p2_grounded,
    project_column_context,
    project_grounded_tables,
    project_join_conditions,
    project_ranked_grounded_tables,
    project_rrf_score_breakdown,
)
from nlsql.commitment.types import (
    JoinProofSet,
    SchemaCandidate,
    SchemaCommitment,
)


def _catalog():
    return build_query_schema_catalog(
        ["order_items", "orders"],
        live={
            "columns": {
                "order_items": [
                    {
                        "name": "order_item_id",
                        "type": "INT",
                        "nullable": False,
                        "is_primary_key": True,
                    },
                    {
                        "name": "order_id",
                        "type": "INT",
                        "nullable": False,
                    },
                    {
                        "name": "quantity",
                        "type": "DECIMAL(10,2)",
                        "nullable": True,
                    },
                ],
                "orders": [
                    {
                        "name": "order_id",
                        "type": "INT",
                        "nullable": False,
                        "is_primary_key": True,
                    },
                    {
                        "name": "order_date",
                        "type": "DATETIME",
                        "nullable": True,
                    },
                ],
            },
            "pks": {
                "order_items": ["order_item_id"],
                "orders": ["order_id"],
            },
            "unique": {},
            "fks": [{
                "constraint_name": "fk_order_items_order",
                "left_table": "order_items",
                "left_columns": ["order_id"],
                "right_table": "orders",
                "right_columns": ["order_id"],
            }],
        },
        kb_columns=[
            {
                "table": "order_items",
                "column": "quantity",
                "role": "metric",
                "aggregation": "SUM",
                "semantic_label": "units sold",
            },
            {
                "table": "orders",
                "column": "order_date",
                "role": "temporal",
                "aggregation": "NONE",
                "semantic_label": "order month",
            },
        ],
        schema_fp="schema-v1",
        graph_version="graph-v2",
        company_code="acme",
        connection_id=7,
    )


def _commitments():
    return [
        SchemaCommitment(
            table="order_items",
            covers_slots=["entity:sales", "metric:count"],
            commit_reason="coverage",
        ),
        SchemaCommitment(
            table="orders",
            covers_slots=["dimension:month"],
            commit_reason="coverage",
        ),
    ]


def _candidates():
    return [
        SchemaCandidate(
            table="products",
            rrf_score=0.95,
            likelihood=0.8,
            arm_hits=["table_phrase"],
            phrase_rank=1,
            qdrant_scores={"table_phrase": 0.91},
            status="pruned",
            demotion_reason="no_uncovered_slot",
        ),
        SchemaCandidate(
            table="orders",
            rrf_score=0.7,
            likelihood=0.9,
            arm_hits=["column_phrase", "schema_exact:month"],
            phrase_rank=3,
            qdrant_scores={
                "column_phrase": 0.75,
                "schema_exact:month": 0.88,
            },
            status="committed",
        ),
        SchemaCandidate(
            table="order_items",
            rrf_score=0.9,
            likelihood=0.7,
            arm_hits=["table_phrase", "col_hint:quantity"],
            phrase_rank=2,
            qdrant_scores={
                "table_phrase": 0.82,
                "col_hint:quantity": 0.84,
            },
            status="committed",
        ),
    ]


def test_membership_ranking_and_rrf_trace_come_from_commitments():
    commitments = _commitments()
    candidates = _candidates()

    assert project_grounded_tables(commitments) == ["order_items", "orders"]
    assert project_ranked_grounded_tables(commitments, candidates) == [
        "order_items",
        "orders",
    ]

    breakdown = project_rrf_score_breakdown(candidates, commitments)
    assert [row["table"] for row in breakdown] == [
        "products",
        "order_items",
        "orders",
    ]
    assert [row["rank"] for row in breakdown] == [1, 2, 3]

    products = breakdown[0]
    assert products["in_final_grounded"] is False
    assert products["demotion_reason"] == "no_uncovered_slot"
    assert products["is_top2_phrase"] is True

    items = breakdown[1]
    assert items["in_final_grounded"] is True
    assert items["qdrant_table_phrase"] == 0.82
    assert items["qdrant_col_hints"] == 0.84

    orders = breakdown[2]
    assert orders["in_final_grounded"] is True
    assert orders["is_schema_exact"] is True
    assert orders["qdrant_col_phrase"] == 0.75


def test_catalog_and_join_proofs_project_to_compatibility_and_p2():
    catalog = _catalog()
    commitments = _commitments()
    proofs = build_join_catalog(catalog).prove(
        project_grounded_tables(commitments),
        commitments=commitments,
    )

    assert project_column_context(catalog, commitments) == {
        "order_items": ["order_item_id", "order_id", "quantity"],
        "orders": ["order_id", "order_date"],
    }
    assert project_join_conditions(proofs) == [{
        "from_table": "order_items",
        "from_col": "order_id",
        "to_table": "orders",
        "to_col": "order_id",
    }]

    projections = build_compatibility_projections(
        commitments,
        _candidates(),
        catalog,
        proofs,
    )
    assert projections["grounded_tables"] == ["order_items", "orders"]
    assert projections["ranked_grounded_tables"] == ["order_items", "orders"]
    assert projections["column_context"]["orders"] == ["order_id", "order_date"]
    assert projections["join_conditions"] == project_join_conditions(proofs)
    assert projections["rrf_score_breakdown"][0]["table"] == "products"

    p2 = build_p2_grounded(commitments, catalog, proofs)
    assert p2["tables"] == ["order_items", "orders"]
    assert "`order_items`" in p2["schema"]
    assert "`orders`" in p2["schema"]
    quantity = next(
        col for col in p2["columns"]["order_items"] if col["name"] == "quantity"
    )
    assert quantity["type"] == "DECIMAL(10,2)"
    assert quantity["type_family"] == "decimal"
    assert quantity["role"] == "metric"
    assert quantity["aggregation"] == "SUM"
    assert quantity["semantic_label"] == "units sold"
    assert p2["join_paths"] == [{
        "join_type": "INNER",
        "from_table": "order_items",
        "to_table": "orders",
        "condition": "order_items.order_id = orders.order_id",
        "authority": "live_fk",
        "companion_predicates": [],
    }]
    assert p2["join_proofs"] == proofs.model_dump()
    assert p2["schema_version"] == "schema-v1"
    assert p2["graph_version"] == "graph-v2"


def test_empty_projections_are_stable():
    catalog = build_query_schema_catalog(
        [],
        live={"columns": {}, "pks": {}, "unique": {}, "fks": []},
    )
    proofs = JoinProofSet(status="not_needed")

    assert build_compatibility_projections([], [], catalog, proofs) == {
        "grounded_tables": [],
        "ranked_grounded_tables": [],
        "column_context": {},
        "join_conditions": [],
        "rrf_score_breakdown": [],
    }
    assert build_p2_grounded([], catalog, proofs) == {
        "tables": [],
        "schema": "",
        "columns": {},
        "join_paths": [],
        "join_proofs": {"status": "not_needed", "proofs": []},
        "schema_version": "",
        "graph_version": "",
    }


def test_projections_without_catalog_use_column_hits():
    from nlsql.commitment.types import ColumnHit

    commitments = _commitments()
    candidates = [
        SchemaCandidate(
            table="order_items",
            column_hits=[ColumnHit(column="quantity")],
        ),
        SchemaCandidate(
            table="orders",
            column_hits=[ColumnHit(column="order_date")],
        ),
    ]
    projections = build_compatibility_projections(
        commitments,
        candidates,
        None,
        JoinProofSet(status="unproved_join"),
    )
    assert projections["grounded_tables"] == ["order_items", "orders"]
    assert projections["column_context"]["order_items"] == ["quantity"]
    assert projections["column_context"]["orders"] == ["order_date"]
    assert projections["join_conditions"] == []
