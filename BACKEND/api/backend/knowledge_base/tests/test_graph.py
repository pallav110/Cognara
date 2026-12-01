"""Tests for the current relational graph projection contract."""

import json

import pytest

from knowledge_base.graph.build_graph import (
    build_final_graph,
    build_temp_graph,
    parse_joins,
    parse_tables,
    serialize_graph,
)


def _tables():
    return [
        {
            "table_name": "orders",
            "columns": ["id", "customer_id", "product_id"],
            "primary_key": ["id"],
            "table_type": "transactional",
            "confidence": 0.98,
        },
        {
            "table_name": "customers",
            "columns": ["id"],
            "primary_key": ["id"],
            "table_type": "dimensional",
            "confidence": 0.98,
        },
        {
            "table_name": "products",
            "columns": ["id"],
            "primary_key": ["id"],
            "table_type": "dimensional",
            "confidence": 0.98,
        },
    ]


def _relationship(
    right_table: str,
    left_column: str,
    *,
    edge_type: str = "FK",
    confidence: float = 0.98,
    origin: str = "ddl",
):
    return {
        "left_table": "orders",
        "left_column": left_column,
        "right_table": right_table,
        "right_column": "id",
        "join_type": "INNER",
        "join_sql": f"orders.{left_column} = {right_table}.id",
        "origin": origin,
        "edge_type": edge_type,
        "confidence": confidence,
    }


@pytest.mark.asyncio
async def test_build_final_graph_from_pipeline_records():
    state = {
        "table_annotations": _tables(),
        "relationships_validated": [
            _relationship("customers", "customer_id"),
            _relationship("products", "product_id"),
        ],
    }

    result = await build_final_graph(state)
    graph = result["graph"]

    assert graph["statistics"]["tables"]["total"] == 3
    assert graph["statistics"]["joins"]["total"] == 2
    assert set(graph["tables"]) == {"orders", "customers", "products"}
    assert len(graph["components"]) == 1
    assert all(join["is_best_for_pair"] for join in graph["joins"])


@pytest.mark.asyncio
async def test_build_temp_graph_preserves_join_metadata():
    relationship = _relationship(
        "customers",
        "customer_id",
        edge_type="FEEDBACK",
        confidence=1.0,
        origin="user_feedback",
    )
    result = await build_temp_graph({
        "table_annotations": _tables(),
        "relationship_annotations": [relationship],
    })

    join = result["graph_temp"]["joins"][0]
    assert join["edge_type"] == "feedback"
    assert join["origin"] == "user_feedback"
    assert join["join_sql"] == "orders.customer_id = customers.id"
    assert join["weight"] == pytest.approx(0.10)


def test_parse_joins_retains_parallel_alternatives_and_selects_best():
    table_records = {
        "table_annotations": [
            {
                "id": table["table_name"],
                "structureddata": {"tablename": table["table_name"]},
                "metadata": {"columns": table["columns"]},
            }
            for table in _tables()
        ]
    }
    tables = parse_tables(table_records)
    relationships = {
        "relationship_annotations": [
            {
                "id": "semantic",
                "confidence": 0.80,
                "structureddata": {
                    "left_table": "orders",
                    "left_column": "customer_id",
                    "right_table": "customers",
                    "right_column": "id",
                    "edgetype": "SEMANTIC",
                    "origin": "ai",
                },
            },
            {
                "id": "feedback",
                "confidence": 1.0,
                "structureddata": {
                    "left_table": "orders",
                    "left_column": "customer_id",
                    "right_table": "customers",
                    "right_column": "id",
                    "edgetype": "FEEDBACK",
                    "origin": "user_feedback",
                },
            },
        ]
    }

    joins, pair_index = parse_joins(relationships, tables)

    assert len(joins) == 2
    assert len(pair_index["customers||orders"]) == 2
    best = [join for join in joins if join["is_best_for_pair"]]
    assert len(best) == 1
    assert best[0]["edge_type"] == "feedback"


def test_serialize_graph_round_trip(tmp_path):
    graph = {
        "tables": {"orders": {"columns": ["id"]}},
        "joins": [],
        "components": [["orders"]],
    }
    path = tmp_path / "graph.json"

    serialize_graph(graph, str(path))

    assert json.loads(path.read_text(encoding="utf-8")) == graph
