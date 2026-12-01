"""Golden end-to-end tests for schema commitment shapes A–D.

In-memory fixtures only: slots → candidates → tag → solve → catalog → prove
→ projections. Asserts candidate recall, committed table set, and exact join_sql.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from nlsql.commitment.catalog import build_query_schema_catalog
from nlsql.commitment.candidates import build_candidates
from nlsql.commitment.join_catalog import build_join_catalog
from nlsql.commitment.project import (
    build_compatibility_projections,
    build_p2_grounded,
)
from nlsql.commitment.slots import build_requirement_slots
from nlsql.commitment.solver import solve_commitments
from nlsql.commitment.tagging import tag_candidates


def _live(
    tables: dict[str, list[dict[str, Any]]],
    fks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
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
            for name, cols in tables.items()
        },
        "pks": {
            name: [c["name"] for c in cols if c.get("is_primary_key")]
            for name, cols in tables.items()
        },
        "unique": {},
        "fks": fks or [],
    }


@dataclass
class GoldenResult:
    candidate_tables: set[str]
    committed_tables: set[str]
    commitment_status: str
    join_status: str
    join_sql: list[str]
    demoted: dict[str, str | None] = field(default_factory=dict)
    grounded_tables: list[str] = field(default_factory=list)
    p2_join_paths: list[dict[str, Any]] = field(default_factory=list)


def _run_golden(
    intent: Mapping[str, Any],
    rrf_rows: Sequence[Mapping[str, Any]],
    *,
    live_tables: dict[str, list[dict[str, Any]]] | None = None,
    live_fks: list[dict[str, Any]] | None = None,
    kb_columns: Sequence[Any] | None = None,
    mandatory_filters: Sequence[Mapping[str, Any]] | None = None,
    hints: Mapping[str, Any] | None = None,
    glossary_hits: Sequence[Mapping[str, Any]] | None = None,
    origins: Mapping[str, Sequence[str]] | None = None,
    governed_edges: Sequence[Mapping[str, Any]] | None = None,
) -> GoldenResult:
    slot_result = build_requirement_slots(
        intent,
        hints=hints,
        glossary_hits=glossary_hits,
        mandatory_filters=mandatory_filters,
    )
    candidates = tag_candidates(
        slot_result.slots,
        build_candidates(rrf_rows, origins=origins),
    )
    joins = build_join_catalog(
        build_query_schema_catalog(
            [row["table"] for row in rrf_rows if row.get("table")],
            live=_live(live_tables or {}, live_fks),
            kb_columns=kb_columns,
            company_code="golden",
            connection_id=1,
            schema_fp="fp-golden",
            graph_version="g-golden",
        ),
        governed_edges=governed_edges,
    )
    solved = solve_commitments(
        slot_result.slots,
        candidates,
        slot_result.hard_precommit_names,
        joins,
    )
    committed_names = [c.table for c in solved.commitments]
    catalog = build_query_schema_catalog(
        committed_names,
        live=_live(live_tables or {}, live_fks),
        kb_columns=kb_columns,
        company_code="golden",
        connection_id=1,
        schema_fp="fp-golden",
        graph_version="g-golden",
    )
    proofs = build_join_catalog(
        catalog,
        governed_edges=governed_edges,
        commitments=solved.commitments,
    ).prove(committed_names, commitments=solved.commitments)
    projections = build_compatibility_projections(
        solved.commitments,
        solved.candidates,
        catalog,
        proofs,
    )
    p2 = build_p2_grounded(solved.commitments, catalog, proofs)

    return GoldenResult(
        candidate_tables={c.table for c in solved.candidates},
        committed_tables={c.table for c in solved.commitments},
        commitment_status=solved.commitment_status,
        join_status=proofs.status,
        join_sql=[proof.join_sql for proof in proofs.proofs],
        demoted={
            c.table: c.demotion_reason
            for c in solved.candidates
            if c.status == "pruned" and c.demotion_reason
        },
        grounded_tables=projections["grounded_tables"],
        p2_join_paths=p2["join_paths"],
    )


class TestGoldenA:
    """“total jobs” → one table, zero joins."""

    _NOISE = [
        {"table": "oim_jobs_others_view", "rrf_score": 0.85, "business_purpose": "jobs view"},
        {"table": "scheduled_jobs", "rrf_score": 0.75, "business_purpose": "scheduled work"},
        {"table": "job_design_spec", "rrf_score": 0.65, "business_purpose": "job specs"},
    ]
    _TARGET = {
        "table": "oim_jobs",
        "rrf_score": 0.95,
        "business_purpose": "Stores field service jobs",
    }

    def test_recall_commitment_and_not_needed_join(self):
        result = _run_golden(
            {"metric": "total jobs", "key_entities": ["jobs"]},
            [*self._NOISE, self._TARGET],
            live_tables={
                "oim_jobs": [
                    {"name": "job_id", "type": "INT", "is_primary_key": True},
                    {"name": "status", "type": "VARCHAR(32)"},
                ],
            },
        )

        assert "oim_jobs" in result.candidate_tables
        assert result.committed_tables == {"oim_jobs"}
        assert result.commitment_status == "success"
        assert result.join_status == "not_needed"
        assert result.join_sql == []
        assert result.grounded_tables == ["oim_jobs"]
        assert result.demoted.get("oim_jobs_others_view") == "no_uncovered_slot"
        assert len(result.candidate_tables) >= 4


class TestGoldenB:
    """“monthly sales count for all time” → fact table only; grain is SQL-derived."""

    _ROWS = [
        {
            "table": "order_items",
            "rrf_score": 0.9,
            "business_purpose": "Sales line items",
        },
        {
            "table": "orders",
            "rrf_score": 0.7,
            "has_time_columns": True,
            "column_hits": [{"column": "order_date", "role": "temporal"}],
        },
        {
            "table": "products",
            "rrf_score": 0.6,
            "business_purpose": "Product catalog for sales",
        },
    ]
    _LIVE = {
        "order_items": [
            {"name": "order_item_id", "type": "INT", "is_primary_key": True},
            {"name": "order_id", "type": "INT", "nullable": False},
            {"name": "quantity", "type": "INT"},
        ],
        "orders": [
            {"name": "order_id", "type": "INT", "is_primary_key": True},
            {"name": "order_date", "type": "DATETIME"},
        ],
        "products": [
            {"name": "product_id", "type": "INT", "is_primary_key": True},
            {"name": "name", "type": "VARCHAR(255)"},
        ],
    }
    _FKS = [{
        "constraint_name": "fk_order_items_order",
        "left_table": "order_items",
        "left_columns": ["order_id"],
        "right_table": "orders",
        "right_columns": ["order_id"],
    }]

    def test_two_table_commitment_and_exact_join_sql(self):
        result = _run_golden(
            {
                "metric": "count",
                "key_entities": ["sales"],
                "dimensions": ["month"],
                "time_range": "all time",
            },
            self._ROWS,
            live_tables=self._LIVE,
            live_fks=self._FKS,
            kb_columns=[
                {
                    "table": "orders",
                    "column": "order_date",
                    "role": "temporal",
                },
            ],
        )

        assert result.candidate_tables >= {"order_items", "orders", "products"}
        assert result.committed_tables == {"order_items"}
        assert result.commitment_status == "success"
        assert result.join_status == "not_needed"
        assert result.join_sql == []
        assert result.demoted.get("products") == "no_uncovered_slot"
        assert result.grounded_tables == ["order_items"]


class TestGoldenC:
    """Follow-up ranking → trend drops product tables."""

    _ROWS = [
        {
            "table": "products",
            "rrf_score": 1.0,
            "origins": ["prior_entity"],
            "business_purpose": "Product catalog",
        },
        {
            "table": "order_items",
            "rrf_score": 0.9,
            "business_purpose": "Sales line items",
        },
        {
            "table": "orders",
            "rrf_score": 0.8,
            "has_time_columns": True,
            "column_hits": [{"column": "order_date", "role": "temporal"}],
        },
    ]

    def test_follow_up_shrinks_to_sales_and_month(self):
        result = _run_golden(
            {
                "metric": "count",
                "key_entities": ["sales"],
                "dimensions": ["month"],
                "time_range": "all time",
                "output_preference": "trend",
            },
            self._ROWS,
            live_tables=TestGoldenB._LIVE,
            live_fks=TestGoldenB._FKS,
            origins={"products": ["prior_entity"]},
        )

        assert "products" in result.candidate_tables
        assert "products" not in result.committed_tables
        assert result.committed_tables == {"order_items"}
        assert result.join_sql == []
        assert result.demoted.get("products") == "no_hard_slot_coverage"


class TestGoldenD:
    """Mandatory filter grow adds groups with exact join_sql."""

    _ROWS = [
        {
            "table": "proposals",
            "rrf_score": 0.9,
            "business_purpose": "Grant proposals",
        },
        {
            "table": "groups",
            "rrf_score": 1.0,
            "origins": ["mandatory_join"],
            "column_hits": [{"column": "status"}],
        },
    ]
    _LIVE = {
        "proposals": [
            {"name": "proposal_id", "type": "INT", "is_primary_key": True},
            {"name": "group_fk", "type": "INT", "nullable": False},
        ],
        "groups": [
            {"name": "group_id", "type": "INT", "is_primary_key": True},
            {"name": "status", "type": "VARCHAR(32)"},
        ],
    }
    _FKS = [{
        "constraint_name": "fk_proposals_group",
        "left_table": "proposals",
        "left_columns": ["group_fk"],
        "right_table": "groups",
        "right_columns": ["group_id"],
    }]
    _MANDATORY = [{
        "sql_fragment": "groups.status = 'active'",
        "primary_table": "proposals",
        "requires_join": True,
        "join_table": "groups",
        "join_condition": "proposals.group_fk = groups.group_id",
    }]

    def test_mandatory_join_grow_and_proof(self):
        result = _run_golden(
            {"key_entities": ["proposals"]},
            self._ROWS,
            live_tables=self._LIVE,
            live_fks=self._FKS,
            mandatory_filters=self._MANDATORY,
            origins={"groups": ["mandatory_join"]},
        )

        assert result.candidate_tables >= {"proposals", "groups"}
        assert result.committed_tables == {"proposals", "groups"}
        assert result.commitment_status == "success"
        assert result.join_status == "success"
        assert result.join_sql == ["proposals.group_fk = groups.group_id"]
        assert result.p2_join_paths[0]["condition"] == (
            "proposals.group_fk = groups.group_id"
        )
        assert result.grounded_tables == ["proposals", "groups"]


class TestGoldenReviewCategoryScores:
    """Lowest average review scores by product category must not abstain."""

    _ROWS = [
        {
            "table": "customer_reviews",
            "rrf_score": 0.044,
            "business_purpose": (
                "This is a transactional feedback table that records customer "
                "sentiment and product experience over time. Also known as: "
                "product reviews, customer feedback, ratings, product feedback, "
                "user reviews."
            ),
            "column_hits": [
                {"column": "rating", "role": "regular", "aggregation": "NONE", "datatype": "INT"},
                {"column": "product_id"},
                {"column": "review_text"},
            ],
        },
        {
            "table": "order_reviews",
            "rrf_score": 0.043,
            "business_purpose": (
                "This is a transactional interaction table that supports service "
                "quality. Also known as: order feedback, post-purchase reviews."
            ),
            "column_hits": [
                {"column": "review_score", "role": "regular", "aggregation": "NONE"},
                {"column": "order_id"},
            ],
        },
        {
            "table": "products",
            "rrf_score": 0.024,
            "business_purpose": (
                "Products represents the product master data, describing each "
                "item sold along with category, descriptive attributes, media "
                "count, and physical dimensions."
            ),
            "column_hits": [
                {"column": "product_id"},
                {"column": "product_category_name"},
            ],
        },
    ]
    _LIVE = {
        "customer_reviews": [
            {"name": "review_id", "type": "INT", "is_primary_key": True},
            {"name": "product_id", "type": "INT", "nullable": False},
            {"name": "rating", "type": "INT"},
        ],
        "order_reviews": [
            {"name": "review_id", "type": "CHAR", "is_primary_key": True},
            {"name": "order_id", "type": "CHAR"},
            {"name": "review_score", "type": "INT"},
        ],
        "products": [
            {"name": "product_id", "type": "INT", "is_primary_key": True},
            {"name": "product_category_name", "type": "TEXT"},
        ],
    }
    _FKS = [{
        "constraint_name": "fk_customer_reviews_product",
        "left_table": "customer_reviews",
        "left_columns": ["product_id"],
        "right_table": "products",
        "right_columns": ["product_id"],
    }]

    def test_commits_reviews_and_products_not_empty(self):
        result = _run_golden(
            {
                "metric": "average review score",
                "key_entities": ["products", "reviews", "product categories"],
                "dimensions": ["product category"],
                "output_preference": "ranking",
            },
            self._ROWS,
            live_tables=self._LIVE,
            live_fks=self._FKS,
        )

        assert result.commitment_status == "success"
        assert result.committed_tables == {"customer_reviews", "products"}
        assert result.join_sql == [
            "customer_reviews.product_id = products.product_id"
        ]
        assert result.demoted.get("order_reviews") == "no_uncovered_slot"
        assert result.grounded_tables == ["customer_reviews", "products"]

    def test_grows_olist_path_when_review_table_has_no_direct_fk(self):
        rows = [
            {
                "table": "customer_reviews",
                "rrf_score": 0.044,
                "business_purpose": (
                    "This is a transactional feedback table that records customer "
                    "sentiment and product experience over time. Also known as: "
                    "product reviews, customer feedback, ratings, user reviews."
                ),
                "column_hits": [
                    {"column": "rating", "role": "regular", "aggregation": "NONE"},
                    {"column": "product_id"},
                ],
            },
            {
                "table": "order_reviews",
                "rrf_score": 0.043,
                "business_purpose": (
                    "This is a transactional interaction table that supports "
                    "service quality. Also known as: order feedback, reviews."
                ),
                "column_hits": [
                    {"column": "review_score", "role": "regular", "aggregation": "NONE"},
                    {"column": "order_id"},
                ],
            },
            {
                "table": "products",
                "rrf_score": 0.024,
                "business_purpose": (
                    "Products represents the product master data, describing each "
                    "item sold along with category."
                ),
                "column_hits": [
                    {"column": "product_id"},
                    {"column": "product_category_name"},
                ],
            },
            {
                "table": "orders",
                "rrf_score": 0.0,
                "origins": ["fk_neighbor"],
            },
            {
                "table": "order_items",
                "rrf_score": 0.0,
                "origins": ["fk_neighbor"],
            },
        ]
        live = {
            "customer_reviews": [
                {"name": "review_id", "type": "INT", "is_primary_key": True},
                {"name": "product_id", "type": "INT"},
                {"name": "rating", "type": "INT"},
            ],
            "order_reviews": [
                {"name": "review_id", "type": "CHAR", "is_primary_key": True},
                {"name": "order_id", "type": "CHAR", "nullable": False},
                {"name": "review_score", "type": "INT"},
            ],
            "orders": [
                {"name": "order_id", "type": "CHAR", "is_primary_key": True},
            ],
            "order_items": [
                {"name": "order_id", "type": "CHAR", "nullable": False},
                {"name": "product_id", "type": "CHAR", "nullable": False},
            ],
            "products": [
                {"name": "product_id", "type": "CHAR", "is_primary_key": True},
                {"name": "product_category_name", "type": "TEXT"},
            ],
        }
        fks = [
            {
                "constraint_name": "fk_order_reviews_order",
                "left_table": "order_reviews",
                "left_columns": ["order_id"],
                "right_table": "orders",
                "right_columns": ["order_id"],
            },
            {
                "constraint_name": "fk_order_items_order",
                "left_table": "order_items",
                "left_columns": ["order_id"],
                "right_table": "orders",
                "right_columns": ["order_id"],
            },
            {
                "constraint_name": "fk_order_items_product",
                "left_table": "order_items",
                "left_columns": ["product_id"],
                "right_table": "products",
                "right_columns": ["product_id"],
            },
        ]
        result = _run_golden(
            {
                "metric": "average review score",
                "key_entities": ["products", "reviews", "product categories"],
                "dimensions": ["product category"],
                "output_preference": "ranking",
            },
            rows,
            live_tables=live,
            live_fks=fks,
        )

        assert result.commitment_status == "success"
        assert result.committed_tables == {
            "order_reviews", "orders", "order_items", "products",
        }
        assert "customer_reviews" not in result.committed_tables
        assert "order_reviews.order_id = orders.order_id" in result.join_sql
        assert "order_items.order_id = orders.order_id" in result.join_sql
        assert "order_items.product_id = products.product_id" in result.join_sql

    def test_ignores_review_text_to_review_id_governed_edge(self):
        rows = [
            {
                "table": "customer_reviews",
                "rrf_score": 0.044,
                "business_purpose": (
                    "This is a transactional feedback table that records customer "
                    "sentiment and product experience over time. Also known as: "
                    "product reviews, customer feedback, ratings, user reviews."
                ),
                "column_hits": [
                    {"column": "rating", "role": "regular", "aggregation": "NONE"},
                    {"column": "product_id"},
                    {"column": "review_text", "datatype": "TEXT"},
                ],
            },
            {
                "table": "order_reviews",
                "rrf_score": 0.043,
                "business_purpose": (
                    "This is a transactional interaction table that supports "
                    "service quality. Also known as: order feedback, reviews."
                ),
                "column_hits": [
                    {"column": "review_score", "role": "regular", "aggregation": "NONE"},
                    {"column": "order_id"},
                    {"column": "review_id", "datatype": "CHAR(32)"},
                ],
            },
            {
                "table": "products",
                "rrf_score": 0.024,
                "business_purpose": (
                    "Products represents the product master data, describing each "
                    "item sold along with category."
                ),
                "column_hits": [
                    {"column": "product_id"},
                    {"column": "product_category_name"},
                ],
            },
            {
                "table": "orders",
                "rrf_score": 0.0,
                "origins": ["fk_neighbor"],
            },
            {
                "table": "order_items",
                "rrf_score": 0.0,
                "origins": ["fk_neighbor"],
            },
        ]
        live = {
            "customer_reviews": [
                {"name": "review_id", "type": "INT", "is_primary_key": True},
                {"name": "product_id", "type": "INT"},
                {"name": "rating", "type": "INT"},
                {"name": "review_text", "type": "TEXT"},
            ],
            "order_reviews": [
                {"name": "review_id", "type": "CHAR(32)", "is_primary_key": True},
                {"name": "order_id", "type": "CHAR", "nullable": False},
                {"name": "review_score", "type": "INT"},
            ],
            "orders": [
                {"name": "order_id", "type": "CHAR", "is_primary_key": True},
            ],
            "order_items": [
                {"name": "order_id", "type": "CHAR", "nullable": False},
                {"name": "product_id", "type": "CHAR", "nullable": False},
            ],
            "products": [
                {"name": "product_id", "type": "CHAR", "is_primary_key": True},
                {"name": "product_category_name", "type": "TEXT"},
            ],
        }
        fks = [
            {
                "constraint_name": "fk_order_reviews_order",
                "left_table": "order_reviews",
                "left_columns": ["order_id"],
                "right_table": "orders",
                "right_columns": ["order_id"],
            },
            {
                "constraint_name": "fk_order_items_order",
                "left_table": "order_items",
                "left_columns": ["order_id"],
                "right_table": "orders",
                "right_columns": ["order_id"],
            },
            {
                "constraint_name": "fk_order_items_product",
                "left_table": "order_items",
                "left_columns": ["product_id"],
                "right_table": "products",
                "right_columns": ["product_id"],
            },
        ]
        result = _run_golden(
            {
                "metric": "average review score",
                "key_entities": ["products", "reviews", "product categories"],
                "dimensions": ["product category"],
                "output_preference": "ranking",
            },
            rows,
            live_tables=live,
            live_fks=fks,
            governed_edges=[{
                "left_table": "customer_reviews",
                "right_table": "order_reviews",
                "left_column": "review_text",
                "right_column": "review_id",
                "join_sql": (
                    "customer_reviews.review_text = order_reviews.review_id"
                ),
                "record_key": "rel_66fa9f39ddc57170c744871aa29a91ff",
            }],
        )

        assert result.commitment_status == "success"
        assert result.committed_tables == {
            "order_reviews", "orders", "order_items", "products",
        }
        assert "customer_reviews" not in result.committed_tables
        assert all("review_text" not in sql for sql in result.join_sql)


class TestGoldenFollowUpCustomerCountByCategory:
    """Hinted customers + order_items + products must grow orders, not abstain."""

    _ROWS = [
        {
            "table": "customers",
            "rrf_score": 0.069,
            "column_hits": [{"column": "customer_id"}],
        },
        {
            "table": "order_items",
            "rrf_score": 0.093,
            "business_purpose": (
                "Order items records the individual products included in each "
                "order. Also known as: order lines, purchased items."
            ),
            "column_hits": [{"column": "order_id"}, {"column": "product_id"}],
        },
        {
            "table": "products",
            "rrf_score": 0.098,
            "column_hits": [
                {"column": "product_id"},
                {"column": "product_category_name"},
            ],
        },
        {
            "table": "orders",
            "rrf_score": 0.093,
            "business_purpose": "sales orders with customer identifiers",
            "column_hits": [{"column": "order_id"}, {"column": "customer_id"}],
            "origins": ["fk_neighbor"],
        },
    ]
    _LIVE = {
        "customers": [
            {"name": "customer_id", "type": "CHAR", "is_primary_key": True},
        ],
        "orders": [
            {"name": "order_id", "type": "CHAR", "is_primary_key": True},
            {"name": "customer_id", "type": "CHAR", "nullable": False},
        ],
        "order_items": [
            {"name": "order_id", "type": "CHAR", "is_primary_key": True},
            {"name": "order_item_id", "type": "INT", "is_primary_key": True},
            {"name": "product_id", "type": "CHAR", "nullable": False},
        ],
        "products": [
            {"name": "product_id", "type": "CHAR", "is_primary_key": True},
            {"name": "product_category_name", "type": "TEXT"},
        ],
    }
    _FKS = [
        {
            "constraint_name": "fk_orders_customer",
            "left_table": "orders",
            "left_columns": ["customer_id"],
            "right_table": "customers",
            "right_columns": ["customer_id"],
        },
        {
            "constraint_name": "fk_order_items_order",
            "left_table": "order_items",
            "left_columns": ["order_id"],
            "right_table": "orders",
            "right_columns": ["order_id"],
        },
        {
            "constraint_name": "fk_order_items_product",
            "left_table": "order_items",
            "left_columns": ["product_id"],
            "right_table": "products",
            "right_columns": ["product_id"],
        },
    ]

    def test_grows_orders_bridge_for_disconnected_hints(self):
        result = _run_golden(
            {
                "metric": "count of customers",
                "key_entities": ["customers", "order_items", "products"],
                "filters": ["product_category_name = pc_gamer"],
                "query_shape": "follow_up",
            },
            self._ROWS,
            live_tables=self._LIVE,
            live_fks=self._FKS,
            hints={"table_hints": ["customers", "order_items", "products"]},
            origins={"orders": ["fk_neighbor"]},
        )

        assert result.commitment_status == "success"
        assert result.committed_tables == {
            "customers", "orders", "order_items", "products",
        }
        assert result.join_status == "success"
        assert "orders.customer_id = customers.customer_id" in result.join_sql
        assert "order_items.order_id = orders.order_id" in result.join_sql
        assert "order_items.product_id = products.product_id" in result.join_sql
        assert result.grounded_tables == [
            "customers", "order_items", "products", "orders",
        ]


class TestGoldenHighRevenuePoorRatings:
    """Compound revenue + review-score metric must not abstain."""

    _ROWS = [
        {
            "table": "products",
            "rrf_score": 0.093,
            "business_purpose": (
                "Products represents the product master data, describing each "
                "item sold along with category."
            ),
            "column_hits": [
                {"column": "product_id"},
                {"column": "product_category_name"},
            ],
        },
        {
            "table": "order_reviews",
            "rrf_score": 0.093,
            "business_purpose": (
                "Post-purchase reviews. Also known as: customer ratings."
            ),
            "column_hits": [
                {"column": "review_score", "role": "regular", "aggregation": "NONE"},
                {"column": "order_id"},
            ],
        },
        {
            "table": "order_items",
            "rrf_score": 0.0,
            "column_hits": [
                {"column": "order_id"},
                {"column": "product_id"},
                {"column": "price", "role": "regular", "datatype": "DECIMAL"},
            ],
        },
        {
            "table": "order_payments",
            "rrf_score": 0.049,
            "column_hits": [
                {"column": "payment_value", "role": "regular", "datatype": "DECIMAL"},
                {"column": "order_id"},
            ],
        },
    ]
    _LIVE = {
        "products": [
            {"name": "product_id", "type": "CHAR", "is_primary_key": True},
            {"name": "product_category_name", "type": "TEXT"},
        ],
        "order_items": [
            {"name": "order_id", "type": "CHAR", "is_primary_key": True},
            {"name": "order_item_id", "type": "INT", "is_primary_key": True},
            {"name": "product_id", "type": "CHAR", "nullable": False},
            {"name": "price", "type": "DECIMAL"},
        ],
        "order_reviews": [
            {"name": "review_id", "type": "CHAR", "is_primary_key": True},
            {"name": "order_id", "type": "CHAR", "nullable": False},
            {"name": "review_score", "type": "INT"},
        ],
        "order_payments": [
            {"name": "order_id", "type": "CHAR", "is_primary_key": True},
            {"name": "payment_sequential", "type": "INT", "is_primary_key": True},
            {"name": "payment_value", "type": "DECIMAL"},
        ],
    }
    _FKS = [
        {
            "constraint_name": "fk_order_items_product",
            "left_table": "order_items",
            "left_columns": ["product_id"],
            "right_table": "products",
            "right_columns": ["product_id"],
        },
        {
            "constraint_name": "fk_order_reviews_order_items",
            "left_table": "order_reviews",
            "left_columns": ["order_id"],
            "right_table": "order_items",
            "right_columns": ["order_id"],
        },
        {
            "constraint_name": "fk_order_payments_order_items",
            "left_table": "order_payments",
            "left_columns": ["order_id"],
            "right_table": "order_items",
            "right_columns": ["order_id"],
        },
    ]

    def test_commits_category_revenue_and_review_tables(self):
        result = _run_golden(
            {
                "metric": "revenue and average review score",
                "key_entities": [
                    "products", "order_items", "order_reviews",
                    "revenue", "customer ratings",
                ],
                "dimensions": ["product category"],
            },
            self._ROWS,
            live_tables=self._LIVE,
            live_fks=self._FKS,
            hints={"table_hints": ["products", "order_items", "order_reviews"]},
        )

        assert result.commitment_status == "success"
        assert {"products", "order_items", "order_reviews"} <= result.committed_tables
        assert result.join_status == "success"
        assert "order_items.product_id = products.product_id" in result.join_sql
        assert "order_reviews.order_id = order_items.order_id" in result.join_sql


class TestGoldenSellerRevenuePoorRatings:
    """Live phrasing 'revenue and customer ratings' must cover review_score."""

    _ROWS = [
        {
            "table": "order_reviews",
            "rrf_score": 0.043866,
            "business_purpose": (
                "This is a transactional interaction table that supports service "
                "quality. Also known as: order feedback, post-purchase reviews, "
                "customer ratings."
            ),
            "column_hits": [
                {"column": "review_score", "role": "regular", "aggregation": "NONE"},
                {"column": "order_id"},
            ],
        },
        {
            "table": "sellers",
            "rrf_score": 0.02459,
            "business_purpose": (
                "Sellers contains seller master information, including location "
                "details for each marketplace seller."
            ),
            "column_hits": [
                {"column": "seller_id"},
                {"column": "seller_city"},
            ],
        },
        {
            "table": "customer_reviews",
            "rrf_score": 0.02381,
            "business_purpose": (
                "This is a transactional feedback table that records customer "
                "sentiment. Also known as: product reviews, customer feedback, "
                "ratings."
            ),
            "column_hits": [
                {"column": "rating", "role": "regular", "aggregation": "NONE"},
                {"column": "product_id"},
                {"column": "customer_id"},
            ],
        },
        {
            "table": "order_items",
            "rrf_score": 0.019355,
            "column_hits": [
                {"column": "price", "role": "regular", "datatype": "DECIMAL"},
                {"column": "seller_id"},
                {"column": "order_id"},
            ],
        },
    ]
    _LIVE = {
        "sellers": [
            {"name": "seller_id", "type": "CHAR", "is_primary_key": True},
            {"name": "seller_city", "type": "TEXT"},
        ],
        "order_items": [
            {"name": "order_id", "type": "CHAR", "is_primary_key": True},
            {"name": "order_item_id", "type": "INT", "is_primary_key": True},
            {"name": "seller_id", "type": "CHAR", "nullable": False},
            {"name": "price", "type": "DECIMAL"},
        ],
        "order_reviews": [
            {"name": "review_id", "type": "CHAR", "is_primary_key": True},
            {"name": "order_id", "type": "CHAR", "nullable": False},
            {"name": "review_score", "type": "INT"},
        ],
        "customer_reviews": [
            {"name": "review_id", "type": "INT", "is_primary_key": True},
            {"name": "product_id", "type": "INT"},
            {"name": "rating", "type": "INT"},
        ],
    }
    _FKS = [
        {
            "constraint_name": "fk_order_items_seller",
            "left_table": "order_items",
            "left_columns": ["seller_id"],
            "right_table": "sellers",
            "right_columns": ["seller_id"],
        },
        {
            "constraint_name": "fk_order_reviews_order_items",
            "left_table": "order_reviews",
            "left_columns": ["order_id"],
            "right_table": "order_items",
            "right_columns": ["order_id"],
        },
    ]

    def test_commits_sellers_revenue_and_review_score(self):
        result = _run_golden(
            {
                "metric": "revenue and customer ratings",
                "key_entities": ["sellers", "revenue", "customer ratings"],
                "dimensions": ["seller"],
            },
            self._ROWS,
            live_tables=self._LIVE,
            live_fks=self._FKS,
            origins={"sellers": ["retrieval", "query_token", "fk_neighbor"]},
        )

        assert result.commitment_status == "success"
        assert {"sellers", "order_items", "order_reviews"} <= result.committed_tables
        assert "customer_reviews" not in result.committed_tables
        assert result.join_status == "success"
        assert "order_items.seller_id = sellers.seller_id" in result.join_sql
        assert "order_reviews.order_id = order_items.order_id" in result.join_sql
        assert result.demoted.get("customer_reviews") in {
            "no_uncovered_slot",
            "unconnected",
            "not_selected",
        }


class TestGoldenTopSoldProducts:
    """Live phrasing 'units sold' must cover Olist order_items with no quantity column."""

    _ROWS = [
        {
            "table": "order_items",
            "rrf_score": 0.093443,
            "business_purpose": (
                "Order items records the individual products included in each "
                "order. This is a transactional line-item table."
            ),
            "column_hits": [
                {"column": "product_id"},
                {"column": "price"},
                {"column": "order_item_id"},
            ],
        },
        {
            "table": "products",
            "rrf_score": 0.092729,
            "business_purpose": (
                "Products represents the product master data, describing each "
                "item sold along with category."
            ),
            "column_hits": [
                {"column": "product_id"},
                {"column": "product_category_name"},
            ],
        },
        {
            "table": "orders",
            "rrf_score": 0.072197,
            "business_purpose": "sales orders, order header",
            "column_hits": [{"column": "order_id"}],
        },
    ]
    _LIVE = {
        "order_items": [
            {"name": "order_item_id", "type": "INT", "is_primary_key": True},
            {"name": "order_id", "type": "CHAR"},
            {"name": "product_id", "type": "CHAR", "nullable": False},
            {"name": "price", "type": "DECIMAL"},
        ],
        "products": [
            {"name": "product_id", "type": "CHAR", "is_primary_key": True},
            {"name": "product_category_name", "type": "TEXT"},
        ],
        "orders": [
            {"name": "order_id", "type": "CHAR", "is_primary_key": True},
        ],
    }
    _FKS = [{
        "constraint_name": "fk_order_items_product",
        "left_table": "order_items",
        "left_columns": ["product_id"],
        "right_table": "products",
        "right_columns": ["product_id"],
    }]

    def test_commits_products_and_order_items(self):
        result = _run_golden(
            {
                "metric": "units sold",
                "key_entities": ["products", "order_items"],
                "dimensions": ["product"],
            },
            self._ROWS,
            live_tables=self._LIVE,
            live_fks=self._FKS,
            hints={"table_hints": ["order_items", "products"]},
        )

        assert result.commitment_status == "success"
        assert result.committed_tables == {"products", "order_items"}
        assert "orders" not in result.committed_tables
        assert result.join_status == "success"
        assert result.join_sql == ["order_items.product_id = products.product_id"]
        assert set(result.grounded_tables) == {"products", "order_items"}
