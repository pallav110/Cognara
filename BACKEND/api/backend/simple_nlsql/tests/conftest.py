"""Shared fixtures for simple_nlsql grain and graph tests."""

from __future__ import annotations

import pytest

from simple_nlsql.schema_explorer.candidate_grains import CandidateGrain
from simple_nlsql.schema_explorer.contracts import (
    ExplorerResult,
    ExplorerStats,
    ObservedColumn,
    ObservedTable,
    RelationshipCandidate,
)
from simple_nlsql.state import SimpleNLSQLState


@pytest.fixture(autouse=True)
def _disable_simple_nlsql_reasoning_stream(monkeypatch):
    """Keep unit tests on the fast ainvoke path unless explicitly enabled."""
    monkeypatch.setattr("simple_nlsql.settings.SIMPLE_NLSQL_STREAM_REASONING", False)


def validated_edge(
    *,
    left_table: str,
    left_column: str,
    right_table: str,
    right_column: str,
) -> RelationshipCandidate:
    return RelationshipCandidate(
        left_table=left_table,
        left_column=left_column,
        right_table=right_table,
        right_column=right_column,
        authority="suffix_pk_type",
        confidence="high",
        status="validated",
        reasons=["test"],
    )


def observed_table(
    table: str,
    *columns: ObservedColumn,
) -> ObservedTable:
    return ObservedTable(
        table=table,
        create_ddl=f"CREATE TABLE `{table}` ()",
        evidence_id=f"ev_{table}",
        primary_key=["id"],
        columns=list(columns),
    )


def col(name: str, data_type: str = "decimal(15,2)", comment: str | None = None) -> ObservedColumn:
    return ObservedColumn(name=name, data_type=data_type, comment=comment)


def result_5274() -> ExplorerResult:
    return ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="5274",
        observed_catalog={
            "products": observed_table(
                "products",
                col("product_id", "int(11)"),
                col("name", "varchar(255)"),
            ),
            "oim_job_items": observed_table(
                "oim_job_items",
                col("quantity"),
                col("product_fk", "int(11)"),
            ),
            "sales_order_items": observed_table(
                "sales_order_items",
                col("qty"),
                col("module", "varchar(50)"),
                col("module_id", "int(11)"),
            ),
            "invoice_items": observed_table(
                "invoice_items",
                col("qty_ordered"),
                col("job_item_fk", "int(11)"),
            ),
        },
        relationships=[
            validated_edge(
                left_table="oim_job_items",
                left_column="product_fk",
                right_table="products",
                right_column="product_id",
            ),
        ],
        stats=ExplorerStats(),
    )


def grain(
    grain_id: str,
    fact_table: str,
    metric_column: str,
    *,
    dimension_table: str = "",
    score: int = 50,
) -> CandidateGrain:
    return CandidateGrain(
        grain_id=grain_id,
        fact_table=fact_table,
        metric_column=metric_column,
        dimension_table=dimension_table,
        score=score,
        notes="test grain",
    )


def base_grain_state(**overrides) -> SimpleNLSQLState:
    grains = [
        grain("g0", "oim_job_items", "quantity", dimension_table="products", score=85),
        grain("g1", "invoice_items", "qty_ordered", score=70),
        grain("g2", "sales_order_items", "qty", score=55),
    ]
    state: SimpleNLSQLState = {
        "query": "give me top 5 most sold products",
        "structured_intent": {
            "metric": "units sold",
            "dimensions": ["product"],
            "output_preference": "chart",
            "summary": "top products by units sold",
        },
        "candidate_grains": [item.model_dump() for item in grains],
        "active_grain_index": 0,
        "tried_grains": [],
        "best_result_snapshot": {},
        "generated_sql": "SELECT p.name, SUM(oji.quantity) FROM oim_job_items oji JOIN products p ...",
        "sql_explanation": "used oim_job_items.quantity",
        "query_result": [
            {"name": "Widget", "units_sold": 0},
            {"name": "Gadget", "units_sold": 0},
        ],
        "rows_count": 5,
        "reflection_count": 0,
        "schema_explorer_result": result_5274().model_dump(),
        "sql_dialect": "mysql",
    }
    state.update(overrides)
    return state
