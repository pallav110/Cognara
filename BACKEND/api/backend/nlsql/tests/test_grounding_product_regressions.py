from nlsql.commitment.catalog import build_query_schema_catalog
from nlsql.commitment.candidates import build_candidates
from nlsql.commitment.join_catalog import build_join_catalog
from nlsql.commitment.slots import build_requirement_slots
from nlsql.commitment.solver import solve_commitments
from nlsql.commitment.tagging import tag_candidates
from nlsql.supervisor.grounding_node import _refresh_committed_candidate_columns


def _solve(intent, rows, live, *, hints=None, fks=None, unique=None):
    slot_result = build_requirement_slots(intent, hints=hints)
    candidates = tag_candidates(slot_result.slots, build_candidates(rows))
    catalog = build_query_schema_catalog(
        [row["table"] for row in rows],
        live={
            "columns": {
                table: [
                    {
                        "name": column["name"],
                        "type": column.get("type", "varchar"),
                        "nullable": column.get("nullable", True),
                        "is_primary_key": column.get("is_primary_key", False),
                        "is_unique": column.get("is_unique", False),
                    }
                    for column in columns
                ]
                for table, columns in live.items()
            },
            "pks": {
                table: [c["name"] for c in columns if c.get("is_primary_key")]
                for table, columns in live.items()
            },
            "unique": unique or {},
            "fks": fks or [],
        },
        company_code="test-tenant",
        connection_id=77,
    )
    return solve_commitments(
        slot_result.slots,
        candidates,
        slot_result.hard_precommit_names,
        build_join_catalog(catalog),
        catalog=catalog,
    )


def test_orders_in_year_resolves_count_entity_and_typed_temporal_column():
    result = _solve(
        {
            "metric": "number of orders",
            "key_entities": ["orders"],
            "time_range": "2018",
        },
        [{
            "table": "orders",
            "rrf_score": 1.0,
            "business_purpose": "Customer orders",
            "column_hits": [{
                "column": "purchased_on",
                "datatype": "timestamp",
            }],
        }],
        {"orders": [
            {"name": "order_id", "type": "bigint", "is_primary_key": True},
            {"name": "purchased_on", "type": "timestamp"},
        ]},
    )
    assert result.commitment_status == "success"
    assert [item.table for item in result.commitments] == ["orders"]
    time_slot = next(slot for slot in result.slots if slot.slot_type == "time")
    assert time_slot.covered_column == "purchased_on"


def test_categorical_filter_commits_related_table_and_proved_join():
    fks = [{
        "constraint_name": "fk_payment_order",
        "left_table": "payments",
        "left_columns": ["order_id"],
        "right_table": "orders",
        "right_columns": ["order_id"],
    }]
    result = _solve(
        {
            "metric": "number of orders",
            "key_entities": ["orders"],
            "filters": ["payment_type = credit card"],
        },
        [
            {
                "table": "orders",
                "rrf_score": 1.0,
                "business_purpose": "Customer orders",
            },
            {
                "table": "payments",
                "rrf_score": 0.9,
                "business_purpose": "Payment methods used for orders",
                "column_hits": [{
                    "column": "payment_type",
                    "role": "categorical",
                }],
            },
        ],
        {
            "orders": [{"name": "order_id", "is_primary_key": True}],
            "payments": [
                {"name": "payment_id", "is_primary_key": True},
                {"name": "order_id"},
                {"name": "payment_type", "type": "varchar"},
            ],
        },
        fks=fks,
    )
    assert result.commitment_status == "success"
    assert {item.table for item in result.commitments} == {"orders", "payments"}
    assert result.uncovered_slot_ids == []


def test_explicit_existing_table_is_a_hard_precommit():
    result = _solve(
        {"metric": "count", "key_entities": ["jobs"]},
        [{
            "table": "service_jobs",
            "rrf_score": 0.3,
            "business_purpose": "Field service jobs",
        }],
        {"service_jobs": [{"name": "job_id", "is_primary_key": True}]},
        hints={"table_hints": ['"service_jobs"']},
    )
    assert result.commitment_status == "success"
    assert result.commitments[0].table == "service_jobs"
    assert result.commitments[0].hard is True


def test_active_business_state_uses_real_status_column_when_evidence_exists():
    result = _solve(
        {
            "metric": "count",
            "key_entities": ["jobs"],
            "filters": ["status = active"],
        },
        [{
            "table": "service_jobs",
            "rrf_score": 0.9,
            "business_purpose": "Field service jobs",
            "has_status_column": True,
            "column_hits": [{"column": "status", "role": "categorical"}],
        }],
        {"service_jobs": [
            {"name": "job_id", "is_primary_key": True},
            {"name": "status", "type": "varchar"},
        ]},
    )
    assert result.commitment_status == "success"
    filter_slot = next(slot for slot in result.slots if slot.slot_type == "filter")
    assert filter_slot.covered_column == "status"


def test_catalog_refresh_drops_stale_metric_context_without_abstaining():
    slot_result = build_requirement_slots({
        "metric": "revenue",
        "key_entities": ["orders"],
    })
    candidates = tag_candidates(
        slot_result.slots,
        build_candidates([{
            "table": "orders",
            "rrf_score": 1.0,
            "business_purpose": "Customer orders and revenue",
            "column_hits": [{
                "column": "revenue_amount",
                "role": "metric",
                "aggregation": "SUM",
            }],
        }]),
    )
    initial_catalog = build_query_schema_catalog(
        ["orders"],
        live={
            "columns": {"orders": [
                {"name": "order_id", "type": "bigint", "is_primary_key": True},
                {"name": "revenue_amount", "type": "decimal"},
            ]},
            "pks": {"orders": ["order_id"]},
            "unique": {},
            "fks": [],
        },
        company_code="test-tenant",
        connection_id=77,
    )
    solved = solve_commitments(
        slot_result.slots,
        candidates,
        [],
        build_join_catalog(initial_catalog),
    )
    assert solved.commitment_status == "success"

    current_catalog = build_query_schema_catalog(
        ["orders"],
        live={
            "columns": {"orders": [
                {"name": "order_id", "type": "bigint", "is_primary_key": True},
            ]},
            "pks": {"orders": ["order_id"]},
            "unique": {},
            "fks": [],
        },
        company_code="test-tenant",
        connection_id=77,
    )
    _refresh_committed_candidate_columns(
        current_catalog,
        solved.candidates,
        solved.commitments,
    )
    orders = next(candidate for candidate in solved.candidates if candidate.table == "orders")
    assert [hit.column for hit in orders.column_hits] == ["order_id"]
    assert solved.commitments[0].table == "orders"


def test_stronger_payment_column_keeps_revenue_open_on_weak_price():
    fks = [
        {
            "constraint_name": "fk_items_seller",
            "left_table": "line_items",
            "left_columns": ["seller_id"],
            "right_table": "sellers",
            "right_columns": ["seller_id"],
        },
        {
            "constraint_name": "fk_payments_items",
            "left_table": "payments",
            "left_columns": ["order_id"],
            "right_table": "line_items",
            "right_columns": ["order_id"],
        },
    ]
    result = _solve(
        {"metric": "revenue", "key_entities": ["sellers"]},
        [
            {
                "table": "sellers",
                "rrf_score": 1.0,
                "business_purpose": "Marketplace sellers",
                "column_hits": [{"column": "seller_id"}],
            },
            {
                "table": "line_items",
                "rrf_score": 0.8,
                "business_purpose": "Sold line items",
                "column_hits": [
                    {"column": "price", "role": "regular", "datatype": "DECIMAL"},
                    {"column": "seller_id"},
                    {"column": "order_id"},
                ],
            },
            {
                "table": "payments",
                "rrf_score": 0.3,
                "business_purpose": "Settled payment amounts",
                "column_hits": [{
                    "column": "amount",
                    "role": "metric",
                    "aggregation": "SUM",
                }],
            },
        ],
        {
            "sellers": [{"name": "seller_id", "is_primary_key": True}],
            "line_items": [
                {"name": "order_id", "is_primary_key": True},
                {"name": "seller_id"},
                {"name": "price", "type": "decimal"},
            ],
            "payments": [
                {"name": "payment_id", "is_primary_key": True},
                {"name": "order_id"},
                {"name": "amount", "type": "decimal"},
            ],
        },
        fks=fks,
    )
    committed = {item.table for item in result.commitments}
    assert result.commitment_status == "success"
    assert "sellers" in committed
    assert "payments" in committed
    payments = next(item for item in result.candidates if item.table == "payments")
    assert payments.status == "committed"
    assert payments.demotion_reason is None


def test_count_intent_does_not_force_a_money_table():
    fks = [{
        "constraint_name": "fk_items_seller",
        "left_table": "line_items",
        "left_columns": ["seller_id"],
        "right_table": "sellers",
        "right_columns": ["seller_id"],
    }]
    result = _solve(
        {"metric": "number of sellers", "key_entities": ["sellers"]},
        [
            {
                "table": "sellers",
                "rrf_score": 1.0,
                "business_purpose": "Marketplace sellers",
            },
            {
                "table": "line_items",
                "rrf_score": 0.8,
                "column_hits": [{"column": "price", "role": "regular"}],
            },
            {
                "table": "payments",
                "rrf_score": 0.3,
                "column_hits": [{
                    "column": "amount",
                    "role": "metric",
                    "aggregation": "SUM",
                }],
            },
        ],
        {
            "sellers": [{"name": "seller_id", "is_primary_key": True}],
            "line_items": [{"name": "item_id", "is_primary_key": True}, {"name": "seller_id"}],
            "payments": [{"name": "payment_id", "is_primary_key": True}, {"name": "amount"}],
        },
        fks=fks,
    )
    assert result.commitment_status == "success"
    assert {item.table for item in result.commitments} == {"sellers"}


def test_equal_strength_metric_columns_on_disconnected_facts_commit_winner():
    result = _solve(
        {"metric": "revenue"},
        [
            {
                "table": "invoices",
                "rrf_score": 0.9,
                "column_hits": [{
                    "column": "amount",
                    "role": "metric",
                    "aggregation": "SUM",
                }],
            },
            {
                "table": "bills",
                "rrf_score": 0.4,
                "column_hits": [{
                    "column": "price",
                    "role": "metric",
                    "aggregation": "SUM",
                }],
            },
        ],
        {
            "invoices": [{"name": "invoice_id", "is_primary_key": True}, {"name": "amount"}],
            "bills": [{"name": "bill_id", "is_primary_key": True}, {"name": "price"}],
        },
    )
    assert result.commitment_status == "success"
    assert {item.table for item in result.commitments} == {"invoices"}
    alt_tables = {
        event.table
        for event in result.promotion_trace
        if str(event.reason).startswith("schema_alternative:")
    }
    assert "bills" in alt_tables


def test_delivery_timestamp_does_not_grow_event_table_from_entity():
    fks = [{
        "constraint_name": "fk_orders_customer",
        "left_table": "orders",
        "left_columns": ["customer_id"],
        "right_table": "customers",
        "right_columns": ["customer_id"],
    }]
    result = _solve(
        {
            "metric": "count",
            "key_entities": ["customers"],
            "dimensions": ["state"],
            "time_range": "delivery date",
        },
        [
            {
                "table": "customers",
                "rrf_score": 1.0,
                "business_purpose": "Customer master",
                "column_hits": [
                    {"column": "customer_id"},
                    {"column": "customer_state"},
                ],
            },
            {
                "table": "orders",
                "rrf_score": 0.4,
                "business_purpose": "Order events",
                "column_hits": [{
                    "column": "delivered_at",
                    "role": "temporal",
                    "datatype": "timestamp",
                }],
            },
        ],
        {
            "customers": [
                {"name": "customer_id", "is_primary_key": True},
                {"name": "customer_state", "type": "varchar"},
            ],
            "orders": [
                {"name": "order_id", "is_primary_key": True},
                {"name": "customer_id"},
                {"name": "delivered_at", "type": "timestamp"},
            ],
        },
        fks=fks,
    )
    assert result.commitment_status == "success"
    assert {item.table for item in result.commitments} == {"customers"}
    assert not any(item.table == "orders" for item in result.commitments)


def test_completeness_does_not_grow_two_hop_for_sql_derived_time():
    """Bounded grow and completeness both skip leftover time-range slots."""
    fks = [
        {
            "constraint_name": "fk_orders_customer",
            "left_table": "orders",
            "left_columns": ["customer_id"],
            "right_table": "customers",
            "right_columns": ["customer_id"],
        },
        {
            "constraint_name": "fk_events_order",
            "left_table": "delivery_events",
            "left_columns": ["order_id"],
            "right_table": "orders",
            "right_columns": ["order_id"],
        },
    ]
    result = _solve(
        {
            "metric": "count",
            "key_entities": ["customers"],
            "time_range": "delivery date",
        },
        [
            {
                "table": "customers",
                "rrf_score": 1.0,
                "business_purpose": "Customer master",
                "column_hits": [{"column": "customer_id"}],
            },
            {
                "table": "orders",
                "rrf_score": 0.2,
                "business_purpose": "Order headers",
                "column_hits": [{"column": "order_id"}, {"column": "customer_id"}],
            },
            {
                "table": "delivery_events",
                "rrf_score": 0.1,
                "business_purpose": "Shipment events",
                "column_hits": [{
                    "column": "delivered_at",
                    "role": "temporal",
                    "datatype": "timestamp",
                }],
            },
        ],
        {
            "customers": [{"name": "customer_id", "is_primary_key": True}],
            "orders": [
                {"name": "order_id", "is_primary_key": True},
                {"name": "customer_id"},
            ],
            "delivery_events": [
                {"name": "event_id", "is_primary_key": True},
                {"name": "order_id"},
                {"name": "delivered_at", "type": "timestamp"},
            ],
        },
        fks=fks,
    )
    assert result.commitment_status == "success"
    committed = {item.table for item in result.commitments}
    assert committed == {"customers"}
    assert not any(
        event.action == "grow" and event.table == "delivery_events"
        for event in result.promotion_trace
    )


def test_duration_metric_grows_event_timestamps_without_time_range():
    fks = [{
        "constraint_name": "fk_events_customer",
        "left_table": "events",
        "left_columns": ["customer_id"],
        "right_table": "customers",
        "right_columns": ["customer_id"],
    }]
    result = _solve(
        {
            "metric": "average delivery time",
            "key_entities": ["customers"],
        },
        [
            {
                "table": "customers",
                "rrf_score": 1.0,
                "business_purpose": "Customer master",
                "column_hits": [
                    {"column": "customer_id"},
                    {"column": "state"},
                ],
            },
            {
                "table": "events",
                "rrf_score": 0.4,
                "business_purpose": "Customer events",
                "column_hits": [
                    {
                        "column": "delivered_at",
                        "role": "temporal",
                        "datatype": "datetime",
                    },
                    {"column": "purchased_at", "datatype": "datetime"},
                    {"column": "customer_id"},
                ],
            },
        ],
        {
            "customers": [
                {"name": "customer_id", "is_primary_key": True},
                {"name": "state", "type": "varchar"},
            ],
            "events": [
                {"name": "event_id", "is_primary_key": True},
                {"name": "customer_id"},
                {"name": "delivered_at", "type": "datetime"},
                {"name": "purchased_at", "type": "datetime"},
            ],
        },
        fks=fks,
    )
    assert result.commitment_status == "success"
    assert {item.table for item in result.commitments} == {"customers", "events"}


def test_leftover_month_grain_does_not_grow_event_timestamps_from_money_fact():
    fks = [{
        "constraint_name": "fk_payments_events",
        "left_table": "payments",
        "left_columns": ["order_id"],
        "right_table": "events",
        "right_columns": ["order_id"],
    }]
    result = _solve(
        {
            "metric": "revenue",
            "key_entities": ["payments"],
            "dimensions": ["month"],
        },
        [
            {
                "table": "payments",
                "rrf_score": 1.0,
                "business_purpose": "Settled payment amounts",
                "column_hits": [{
                    "column": "amount",
                    "role": "metric",
                    "aggregation": "SUM",
                }],
            },
            {
                "table": "events",
                "rrf_score": 0.2,
                "business_purpose": "Event timestamps",
                "has_time_columns": True,
                "column_hits": [
                    {"column": "purchased_at", "datatype": "timestamp"},
                    {"column": "order_id"},
                ],
            },
        ],
        {
            "payments": [
                {"name": "payment_id", "is_primary_key": True},
                {"name": "order_id"},
                {"name": "amount", "type": "decimal"},
            ],
            "events": [
                {"name": "event_id", "is_primary_key": True},
                {"name": "order_id"},
                {"name": "purchased_at", "type": "timestamp"},
            ],
        },
        fks=fks,
    )
    assert result.commitment_status == "success"
    committed = {item.table for item in result.commitments}
    assert committed == {"payments"}
    assert "events" not in committed


def test_equal_strength_price_vs_amount_does_not_prune_payments():
    fks = [
        {
            "constraint_name": "fk_items_seller",
            "left_table": "line_items",
            "left_columns": ["seller_id"],
            "right_table": "sellers",
            "right_columns": ["seller_id"],
        },
        {
            "constraint_name": "fk_payments_seller",
            "left_table": "payments",
            "left_columns": ["seller_id"],
            "right_table": "sellers",
            "right_columns": ["seller_id"],
        },
    ]
    result = _solve(
        {"metric": "revenue", "key_entities": ["sellers"]},
        [
            {
                "table": "sellers",
                "rrf_score": 1.0,
                "business_purpose": "Marketplace sellers",
                "column_hits": [{"column": "seller_id"}],
            },
            {
                "table": "line_items",
                "rrf_score": 0.8,
                "business_purpose": "Sold line items",
                "column_hits": [
                    {"column": "price", "role": "metric", "aggregation": "SUM"},
                    {"column": "seller_id"},
                ],
            },
            {
                "table": "payments",
                "rrf_score": 0.7,
                "business_purpose": "Settled payment amounts",
                "column_hits": [
                    {"column": "amount", "role": "metric", "aggregation": "SUM"},
                    {"column": "seller_id"},
                ],
            },
        ],
        {
            "sellers": [{"name": "seller_id", "is_primary_key": True}],
            "line_items": [
                {"name": "item_id", "is_primary_key": True},
                {"name": "seller_id"},
                {"name": "price", "type": "decimal"},
            ],
            "payments": [
                {"name": "payment_id", "is_primary_key": True},
                {"name": "seller_id"},
                {"name": "amount", "type": "decimal"},
            ],
        },
        fks=fks,
    )
    committed = {item.table for item in result.commitments}
    assert committed != {"sellers", "line_items"}
    if result.commitment_status == "success":
        assert "payments" in committed or committed == {"sellers", "line_items", "payments"}


def test_leftover_performance_does_not_finish_entity_only():
    fks = [
        {
            "constraint_name": "fk_items_seller",
            "left_table": "line_items",
            "left_columns": ["seller_id"],
            "right_table": "sellers",
            "right_columns": ["seller_id"],
        },
        {
            "constraint_name": "fk_events_seller",
            "left_table": "events",
            "left_columns": ["seller_id"],
            "right_table": "sellers",
            "right_columns": ["seller_id"],
        },
        {
            "constraint_name": "fk_payments_events",
            "left_table": "payments",
            "left_columns": ["order_id"],
            "right_table": "events",
            "right_columns": ["order_id"],
        },
    ]
    result = _solve(
        {
            "metric": "overall performance",
            "key_entities": ["sellers"],
        },
        [
            {
                "table": "sellers",
                "rrf_score": 1.0,
                "business_purpose": "Marketplace sellers",
                "column_hits": [{"column": "seller_id"}],
            },
            {
                "table": "line_items",
                "rrf_score": 0.5,
                "business_purpose": "Sold line items",
                "column_hits": [
                    {"column": "price", "role": "metric"},
                    {"column": "seller_id"},
                ],
            },
            {
                "table": "events",
                "rrf_score": 0.2,
                "business_purpose": "Seller events",
                "column_hits": [{"column": "seller_id"}, {"column": "order_id"}],
            },
            {
                "table": "payments",
                "rrf_score": 0.4,
                "business_purpose": "Settled payment amounts",
                "column_hits": [
                    {"column": "amount", "role": "metric"},
                    {"column": "order_id"},
                ],
            },
        ],
        {
            "sellers": [{"name": "seller_id", "is_primary_key": True}],
            "line_items": [
                {"name": "item_id", "is_primary_key": True},
                {"name": "seller_id"},
                {"name": "price", "type": "decimal"},
            ],
            "events": [
                {"name": "event_id", "is_primary_key": True},
                {"name": "seller_id"},
                {"name": "order_id"},
            ],
            "payments": [
                {"name": "payment_id", "is_primary_key": True},
                {"name": "order_id"},
                {"name": "amount", "type": "decimal"},
            ],
        },
        fks=fks,
    )
    committed = {item.table for item in result.commitments}
    assert result.commitment_status == "success"
    assert "sellers" in committed


def test_subject_city_wins_despite_higher_rrf_on_other_entity():
    fks = [
        {
            "constraint_name": "fk_orders_customer",
            "left_table": "orders",
            "left_columns": ["customer_id"],
            "right_table": "customers",
            "right_columns": ["customer_id"],
        },
        {
            "constraint_name": "fk_orders_seller",
            "left_table": "orders",
            "left_columns": ["seller_id"],
            "right_table": "sellers",
            "right_columns": ["seller_id"],
        },
    ]
    result = _solve(
        {
            "metric": "count",
            "key_entities": ["customers"],
            "dimensions": ["city"],
        },
        [
            {
                "table": "sellers",
                "rrf_score": 1.0,
                "business_purpose": "Marketplace sellers",
                "column_hits": [{"column": "city"}],
            },
            {
                "table": "customers",
                "rrf_score": 0.4,
                "business_purpose": "Customer master",
                "column_hits": [{"column": "city"}, {"column": "customer_id"}],
            },
            {
                "table": "orders",
                "rrf_score": 0.2,
                "business_purpose": "Order headers",
                "column_hits": [{"column": "customer_id"}, {"column": "seller_id"}],
            },
        ],
        {
            "sellers": [
                {"name": "seller_id", "is_primary_key": True},
                {"name": "city", "type": "varchar"},
            ],
            "customers": [
                {"name": "customer_id", "is_primary_key": True},
                {"name": "city", "type": "varchar"},
            ],
            "orders": [
                {"name": "order_id", "is_primary_key": True},
                {"name": "customer_id"},
                {"name": "seller_id"},
            ],
        },
        fks=fks,
    )
    committed = {item.table for item in result.commitments}
    assert result.commitment_status == "success"
    assert "customers" in committed
    assert "sellers" not in committed
    city = next(slot for slot in result.slots if slot.slot_id == "dimension:city")
    assert city.covered_by == "customers"


def test_two_unbound_cities_commit_higher_rrf_table():
    result = _solve(
        {"dimensions": ["city"]},
        [
            {
                "table": "customers",
                "rrf_score": 0.9,
                "column_hits": [{"column": "city"}],
            },
            {
                "table": "sellers",
                "rrf_score": 0.2,
                "column_hits": [{"column": "city"}],
            },
        ],
        {
            "customers": [
                {"name": "customer_id", "is_primary_key": True},
                {"name": "city", "type": "varchar"},
            ],
            "sellers": [
                {"name": "seller_id", "is_primary_key": True},
                {"name": "city", "type": "varchar"},
            ],
        },
    )
    assert result.commitment_status == "success"
    committed = {item.table for item in result.commitments}
    assert "customers" in committed
    assert "sellers" not in committed
    city = next(slot for slot in result.slots if slot.slot_id == "dimension:city")
    assert city.covered_by == "customers"
    assert city.covered_column == "city"


def test_city_clarify_resume_precommit_selects_hinted_table():
    rows = [
        {
            "table": "customers",
            "rrf_score": 0.9,
            "column_hits": [{"column": "city"}],
        },
        {
            "table": "sellers",
            "rrf_score": 0.2,
            "column_hits": [{"column": "city"}],
        },
    ]
    live = {
        "customers": [
            {"name": "customer_id", "is_primary_key": True},
            {"name": "city", "type": "varchar"},
        ],
        "sellers": [
            {"name": "seller_id", "is_primary_key": True},
            {"name": "city", "type": "varchar"},
        ],
    }
    first = _solve({"dimensions": ["city"]}, rows, live)
    assert first.commitment_status == "success"
    assert "customers" in {item.table for item in first.commitments}
    result = _solve(
        {"dimensions": ["city"]},
        rows,
        live,
        hints={"table_hints": ["customers"], "column_hints": ["city"]},
    )
    committed = {item.table for item in result.commitments}
    assert result.commitment_status == "success"
    assert "customers" in committed
    assert "sellers" not in committed
    city = next(slot for slot in result.slots if slot.slot_id == "dimension:city")
    assert city.covered_by == "customers"
    assert city.covered_column == "city"


def test_single_city_in_window_does_not_clarify():
    fks = [{
        "constraint_name": "fk_orders_customer",
        "left_table": "orders",
        "left_columns": ["customer_id"],
        "right_table": "customers",
        "right_columns": ["customer_id"],
    }]
    result = _solve(
        {
            "metric": "count",
            "key_entities": ["customers"],
            "dimensions": ["city"],
        },
        [
            {
                "table": "customers",
                "rrf_score": 1.0,
                "business_purpose": "Customer master",
                "column_hits": [{"column": "city"}, {"column": "customer_id"}],
            },
            {
                "table": "sellers",
                "rrf_score": 0.8,
                "business_purpose": "Marketplace sellers",
                "column_hits": [{"column": "seller_id"}],
            },
            {
                "table": "orders",
                "rrf_score": 0.2,
                "column_hits": [{"column": "customer_id"}],
            },
        ],
        {
            "customers": [
                {"name": "customer_id", "is_primary_key": True},
                {"name": "city", "type": "varchar"},
            ],
            "sellers": [{"name": "seller_id", "is_primary_key": True}],
            "orders": [
                {"name": "order_id", "is_primary_key": True},
                {"name": "customer_id"},
            ],
        },
        fks=fks,
    )
    assert result.commitment_status == "success"
    assert result.commitment_status != "clarify"


def test_one_to_one_label_adjunct_is_grown():
    fks = [{
        "constraint_name": "fk_products_category",
        "left_table": "products",
        "left_columns": ["category_id"],
        "right_table": "category_names",
        "right_columns": ["category_id"],
    }]
    result = _solve(
        {
            "metric": "count",
            "key_entities": ["products"],
            "dimensions": ["category"],
        },
        [
            {
                "table": "products",
                "rrf_score": 1.0,
                "business_purpose": "Product catalog",
                "column_hits": [
                    {"column": "product_id"},
                    {"column": "category_id"},
                ],
            },
            {
                "table": "category_names",
                "rrf_score": 0.1,
                "business_purpose": "Category display names",
                "column_hits": [{"column": "name"}],
            },
        ],
        {
            "products": [
                {"name": "product_id", "is_primary_key": True},
                {"name": "category_id"},
            ],
            "category_names": [
                {"name": "category_id", "is_primary_key": True},
                {"name": "name", "type": "varchar"},
            ],
        },
        fks=fks,
        unique={"category_names": [["category_id"]]},
    )
    committed = {item.table for item in result.commitments}
    assert result.commitment_status == "success"
    assert committed == {"products", "category_names"}
    adjunct = next(item for item in result.commitments if item.table == "category_names")
    assert adjunct.commit_reason == "label_adjunct" or any(
        event.table == "category_names" and event.reason == "label_adjunct"
        for event in result.promotion_trace
    )


def test_metric_column_is_not_label_adjunct():
    fks = [{
        "constraint_name": "fk_products_category",
        "left_table": "products",
        "left_columns": ["category_id"],
        "right_table": "category_names",
        "right_columns": ["category_id"],
    }]
    result = _solve(
        {
            "metric": "count",
            "key_entities": ["products"],
            "dimensions": ["category"],
        },
        [
            {
                "table": "products",
                "rrf_score": 1.0,
                "business_purpose": "Product catalog",
                "column_hits": [
                    {"column": "product_id"},
                    {"column": "category_id"},
                ],
            },
            {
                "table": "category_names",
                "rrf_score": 0.1,
                "column_hits": [
                    {"column": "name"},
                    {"column": "amount", "role": "metric"},
                ],
            },
        ],
        {
            "products": [
                {"name": "product_id", "is_primary_key": True},
                {"name": "category_id"},
            ],
            "category_names": [
                {"name": "category_id", "is_primary_key": True},
                {"name": "name", "type": "varchar"},
                {"name": "amount", "type": "decimal"},
            ],
        },
        fks=fks,
        unique={"category_names": [["category_id"]]},
    )
    committed = {item.table for item in result.commitments}
    assert "category_names" not in committed


def test_many_to_many_map_is_not_label_adjunct():
    fks = [{
        "constraint_name": "fk_map_product",
        "left_table": "product_category_map",
        "left_columns": ["product_id"],
        "right_table": "products",
        "right_columns": ["product_id"],
    }]
    result = _solve(
        {
            "metric": "count",
            "key_entities": ["products"],
            "dimensions": ["category"],
        },
        [
            {
                "table": "products",
                "rrf_score": 1.0,
                "business_purpose": "Product catalog",
                "column_hits": [
                    {"column": "product_id"},
                    {"column": "category_id"},
                ],
            },
            {
                "table": "product_category_map",
                "rrf_score": 0.1,
                "column_hits": [{"column": "name"}, {"column": "product_id"}],
            },
        ],
        {
            "products": [
                {"name": "product_id", "is_primary_key": True},
                {"name": "category_id"},
            ],
            "product_category_map": [
                {"name": "product_id", "is_primary_key": True},
                {"name": "category_id", "is_primary_key": True},
                {"name": "name", "type": "varchar"},
            ],
        },
        fks=fks,
    )
    committed = {item.table for item in result.commitments}
    adjunct_reasons = {
        item.commit_reason
        for item in result.commitments
        if item.table == "product_category_map"
    }
    assert "label_adjunct" not in adjunct_reasons
    assert not any(
        event.table == "product_category_map" and event.reason == "label_adjunct"
        for event in result.promotion_trace
    )
    assert "product_category_map" not in committed


def test_translation_in_table_name_still_label_adjunct():
    fks = [{
        "constraint_name": "fk_products_category",
        "left_table": "products",
        "left_columns": ["category_id"],
        "right_table": "category_names_translation",
        "right_columns": ["category_id"],
    }]
    result = _solve(
        {
            "metric": "count",
            "key_entities": ["products"],
            "dimensions": ["category"],
        },
        [
            {
                "table": "products",
                "rrf_score": 1.0,
                "business_purpose": "Product catalog",
                "column_hits": [
                    {"column": "product_id"},
                    {"column": "category_id"},
                ],
            },
            {
                "table": "category_names_translation",
                "rrf_score": 0.1,
                "column_hits": [{"column": "name"}],
            },
        ],
        {
            "products": [
                {"name": "product_id", "is_primary_key": True},
                {"name": "category_id"},
            ],
            "category_names_translation": [
                {"name": "category_id", "is_primary_key": True},
                {"name": "name", "type": "varchar"},
            ],
        },
        fks=fks,
        unique={"category_names_translation": [["category_id"]]},
    )
    committed = {item.table for item in result.commitments}
    assert "category_names_translation" in committed
    adjunct = next(
        item for item in result.commitments
        if item.table == "category_names_translation"
    )
    assert adjunct.commit_reason == "label_adjunct" or any(
        event.table == "category_names_translation" and event.reason == "label_adjunct"
        for event in result.promotion_trace
    )
