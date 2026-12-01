"""Tests for the pure Phase 4 schema-commitment solver."""
from collections.abc import Sequence

from nlsql.commitment.candidates import build_candidates
from nlsql.commitment.slots import build_requirement_slots
from nlsql.commitment.solver import SolveResult, solve_commitments
from nlsql.commitment.tagging import tag_candidates
from nlsql.commitment.types import SchemaCommitment, SchemaCandidate


class FakeJoinIndex:
    def __init__(self, adjacency: dict[str, set[str]] | None = None):
        self.adjacency = adjacency or {}

    def neighbors(self, table: str) -> Sequence[str]:
        return sorted(self.adjacency.get(table, set()))

    def connected(self, tables: Sequence[str]) -> bool:
        wanted = set(tables)
        if len(wanted) <= 1:
            return True
        seen: set[str] = set()
        pending = [next(iter(wanted))]
        while pending:
            table = pending.pop()
            if table in seen:
                continue
            seen.add(table)
            pending.extend(self.adjacency.get(table, set()) & wanted - seen)
        return seen == wanted


def _solve(
    intent,
    rows,
    *,
    adjacency=None,
    hard=(),
    mandatory_filters=None,
    resolved_commitments=None,
):
    slots = build_requirement_slots(
        intent,
        mandatory_filters=mandatory_filters,
    ).slots
    candidates = tag_candidates(slots, build_candidates(rows))
    return solve_commitments(
        slots,
        candidates,
        hard,
        FakeJoinIndex(adjacency),
        resolved_commitments=resolved_commitments,
    )


def _commitment_tables(result):
    return {commitment.table for commitment in result.commitments}


def _candidate(result, table):
    return next(candidate for candidate in result.candidates if candidate.table == table)


def test_a_one_table_covers_entity_and_count():
    result = _solve(
        {"metric": "total jobs", "key_entities": ["jobs"]},
        [{
            "table": "oim_jobs",
            "rrf_score": 0.8,
            "business_purpose": "Stores field service jobs",
        }],
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"oim_jobs"}
    assert set(result.commitments[0].covers_slots) == {"entity:jobs", "metric:count"}
    assert result.commitments[0].commit_reason == "coverage"
    assert result.uncovered_slot_ids == []


def test_b_two_table_time_dimension_demotes_products():
    result = _solve(
        {
            "metric": "count",
            "key_entities": ["sales"],
            "dimensions": ["month"],
            "time_range": "all time",
        },
        [
            {
                "table": "order_items",
                "rrf_score": 0.9,
                "business_purpose": "Sales line items",
            },
            {
                "table": "orders",
                "rrf_score": 0.7,
                "has_time_columns": True,
            },
            {
                "table": "products",
                "rrf_score": 0.6,
                "business_purpose": "Product catalog for sales",
            },
        ],
        adjacency={
            "order_items": {"orders", "products"},
            "orders": {"order_items"},
            "products": {"order_items"},
        },
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"order_items"}
    products = _candidate(result, "products")
    assert products.status == "pruned"
    assert products.demotion_reason == "no_uncovered_slot"
    assert _candidate(result, "orders").demotion_reason == "not_selected"


def test_c_prior_entity_product_is_not_hard_kept_on_follow_up():
    result = _solve(
        {
            "metric": "count",
            "key_entities": ["sales"],
            "dimensions": ["month"],
        },
        [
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
            },
        ],
        adjacency={
            "order_items": {"orders", "products"},
            "orders": {"order_items"},
            "products": {"order_items"},
        },
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"order_items"}
    assert _candidate(result, "products").demotion_reason == "no_hard_slot_coverage"


def test_d_mandatory_join_table_grows_after_initial_cover():
    mandatory = [{
        "sql_fragment": "groups.status = 'active'",
        "primary_table": "proposals",
        "requires_join": True,
        "join_table": "groups",
        "join_condition": "proposals.group_fk = groups.group_id",
    }]
    result = _solve(
        {"key_entities": ["proposals"]},
        [
            {
                "table": "proposals",
                "rrf_score": 0.9,
                "business_purpose": "Grant proposals",
            },
            {
                "table": "groups",
                # Even a higher retrieval score cannot turn a named mandatory
                # join into an ordinary coverage commitment.
                "rrf_score": 1.0,
                "origins": ["mandatory_join"],
                "column_hits": [{"column": "status"}],
            },
        ],
        adjacency={
            "proposals": {"groups"},
            "groups": {"proposals"},
        },
        mandatory_filters=mandatory,
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"proposals", "groups"}
    group = next(c for c in result.commitments if c.table == "groups")
    assert group.commit_reason == "mandatory_join"
    assert group.covers_slots == [
        next(slot.slot_id for slot in result.slots if slot.requires_join)
    ]
    assert any(event.action == "mandatory" and event.table == "groups"
               for event in result.promotion_trace)


def test_unconnected_covering_candidate_is_dropped():
    result = _solve(
        {"key_entities": ["orders"], "dimensions": ["region"]},
        [
            {
                "table": "orders",
                "rrf_score": 0.9,
                "business_purpose": "Customer orders",
            },
            {
                "table": "regions",
                "rrf_score": 0.8,
                "column_hits": [{"column": "region"}],
            },
        ],
        hard=["orders"],
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"orders"}
    assert "dimension:region" in result.uncovered_slot_ids


def test_leftover_time_grain_does_not_abstain_committed_entity():
    result = _solve(
        {
            "metric": "count",
            "key_entities": ["proposals"],
            "dimensions": ["month"],
            "time_range": "last 5 years",
        },
        [{
            "table": "proposals",
            "rrf_score": 0.9,
            "business_purpose": "Stores proposals",
            "has_time_columns": False,
            "column_hits": [{"column": "id", "role": "identifier"}],
        }],
        hard=["proposals"],
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"proposals"}
    assert "entity:proposals" not in result.uncovered_slot_ids
    assert "metric:count" not in result.uncovered_slot_ids
    assert "dimension:month" in result.uncovered_slot_ids
    assert "time:last_5_years" in result.uncovered_slot_ids


def test_total_open_proposals_today_commits_entity_table():
    result = _solve(
        {
            "metric": "total open proposals",
            "key_entities": ["proposals"],
            "filters": ["proposal_status = open"],
            "time_range": "today",
        },
        [{
            "table": "proposals",
            "rrf_score": 0.9,
            "business_purpose": "sales proposals",
            "column_hits": [
                {"column": "status", "role": "regular", "datatype": "ENUM"},
                {"column": "created_at", "role": "regular", "datatype": "TIMESTAMP"},
            ],
        }],
        hard=["proposals"],
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"proposals"}
    assert "metric:count" not in result.uncovered_slot_ids
    assert "entity:proposals" not in result.uncovered_slot_ids


def test_leftover_metric_with_no_covering_candidate_does_not_abstain():
    result = _solve(
        {
            "metric": "pipeline_volume",
            "key_entities": ["proposals"],
        },
        [{
            "table": "proposals",
            "rrf_score": 0.9,
            "business_purpose": "sales proposals",
            "column_hits": [{"column": "status", "datatype": "ENUM"}],
        }],
        hard=["proposals"],
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"proposals"}
    assert "metric:pipeline_volume" in result.uncovered_slot_ids


def test_leftover_metric_on_unconnected_table_stays_unbound():
    result = _solve(
        {
            "metric": "revenue",
            "key_entities": ["orders"],
        },
        [
            {
                "table": "orders",
                "rrf_score": 0.9,
                "business_purpose": "Customer orders",
            },
            {
                "table": "payments",
                "rrf_score": 0.8,
                "column_hits": [{
                    "column": "revenue",
                    "role": "metric",
                    "aggregation": "SUM",
                }],
            },
        ],
        hard=["orders"],
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"orders"}
    assert "metric:revenue" in result.uncovered_slot_ids


def test_proposals_count_monthly_trend_commits_entity_table():
    result = _solve(
        {
            "metric": "proposals count",
            "key_entities": ["proposals"],
            "dimensions": ["month"],
            "time_range": "last 5 years",
        },
        [{
            "table": "proposals",
            "rrf_score": 0.9,
            "business_purpose": "sales proposals",
            "has_time_columns": False,
            "column_hits": [
                {"column": "created_at", "role": "regular", "datatype": "TIMESTAMP"},
                {"column": "event_date", "role": "regular", "datatype": "DATE"},
            ],
        }],
        hard=["proposals"],
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"proposals"}
    assert result.uncovered_slot_ids == []
    assert set(result.commitments[0].covers_slots) >= {
        "entity:proposals",
        "metric:count",
        "dimension:month",
        "time:last_5_years",
    }


def test_top_rrf_fallback_commits_when_no_candidate_covers_a_hard_slot():
    result = _solve(
        {"key_entities": ["jobs"]},
        [{
            "table": "products",
            "rrf_score": 0.8,
            "business_purpose": "Product catalog",
        }],
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"products"}
    assert result.uncovered_slot_ids == ["entity:jobs"]


def test_tied_minimal_covers_commit_higher_try_order_table():
    result = _solve(
        {"metric": "count", "key_entities": ["jobs"]},
        [
            {
                "table": "active_jobs",
                "rrf_score": 0.8,
                "likelihood": 0.9,
                "business_purpose": "Active jobs",
            },
            {
                "table": "archived_jobs",
                "rrf_score": 0.8,
                "likelihood": 0.9,
                "business_purpose": "Archived jobs",
            },
        ],
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"active_jobs"}
    assert result.clarify_options == []
    alt_tables = {
        event.table
        for event in result.promotion_trace
        if event.reason == "schema_alternative:tied_cover"
    }
    assert "archived_jobs" in alt_tables


def test_tie_resolution_commits_instead_of_re_asking():
    rows = [
        {
            "table": "active_jobs",
            "rrf_score": 0.8,
            "likelihood": 0.9,
            "business_purpose": "Active jobs",
        },
        {
            "table": "archived_jobs",
            "rrf_score": 0.8,
            "likelihood": 0.9,
            "business_purpose": "Archived jobs",
        },
    ]
    intent = {"metric": "count", "key_entities": ["jobs"]}
    result = _solve(intent, rows)

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"active_jobs"}
    assert result.clarify_options == []


def test_coerce_clarify_with_commitments_becomes_success():
    from nlsql.supervisor.grounding_node import _coerce_clarify_solve_result

    raw = SolveResult(
        slots=[],
        candidates=[SchemaCandidate(table="orders", rrf_score=0.9)],
        commitments=[SchemaCommitment(table="orders", covers_slots=["entity:orders"])],
        commitment_status="clarify",
        clarify_options=[{"table": "orders", "slot_id": "entity:orders"}],
    )
    coerced = _coerce_clarify_solve_result(raw)
    assert coerced.commitment_status == "success"
    assert coerced.clarify_options == []


def test_coerce_clarify_without_commitments_becomes_abstain():
    from nlsql.supervisor.grounding_node import _coerce_clarify_solve_result

    raw = SolveResult(
        slots=[],
        candidates=[SchemaCandidate(table="orders", rrf_score=0.9)],
        commitments=[],
        commitment_status="clarify",
        clarify_options=[{"table": "orders", "slot_id": "entity:orders"}],
    )
    coerced = _coerce_clarify_solve_result(raw)
    assert coerced.commitment_status == "abstain"
    assert coerced.clarify_options == []


def test_total_orders_metric_without_key_entities_hard_precommit_succeeds():
    result = _solve(
        {"metric": "total orders", "key_entities": []},
        [
            {
                "table": "orders",
                "rrf_score": 0.95,
                "likelihood": 0.9,
                "business_purpose": "Customer orders",
            },
            {
                "table": "order_items",
                "rrf_score": 0.90,
                "likelihood": 0.9,
                "business_purpose": "Line items for orders",
                "column_hits": [{"column": "order_id", "role": "identifier"}],
            },
            {
                "table": "order_payments",
                "rrf_score": 0.90,
                "likelihood": 0.9,
                "business_purpose": "Payments for orders",
                "column_hits": [{"column": "order_id", "role": "identifier"}],
            },
            {
                "table": "order_reviews",
                "rrf_score": 0.90,
                "likelihood": 0.9,
                "business_purpose": "Reviews for orders",
                "column_hits": [{"column": "order_id", "role": "identifier"}],
            },
        ],
        hard=["orders"],
        adjacency={
            "orders": {"order_items", "order_payments", "order_reviews"},
            "order_items": {"orders"},
            "order_payments": {"orders"},
            "order_reviews": {"orders"},
        },
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"orders"}
    assert result.clarify_options == []


def test_higher_likelihood_breaks_equal_rrf_tie_without_clarification():
    result = _solve(
        {"metric": "count", "key_entities": ["jobs"]},
        [
            {
                "table": "active_jobs",
                "rrf_score": 0.8,
                "likelihood": 0.9,
                "business_purpose": "Active jobs",
            },
            {
                "table": "archived_jobs",
                "rrf_score": 0.8,
                "likelihood": 0.4,
                "business_purpose": "Archived jobs",
            },
        ],
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"active_jobs"}
    assert _candidate(result, "archived_jobs").demotion_reason == "no_uncovered_slot"


def test_skips_isolated_cover_and_grows_join_path():
    result = _solve(
        {
            "metric": "average review score",
            "key_entities": ["products", "reviews", "product categories"],
            "dimensions": ["product category"],
        },
        [
            {
                "table": "customer_reviews",
                "rrf_score": 0.9,
                "business_purpose": "user reviews",
                "column_hits": [
                    {"column": "rating", "role": "regular", "aggregation": "NONE"},
                ],
            },
            {
                "table": "order_reviews",
                "rrf_score": 0.8,
                "business_purpose": "order feedback reviews",
                "column_hits": [
                    {"column": "review_score", "role": "regular", "aggregation": "NONE"},
                ],
            },
            {
                "table": "products",
                "rrf_score": 0.4,
                "business_purpose": "Products catalog with category attributes",
                "column_hits": [{"column": "product_category_name"}],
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
        ],
        adjacency={
            "order_reviews": {"orders"},
            "orders": {"order_reviews", "order_items"},
            "order_items": {"orders", "products"},
            "products": {"order_items"},
        },
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {
        "order_reviews", "orders", "order_items", "products",
    }
    assert "customer_reviews" not in _commitment_tables(result)
    assert _candidate(result, "customer_reviews").demotion_reason == (
        "no_uncovered_slot"
    )


def test_disconnected_hard_precommits_grow_join_bridge():
    """Hints covering all hard slots still grow the missing join table."""
    result = _solve(
        {
            "metric": "count of customers",
            "key_entities": ["customers", "order_items", "products"],
            "filters": ["product_category_name = pc_gamer"],
        },
        [
            {
                "table": "customers",
                "rrf_score": 0.07,
                "column_hits": [{"column": "customer_id"}],
            },
            {
                "table": "order_items",
                "rrf_score": 0.09,
                "business_purpose": (
                    "Order items records the individual products included "
                    "in each order"
                ),
                "column_hits": [{"column": "product_id"}, {"column": "order_id"}],
            },
            {
                "table": "products",
                "rrf_score": 0.10,
                "column_hits": [
                    {"column": "product_id"},
                    {"column": "product_category_name"},
                ],
            },
            {
                "table": "orders",
                "rrf_score": 0.09,
                "business_purpose": "sales orders",
                "column_hits": [{"column": "customer_id"}, {"column": "order_id"}],
            },
        ],
        hard=["customers", "order_items", "products"],
        adjacency={
            "customers": {"orders"},
            "orders": {"customers", "order_items"},
            "order_items": {"orders", "products"},
            "products": {"order_items"},
        },
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {
        "customers", "orders", "order_items", "products",
    }
    orders = next(c for c in result.commitments if c.table == "orders")
    assert orders.commit_reason == "grow"
    assert orders.hard is False
    assert any(
        event.action == "grow"
        and event.table == "orders"
        and "connect committed tables" in event.reason
        for event in result.promotion_trace
    )


def test_disconnected_hard_precommits_drop_extras_when_no_path():
    result = _solve(
        {"key_entities": ["customers", "products"]},
        [
            {
                "table": "customers",
                "rrf_score": 0.9,
                "business_purpose": "customer master",
            },
            {
                "table": "products",
                "rrf_score": 0.8,
                "business_purpose": "product catalog",
            },
        ],
        hard=["customers", "products"],
        adjacency={},
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"customers"}
    assert not any(event.action == "grow" for event in result.promotion_trace)


def test_disconnected_hard_precommits_kept_when_spice_flag():
    from nlsql.commitment.candidates import build_candidates
    from nlsql.commitment.solver import solve_commitments
    from nlsql.commitment.slots import build_requirement_slots
    from nlsql.commitment.tagging import tag_candidates

    slots = build_requirement_slots(
        {"key_entities": ["notifications", "task_userdetails"]},
    ).slots
    candidates = tag_candidates(
        slots,
        build_candidates(
            [
                {
                    "table": "notifications",
                    "rrf_score": 0.9,
                    "business_purpose": "mongo notifications",
                },
                {
                    "table": "task_userdetails",
                    "rrf_score": 0.8,
                    "business_purpose": "mysql users",
                },
            ]
        ),
    )
    result = solve_commitments(
        slots,
        candidates,
        ["notifications", "task_userdetails"],
        FakeJoinIndex({}),
        keep_disconnected_hard_precommits=True,
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"notifications", "task_userdetails"}
    assert all(item.hard for item in result.commitments)


def test_spice_flag_prunes_soft_label_adjuncts():
    from nlsql.commitment.candidates import build_candidates
    from nlsql.commitment.solver import solve_commitments
    from nlsql.commitment.slots import build_requirement_slots
    from nlsql.commitment.tagging import tag_candidates

    slots = build_requirement_slots(
        {"key_entities": ["notifications", "task_userdetails"]},
    ).slots
    candidates = tag_candidates(
        slots,
        build_candidates(
            [
                {
                    "table": "notifications",
                    "rrf_score": 0.9,
                    "column_hits": [{"column": "user_id"}],
                },
                {
                    "table": "task_userdetails",
                    "rrf_score": 0.85,
                    "column_hits": [
                        {"column": "id"},
                        {"column": "name"},
                    ],
                },
                {
                    "table": "user_last_seen",
                    "rrf_score": 0.5,
                    "column_hits": [
                        {"column": "user_id"},
                        {"column": "last_seen"},
                    ],
                },
            ]
        ),
    )
    result = solve_commitments(
        slots,
        candidates,
        ["notifications", "task_userdetails"],
        FakeJoinIndex({
            "task_userdetails": {"user_last_seen"},
            "user_last_seen": {"task_userdetails"},
        }),
        keep_disconnected_hard_precommits=True,
    )

    assert _commitment_tables(result) == {"notifications", "task_userdetails"}
    assert "user_last_seen" not in _commitment_tables(result)


def test_spice_flag_keeps_soft_table_covering_hard_metric():
    """order_items grown for spending must survive federation soft-prune."""
    from nlsql.commitment.candidates import build_candidates
    from nlsql.commitment.solver import solve_commitments
    from nlsql.commitment.slots import build_requirement_slots
    from nlsql.commitment.tagging import tag_candidates

    slots = build_requirement_slots(
        {
            "metric": "total spending based on order totals",
            "key_entities": ["customers", "orders", "shipments"],
            "dimensions": ["customer name"],
            "filters": ["shipment_status = in_transit"],
        },
    ).slots
    candidates = tag_candidates(
        slots,
        build_candidates(
            [
                {
                    "table": "customers",
                    "rrf_score": 0.08,
                    "origins": ["table_hint"],
                    "column_hits": [
                        {"column": "customer_id", "is_primary": True},
                        {"column": "customer_name"},
                    ],
                },
                {
                    "table": "orders",
                    "rrf_score": 0.14,
                    "origins": ["table_hint"],
                    "column_hits": [
                        {"column": "order_id", "is_primary": True},
                        {"column": "customer_id"},
                    ],
                },
                {
                    "table": "shipments",
                    "rrf_score": 0.01,
                    "origins": ["table_hint"],
                    "column_hits": [
                        {"column": "customer_id"},
                        {"column": "status"},
                    ],
                },
                {
                    "table": "order_items",
                    "rrf_score": 0.07,
                    "origins": ["retrieval"],
                    "column_hits": [
                        {
                            "column": "unit_price",
                            "role": "metric",
                            "aggregation": "SUM",
                            "semantic_label": "unit_price",
                        },
                        {"column": "quantity", "role": "metric"},
                        {"column": "order_id"},
                    ],
                },
            ]
        ),
    )
    result = solve_commitments(
        slots,
        candidates,
        ["customers", "orders", "shipments"],
        FakeJoinIndex({
            "orders": {"customers", "order_items"},
            "customers": {"orders", "shipments"},
            "order_items": {"orders"},
            "shipments": {"customers"},
        }),
        keep_disconnected_hard_precommits=True,
    )

    committed = _commitment_tables(result)
    assert {"customers", "orders", "shipments", "order_items"} <= committed
    spending = next(s for s in result.slots if s.slot_id == "metric:spending")
    assert spending.status == "covered"
    assert spending.covered_by == "order_items"


def test_strip_spice_soft_keeps_metric_cover():
    from nlsql.commitment.types import SchemaCommitment
    from nlsql.supervisor.grounding_node import _strip_spice_soft_commitments

    commitments = [
        SchemaCommitment(
            table="customers",
            hard=True,
            commit_reason="hard_precommit",
            covers_slots=["entity:customers"],
        ),
        SchemaCommitment(
            table="orders",
            hard=True,
            commit_reason="hard_precommit",
            covers_slots=["entity:orders"],
        ),
        SchemaCommitment(
            table="shipments",
            hard=True,
            commit_reason="hard_precommit",
            covers_slots=["entity:shipments"],
        ),
        SchemaCommitment(
            table="order_items",
            hard=False,
            commit_reason="grow",
            covers_slots=["metric:spending"],
        ),
        SchemaCommitment(
            table="user_last_seen",
            hard=False,
            commit_reason="grow",
            covers_slots=[],
        ),
    ]
    tables = [c.table for c in commitments]
    _strip_spice_soft_commitments(
        commitments,
        tables,
        hard_precommits=["customers", "orders", "shipments"],
    )
    names = {c.table for c in commitments}
    assert "order_items" in names
    assert "user_last_seen" not in names
    assert tables == [c.table for c in commitments]


def test_total_revenue_commits_invoice_items_not_contacts():
    result = _solve(
        {"metric": "total revenue", "key_entities": ["revenue"]},
        [
            {
                "table": "invoice_items",
                "rrf_score": 0.02,
                "column_hits": [
                    {"column": "unit_price", "datatype": "DECIMAL"},
                    {"column": "total", "datatype": "DECIMAL"},
                ],
            },
            {
                "table": "contacts",
                "rrf_score": 0.0,
                "column_hits": [
                    {"column": "discount", "datatype": "TINYINT"},
                    {"column": "contact_id", "datatype": "INT"},
                ],
            },
        ],
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"invoice_items"}
    assert result.uncovered_slot_ids == []
    assert _candidate(result, "contacts").demotion_reason == "no_hard_slot_coverage"


def test_does_not_grow_for_leftover_count_onto_unrelated_table():
    from nlsql.commitment.types import RequirementSlot
    from nlsql.commitment.candidates import build_candidates
    from nlsql.commitment.solver import solve_commitments

    slots = [
        RequirementSlot(
            slot_type="metric",
            value="total revenue",
            normalized="count",
            hardness="hard",
            source="structured_intent",
        ),
        RequirementSlot(
            slot_type="entity",
            value="revenue",
            normalized="revenue",
            hardness="hard",
            source="structured_intent",
        ),
    ]
    candidates = tag_candidates(slots, build_candidates([{
        "table": "contacts",
        "rrf_score": 0.0,
        "column_hits": [{"column": "discount", "datatype": "TINYINT"}],
    }]))
    result = solve_commitments(slots, candidates, [], FakeJoinIndex())

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"contacts"}
    assert "contacts" in _commitment_tables(result)


def test_leftover_attribute_entity_does_not_discard_committed_cover():
    """Committed orders must not abstain because leftover date phrases match no table."""
    from nlsql.commitment.types import RequirementSlot
    from nlsql.commitment.candidates import build_candidates
    from nlsql.commitment.solver import solve_commitments

    slots = [
        RequirementSlot(
            slot_type="metric",
            value="count of orders delivered after the estimated delivery date",
            normalized="count",
            hardness="hard",
            source="structured_intent",
        ),
        RequirementSlot(
            slot_type="entity",
            value="orders",
            normalized="orders",
            hardness="hard",
            source="structured_intent",
        ),
        RequirementSlot(
            slot_type="entity",
            value="delivery dates",
            normalized="delivery_dates",
            hardness="hard",
            source="structured_intent",
        ),
        RequirementSlot(
            slot_type="entity",
            value="estimated delivery date",
            normalized="estimated_delivery_date",
            hardness="hard",
            source="structured_intent",
        ),
    ]
    candidates = tag_candidates(slots, build_candidates([{
        "table": "orders",
        "rrf_score": 0.9,
        "business_purpose": "Customer orders",
        "column_hits": [
            {"column": "order_delivered_customer_date", "datatype": "DATETIME"},
            {"column": "order_estimated_delivery_date", "datatype": "DATETIME"},
        ],
    }]))
    result = solve_commitments(slots, candidates, ["orders"], FakeJoinIndex())

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"orders"}
    assert "entity:orders" not in result.uncovered_slot_ids
    assert "entity:delivery_dates" in result.uncovered_slot_ids


def test_leftover_entity_on_unconnected_table_stays_unbound():
    result = _solve(
        {"metric": "count", "key_entities": ["orders", "customers"]},
        [
            {
                "table": "orders",
                "rrf_score": 0.9,
                "business_purpose": "Customer orders",
            },
            {
                "table": "customers",
                "rrf_score": 0.8,
                "business_purpose": "customer master",
            },
        ],
        hard=["orders"],
        adjacency={},
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"orders"}
    assert "entity:customers" in result.uncovered_slot_ids


def test_precommit_without_subject_entity_still_succeeds():
    result = _solve(
        {"key_entities": ["jobs"]},
        [{
            "table": "products",
            "rrf_score": 0.8,
            "business_purpose": "Product catalog",
        }],
        hard=["products"],
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"products"}
    assert result.uncovered_slot_ids == ["entity:jobs"]


def test_leftover_score_grows_when_money_fact_already_committed():
    result = _solve(
        {"metric": "revenue and poor ratings", "key_entities": ["sellers"]},
        [
            {
                "table": "sellers",
                "rrf_score": 1.0,
                "business_purpose": "Seller master",
                "column_hits": [{"column": "seller_id"}],
            },
            {
                "table": "order_items",
                "rrf_score": 0.8,
                "business_purpose": "Sold line items",
                "column_hits": [
                    {"column": "seller_id"},
                    {"column": "price", "role": "metric", "aggregation": "SUM"},
                ],
            },
            {
                "table": "order_reviews",
                "rrf_score": 0.2,
                "business_purpose": "Customer order ratings",
                "column_hits": [
                    {"column": "review_score", "role": "metric"},
                    {"column": "order_id"},
                ],
            },
        ],
        adjacency={
            "sellers": {"order_items"},
            "order_items": {"sellers", "order_reviews"},
            "order_reviews": {"order_items"},
        },
    )
    tables = _commitment_tables(result)
    assert "order_items" in tables
    assert "order_reviews" in tables
    assert result.commitment_status == "success"


def test_unconnected_sales_fact_is_dropped_subject_kept():
    result = _solve(
        {"metric": "units sold", "key_entities": ["products"]},
        [
            {
                "table": "products",
                "rrf_score": 0.9,
                "business_purpose": "Product catalog",
                "column_hits": [{"column": "product_id"}, {"column": "sku"}],
            },
            {
                "table": "oim_job_items",
                "rrf_score": 0.8,
                "business_purpose": "Sold line items",
                "column_hits": [{
                    "column": "quantity",
                    "role": "metric",
                    "aggregation": "SUM",
                }],
            },
        ],
        hard=["products"],
        adjacency={},
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"products"}
    assert "metric:units_sold" in result.uncovered_slot_ids or any(
        slot_id.startswith("metric:") for slot_id in result.uncovered_slot_ids
    )


def test_equal_strength_unconnected_facts_still_pick_one():
    result = _solve(
        {"metric": "revenue", "key_entities": ["products"]},
        [
            {
                "table": "products",
                "rrf_score": 0.9,
                "column_hits": [{"column": "sku"}],
            },
            {
                "table": "oim_job_items",
                "rrf_score": 0.8,
                "column_hits": [{
                    "column": "revenue",
                    "role": "metric",
                    "aggregation": "SUM",
                    "datatype": "DECIMAL",
                }],
            },
            {
                "table": "sales_order_items",
                "rrf_score": 0.8,
                "column_hits": [{
                    "column": "revenue",
                    "role": "metric",
                    "aggregation": "SUM",
                    "datatype": "DECIMAL",
                }],
            },
        ],
        hard=["products"],
        adjacency={},
    )

    facts = _commitment_tables(result) - {"products"}
    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"products"}
    assert facts == set()


def test_named_entities_are_not_truncated_to_three_tables():
    result = _solve(
        {"key_entities": ["alpha", "beta", "gamma", "delta"]},
        [
            {"table": "alpha", "rrf_score": 1.0, "business_purpose": "alpha"},
            {"table": "beta", "rrf_score": 0.9, "business_purpose": "beta"},
            {"table": "gamma", "rrf_score": 0.8, "business_purpose": "gamma"},
            {"table": "delta", "rrf_score": 0.7, "business_purpose": "delta"},
        ],
        adjacency={
            "alpha": {"beta"},
            "beta": {"alpha", "gamma"},
            "gamma": {"beta", "delta"},
            "delta": {"gamma"},
        },
    )

    assert result.commitment_status == "success"
    assert _commitment_tables(result) == {"alpha", "beta", "gamma", "delta"}

